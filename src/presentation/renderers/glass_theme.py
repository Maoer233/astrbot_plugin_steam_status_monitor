"""统一毛玻璃（Glassmorphism）视觉主题底座。

纯 Pillow + numpy 实现，无任何外部浏览器或重依赖：
- 高层次底层背景：有游戏封面时将封面放大铺满全画布做大半径高斯模糊（radius=32~36）与自适应压暗，让丰富色彩纹理从玻璃下方透出；无封面时绘制跨越面板边界的多重亮青/冰蓝/蓝紫弥散光斑；
- 高通透磨砂玻璃面板：局部 GaussianBlur 采样 + 低不透明度冰白/浅青左上→右下线性高光玻璃层 + 1.25px 左上亮右下弱立体折射描边 + 柔和悬浮外投影；
- 严格同心发光圆形/圆角头像（2x 超采样正圆 ellipse 遮罩与描边 + 居中裁切填充，杜绝非正方形或透明边导致的偏移空隙）；
- 发光状态圆点、毛玻璃胶囊标签（Pill/Badge）、发光进度条、面板内右下角 GameId 与画布外右下角版本号水印。
"""
from __future__ import annotations

from itertools import islice
import math
from typing import Iterable

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from ...shared.config_policy import (
    DEFAULT_RENDER_STYLE as DEFAULT_RENDER_STYLE,
    STYLE_CLASSIC as STYLE_CLASSIC,
    STYLE_GLASS as STYLE_GLASS,
    VALID_RENDER_STYLES as VALID_RENDER_STYLES,
    normalize_render_style as normalize_render_style,
    resolve_plugin_style as resolve_plugin_style,
    resolve_render_style as resolve_render_style,
    should_render_presence_image as should_render_presence_image,
)
from ...shared.fonts import load_truetype, replace_missing_glyphs
from ...shared.paths import IMAGES_DIR
from ...shared.render_images import contain_size, decode_image, require_target_size

# 核心语义色板（G2 提亮次级文字，保证缩略图 WCAG >= 4.5）
TEXT_PRIMARY = (255, 255, 255, 255)
TEXT_BODY = (232, 241, 250, 255)
TEXT_SUBTLE = (204, 216, 230, 255)
TEXT_MUTED = (176, 190, 206, 255)

COLOR_ONLINE = (142, 220, 255)
COLOR_OFFLINE = (176, 184, 198)
COLOR_PLAYING = (144, 232, 120)
COLOR_AWAY = (204, 184, 255)
COLOR_BUSY = (255, 120, 120)
COLOR_GOLD = (255, 216, 106)
COLOR_SUPERPOWER = (102, 192, 244)
COLOR_WATERMARK = (118, 156, 110, 235)
COLOR_PANEL_GAMEID = (204, 216, 230, 235)

# G1 像素级高光软膝压缩参数：解决嵌套面板不一致与局部亮斑吃字
GLASS_HIGHLIGHT_KNEE = 54.0
GLASS_HIGHLIGHT_SLOPE = 0.15

# 统一深色半透明胶囊配色（对比度高且全卡片风格统一）
PILL_DARK_FILL = (8, 16, 28, 88)
PILL_DARK_OUTLINE = (255, 255, 255, 48)
PILL_DARK_TEXT = (228, 238, 250, 255)

MAX_LINE_CHARS = 256
MAX_WRAP_CHARS = 512
MAX_WRAP_LINES = 8
_LINE_BREAKS = str.maketrans({"\r": " ", "\n": " ", "\t": " ", "\v": " ", "\f": " ", "\u0085": " ", "\u2028": " ", "\u2029": " "})


def finite_number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def clamp_ratio(value: object) -> float | None:
    number = finite_number(value)
    return min(1.0, max(0.0, number)) if number is not None else None


def load_glass_font(
    size: int,
    weight: str = "regular",
    font_path: str | None = None,
) -> ImageFont.ImageFont:
    """加载毛玻璃主题字体：bold 优先 HarmonyOS Bold / MiSans Bold 拉开字重层级，其余使用 HarmonyOS Medium。"""
    if weight == "bold":
        primary = "HarmonyOS_Sans_SC_Bold.ttf"
        fallbacks = (
            "MiSans-Bold.ttf",
            "HarmonyOS_Sans_SC_Medium.ttf",
            "NotoSansHans-Medium.otf",
            "MiSans-Regular.ttf",
        )
    elif weight == "medium":
        primary = "HarmonyOS_Sans_SC_Medium.ttf"
        fallbacks = ("NotoSansHans-Medium.otf", "MiSans-Bold.ttf", "MiSans-Regular.ttf")
    elif weight == "light":
        primary = "HarmonyOS_Sans_SC_Medium.ttf"
        fallbacks = ("MiSans-Light.ttf", "NotoSansHans-Regular.otf")
    else:
        primary = "HarmonyOS_Sans_SC_Medium.ttf"
        fallbacks = ("MiSans-Regular.ttf", "NotoSansHans-Regular.otf")
    extra = (font_path,) if font_path else ()
    return load_truetype(primary, int(size), fallbacks=(*fallbacks, *extra))


def _single_text(value: str) -> str:
    return value.replace("\r\n", "\n").translate(_LINE_BREAKS)


def _measure(draw, text, font) -> int:
    if not text:
        return 0
    bbox = draw.textbbox((0, 0), text, font=font)
    return max(0, int(bbox[2] - bbox[0]))


def text_width(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> int:
    """Measure only a bounded single-line preview for layout probes."""
    value = _single_text(str(text or "")[:MAX_LINE_CHARS])
    return _measure(draw, replace_missing_glyphs(value, font), font)


def _fitting_prefix(draw, value, font, max_width, suffix="") -> int:
    lo, hi = 0, len(value)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _measure(draw, value[:mid] + suffix, font) <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _truncate_value(draw, value, font, max_width, *, omitted=False) -> str:
    if max_width <= 0 or (not value and not omitted):
        return ""
    if not omitted and _measure(draw, value, font) <= max_width:
        return value
    ellipsis = "…"
    if _measure(draw, ellipsis, font) > max_width:
        return ""
    count = _fitting_prefix(draw, value, font, max_width, ellipsis)
    return value[:count] + ellipsis


def truncate_line(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
) -> str:
    """Normalize to one line, then use a bounded binary search and ellipsis."""
    raw = str(text or "")
    value = _single_text(raw[:MAX_LINE_CHARS])
    value = replace_missing_glyphs(value, font)
    return _truncate_value(draw, value, font, max_width, omitted=len(raw) > MAX_LINE_CHARS)


def fit_single_line(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: int,
    *,
    sizes: Iterable[int] = (30, 26, 22, 19),
    weight: str = "bold",
    font_path: str | None = None,
) -> tuple[str, ImageFont.ImageFont]:
    """按字号阶梯自动缩小；最小字号仍超宽时自动省略号截断。"""
    raw = str(text or "")
    value = _single_text(raw[:MAX_LINE_CHARS])
    omitted = len(raw) > MAX_LINE_CHARS
    for size in (list(islice(sizes, MAX_WRAP_LINES)) or [22]):
        font = load_glass_font(size, weight=weight, font_path=font_path)
        fitted = replace_missing_glyphs(value, font)
        if not omitted and _measure(draw, fitted, font) <= max_width:
            return fitted, font
    return _truncate_value(draw, fitted, font, max_width, omitted=omitted), font


def wrap_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
    *,
    max_lines: int | None = None,
) -> list[str]:
    """Wrap within hard character/line budgets; mark omitted content on the last line."""
    raw = str(text or "")
    if not raw or max_width <= 0:
        return [""]
    limit = max(1, min(MAX_WRAP_LINES, max_lines or MAX_WRAP_LINES))
    remaining = raw[:MAX_WRAP_CHARS].replace("\r\n", "\n").replace("\r", "\n")
    remaining = replace_missing_glyphs(remaining, font)
    lines = []
    while remaining and len(lines) < limit:
        head, separator, tail = remaining.partition("\n")
        line = _single_text(head[:MAX_LINE_CHARS])
        overflow = len(head) > MAX_LINE_CHARS or _measure(draw, line, font) > max_width
        if len(lines) == limit - 1:
            lines.append(_truncate_value(draw, line, font, max_width, omitted=(
                overflow or bool(separator and tail) or len(raw) > MAX_WRAP_CHARS
            )))
            return lines
        if overflow:
            count = _fitting_prefix(draw, line, font, max_width)
            lines.append(line[:count])
            remaining = remaining[max(1, count):]
        else:
            lines.append(line)
            remaining = tail
    if lines and len(raw) > MAX_WRAP_CHARS:
        lines[-1] = _truncate_value(draw, lines[-1], font, max_width, omitted=True)
    return lines or [""]


def draw_text_clipped(canvas: Image.Image, box, xy, text, font, **kwargs) -> None:
    """Draw only within a field box (including bearings and stroke pixels)."""
    x0, y0 = max(0, box[0]), max(0, box[1])
    x1, y1 = min(canvas.width, box[2]), min(canvas.height, box[3])
    if x1 <= x0 or y1 <= y0 or not text:
        return
    patch = canvas.crop((x0, y0, x1, y1))
    ImageDraw.Draw(patch).text((xy[0] - x0, xy[1] - y0), text, font=font, **kwargs)
    canvas.paste(patch, (x0, y0))


def load_image_rgba(image_or_path: object) -> Image.Image | None:
    """Compatibility helper for detached, budgeted decoding."""
    return decode_image(image_or_path)


def load_default_avatar() -> Image.Image:
    """加载内置默认头像 unknown_avatar.jpg，缺失时生成柔和灰蓝占位图。"""
    fallback_path = IMAGES_DIR / "unknown_avatar.jpg"
    loaded = load_image_rgba(fallback_path)
    if loaded is not None:
        return loaded
    placeholder = Image.new("RGBA", (128, 128), (38, 66, 94, 255))
    draw = ImageDraw.Draw(placeholder)
    draw.ellipse((40, 26, 88, 74), fill=(130, 175, 212, 200))
    draw.pieslice((22, 80, 106, 152), 180, 360, fill=(130, 175, 212, 200))
    return placeholder


def extract_accent_color(
    image_or_path: object,
    fallback: tuple[int, int, int] = (56, 148, 210),
) -> tuple[int, int, int]:
    """从头像或封面提取富有表现力的氛围主色，过滤极端黑白像素。"""
    img = load_image_rgba(image_or_path)
    if img is None:
        return fallback
    try:
        small = img.convert("RGB").resize((24, 24), Image.Resampling.BILINEAR)
        arr = np.asarray(small, dtype=np.float32)
        lum = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
        # 优先选取有一定饱和度和中等亮度的像素
        max_c = arr.max(axis=2)
        min_c = arr.min(axis=2)
        sat = max_c - min_c
        vivid_mask = (lum > 30.0) & (lum < 235.0) & (sat > 22.0)
        if np.any(vivid_mask):
            mean_rgb = arr[vivid_mask].mean(axis=0)
        else:
            mid_mask = (lum > 25.0) & (lum < 240.0)
            pixels = arr[mid_mask] if np.any(mid_mask) else arr.reshape(-1, 3)
            mean_rgb = pixels.mean(axis=0)
        blended = 0.68 * mean_rgb + 0.32 * np.array(fallback, dtype=np.float32)
        return tuple(int(np.clip(c, 32, 220)) for c in blended)
    except Exception:
        return fallback


def render_aurora_canvas(
    width: int,
    height: int,
    *,
    accent_primary: tuple[int, int, int] | None = None,
    accent_secondary: tuple[int, int, int] | None = None,
    cover_backdrop: object = None,
    cover_blur_radius: int = 32,
) -> Image.Image:
    """生成具有丰富色彩与明暗折射对比的底层背景（RGBA）。

    - 当传入 cover_backdrop 时：将封面放大铺满整个底层并执行大半径高斯模糊（radius=28~40）+ 自适应柔和压暗，
      让封面的真实色彩块与明暗层次从玻璃面板下方透出来；
    - 当无封面时：在深海蓝底色上绘制 3 个穿过玻璃面板边界的亮青/冰蓝/蓝紫弥散光斑（Radial Glow），
      使面板内外产生鲜明的「外侧清晰光斑渐变 vs 内侧磨砂折射」对比。
    """
    w, h = require_target_size((max(4, int(width)), max(4, int(height))))

    backdrop_img = load_image_rgba(cover_backdrop)
    if backdrop_img is not None:
        try:
            # 放大铺满底层（略裁掉 4% 边缘避免封面自带黑框）
            cover_rgb = backdrop_img.convert("RGB")
            fitted = ImageOps.fit(
                cover_rgb,
                (w, h),
                method=Image.Resampling.BICUBIC,
                bleed=0.04,
                centering=(0.5, 0.45),
            )
            # 适度提升色彩饱和度，使模糊后的色块依然鲜活不发灰
            vivid = ImageEnhance.Color(fitted).enhance(1.25)
            # 大半径高斯模糊（长图使用 1/2 缩放等效大半径加速）
            blur_r = max(18, int(cover_blur_radius))
            if w * h > 600_000:
                sw, sh = max(32, w // 2), max(32, h // 2)
                blurred = (
                    vivid.resize((sw, sh), Image.Resampling.BILINEAR)
                    .filter(ImageFilter.GaussianBlur(radius=max(12, blur_r // 2)))
                    .resize((w, h), Image.Resampling.BICUBIC)
                )
            else:
                blurred = vivid.filter(ImageFilter.GaussianBlur(radius=blur_r))

            # 自适应压暗防刺眼，同时保留丰富明暗纹理供玻璃折射
            arr_bg = np.asarray(blurred, dtype=np.float32)
            mean_lum = float(
                (0.299 * arr_bg[:, :, 0] + 0.587 * arr_bg[:, :, 1] + 0.114 * arr_bg[:, :, 2]).mean()
            )
            # 亮封面多压暗一些，深色封面少压暗，把底图亮度锚定在既有色彩又不抢白字的区间
            darken_scale = float(np.clip(82.0 / max(mean_lum, 55.0), 0.42, 0.78))
            ys = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
            xs = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]
            # 四角微暗晕（Vignette）+ 左上与中上轻柔光感提升层次
            vignette = 1.0 - 0.24 * (((xs - 0.45) / 0.75) ** 2 + ((ys - 0.48) / 0.75) ** 2)
            vignette = np.clip(vignette, 0.68, 1.04)[..., None]

            deep_tint = np.array([12.0, 26.0, 44.0], dtype=np.float32)
            toned = arr_bg * (darken_scale * vignette) + deep_tint * 0.22
            canvas = Image.fromarray(np.clip(toned, 0, 255).astype(np.uint8), mode="RGB").convert("RGBA")
            return canvas
        except Exception:
            pass

    # 无封面模式：深海蓝基底 + 穿过面板边界的高辨识度弥散极光光斑
    grid_w = min(w, 240)
    grid_h = min(h, max(96, min(380, h // 4)))

    xs = np.linspace(0.0, 1.0, grid_w, dtype=np.float32)[None, :]
    ys = np.linspace(0.0, 1.0, grid_h, dtype=np.float32)[:, None]

    # 深邃夜海蓝基底（让亮色弥散光斑形成鲜明明暗跨度）
    base_tl = np.array([16.0, 38.0, 66.0], dtype=np.float32)
    base_tr = np.array([11.0, 26.0, 48.0], dtype=np.float32)
    base_bl = np.array([18.0, 48.0, 82.0], dtype=np.float32)
    base_br = np.array([9.0, 20.0, 38.0], dtype=np.float32)

    top = base_tl * (1.0 - xs)[..., None] + base_tr * xs[..., None]
    bot = base_bl * (1.0 - xs)[..., None] + base_br * xs[..., None]
    rgb = top * (1.0 - ys)[..., None] + bot * ys[..., None]

    # 3 个跨越面板边界的高对比 Radial Glow 光斑 + 1 条斜向极光亮带：
    # 光斑 1（左上/左边缘跨越面板边界）：亮冰青蓝
    c1 = np.array(accent_primary or (66, 178, 242), dtype=np.float32)
    c1 = np.clip(c1 * 1.18, 48, 235)
    # 光斑 2（中上偏右跨越面板上边界）：通透极光青绿
    c2 = np.array(accent_secondary or (48, 172, 158), dtype=np.float32)
    c2 = np.clip(c2 * 1.15, 44, 225)
    # 光斑 3（右下偏内跨越面板下/右边界）：梦幻蓝紫柔光
    c3 = np.array((96, 122, 224), dtype=np.float32)

    g1 = np.exp(-(((xs - 0.14) / 0.21) ** 2 + ((ys - 0.22) / 0.38) ** 2))[..., None]
    g2 = np.exp(-(((xs - 0.56) / 0.22) ** 2 + ((ys - 0.10) / 0.34) ** 2))[..., None]
    g3 = np.exp(-(((xs - 0.84) / 0.24) ** 2 + ((ys - 0.86) / 0.38) ** 2))[..., None]
    # 斜向穿过面板边角的微光折射带，强化面板外清晰 vs 面板内磨砂的视觉断层
    ribbon = np.exp(-(((xs * 0.72 + ys * 0.52 - 0.36) / 0.11) ** 2))[..., None]

    rgb = rgb * (1.0 - 0.56 * g1) + c1 * (0.56 * g1)
    rgb = rgb * (1.0 - 0.50 * g2) + c2 * (0.50 * g2)
    rgb = rgb * (1.0 - 0.44 * g3) + c3 * (0.44 * g3)
    rgb = rgb + np.array([36.0, 82.0, 112.0], dtype=np.float32) * (0.24 * ribbon)

    arr = np.clip(rgb, 0, 255).astype(np.uint8)
    small_img = Image.fromarray(arr, mode="RGB")
    return small_img.resize((w, h), Image.Resampling.BICUBIC).convert("RGBA")


def prepare_blurred_backdrop(canvas: Image.Image, blur_radius: int = 20) -> Image.Image:
    """预生成整张背景的磨砂高斯模糊副本（1/2 降采样加速），供多卡片长图切片复用。"""
    w, h = canvas.size
    sw = max(2, w // 2)
    sh = max(2, h // 2)
    small = canvas.convert("RGB").resize((sw, sh), Image.Resampling.BILINEAR)
    blurred = small.filter(ImageFilter.GaussianBlur(radius=max(4, blur_radius // 2)))
    return blurred.resize((w, h), Image.Resampling.BICUBIC).convert("RGBA")


def _rounded_mask(width: int, height: int, radius: int) -> Image.Image:
    """2x 超采样抗锯齿圆角矩形遮罩。"""
    scale = 2
    mw, mh = max(2, width * scale), max(2, height * scale)
    mask_hi = Image.new("L", (mw, mh), 0)
    r = min(radius * scale, mw // 2, mh // 2)
    ImageDraw.Draw(mask_hi).rounded_rectangle((0, 0, mw - 1, mh - 1), radius=r, fill=255)
    return mask_hi.resize((width, height), Image.Resampling.LANCZOS)


def _circle_mask(size: int) -> Image.Image:
    """4x 超采样严格几何同心正圆遮罩，杜绝 rounded_rectangle 近似圆产生的像素偏心。"""
    scale = 4
    hi = max(4, size * scale)
    mask_hi = Image.new("L", (hi, hi), 0)
    ImageDraw.Draw(mask_hi).ellipse((0, 0, hi - 1, hi - 1), fill=255)
    return mask_hi.resize((size, size), Image.Resampling.LANCZOS)


def _circle_ring_layer(
    size: int,
    top_color: tuple[int, int, int, int],
    bottom_color: tuple[int, int, int, int],
    stroke_px: float = 1.4,
) -> Image.Image:
    """4x 超采样严格同心正圆高光描边层（与 _circle_mask 共享完全相同的几何圆心与外径）。"""
    scale = 4
    hi = max(8, size * scale)
    stroke_hi = max(2, int(round(stroke_px * scale)))

    ring_hi = Image.new("L", (hi, hi), 0)
    d = ImageDraw.Draw(ring_hi)
    d.ellipse((0, 0, hi - 1, hi - 1), fill=255)
    if hi > stroke_hi * 2:
        d.ellipse((stroke_hi, stroke_hi, hi - 1 - stroke_hi, hi - 1 - stroke_hi), fill=0)
    ring_lo = ring_hi.resize((size, size), Image.Resampling.LANCZOS)

    ys = np.linspace(0.0, 1.0, size, dtype=np.float32)[:, None]
    xs = np.linspace(0.0, 1.0, size, dtype=np.float32)[None, :]
    t = np.clip(0.65 * ys + 0.35 * xs, 0.0, 1.0)[..., None]
    c_top = np.array(top_color, dtype=np.float32)
    c_bot = np.array(bottom_color, dtype=np.float32)
    grad = np.clip(c_top * (1.0 - t) + c_bot * t, 0, 255).astype(np.uint8)

    ring_alpha = np.asarray(ring_lo, dtype=np.float32) / 255.0
    grad[:, :, 3] = np.clip(grad[:, :, 3].astype(np.float32) * ring_alpha, 0, 255).astype(np.uint8)
    return Image.fromarray(grad, mode="RGBA")


def _directional_border_layer(
    width: int,
    height: int,
    radius: int,
    top_color: tuple[int, int, int, int],
    bottom_color: tuple[int, int, int, int],
    stroke_px: float = 1.25,
) -> Image.Image:
    """生成左上亮、右下弱的高光毛玻璃立体折射描边层（2x 超采样抗锯齿）。"""
    scale = 2
    bw, bh = max(4, width * scale), max(4, height * scale)
    r = min(radius * scale, bw // 2, bh // 2)
    stroke_hi = max(2, int(round(stroke_px * scale)))

    ring_mask = Image.new("L", (bw, bh), 0)
    d = ImageDraw.Draw(ring_mask)
    d.rounded_rectangle((0, 0, bw - 1, bh - 1), radius=r, fill=255)
    inner_r = max(0, r - stroke_hi)
    if bw > stroke_hi * 2 and bh > stroke_hi * 2:
        d.rounded_rectangle(
            (stroke_hi, stroke_hi, bw - 1 - stroke_hi, bh - 1 - stroke_hi),
            radius=inner_r,
            fill=0,
        )
    ring_lo = ring_mask.resize((width, height), Image.Resampling.LANCZOS)

    # 左上 → 右下斜向光泽衰减
    ys = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    xs = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]
    t = np.clip(0.58 * ys + 0.42 * xs, 0.0, 1.0)[..., None]
    c_top = np.array(top_color, dtype=np.float32)
    c_bot = np.array(bottom_color, dtype=np.float32)
    grad = np.clip(c_top * (1.0 - t) + c_bot * t, 0, 255).astype(np.uint8)

    ring_alpha = np.asarray(ring_lo, dtype=np.float32) / 255.0
    grad[:, :, 3] = np.clip(grad[:, :, 3].astype(np.float32) * ring_alpha, 0, 255).astype(np.uint8)
    return Image.fromarray(grad, mode="RGBA")


def draw_glass_border(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    *,
    radius: int = 18,
    border_highlight: tuple[int, int, int, int] = (255, 255, 255, 108),
    border_muted: tuple[int, int, int, int] = (215, 238, 255, 28),
    border_width: float = 1.25,
) -> None:
    """独立绘制面板左上亮、右下弱的高光立体折射外边框（便于左贴边封面后重描连续轮廓）。"""
    if border_width <= 0:
        return
    x0, y0, x1, y1 = (int(box[0]), int(box[1]), int(box[2]), int(box[3]))
    pw, ph = x1 - x0, y1 - y0
    if pw <= 2 or ph <= 2:
        return
    border = _directional_border_layer(
        pw,
        ph,
        radius,
        top_color=border_highlight,
        bottom_color=border_muted,
        stroke_px=border_width,
    )
    canvas.alpha_composite(border, (x0, y0))


def paste_feathered_left_cover(
    canvas: Image.Image,
    cover: Image.Image | None,
    panel_box: tuple[int, int, int, int],
    *,
    cover_w: int = 118,
    radius: int = 16,
    feather_w: int = 22,
    placeholder_text: str | None = "STEAM",
) -> None:
    """方案 B′：左贴边撑满面板高度 + 右缘横向羽化渐隐融进毛玻璃底。"""
    px0, py0, px1, py1 = (int(panel_box[0]), int(panel_box[1]), int(panel_box[2]), int(panel_box[3]))
    pw, ph = px1 - px0, py1 - py0
    cw = min(max(16, int(cover_w)), pw)
    if cw <= 4 or ph <= 4:
        return

    # 复用面板同款圆角遮罩的左切片，保证左上、左下角弧度与外面板 100% 吻合
    left_round_mask = _rounded_mask(pw, ph, radius).crop((0, 0, cw, ph))

    # 右侧 feather_w 像素平滑渐隐：alpha = 255 * (1 - t)^1.6
    fw = min(max(1, int(feather_w)), cw)
    ramp = np.full((cw,), 255.0, dtype=np.float32)
    t = np.linspace(0.0, 1.0, fw, dtype=np.float32)
    ramp[cw - fw :] = 255.0 * ((1.0 - t) ** 1.6)
    ramp_2d = np.broadcast_to(ramp[None, :], (ph, cw))
    base_mask_arr = np.asarray(left_round_mask, dtype=np.float32) / 255.0
    combined_mask = Image.fromarray(
        np.clip(ramp_2d * base_mask_arr, 0.0, 255.0).astype(np.uint8),
        mode="L",
    )

    layer: Image.Image | None = None
    if cover is not None:
        try:
            fitted = ImageOps.fit(
                cover.convert("RGB"),
                (cw, ph),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.4),
            ).convert("RGBA")
            layer = fitted
        except Exception:
            layer = None

    if layer is None:
        layer = Image.new("RGBA", (cw, ph), (16, 34, 54, 155))
        if placeholder_text:
            d = ImageDraw.Draw(layer)
            font = load_glass_font(14, weight="bold")
            d.text(
                ((cw - fw // 2) / 2, ph / 2),
                placeholder_text,
                font=font,
                fill=(182, 222, 250, 215),
                anchor="mm",
            )

    orig_alpha = np.asarray(layer.getchannel("A"), dtype=np.float32) / 255.0
    final_alpha = Image.fromarray(
        np.clip(np.asarray(combined_mask, dtype=np.float32) * orig_alpha, 0.0, 255.0).astype(np.uint8),
        mode="L",
    )
    layer.putalpha(final_alpha)
    canvas.alpha_composite(layer, (px0, py0))


def draw_alpha_line(
    canvas: Image.Image,
    xy: tuple[int, int, int, int],
    fill: tuple[int, int, int, int],
    width: int = 1,
) -> None:
    """G3 修复：在局部小透明图层上绘制半透明线条并 alpha_composite 合成，避免长图全画布分配。"""
    x0, y0, x1, y1 = (int(xy[0]), int(xy[1]), int(xy[2]), int(xy[3]))
    pad = max(2, int(width) + 1)
    bx0 = max(0, min(x0, x1) - pad)
    by0 = max(0, min(y0, y1) - pad)
    bx1 = min(canvas.width, max(x0, x1) + pad + 1)
    by1 = min(canvas.height, max(y0, y1) + pad + 1)
    if bx1 <= bx0 or by1 <= by0:
        return
    patch = Image.new("RGBA", (bx1 - bx0, by1 - by0), (0, 0, 0, 0))
    ImageDraw.Draw(patch).line((x0 - bx0, y0 - by0, x1 - bx0, y1 - by0), fill=fill, width=width)
    canvas.alpha_composite(patch, (bx0, by0))


def draw_text_soft_shadow(
    canvas: Image.Image,
    xy: tuple[float, float],
    text: str,
    font: ImageFont.ImageFont,
    *,
    fill: tuple[int, int, int, int] | tuple[int, int, int] | None = None,
    anchor: str | None = None,
    alpha: int = 130,
    blur: float = 1.2,
    dy: int = 1,
) -> None:
    """G3 修复：在局部透明小图层上绘制高斯模糊柔和字影（及可选前景文字）并真正做 Alpha 混合。"""
    measure = ImageDraw.Draw(canvas)
    value = truncate_line(measure, text, font, canvas.width)
    if not value:
        return
    bbox = measure.textbbox(xy, value, font=font, anchor=anchor)
    pad = max(6, int(round(blur * 3)) + abs(int(dy)) + 3)
    bx0 = max(0, int(bbox[0]) - pad)
    by0 = max(0, int(bbox[1]) - pad)
    bx1 = min(canvas.width, int(bbox[2]) + pad)
    by1 = min(canvas.height, int(bbox[3]) + pad)
    if bx1 <= bx0 or by1 <= by0:
        return
    pw, ph = bx1 - bx0, by1 - by0
    lx, ly = xy[0] - bx0, xy[1] - by0

    shadow_patch = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    if alpha > 0:
        ImageDraw.Draw(shadow_patch).text(
            (lx, ly + dy),
            value,
            font=font,
            fill=(0, 0, 0, int(alpha)),
            anchor=anchor,
        )
        if blur > 0:
            shadow_patch = shadow_patch.filter(ImageFilter.GaussianBlur(radius=blur))

    if fill is not None:
        fg_col = (*fill, 255) if len(fill) == 3 else fill
        fg_patch = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
        ImageDraw.Draw(fg_patch).text((lx, ly), value, font=font, fill=fg_col, anchor=anchor)
        shadow_patch = Image.alpha_composite(shadow_patch, fg_patch)

    canvas.alpha_composite(shadow_patch, (bx0, by0))


def draw_glass_panel(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    *,
    radius: int = 18,
    blur_radius: int = 20,
    tint: tuple[int, int, int, int] = (210, 236, 255, 22),
    sheen_top_alpha: int = 34,
    border_highlight: tuple[int, int, int, int] = (255, 255, 255, 108),
    border_muted: tuple[int, int, int, int] = (215, 238, 255, 28),
    border_width: float = 1.25,
    shadow: bool = True,
    preblurred_bg: Image.Image | None = None,
) -> None:
    """在 canvas 上原地合成一块高通透度毛玻璃圆角面板。

    材质层次：
    1) 外侧柔和悬浮投影；
    2) 面板下方背景区域大半径高斯磨砂采样（彻底雾化下方跨界光斑与封面纹理）；
    3) 低不透明度清透冰白/浅青玻璃叠色 + 左上→右下斜向光线折射渐变（避免深色压死成实心板）；
    4) 1.25px 左上高光、右下柔和收弱的玻璃厚度描边。
    """
    x0, y0, x1, y1 = (int(box[0]), int(box[1]), int(box[2]), int(box[3]))
    pw, ph = x1 - x0, y1 - y0
    if pw <= 2 or ph <= 2:
        return

    # 1. 柔和悬浮外投影（仅在面板外围自然扩散，不污染透明玻璃内部）
    if shadow:
        pad = 18
        sw, sh = pw + pad * 2, ph + pad * 2
        s_mask = Image.new("L", (sw, sh), 0)
        ImageDraw.Draw(s_mask).rounded_rectangle(
            (pad + 1, pad + 5, pad + pw - 2, pad + ph + 4),
            radius=radius,
            fill=110,
        )
        s_mask = s_mask.filter(ImageFilter.GaussianBlur(radius=9))
        # 挖空面板内部区域，避免黑色阴影垫在半透明玻璃正下方导致玻璃发暗发脏！
        cutout = Image.new("L", (sw, sh), 255)
        ImageDraw.Draw(cutout).rounded_rectangle(
            (pad, pad, pad + pw - 1, pad + ph - 1),
            radius=radius,
            fill=0,
        )
        s_mask = ImageChops.multiply(s_mask, cutout)
        shadow_fill = Image.new("RGBA", (sw, sh), (3, 8, 18, 255))
        shadow_fill.putalpha(s_mask)
        canvas.alpha_composite(shadow_fill, (x0 - pad, y0 - pad))

    # 2. 底层背景局部高斯磨砂采样
    cw, ch = canvas.size
    cx0, cy0 = max(0, x0), max(0, y0)
    cx1, cy1 = min(cw, x1), min(ch, y1)
    if cx1 <= cx0 or cy1 <= cy0:
        return

    if preblurred_bg is not None:
        sampled = preblurred_bg.crop((cx0, cy0, cx1, cy1)).convert("RGBA")
    else:
        # 多采样外围 blur_radius 邻域再模糊后裁回，消除面板边缘采样黑边伪影
        pad_b = max(0, int(blur_radius))
        sx0, sy0 = max(0, cx0 - pad_b), max(0, cy0 - pad_b)
        sx1, sy1 = min(cw, cx1 + pad_b), min(ch, cy1 + pad_b)
        expanded = canvas.crop((sx0, sy0, sx1, sy1)).convert("RGB")
        if blur_radius > 0:
            expanded = expanded.filter(ImageFilter.GaussianBlur(radius=blur_radius))
        sampled = expanded.crop((cx0 - sx0, cy0 - sy0, cx1 - sx0, cy1 - sy0)).convert("RGBA")

    if sampled.size != (pw, ph):
        full_sample = Image.new("RGBA", (pw, ph), (18, 38, 62, 255))
        full_sample.paste(sampled, (cx0 - x0, cy0 - y0))
        sampled = full_sample

    # 自适应对比度保护：仅当底层封面局部过亮（如浅蓝天空/白雪封面）时轻度压低高亮噪点，保留彩色通透感同时确保亮字锐利可读
    samp_arr = np.asarray(sampled, dtype=np.float32)
    samp_lum = float(
        (0.299 * samp_arr[:, :, 0] + 0.587 * samp_arr[:, :, 1] + 0.114 * samp_arr[:, :, 2]).mean()
    )
    if samp_lum > 82.0:
        guard_alpha = int(np.clip((samp_lum - 82.0) * 0.75, 8.0, 48.0))
        sampled = Image.alpha_composite(sampled, Image.new("RGBA", (pw, ph), (10, 22, 38, guard_alpha)))

    # 3. 轻盈低不透明度玻璃微调叠色 + 左上→右下斜向光泽折射层
    if tint and tint[3] > 0:
        tint_layer = Image.new("RGBA", (pw, ph), tint)
        sampled = Image.alpha_composite(sampled, tint_layer)

    if sheen_top_alpha > 0:
        ys = np.linspace(0.0, 1.0, ph, dtype=np.float32)[:, None]
        xs = np.linspace(0.0, 1.0, pw, dtype=np.float32)[None, :]
        # 左上高光 -> 右下清透
        diag = np.clip(1.0 - (0.62 * ys + 0.38 * xs), 0.0, 1.0) ** 1.45
        bottom_rim = np.clip((0.5 * ys + 0.5 * xs) - 0.55, 0.0, 0.45) * 0.25
        alpha_map = np.clip((diag + bottom_rim) * sheen_top_alpha, 4.0, 255.0).astype(np.uint8)
        sheen_arr = np.empty((ph, pw, 4), dtype=np.uint8)
        sheen_arr[:, :, 0] = 228
        sheen_arr[:, :, 1] = 244
        sheen_arr[:, :, 2] = 255
        sheen_arr[:, :, 3] = alpha_map
        sampled = Image.alpha_composite(sampled, Image.fromarray(sheen_arr, mode="RGBA"))

    # G1 像素级高光软膝压缩：超过 GLASS_HIGHLIGHT_KNEE 的高光只保留 15% 增量，彻底解决亮封面发白吃字与嵌套面板不一致
    if GLASS_HIGHLIGHT_KNEE is not None:
        arr = np.asarray(sampled, dtype=np.float32).copy()
        lum = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
        over = np.maximum(lum - GLASS_HIGHLIGHT_KNEE, 0.0)
        new_lum = np.where(
            lum > GLASS_HIGHLIGHT_KNEE,
            GLASS_HIGHLIGHT_KNEE + over * GLASS_HIGHLIGHT_SLOPE,
            lum,
        )
        scale = np.where(lum > 1e-3, new_lum / np.maximum(lum, 1e-3), 1.0)
        arr[:, :, :3] *= scale[..., None]
        sampled = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), mode="RGBA")

    # 圆角裁切并贴回画布
    panel_mask = _rounded_mask(pw, ph, radius)
    sampled.putalpha(panel_mask)
    canvas.alpha_composite(sampled, (x0, y0))

    # 4. 左上亮、右下弱的玻璃边缘折射高光细描边
    draw_glass_border(
        canvas,
        box,
        radius=radius,
        border_highlight=border_highlight,
        border_muted=border_muted,
        border_width=border_width,
    )


def paste_rounded_image(
    canvas: Image.Image,
    image: Image.Image | None,
    box: tuple[int, int, int, int],
    *,
    radius: int = 8,
    fit_mode: str = "cover",
    placeholder_text: str | None = "STEAM",
    border_color: tuple[int, int, int, int] | None = (255, 255, 255, 85),
) -> None:
    """将封面或图片圆角裁切后绘制到 box；图片缺失时绘制半透明毛玻璃占位块。"""
    x0, y0, x1, y1 = (int(box[0]), int(box[1]), int(box[2]), int(box[3]))
    w, h = x1 - x0, y1 - y0
    if w <= 2 or h <= 2:
        return
    mask = _rounded_mask(w, h, radius)
    if image is not None:
        try:
            rgb = image.convert("RGBA")
            if fit_mode == "contain":
                bg = Image.new("RGBA", (w, h), (14, 30, 48, 135))
                contained = rgb.resize(contain_size(rgb.size, (w, h)), Image.Resampling.LANCZOS)
                bg.alpha_composite(
                    contained,
                    ((w - contained.width) // 2, (h - contained.height) // 2),
                )
                fitted = bg
            else:
                fitted = ImageOps.fit(rgb, (w, h), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
            fitted.putalpha(mask)
            canvas.alpha_composite(fitted, (x0, y0))
        except Exception:
            image = None

    if image is None:
        ph = Image.new("RGBA", (w, h), (16, 34, 54, 120))
        if placeholder_text:
            ph_draw = ImageDraw.Draw(ph)
            font = load_glass_font(min(14, max(11, h // 4)), weight="bold")
            ph_draw.text(
                (w / 2, h / 2),
                placeholder_text,
                font=font,
                fill=(180, 220, 248, 215),
                anchor="mm",
            )
        ph.putalpha(ImageChops.multiply(ph.getchannel("A"), mask))
        canvas.alpha_composite(ph, (x0, y0))

    if border_color is not None:
        border = _directional_border_layer(
            w,
            h,
            radius,
            border_color,
            (border_color[0], border_color[1], border_color[2], max(22, border_color[3] // 3)),
            1.0,
        )
        canvas.alpha_composite(border, (x0, y0))


def paste_glowing_avatar(
    canvas: Image.Image,
    avatar: object,
    top_left: tuple[int, int],
    size: int,
    *,
    circle: bool = True,
    radius: int = 16,
    halo_color: tuple[int, int, int, int] = (118, 208, 255, 165),
    halo_blur: int = 9,
    rim_color: tuple[int, int, int, int] | None = (228, 246, 255, 225),
    avatar_frame: object = None,
) -> None:
    """绘制严格同心对齐的发光头像（Halo Glow 外发光 + 居中满幅裁剪 + 同心亮边 + 透明头像框）。"""
    ax, ay = int(top_left[0]), int(top_left[1])
    sz = max(8, int(size))
    av_img = load_image_rgba(avatar)
    if av_img is None:
        av_img = load_default_avatar()

    # 1. 同心外发光 Halo Glow（以精确框 (pad, pad, pad+sz-1, pad+sz-1) 为基准向外对称扩展）
    if halo_color and halo_color[3] > 0 and halo_blur > 0:
        pad = halo_blur * 2 + 6
        gw = sz + pad * 2
        glow_layer = Image.new("RGBA", (gw, gw), (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow_layer)
        spread = 2
        g_box = (pad - spread, pad - spread, pad + sz - 1 + spread, pad + sz - 1 + spread)
        if circle:
            gd.ellipse(g_box, fill=halo_color)
        else:
            gd.rounded_rectangle(g_box, radius=radius + spread, fill=halo_color)
        glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=halo_blur))
        canvas.alpha_composite(glow_layer, (ax - pad, ay - pad))

    # 2. 头像本体：先铺实心底板消除源图边缘非对称透明像素，再居中满幅裁切，配合严格同心圆遮罩
    solid_backing = Image.new("RGBA", av_img.size, (22, 42, 64, 255))
    flattened = Image.alpha_composite(solid_backing, av_img).convert("RGB")
    fitted = ImageOps.fit(
        flattened,
        (sz, sz),
        method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.5),
    ).convert("RGBA")

    mask = _circle_mask(sz) if circle else _rounded_mask(sz, sz, radius)
    fitted.putalpha(mask)
    canvas.alpha_composite(fitted, (ax, ay))

    # 3. 严格同心的边缘细亮圈
    if rim_color is not None:
        muted_rim = (rim_color[0], rim_color[1], rim_color[2], max(75, rim_color[3] // 2))
        if circle:
            rim = _circle_ring_layer(sz, rim_color, muted_rim, stroke_px=1.35)
        else:
            rim = _directional_border_layer(sz, sz, radius, rim_color, muted_rim, stroke_px=1.35)
        canvas.alpha_composite(rim, (ax, ay))

    # 4. 可选 Steam 头像框叠加（保留透明通道，严格同心居中）
    frame_img = load_image_rgba(avatar_frame)
    if frame_img is not None:
        try:
            extra = max(10, round(sz * 0.18))
            if extra % 2 == 1:
                extra += 1
            frame_sz = sz + extra
            offset = extra // 2
            frame_resized = frame_img.resize((frame_sz, frame_sz), Image.Resampling.LANCZOS)
            canvas.alpha_composite(frame_resized, (ax - offset, ay - offset))
        except Exception:
            pass


def draw_glowing_dot(
    canvas: Image.Image,
    center: tuple[int, int],
    core_color: tuple[int, int, int],
    glow_color: tuple[int, int, int, int] | None = None,
    *,
    core_radius: int = 4,
    glow_radius: int = 9,
) -> None:
    """绘制发光状态指示圆点。"""
    cx, cy = int(center[0]), int(center[1])
    pad = glow_radius * 2 + 4
    size = pad * 2
    layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    g_col = glow_color or (core_color[0], core_color[1], core_color[2], 185)
    d.ellipse(
        (pad - glow_radius + 2, pad - glow_radius + 2, pad + glow_radius - 2, pad + glow_radius - 2),
        fill=g_col,
    )
    layer = layer.filter(ImageFilter.GaussianBlur(radius=max(2, glow_radius // 2)))

    core_hi = Image.new("RGBA", (size * 2, size * 2), (0, 0, 0, 0))
    cd = ImageDraw.Draw(core_hi)
    cp = pad * 2
    cr = core_radius * 2
    cd.ellipse((cp - cr, cp - cr, cp + cr, cp + cr), fill=(*core_color[:3], 255))
    inner_r = max(1, cr // 2)
    bright = tuple(min(255, c + 45) for c in core_color[:3]) + (235,)
    cd.ellipse((cp - inner_r, cp - inner_r, cp + inner_r, cp + inner_r), fill=bright)
    layer = Image.alpha_composite(layer, core_hi.resize((size, size), Image.Resampling.LANCZOS))
    canvas.alpha_composite(layer, (cx - pad, cy - pad))


def draw_glass_pill(
    canvas: Image.Image,
    pos: tuple[int, int],
    text: str,
    font: ImageFont.ImageFont,
    *,
    text_color: tuple[int, int, int, int] | tuple[int, int, int] = (232, 245, 255, 255),
    fill: tuple[int, int, int, int] = (255, 255, 255, 26),
    outline: tuple[int, int, int, int] | None = (255, 255, 255, 82),
    pad_x: int = 11,
    pad_y: int = 4,
) -> tuple[int, int]:
    """绘制毛玻璃半透明胶囊标签（Pill/Badge），返回 (pill_w, pill_h)。"""
    measure = ImageDraw.Draw(canvas)
    label = truncate_line(measure, text, font, canvas.width - max(0, int(pos[0])) - 2 * pad_x)
    if not label:
        return (0, 0)
    bbox = measure.textbbox((0, 0), label, font=font)
    tw = max(1, int(bbox[2] - bbox[0]))
    th = max(1, int(bbox[3] - bbox[1]))
    pw = tw + pad_x * 2
    ph = th + pad_y * 2 + 2
    x0, y0 = int(pos[0]), int(pos[1])
    radius = ph // 2

    pill = Image.new("RGBA", (pw, ph), fill)
    pill.putalpha(ImageChops.multiply(pill.getchannel("A"), _rounded_mask(pw, ph, radius)))
    canvas.alpha_composite(pill, (x0, y0))
    if outline is not None:
        border = _directional_border_layer(
            pw,
            ph,
            radius,
            outline,
            (outline[0], outline[1], outline[2], max(22, outline[3] // 2)),
            1.0,
        )
        canvas.alpha_composite(border, (x0, y0))
    t_col = (*text_color, 255) if len(text_color) == 3 else text_color
    measure.text((x0 + pw / 2, y0 + ph / 2), label, font=font, fill=t_col, anchor="mm")
    return (pw, ph)


def draw_glass_progress(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    ratio: float,
    *,
    fill_color: tuple[int, int, int] = (92, 196, 255),
    track_color: tuple[int, int, int, int] = (255, 255, 255, 42),
) -> None:
    """绘制带半透明磨砂底槽与柔光填充的圆角进度条。"""
    x0, y0, x1, y1 = (int(box[0]), int(box[1]), int(box[2]), int(box[3]))
    w, h = x1 - x0, y1 - y0
    if w <= 2 or h <= 2:
        return
    r = h // 2
    track = Image.new("RGBA", (w, h), track_color)
    track.putalpha(ImageChops.multiply(track.getchannel("A"), _rounded_mask(w, h, r)))
    canvas.alpha_composite(track, (x0, y0))

    clamped = clamp_ratio(ratio)
    fw = int(round(w * clamped)) if clamped is not None else 0
    if fw > 0:
        bar = Image.new("RGBA", (fw, h), (*fill_color[:3], 240))
        bar.putalpha(_rounded_mask(fw, h, min(r, fw // 2)))
        canvas.alpha_composite(bar, (x0, y0))


def draw_panel_game_id(
    canvas: Image.Image,
    panel_box: tuple[int, int, int, int],
    game_id: str | None,
    *,
    right_pad: int = 16,
    bottom_pad: int = 12,
    center_y: float | None = None,
) -> int:
    """在毛玻璃圆角面板内部右下角绘制带柔和字影的 GameId，返回所占宽度（未绘制返回 0）。"""
    gid = str(game_id or "").strip()
    if not (len(gid) <= 20 and gid.isdigit() and gid.lstrip("0")):
        return 0
    draw = ImageDraw.Draw(canvas)
    font_gid = load_glass_font(11, weight="medium")
    label = f"GameId:{gid}"
    bbox = draw.textbbox((0, 0), label, font=font_gid)
    gw = int(bbox[2] - bbox[0])
    gh = int(bbox[3] - bbox[1])
    px1, py1 = int(panel_box[2]), int(panel_box[3])
    if center_y is not None:
        draw_text_soft_shadow(
            canvas,
            (px1 - right_pad, center_y),
            label,
            font_gid,
            fill=COLOR_PANEL_GAMEID,
            anchor="rm",
            alpha=125,
            blur=1.0,
            dy=1,
        )
    else:
        gx = px1 - right_pad - gw
        gy = py1 - bottom_pad - gh - bbox[1]
        draw_text_soft_shadow(
            canvas,
            (gx, gy),
            label,
            font_gid,
            fill=COLOR_PANEL_GAMEID,
            alpha=125,
            blur=1.0,
            dy=1,
        )
    return gw + right_pad + 12


def draw_version_watermark(
    canvas: Image.Image,
    version: str | None,
    *,
    game_id: str | None = None,
    right_pad: int = 8,
    bottom_pad: int = 3,
) -> None:
    """在画布最右下角（毛玻璃面板外部）独立绘制插件版本号水印。"""
    draw = ImageDraw.Draw(canvas)
    w, h = canvas.size
    gid = str(game_id or "").strip()
    appid_top = None
    if gid.isdigit() and gid.lstrip("0"):
        font_gid = load_glass_font(9, weight="medium")
        gid_text = f"GameId:{gid}"
        bbox = draw.textbbox((0, 0), gid_text, font=font_gid)
        gw = bbox[2] - bbox[0]
        gh = bbox[3] - bbox[1]
        gy = h - gh - bottom_pad
        appid_top = gy + bbox[1]
        draw.text((w - gw - right_pad, gy), gid_text, font=font_gid, fill=COLOR_WATERMARK)

    ver = str(version or "").strip().lstrip("vV")
    if ver:
        font_ver = load_glass_font(9 if appid_top is None else 7, weight="medium")
        v_text = f"v{ver}"
        v_bbox = draw.textbbox((0, 0), v_text, font=font_ver)
        vw = v_bbox[2] - v_bbox[0]
        vh = v_bbox[3] - v_bbox[1]
        if appid_top is not None:
            vy = appid_top - 4 - v_bbox[3]
        else:
            vy = h - vh - bottom_pad - v_bbox[1]
        draw.text((w - vw - right_pad, vy), v_text, font=font_ver, fill=COLOR_WATERMARK)
