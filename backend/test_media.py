import asyncio
import concurrent.futures
import io
import json
import logging
import re
import struct
import threading
import time
import uuid
import zlib
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from PIL import ExifTags, Image, ImageChops, ImageCms, ImageFile, ImageStat
from sqlalchemy import delete, event, insert, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError

import app
from auth import hash_password
from machine_auth import Principal, machine_auth_tokens
import media
from media import (
    MAX_UPLOAD_BYTES,
    SWEEP_LIMIT,
    MediaConfig,
    MediaSweeper,
    MemoryMediaStore,
    S3MediaStore,
    fit,
    process_avatar,
    process_image,
    sweep,
    sweep_backlog,
)
from test_machine_auth import challenge_and_token, key_pair, machine_app  # noqa: F401 -- shared fixtures
from timeline import (
    InvalidAttachment,
    TimelineStore,
    media_assets,
    media_sweep_claims,
    site_profile,
    timeline_entries,
    timeline_entry_media,
)

MEDIA_ENV = {
    "MEDIA_BUCKET": "fake-bucket",
    "MEDIA_ENDPOINT": "https://storage.invalid",
    "MEDIA_REGION": "auto",
    "MEDIA_ACCESS_KEY_ID": "fake-access-id",
    "MEDIA_SECRET_ACCESS_KEY": "fake-secret-Zq9",
}
KEY = re.compile(r"media/([0-9a-f-]{36})/(lg|sm)\.webp")


class FakeAssets:
    """Asset rows in memory, plus what readiness needs."""

    def __init__(self):
        self.rows = {}

    def create_media_asset(self, asset_id, width, height, byte_size, sha256):
        self.rows[asset_id] = {"width": width, "height": height, "byte_size": byte_size, "sha256": sha256}

    def expired_media_assets(self, limit):
        return []

    def delete_media_asset(self, asset_id):
        self.rows.pop(asset_id, None)

    def schema_revisions(self):
        return app.EXPECTED_SCHEMA_REVISIONS

    def close(self):
        pass


@pytest.fixture
def uploads(monkeypatch):
    store, assets = MemoryMediaStore(), FakeAssets()
    monkeypatch.setattr(app, "media_store", store, raising=False)
    monkeypatch.setattr(app, "timeline_store", assets)
    app.app.dependency_overrides[app.require_timeline_create] = lambda: app.Access(Principal("browser-admin", None))
    try:
        yield TestClient(app.app, base_url="http://127.0.0.1"), store, assets
    finally:
        app.app.dependency_overrides.clear()


def encode(image, fmt, **kwargs):
    out = io.BytesIO()
    image.save(out, fmt, **kwargs)
    return out.getvalue()


def two_tone(size=(40, 20), mode="RGB"):
    """Left half red, right half blue."""
    image = Image.new(mode, size, "blue")
    image.paste("red", (0, 0, size[0] // 2, size[1]))
    return image


def oriented_three_tone_jpeg():
    image = Image.new("RGB", (240, 120), "blue")
    image.paste("red", (0, 0, 80, 120))
    image.paste("green", (80, 0, 160, 120))
    exif = Image.Exif()
    exif[ExifTags.Base.Orientation] = 6
    return encode(image, "JPEG", quality=95, subsampling=0, exif=exif.tobytes())


def gps_jpeg(description="fixture"):
    exif = Image.Exif()
    exif[ExifTags.Base.Orientation] = 6
    exif[ExifTags.Base.ImageDescription] = description
    exif[ExifTags.IFD.GPSInfo] = {
        ExifTags.GPS.GPSLatitudeRef: "N",
        ExifTags.GPS.GPSLatitude: (12.0, 34.0, 56.0),
    }
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    data = encode(two_tone(), "JPEG", exif=exif.tobytes(), icc_profile=icc, xmp=b"<x:xmpmeta>fixture</x:xmpmeta>")
    assert b"Exif" in data and b"xmpmeta" in data and b"ICC_PROFILE" in data
    return data


def riff_chunks(data):
    assert data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    chunks, offset = [], 12
    while offset < len(data):
        fourcc, size = data[offset : offset + 4], struct.unpack("<I", data[offset + 4 : offset + 8])[0]
        chunks.append(fourcc)
        offset += 8 + size + (size & 1)
    return chunks


def png_header(width, height):
    """A valid PNG stream that claims `width` x `height` but carries almost no pixel data."""

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"\0" * 64)) + chunk(b"IEND", b"")


def post(client, data, **headers):
    return client.post("/api/admin/media", content=data, headers=headers)


def stored(store, response):
    asset_id = uuid.UUID(response.json()["id"])
    return {variant: store.get(f"media/{asset_id}/{variant}.webp") for variant in ("lg", "sm")}


def test_avatar_is_oriented_center_cropped_to_fixed_square_variants_and_stripped():
    image = process_avatar(oriented_three_tone_jpeg())
    assert (image.width, image.height) == (192, 192)
    for data, size in ((image.lg, 192), (image.sm, 96)):
        assert not {b"EXIF", b"XMP ", b"ICCP"} & set(riff_chunks(data))
        with Image.open(io.BytesIO(data)) as decoded:
            assert decoded.format == "WEBP"
            assert decoded.size == (size, size)
            assert not decoded.getexif()
            pixels = decoded.convert("RGB")
            samples = [pixels.getpixel((size // 2, round(size * fraction))) for fraction in (.05, .25, .5, .75, .95)]
            assert samples[0][0] > 180 and samples[0][1] < 80 and samples[0][2] < 80
            assert all(color[1] > color[0] * 1.5 and color[1] > color[2] * 1.5 for color in samples[1:4])
            assert samples[4][2] > 180 and samples[4][0] < 80 and samples[4][1] < 80


def test_jpeg_is_stripped_rotated_and_stored_under_server_keys(uploads):
    client, store, assets = uploads
    response = post(client, gps_jpeg(), **{"Content-Type": "image/png"})

    assert response.status_code == 201
    body = response.json()
    asset_id = uuid.UUID(body["id"])
    assert asset_id.version == 4
    assert body == {"id": str(asset_id), "width": 20, "height": 40}
    assert sorted(store.objects) == [f"media/{asset_id}/lg.webp", f"media/{asset_id}/sm.webp"]
    assert {content_type for _data, content_type in store.objects.values()} == {"image/webp"}
    for data in stored(store, response).values():
        assert not {b"EXIF", b"XMP ", b"ICCP"} & set(riff_chunks(data))
        with Image.open(io.BytesIO(data)) as image:
            assert image.format == "WEBP"
            assert image.size == (20, 40)
            assert not image.getexif()
            rgb = image.convert("RGB")
            top, bottom = rgb.getpixel((10, 5)), rgb.getpixel((10, 35))
            assert top[0] > 200 and top[2] < 60, "orientation 6 puts the red half on top"
            assert bottom[2] > 200 and bottom[0] < 60
    row = assets.rows[asset_id]
    lg, sm = stored(store, response).values()
    assert row["byte_size"] == len(lg) + len(sm)
    assert (row["width"], row["height"]) == (20, 40)


def test_png_alpha_is_kept_and_large_images_get_two_sizes(uploads):
    client, store, _assets = uploads
    image = Image.new("RGBA", (3000, 1500), (0, 255, 0, 255))
    image.paste((0, 0, 0, 0), (0, 0, 1500, 1500))
    response = post(client, encode(image, "PNG"))

    assert response.status_code == 201
    assert (response.json()["width"], response.json()["height"]) == (2048, 1024)
    variants = stored(store, response)
    with Image.open(io.BytesIO(variants["lg"])) as lg, Image.open(io.BytesIO(variants["sm"])) as sm:
        assert lg.mode == "RGBA" and lg.size == (2048, 1024)
        assert sm.size == (800, 400)
        assert lg.getpixel((10, 10))[3] == 0
        assert lg.getpixel((2000, 10))[3] == 255


def test_small_images_are_not_upscaled(uploads):
    client, store, _assets = uploads
    response = post(client, encode(two_tone((30, 10)), "WEBP"))
    assert response.status_code == 201
    with Image.open(io.BytesIO(stored(store, response)["sm"])) as sm:
        assert sm.size == (30, 10)


SRGB_ICC = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


def large_p_png_with_trns_and_icc(size):
    image = Image.new("P", size, 1)
    image.putpalette([0, 0, 0, 0, 200, 0] + [0] * 762)
    image.paste(0, (0, 0, size[0] // 2, size[1]))
    return encode(image, "PNG", transparency=0, icc_profile=SRGB_ICC)


def large_rgba_png_with_icc(size):
    image = Image.new("RGBA", size, (0, 200, 0, 255))
    image.paste((0, 0, 0, 0), (0, 0, size[0] // 2, size[1]))
    return encode(image, "PNG", icc_profile=SRGB_ICC)


def large_lossless_webp(size):
    image = Image.new("RGBA", size, (0, 200, 0, 255))
    image.paste((0, 0, 0, 0), (0, 0, size[0] // 2, size[1]))
    return encode(image, "WEBP", lossless=True, quality=0, method=0)


def largest_image_made_by(monkeypatch, fn, *args):
    """Run `fn` and return the pixel count of the largest image Pillow built through `Image._new`.

    In Pillow 13 crop, convert, reduce, transpose, resize and ImageCms transforms go through `_new`; the
    decode does not, and neither do in-place core operations such as `exif_transpose(in_place=True)`.
    So this is a guard against the copies we know about, not a full memory measurement; callers also
    assert a lower bound so that a spy which sees nothing fails instead of passing vacuously.
    """
    largest = [0]
    real = Image.Image._new

    def spy(self, im):
        largest[0] = max(largest[0], im.size[0] * im.size[1])
        return real(self, im)

    monkeypatch.setattr(Image.Image, "_new", spy)
    result = fn(*args)
    monkeypatch.undo()
    return largest[0], result


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(large_p_png_with_trns_and_icc, id="p-png-trns-icc"),
        pytest.param(large_rgba_png_with_icc, id="rgba-png-icc"),
        pytest.param(large_lossless_webp, id="lossless-webp"),
    ],
)
def test_large_uploads_are_shrunk_before_any_full_size_copy(monkeypatch, make):
    size = (8000, 3000)
    largest, result = largest_image_made_by(monkeypatch, process_image, make(size))

    # Before the fix, convert/profileToProfile made full-size RGBA copies (24 Mpx here).
    assert largest <= size[0] * size[1] // 6
    assert largest >= (size[0] // 3) * (size[1] // 3)  # the spy saw at least the 3x-reduced image
    assert (result.width, result.height) == (2048, 768)
    with Image.open(io.BytesIO(result.lg)) as lg:
        assert lg.mode == "RGBA" and lg.size == (2048, 768)
        assert lg.getpixel((10, 10))[3] == 0
        r, g, b, a = lg.getpixel((2000, 10))
        assert a == 255 and abs(g - 200) <= 3 and r <= 3 and b <= 3


def oriented_reference(image, orientation):
    """The expected lg variant, computed the slow way on the full-size image."""
    rotated = image.transpose(ORIENTATIONS[orientation])
    return rotated.resize(fit(*rotated.size, 2048), Image.Resampling.LANCZOS)


ORIENTATIONS = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


@pytest.fixture(scope="module")
def oriented_source():
    # Odd size, so the 2x reduction ends in a partial pixel; distinct quadrants catch a wrong rotation.
    image = Image.new("RGB", (4501, 2201), "blue")
    image.paste("red", (0, 0, 1500, 1100))
    image.paste("green", (1500, 0, 4501, 1100))
    image.paste("white", (0, 1100, 1500, 2201))
    return image


@pytest.mark.parametrize("orientation", sorted(ORIENTATIONS))
def test_large_oriented_png_matches_rotating_then_resizing(oriented_source, orientation):
    """A correctness test: the memory guard above cannot see main's in-place exif_transpose copy."""
    exif = Image.Exif()
    exif[ExifTags.Base.Orientation] = orientation
    result = process_image(encode(oriented_source, "PNG", exif=exif.tobytes()))
    expected = oriented_reference(oriented_source, orientation)

    assert (result.width, result.height) == expected.size
    with Image.open(io.BytesIO(result.lg)) as lg:
        assert lg.size == expected.size
        difference = ImageStat.Stat(ImageChops.difference(lg.convert("RGB"), expected)).mean
        assert max(difference) < 3, difference


def decoded(result):
    with Image.open(io.BytesIO(result.lg)) as lg:
        return lg.convert("RGBA").getpixel((lg.width // 2, lg.height // 2))


def test_16_bit_grey_png_keeps_its_tone():
    data = encode(Image.new("I;16", (64, 32), 0x8080), "PNG")
    with Image.open(io.BytesIO(data)) as check:
        assert check.mode.startswith("I")
    r, g, b, a = decoded(process_image(data))
    assert all(abs(channel - 128) <= 2 for channel in (r, g, b)) and a == 255


def test_16_bit_grey_png_keeps_its_transparent_value():
    image = Image.new("I;16", (64, 32), 0x8080)
    image.paste(Image.new("I;16", (32, 32), 1000), (0, 0))  # paste(int) byte-swaps I;16 values
    result = process_image(encode(image, "PNG", transparency=1000))
    with Image.open(io.BytesIO(result.lg)) as lg:
        assert lg.mode == "RGBA"
        assert lg.getpixel((5, 16))[3] == 0
        assert lg.getpixel((60, 16))[3] == 255 and abs(lg.getpixel((60, 16))[0] - 128) <= 2


def cmyk_jpeg_with_rgb_profile():
    return encode(Image.new("CMYK", (40, 20), (0, 255, 255, 0)), "JPEG", quality=95, icc_profile=SRGB_ICC)


@pytest.mark.parametrize(
    ("data", "colour"),
    [
        pytest.param(lambda: encode(Image.new("RGB", (40, 20), "blue"), "PNG", icc_profile=b"junk" * 64), (0, 0, 255), id="garbage"),
        pytest.param(lambda: encode(Image.new("L", (40, 20), 128), "PNG", icc_profile=SRGB_ICC), (128, 128, 128), id="grey-srgb"),
        pytest.param(cmyk_jpeg_with_rgb_profile, (255, 0, 0), id="cmyk-rgb-profile"),
    ],
)
def test_broken_or_mismatched_icc_profile_falls_back_to_plain_conversion(data, colour):
    r, g, b, a = decoded(process_image(data()))
    assert all(abs(got - want) <= 8 for got, want in zip((r, g, b), colour, strict=True)) and a == 255


def animated_webp():
    frames = [Image.new("RGB", (8, 8), color) for color in ("red", "blue")]
    return encode(frames[0], "WEBP", save_all=True, append_images=frames[1:], duration=100)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(lambda: encode(two_tone(), "GIF"), id="gif"),
        pytest.param(animated_webp, id="animated-webp"),
        pytest.param(lambda: b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', id="svg"),
        pytest.param(lambda: b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 64, id="heic"),
        pytest.param(lambda: gps_jpeg()[: len(gps_jpeg()) // 2], id="truncated-jpeg"),
        pytest.param(lambda: png_header(16, 16) + b"<html><script>alert(1)</script></html>", id="png-html-polyglot"),
        pytest.param(lambda: encode(two_tone(), "TIFF"), id="tiff"),
        pytest.param(lambda: b"", id="empty"),
    ],
)
def test_unsupported_bytes_are_rejected(uploads, data):
    client, store, assets = uploads
    response = post(client, data(), **{"Content-Type": "image/jpeg"})
    assert response.status_code == 422
    assert response.json() == {"detail": "unsupported image"}
    assert store.objects == {} and assets.rows == {}


@pytest.mark.parametrize("size", [(7200, 7100), (12_001, 10)], ids=["51-megapixels", "wide"])
def test_oversized_dimensions_are_rejected_before_decoding(uploads, monkeypatch, size):
    client, store, _assets = uploads
    decoded = []
    original_load = ImageFile.ImageFile.load

    def recording_load(self):
        decoded.append(self.size)
        return original_load(self)

    monkeypatch.setattr(ImageFile.ImageFile, "load", recording_load)
    response = post(client, png_header(*size))
    assert response.status_code == 422
    assert response.json() == {"detail": "unsupported image"}
    assert decoded == []
    assert store.objects == {}


def test_body_size_is_capped_by_header_and_by_stream(uploads):
    client, store, _assets = uploads
    lying = post(client, b"\0" * (MAX_UPLOAD_BYTES + 1), **{"Content-Length": "100"})
    declared = post(client, b"\0", **{"Content-Length": str(MAX_UPLOAD_BYTES + 1)})
    missing = client.post("/api/admin/media", content=iter([encode(two_tone(), "PNG")]))

    assert (lying.status_code, lying.json()) == (413, {"detail": "request too large"})
    assert (declared.status_code, declared.json()) == (413, {"detail": "request too large"})
    assert (missing.status_code, missing.json()) == (411, {"detail": "length required"})
    assert store.objects == {}


def test_bucket_errors_are_503_without_details(uploads, caplog):
    client, store, _assets = uploads

    def broken_put(*_args):
        raise RuntimeError("https://fake-secret.invalid")

    store.put = broken_put
    caplog.clear()
    response = post(client, encode(two_tone(), "PNG"))
    assert (response.status_code, response.json()) == (503, {"detail": "media unavailable"})
    assert "fake-secret" not in caplog.text


def test_logs_have_one_access_event_and_no_filename_or_exif(uploads, caplog):
    client, _store, _assets = uploads
    caplog.set_level(logging.INFO)
    caplog.clear()
    response = post(
        client,
        gps_jpeg("secret-exif-text"),
        **{"Content-Disposition": 'attachment; filename="secret-name.jpg"', "Content-Type": "image/x-secret-type"},
    )
    assert response.status_code == 201
    requests = [record for record in caplog.records if record.getMessage() == "request"]
    assert len(requests) == 1
    assert (requests[0].method, requests[0].route, requests[0].status) == ("POST", "/api/admin/media", 201)
    for secret in ("secret-name", "secret-exif-text", "secret-type", "12.0", "xmpmeta"):
        assert secret not in caplog.text


def test_one_decode_at_a_time_and_waiters_hold_no_thread(uploads, monkeypatch):
    _client, _store, _assets = uploads
    active, peak, lock = [0], [0], threading.Lock()
    original = app.process_image

    def slow_process(data):
        # Counts threads inside the decode call, so an upload that waits inside a thread counts too.
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        try:
            time.sleep(0.2)
            return original(data)
        finally:
            with lock:
                active[0] -= 1

    monkeypatch.setattr(app, "process_image", slow_process)
    data = encode(two_tone(), "PNG")
    statuses = []
    with TestClient(app.app, base_url="http://127.0.0.1") as client:  # one event loop for all three uploads
        threads = [threading.Thread(target=lambda: statuses.append(post(client, data).status_code)) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
    assert statuses == [201, 201, 201]
    assert peak[0] == 1


def test_upload_response_does_not_wait_for_a_slow_sweep(uploads, monkeypatch):
    client, _store, _assets = uploads
    release, swept, swept_at_response = threading.Event(), [], []

    def slow_sweep(_assets, _store):
        release.wait(5)
        swept.append(time.monotonic())

    monkeypatch.setattr(app, "sweep", slow_sweep)
    monkeypatch.setattr(app, "_media_sweep_due", 0.0)
    data = encode(two_tone(), "PNG")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/admin/media",
        "raw_path": b"/api/admin/media",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"127.0.0.1"), (b"content-length", str(len(data)).encode())],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 80),
    }
    messages = []

    async def receive():
        return {"type": "http.request", "body": data, "more_body": False}

    async def send(message):
        messages.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            swept_at_response.extend(swept)  # what the sweep had finished when the client got the full response
            release.set()

    asyncio.run(app.app(scope, receive, send))
    assert messages[0]["status"] == 201
    assert swept_at_response == [] and len(swept) == 1, "the sweep runs only after the response is sent"

    assert post(client, data).status_code == 201
    assert len(swept) == 1, "at most one sweep per interval per process"


class ExpiredAssets(FakeAssets):
    """Every row is expired; batches come back oldest first, like the real store."""

    def __init__(self, count):
        super().__init__()
        self.rows = {uuid.uuid4(): {} for _ in range(count)}
        self.batches = []

    def expired_media_assets(self, limit):
        batch = list(self.rows)[:limit]
        self.batches.append(len(batch))
        return batch


def test_sweep_backlog_drains_full_batches_up_to_the_cap():
    assets = ExpiredAssets(2 * SWEEP_LIMIT + 3)
    assert sweep_backlog(assets, MemoryMediaStore()) == 2 * SWEEP_LIMIT + 3
    assert assets.batches == [SWEEP_LIMIT, SWEEP_LIMIT, 3, 0] and assets.rows == {}

    assets = ExpiredAssets(5 * SWEEP_LIMIT)
    assert sweep_backlog(assets, MemoryMediaStore(), max_batches=2) == 2 * SWEEP_LIMIT
    assert assets.batches == [SWEEP_LIMIT, SWEEP_LIMIT], "one run stops at max_batches"

    assets = ExpiredAssets(5 * SWEEP_LIMIT)
    assert sweep_backlog(assets, MemoryMediaStore(), stopping=lambda: True) == 0
    assert assets.batches == [], "shutdown stops the run between batches"


def test_sweep_backlog_keeps_going_through_short_batches_that_make_progress():
    class RetriesOnly(ExpiredAssets):
        def expired_media_assets(self, limit):
            return super().expired_media_assets(limit // 2)  # as after an outage: only retried claims come back

    assets = RetriesOnly(3 * SWEEP_LIMIT)
    assert sweep_backlog(assets, MemoryMediaStore(), max_batches=4) == 2 * SWEEP_LIMIT
    assert assets.batches == [SWEEP_LIMIT // 2] * 4, "a short batch that removed something does not end the run"


def test_sweep_stops_between_assets_once_stopping():
    assets = ExpiredAssets(SWEEP_LIMIT)
    store = MemoryMediaStore()
    deleted = []
    original_delete = store.delete

    def delete(key):
        deleted.append(key)
        original_delete(key)

    store.delete = delete
    assert sweep(assets, store, stopping=lambda: len(deleted) >= 4) == (SWEEP_LIMIT, 2)
    assert len(deleted) == 4 and len(assets.rows) == SWEEP_LIMIT - 2


def test_sweep_backlog_stops_when_a_full_batch_makes_no_progress(caplog):
    assets = ExpiredAssets(SWEEP_LIMIT)
    store = MemoryMediaStore()

    def failing_delete(key):
        raise RuntimeError("bucket down")

    store.delete = failing_delete
    with caplog.at_level(logging.WARNING, logger="media"):
        assert sweep_backlog(assets, store) == 0
    assert assets.batches == [SWEEP_LIMIT]
    failures = [r.getMessage() for r in caplog.records if "object_delete_failed" in r.getMessage()]
    assert len(failures) == SWEEP_LIMIT
    assert {failure.split()[1] for failure in failures} == {str(asset_id) for asset_id in assets.rows}, (
        "each failure names its asset"
    )


def test_media_sweeper_runs_every_interval_survives_errors_and_stops():
    calls = []

    def run(assets, store, stopping):
        calls.append((assets, store, stopping()))
        if len(calls) == 2:
            raise RuntimeError("database down")

    async def scenario():
        sweeper = MediaSweeper("assets", "store", interval=0.01, first_delay=0.01, run=run)
        sweeper.start()
        for _ in range(500):
            if len(calls) >= 4:
                break
            await asyncio.sleep(0.01)
        await sweeper.stop()
        stopped_at = len(calls)
        await asyncio.sleep(0.05)
        return stopped_at

    stopped_at = asyncio.run(scenario())
    assert stopped_at >= 4, "the loop keeps going after a failed run"
    assert len(calls) == stopped_at, "no run after stop"
    assert calls[0] == ("assets", "store", False)


def test_media_sweeper_waits_before_the_first_run_and_joins_the_worker_on_stop():
    started, release = threading.Event(), threading.Event()
    stopped = []

    def slow_run(_assets, _store, stopping):
        started.set()
        stopped.append(release.wait(30) and stopping())

    async def scenario():
        idle = MediaSweeper(None, None, first_delay=60, run=slow_run)
        idle.start()
        await asyncio.sleep(0.02)
        await asyncio.wait_for(idle.stop(), 10)
        assert not started.is_set(), "nothing runs before the first delay"

        busy = MediaSweeper(None, None, first_delay=0, run=slow_run)
        busy.start()
        worker = busy._task
        shutdown = None
        try:
            assert await asyncio.wait_for(asyncio.to_thread(started.wait, 10), 10), "worker did not start"
            shutdown = asyncio.create_task(busy.stop())
            # Wait past the old 10 s cutoff without cancelling the shutdown task.
            done, _ = await asyncio.wait({shutdown}, timeout=12)
            assert not done, "stop returned while the worker was still running"
            release.set()
            await asyncio.wait_for(shutdown, 10)
            assert stopped == [True], "stop signals the worker and waits for it to finish"
        finally:
            release.set()
            tasks = [task for task in (worker, shutdown) if task is not None]
            for task in tasks:
                task.cancel()
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 10)

    asyncio.run(scenario())


def test_lifespan_starts_the_sweeper_only_with_media_and_a_database(monkeypatch):
    events = []

    class RecordingSweeper:
        def __init__(self, assets, store):
            events.append(("init", assets, store))

        def start(self):
            events.append("start")

        async def stop(self):
            events.append("stop")

    monkeypatch.setattr(app, "MediaSweeper", RecordingSweeper)
    store, assets = MemoryMediaStore(), FakeAssets()
    monkeypatch.setattr(app, "media_store", store)
    monkeypatch.setattr(app, "timeline_store", assets)
    with TestClient(app.app):
        assert events == [("init", assets, store), "start"]
    assert events[-1] == "stop"

    events.clear()
    monkeypatch.setattr(app, "media_store", None)
    with TestClient(app.app):
        pass
    assert events == [], "no sweeper without media storage"


def test_upload_requires_authentication():
    response = TestClient(app.app).post("/api/admin/media", content=encode(two_tone(), "PNG"))
    assert (response.status_code, response.json()) == (401, {"detail": "authentication required"})


def ready_app(monkeypatch, env):
    for name in MEDIA_ENV:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(app, "timeline_store", FakeAssets())
    monkeypatch.setattr(app, "media_store", None, raising=False)
    monkeypatch.setenv("ADMIN_ORIGIN", "http://127.0.0.1")
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", hash_password("fixture-password"))
    monkeypatch.setenv("RATE_LIMIT_KEY", "r" * 32)
    app.app.dependency_overrides[app.require_timeline_create] = lambda: app.Access(Principal("browser-admin", None))
    return TestClient(app.app, base_url="http://127.0.0.1")


def test_unset_media_disables_uploads_but_stays_ready(monkeypatch):
    try:
        with ready_app(monkeypatch, {}) as client:
            readiness = client.get("/readyz")
            upload = post(client, encode(two_tone(), "PNG"))
            assert app.media_store is None
    finally:
        app.app.dependency_overrides.clear()
    assert (readiness.status_code, readiness.json()) == (200, {"status": "ok"})
    assert (upload.status_code, upload.json()) == (503, {"detail": "media unavailable"})


@pytest.mark.parametrize("missing", ["MEDIA_SECRET_ACCESS_KEY", "MEDIA_ENDPOINT"])
def test_partial_media_config_is_not_ready_and_names_only_missing_variables(monkeypatch, caplog, missing):
    env = {name: value for name, value in MEDIA_ENV.items() if name != missing}
    caplog.clear()
    try:
        with ready_app(monkeypatch, env) as client:
            readiness = client.get("/readyz")
            upload = post(client, encode(two_tone(), "PNG"))
    finally:
        app.app.dependency_overrides.clear()
    assert readiness.status_code == 503
    assert readiness.json() == {"status": "not_ready", "reason": "media configuration invalid"}
    assert upload.status_code == 503
    warnings = [record.getMessage() for record in caplog.records if missing in record.getMessage()]
    assert warnings, "startup must name the missing variable"
    for value in env.values():
        assert value not in caplog.text + readiness.text


def test_complete_config_builds_the_bucket_store_once_at_startup(monkeypatch):
    try:
        with ready_app(monkeypatch, MEDIA_ENV) as client:
            readiness = client.get("/readyz")
            store = app.media_store
    finally:
        app.app.dependency_overrides.clear()
    assert readiness.status_code == 200
    assert isinstance(store, S3MediaStore)
    assert store.bucket == "fake-bucket"
    assert store.client.meta.endpoint_url == "https://storage.invalid"
    assert store.client.meta.region_name == "auto"
    assert store.client.meta.config.s3["addressing_style"] == "virtual"


def test_upload_route_uses_startup_config_only(monkeypatch):
    store = MemoryMediaStore()
    try:
        client = ready_app(monkeypatch, MEDIA_ENV)
        monkeypatch.setattr(app, "media_store", store, raising=False)
        with client:
            startup_config = getattr(app.app.state, "media_config", None)

            def unexpected_reload(_cls):
                raise AssertionError("request paths must use startup-owned media config")

            monkeypatch.setattr(MediaConfig, "from_env", classmethod(unexpected_reload))
            upload = post(client, encode(two_tone(), "PNG"))
            readiness = client.get("/readyz")
    finally:
        app.app.dependency_overrides.clear()
    assert upload.status_code == 201
    assert readiness.status_code == 200
    assert len(store.objects) == 2
    assert startup_config.complete


def test_s3_store_maps_put_get_delete_to_the_bucket():
    from botocore.response import StreamingBody
    from botocore.stub import Stubber

    store = S3MediaStore(MediaConfig(**MEDIA_ENV))
    with Stubber(store.client) as writes, Stubber(store.read_client) as reads:
        writes.add_response(
            "put_object", {}, {"Bucket": "fake-bucket", "Key": "media/x/lg.webp", "Body": b"bytes", "ContentType": "image/webp"}
        )
        reads.add_response(
            "get_object",
            {"Body": StreamingBody(io.BytesIO(b"bytes"), 5)},
            {"Bucket": "fake-bucket", "Key": "media/x/lg.webp"},
        )
        writes.add_response("delete_object", {}, {"Bucket": "fake-bucket", "Key": "media/x/lg.webp"})
        store.put("media/x/lg.webp", b"bytes", "image/webp")
        assert store.get("media/x/lg.webp") == b"bytes"
        store.delete("media/x/lg.webp")
        writes.assert_no_pending_responses()
        reads.assert_no_pending_responses()


def test_s3_reads_fail_fast_and_writes_stay_patient():
    store = S3MediaStore(MediaConfig(**MEDIA_ENV))
    reads, writes = store.read_client.meta.config, store.client.meta.config
    assert (reads.connect_timeout, reads.read_timeout, reads.retries) == (3, 5, {"total_max_attempts": 2, "mode": "standard"})
    assert (writes.connect_timeout, writes.read_timeout, writes.retries) == (5, 30, {"total_max_attempts": 4, "mode": "standard"})
    for config in (reads, writes):
        assert config.s3 == {"addressing_style": "virtual"}


class InUseAssets(FakeAssets):
    def is_in_use(self, asset_id):
        return True


@pytest.fixture
def served(monkeypatch):
    """The public media route over an in-memory bucket, without Postgres."""
    store = MemoryMediaStore()
    asset_id = uuid.uuid4()
    store.put(f"media/{asset_id}/lg.webp", b"image", "image/webp")
    monkeypatch.setattr(app, "media_store", store)
    monkeypatch.setattr(app, "timeline_store", InUseAssets())
    return TestClient(app.app), store, f"/media/{asset_id}/lg.webp"


async def asgi_get(path):
    """One GET straight through the ASGI app on the running loop, as uvicorn would call it."""
    messages = []
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"host", b"testserver")], "client": ("127.0.0.1", 1), "server": ("testserver", 80),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    await app.app(scope, receive, send)
    start = next(m for m in messages if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return start["status"], {k.decode().lower(): v.decode() for k, v in start["headers"]}, body


def burst(paths):
    async def run():
        return await asyncio.gather(*(asgi_get(path) for path in paths))

    return asyncio.run(run())


def test_a_burst_over_the_cap_waits_for_a_slot_instead_of_failing(served, monkeypatch):
    _client, store, path = served
    active, peak, lock = [0], [0], threading.Lock()
    real_get = store.get

    def slow_get(key):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        return real_get(key)

    store.get = slow_get
    responses = burst([path] * (app.MEDIA_READ_CONCURRENCY + 8))
    assert [(status, body) for status, _headers, body in responses] == [(200, b"image")] * (app.MEDIA_READ_CONCURRENCY + 8)
    assert peak[0] <= app.MEDIA_READ_CONCURRENCY


def test_a_saturated_cap_fails_fast_with_503_and_retry_after(served, monkeypatch, caplog):
    _client, store, path = served
    monkeypatch.setattr(app, "MEDIA_READ_CONCURRENCY", 1)
    monkeypatch.setattr(app, "MEDIA_READ_WAIT_SECONDS", 0.05)
    entered, release = threading.Event(), threading.Event()
    calls = []
    real_get = store.get

    def stuck_get(key):
        calls.append(key)
        entered.set()
        release.wait(5)
        return real_get(key)

    store.get = stuck_get

    async def run():
        first = asyncio.create_task(asgi_get(path))
        await asyncio.to_thread(entered.wait, 5)
        started = time.monotonic()
        busy = await asgi_get(path)
        elapsed = time.monotonic() - started
        release.set()
        return await first, busy, elapsed

    caplog.clear()
    first, busy, elapsed = asyncio.run(run())
    assert first[0] == 200
    status, headers, body = busy
    assert (status, json.loads(body)) == (503, {"detail": "media unavailable"})
    assert headers["retry-after"] == "5"
    assert headers["cache-control"] == "no-cache"
    assert elapsed < 1
    assert len(calls) == 1, "the rejected request never reached the bucket"
    assert "media.serve.busy" in caplog.text


def test_media_read_errors_are_503_with_retry_after_and_release_the_slot(served, monkeypatch, caplog):
    from botocore.exceptions import ReadTimeoutError

    _client, store, path = served
    monkeypatch.setattr(app, "MEDIA_READ_CONCURRENCY", 1)
    monkeypatch.setattr(app, "MEDIA_READ_WAIT_SECONDS", 0.05)
    bucket = S3MediaStore(MediaConfig(**MEDIA_ENV))

    def slow(**_kwargs):
        raise ReadTimeoutError(endpoint_url="https://storage.invalid")

    monkeypatch.setattr(bucket.read_client, "get_object", slow)
    monkeypatch.setattr(app, "media_store", bucket)
    caplog.clear()

    async def sequence():
        failed = [await asgi_get(path) for _ in range(2)]
        app.media_store = store
        return failed, await asgi_get(path)

    failed, ok = asyncio.run(sequence())  # one loop, so the requests share one slot
    for status, headers, body in failed:
        assert (status, json.loads(body)) == (503, {"detail": "media unavailable"})
        assert headers["retry-after"] == "5"
    assert ok[0] == 200
    assert "media.serve.unavailable: ReadTimeoutError" in caplog.text
    assert "media.serve.busy" not in caplog.text, "a failed read gave its slot back"


# Postgres-backed: real auth, rate limits, asset rows, and the sweep.


@pytest.fixture
def media_db(machine_app, monkeypatch):  # noqa: F811
    store = MemoryMediaStore()
    monkeypatch.setattr(app, "media_store", store, raising=False)
    with app.timeline_store.engine.begin() as connection:
        connection.execute(delete(timeline_entry_media))
        connection.execute(update(site_profile).where(site_profile.c.id == 1).values(
            display_name="neenerweener", handle=None, avatar_asset_id=None
        ))
        connection.execute(delete(media_sweep_claims))
        connection.execute(delete(media_assets))
    yield machine_app, store
    with app.timeline_store.engine.begin() as connection:
        connection.execute(delete(timeline_entry_media))
        connection.execute(update(site_profile).where(site_profile.c.id == 1).values(
            display_name="neenerweener", handle=None, avatar_asset_id=None
        ))
        connection.execute(delete(media_sweep_claims))
        connection.execute(delete(media_assets))


def test_bearer_upload_stores_a_row_and_needs_timeline_create(media_db):
    (private, _public, machine_store, _secret), store = media_db
    client = TestClient(app.app, base_url="http://127.0.0.1")
    _challenge, token = challenge_and_token(client, private)
    headers = {"Authorization": f"Bearer {token.json()['access_token']}"}

    created = post(client, gps_jpeg(), **headers)
    assert created.status_code == 201
    with machine_store.engine.connect() as connection:
        row = connection.execute(select(media_assets)).mappings().one()
    assert str(row["id"]) == created.json()["id"]
    assert (row["width"], row["height"], row["alt_text"], row["detached_at"]) == (20, 40, "", None)
    assert row["byte_size"] == sum(len(data) for data, _type in store.objects.values())

    with machine_store.engine.begin() as connection:
        connection.execute(update(machine_auth_tokens).values(scopes=["timeline:read"]))
    denied = post(client, gps_jpeg(), **headers)
    assert (denied.status_code, denied.json()) == (403, {"detail": "insufficient scope"})


def test_profile_mutations_need_browser_csrf_reject_bearer_and_are_no_store(media_db, monkeypatch):
    (private, _public, _machine_store, _secret), _store = media_db
    bearer_client = TestClient(app.app, base_url="http://127.0.0.1")
    _challenge, token = challenge_and_token(bearer_client, private)
    bearer = {"Authorization": f"Bearer {token.json()['access_token']}"}
    denied_avatar = bearer_client.post(
        "/api/admin/profile/avatar", content=encode(two_tone(), "PNG"), headers=bearer
    )
    denied_patch = bearer_client.patch(
        "/api/admin/profile", headers=bearer, json={"display_name": "configured", "handle": "valid_handle"}
    )
    assert [(response.status_code, response.json()) for response in (denied_avatar, denied_patch)] == [
        (401, {"detail": "authentication required"}),
        (401, {"detail": "authentication required"}),
    ]

    monkeypatch.setenv("ADMIN_PASSWORD_HASH", hash_password("fixture-password"))
    client = TestClient(app.app, base_url="http://127.0.0.1")
    login = client.post(
        "/api/admin/login", headers={"Origin": "http://127.0.0.1"}, json={"password": "fixture-password"}
    )
    assert login.status_code == 204
    origin = {"Origin": "http://127.0.0.1"}
    no_csrf_avatar = client.post(
        "/api/admin/profile/avatar", content=encode(two_tone(), "PNG"), headers=origin
    )
    no_csrf_patch = client.patch(
        "/api/admin/profile", headers=origin, json={"display_name": "configured", "handle": "valid_handle"}
    )
    assert [(response.status_code, response.json()) for response in (no_csrf_avatar, no_csrf_patch)] == [
        (403, {"detail": "csrf validation failed"}),
        (403, {"detail": "csrf validation failed"}),
    ]

    csrf = client.get("/api/admin/session").json()["csrf_token"]
    mutation_headers = {**origin, "X-CSRF-Token": csrf}
    avatar = client.post(
        "/api/admin/profile/avatar", content=encode(two_tone(), "PNG"), headers=mutation_headers
    )
    patched = client.patch(
        "/api/admin/profile",
        headers=mutation_headers,
        json={"display_name": "configured", "handle": "valid_handle", "avatar_id": avatar.json()["id"]},
    )
    assert (avatar.status_code, patched.status_code) == (201, 200)
    assert patched.json() == {
        "display_name": "configured",
        "handle": "valid_handle",
        "avatar_id": avatar.json()["id"],
        "avatar_initial": "C",
    }
    assert avatar.headers["cache-control"] == patched.headers["cache-control"] == "no-store"


def test_browser_upload_needs_origin_and_csrf(media_db, monkeypatch):
    _machine, store = media_db
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", hash_password("fixture-password"))
    client = TestClient(app.app, base_url="http://127.0.0.1")
    login = client.post(
        "/api/admin/login", headers={"Origin": "http://127.0.0.1"}, json={"password": "fixture-password"}
    )
    assert login.status_code == 204
    csrf = client.get("/api/admin/session").json()["csrf_token"]
    data = encode(two_tone(), "PNG")

    no_csrf = post(client, data, Origin="http://127.0.0.1")
    wrong_origin = post(client, data, Origin="http://wrong.invalid", **{"X-CSRF-Token": csrf})
    allowed = post(client, data, Origin="http://127.0.0.1", **{"X-CSRF-Token": csrf})
    assert (no_csrf.status_code, no_csrf.json()) == (403, {"detail": "csrf validation failed"})
    assert wrong_origin.status_code == 403
    assert allowed.status_code == 201
    assert len(store.objects) == 2


def test_machine_uploads_are_limited_to_40_per_hour(media_db):
    (private, _public, _machine_store, _secret), _store = media_db
    client = TestClient(app.app, base_url="http://127.0.0.1")
    _challenge, token = challenge_and_token(client, private)
    headers = {"Authorization": f"Bearer {token.json()['access_token']}"}
    data = encode(Image.new("RGB", (2, 2)), "PNG")
    for _ in range(40):
        assert post(client, data, **headers).status_code == 201
    limited = post(client, data, **headers)
    assert limited.status_code == 429
    assert limited.headers["Retry-After"].isdigit()
    timeline = client.post("/api/admin/timeline", headers=headers, json={"body_markdown": "fixture"})
    assert timeline.status_code == 201, "uploads use their own limit, not the timeline create limit"


def test_profile_avatar_upload_sweeps_an_expired_staged_asset(media_db, monkeypatch):
    _machine, store = media_db
    expired = attachable(store, created_at=datetime.now(UTC) - timedelta(hours=25))
    monkeypatch.setattr(app, "_media_sweep_due", 0.0)
    app.app.dependency_overrides[app.require_browser_mutation] = lambda: app.Access(Principal("browser-admin", None))
    try:
        response = TestClient(app.app).post(
            "/api/admin/profile/avatar", content=encode(two_tone(), "PNG")
        )
    finally:
        app.app.dependency_overrides.clear()

    assert response.status_code == 201
    with app.timeline_store.engine.connect() as connection:
        assert connection.execute(
            select(media_assets.c.id).where(media_assets.c.id == expired)
        ).scalar_one_or_none() is None
    assert all(str(expired) not in key for key in store.objects)


def test_sweep_removes_expired_unattached_assets_objects_then_row(media_db, monkeypatch):
    _machine, store = media_db
    timeline: TimelineStore = app.timeline_store
    now = datetime.now(UTC)
    ages = {
        "old": {"created_at": now - timedelta(hours=25)},
        "young": {"created_at": now - timedelta(hours=23)},
        "attached": {"created_at": now - timedelta(days=30)},
        "detached-old": {"created_at": now - timedelta(days=30), "detached_at": now - timedelta(days=8)},
        "detached-young": {"created_at": now - timedelta(days=30), "detached_at": now - timedelta(days=6)},
        "delete-fails": {"created_at": now - timedelta(hours=25)},
    }
    ids = {name: uuid.uuid4() for name in ages}
    with timeline.engine.begin() as connection:
        connection.execute(delete(timeline_entries))
        for name, times in ages.items():
            connection.execute(
                insert(media_assets).values(id=ids[name], width=1, height=1, byte_size=2, sha256=b"x", **times)
            )
            for variant in ("lg", "sm"):
                store.put(f"media/{ids[name]}/{variant}.webp", b"x", "image/webp")
        entry = connection.execute(insert(timeline_entries).values(body_markdown="fixture").returning(timeline_entries.c.id))
        connection.execute(
            insert(timeline_entry_media).values(entry_id=entry.scalar_one(), asset_id=ids["attached"], position=0)
        )
    original_delete = store.delete

    def failing_delete(key):
        if str(ids["delete-fails"]) in key and key.endswith("/sm.webp"):
            raise RuntimeError("bucket down")
        original_delete(key)

    store.delete = failing_delete
    monkeypatch.setattr(app, "_media_sweep_due", 0.0)
    app.app.dependency_overrides[app.require_timeline_create] = lambda: app.Access(Principal("browser-admin", None))
    try:
        upload = post(TestClient(app.app), encode(two_tone(), "PNG"))
    finally:
        app.app.dependency_overrides.clear()

    assert upload.status_code == 201
    with timeline.engine.connect() as connection:
        remaining = set(connection.execute(select(media_assets.c.id)).scalars())
    kept = {"young", "attached", "detached-young", "delete-fails"}
    assert remaining == {ids[name] for name in kept} | {uuid.UUID(upload.json()["id"])}
    object_ids = {uuid.UUID(KEY.fullmatch(key)[1]) for key in store.objects}
    assert object_ids == remaining
    assert f"media/{ids['delete-fails']}/lg.webp" not in store.objects
    with timeline.engine.connect() as connection:
        assert connection.execute(
            select(media_sweep_claims.c.asset_id).where(media_sweep_claims.c.asset_id == ids["delete-fails"])
        ).scalar_one() == ids["delete-fails"]

    store.delete = original_delete
    sweep(timeline, store)

    with timeline.engine.connect() as connection:
        assert connection.execute(
            select(media_assets.c.id).where(media_assets.c.id == ids["delete-fails"])
        ).scalar_one_or_none() is None
        assert connection.execute(
            select(media_sweep_claims.c.asset_id).where(media_sweep_claims.c.asset_id == ids["delete-fails"])
        ).scalar_one_or_none() is None
    assert all(str(ids["delete-fails"]) not in key for key in store.objects)


def test_retried_claims_take_at_most_half_the_batch_and_rotate(media_db):
    _machine, store = media_db
    timeline: TimelineStore = app.timeline_store
    expired = datetime.now(UTC) - timedelta(hours=25)
    stuck = [attachable(store, created_at=expired) for _ in range(20)]
    fresh = [attachable(store, created_at=expired) for _ in range(5)]
    long_ago = datetime.now(UTC) - timedelta(days=1)
    with timeline.engine.begin() as connection:
        connection.execute(
            insert(media_sweep_claims),
            [{"asset_id": asset_id, "claimed_at": long_ago + timedelta(seconds=i)} for i, asset_id in enumerate(stuck)],
        )

    first = timeline.expired_media_assets(20)
    assert first[:10] == stuck[:10], "retries are capped at half the batch, oldest claim first"
    assert sorted(first[10:]) == sorted(fresh), "new candidates still get claimed"

    second = timeline.expired_media_assets(20)
    assert second == stuck[10:], "retried claims move to the back, so every stuck claim gets its turn"

    third = timeline.expired_media_assets(20)
    assert sorted(third[:5]) == sorted(fresh), "claims made with the first batch come next"
    assert third[5:] == sorted(stuck[:10])[:5], "claims retried together are ordered by id"


# Attachments (M2): create with images, public read, the /media route, and delete.


def attachable(store, created_at=None, detached_at=None, data=b"webp-bytes"):
    """An uploaded asset row with both objects, as `store_image` leaves it."""
    asset_id = uuid.uuid4()
    times = {"created_at": created_at} if created_at else {}
    with app.timeline_store.engine.begin() as connection:
        connection.execute(
            insert(media_assets).values(
                id=asset_id, width=30, height=20, byte_size=2 * len(data), sha256=b"x", detached_at=detached_at, **times
            )
        )
    for variant in ("lg", "sm"):
        store.put(f"media/{asset_id}/{variant}.webp", data + variant.encode(), "image/webp")
    return asset_id


def past_grace(store):
    """An asset removed from its entry more than DETACHED_GRACE ago, not yet swept."""
    now = datetime.now(UTC)
    return attachable(store, created_at=now - timedelta(days=30), detached_at=now - timedelta(days=7, minutes=5))


def claimed(store):
    """An asset detached within the grace period but already claimed by the sweep."""
    now = datetime.now(UTC)
    asset_id = attachable(store, created_at=now - timedelta(days=30), detached_at=now - timedelta(hours=1))
    with app.timeline_store.engine.begin() as connection:
        connection.execute(insert(media_sweep_claims).values(asset_id=asset_id))
    return asset_id


def concurrent_store_calls(*calls):
    barrier = threading.Barrier(len(calls))

    def invoke(call):
        barrier.wait(timeout=10)
        try:
            return call()
        except Exception as exc:
            return exc

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(calls)) as executor:
        return [future.result(timeout=30) for future in [executor.submit(invoke, call) for call in calls]]


def test_live_profile_avatar_is_not_swept_serves_both_variants_and_observes_detached_grace(media_db):
    _machine, store = media_db
    timeline: TimelineStore = app.timeline_store
    avatar = attachable(store, data=b"avatar-")
    timeline.update_profile("configured", "valid_handle", avatar)
    with timeline.engine.begin() as connection:
        connection.execute(
            update(media_assets).where(media_assets.c.id == avatar).values(created_at=datetime.now(UTC) - timedelta(days=30))
        )

    assert avatar not in timeline.expired_media_assets(20)
    public = TestClient(app.app)
    for variant in ("lg", "sm"):
        response = public.get(f"/media/{avatar}/{variant}.webp")
        assert (response.status_code, response.content) == (200, store.get(f"media/{avatar}/{variant}.webp"))

    timeline.update_profile("configured", "valid_handle", None)
    with timeline.engine.connect() as connection:
        detached_at = connection.execute(
            select(media_assets.c.detached_at).where(media_assets.c.id == avatar)
        ).scalar_one()
    assert detached_at is not None
    assert avatar not in timeline.expired_media_assets(20)
    with timeline.engine.begin() as connection:
        connection.execute(
            update(media_assets).where(media_assets.c.id == avatar).values(detached_at=datetime.now(UTC) - timedelta(days=8))
        )
    assert avatar in timeline.expired_media_assets(20)


def test_profile_replacement_detaches_old_avatar_and_attaches_new_one(media_db):
    _machine, store = media_db
    timeline: TimelineStore = app.timeline_store
    old, new = attachable(store), attachable(store)
    timeline.update_profile("configured", None, old)
    profile = timeline.update_profile("configured", None, new)

    with timeline.engine.connect() as connection:
        states = dict(
            connection.execute(
                select(media_assets.c.id, media_assets.c.detached_at).where(media_assets.c.id.in_([old, new]))
            ).all()
        )
    assert profile["avatar_asset_id"] == new
    assert states[old] is not None
    assert states[new] is None


def run_with_profile_row_locked(timeline, asset_id, call):
    """Run a store mutation while another transaction owns the profile row lock."""
    checked_out, backend_pid = threading.Event(), []

    def capture_backend(dbapi_connection, _record, _proxy):
        with dbapi_connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            backend_pid.append(cursor.fetchone()[0])
        checked_out.set()

    with timeline.engine.connect() as holder:
        transaction = holder.begin()
        holder.execute(select(site_profile.c.id).where(site_profile.c.id == 1).with_for_update()).one()
        event.listen(timeline.engine, "checkout", capture_backend)
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(call)
            try:
                assert checked_out.wait(timeout=2), "store mutation did not check out a database connection"
                event.remove(timeline.engine, "checkout", capture_backend)
                deadline = time.monotonic() + 1
                while holder.execute(
                    text("SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :pid"),
                    {"pid": backend_pid[0]},
                ).scalar_one() is not True:
                    assert time.monotonic() < deadline, "store mutation did not wait for the profile row lock"
                    time.sleep(0.01)
                try:
                    with holder.begin_nested():
                        holder.execute(
                            select(media_assets.c.id)
                            .where(media_assets.c.id == asset_id)
                            .with_for_update(nowait=True)
                        ).one()
                    asset_locked_early = False
                except OperationalError:
                    asset_locked_early = True
            finally:
                if event.contains(timeline.engine, "checkout", capture_backend):
                    event.remove(timeline.engine, "checkout", capture_backend)
                transaction.rollback()
            result = future.result(timeout=5)
    assert not asset_locked_early, "store mutation locked the asset before the profile"
    return result


def test_timeline_create_locks_profile_before_asset(media_db):
    _machine, store = media_db
    timeline: TimelineStore = app.timeline_store
    asset = attachable(store)

    result = run_with_profile_row_locked(
        timeline, asset, lambda: timeline.create("timeline owner", [(asset, "")])
    )

    assert result["body_markdown"] == "timeline owner"
    assert result["media"][0]["id"] == str(asset)


def test_profile_replacement_locks_profile_before_assets_and_detaches_old_avatar(media_db):
    _machine, store = media_db
    timeline: TimelineStore = app.timeline_store
    old, new = attachable(store), attachable(store)
    timeline.update_profile("configured", None, old)

    result = run_with_profile_row_locked(
        timeline, new, lambda: timeline.update_profile("replacement", None, new)
    )

    with timeline.engine.connect() as connection:
        old_detached_at = connection.execute(
            select(media_assets.c.detached_at).where(media_assets.c.id == old)
        ).scalar_one()
    assert result["avatar_asset_id"] == new
    assert old_detached_at is not None


def test_profile_avatar_cannot_be_attached_to_timeline_create_or_update(media_db):
    _machine, store = media_db
    timeline: TimelineStore = app.timeline_store
    asset = attachable(store)
    profile = timeline.update_profile("profile owner", None, asset)
    entry = timeline.create("entry without media")

    assert isinstance(profile, dict)
    with pytest.raises(InvalidAttachment):
        timeline.create("second owner", [(asset, "")])
    with pytest.raises(InvalidAttachment):
        timeline.update(entry["id"], "second owner", [(asset, "")])

    with timeline.engine.connect() as connection:
        timeline_owner = connection.execute(
            select(timeline_entry_media.c.entry_id).where(timeline_entry_media.c.asset_id == asset)
        ).scalar_one_or_none()
        profile_owner = connection.execute(
            select(site_profile.c.id).where(site_profile.c.avatar_asset_id == asset)
        ).scalar_one_or_none()
    assert timeline_owner is None
    assert profile_owner == 1


def test_timeline_attachment_cannot_become_profile_avatar(media_db):
    _machine, store = media_db
    timeline: TimelineStore = app.timeline_store
    asset = attachable(store)
    entry = timeline.create("timeline owner", [(asset, "")])

    assert isinstance(entry, dict)
    with pytest.raises(InvalidAttachment):
        timeline.update_profile("second owner", None, asset)

    with timeline.engine.connect() as connection:
        timeline_owner = connection.execute(
            select(timeline_entry_media.c.entry_id).where(timeline_entry_media.c.asset_id == asset)
        ).scalar_one_or_none()
        profile_owner = connection.execute(
            select(site_profile.c.id).where(site_profile.c.avatar_asset_id == asset)
        ).scalar_one_or_none()
    assert timeline_owner == entry["id"]
    assert profile_owner is None


@pytest.mark.parametrize(
    "values",
    [
        pytest.param({"display_name": "   "}, id="blank-name"),
        pytest.param({"handle": "bad-handle"}, id="bad-handle"),
    ],
)
def test_database_rejects_invalid_profile_name_and_handle(media_db, values):
    with pytest.raises(IntegrityError):
        with app.timeline_store.engine.begin() as connection:
            connection.execute(update(site_profile).where(site_profile.c.id == 1).values(**values))


@pytest.fixture
def author(media_db):
    """A browser admin client for create and delete, without the login dance."""
    _machine, store = media_db
    browser = lambda: app.Access(Principal("browser-admin", None))
    app.app.dependency_overrides[app.require_timeline_create] = browser
    app.app.dependency_overrides[app.require_browser_mutation] = browser
    app.app.dependency_overrides[app.require_browser_read] = browser
    try:
        yield TestClient(app.app, base_url="http://127.0.0.1"), store
    finally:
        app.app.dependency_overrides.clear()


def entry_count():
    with app.timeline_store.engine.connect() as connection:
        return len(connection.execute(select(timeline_entries.c.id)).all())


def create(client, attachments, body="look at this picture i took"):
    return client.post("/api/admin/timeline", json={"body_markdown": body, "attachments": attachments})


def created_id(client, attachments):
    response = create(client, attachments)
    assert response.status_code == 201, response.json()
    return response.json()["id"]


def test_create_with_four_attachments_returns_media_in_order_everywhere(author):
    client, store = author
    ids = [attachable(store) for _ in range(4)]
    alts = ["first", "", "third <b>", "fourth"]
    response = create(client, [{"id": str(i), "alt": alt} for i, alt in zip(ids, alts)][::-1])
    assert response.status_code == 201
    expected = [{"id": str(i), "width": 30, "height": 20, "alt": alt} for i, alt in zip(ids, alts)][::-1]
    assert response.json()["media"] == expected
    entry_id = response.json()["id"]
    assert client.get(f"/api/admin/timeline/{entry_id}").json()["media"] == expected
    public = TestClient(app.app).get("/api/timeline").json()["entries"]
    assert [(e["id"], e["media"]) for e in public] == [(entry_id, expected)]


def test_one_attachment_without_alt_stores_empty_alt(author):
    client, store = author
    asset_id = attachable(store)
    response = create(client, [{"id": str(asset_id)}])
    assert response.status_code == 201
    assert response.json()["media"] == [{"id": str(asset_id), "width": 30, "height": 20, "alt": ""}]


def test_nul_in_attachment_alt_is_rejected(author):
    client, store = author
    asset_id = attachable(store)
    response = create(client, [{"id": str(asset_id), "alt": "bad\x00alt"}])
    assert (response.status_code, response.json()) == (422, {"detail": "invalid attachment"})


def test_lone_surrogate_is_rejected_at_the_request_boundary(author):
    client, store = author
    asset_id = attachable(store)
    headers = {"Content-Type": "application/json"}
    body = client.post("/api/admin/timeline", headers=headers, content=b'{"body_markdown":"bad\\ud800"}')
    alt = client.post(
        "/api/admin/timeline",
        headers=headers,
        content=(f'{{"body_markdown":"valid","attachments":[{{"id":"{asset_id}","alt":"bad\\ud800"}}]}}').encode(),
    )
    created = create(client, [])
    edited = client.patch(
        f"/api/admin/timeline/{created.json()['id']}",
        headers=headers,
        content=b'{"body_markdown":"bad\\ud800"}',
    )
    text_plain = client.patch(
        f"/api/admin/timeline/{created.json()['id']}",
        headers={"Content-Type": "text/plain"},
        content=b'{"body_markdown":"valid"}',
    )
    too_large = client.patch(
        f"/api/admin/timeline/{created.json()['id']}",
        headers=headers,
        content=b'{"body_markdown":"' + b"a" * 1_100_000 + b'"}',
    )
    assert (body.status_code, body.json()) == (422, {"detail": "invalid request"})
    assert (alt.status_code, alt.json()) == (422, {"detail": "invalid request"})
    assert (edited.status_code, edited.json()) == (422, {"detail": "invalid request"})
    assert (text_plain.status_code, text_plain.json()) == (415, {"detail": "application/json required"})
    assert (too_large.status_code, too_large.json()) == (413, {"detail": "request too large"})


def test_nul_in_timeline_body_is_rejected_on_create_and_edit(author):
    client, _store = author
    created = create(client, [], body="bad\x00body")
    assert (created.status_code, created.json()) == (422, {"detail": "invalid timeline entry"})
    entry_id = create(client, [], body="valid").json()["id"]
    edited = client.patch(f"/api/admin/timeline/{entry_id}", json={"body_markdown": "bad\x00body"})
    assert (edited.status_code, edited.json()) == (422, {"detail": "invalid timeline entry"})


def test_text_only_create_is_unchanged_for_the_released_cli(media_db):
    (private, _public, _machine_store, _secret), _store = media_db
    client = TestClient(app.app, base_url="http://127.0.0.1")
    _challenge, token = challenge_and_token(client, private)
    headers = {"Authorization": f"Bearer {token.json()['access_token']}", "Content-Type": "application/json"}
    created = client.post("/api/admin/timeline", headers=headers, content=b'{"body_markdown": "just text"}')
    assert created.status_code == 201
    assert created.json()["html"] == "<p>just text</p>\n"
    assert created.json().get("media") == []
    assert TestClient(app.app).get("/api/timeline").json()["entries"][0].get("media") == []


@pytest.mark.parametrize(
    "case", ["five", "duplicate", "unknown", "attached", "past-grace", "claimed", "too-old", "alt-too-long"]
)
def test_invalid_attachments_are_422_and_create_nothing(author, case):
    client, store = author
    now = datetime.now(UTC)
    fresh = attachable(store)
    taken = attachable(store)
    if case == "attached":
        created_id(client, [{"id": str(taken)}])
    before = entry_count()
    attachments = {
        "five": [{"id": str(attachable(store))} for _ in range(5)],
        "duplicate": [{"id": str(fresh)}, {"id": str(fresh)}],
        "unknown": [{"id": str(fresh)}, {"id": str(uuid.uuid4())}],
        "attached": [{"id": str(fresh)}, {"id": str(taken)}],
        "past-grace": [{"id": str(past_grace(store))}],
        "claimed": [{"id": str(claimed(store))}],
        "too-old": [{"id": str(attachable(store, created_at=now - timedelta(hours=23, minutes=5)))}],
        "alt-too-long": [{"id": str(fresh), "alt": "a" * 1001}],
    }[case]
    response = create(client, attachments)
    assert (response.status_code, response.json()) == (422, {"detail": "invalid attachment"})
    assert entry_count() == before
    with app.timeline_store.engine.connect() as connection:
        attached = connection.execute(select(timeline_entry_media.c.asset_id)).scalars().all()
        assert attached == ([taken] if case == "attached" else [])
        assert connection.execute(select(media_assets.c.alt_text).where(media_assets.c.id == fresh)).scalar_one() == ""


# Edits (T2b): PATCH replaces the full ordered image list in one transaction.


def patch(client, entry_id, attachments, body="edited"):
    payload = {"body_markdown": body}
    if attachments is not None:
        payload["attachments"] = attachments
    return client.patch(f"/api/admin/timeline/{entry_id}", json=payload)


def stored_state(entry_id):
    """The entry body, its (asset, position) rows, and every asset's (alt, detached) by id."""
    with app.timeline_store.engine.connect() as connection:
        body = connection.execute(
            select(timeline_entries.c.body_markdown).where(timeline_entries.c.id == entry_id)
        ).scalar_one_or_none()
        rows = connection.execute(
            select(timeline_entry_media.c.asset_id, timeline_entry_media.c.position)
            .where(timeline_entry_media.c.entry_id == entry_id)
            .order_by(timeline_entry_media.c.position)
        ).all()
        assets = {
            row.id: (row.alt_text, row.detached_at is not None)
            for row in connection.execute(select(media_assets.c.id, media_assets.c.alt_text, media_assets.c.detached_at))
        }
    return body, [tuple(row) for row in rows], assets


def test_edit_replaces_body_order_and_alts_and_detaches_removed_images(author):
    client, store = author
    a, b, c = (attachable(store) for _ in range(3))
    entry_id = created_id(client, [{"id": str(a), "alt": "A"}, {"id": str(b), "alt": "B"}, {"id": str(c), "alt": "C"}])
    d = attachable(store)
    response = patch(client, entry_id, [{"id": str(c), "alt": "C2"}, {"id": str(d), "alt": "D"}, {"id": str(a), "alt": "A"}])
    assert response.status_code == 200, response.json()
    expected = [{"id": str(i), "width": 30, "height": 20, "alt": alt} for i, alt in ((c, "C2"), (d, "D"), (a, "A"))]
    assert response.json()["media"] == expected
    assert response.json()["html"] == "<p>edited</p>\n"
    assert response.json()["edited_at"] is not None
    assert client.get(f"/api/admin/timeline/{entry_id}").json()["media"] == expected
    assert TestClient(app.app).get("/api/timeline").json()["entries"][0]["media"] == expected
    body, rows, assets = stored_state(entry_id)
    assert rows == [(c, 0), (d, 1), (a, 2)]
    assert assets[b] == ("B", True), "a removed image waits for the 7-day sweep"
    assert [assets[i][1] for i in (a, c, d)] == [False, False, False]
    public = TestClient(app.app)
    assert public.get(f"/media/{b}/lg.webp").status_code == 404
    assert all(public.get(f"/media/{i}/sm.webp").status_code == 200 for i in (a, c, d))


def test_edit_without_attachments_keeps_images_and_an_empty_list_removes_them(author):
    client, store = author
    ids = [attachable(store) for _ in range(2)]
    entry_id = created_id(client, [{"id": str(i), "alt": "x"} for i in ids])
    text_only = client.patch(f"/api/admin/timeline/{entry_id}", content=b'{"body_markdown": "text only"}',
                             headers={"Content-Type": "application/json"})
    assert text_only.status_code == 200
    assert [m["id"] for m in text_only.json()["media"]] == [str(i) for i in ids]
    assert stored_state(entry_id)[1] == [(ids[0], 0), (ids[1], 1)]
    cleared = patch(client, entry_id, [])
    assert (cleared.status_code, cleared.json()["media"]) == (200, [])
    _body, rows, assets = stored_state(entry_id)
    assert rows == [] and all(assets[i][1] for i in ids)


def test_edit_keeps_old_images_at_any_age(author):
    client, store = author
    old = attachable(store)
    entry_id = created_id(client, [{"id": str(old)}])
    with app.timeline_store.engine.begin() as connection:
        connection.execute(update(media_assets).values(created_at=datetime.now(UTC) - timedelta(days=30)))
    response = patch(client, entry_id, [{"id": str(old), "alt": "now described"}])
    assert response.status_code == 200, response.json()
    assert response.json()["media"][0] == {"id": str(old), "width": 30, "height": 20, "alt": "now described"}


@pytest.mark.parametrize(
    "case", ["foreign", "five", "duplicate", "unknown", "past-grace", "claimed", "too-old", "alt-too-long"]
)
def test_invalid_edit_attachments_are_422_and_change_nothing(author, case):
    client, store = author
    now = datetime.now(UTC)
    kept, dropped = attachable(store), attachable(store)
    entry_id = created_id(client, [{"id": str(kept), "alt": "k"}, {"id": str(dropped), "alt": "d"}])
    foreign = attachable(store)
    created_id(client, [{"id": str(foreign)}])
    new = {
        "foreign": [foreign],
        "five": [attachable(store) for _ in range(4)],
        "duplicate": [kept],
        "unknown": [uuid.uuid4()],
        "past-grace": [past_grace(store)],
        "claimed": [claimed(store)],
        "too-old": [attachable(store, created_at=now - timedelta(hours=23, minutes=5))],
        "alt-too-long": [attachable(store)],
    }[case]
    before = stored_state(entry_id)
    alt = "a" * 1001 if case == "alt-too-long" else "changed"
    response = patch(client, entry_id, [{"id": str(kept), "alt": alt}, *({"id": str(i)} for i in new)])
    assert (response.status_code, response.json()) == (422, {"detail": "invalid attachment"})
    assert stored_state(entry_id) == before


def detached_at(asset_id):
    with app.timeline_store.engine.connect() as connection:
        return connection.execute(
            select(media_assets.c.detached_at).where(media_assets.c.id == asset_id)
        ).scalar_one()


def test_an_edit_can_reattach_an_image_it_removed_within_the_grace_period(author):
    client, store = author
    kept, removed = attachable(store), attachable(store)
    entry_id = created_id(client, [{"id": str(kept), "alt": "k"}, {"id": str(removed), "alt": "r"}])
    assert patch(client, entry_id, [{"id": str(kept), "alt": "k"}]).status_code == 200
    assert detached_at(removed) is not None
    with app.timeline_store.engine.begin() as connection:
        connection.execute(
            update(media_assets)
            .values(created_at=datetime.now(UTC) - timedelta(days=30))
            .where(media_assets.c.id == removed)
        )
        connection.execute(
            update(media_assets)
            .values(detached_at=datetime.now(UTC) - timedelta(days=6))
            .where(media_assets.c.id == removed)
        )

    response = patch(client, entry_id, [{"id": str(kept), "alt": "k"}, {"id": str(removed), "alt": "back"}])

    assert response.status_code == 200, response.json()
    assert [(m["id"], m["alt"]) for m in response.json()["media"]] == [(str(kept), "k"), (str(removed), "back")]
    assert detached_at(removed) is None
    sweep(app.timeline_store, store)
    assert f"media/{removed}/lg.webp" in store.objects


def test_a_new_entry_can_reattach_an_image_from_a_deleted_entry_within_the_grace_period(author):
    client, store = author
    asset_id = attachable(store)
    entry_id = created_id(client, [{"id": str(asset_id)}])
    assert client.delete(f"/api/admin/timeline/{entry_id}").status_code == 204
    assert detached_at(asset_id) is not None

    response = create(client, [{"id": str(asset_id), "alt": "again"}])

    assert response.status_code == 201, response.json()
    assert response.json()["media"][0]["id"] == str(asset_id)
    assert detached_at(asset_id) is None


def test_an_image_detached_past_the_grace_period_or_claimed_is_not_reattached(author):
    client, store = author
    kept = attachable(store)
    entry_id = created_id(client, [{"id": str(kept)}])
    for asset_id in (past_grace(store), claimed(store)):
        before = stored_state(entry_id)
        edited = patch(client, entry_id, [{"id": str(kept)}, {"id": str(asset_id)}])
        assert (edited.status_code, edited.json()) == (422, {"detail": "invalid attachment"})
        assert stored_state(entry_id) == before
        created = create(client, [{"id": str(asset_id)}])
        assert (created.status_code, created.json()) == (422, {"detail": "invalid attachment"})
        assert detached_at(asset_id) is not None


def removed_near_grace_end(timeline, store):
    """An entry and an image removed from it whose grace period ends in half a second."""
    kept, removed = attachable(store), attachable(store)
    entry = timeline.create("fixture", [(kept, ""), (removed, "")])
    timeline.update(entry["id"], "fixture", [(kept, "")])
    with timeline.engine.begin() as connection:
        connection.execute(
            update(media_assets)
            .where(media_assets.c.id == removed)
            .values(detached_at=datetime.now(UTC) - timedelta(days=7) + timedelta(seconds=0.5))
        )
    return entry["id"], kept, removed


def test_a_reattaching_edit_holds_the_asset_against_the_sweep_past_the_grace_end(author, monkeypatch):
    import timeline as timeline_module

    _client, store = author
    timeline: TimelineStore = app.timeline_store
    entry_id, kept, removed = removed_near_grace_end(timeline, store)
    inside, release = threading.Event(), threading.Event()
    original_write = timeline_module._write_entry_media

    def paused_write(connection, entry, attachments):
        inside.set()
        assert release.wait(10), "the test did not release the edit"
        return original_write(connection, entry, attachments)

    monkeypatch.setattr(timeline_module, "_write_entry_media", paused_write)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        editing = pool.submit(timeline.update, entry_id, "fixture", [(kept, ""), (removed, "")])
        assert inside.wait(5), "the edit did not pass the eligibility check"
        time.sleep(0.6)  # the grace period has now ended for the sweep's clock
        selected = timeline.expired_media_assets(20)
        release.set()
        edited = editing.result(timeout=5)
    finally:
        release.set()
        pool.shutdown(wait=True)

    assert removed not in selected, "the sweep claimed an asset the edit had locked and was re-attaching"
    assert [m["id"] for m in edited["media"]] == [str(kept), str(removed)]
    assert detached_at(removed) is None
    assert removed not in timeline.expired_media_assets(20)
    with timeline.engine.connect() as connection:
        assert connection.execute(select(media_sweep_claims)).all() == []


def test_an_edit_cannot_reattach_an_asset_the_sweep_claimed_first(author):
    _client, store = author
    timeline: TimelineStore = app.timeline_store
    entry_id, kept, removed = removed_near_grace_end(timeline, store)
    time.sleep(0.6)
    assert removed in timeline.expired_media_assets(20)
    before = stored_state(entry_id)

    with pytest.raises(InvalidAttachment, match="being swept"):
        timeline.update(entry_id, "fixture", [(kept, ""), (removed, "")])

    assert stored_state(entry_id) == before


def test_a_failed_edit_leaves_the_entry_and_its_images_unchanged(author, caplog):
    from sqlalchemy import event

    client, store = author
    kept, dropped = attachable(store), attachable(store)
    entry_id = created_id(client, [{"id": str(kept), "alt": "k"}, {"id": str(dropped), "alt": "d"}])
    added = attachable(store)
    before = stored_state(entry_id)

    def fail_last_statement(_conn, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith("UPDATE TIMELINE_ENTRIES"):
            raise RuntimeError("forced database failure")

    event.listen(app.timeline_store.engine, "before_cursor_execute", fail_last_statement)
    try:
        response = patch(client, entry_id, [{"id": str(added), "alt": "a"}, {"id": str(kept), "alt": "k2"}])
    finally:
        event.remove(app.timeline_store.engine, "before_cursor_execute", fail_last_statement)
    assert (response.status_code, response.json()) == (503, {"detail": "admin unavailable"})
    assert stored_state(entry_id) == before


def test_edit_locks_the_entry_then_assets_in_id_order(author):
    from sqlalchemy import event

    client, store = author
    a, b = attachable(store), attachable(store)
    entry_id = created_id(client, [{"id": str(a)}])
    locks = []

    def record(_conn, _cursor, statement, *_args):
        if "FOR UPDATE" in statement:
            locks.append(" ".join(statement.split()))

    event.listen(app.timeline_store.engine, "before_cursor_execute", record)
    try:
        assert patch(client, entry_id, [{"id": str(b)}, {"id": str(a)}]).status_code == 200
        assert client.delete(f"/api/admin/timeline/{entry_id}").status_code == 204
    finally:
        event.remove(app.timeline_store.engine, "before_cursor_execute", record)
    assert len(locks) == 5, locks
    assert locks[0].startswith("SELECT site_profile.id")
    assert locks[1].startswith("SELECT timeline_entries.id")
    assert locks[2].startswith("SELECT media_assets.id") and "ORDER BY media_assets.id FOR UPDATE" in locks[2]
    assert locks[3].startswith("SELECT timeline_entries.id")
    assert locks[4].startswith("SELECT media_assets.id") and "ORDER BY media_assets.id FOR UPDATE" in locks[4]


def race(*requests):
    """Run each request at the same moment on its own client; statement_timeout bounds any lock wait."""
    import concurrent.futures

    barrier = threading.Barrier(len(requests))

    def run(request):
        client = TestClient(app.app, base_url="http://127.0.0.1")
        barrier.wait(timeout=10)
        return request(client)

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(requests)) as executor:
        return [future.result(timeout=30) for future in [executor.submit(run, r) for r in requests]]


def test_concurrent_edits_claim_a_new_image_once_without_deadlock(author):
    client, store = author
    for _round in range(5):
        x, y = attachable(store), attachable(store)
        first, second = created_id(client, []), created_id(client, [])
        responses = race(
            lambda c: patch(c, first, [{"id": str(x)}, {"id": str(y)}]),
            lambda c: patch(c, second, [{"id": str(y)}, {"id": str(x)}]),
        )
        assert sorted(r.status_code for r in responses) == [200, 422], [r.json() for r in responses]
        loser = next(r for r in responses if r.status_code == 422)
        assert loser.json() == {"detail": "invalid attachment"}
        winner = first if responses[0].status_code == 200 else second
        assert {row[0] for row in stored_state(winner)[1]} == {x, y}
        assert stored_state(second if winner == first else first)[1] == []


def test_concurrent_edit_and_delete_never_deadlock(author):
    client, store = author
    for _round in range(5):
        kept, added = attachable(store), attachable(store)
        entry_id = created_id(client, [{"id": str(kept)}])
        edited, deleted = race(
            lambda c: patch(c, entry_id, [{"id": str(added)}, {"id": str(kept)}]),
            lambda c: c.delete(f"/api/admin/timeline/{entry_id}"),
        )
        assert deleted.status_code == 204
        assert edited.status_code in (200, 404), edited.json()
        _body, rows, assets = stored_state(entry_id)
        assert rows == [] and assets[kept][1]
        assert assets[added][1] == (edited.status_code == 200), "an image the edit attached is detached by the delete"


def test_create_json_cap_is_64_kib(author):
    client, store = author
    # 10,000 three-byte characters plus four 1,000-character alts: about 42 KB, over the old 16 KiB cap.
    attachments = [{"id": str(attachable(store)), "alt": "€" * 1000} for _ in range(4)]
    fits = create(client, attachments, body="€" * 10_000)
    assert fits.status_code == 201
    too_large = client.post(
        "/api/admin/timeline", content=b'{"body_markdown": "' + b"a" * 65_536 + b'"}', headers={"Content-Type": "application/json"}
    )
    assert (too_large.status_code, too_large.json()) == (413, {"detail": "request too large"})


def test_timeline_page_reads_media_in_one_extra_query(author):
    from sqlalchemy import event

    client, store = author
    for count in (0, 1, 2, 4):
        assert create(client, [{"id": str(attachable(store))} for _ in range(count)]).status_code == 201
    statements = []

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(app.timeline_store.engine, "before_cursor_execute", record)
    try:
        entries = TestClient(app.app).get("/api/timeline").json()["entries"]
    finally:
        event.remove(app.timeline_store.engine, "before_cursor_execute", record)
    assert [len(entry["media"]) for entry in entries] == [4, 2, 1, 0]
    assert len(statements) == 2, statements  # one for the entries, one for all their media


def test_attached_media_is_served_with_immutable_headers(author):
    client, store = author
    data = encode(two_tone(), "PNG")
    asset_id = post(client, data).json()["id"]
    created_id(client, [{"id": asset_id}])
    public = TestClient(app.app)
    for variant in ("lg", "sm"):
        response = public.get(f"/media/{asset_id}/{variant}.webp")
        assert response.status_code == 200
        assert response.content == store.get(f"media/{asset_id}/{variant}.webp")
        assert response.headers["content-type"] == "image/webp"
        assert response.headers["content-length"] == str(len(response.content))
        assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert response.headers["x-content-type-options"] == "nosniff"
        head = public.head(f"/media/{asset_id}/{variant}.webp")
        assert head.status_code == 200 and head.content == b""
        for name in ("content-type", "content-length", "cache-control"):
            assert head.headers[name] == response.headers[name]


def test_media_misses_all_return_the_same_404(author):
    client, store = author
    attached = attachable(store)
    created_id(client, [{"id": str(attached)}])
    deleted = attachable(store)
    deleted_entry = created_id(client, [{"id": str(deleted)}])
    assert client.delete(f"/api/admin/timeline/{deleted_entry}").status_code == 204
    public = TestClient(app.app)
    misses = [
        f"/media/{attachable(store)}/lg.webp",  # uploaded, never attached
        f"/media/{deleted}/lg.webp",  # entry deleted
        f"/media/{uuid.uuid4()}/lg.webp",  # unknown
        f"/media/{attached}/xl.webp",
        f"/media/{attached}/lg.png",
        f"/media/{attached}/lg",
        f"/media/{str(attached).upper()}/lg.webp",  # one canonical URL per object
        f"/media/{attached.hex}/lg.webp",
        "/media/not-a-uuid/lg.webp",
    ]
    for path in misses:
        for method in ("GET", "HEAD"):
            response = public.request(method, path)
            assert response.status_code == 404, path
            if method == "GET":
                assert response.json() == {"detail": "not found"}, path
    assert public.get(f"/media/{attached}/lg.webp").status_code == 200


def test_media_bucket_errors_are_503_and_missing_objects_404(author, caplog):
    client, store = author
    asset_id = attachable(store)
    created_id(client, [{"id": str(asset_id)}])
    public = TestClient(app.app)

    def broken_get(_key):
        raise RuntimeError("https://fake-secret.invalid")

    store.get = broken_get
    caplog.clear()
    broken = public.get(f"/media/{asset_id}/lg.webp")
    assert (broken.status_code, broken.json()) == (503, {"detail": "media unavailable"})
    assert "fake-secret" not in caplog.text and "fake-secret" not in broken.text
    del store.get
    store.objects.clear()
    assert public.get(f"/media/{asset_id}/lg.webp").json() == {"detail": "not found"}


def test_media_route_logs_the_template_once(author, caplog):
    client, store = author
    asset_id = attachable(store)
    created_id(client, [{"id": str(asset_id)}])
    caplog.set_level(logging.INFO)
    caplog.clear()
    assert TestClient(app.app).get(f"/media/{asset_id}/sm.webp").status_code == 200
    requests = [record for record in caplog.records if record.getMessage() == "request"]
    assert [(r.method, r.route, r.status) for r in requests] == [("GET", "/media/{asset_id}/{variant}", 200)]
    assert not [r for r in caplog.records if r.name == "app" and str(asset_id) in r.getMessage() + str(r.__dict__)]


def test_delete_detaches_assets_and_the_sweep_waits_seven_days(author):
    client, store = author
    ids = [attachable(store) for _ in range(2)]
    entry_id = created_id(client, [{"id": str(i)} for i in ids])
    assert client.delete(f"/api/admin/timeline/{entry_id}").status_code == 204
    timeline: TimelineStore = app.timeline_store
    with timeline.engine.connect() as connection:
        assert connection.execute(select(timeline_entry_media)).all() == []
        detached = connection.execute(select(media_assets.c.detached_at).where(media_assets.c.id.in_(ids))).scalars().all()
    assert len(detached) == 2 and all(detached)

    from media import sweep

    sweep(timeline, store)
    assert len(store.objects) == 4, "a fresh delete keeps the bytes for the 7-day grace"
    with timeline.engine.begin() as connection:
        connection.execute(update(media_assets).values(detached_at=datetime.now(UTC) - timedelta(days=8)))
    sweep(timeline, store)
    assert store.objects == {}
    with timeline.engine.connect() as connection:
        assert connection.execute(select(media_assets.c.id)).all() == []


def test_unset_media_store_makes_the_route_unavailable(monkeypatch):
    monkeypatch.setattr(app, "media_store", None)
    response = TestClient(app.app).get(f"/media/{uuid.uuid4()}/lg.webp")
    assert (response.status_code, response.json()) == (503, {"detail": "media unavailable"})


def test_bucket_store_maps_no_such_key_to_404_and_other_errors_to_503(author, monkeypatch):
    from botocore.stub import Stubber

    client, memory = author
    asset_id = attachable(memory)
    created_id(client, [{"id": str(asset_id)}])
    bucket = S3MediaStore(MediaConfig(**MEDIA_ENV))
    monkeypatch.setattr(app, "media_store", bucket)
    public = TestClient(app.app)
    with Stubber(bucket.read_client) as stub:
        stub.add_client_error("get_object", "NoSuchKey", http_status_code=404)
        stub.add_client_error("get_object", "AccessDenied", "fake-secret detail", http_status_code=403)
        missing = public.get(f"/media/{asset_id}/lg.webp")
        denied = public.get(f"/media/{asset_id}/lg.webp")
    assert (missing.status_code, missing.json()) == (404, {"detail": "not found"})
    assert (denied.status_code, denied.json()) == (503, {"detail": "media unavailable"})


def test_concurrent_creates_attach_an_asset_once(author):
    import concurrent.futures

    from timeline import InvalidAttachment

    _client, store = author
    asset_id = attachable(store)
    timeline: TimelineStore = app.timeline_store

    def attach(_):
        try:
            return timeline.create("race", [(asset_id, "")])["id"]
        except InvalidAttachment:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(attach, range(4)))
    assert sum(result is not None for result in results) == 1
    assert entry_count() == 1
