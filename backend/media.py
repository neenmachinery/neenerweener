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

from PIL import Image, ImageCms, ImageOps

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_PIXELS = 50_000_000
MAX_SIDE = 12_000
LG_EDGE, LG_QUALITY = 2048, 82
SM_EDGE, SM_QUALITY = 800, 80
SWEEP_LIMIT = 20
SWEEP_MAX_BATCHES = 10  # per periodic run, so a stuck bucket cannot keep one run going forever
SWEEP_INTERVAL_SECONDS = 600
SWEEP_FIRST_DELAY_SECONDS = 60
SWEEP_STOP_TIMEOUT_SECONDS = 10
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


class S3MediaStore:
    def __init__(self, config: MediaConfig):
        import boto3
        from botocore.config import Config

        self.bucket = config.MEDIA_BUCKET
        self.client = boto3.client(
            "s3",
            endpoint_url=config.MEDIA_ENDPOINT,
            region_name=config.MEDIA_REGION,
            aws_access_key_id=config.MEDIA_ACCESS_KEY_ID,
            aws_secret_access_key=config.MEDIA_SECRET_ACCESS_KEY,
            config=Config(
                s3={"addressing_style": "virtual"},  # Railway buckets use virtual-hosted URLs
                connect_timeout=5,
                read_timeout=30,
                retries={"max_attempts": 3, "mode": "standard"},
            ),
        )

    def put(self, key: str, data: bytes, content_type: str) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type)

    def get(self, key: str) -> bytes:
        from botocore.exceptions import ClientError

        try:
            return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                raise MediaNotFound(key) from exc
            raise

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)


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
            ImageOps.exif_transpose(source, in_place=True)  # in place: no second full-size copy
            image = _srgb(source)
            lg = image.resize(fit(*image.size, LG_EDGE), Image.Resampling.LANCZOS)
            sm = lg.resize(fit(*lg.size, SM_EDGE), Image.Resampling.LANCZOS)
            lg_bytes, sm_bytes = _webp(lg, LG_QUALITY), _webp(sm, SM_QUALITY)
    except UnsupportedImage:
        raise
    except Exception as exc:  # any decode failure is the client's bad input
        raise UnsupportedImage from exc
    return ProcessedImage(lg_bytes, sm_bytes, lg.width, lg.height, hashlib.sha256(lg_bytes).digest())


def _srgb(image: Image.Image) -> Image.Image:
    mode = "RGBA" if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info else "RGB"
    icc = image.info.get("icc_profile")
    if icc:
        source = ImageCms.ImageCmsProfile(io.BytesIO(icc))
        if image.mode not in ("RGB", "RGBA", "CMYK", "L"):
            image = image.convert(mode)
        return ImageCms.profileToProfile(image, source, ImageCms.createProfile("sRGB"), outputMode=mode)
    return image if image.mode == mode else image.convert(mode)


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
        self._stopping = threading.Event()  # read by the worker thread between batches
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="media-sweeper")

    async def _loop(self) -> None:
        delay = self.first_delay
        while True:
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

    async def stop(self, timeout: float = SWEEP_STOP_TIMEOUT_SECONDS) -> None:
        """Let an in-flight batch finish (up to timeout), then end the loop."""
        if self._task is None:
            return
        self._stopping.set()
        self._wake.set()
        try:
            await asyncio.wait_for(asyncio.shield(self._task), timeout)
        except TimeoutError:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
