"""Image budgets and detached decoding for the plugin's rendering workers."""
from __future__ import annotations

from io import BytesIO
import os
from pathlib import Path
import tempfile

from PIL import Image

MAX_SOURCE_EDGE = 8192
MAX_SOURCE_PIXELS = 8_000_000
MAX_SOURCE_BYTES = 16 * 1024 * 1024
# 25 rank cards with their maximum number of displayed games fit this budget.
MAX_TARGET_EDGE = 12_000
MAX_TARGET_PIXELS = 8_000_000


def _within(size: tuple[int, int], max_edge: int, max_pixels: int) -> bool:
    w, h = size
    return 0 < w <= max_edge and 0 < h <= max_edge and w * h <= max_pixels


def require_target_size(size: tuple[int, int]) -> tuple[int, int]:
    """Validate before allocating an output canvas or resizing into a target."""
    if not _within(size, MAX_TARGET_EDGE, MAX_TARGET_PIXELS):
        raise ValueError(f"Steam render target {size} exceeds the image budget")
    return size


def decode_image(source: object, mode: str = "RGBA") -> Image.Image | None:
    """Decode an image, image path or encoded bytes into a detached first frame.

    The encoded size and header geometry are checked before decoding. This
    does not change Pillow's process-wide decompression-bomb settings.
    """
    try:
        if isinstance(source, Image.Image):
            if _within(source.size, MAX_SOURCE_EDGE, MAX_SOURCE_PIXELS):
                return source.convert(mode)
            return None
        if isinstance(source, (bytes, bytearray, memoryview)):
            if not 0 < len(source) <= MAX_SOURCE_BYTES:
                return None
            with BytesIO(source) as stream, Image.open(stream) as image:
                if _within(image.size, MAX_SOURCE_EDGE, MAX_SOURCE_PIXELS):
                    return image.convert(mode)
        elif isinstance(source, (str, os.PathLike)):
            if not source or not 0 < os.path.getsize(source) <= MAX_SOURCE_BYTES:
                return None
            with Image.open(source) as image:
                if _within(image.size, MAX_SOURCE_EDGE, MAX_SOURCE_PIXELS):
                    return image.convert(mode)
    except Exception:
        # Pillow plugins use several different exceptions for truncated,
        # unsupported, closed or otherwise unusable images.
        return None
    return None


def cache_image(
    path: str | os.PathLike, data: bytes, *, mode: str = "RGBA", require_persisted: bool = False,
) -> Image.Image | None:
    """Validate and atomically replace; path-only callers require a successful write."""
    image = decode_image(data, mode)
    if image is None:
        return None
    destination = Path(path)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".steam-image-", delete=False) as tmp:
            tmp_path = tmp.name
            tmp.write(data)
        os.replace(tmp_path, destination)
        tmp_path = None
    except OSError:
        # In-memory consumers may still use a healthy download.
        if require_persisted:
            return None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return image


def contain_size(source: tuple[int, int], target: tuple[int, int]) -> tuple[int, int]:
    """Fit into a bounded box, never rounding the short edge down to zero."""
    max_w, max_h = require_target_size(target)
    src_w, src_h = source
    if src_w <= 0 or src_h <= 0:
        raise ValueError("Empty Steam image source")
    if src_w * max_h >= src_h * max_w:
        return max_w, max(1, round(src_h * max_w / src_w))
    return max(1, round(src_w * max_h / src_h)), max_h


def encode_png(image: Image.Image, *, optimize: bool = False) -> bytes:
    require_target_size(image.size)
    with BytesIO() as buffer:
        image.save(buffer, format="PNG", optimize=optimize)
        return buffer.getvalue()
