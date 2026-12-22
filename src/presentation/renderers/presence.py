"""用户上线 / 下线（Presence）毛玻璃状态通知卡片渲染器。

画布规格与版式（左侧状态色条 + 右侧大号时间）：
- 画布固定 512x192（约 2.67:1）；超长昵称靠自动阶梯缩字号 + 单行省略号收进中部文字列，不扩宽画布；
- 深海蓝青极光渐变背景 + 居中圆角毛玻璃主面板 + 面板左缘状态色条 + 面板外右下角版本号水印；
- 左侧圆形头像（冰蓝高斯外发光 Halo Glow、亮青细边与外圈状态环，支持本地缓存与默认头像兜底），
  右下角叠加状态角标（上线实心发光点 / 离线空心环）；
- 右侧时间块：12px 时间标签（「上线时间」/「离线时间」）+ 38px 粗体时刻 + 状态色短横线；
- 中部两到三行：纯白粗体玩家名称、发光圆点 + 状态主文案（天蓝「已上线」/ 银灰「已离线」），
  下线时「本次在线 X」做成毛玻璃胶囊跟在状态后，放不下时自动换到第三行。
"""
from __future__ import annotations

import asyncio
from datetime import datetime

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageEnhance

from ...shared.fonts import font_px
from ...shared.render_images import encode_png
from ...shared.render_worker import run_render
from ..formatters.status import format_play_duration
from .game_start import get_avatar_frame_path, get_avatar_frame_url, get_avatar_path
from .glass_theme import (
    COLOR_OFFLINE,
    COLOR_ONLINE,
    PILL_DARK_FILL,
    PILL_DARK_OUTLINE,
    PILL_DARK_TEXT,
    TEXT_PRIMARY,
    _circle_ring_layer,
    _rounded_mask,
    draw_glass_border,
    draw_glass_panel,
    draw_glass_pill,
    draw_glowing_dot,
    draw_text_soft_shadow,
    draw_version_watermark,
    extract_accent_color,
    finite_number,
    fit_single_line,
    load_glass_font,
    load_image_rgba,
    paste_glowing_avatar,
    render_aurora_canvas,
    text_width,
)

IMG_W = 512
IMG_H = 192
PANEL_MARGIN_X = 16
PANEL_TOP = 19
PANEL_BOTTOM = 171
PANEL_RADIUS = 16
AVATAR_SIZE = 84
ACCENT_BAR_W = 5
STATUS_BADGE_SIZE = 24
TEXT_GAP = 20
MIDDLE_GAP = 16
RIGHT_PAD = 16
NAME_SIZES = (28, 25, 22, 20)
STATUS_SIZE = 21
CLOCK_SIZE = 38
CAPTION_SIZE = 12
CHIP_SIZES = (14, 13, 12)
CHIP_PAD_X = 9
CHIP_PAD_Y = 3
CHIP_GAP = 10
ROW_GAP = 9
ROW_GAP_WRAPPED = 7

# 上线（冰青→青绿）与下线（银灰）两套状态语义色：外圈状态环、头像光晕、时间标签与短横线
_PALETTE_ONLINE = {
    "ring_top": (168, 246, 255, 240),
    "ring_bottom": (98, 234, 182, 215),
    "halo": (116, 226, 232, 178),
    "secondary": (52, 190, 172),
    "caption": (196, 228, 246, 240),
    "status_glow": (92, 198, 255, 195),
    "badge_dot": (150, 246, 222),
    "badge_glow": (110, 232, 212, 190),
}
_PALETTE_OFFLINE = {
    "ring_top": (208, 216, 230, 185),
    "ring_bottom": (128, 140, 162, 115),
    "halo": (150, 166, 196, 100),
    "secondary": (72, 96, 136),
    "caption": (188, 200, 216, 235),
    "status_glow": (165, 178, 196, 150),
    "badge_dot": (176, 186, 202),
    "badge_glow": (150, 162, 184, 150),
}


def _format_clock(event_time: object) -> str:
    if event_time is None:
        return datetime.now().strftime("%H:%M")
    if isinstance(event_time, str):
        stripped = event_time.strip()
        if len(stripped) >= 5 and ":" in stripped[-5:]:
            return stripped[-5:]
    try:
        return datetime.fromtimestamp(float(event_time)).strftime("%H:%M")
    except (OSError, OverflowError, TypeError, ValueError):
        return datetime.now().strftime("%H:%M")


def _mute_towards(rgb: tuple[int, int, int], target: tuple[int, int, int], k: float) -> tuple[int, int, int]:
    """把头像氛围色向目标色靠拢 k（0~1），用于下线卡整体降饱和。"""
    return tuple(int(round(c * (1 - k) + t * k)) for c, t in zip(rgb, target))


def _draw_accent_bar(canvas: Image.Image, panel_box: tuple[int, int, int, int], pal: dict) -> None:
    """面板左缘状态色条：沿用面板圆角遮罩裁切，自上而下由 ring_top 渐变到 ring_bottom。"""
    x0, y0, x1, y1 = panel_box
    pw, ph = x1 - x0, y1 - y0
    if pw <= ACCENT_BAR_W or ph <= 2:
        return
    mask = _rounded_mask(pw, ph, PANEL_RADIUS).crop((0, 0, ACCENT_BAR_W, ph))
    ys = np.linspace(0.0, 1.0, ph, dtype=np.float32)[:, None]
    top = np.array(pal["ring_top"][:3], dtype=np.float32)
    bottom = np.array(pal["ring_bottom"][:3], dtype=np.float32)
    rgb = np.clip(top * (1.0 - ys) + bottom * ys, 0, 255).astype(np.uint8)
    arr = np.zeros((ph, ACCENT_BAR_W, 4), dtype=np.uint8)
    arr[:, :, :3] = rgb[:, None, :]
    arr[:, :, 3] = 232
    layer = Image.fromarray(arr, mode="RGBA")
    layer.putalpha(ImageChops.multiply(layer.getchannel("A"), mask))
    canvas.alpha_composite(layer, (x0, y0))


def _draw_status_ring(canvas: Image.Image, top_left: tuple[int, int], size: int, pal: dict, gap: int = 5) -> None:
    """头像外圈状态环：与头像严格同心的细环，上线冰青→青绿，下线银灰。"""
    ring = _circle_ring_layer(size + gap * 2, pal["ring_top"], pal["ring_bottom"], stroke_px=1.6)
    canvas.alpha_composite(ring, (int(top_left[0]) - gap, int(top_left[1]) - gap))


def _draw_status_badge(
    canvas: Image.Image,
    center: tuple[int, int],
    pal: dict,
    is_online_event: bool,
    size: int = STATUS_BADGE_SIZE,
) -> None:
    """头像右下角状态角标：深色底盘 + 状态细环，上线为实心发光点，下线为空心环。"""
    cx, cy = int(center[0]), int(center[1])
    pad = 6
    side = size + pad * 2
    hi = 4
    plate = Image.new("RGBA", (side * hi, side * hi), (0, 0, 0, 0))
    ImageDraw.Draw(plate).ellipse(
        (pad * hi, pad * hi, (pad + size) * hi - 1, (pad + size) * hi - 1),
        fill=(10, 20, 34, 218),
    )
    canvas.alpha_composite(plate.resize((side, side), Image.Resampling.LANCZOS), (cx - side // 2, cy - side // 2))
    ring = _circle_ring_layer(size, pal["ring_top"], pal["ring_bottom"], stroke_px=1.2)
    canvas.alpha_composite(ring, (cx - size // 2, cy - size // 2))
    if is_online_event:
        draw_glowing_dot(canvas, (cx, cy), pal["badge_dot"], pal["badge_glow"], core_radius=4, glow_radius=8)
    else:
        hollow = _circle_ring_layer(11, (206, 214, 228, 235), (152, 162, 182, 195), stroke_px=1.7)
        canvas.alpha_composite(hollow, (cx - 5, cy - 5))


def _chip_metrics(draw: ImageDraw.ImageDraw, text: str, max_width: int):
    """返回能放进 max_width 的时长胶囊 (font, pill_w, pill_h)，放不下返回 None。"""
    if max_width <= 0 or not text:
        return None
    for size in CHIP_SIZES:
        font = load_glass_font(size, weight="regular")
        bbox = draw.textbbox((0, 0), text, font=font)
        pill_w = int(bbox[2] - bbox[0]) + CHIP_PAD_X * 2
        pill_h = int(bbox[3] - bbox[1]) + CHIP_PAD_Y * 2 + 2
        if pill_w <= max_width:
            return font, pill_w, pill_h
    return None


def _draw_time_block(
    canvas: Image.Image,
    right: int,
    caption: str,
    clock_text: str,
    status_color: tuple[int, int, int],
    pal: dict,
    font_path: str | None = None,
) -> None:
    """右侧时间块：右对齐的时间标签 + 大号粗体时刻 + 状态色短横线。"""
    font_caption = load_glass_font(CAPTION_SIZE, weight="regular", font_path=font_path)
    font_clock = load_glass_font(CLOCK_SIZE, weight="bold", font_path=font_path)
    draw_text_soft_shadow(
        canvas, (right, 70), caption, font_caption, fill=pal["caption"], anchor="rm", alpha=95, blur=0.8
    )
    draw_text_soft_shadow(
        canvas, (right, 101), clock_text, font_clock, fill=TEXT_PRIMARY, anchor="rm", alpha=125, blur=1.4
    )
    bar_w, bar_h, hi = 34, 3, 4
    bar = Image.new("RGBA", (bar_w * hi, bar_h * hi), (0, 0, 0, 0))
    ImageDraw.Draw(bar).rounded_rectangle(
        (0, 0, bar_w * hi - 1, bar_h * hi - 1), radius=bar_h * 2, fill=(*status_color, 215)
    )
    canvas.alpha_composite(bar.resize((bar_w, bar_h), Image.Resampling.LANCZOS), (right - bar_w, 126))


def render_presence_image(
    player_name: str,
    kind: str = "online",
    *,
    avatar: object = None,
    avatar_frame: object = None,
    online_minutes: float | None = None,
    event_time: object = None,
    version: str | None = None,
    font_path: str | None = None,
) -> Image.Image:
    """同步绘制用户上线 / 下线毛玻璃卡片，返回 RGB PIL.Image。"""
    is_online_event = str(kind or "online").strip().lower() != "offline"
    display_name = str(player_name or "").strip() or "Steam 玩家"
    clock_text = _format_clock(event_time)
    pal = _PALETTE_ONLINE if is_online_event else _PALETTE_OFFLINE
    status_color = COLOR_ONLINE if is_online_event else COLOR_OFFLINE
    status_text = "已上线" if is_online_event else "已离线"
    caption = "上线时间" if is_online_event else "离线时间"

    chip_text = ""
    if not is_online_event:
        mins = finite_number(online_minutes)
        if mins is not None and 0 <= mins < 10**9:
            chip_text = f"本次在线 {format_play_duration(mins)}"

    measure = ImageDraw.Draw(Image.new("RGB", (4, 4)))
    font_status = load_glass_font(STATUS_SIZE, weight="regular", font_path=font_path)
    font_clock = load_glass_font(CLOCK_SIZE, weight="bold", font_path=font_path)
    font_caption = load_glass_font(CAPTION_SIZE, weight="regular", font_path=font_path)

    avatar_x = PANEL_MARGIN_X + ACCENT_BAR_W + 23  # x=44，避开左缘状态色条
    avatar_y = (PANEL_TOP + PANEL_BOTTOM - AVATAR_SIZE) // 2  # y=53，头像中心落在 (86, 95)
    text_x = avatar_x + AVATAR_SIZE + TEXT_GAP  # x=148

    clock_w = text_width(measure, clock_text, font_clock)
    time_block_w = max(clock_w, text_width(measure, caption, font_caption))
    status_w = 17 + text_width(measure, status_text, font_status)
    # 画布固定 512x192：长昵称只靠阶梯缩字号 + 单行省略号收进中部文字列，不再扩宽
    img_w = IMG_W
    img_h = IMG_H

    panel_box = (PANEL_MARGIN_X, PANEL_TOP, img_w - PANEL_MARGIN_X - 1, PANEL_BOTTOM)
    right = panel_box[2] - RIGHT_PAD
    max_text_w = (right - time_block_w - MIDDLE_GAP) - text_x

    fitted_name, font_name = fit_single_line(
        measure,
        display_name,
        max_text_w,
        sizes=NAME_SIZES,
        weight="bold",
        font_path=font_path,
    )

    # 时长胶囊优先跟在状态行后面，放不下时换到第三行
    chip = None
    chip_row = False
    if chip_text:
        chip = _chip_metrics(measure, chip_text, max_text_w - status_w - CHIP_GAP)
        if chip is None:
            chip = _chip_metrics(measure, chip_text, max_text_w)
            chip_row = chip is not None

    # 文字块整体垂直居中：昵称 / 状态行 /（换行时的）时长胶囊
    row_heights = [font_px(font_name, NAME_SIZES[0]), STATUS_SIZE]
    if chip is not None and chip_row:
        row_heights.append(chip[2])
    row_gap = ROW_GAP_WRAPPED if len(row_heights) > 2 else ROW_GAP
    block_h = sum(row_heights) + row_gap * (len(row_heights) - 1)
    cur_y = (PANEL_TOP + PANEL_BOTTOM - block_h) // 2
    row_centers = []
    for height in row_heights:
        row_centers.append(cur_y + height // 2)
        cur_y += height + row_gap

    avatar_img = load_image_rgba(avatar)
    accent = extract_accent_color(avatar_img, fallback=(62, 168, 232))
    if not is_online_event:
        accent = _mute_towards(accent, (86, 100, 134), 0.5)
        if avatar_img is not None:
            avatar_img = ImageEnhance.Brightness(ImageEnhance.Color(avatar_img).enhance(0.55)).enhance(0.92)
    canvas = render_aurora_canvas(
        img_w,
        img_h,
        accent_primary=accent,
        accent_secondary=pal["secondary"],
    )

    # 居中高通透毛玻璃主面板（先不描边，色条贴上后再统一重描连续外轮廓）
    draw_glass_panel(
        canvas,
        panel_box,
        radius=PANEL_RADIUS,
        blur_radius=20,
        tint=(212, 240, 255, 20),
        sheen_top_alpha=36,
        border_width=0.0,
        shadow=True,
    )
    _draw_accent_bar(canvas, panel_box, pal)
    draw_glass_border(
        canvas,
        panel_box,
        radius=PANEL_RADIUS,
        border_highlight=(255, 255, 255, 110),
        border_muted=(218, 242, 255, 28),
        border_width=1.25,
    )

    # 左侧严格同心圆形发光头像 + 外圈状态环 + 右下角状态角标
    paste_glowing_avatar(
        canvas,
        avatar_img,
        (avatar_x, avatar_y),
        AVATAR_SIZE,
        circle=True,
        halo_color=pal["halo"],
        halo_blur=9 if is_online_event else 7,
        rim_color=(228, 246, 255, 230) if is_online_event else (214, 222, 234, 185),
        avatar_frame=avatar_frame,
    )
    if not avatar_frame:
        _draw_status_ring(canvas, (avatar_x, avatar_y), AVATAR_SIZE, pal)
    _draw_status_badge(
        canvas,
        (avatar_x + AVATAR_SIZE - 7, avatar_y + AVATAR_SIZE - 7),
        pal,
        is_online_event,
    )

    # 右侧时间块
    _draw_time_block(canvas, right, caption, clock_text, status_color, pal, font_path=font_path)

    # 中部文字区（anchor="lm"：y 为行中线，与发光圆点、胶囊同一水平基线）
    draw_text_soft_shadow(
        canvas, (text_x, row_centers[0]), fitted_name, font_name, fill=TEXT_PRIMARY, anchor="lm", alpha=120, blur=1.2
    )
    draw_glowing_dot(
        canvas,
        (text_x + 4, row_centers[1]),
        status_color,
        pal["status_glow"],
        core_radius=3,
        glow_radius=8,
    )
    draw_text_soft_shadow(
        canvas, (text_x + 17, row_centers[1]), status_text, font_status, fill=(*status_color, 255), anchor="lm"
    )
    if chip is not None:
        chip_font, _, chip_h = chip
        chip_x = text_x if chip_row else text_x + status_w + CHIP_GAP
        chip_cy = row_centers[2] if chip_row else row_centers[1]
        draw_glass_pill(
            canvas,
            (int(chip_x), int(chip_cy) - chip_h // 2),
            chip_text,
            chip_font,
            text_color=PILL_DARK_TEXT,
            fill=PILL_DARK_FILL,
            outline=PILL_DARK_OUTLINE,
            pad_x=CHIP_PAD_X,
            pad_y=CHIP_PAD_Y,
        )

    # 面板外右下角版本号水印
    draw_version_watermark(canvas, version, right_pad=8, bottom_pad=4)

    return canvas.convert("RGB")


async def render_presence(
    data_dir: str,
    sid: str,
    player_name: str,
    avatar_url: str | None,
    kind: str = "online",
    *,
    online_minutes: float | None = None,
    event_time: object = None,
    proxy: str | None = None,
    version: str | None = None,
    font_path: str | None = None,
    include_avatar_frame: bool = False,
) -> bytes:
    """异步入口：拉取/命中本地头像缓存并渲染上下线毛玻璃卡片，返回 PNG bytes。"""

    async def _maybe_frame():
        if not include_avatar_frame:
            return None
        path = await get_avatar_frame_path(data_dir, str(sid), proxy=proxy)
        if path:
            return path
        url = await get_avatar_frame_url(str(sid), proxy=proxy)
        if not url:
            return None
        return await get_avatar_frame_path(data_dir, str(sid), url, proxy=proxy)

    avatar_path, frame_path = await asyncio.gather(
        get_avatar_path(data_dir, str(sid), avatar_url, proxy=proxy),
        _maybe_frame(),
        return_exceptions=True,
    )
    return await run_render(
        _render_presence_png,
        player_name,
        kind,
        avatar=avatar_path,
        avatar_frame=frame_path,
        online_minutes=online_minutes,
        event_time=event_time,
        version=version,
        font_path=font_path,
    )


def _render_presence_png(*args, **kwargs):
    return encode_png(render_presence_image(*args, **kwargs), optimize=True)
