"""Font candidates and generation-scoped renderer font caches."""
from __future__ import annotations

from collections import OrderedDict
from io import BytesIO
import os
import re
import sys
from pathlib import Path
from threading import RLock, local

from PIL import ImageFont

from .logging import logger
from .paths import FONTS_DIR, REQUIRED_FONT_FILES

_logged_missing: set[str] = set()
_path_cache: dict[tuple[str, bool], str | None] = {}
_data_fonts_dir = ""
_bundled_dir = str(FONTS_DIR)
_generation = 0
_lock = RLock()
_thread_fonts = local()
_MAX_FONT_OBJECTS = 48
_font_bytes: OrderedDict[str, bytes] = OrderedDict()
_MAX_FONT_FILES_IN_MEMORY = 8
_EMOJI = re.compile(r"[\u2600-\u27bf\U0001f000-\U0001faff]")


def configure_font_resolver(data_dir: str, bundled_dir: str | None = None) -> None:
    """Update the active roots and invalidate paths and loaded fonts together."""
    global _data_fonts_dir, _bundled_dir
    with _lock:
        _data_fonts_dir = os.path.join(data_dir, "fonts") if data_dir else ""
        if bundled_dir:
            _bundled_dir = bundled_dir
        invalidate()


def invalidate() -> None:
    global _generation
    with _lock:
        _generation += 1
        _path_cache.clear()
        _font_bytes.clear()
        _logged_missing.clear()
        if hasattr(_thread_fonts, "cache"):
            _thread_fonts.cache.clear()


def _load_font_file(path, size, generation):
    if not sys.platform.startswith("win"):
        return ImageFont.truetype(path, size)
    with _lock:
        blob = _font_bytes.get(path) if generation == _generation else None
        if blob is not None:
            _font_bytes.move_to_end(path)
    if blob is None:
        blob = Path(path).read_bytes()
        with _lock:
            if generation == _generation:
                blob = _font_bytes.setdefault(path, blob)
                if len(_font_bytes) > _MAX_FONT_FILES_IN_MEMORY:
                    _font_bytes.popitem(last=False)
    # BytesIO shares immutable bytes; its full read gives FreeType the same buffer.
    font = ImageFont.truetype(BytesIO(blob), size)
    font.path = path
    return font


def _log_missing(name, generation):
    with _lock:
        if generation == _generation and name not in _logged_missing:
            _logged_missing.add(name)
            logger.error("[Font] 找不到字体文件 %s，已使用回退字体", name)


def bundled_fonts_complete(bundled_dir: str | None = None) -> bool:
    root = Path(bundled_dir or _bundled_dir)
    return all((root / name).is_file() for name in REQUIRED_FONT_FILES)


def _system_font_candidates(name: str, bold: bool = False) -> list[str]:
    lower = name.lower()
    want_bold = bold or "bold" in lower or "medium" in lower
    if sys.platform.startswith("win"):
        windir = os.environ.get("WINDIR", r"C:\Windows")
        fonts = os.path.join(windir, "Fonts")
        return [
            os.path.join(fonts, "msyhbd.ttc" if want_bold else "msyh.ttc"),
            os.path.join(fonts, "msyh.ttc"),
        ]
    if sys.platform == "darwin":
        return [
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/STHeiti Light.ttc",
            "/Library/Fonts/Arial Unicode.ttf",
        ]
    return [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc" if want_bold else "",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansSC-Regular.otf",
        "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    ]


def _installed_candidates(name: str, bundled: str, data: str):
    if not name:
        return
    # Explicit paths (including packaged test font paths) remain supported.
    for path in dict.fromkeys([name, os.path.join(bundled, name), os.path.join(data, name) if data else ""]):
        if path and os.path.isfile(path):
            yield path


def resolve_font_path(name: str, *, bold: bool = False) -> str | None:
    """Return a font path for callers that need one, including a system fallback."""
    name = "NotoSansHans-Medium.otf" if bold else str(name or "NotoSansHans-Regular.otf")
    key = (name, bold)
    with _lock:
        if key not in _path_cache:
            found = next(_installed_candidates(name, _bundled_dir, _data_fonts_dir), None)
            if found is None:
                found = next((p for p in _system_font_candidates(name, bold) if p and os.path.isfile(p)), None)
            _path_cache[key] = found
        return _path_cache[key]


def load_truetype(name: str, size: int, fallbacks: tuple[str, ...] | list[str] = ()):
    """Try all installed candidates before any system fallback.

    Font objects are reused only on their owning thread and in the current
    generation. Windows loads them from memory so a cached object cannot keep a
    managed font file locked during clean or replacement.
    """
    names = tuple(str(value) for value in (name, *(fallbacks or ())) if value)
    size = int(size)
    key = (names, size)
    with _lock:
        generation, bundled, data = _generation, _bundled_dir, _data_fonts_dir
    if getattr(_thread_fonts, "generation", None) != generation:
        _thread_fonts.generation = generation
        _thread_fonts.cache = OrderedDict()
    cache = _thread_fonts.cache
    if key in cache:
        cache.move_to_end(key)
        return cache[key]

    candidates = (path for font_name in names for path in _installed_candidates(font_name, bundled, data))
    tried = set()
    font = None
    for path in candidates:
        if path in tried:
            continue
        tried.add(path)
        try:
            font = _load_font_file(path, size, generation)
            break
        except (OSError, ValueError):
            continue
    if font is None:
        _log_missing(name, generation)
        for path in _system_font_candidates(name):
            if not path or path in tried or not os.path.isfile(path):
                continue
            try:
                font = _load_font_file(path, size, generation)
                break
            except (OSError, ValueError):
                continue
    if font is None:
        font = load_default_font(size)
    cache[key] = font
    if len(cache) > _MAX_FONT_OBJECTS:
        cache.popitem(last=False)
    return font


def load_default_font(size: int):
    """Load Pillow's default font at the requested size when supported."""
    try:
        return ImageFont.load_default(size)
    except TypeError:  # Pillow 9.x load_default did not accept a size.
        return ImageFont.load_default()


def font_px(font, default: int) -> int:
    """Keep layout coordinates integer even when a fallback font has no usable size."""
    try:
        return int(font.size)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return int(default)


def replace_missing_glyphs(text: str, font) -> str:
    """Give missing, commonly used emoji a visible fallback; not a grapheme engine."""
    if _EMOJI.search(text) is None:
        return text
    try:
        glyphs = getattr(font, "_steam_glyphs", None)
        if glyphs is None:
            missing = font.getmask("\u0378")  # unassigned Unicode codepoint
            glyphs = {"\u0378": (missing.size, bytes(missing))}
            font._steam_glyphs = glyphs

        def fix(ch: str) -> str:
            if not (0x1F000 <= ord(ch) <= 0x1FAFF or 0x2600 <= ord(ch) <= 0x27BF):
                return ch
            if ch not in glyphs:
                rendered = font.getmask(ch)
                result = ch if rendered.getbbox() and (rendered.size, bytes(rendered)) != glyphs["\u0378"] else "?"
                if len(glyphs) < 129:
                    glyphs[ch] = result
                return result
            return glyphs[ch]

        return "".join(fix(ch) for ch in text)
    except (AttributeError, UnicodeError, OSError, ValueError):
        # Legacy bitmap fonts cannot map such characters.
        return "".join("?" if ord(ch) > 255 else ch for ch in text)
