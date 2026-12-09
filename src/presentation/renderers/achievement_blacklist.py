# -*- coding: utf-8 -*-
"""成就黑名单表格图片渲染（简易版）。

一张图输出全部条目，固定单栏，表格结构优先。
"""
import io
import numpy as np

from PIL import Image, ImageDraw

from ...shared.fonts import load_truetype
from ...shared.render_images import require_target_size
from .glass_theme import (
    COLOR_ONLINE,
    PILL_DARK_FILL,
    PILL_DARK_OUTLINE,
    PILL_DARK_TEXT,
    STYLE_GLASS,
    TEXT_BODY,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SUBTLE,
    _rounded_mask,
    draw_alpha_line,
    draw_glass_panel,
    draw_glass_pill,
    draw_version_watermark,
    load_glass_font,
    normalize_render_style,
    prepare_blurred_backdrop,
    render_aurora_canvas,
    text_width,
    truncate_line,
)

BG_COLOR = (24, 32, 44)
TABLE_BG = (30, 37, 48)
HEADER_BG = (44, 62, 80)
ROW_ALT_BG = (34, 42, 54)
BORDER_COLOR = (52, 62, 76)

TITLE_COLOR = (232, 238, 245)
TEXT_COLOR = (216, 223, 232)
MUTED_COLOR = (143, 152, 160)
APPID_COLOR = (102, 192, 244)

REASON_COLORS = {
    "no_stats": (102, 192, 244),
    "fetch_failed_10x": (237, 159, 39),
    "manual": (164, 208, 7),
    "legacy": (143, 152, 160),
}
REASON_LABELS = {
    "no_stats": "无成就统计",
    "fetch_failed_10x": "当天失败10次",
    "manual": "手动添加",
    "legacy": "历史遗留",
}

PADDING = 24
ROW_HEIGHT = 32
HEADER_HEIGHT = 34
TITLE_HEIGHT = 58
FOOTER_HEIGHT = 44
MAX_BLACKLIST_ROWS = 60

# 列宽：序号 / AppID / 游戏名 / 时间 / 原因
COLUMNS = (46, 116, 300, 132, 100)
TABLE_WIDTH = sum(COLUMNS)
HEADERS = ("#", "AppID", "游戏名", "加入时间", "原因")


_text_width = text_width
_fit_text = truncate_line


def _reason_label(reason):
    key = str(reason or "")
    return REASON_LABELS.get(key, key or "未知")


def _reason_color(reason):
    return REASON_COLORS.get(str(reason or ""), MUTED_COLOR)


def _format_time(stamp):
    from datetime import datetime

    try:
        value = int(stamp or 0)
    except (TypeError, ValueError, OverflowError):
        value = 0
    if value <= 0:
        return "时间未知", True
    try:
        return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M"), False
    except (OSError, OverflowError, ValueError):
        return "时间未知", True


def _clean_name(name):
    text = str(name or "").strip().replace("\n", " ").replace("|", "／")
    return text or "名称未知"


def _draw_table(draw, entries, start_index, origin_x, origin_y, fonts):
    font_header, font_cell, font_small = fonts
    y = origin_y

    # 表头
    draw.rectangle(
        [origin_x, y, origin_x + TABLE_WIDTH, y + HEADER_HEIGHT], fill=HEADER_BG
    )
    x = origin_x
    for index, title in enumerate(HEADERS):
        width = COLUMNS[index]
        align = "center" if index == 0 else None
        if align == "center":
            offset = (width - _text_width(draw, title, font_header)) // 2
            draw.text((x + offset, y + 9), title, font=font_header, fill=TITLE_COLOR)
        else:
            draw.text((x + 10, y + 9), title, font=font_header, fill=TITLE_COLOR)
        x += width
    y += HEADER_HEIGHT

    # 数据行
    for row_index, (appid, meta) in enumerate(entries):
        row_no = start_index + row_index
        row_bg = ROW_ALT_BG if row_index % 2 else TABLE_BG
        draw.rectangle([origin_x, y, origin_x + TABLE_WIDTH, y + ROW_HEIGHT], fill=row_bg)

        added_text, unknown = _format_time(meta.get("added_at"))
        name = _fit_text(draw, _clean_name(meta.get("game_name")), font_cell, COLUMNS[2] - 20)
        reason = _fit_text(draw, _reason_label(meta.get("reason")), font_cell, COLUMNS[4] - 20)

        x = origin_x
        # 序号
        no_text = str(row_no)
        offset = (COLUMNS[0] - _text_width(draw, no_text, font_small)) // 2
        draw.text((x + offset, y + 9), no_text, font=font_small, fill=MUTED_COLOR)
        x += COLUMNS[0]
        # AppID
        draw.text((x + 10, y + 7), truncate_line(draw, appid, font_cell, COLUMNS[1] - 20), font=font_cell, fill=APPID_COLOR)
        x += COLUMNS[1]
        # 游戏名
        draw.text((x + 10, y + 7), name, font=font_cell, fill=TEXT_COLOR)
        x += COLUMNS[2]
        # 时间
        draw.text(
            (x + 10, y + 9),
            added_text,
            font=font_small,
            fill=MUTED_COLOR if unknown else TEXT_COLOR,
        )
        x += COLUMNS[3]
        # 原因
        draw.text(
            (x + 10, y + 7), reason, font=font_cell, fill=_reason_color(meta.get("reason"))
        )

        y += ROW_HEIGHT

    # 行分隔线单独一轮绘制，避免被下一行背景覆盖
    for index in range(len(entries) + 1):
        line_y = origin_y + HEADER_HEIGHT + index * ROW_HEIGHT
        draw.line(
            [origin_x, line_y, origin_x + TABLE_WIDTH, line_y], fill=BORDER_COLOR, width=1
        )

    # 外框
    draw.rectangle(
        [origin_x, origin_y, origin_x + TABLE_WIDTH, y], outline=BORDER_COLOR, width=1
    )
    return y


def _clip_top_rounded_band(band: Image.Image, radius: int) -> Image.Image:
    w, h = band.size
    full_mask = _rounded_mask(w, h + radius, radius).crop((0, 0, w, h))
    orig_a = np.asarray(band.getchannel("A"), dtype=np.uint16)
    mask_a = np.asarray(full_mask, dtype=np.uint16)
    band.putalpha(Image.fromarray(((orig_a * mask_a) // 255).astype(np.uint8), mode="L"))
    return band


def _clip_bottom_rounded_band(band: Image.Image, radius: int) -> Image.Image:
    w, h = band.size
    full_mask = _rounded_mask(w, h + radius, radius).crop((0, radius, w, h + radius))
    orig_a = np.asarray(band.getchannel("A"), dtype=np.uint16)
    mask_a = np.asarray(full_mask, dtype=np.uint16)
    band.putalpha(Image.fromarray(((orig_a * mask_a) // 255).astype(np.uint8), mode="L"))
    return band


def _render_achievement_blacklist_glass(entries, title_suffix="", font_path=None, version=None, *, total_rows):
    rows = len(entries)
    outer_pad = 12
    inner_pad = 12
    width = TABLE_WIDTH + (outer_pad + inner_pad) * 2
    hdr_block_h = 54
    table_h = HEADER_HEIGHT + rows * ROW_HEIGHT
    footer_h = 44
    panel_h = inner_pad + hdr_block_h + table_h + footer_h
    height = outer_pad * 2 + panel_h + 6

    font_title = load_glass_font(22, weight="bold", font_path=font_path)
    font_header = load_glass_font(14, weight="bold", font_path=font_path)
    font_cell = load_glass_font(14, weight="regular", font_path=font_path)
    font_small = load_glass_font(12, weight="regular", font_path=font_path)
    font_pill = load_glass_font(11, weight="bold", font_path=font_path)

    canvas = render_aurora_canvas(
        width,
        height,
        accent_primary=(58, 166, 228),
        accent_secondary=(48, 154, 144),
    )
    blurred_bg = prepare_blurred_backdrop(canvas, blur_radius=20)

    px0, py0 = outer_pad, outer_pad
    px1, py1 = width - outer_pad - 1, outer_pad + panel_h
    draw_glass_panel(
        canvas,
        (px0, py0, px1, py1),
        radius=18,
        tint=(212, 238, 255, 20),
        sheen_top_alpha=34,
        shadow=True,
        preblurred_bg=blurred_bg,
    )

    draw = ImageDraw.Draw(canvas)
    tx0 = px0 + inner_pad
    draw.text((tx0, py0 + 16), "成就黑名单", font=font_title, fill=TEXT_PRIMARY)

    count_text = f"共 {rows} 条" if rows == total_rows else f"显示 {rows}/{total_rows} 条"
    cpw = text_width(draw, count_text, font_pill) + 20
    draw_glass_pill(
        canvas,
        (px1 - inner_pad - cpw, py0 + 19),
        count_text,
        font_pill,
        text_color=PILL_DARK_TEXT,
        fill=PILL_DARK_FILL,
        outline=PILL_DARK_OUTLINE,
        pad_x=10,
        pad_y=3,
    )
    if title_suffix:
        title_suffix = truncate_line(draw, title_suffix, font_small, 240)
        sw = text_width(draw, title_suffix, font_small)
        draw.text((px1 - inner_pad - cpw - sw - 12, py0 + 23), title_suffix, font=font_small, fill=TEXT_SUBTLE)

    # 内嵌毛玻璃表格容器
    tbl_radius = 12
    tbl_top = py0 + inner_pad + hdr_block_h
    tbl_bot = tbl_top + table_h
    draw_glass_panel(
        canvas,
        (tx0, tbl_top, tx0 + TABLE_WIDTH, tbl_bot),
        radius=tbl_radius,
        tint=(255, 255, 255, 14),
        sheen_top_alpha=18,
        border_highlight=(255, 255, 255, 88),
        border_muted=(215, 238, 255, 24),
        border_width=1.0,
        shadow=False,
        preblurred_bg=blurred_bg,
    )

    # 表头高亮带（按表格上圆角裁切，消除左上/右上溢出尖角）
    hdr_band = _clip_top_rounded_band(
        Image.new("RGBA", (TABLE_WIDTH - 2, HEADER_HEIGHT), (42, 82, 118, 95)),
        max(1, tbl_radius - 1),
    )
    if rows == 0:
        hdr_band = _clip_bottom_rounded_band(hdr_band, max(1, tbl_radius - 1))
    canvas.alpha_composite(hdr_band, (tx0 + 1, tbl_top + 1))

    cx = tx0
    for idx, h_title in enumerate(HEADERS):
        col_w = COLUMNS[idx]
        if idx == 0:
            off = (col_w - text_width(draw, h_title, font_header)) // 2
            draw.text((cx + off, tbl_top + 8), h_title, font=font_header, fill=TEXT_PRIMARY)
        else:
            draw.text((cx + 10, tbl_top + 8), h_title, font=font_header, fill=TEXT_PRIMARY)
        cx += col_w

    y = tbl_top + HEADER_HEIGHT
    for r_idx, (appid, meta) in enumerate(entries):
        if r_idx % 2 == 1:
            zebra = Image.new("RGBA", (TABLE_WIDTH - 2, ROW_HEIGHT), (255, 255, 255, 13))
            if r_idx == rows - 1:
                zebra = _clip_bottom_rounded_band(zebra, max(1, tbl_radius - 1))
            canvas.alpha_composite(zebra, (tx0 + 1, y))
        draw_alpha_line(canvas, (tx0 + 2, y, tx0 + TABLE_WIDTH - 2, y), fill=(180, 220, 255, 40), width=1)

        added_text, unknown = _format_time((meta or {}).get("added_at"))
        gname = truncate_line(draw, _clean_name((meta or {}).get("game_name")), font_cell, COLUMNS[2] - 20)
        reason_key = str((meta or {}).get("reason") or "")
        reason_str = truncate_line(draw, _reason_label(reason_key), font_pill, COLUMNS[4] - 20)
        r_col = _reason_color(reason_key)

        cx = tx0
        no_txt = str(r_idx + 1)
        off = (COLUMNS[0] - text_width(draw, no_txt, font_small)) // 2
        draw.text((cx + off, y + 8), no_txt, font=font_small, fill=TEXT_SUBTLE)
        cx += COLUMNS[0]

        draw.text((cx + 10, y + 7), truncate_line(draw, appid, font_cell, COLUMNS[1] - 20), font=font_cell, fill=(*COLOR_ONLINE, 248))
        cx += COLUMNS[1]

        draw.text((cx + 10, y + 7), gname, font=font_cell, fill=TEXT_BODY)
        cx += COLUMNS[2]

        draw.text(
            (cx + 10, y + 8),
            added_text,
            font=font_small,
            fill=TEXT_MUTED if unknown else TEXT_SUBTLE,
        )
        cx += COLUMNS[3]

        draw_glass_pill(
            canvas,
            (cx + 8, y + 5),
            reason_str,
            font_pill,
            text_color=(*r_col, 250),
            fill=(r_col[0] // 4, r_col[1] // 4, r_col[2] // 4, 128),
            outline=(*r_col, 110),
            pad_x=7,
            pad_y=2,
        )
        y += ROW_HEIGHT

    hint = "删除：/steam achievement_blacklist del <AppID>　清空：del all"
    draw.text((tx0, tbl_bot + 14), hint, font=font_small, fill=TEXT_SUBTLE)
    draw_version_watermark(canvas, version, right_pad=10, bottom_pad=3)

    buf = io.BytesIO()
    canvas.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_achievement_blacklist_image(entries, title_suffix="", font_path=None, style="classic", version=None):
    """把成就黑名单条目渲染成一张表格图片，返回 PNG bytes。"""
    total_rows = len(entries or ())
    entries = list((entries or ())[:MAX_BLACKLIST_ROWS])
    if normalize_render_style(style, default="classic") == STYLE_GLASS:
        return _render_achievement_blacklist_glass(
            entries,
            title_suffix=title_suffix,
            font_path=font_path,
            version=version,
            total_rows=total_rows,
        )
    fallbacks = (font_path,) if font_path else ()
    font_title = load_truetype("NotoSansHans-Medium.otf", 22, fallbacks=fallbacks)
    font_header = load_truetype("NotoSansHans-Medium.otf", 15, fallbacks=fallbacks)
    font_cell = load_truetype("NotoSansHans-Regular.otf", 15, fallbacks=fallbacks)
    font_small = load_truetype("NotoSansHans-Regular.otf", 12, fallbacks=fallbacks)

    measure_img = Image.new("RGB", (1, 1))
    measure_draw = ImageDraw.Draw(measure_img)

    rows = len(entries)

    table_height = HEADER_HEIGHT + rows * ROW_HEIGHT
    width = TABLE_WIDTH + PADDING * 2
    height = TITLE_HEIGHT + table_height + FOOTER_HEIGHT + PADDING

    img = Image.new("RGB", require_target_size((width, height)), BG_COLOR)
    draw = ImageDraw.Draw(img)

    # 标题
    count_text = f"共 {rows} 条" if rows == total_rows else f"显示 {rows}/{total_rows} 条"
    draw.text((PADDING, 16), "成就黑名单", font=font_title, fill=TITLE_COLOR)
    count_w = _text_width(draw, count_text, font_header)
    draw.text((width - PADDING - count_w, 24), count_text, font=font_header, fill=MUTED_COLOR)
    if title_suffix:
        title_suffix = truncate_line(draw, title_suffix, font_small, 240)
        suffix_w = _text_width(draw, title_suffix, font_small)
        draw.text((width - PADDING - count_w - suffix_w - 12, 26), title_suffix, font=font_small, fill=MUTED_COLOR)

    fonts = (font_header, font_cell, font_small)
    table_top = TITLE_HEIGHT
    _draw_table(draw, entries, 1, PADDING, table_top, fonts)

    # 页脚提示
    hint = "删除：/steam achievement_blacklist del <AppID>　清空：del all"
    draw.text((PADDING, height - FOOTER_HEIGHT + 10), hint, font=font_small, fill=MUTED_COLOR)

    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    buffer.seek(0)
    return buffer.getvalue()
