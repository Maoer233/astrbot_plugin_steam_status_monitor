"""Opt-in, hermetic font setup for rendering and Web route regression tests."""
import os
from pathlib import Path
import struct

import pytest


def _pack(fmt, *values):
    return struct.pack(">" + fmt, *values)


def _pad4(data):
    return data + bytes(-len(data) % 4)


def _checksum(data):
    return sum(value for (value,) in struct.iter_unpack(">I", _pad4(data))) & 0xFFFFFFFF


def _outline(*rectangles):
    """Encode independent on-curve rectangles as a simple TrueType glyph."""
    xs, ys = zip(*(
        point
        for x0, y0, x1, y1 in rectangles
        for point in ((x0, y0), (x0, y1), (x1, y1), (x1, y0))
    ))
    return (
        _pack("5h", len(rectangles), min(xs), min(ys), max(xs), max(ys))
        + b"".join(_pack("H", 4 * i + 3) for i in range(len(rectangles)))
        + b"\x00\x00"  # no hint instructions
        + b"\x01" * len(xs)
        + b"".join(_pack("h", b - a) for values in (xs, ys) for a, b in zip((0, *values), values))
    )


def _test_font_bytes():
    """Original test outlines, not a copy/subset of any installed font.

    A real, minimal TrueType face for FreeType/Pillow. CJK advances are one em;
    ASCII is narrower. The geometric strokes encode distinct glyphs (and an
    obvious .notdef), not a typographic model of any particular CJK font.
    """
    advances = [600, 300, 1000]  # .notdef, space, ideographic space
    outlines = [_outline((65, 45, 535, 675)), b"", b""]
    for width in (600, 1000):
        for bits in range(127):
            marks = [(70, 45, width - 70, 155)]
            for i in range(7):
                if (bits + 1) & (1 << i):
                    x = 70 + (i % 3) * (width - 110) // 3
                    y = 236 + (i // 3) * 150
                    marks.append((x, y, x + (width - 140) // 4, y + 100))
            advances.append(width)
            outlines.append(_outline(*marks))

    # Format 4 cmap segments. Assign outlines to the text and punctuation used
    # by the synthetic renderer cases; U+0378 remains unassigned for validation.
    ranges = (
        (0x0020, 0x007E, False), (0x00A0, 0x00FF, False),
        (0x2000, 0x206F, False), (0x2190, 0x23FF, False),
        (0x3000, 0x303F, True), (0x3400, 0x4DBF, True),
        (0x4E00, 0x9FFF, True), (0xFF00, 0xFFEF, True),
    )
    points = []
    offsets = []
    segment_count = len(ranges) + 1
    for i, (start, end, wide) in enumerate(ranges):
        offsets.append(2 * (segment_count - i + len(points)))
        points.extend(
            1 if cp in (32, 0xA0) else 2 if cp == 0x3000 else 3 + (127 if wide else 0) + cp % 127
            for cp in range(start, end + 1)
        )
    cmap = _pack("7H", 4, 16 + 8 * segment_count + 2 * len(points), 0, 2 * segment_count, 16, 3, 2)
    cmap += _pack(f"{4 * segment_count + 1 + len(points)}H",
                  *(end for _, end, _ in ranges), 0xFFFF, 0,
                  *(start for start, _, _ in ranges), 0xFFFF,
                  *([0] * len(ranges)), 1, *offsets, 0, *points)

    glyph_data = b""
    locations = []
    for outline in outlines:
        locations.append(len(glyph_data))
        glyph_data += _pad4(outline)
    locations.append(len(glyph_data))
    family = "Steam Test Glyphs".encode("utf-16-be")
    tables = {
        b"cmap": _pack("4HI", 0, 1, 3, 1, 12) + cmap,
        b"glyf": glyph_data,
        b"head": _pack("IIIIHHqqhhhhHHhhh", 0x10000, 0x10000, 0, 0x5F0F3CF5, 0, 1000,
                      0, 0, 0, 0, 930, 700, 0, 8, 2, 1, 0),
        b"hhea": _pack("I3hH11hH", 0x10000, 800, -200, 0, 1000, *([0] * 11), len(outlines)),
        b"hmtx": b"".join(_pack("Hh", width, 70 if i > 2 else 65 if i == 0 else 0)
                            for i, width in enumerate(advances)),
        b"loca": _pack(f"{len(locations)}I", *locations),
        b"maxp": _pack("I14H", 0x10000, len(outlines), 32, 8, 0, 0, 1, *([0] * 8)),
        b"name": _pack("9H", 0, 1, 18, 3, 1, 0x409, 1, len(family), 0) + family,
        b"post": _pack("IIhhIIIII", 0x30000, 0, 0, 0, 0, 0, 0, 0, 0),
    }
    count = len(tables)
    offset = 12 + 16 * count
    data = bytearray(_pack("I4H", 0x10000, count, 128, 3, count * 16 - 128))
    head_offset = None
    for tag, table in sorted(tables.items()):
        data.extend(_pack("4s3I", tag, _checksum(table), offset, len(table)))
        if tag == b"head":
            head_offset = offset
        offset += len(_pad4(table))
    for tag in sorted(tables):
        data.extend(_pad4(tables[tag]))
    struct.pack_into(">I", data, head_offset + 8, (0xB1B0AFBA - _checksum(data)) & 0xFFFFFFFF)
    return bytes(data)


@pytest.fixture(scope="session")
def steam_test_font_path(tmp_path_factory):
    from PIL import ImageFont

    override = os.environ.get("STEAM_TEST_FONT")
    if override is None:
        path = tmp_path_factory.mktemp("steam-test-glyphs") / "steam-test.ttf"
        path.write_bytes(_test_font_bytes())
    else:
        path = Path(override).expanduser().resolve()
        if not path.is_file():
            pytest.fail("STEAM_TEST_FONT must name an existing TTF, TTC or OTF file")

    def glyph(font, char):
        mask = font.getmask(char, mode="L")
        return mask.getbbox(), mask.size, bytes(mask)

    try:
        font = ImageFont.truetype(str(path), 28, layout_engine=ImageFont.Layout.BASIC)
        missing = glyph(font, "\u0378")
        chars = set("今天的超能力诱惑术人品结束游戏迦勒底冠位御主藤丸立香Alice0123456789")
        rendered = {char: glyph(font, char) for char in chars}
        unavailable = sorted(char for char, mask in rendered.items() if not mask[0] or mask == missing)
        if unavailable:
            pytest.fail(f"Test font lacks drawable glyphs: {''.join(unavailable)}")
        if len({rendered[char] for char in "诱惑术"}) != 3:
            pytest.fail("Test font must draw three distinguishable superpower glyphs")
    except (OSError, ValueError) as exc:
        pytest.fail(f"Could not load test font with Pillow: {exc}")
    return path


@pytest.fixture
def steam_render_font(steam_test_font_path, monkeypatch):
    """Use one explicit face in renderer workers as well as in the test thread."""
    from src.shared import fonts
    from src.presentation.renderers import glass_theme

    # Intercept the common resolver seam, not text measurement or rasterization;
    # imported load_truetype aliases still use normal Pillow/FreeType underneath.
    def candidates(name, *_roots):
        if name:
            yield str(steam_test_font_path)

    monkeypatch.setattr(fonts, "_installed_candidates", candidates)
    monkeypatch.setattr(fonts, "_system_font_candidates", lambda *_args: [])
    if hasattr(glass_theme, "_FONT_CACHE"):
        monkeypatch.setattr(glass_theme, "_FONT_CACHE", {})
    fonts.invalidate()
    try:
        yield steam_test_font_path
    finally:
        fonts.invalidate()
