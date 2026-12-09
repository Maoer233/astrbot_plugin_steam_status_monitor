# -*- coding: utf-8 -*-
"""排行榜图片渲染模块
参考 steam_list_render.py 的实色卡片风格，不使用磨砂玻璃透明效果
"""
import io
from itertools import islice
import asyncio
import numpy as np
from datetime import datetime
from PIL import Image, ImageDraw, ImageFont
from .game_start import get_avatar_path
from ...shared.fonts import load_truetype
from ...shared.render_images import require_target_size, encode_png
from ...shared.render_worker import RenderBusyError, run_render
from .glass_theme import (
    COLOR_GOLD,
    COLOR_ONLINE,
    STYLE_GLASS,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SUBTLE,
    _rounded_mask,
    draw_glass_panel,
    draw_glass_pill,
    draw_text_clipped,
    finite_number,
    clamp_ratio,
    draw_version_watermark,
    load_glass_font,
    load_image_rgba,
    normalize_render_style,
    paste_glowing_avatar,
    paste_rounded_image,
    prepare_blurred_backdrop,
    render_aurora_canvas,
    text_width,
    truncate_line,
)

# Steam 深色主题色板（参考 steam_list_render）
BG_TOP = (44, 62, 80)        # #2c3e50
BG_BOTTOM = (24, 32, 44)     # #18202c
CARD_BG = (38, 44, 56)       # 实色卡片底（不透明）
CARD_RADIUS = 12
CARD_MARGIN = 18
CARD_GAP = 12
CARD_HEIGHT = 190            # 基础卡片高度
WIDTH = 680

# 排名边框色
RANK_BORDER = {
    1: (255, 215, 0),     # 金
    2: (192, 192, 192),   # 银
    3: (205, 127, 50),    # 铜
}
RANK_BORDER_DEFAULT = (58, 90, 120)

# 分段进度条色板（循环分配给各游戏）
SEGMENT_COLORS = [
    (102, 192, 244),   # Steam 蓝
    (164, 208, 7),     # 绿
    (237, 159, 39),    # 橙
    (175, 119, 221),   # 紫
    (212, 83, 126),    # 粉
    (94, 202, 165),    # 青绿
    (240, 153, 123),   # 珊瑚
    (136, 170, 255),   # 蓝紫
]
SEGMENT_COLOR_OTHER = (100, 110, 120)  # 其他游戏灰色
MAX_GAMES_PER_PLAYER = 15              # 每人最多展示的游戏明细（其余合并为「其他」）
OTHER_GAME_NAME = "其他"

# 排名字体色
RANK_TEXT_COLOR = {
    1: (255, 215, 0),
    2: (192, 192, 192),
    3: (205, 127, 50),
}
RANK_TEXT_DEFAULT = (143, 152, 160)

AVATAR_SIZE = 72             # 增大头像
COVER_W = 150                # 横版封面宽度（右侧）
COVER_H = 70                 # 横版封面高度
MAX_PLAYERS = 25

# 游戏列表表格布局（相对卡片左上角）
TABLE_LEFT = 150             # 游戏名起始 x（头像右侧）
TABLE_TOP = 72               # 第一行 y
TABLE_ROW_H = 20             # 行高
TIME_COL_W = 70              # 时长列宽度（右对齐区域）


def _get_font(font_path, size):
    """安全加载字体"""
    extra = (font_path,) if font_path else ()
    return load_truetype("NotoSansHans-Regular.otf", size, fallbacks=extra)


def _get_bold_font(font_path, size):
    """获取加粗字体（Medium）"""
    extra = ()
    if font_path:
        extra = (str(font_path).replace("Regular", "Medium"), font_path)
    return load_truetype("NotoSansHans-Medium.otf", size, fallbacks=extra)


def _minutes(value):
    number = finite_number(value)
    return number if number is not None and 0 <= number <= 10**16 else None


def _format_hours(minutes):
    if minutes is None:
        return "未知"
    h = minutes / 60.0
    if h >= 10**6:
        return f"{h:.1e}h"
    if h >= 1:
        return f"{h:.1f}h"
    return f"{int(minutes)}min"


def _truncate_text(draw, text, font, max_width):
    if isinstance(text, (tuple, list)):
        text = text[0] if text else ""
    return truncate_line(draw, text, font, max_width)


async def _fetch_avatar(avatar_url, data_dir, sid, proxy=None):
    if not avatar_url:
        return None
    return await get_avatar_path(data_dir, sid, avatar_url, proxy=proxy)


def _split_segment_widths(minutes, fill_w):
    """按最大余数法把 fill_w 像素分配给各游戏。

    保证：返回与 minutes 等长、每项 >= 0、总和恰好等于 fill_w。
    """
    count = len(minutes)
    if count == 0 or fill_w <= 0:
        return [0] * count

    values = [_minutes(value) or 0.0 for value in minutes]

    total = sum(values)
    if total <= 0:
        return [0] * count

    raw = [fill_w * value / total for value in values]
    widths = [int(value) for value in raw]
    remainder = fill_w - sum(widths)
    if remainder > 0:
        order = sorted(
            range(count),
            key=lambda index: (-(raw[index] - widths[index]), index),
        )
        for index in order[:remainder]:
            widths[index] += 1
    return widths


def _prepare_display_games(games, limit=MAX_GAMES_PER_PLAYER):
    """过滤 0 分钟、按分钟降序、截断到 limit，其余合并为「其他（N 款）」。"""
    normalized = []
    for index, game in enumerate(islice(games or (), 8192)):
        if not isinstance(game, dict):
            continue
        minutes = _minutes(game.get("minutes"))
        if not minutes:
            continue
        normalized.append({
            "name": game.get("name") or "未知游戏",
            "minutes": minutes,
            "gameid": game.get("gameid", ""),
            "_order": index,
        })

    normalized.sort(key=lambda item: (-item["minutes"], item["_order"]))
    items = normalized[:limit]
    hidden = normalized[limit:]
    if hidden:
        items.append({
            "name": f"{OTHER_GAME_NAME}（{len(hidden)} 款）",
            "minutes": sum(item["minutes"] for item in hidden),
            "gameid": "",
            "is_other": True,
            "_order": limit,
        })

    prepared = []
    for position, item in enumerate(items):
        color = (
            SEGMENT_COLOR_OTHER
            if item.get("is_other")
            else SEGMENT_COLORS[position % len(SEGMENT_COLORS)]
        )
        prepared.append({
            "name": item["name"],
            "minutes": item["minutes"],
            "gameid": item.get("gameid", ""),
            "color": color,
            "is_other": bool(item.get("is_other")),
        })
    return prepared


def _draw_segment_bar(draw, x, y, w, h, games, colors, max_total=None, *, player_minutes=None):
    """绘制分段彩色进度条。

    返回 (fill_w, player_total, segments)；segments 记录每段
    {name, minutes, x0, x1, width}，所有段宽度非负且总和恰为 fill_w。
    """
    if w <= 0 or h <= 0 or not games:
        return 0, 0, []

    minutes = [_minutes((game or {}).get("minutes")) or 0.0 for game in games]
    player_total = sum(minutes)
    if player_total <= 0:
        return 0, player_total, []
    progress_total = player_total if player_minutes is None else player_minutes
    reference = _minutes(max_total) or player_total
    fill_ratio = clamp_ratio(progress_total / reference) or 0.0
    fill_w = min(int(w), max(0, int(w * fill_ratio)))
    if fill_w <= 0:
        return 0, player_total, []

    widths = _split_segment_widths(minutes, fill_w)
    radius = max(0, h // 2)
    cursor = x
    segments = []
    for index, width in enumerate(widths):
        game = games[index] or {}
        color = colors[index % len(colors)] if colors else SEGMENT_COLOR_OTHER
        if width > 0:
            draw.rounded_rectangle(
                (cursor, y, cursor + width, y + h),
                radius=min(radius, width // 2),
                fill=tuple(color) + (255,),
            )
        segments.append({
            "name": game.get("name", ""),
            "minutes": minutes[index],
            "x0": cursor,
            "x1": cursor + width,
            "width": width,
        })
        cursor += width
    return fill_w, player_total, segments


def _draw_glass_segment_bar(canvas, x, y, w, h, games, colors, max_total=None, *, player_minutes=None) -> int:
    """毛玻璃分段进度条：独立 RGBA 图层绘制 16% 半透明底槽 + 严丝合缝直角色块 + 整条统一胶囊圆角裁切。"""
    bw = int(w)
    bh = int(h)
    if bw <= 0 or bh <= 0:
        return 0
    radius = max(1, bh // 2)

    # 1. 半透明无描边底槽（G3 修复）
    track_mask = _rounded_mask(bw, bh, radius)
    track = Image.new("RGBA", (bw, bh), (255, 255, 255, 42))
    track.putalpha(
        Image.fromarray(
            (np.asarray(track_mask, dtype=np.uint16) * 42 // 255).astype(np.uint8),
            mode="L",
        )
    )
    canvas.alpha_composite(track, (int(x), int(y)))

    if not games:
        return 0
    minutes = [_minutes((game or {}).get("minutes")) or 0.0 for game in games]
    player_total = sum(minutes)
    if player_total <= 0:
        return 0
    progress_total = player_total if player_minutes is None else player_minutes
    reference = _minutes(max_total) or player_total
    fill_ratio = clamp_ratio(progress_total / reference) or 0.0
    fill_w = min(bw, max(0, int(bw * fill_ratio)))
    if fill_w <= 0:
        return 0

    # 2. 直角拼接各段色块，再整体用胶囊圆角遮罩裁切首尾两端（段间零缝隙）
    seg_layer = Image.new("RGBA", (fill_w, bh), (0, 0, 0, 0))
    sd = ImageDraw.Draw(seg_layer)
    widths = _split_segment_widths(minutes, fill_w)
    cursor = 0
    for idx_seg, seg_w in enumerate(widths):
        if seg_w <= 0:
            continue
        col = colors[idx_seg % len(colors)] if colors else SEGMENT_COLOR_OTHER
        sd.rectangle((cursor, 0, cursor + seg_w - 1, bh - 1), fill=tuple(col) + (246,))
        cursor += seg_w

    fill_mask = _rounded_mask(fill_w, bh, min(radius, max(1, fill_w // 2)))
    orig_a = np.asarray(seg_layer.getchannel("A"), dtype=np.uint16)
    mask_a = np.asarray(fill_mask, dtype=np.uint16)
    seg_layer.putalpha(Image.fromarray(((orig_a * mask_a) // 255).astype(np.uint8), mode="L"))
    canvas.alpha_composite(seg_layer, (int(x), int(y)))
    return fill_w


def _render_rank_glass(rank_data, period_label, avatars, covers, font_path, avatar_frame_paths, version):
    font_title = load_glass_font(26, weight="bold", font_path=font_path)
    font_subtitle = load_glass_font(13, weight="regular", font_path=font_path)
    font_rank = load_glass_font(24, weight="bold", font_path=font_path)
    font_name = load_glass_font(20, weight="bold", font_path=font_path)
    font_time = load_glass_font(13, weight="bold", font_path=font_path)
    font_game = load_glass_font(14, weight="regular", font_path=font_path)
    font_pct = load_glass_font(12, weight="medium", font_path=font_path)

    n = len(rank_data)
    prepared_games = [_prepare_display_games(player.get("games", [])) for player in rank_data]

    if n == 0:
        height = 200
        canvas = render_aurora_canvas(WIDTH, height)
        draw_glass_panel(
            canvas,
            (CARD_MARGIN, 20, WIDTH - CARD_MARGIN, height - 24),
            radius=18,
            tint=(212, 238, 255, 20),
            sheen_top_alpha=34,
            shadow=True,
        )
        draw = ImageDraw.Draw(canvas)
        title = truncate_line(draw, f"{str(period_label)[:256]}游戏时长排行榜", font_title, WIDTH - 2 * CARD_MARGIN - 24)
        draw.text((WIDTH / 2, 74), title, font=font_title, fill=TEXT_PRIMARY, anchor="mm")
        draw.text((WIDTH / 2, 118), "暂无游玩记录", font=font_subtitle, fill=TEXT_SUBTLE, anchor="mm")
        draw_version_watermark(canvas, version, right_pad=8, bottom_pad=4)
        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    header_h = 80
    card_area_top = header_h + CARD_MARGIN
    totals = [_minutes(p.get("total_minutes")) for p in rank_data]
    total_min = sum(value for value in totals if value is not None) if any(value is not None for value in totals) else None
    max_total_minutes = totals[0] or 0

    card_heights = []
    for idx, _player in enumerate(rank_data):
        game_count = len(prepared_games[idx])
        if game_count <= 1:
            card_heights.append(155)
        elif game_count == 2:
            card_heights.append(170)
        else:
            card_heights.append(max(CARD_HEIGHT, TABLE_TOP + game_count * TABLE_ROW_H + 38))
    total_cards_h = sum(card_heights) + max(0, n - 1) * CARD_GAP
    height = card_area_top + total_cards_h + 30

    card_offsets = [card_area_top]
    for ch in card_heights[:-1]:
        card_offsets.append(card_offsets[-1] + ch + CARD_GAP)

    canvas = render_aurora_canvas(
        WIDTH,
        height,
        accent_primary=(60, 166, 228),
        accent_secondary=(48, 156, 146),
    )
    blurred_bg = prepare_blurred_backdrop(canvas, blur_radius=20)

    # 顶部标题毛玻璃横幅
    draw_glass_panel(
        canvas,
        (CARD_MARGIN, 12, WIDTH - CARD_MARGIN, 12 + header_h),
        radius=16,
        tint=(212, 238, 255, 20),
        sheen_top_alpha=34,
        shadow=True,
        preblurred_bg=blurred_bg,
    )
    draw = ImageDraw.Draw(canvas)
    title = truncate_line(draw, f"{str(period_label)[:256]}游戏时长排行榜", font_title, WIDTH - 2 * CARD_MARGIN - 24)
    draw.text((WIDTH / 2, 36), title, font=font_title, fill=TEXT_PRIMARY, anchor="mm")
    today_str = datetime.now().strftime("%Y/%m/%d")
    subtitle = f"{today_str}  ·  共 {n} 位玩家  ·  合计 {_format_hours(total_min)}"
    draw.text((WIDTH / 2, 68), subtitle, font=font_subtitle, fill=TEXT_SUBTLE, anchor="mm")

    rank_hi_borders = {
        1: ((255, 226, 118, 225), (178, 136, 46, 105), (255, 212, 88, 175)),
        2: ((228, 236, 246, 210), (140, 152, 168, 95), (198, 214, 232, 150)),
        3: ((234, 172, 112, 210), (156, 98, 52, 95), (218, 148, 86, 150)),
    }
    use_card_shadow = n <= 8

    for idx, player in enumerate(rank_data):
        rank_no = idx + 1
        cx = CARD_MARGIN
        cy = card_offsets[idx]
        cw = WIDTH - 2 * CARD_MARGIN
        ch = card_heights[idx]

        hi_col, lo_col, halo_col = rank_hi_borders.get(
            rank_no,
            ((255, 255, 255, 106), (215, 238, 255, 28), (112, 202, 255, 135)),
        )
        draw_glass_panel(
            canvas,
            (cx, cy, cx + cw, cy + ch),
            radius=15,
            tint=(232, 240, 255, 22) if rank_no <= 3 else (210, 236, 255, 18),
            sheen_top_alpha=32 if rank_no <= 3 else 24,
            border_highlight=hi_col,
            border_muted=lo_col,
            border_width=1.65 if rank_no <= 3 else 1.15,
            shadow=use_card_shadow,
            preblurred_bg=blurred_bg,
        )

        rank_color = RANK_TEXT_COLOR.get(rank_no, (164, 184, 204))
        draw.text((cx + 16, cy + 20), f"#{rank_no}", font=font_rank, fill=(*rank_color, 255))

        avatar_x = cx + 62
        avatar_y = cy + 16
        av_obj = None if isinstance(avatars[idx], BaseException) else avatars[idx]
        frame_path = (avatar_frame_paths or {}).get(player.get("sid"))
        paste_glowing_avatar(
            canvas,
            av_obj,
            (avatar_x, avatar_y),
            AVATAR_SIZE,
            circle=True,
            halo_color=halo_col,
            halo_blur=7,
            avatar_frame=frame_path,
        )

        name_x = cx + TABLE_LEFT
        player_name = _truncate_text(draw, player["name"], font_name, 200)
        draw.text((name_x, cy + 15), player_name, font=font_name, fill=TEXT_PRIMARY)

        draw_glass_pill(
            canvas,
            (name_x, cy + 43),
            f"总时长 {_format_hours(totals[idx])}",
            font_time,
            text_color=(255, 224, 128, 255),
            fill=(74, 62, 28, 120),
            outline=(255, 208, 92, 105),
            pad_x=10,
            pad_y=2,
        )

        cover_path = None if isinstance(covers[idx], BaseException) else covers[idx]
        cover_x = cx + cw - COVER_W - 16
        cover_y = cy + 14
        paste_rounded_image(
            canvas,
            load_image_rgba(cover_path),
            (cover_x, cover_y, cover_x + COVER_W, cover_y + COVER_H),
            radius=8,
            fit_mode="cover",
            placeholder_text="STEAM",
        )

        display_games = prepared_games[idx]
        tbl_left = cx + TABLE_LEFT
        tbl_right = cover_x - 16
        name_max_w = (tbl_right - tbl_left) - TIME_COL_W - 8

        for row_i, game in enumerate(display_games):
            row_y = cy + TABLE_TOP + row_i * TABLE_ROW_H
            gcolor = tuple(game["color"]) + (245,)
            truncated = _truncate_text(draw, game["name"], font_game, name_max_w)
            draw_text_clipped(canvas, (tbl_left - 1, row_y, tbl_left + name_max_w, row_y + TABLE_ROW_H),
                              (tbl_left, row_y), truncated, font_game, fill=gcolor)
            gtime = _format_hours(game["minutes"])
            tw = text_width(draw, gtime, font_game)
            draw.text((tbl_right - tw, row_y), gtime, font=font_game, fill=gcolor)

        bar_y = cy + ch - 20
        bar_x = tbl_left
        bar_h = 8
        pct = clamp_ratio(totals[idx] / max_total_minutes) if totals[idx] is not None and max_total_minutes > 0 else None
        pct_str = f"{round(pct * 100)}%" if pct is not None else ""
        pct_slot_w = max(text_width(draw, "100%", font_pct), text_width(draw, pct_str, font_pct)) if pct_str else 0
        bar_w = max(48, (tbl_right - tbl_left) - (pct_slot_w + 10 if pct_slot_w else 0))
        _draw_glass_segment_bar(
            canvas,
            bar_x,
            bar_y,
            bar_w,
            bar_h,
            display_games,
            [game["color"] for game in display_games],
            max_total=max_total_minutes, player_minutes=totals[idx] if pct is not None else 0.0,
        )
        if pct_str:
            draw.text(
                (tbl_right, bar_y + bar_h / 2),
                pct_str,
                font=font_pct,
                fill=TEXT_SUBTLE,
                anchor="rm",
            )

    draw_version_watermark(canvas, version, right_pad=8, bottom_pad=4)
    return encode_png(canvas.convert("RGB"))


async def render_rank_image(data_dir, rank_data, period_label, font_path=None, proxy=None, cover_fetcher=None, avatar_frame_paths=None, style="classic", version=None):
    """Fetch assets asynchronously; draw and encode in the bounded worker."""
    ranks = list(islice(rank_data or (), MAX_PLAYERS))
    limit = asyncio.Semaphore(4)

    async def assets(player):
        async with limit:
            top_game_id = player.get("top_game_id")
            return await asyncio.gather(
                _fetch_avatar(player.get("avatar_url"), data_dir, player["sid"], proxy=proxy),
                cover_fetcher(top_game_id) if cover_fetcher and top_game_id else _async_none(),
                return_exceptions=True,
            )

    fetched = await asyncio.gather(*(assets(player) for player in ranks))
    avatars, covers = zip(*fetched) if fetched else ((), ())
    for result in (*avatars, *covers):
        if isinstance(result, RenderBusyError):
            raise result
    if normalize_render_style(style, default="classic") == STYLE_GLASS:
        return await run_render(_render_rank_glass, ranks, period_label, avatars, covers, font_path, avatar_frame_paths, version)
    return await run_render(_render_rank_classic, ranks, period_label, avatars, covers, font_path, avatar_frame_paths)


def _render_rank_classic(rank_data, period_label, avatars, covers, font_path, avatar_frame_paths):
    font_title = _get_bold_font(font_path, 28)       # 标题加粗放大
    font_subtitle = _get_font(font_path, 14)
    font_rank = _get_bold_font(font_path, 26)        # 排名序号加粗
    font_name = _get_bold_font(font_path, 20)        # 玩家名加粗放大
    font_time = _get_font(font_path, 16)
    font_game = _get_font(font_path, 14)             # 游戏列表表格
    font_small = _get_font(font_path, 11)

    n = len(rank_data)
    prepared_games = [
        _prepare_display_games(player.get("games", [])) for player in rank_data
    ]

    if n == 0:
        height = 200
        img = Image.new('RGBA', require_target_size((WIDTH, height)), BG_TOP)
        draw = ImageDraw.Draw(img)
        for y in range(height):
            ratio = y / max(1, height - 1)
            r = int(BG_TOP[0] * (1 - ratio) + BG_BOTTOM[0] * ratio)
            g = int(BG_TOP[1] * (1 - ratio) + BG_BOTTOM[1] * ratio)
            b = int(BG_TOP[2] * (1 - ratio) + BG_BOTTOM[2] * ratio)
            draw.line([(0, y), (WIDTH, y)], fill=(r, g, b))
        title = truncate_line(draw, f"{str(period_label)[:256]}游戏时长排行榜", font_title, WIDTH - 2 * CARD_MARGIN - 24)
        bbox = draw.textbbox((0, 0), title, font=font_title)
        draw.text(((WIDTH - bbox[2] + bbox[0]) // 2, 40), title, font=font_title, fill=(255, 255, 255))
        draw.text((WIDTH // 2 - 60, 90), "暂无游玩记录", font=font_subtitle, fill=(143, 152, 160))
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format='PNG')
        return buf.getvalue()

    header_h = 80
    card_area_top = header_h + CARD_MARGIN
    totals = [_minutes(p.get("total_minutes")) for p in rank_data]
    total_min = sum(value for value in totals if value is not None) if any(value is not None for value in totals) else None
    max_total_minutes = totals[0] or 0  # Top1 作为 100% 基准
    # 按完整游戏明细动态计算卡片高度，避免隐藏玩家的其他游戏。
    card_heights = []
    for idx, _player in enumerate(rank_data):
        game_count = len(prepared_games[idx])
        if game_count <= 1:
            card_heights.append(155)
        elif game_count == 2:
            card_heights.append(170)
        else:
            card_heights.append(max(CARD_HEIGHT, TABLE_TOP + game_count * TABLE_ROW_H + 38))
    total_cards_h = sum(card_heights) + max(0, n - 1) * CARD_GAP
    height = card_area_top + total_cards_h + 30
    # 预计算每个卡片Y偏移
    card_offsets = [card_area_top]
    for ch in card_heights[:-1]:
        card_offsets.append(card_offsets[-1] + ch + CARD_GAP)

    # 1. 渐变背景
    img = Image.new('RGBA', require_target_size((WIDTH, height)), BG_TOP)
    draw = ImageDraw.Draw(img)
    for y in range(height):
        ratio = y / max(1, height - 1)
        r = int(BG_TOP[0] * (1 - ratio) + BG_BOTTOM[0] * ratio)
        g = int(BG_TOP[1] * (1 - ratio) + BG_BOTTOM[1] * ratio)
        b = int(BG_TOP[2] * (1 - ratio) + BG_BOTTOM[2] * ratio)
        draw.line([(0, y), (WIDTH, y)], fill=(r, g, b))

    # 2. 标题栏（加粗放大）
    title = truncate_line(draw, f"{str(period_label)[:256]}游戏时长排行榜", font_title, WIDTH - 2 * CARD_MARGIN - 24)
    bbox = draw.textbbox((0, 0), title, font=font_title)
    draw.text(((WIDTH - bbox[2] + bbox[0]) // 2, 14), title, font=font_title, fill=(255, 255, 255))
    today_str = datetime.now().strftime("%Y/%m/%d")
    subtitle = f"{today_str} · 共 {n} 位玩家 · 合计 {_format_hours(total_min)}"
    bbox2 = draw.textbbox((0, 0), subtitle, font=font_subtitle)
    draw.text(((WIDTH - bbox2[2] + bbox2[0]) // 2, 50), subtitle, font=font_subtitle, fill=(143, 152, 160))

    # 5. 绘制每个玩家卡片
    for idx, player in enumerate(rank_data):
        rank = idx + 1
        cx = CARD_MARGIN
        cy = card_offsets[idx]
        cw = WIDTH - 2 * CARD_MARGIN
        ch = card_heights[idx]

        border_color = RANK_BORDER.get(rank, RANK_BORDER_DEFAULT)

        # 实色卡片底（参考 list_render，不透明）
        draw.rounded_rectangle((cx, cy, cx + cw, cy + ch), radius=CARD_RADIUS, fill=CARD_BG + (255,))
        # 排名边框
        border_w = 2 if rank <= 3 else 1
        draw.rounded_rectangle((cx, cy, cx + cw, cy + ch), radius=CARD_RADIUS, outline=border_color, width=border_w)

        # 排名序号（加粗）
        rank_color = RANK_TEXT_COLOR.get(rank, RANK_TEXT_DEFAULT)
        draw.text((cx + 16, cy + 18), f"#{rank}", font=font_rank, fill=rank_color)

        # 头像（增大至72px）
        avatar_x = cx + 60
        avatar_y = cy + 14
        avatar = load_image_rgba(avatars[idx])
        if avatar and not isinstance(avatar, Exception):
            try:
                avatar = avatar.resize((AVATAR_SIZE, AVATAR_SIZE), Image.LANCZOS)
                mask = Image.new("L", (AVATAR_SIZE, AVATAR_SIZE), 0)
                ImageDraw.Draw(mask).rounded_rectangle((0, 0, AVATAR_SIZE, AVATAR_SIZE), radius=12, fill=255)
                img.paste(avatar, (avatar_x, avatar_y), mask)
                # 头像框
                if avatar_frame_paths and player.get("sid") in avatar_frame_paths:
                    try:
                        frame_path = avatar_frame_paths[player["sid"]]
                        frame_size = AVATAR_SIZE + 12
                        frame_offset = (frame_size - AVATAR_SIZE) // 2
                        frame_img = load_image_rgba(frame_path).resize((frame_size, frame_size), Image.LANCZOS)
                        frame_img_rgba = frame_img.copy()
                        img.alpha_composite(frame_img_rgba, (avatar_x - frame_offset, avatar_y - frame_offset))
                    except Exception as e:
                        print(f"[rank_render] 头像框渲染失败: {e}")
            except Exception:
                draw.rounded_rectangle((avatar_x, avatar_y, avatar_x + AVATAR_SIZE, avatar_y + AVATAR_SIZE), radius=12, fill=(60, 70, 85))
        else:
            draw.rounded_rectangle((avatar_x, avatar_y, avatar_x + AVATAR_SIZE, avatar_y + AVATAR_SIZE), radius=12, fill=(60, 70, 85))

        # 玩家名（加粗放大，截断过长名称）
        name_x = cx + TABLE_LEFT
        player_name = _truncate_text(draw, player["name"], font_name, 200)
        draw.text((name_x, cy + 16), player_name, font=font_name, fill=(255, 255, 255))

        # 总时长（金色醒目）
        draw.text((name_x, cy + 44), f"总时长 {_format_hours(totals[idx])}", font=font_time, fill=(255, 200, 60))

        # 横版封面（右侧）
        cover_img = load_image_rgba(covers[idx])
        cover_x = cx + cw - COVER_W - 16
        cover_y = cy + 14
        if cover_img is not None:
            try:
                cover_img = cover_img.resize((COVER_W, COVER_H), Image.LANCZOS)
                cmask = Image.new("L", (COVER_W, COVER_H), 0)
                ImageDraw.Draw(cmask).rounded_rectangle((0, 0, COVER_W, COVER_H), radius=6, fill=255)
                img.paste(cover_img, (cover_x, cover_y), cmask)
            except Exception:
                draw.rounded_rectangle((cover_x, cover_y, cover_x + COVER_W, cover_y + COVER_H), radius=6, fill=(40, 50, 65))
                draw.text((cover_x + 40, cover_y + 28), "No Cover", font=font_small, fill=(100, 110, 120))
        else:
            draw.rounded_rectangle((cover_x, cover_y, cover_x + COVER_W, cover_y + COVER_H), radius=6, fill=(40, 50, 65))
            draw.text((cover_x + 40, cover_y + 28), "No Cover", font=font_small, fill=(100, 110, 120))

        # 游戏明细表格：每人最多展示 Top15，其余合并为「其他」。
        display_games = prepared_games[idx]
        display_items = [
            (game["name"], _format_hours(game["minutes"]), game["color"])
            for game in display_games
        ]

        # 表格区域：左边界 = 头像右侧，右边界 = 封面左侧
        tbl_left = cx + TABLE_LEFT
        tbl_right = cover_x - 16
        name_max_w = (tbl_right - tbl_left) - TIME_COL_W - 8

        for row_i, (gname, gtime, gcolor) in enumerate(display_items):
            row_y = cy + TABLE_TOP + row_i * TABLE_ROW_H
            # 游戏名左对齐（截断 + 对应颜色）
            truncated = _truncate_text(draw, gname, font_game, name_max_w)
            draw_text_clipped(img, (tbl_left - 1, row_y, tbl_left + name_max_w, row_y + TABLE_ROW_H),
                              (tbl_left, row_y), truncated, font_game, fill=gcolor)
            # 时长右对齐（同色）
            time_bbox = draw.textbbox((0, 0), gtime, font=font_game)
            time_x = tbl_right - (time_bbox[2] - time_bbox[0])
            draw.text((time_x, row_y), gtime, font=font_game, fill=gcolor)

        # 分段彩色进度条（底部）
        bar_y = cy + ch - 20
        bar_x = tbl_left
        bar_w = tbl_right - tbl_left
        bar_h = 7
        bar_games = display_games
        bar_colors = [game["color"] for game in display_games]
        # 100%灰色背景条（作为满格基准）
        draw.rounded_rectangle((bar_x, bar_y, bar_x + bar_w, bar_y + bar_h), radius=bar_h//2, fill=(50, 55, 65, 255))
        # 实际填充进度条
        pct = clamp_ratio(totals[idx] / max_total_minutes) if totals[idx] is not None and max_total_minutes > 0 else None
        fill_w, _, _ = _draw_segment_bar(
            draw, bar_x, bar_y, bar_w, bar_h, bar_games, bar_colors,
            max_total=max_total_minutes, player_minutes=totals[idx] if pct is not None else 0.0,
        )
        if pct is not None:
            pct_text = f"{round(pct * 100)}%"
            extra = (font_path,) if font_path else ()
            font_pct = load_truetype("NotoSansHans-Regular.otf", 13, fallbacks=extra)
            draw.text((bar_x + fill_w + 8, bar_y - 2), pct_text, font=font_pct, fill=(180, 190, 200))

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format='PNG')
    return buf.getvalue()


async def _async_none():
    """异步返回None的辅助函数"""
    return None
