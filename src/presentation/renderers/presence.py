"""用户上线 / 下线（Presence）毛玻璃状态通知卡片渲染器。

画布规格对齐两张参考效果图：
- 基准尺寸 512x192（约 2.67:1），超长昵称先自动阶梯缩字号，必要时温和扩宽至 600px 并单行省略；
- 深海蓝青极光渐变背景 + 居中圆角毛玻璃主面板 + 面板外右下角版本号水印；
- 左侧圆形头像（带冰蓝高斯外发光 Halo Glow 与亮青细边，支持本地缓存与默认头像兜底）；
- 右侧三行排版：
  1) 纯白粗体玩家名称
  2) 发光圆点 + 状态主文案（天蓝「已上线」/ 银灰「已离线 · 本次在线 X.X小时」）
  3) 次级灰蓝时间副文案（「在线开始 HH:MM」/「离线时间 HH:MM」）
"""
from __future__ import annotations

import asyncio
from datetime import datetime

from PIL import Image, ImageDraw

from ...shared.render_images import encode_png
from ...shared.render_worker import run_render
from ..formatters.status import format_play_duration
from .game_start import get_avatar_frame_path, get_avatar_frame_url, get_avatar_path
from .glass_theme import (
    COLOR_OFFLINE,
    COLOR_ONLINE,
    TEXT_PRIMARY,
    TEXT_SUBTLE,
    draw_glass_panel,
    draw_glowing_dot,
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
MAX_IMG_W = 600
PANEL_MARGIN_X = 16
PANEL_TOP = 19
PANEL_BOTTOM = 171
PANEL_RADIUS = 16
AVATAR_SIZE = 90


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

    if is_online_event:
        status_text = "已上线"
        sub_text = f"在线开始 {clock_text}"
        dot_core = COLOR_ONLINE
        dot_glow = (92, 198, 255, 195)
        status_fill = (*COLOR_ONLINE, 255)
    else:
        mins = finite_number(online_minutes)
        duration_suffix = ""
        if mins is not None and 0 <= mins < 10**9:
            duration_suffix = f" · 本次在线 {format_play_duration(mins)}"
        status_text = f"已离线{duration_suffix}"
        sub_text = f"离线时间 {clock_text}"
        dot_core = COLOR_OFFLINE
        dot_glow = (165, 178, 196, 170)
        status_fill = (*COLOR_OFFLINE, 255)

    font_status = load_glass_font(22, weight="regular", font_path=font_path)
    font_sub = load_glass_font(15, weight="regular", font_path=font_path)
    font_name_probe = load_glass_font(30, weight="bold", font_path=font_path)

    measure = ImageDraw.Draw(Image.new("RGB", (4, 4)))
    avatar_x = PANEL_MARGIN_X + 14  # x=30，配合 90px 正圆头像中心落在 (75, 95)
    avatar_y = PANEL_TOP + ((PANEL_BOTTOM - PANEL_TOP) - AVATAR_SIZE) // 2
    text_x = avatar_x + AVATAR_SIZE + 20  # 140px，对齐参考图文字起始 X

    status_w = 18 + text_width(measure, status_text, font_status)
    probe_name_w = text_width(measure, display_name, font_name_probe)
    desired_right_pad = PANEL_MARGIN_X + 24
    # 默认保持 512x192；仅在文本较长时温和扩展到上限 600px
    needed_w = text_x + max(probe_name_w if probe_name_w <= 380 else 360, status_w) + desired_right_pad
    img_w = max(IMG_W, min(MAX_IMG_W, needed_w))
    img_h = IMG_H

    max_text_w = (img_w - PANEL_MARGIN_X - 20) - text_x
    fitted_name, font_name = fit_single_line(
        measure,
        display_name,
        max_text_w,
        sizes=(30, 26, 22, 19),
        weight="bold",
        font_path=font_path,
    )
    fitted_status, font_status_used = fit_single_line(
        measure,
        status_text,
        max(80, max_text_w - 18),
        sizes=(22, 19, 17),
        weight="regular",
        font_path=font_path,
    )

    avatar_img = load_image_rgba(avatar)
    accent = extract_accent_color(avatar_img, fallback=(62, 168, 232))
    secondary = (48, 168, 156) if is_online_event else (76, 138, 188)
    canvas = render_aurora_canvas(
        img_w,
        img_h,
        accent_primary=accent,
        accent_secondary=secondary,
    )

    # 居中高通透毛玻璃主面板
    draw_glass_panel(
        canvas,
        (PANEL_MARGIN_X, PANEL_TOP, img_w - PANEL_MARGIN_X - 1, PANEL_BOTTOM),
        radius=PANEL_RADIUS,
        blur_radius=20,
        tint=(212, 240, 255, 20),
        sheen_top_alpha=36,
        border_highlight=(255, 255, 255, 110),
        border_muted=(218, 242, 255, 28),
        border_width=1.25,
        shadow=True,
    )

    # 左侧严格同心圆形发光头像（上下线均使用冰蓝色柔光环，与两张参考图一致）
    paste_glowing_avatar(
        canvas,
        avatar_img,
        (avatar_x, avatar_y),
        AVATAR_SIZE,
        circle=True,
        halo_color=(116, 208, 255, 178),
        halo_blur=9,
        rim_color=(228, 246, 255, 230),
        avatar_frame=avatar_frame,
    )

    # 右侧三行文本区（垂直居中对齐参考图：Y=54 / 95 / 126）
    draw = ImageDraw.Draw(canvas)
    line1_y = 53
    line2_y = 95
    line3_y = 127

    draw.text((text_x, line1_y), fitted_name, font=font_name, fill=TEXT_PRIMARY)

    dot_cx = text_x + 4
    dot_cy = line2_y + 14
    draw_glowing_dot(
        canvas,
        (dot_cx, dot_cy),
        dot_core,
        dot_glow,
        core_radius=3,
        glow_radius=8,
    )
    draw.text((text_x + 17, line2_y), fitted_status, font=font_status_used, fill=status_fill)
    draw.text((text_x, line3_y), sub_text, font=font_sub, fill=TEXT_SUBTLE)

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
