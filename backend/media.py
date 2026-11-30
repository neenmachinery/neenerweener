"""Image uploads: decode untrusted bytes, strip metadata, and store fixed WebP variants."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import threading
import uuid
from dataclasses import dataclass, fields
from collections.abc import Callable
from typing import Protocol

from PIL import ExifTags, Image, ImageCms, ImageMath

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_PIXELS = 50_000_000
MAX_SIDE = 12_000
LG_EDGE, LG_QUALITY = 2048, 82
SM_EDGE, SM_QUALITY = 800, 80
SWEEP_LIMIT = 20
SWEEP_MAX_BATCHES = 10  # per periodic run, so a stuck bucket cannot keep one run going forever
SWEEP_INTERVAL_SECONDS = 600
SWEEP_FIRST_DELAY_SECONDS = 60
FORMATS = ("JPEG", "PNG", "WEBP")
VARIANTS = ("lg", "sm")
CONTENT_TYPE = "image/webp"

Image.MAX_IMAGE_PIXELS = MAX_PIXELS
logger = logging.getLogger(__name__)


class UnsupportedImage(ValueError):
    pass


class MediaNotFound(LookupError):
    """The bucket has no object at this key; every `MediaStore.get` raises this, not a backend error."""


class MediaStore(Protocol):
    def put(self, key: str, data: bytes, content_type: str) -> None: ...
    def get(self, key: str) -> bytes: ...
    def delete(self, key: str) -> None: ...


class MediaAssets(Protocol):
    """The asset rows; `TimelineStore` implements it."""

    def create_media_asset(self, asset_id: uuid.UUID, width: int, height: int, byte_size: int, sha256: bytes) -> None: ...
    def expired_media_assets(self, limit: int) -> list[uuid.UUID]: ...
    def delete_media_asset(self, asset_id: uuid.UUID) -> None: ...


@dataclass(frozen=True)
class MediaConfig:
    MEDIA_BUCKET: str | None = None
    MEDIA_ENDPOINT: str | None = None
    MEDIA_REGION: str | None = None
    MEDIA_ACCESS_KEY_ID: str | None = None
    MEDIA_SECRET_ACCESS_KEY: str | None = None

    @classmethod
    def from_env(cls) -> MediaConfig:
        return cls(**{field.name: os.environ.get(field.name) or None for field in fields(cls)})

    @property
    def missing(self) -> list[str]:
        return [field.name for field in fields(self) if getattr(self, field.name) is None]

    @property
    def complete(self) -> bool:
        return not self.missing

    @property
    def partial(self) -> bool:
        return 0 < len(self.missing) < len(fields(self))


# Attempts count the first try (botocore's `max_attempts` counts retries only).
# read_timeout bounds each socket read, not a whole request, and an error while streaming the body
# (`Body.read()`) is not retried. These are per-call limits, not a total deadline.
# Uploads and deletes come from the admin and the sweep: patient.
WRITE_TIMEOUTS = {"connect_timeout": 5, "read_timeout": 30, "total_max_attempts": 4}
# `get` serves the public /media route on a threadpool worker, so a stalled bucket must give up soon:
# a 3 s connect, 5 s without bytes on any read, one retry of the request.
READ_TIMEOUTS = {"connect_timeout": 3, "read_timeout": 5, "total_max_attempts": 2}


class S3MediaStore:
    def __init__(self, config: MediaConfig):
        self.bucket = config.MEDIA_BUCKET
        self.client = _s3_client(config, **WRITE_TIMEOUTS)
        self.read_client = _s3_client(config, **READ_TIMEOUTS)

    def put(self, key: str, data: bytes, content_type: str) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type)

    def get(self, key: str) -> bytes:
        from botocore.exceptions import ClientError

        try:
            return self.read_client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                raise MediaNotFound(key) from exc
            raise

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)


def _s3_client(config: MediaConfig, *, connect_timeout: int, read_timeout: int, total_max_attempts: int):
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=config.MEDIA_ENDPOINT,
        region_name=config.MEDIA_REGION,
        aws_access_key_id=config.MEDIA_ACCESS_KEY_ID,
        aws_secret_access_key=config.MEDIA_SECRET_ACCESS_KEY,
        config=Config(
            s3={"addressing_style": "virtual"},  # Railway buckets use virtual-hosted URLs
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            retries={"total_max_attempts": total_max_attempts, "mode": "standard"},
        ),
    )


class MemoryMediaStore:
    def __init__(self):
        self.objects: dict[str, tuple[bytes, str]] = {}

    def put(self, key: str, data: bytes, content_type: str) -> None:
        self.objects[key] = (data, content_type)

    def get(self, key: str) -> bytes:
        try:
            return self.objects[key][0]
        except KeyError as exc:
            raise MediaNotFound(key) from exc

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)


@dataclass(frozen=True)
class ProcessedImage:
    lg: bytes
    sm: bytes
    width: int
    height: int
    sha256: bytes


def media_key(asset_id: uuid.UUID, variant: str) -> str:
    return f"media/{asset_id}/{variant}.webp"


def fit(width: int, height: int, edge: int) -> tuple[int, int]:
    """Scale so the long edge is at most `edge`; never upscale."""
    scale = edge / max(width, height)
    if scale >= 1:
        return width, height
    return max(1, round(width * scale)), max(1, round(height * scale))


def process_image(data: bytes) -> ProcessedImage:
    """Decode JPEG/PNG/WebP bytes and re-encode them as metadata-free WebP variants."""
    try:
        with Image.open(io.BytesIO(data), formats=FORMATS) as source:
            if source.format not in FORMATS or getattr(source, "n_frames", 1) > 1:
                raise UnsupportedImage
            width, height = source.size
            if width * height > MAX_PIXELS or max(width, height) > MAX_SIDE:
                raise UnsupportedImage
            if source.format == "JPEG":
                source.draft("RGB", (LG_EDGE, LG_EDGE))  # decode at 1/2..1/8 scale to bound memory
            source.load()
            orientation = TRANSPOSE.get(source.getexif().get(ExifTags.Base.Orientation, 1))
            icc = source.info.get("icc_profile")
            # Shrink before any full-size work: the mode and colour conversions run on the small image.
            small, box = _shrink(source, LG_EDGE)
            width, height = source.size  # after draft(), the decoded size
        image = _srgb(small, icc)
        lg = image.resize(fit(width, height, LG_EDGE), Image.Resampling.LANCZOS, box=box)
        if orientation is not None:  # rotate the final size, so the box above stays anchored at the source origin
            lg = lg.transpose(orientation)
        sm = lg.resize(fit(*lg.size, SM_EDGE), Image.Resampling.LANCZOS)
        lg_bytes, sm_bytes = _webp(lg, LG_QUALITY), _webp(sm, SM_QUALITY)
    except UnsupportedImage:
        raise
    except Exception as exc:  # any decode failure is the client's bad input
        raise UnsupportedImage from exc
    return ProcessedImage(lg_bytes, sm_bytes, lg.width, lg.height, hashlib.sha256(lg_bytes).digest())


TRANSPOSE = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}
STRIP_PIXELS = 1 << 20  # about 4 MB per strip in RGBA


def _shrink(image: Image.Image, edge: int) -> tuple[Image.Image, tuple[float, float, float, float]]:
    """Box-reduce by the largest integer factor that keeps the long side at least `edge`, one strip at a time.

    Returns the reduced image (mode L, LA, RGB, RGBA or CMYK) and the box in it that covers exactly the source,
    for the final resize. Besides the decoded image itself, nothing larger than a strip or the reduced image
    is allocated; the reduced image's long side is under 2 x `edge`, or the decoded size when that is already
    smaller.
    """
    width, height = image.size
    factor = max(1, max(width, height) // edge)
    rows = factor * max(1, STRIP_PIXELS // (width * factor))
    out = None
    for top in range(0, height, rows):
        strip = _reducible(image.crop((0, top, width, min(height, top + rows))))
        strip = strip.reduce(factor)
        if out is None:
            out = Image.new(strip.mode, (-(-width // factor), -(-height // factor)))
        out.paste(strip, (0, top // factor))
    assert out is not None
    return out, (0, 0, width / factor, height / factor)


def _reducible(image: Image.Image) -> Image.Image:
    """Convert one strip to a mode `Image.reduce` accepts, keeping transparency."""
    mode, transparency = image.mode, image.info.get("transparency")
    if mode.startswith("I"):  # 16-bit greyscale: scale to 8 bits; convert("L") alone clips everything to white
        grey = image if mode == "I" else image.convert("I")
        out = grey.point(lambda value: value / 257).convert("L")
        if isinstance(transparency, int):
            alpha = ImageMath.lambda_eval(lambda args: (args["g"] != transparency) * 255, g=grey)
            out.putalpha(alpha.convert("L"))
        return out
    if transparency is not None:
        return image.convert("LA" if mode == "L" else "RGBA")
    if mode in ("L", "LA", "RGB", "RGBA", "CMYK"):
        return image
    if mode == "1":
        return image.convert("L")
    return image.convert("RGBA" if mode in ("PA", "La", "RGBa") else "RGB")


def _srgb(image: Image.Image, icc: bytes | None) -> Image.Image:
    """Convert to sRGB RGB or RGBA; a broken or mismatched profile falls back to a plain conversion."""
    alpha = image.getchannel("A") if image.mode in ("LA", "RGBA") else None
    base = image.convert(image.mode[:-1]) if alpha is not None else image
    rgb = None
    if icc:
        try:
            source = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            rgb = ImageCms.profileToProfile(base, source, ImageCms.createProfile("sRGB"), outputMode="RGB")
        except (OSError, ValueError, TypeError, ImageCms.PyCMSError):
            rgb = None
    if rgb is None:
        rgb = base if base.mode == "RGB" else base.convert("RGB")
    if alpha is not None:
        rgb.putalpha(alpha)
    return rgb


def process_avatar(data: bytes) -> ProcessedImage:
    """Decode, center-crop, and emit the two fixed square avatar variants."""
    base = process_image(data)
    with Image.open(io.BytesIO(base.lg)) as source:
        edge = min(source.size)
        left = (source.width - edge) // 2
        top = (source.height - edge) // 2
        square = source.crop((left, top, left + edge, top + edge))
        lg = square.resize((192, 192), Image.Resampling.LANCZOS)
        sm = square.resize((96, 96), Image.Resampling.LANCZOS)
        lg_bytes, sm_bytes = _webp(lg, LG_QUALITY), _webp(sm, SM_QUALITY)
    return ProcessedImage(lg_bytes, sm_bytes, 192, 192, hashlib.sha256(lg_bytes).digest())


def _webp(image: Image.Image, quality: int) -> bytes:
    out = io.BytesIO()
    # No exif=, icc_profile= or xmp= arguments: the saved file carries pixels only.
    image.save(out, "WEBP", quality=quality, method=4)
    return out.getvalue()


def store_image(assets: MediaAssets, store: MediaStore, image: ProcessedImage) -> uuid.UUID:
    """Write the asset row first, so every stored object has a row the sweep can find."""
    asset_id = uuid.uuid4()
    assets.create_media_asset(asset_id, image.width, image.height, len(image.lg) + len(image.sm), image.sha256)
    store.put(media_key(asset_id, "lg"), image.lg, CONTENT_TYPE)
    store.put(media_key(asset_id, "sm"), image.sm, CONTENT_TYPE)
    return asset_id


def sweep(
    assets: MediaAssets, store: MediaStore, stopping: Callable[[], bool] = lambda: False
) -> tuple[int, int]:
    """Remove a bounded batch of expired assets: objects first, then the row.

    Returns (selected, removed). Stops between assets once `stopping()` is true; the
    unprocessed assets keep their claims and a later sweep retries them.
    """
    selected = assets.expired_media_assets(SWEEP_LIMIT)
    removed = 0
    for asset_id in selected:
        if stopping():
            break
        try:
            for variant in VARIANTS:
                store.delete(media_key(asset_id, variant))
        except Exception as exc:
            logger.warning("media.sweep.object_delete_failed: %s %s", asset_id, type(exc).__name__)
            continue  # keep the row so the next sweep retries
        assets.delete_media_asset(asset_id)
        removed += 1
    return len(selected), removed


def sweep_backlog(
    assets: MediaAssets,
    store: MediaStore,
    max_batches: int = SWEEP_MAX_BATCHES,
    stopping: Callable[[], bool] = lambda: False,
) -> int:
    """Sweep batches while they make progress, up to max_batches. Returns assets removed."""
    total = 0
    for _ in range(max_batches):
        if stopping():
            break
        _selected, removed = sweep(assets, store, stopping)
        total += removed
        if removed == 0:  # an empty batch, or every delete failed
            break
    return total


class MediaSweeper:
    """Runs sweep_backlog in a worker thread every interval, from the app lifespan."""

    def __init__(
        self,
        assets: MediaAssets,
        store: MediaStore,
        *,
        interval: float = SWEEP_INTERVAL_SECONDS,
        first_delay: float = SWEEP_FIRST_DELAY_SECONDS,
        run: Callable[..., object] = sweep_backlog,
    ):
        self.assets, self.store = assets, store
        self.interval, self.first_delay, self.run = interval, first_delay, run
        self._wake = asyncio.Event()
        self._stopping = threading.Event()  # read by the worker thread between assets and batches
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="media-sweeper")

    async def _loop(self) -> None:
        delay = self.first_delay
        while not self._stopping.is_set():
            try:
                await asyncio.wait_for(self._wake.wait(), delay)
                return
            except TimeoutError:
                pass
            delay = self.interval
            try:
                await asyncio.to_thread(self.run, self.assets, self.store, stopping=self._stopping.is_set)
            except Exception as exc:
                logger.warning("media.sweep.unavailable: %s", type(exc).__name__)

    async def stop(self) -> None:
        """Signal stop between assets or batches and wait for the worker to return."""
        if self._task is None:
            return
        self._stopping.set()
        self._wake.set()
        await self._task  # The caller must not close the stores while the worker is using them.
        self._task = None
