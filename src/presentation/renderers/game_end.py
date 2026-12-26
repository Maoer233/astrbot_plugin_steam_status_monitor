# filepath: c:\Users\Maoer\Desktop\AstrBotLauncher-0.1.5.6\AstrBot\data\plugins\steam_status_monitor_V2\game_end_render.py
import asyncio
import os
import time
import httpx
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps
from .game_start import (
    get_avatar_frame_url,
    get_avatar_frame_path,
    get_avatar_path,
    _cache_config,
    get_horizontal_cover_path,
    _cache_download,
    _load_card_covers,
    _paste_classic_cover,
    _prepare_classic_cover,
    _valid_cached_image,
    render_gradient_bg,
)
from .steam_cover import get_steam_library_cover_url
from .glass_theme import (
    COLOR_AWAY,
    PILL_DARK_FILL,
    PILL_DARK_OUTLINE,
    PILL_DARK_TEXT,
    STYLE_GLASS,
    TEXT_PRIMARY,
    TEXT_SUBTLE,
    _rounded_mask,
    draw_glass_border,
    draw_glass_panel,
    draw_glass_pill,
    draw_glowing_dot,
    draw_panel_game_id,
    draw_text_clipped,
    draw_text_soft_shadow,
    draw_version_watermark,
    extract_accent_color,
    finite_number,
    fit_single_line,
    load_glass_font,
    load_image_rgba,
    normalize_render_style,
    paste_feathered_left_cover,
    paste_glowing_avatar,
    render_aurora_canvas,
    text_width,
    truncate_line,
    wrap_lines,
)
from ...shared.fonts import font_px, load_default_font, load_truetype
from ...shared.paths import IMAGES_DIR
from ...shared.render_images import encode_png
from ...shared.render_worker import RenderBusyError, run_render

# 更深的蓝紫色到黑色渐变
BG_COLOR_TOP = (24, 18, 48)   # 顶部深蓝紫
BG_COLOR_BOTTOM = (8, 8, 16)  # 底部接近黑色
AVATAR_SIZE = 80
COVER_W, COVER_H = 80, 120
IMG_W, IMG_H = 512, 192

# 星星素材位于统一图片资源目录
STAR_BG_PATH = str(IMAGES_DIR / "随机散布的小星星767x809xp.png")


async def get_sgdb_vertical_cover(game_name, sgdb_api_key=None, sgdb_game_name=None, appid=None, proxy=None, sgdb_api_base=None):
    import httpx
    if not sgdb_api_key:
        return None
    headers = {"Authorization": f"Bearer {sgdb_api_key}"}
    search_name = sgdb_game_name if sgdb_game_name else game_name
    sgdb_base = (sgdb_api_base or "https://www.steamgriddb.com").rstrip("/")
    search_url = f"{sgdb_base}/api/v2/search/autocomplete/{search_name}"
    async with httpx.AsyncClient(timeout=10, proxy=proxy) as client:
        try:
            resp = await client.get(search_url, headers=headers)
            data = resp.json()
            if not data.get("success") or not data.get("data"):
                # 兜底：用 appid 查询 SGDB 游戏名
                if appid:
                    print(f"[SGDB兜底] appid={appid}，尝试通过appid查SGDB name")
                    game_url = f"{sgdb_base}/api/v2/games/steam/{appid}"
                    resp_game = await client.get(game_url, headers=headers)
                    data_game = resp_game.json()
                    if data_game.get("success") and data_game.get("data") and data_game["data"].get("name"):
                        sgdb_name = data_game["data"]["name"]
                        print(f"[SGDB兜底] appid={appid}，查到SGDB name={sgdb_name}，再次尝试查封面")
                        search_url2 = f"{sgdb_base}/api/v2/search/autocomplete/{sgdb_name}"
                        resp2 = await client.get(search_url2, headers=headers)
                        data2 = resp2.json()
                        if data2.get("success") and data2.get("data"):
                            sgdb_game_id = data2["data"][0]["id"]
                            grid_url = f"{sgdb_base}/api/v2/grids/game/{sgdb_game_id}?dimensions=600x900&type=static&limit=1"
                            resp3 = await client.get(grid_url, headers=headers)
                            data3 = resp3.json()
                            if data3.get("success") and data3.get("data"):
                                print(f"[SGDB兜底] 成功获取到封面: {data3['data'][0]['url']}")
                                return data3["data"][0]["url"]
                        print(f"[SGDB兜底] 通过SGDB name未查到封面: {sgdb_name}")
                print(f"[SGDB兜底] 兜底流程未查到封面 appid={appid}")
                return None
            sgdb_game_id = data["data"][0]["id"]
            grid_url = f"{sgdb_base}/api/v2/grids/game/{sgdb_game_id}?dimensions=600x900&type=static&limit=1"
            resp2 = await client.get(grid_url, headers=headers)
            data2 = resp2.json()
            if not data2.get("success") or not data2.get("data"):
                print(f"[SGDB主查] 查到游戏但未查到封面 sgdb_game_id={sgdb_game_id}")
                return None
            print(f"[SGDB主查] 成功获取到封面: {data2['data'][0]['url']}")
            return data2["data"][0]["url"]
        except Exception as e:
            print(f"[get_sgdb_vertical_cover] SGDB API异常: {e}")
            return None

async def get_cover_path(data_dir, gameid, game_name, force_update=False, sgdb_api_key=None, sgdb_game_name=None, appid=None, proxy=None, api_key=None, sgdb_api_base=None, steam_store_base=None):
    import httpx
    cover_dir = os.path.join(data_dir, "covers_v")
    os.makedirs(cover_dir, exist_ok=True)
    steam_path = os.path.join(cover_dir, f"{gameid}_library_capsule_2x.jpg")
    fallback_path = os.path.join(cover_dir, f"{gameid}.jpg")
    cover_refresh = _cache_config.get("cover_vertical", 0)

    def is_cache_valid(path):
        if force_update or not os.path.exists(path):
            return False
        return cover_refresh == 0 or time.time() - os.path.getmtime(path) < cover_refresh

    if api_key and is_cache_valid(steam_path) and await _valid_cached_image(steam_path):
        return steam_path

    steam_appid = appid or gameid
    if api_key:
        url = await get_steam_library_cover_url(steam_appid, api_key, proxy=proxy)
        if url:
            try:
                async with httpx.AsyncClient(timeout=10, proxy=proxy) as client:
                    resp = await client.get(url)
                if resp.status_code == 200:
                    if await _cache_download(steam_path, resp.content):
                        return steam_path
            except RenderBusyError:
                raise
            except Exception as e:
                print(f"[get_cover_path] Steam library_capsule_2x 下载异常: {e} url={url}")

    if is_cache_valid(fallback_path) and await _valid_cached_image(fallback_path):
        return fallback_path

    url = await get_sgdb_vertical_cover(game_name, sgdb_api_key, sgdb_game_name=sgdb_game_name, appid=steam_appid, proxy=proxy, sgdb_api_base=sgdb_api_base)
    if url:
        try:
            async with httpx.AsyncClient(timeout=10, proxy=proxy) as client:
                resp = await client.get(url)
            if resp.status_code == 200:
                if await _cache_download(fallback_path, resp.content):
                    return fallback_path
        except RenderBusyError:
            raise
        except Exception as e:
            print(f"[get_cover_path] SteamGridDB 下载异常: {e} url={url}")
    # 新增：SGDB未收录或下载失败时，使用missingcover.jpg
    print(f"[get_cover_path] SGDB未收录或下载失败: {gameid} {game_name}，使用默认封面")
    missing_cover = str(IMAGES_DIR / "missingcover.jpg")
    if os.path.exists(missing_cover):
        return missing_cover
    return None

def draw_duration_bar(draw, x, y, width, height, duration_h):
    pad = 1
    # 先画底色和描边
    draw.rounded_rectangle([x-pad, y-pad, x+width+pad, y+height+pad], radius=(height+pad)//2, fill=(0,0,0,180))
    draw.rounded_rectangle([x, y, x + width, y + height], radius=height//2, outline=(0,0,0,255), width=1)
    draw.rounded_rectangle([x-2, y-2, x + width+2, y + height+2], radius=(height+4)//2, outline=(255,255,255,220), width=1)
    bar_colors = [
        (80, 200, 120),    # 1小时 绿色
        (255, 220, 80),    # 3小时 黄色
        (255, 160, 80),    # 5小时 橙色
        (255, 80, 80),     # 7小时 红色
        (200, 80, 160),    # 9小时 紫红色
        (120, 80, 200)     # 12小时 深紫色
    ]
    seg_limits = [1, 3, 5, 7, 9, 12]
    seg_starts = [0] + seg_limits[:-1]
    seg_texts = [None, "2X", "3X", "4X", "5X", "6X"]
    if duration_h > 12:
        # 彩色渐变条
        for i in range(width):
            ratio = i / max(width-1, 1)
            # 渐变色：红橙黄绿青蓝紫
            from colorsys import hsv_to_rgb
            rgb = hsv_to_rgb(ratio, 0.8, 1.0)
            color = tuple(int(c*255) for c in rgb)
            draw.line([(x+i, y), (x+i, y+height)], fill=color, width=1)
        # 叠加MAX文字
        try:
            font = ImageFont.truetype("msyhbd.ttc", height+8)
        except OSError:
            font = load_default_font(height + 8)
        text = "MAX"
        text_bbox = draw.textbbox((0,0), text, font=font)
        text_w = text_bbox[2] - text_bbox[0]
        text_h = text_bbox[3] - text_bbox[1]
        center_x = x + width // 2 - text_w // 2
        center_y = y + height // 2 - text_h // 2 - 5
        draw.text((center_x, center_y), text, font=font, fill=(255,255,255,255), stroke_width=2, stroke_fill=(0,0,0,180))
    else:
        # 普通分段条
        for i, (seg_start, seg_end, color) in enumerate(zip(seg_starts, seg_limits, bar_colors)):
            seg_val = min(max(duration_h - seg_start, 0), seg_end - seg_start)
            seg_ratio = seg_val / (seg_end - seg_start) if seg_end > seg_start else 0
            seg_w = int(width * seg_ratio)
            if seg_w > 0:
                draw.rounded_rectangle([x, y, x + seg_w, y + height], radius=height//2, fill=color)
        for i, (seg_start, seg_end, color) in enumerate(zip(seg_starts, seg_limits, bar_colors)):
            if (seg_texts[i] and duration_h > seg_start):
                text = seg_texts[i]
                try:
                    font = ImageFont.truetype("msyhbd.ttc", height+6)
                except OSError:
                    font = load_default_font(height + 6)
                text_bbox = draw.textbbox((0,0), text, font=font)
                text_w = text_bbox[2] - text_bbox[0]
                text_h = text_bbox[3] - text_bbox[1]
                center_x = x + width // 2 - text_w // 2
                center_y = y + height // 2 - text_h // 2 - 5
                draw.text((center_x, center_y), text, font=font, fill=color, stroke_width=2, stroke_fill=(0,0,0,180))

# 与开始卡一致：名字区按实测宽度拉长，上限 360px，再换行。
_MAX_NAME_LINE_W = 360
_MIN_NAME_LINE_W = 220
_END_TITLE_SUFFIX = " 结束游戏"


def text_wrap(text, font, max_width, *, max_lines=2):
    with Image.new("RGB", (1, 1)) as scratch:
        return wrap_lines(ImageDraw.Draw(scratch), text, font, max_width, max_lines=max_lines)


def _measure_text_width(text, font):
    with Image.new("RGB", (1, 1)) as scratch:
        return text_width(ImageDraw.Draw(scratch), text, font)


def _duration_label(value, *, classic=False):
    if value is None:
        return "时长未知：" if classic else "时长未知"
    suffix = f"{int(value * 60)}分钟" if value < 1 else f"{value:.1f}小时" if value < 10**9 else f"{value:.2e}小时"
    return f"已玩{suffix}：" if classic else f"已玩 {suffix}"


def _paste_stars(canvas, opacity, *, glass=False):
    star = load_image_rgba(STAR_BG_PATH)
    if star is None:
        return
    natural = int(star.width * (canvas.height / star.height))
    tile_w = max(16, min(canvas.width, natural))
    size = (tile_w, canvas.height)
    method = Image.Resampling.BILINEAR if glass else Image.Resampling.LANCZOS
    tile = star.resize(size, method) if natural <= canvas.width else ImageOps.fit(star, size, method=method)
    tile.putalpha(tile.getchannel("A").point(lambda alpha: int(alpha * opacity)))
    for sx in range(0, canvas.width, tile_w):
        canvas.alpha_composite(tile, (sx, 0))


def fit_end_card_player_name(player_name, font, text_x, extra_right=0, default_w=IMG_W):
    """与开始卡相同：28px 字号、按文字拉长画布、超过 360px 换行。
    「结束游戏」作为独立一行紧跟玩家名（第一行玩家名、第二行结束游戏、第三行游戏名）；
    时间文本作为右上角叠标，不撑宽画布（extra_right 保留为兼容参数）。"""
    name = player_name or ""
    name_width = _measure_text_width(name, font)
    name_line_w = min(max(name_width, _MIN_NAME_LINE_W), _MAX_NAME_LINE_W)
    lines = text_wrap(name, font, _MAX_NAME_LINE_W)
    suffix = (_END_TITLE_SUFFIX or "结束游戏").strip()
    lines = lines + [suffix]
    content_w = max(name_line_w, _measure_text_width(suffix, font))
    img_w = max(default_w, text_x + content_w + 24)
    return lines, img_w

_TIER_BAR_COLORS = [
    (88, 212, 132),   # 1h 绿
    (250, 216, 86),   # 3h 黄
    (252, 162, 82),   # 5h 橙
    (248, 92, 92),    # 7h 红
    (210, 96, 174),   # 9h 紫红
    (152, 118, 246),  # 12h 蓝紫
]
_TIER_LIMITS = [1, 3, 5, 7, 9, 12]
_TIER_STARTS = [0] + _TIER_LIMITS[:-1]
_TIER_LABELS = [None, "2×", "3×", "4×", "5×", "6×"]


def _resolve_duration_badge(duration_h: float) -> tuple[str | None, tuple[int, int, int]]:
    """返回外置在进度条左端的倍率徽标文案与颜色（1h 内不显示倍率）。"""
    if duration_h > 12:
        return "MAX", (255, 224, 122)
    active_badge = None
    active_color = _TIER_BAR_COLORS[0]
    for idx, (seg_start, color) in enumerate(zip(_TIER_STARTS, _TIER_BAR_COLORS)):
        if _TIER_LABELS[idx] and duration_h > seg_start:
            active_badge = _TIER_LABELS[idx]
            active_color = color
    return active_badge, active_color


def _draw_glass_duration_bar(canvas, x, y, width, height, duration_h):
    """G3 修复：在独立 RGBA 图层上绘制 16% 半透明白色无描边底槽与多层进度填充。"""
    w = int(width)
    h = int(height)
    if w <= 8 or h <= 2:
        return
    radius = h // 2
    track_mask = _rounded_mask(w, h, radius)

    # 1. 白色 alpha 16% 半透明底槽（无硬描边）
    track = Image.new("RGBA", (w, h), (255, 255, 255, 42))
    track.putalpha(
        Image.fromarray(
            (np.asarray(track_mask, dtype=np.uint16) * 42 // 255).astype(np.uint8),
            mode="L",
        )
    )
    canvas.alpha_composite(track, (int(x), int(y)))

    # 2. 填充层（绘制在独立层并用圆角遮罩裁切，无毛刺与黑边）
    fill_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    fd = ImageDraw.Draw(fill_layer)
    if duration_h > 12:
        from colorsys import hsv_to_rgb
        for i in range(w):
            ratio = i / max(w - 1, 1)
            rgb = hsv_to_rgb(ratio, 0.72, 0.98)
            col = tuple(int(c * 255) for c in rgb) + (245,)
            fd.line([(i, 0), (i, h - 1)], fill=col, width=1)
    else:
        for seg_start, seg_end, color in zip(_TIER_STARTS, _TIER_LIMITS, _TIER_BAR_COLORS):
            seg_val = min(max(duration_h - seg_start, 0), seg_end - seg_start)
            seg_ratio = seg_val / (seg_end - seg_start) if seg_end > seg_start else 0
            seg_w = int(w * seg_ratio)
            if seg_w > 0:
                clamped_w = seg_w
                fd.rounded_rectangle(
                    (0, 0, clamped_w - 1, h - 1),
                    radius=min(radius, max(1, clamped_w // 2)),
                    fill=(*color, 245),
                )
    orig_a = np.asarray(fill_layer.getchannel("A"), dtype=np.uint16)
    mask_a = np.asarray(track_mask, dtype=np.uint16)
    fill_layer.putalpha(Image.fromarray(((orig_a * mask_a) // 255).astype(np.uint8), mode="L"))
    canvas.alpha_composite(fill_layer, (int(x), int(y)))


def _render_game_end_glass(
    player_name,
    avatar_path,
    game_name,
    cover_path,
    end_time_str,
    tip_text,
    duration_h,
    font_path=None,
    avatar_frame_path=None,
    horizontal_cover_path=None,
    version=None,
    game_id=None,
):
    import datetime as dt_mod
    import hashlib

    measure = ImageDraw.Draw(Image.new("RGB", (4, 4)))
    font_name_probe = load_glass_font(25, weight="bold", font_path=font_path)
    font_status = load_glass_font(15, weight="regular", font_path=font_path)
    font_game = load_glass_font(18, weight="bold", font_path=font_path)
    font_tip = load_glass_font(13, weight="regular", font_path=font_path)
    font_luck = load_glass_font(12, weight="regular", font_path=font_path)
    font_badge = load_glass_font(13, weight="bold", font_path=font_path)
    font_pill = load_glass_font(11, weight="regular", font_path=font_path)

    try:
        parsed = dt_mod.datetime.strptime(str(end_time_str or ""), "%Y-%m-%d %H:%M")
        time_str = parsed.strftime("%H:%M")
    except Exception:
        raw_t = str(end_time_str or "")
        time_str = raw_t[-5:] if len(raw_t) >= 5 else raw_t

    panel_mx = 14
    panel_top = 13
    panel_bot = IMG_H - 17
    cover_w = 118
    avatar_sz = 70
    avatar_x = panel_mx + cover_w + 10  # 142
    text_x = avatar_x + avatar_sz + 16  # 228

    name_probe_w = text_width(measure, str(player_name or ""), font_name_probe)
    tip_probe_w = text_width(measure, str(tip_text or ""), font_tip)
    desired_w = max(230, min(370, max(name_probe_w + 80, min(tip_probe_w, 340))))
    img_w = max(IMG_W, min(640, text_x + desired_w + panel_mx + 18))

    display_cover, backdrop_cover = _load_card_covers(cover_path, horizontal_cover_path)
    accent = extract_accent_color(backdrop_cover or avatar_path, fallback=(92, 110, 198))
    canvas = render_aurora_canvas(
        img_w,
        IMG_H,
        accent_primary=accent,
        accent_secondary=(72, 92, 178),
        cover_backdrop=backdrop_cover,
        cover_blur_radius=32,
    )

    _paste_stars(canvas, 0.16, glass=True)

    panel_right = img_w - panel_mx - 1
    panel_box = (panel_mx, panel_top, panel_right, panel_bot)
    draw_glass_panel(
        canvas,
        panel_box,
        radius=16,
        blur_radius=20,
        tint=(216, 232, 255, 20),
        sheen_top_alpha=36,
        border_width=0.0,
        shadow=True,
    )
    paste_feathered_left_cover(
        canvas,
        display_cover,
        panel_box,
        cover_w=cover_w,
        radius=16,
        feather_w=22,
        placeholder_text="STEAM",
    )
    draw_glass_border(
        canvas,
        panel_box,
        radius=16,
        border_highlight=(255, 255, 255, 110),
        border_muted=(218, 234, 255, 28),
        border_width=1.25,
    )

    avatar_y = panel_top + 16
    avatar_cx = avatar_x + avatar_sz / 2
    paste_glowing_avatar(
        canvas,
        avatar_path,
        (avatar_x, avatar_y),
        avatar_sz,
        circle=True,
        halo_color=(172, 158, 255, 165),
        halo_blur=8,
        rim_color=(232, 226, 255, 225),
        avatar_frame=avatar_frame_path,
    )

    draw = ImageDraw.Draw(canvas)
    today = dt_mod.date.today().isoformat()
    today_luck = int(hashlib.md5(f"{str(player_name)[:512]}_{today}".encode("utf-8", errors="replace")).hexdigest(), 16) % 101
    luck_text = f"人品 {today_luck}"
    draw.text(
        (avatar_cx, avatar_y + avatar_sz + 8),
        luck_text,
        font=font_luck,
        fill=TEXT_SUBTLE,
        anchor="mt",
    )

    pill_w = 0
    if time_str:
        time_label = f"结束 {time_str}"
        probe_pw = text_width(draw, time_label, font_pill) + 18
        pill_w, _ = draw_glass_pill(
            canvas,
            (panel_right - probe_pw - 16, panel_top + 12),
            time_label,
            font_pill,
            text_color=PILL_DARK_TEXT,
            fill=PILL_DARK_FILL,
            outline=PILL_DARK_OUTLINE,
            pad_x=9,
            pad_y=3,
        )

    right_inner = panel_right - 16
    name_max_w = max(100, right_inner - text_x - (pill_w + 10 if pill_w else 0))
    fitted_name, font_name = fit_single_line(
        draw,
        str(player_name or "Steam 玩家"),
        name_max_w,
        sizes=(25, 22, 19, 17),
        weight="bold",
        font_path=font_path,
    )

    # 右列均衡行距节奏（消除原 35px 空洞）
    cur_y = panel_top + 14
    draw.text((text_x, cur_y), fitted_name, font=font_name, fill=TEXT_PRIMARY)
    cur_y += font_px(font_name, 24) + 12

    draw_glowing_dot(
        canvas,
        (text_x + 4, cur_y + 9),
        COLOR_AWAY,
        (184, 156, 255, 185),
        core_radius=3,
        glow_radius=7,
    )
    draw.text((text_x + 15, cur_y), "结束游戏", font=font_status, fill=(*COLOR_AWAY, 255))
    cur_y += 28

    body_max_w = max(120, right_inner - text_x)
    g_line = truncate_line(draw, str(game_name or "未知游戏"), font_game, body_max_w)
    draw.text((text_x, cur_y), g_line, font=font_game, fill=(236, 242, 255, 255))

    if tip_text:
        tip_y = 124
        fitted_tip = truncate_line(draw, str(tip_text), font_tip, body_max_w)
        draw.text((text_x, tip_y), fitted_tip, font=font_tip, fill=(226, 220, 255, 255))

    # 底栏统一同轴对齐到 y=158（进度条中心）：
    # 左列：已玩时长与头像/人品同轴居中；右列：外置倍率 3× + 无边半透明进度条 + 最右 GameId
    bar_mid_y = panel_bot - 17  # 158
    dur_val = duration_h if duration_h is not None else 0.0
    dur_label = truncate_line(draw, _duration_label(duration_h), font_tip, avatar_sz + 36)
    draw.text((avatar_cx, bar_mid_y), dur_label, font=font_tip, fill=TEXT_SUBTLE, anchor="mm")

    gid_reserved_w = draw_panel_game_id(
        canvas,
        panel_box,
        game_id,
        right_pad=16,
        center_y=bar_mid_y,
    )

    tier_badge, tier_col = _resolve_duration_badge(dur_val)
    bar_start = text_x
    if tier_badge:
        draw_text_soft_shadow(
            canvas,
            (text_x, bar_mid_y),
            tier_badge,
            font_badge,
            fill=(*tier_col, 255),
            anchor="lm",
            alpha=115,
            blur=1.0,
            dy=1,
        )
        bar_start = text_x + text_width(draw, tier_badge, font_badge) + 8

    bar_h = 8
    bar_right = (panel_right - gid_reserved_w) if gid_reserved_w else right_inner
    bar_w = bar_right - bar_start
    if bar_w > 24:
        _draw_glass_duration_bar(canvas, bar_start, bar_mid_y - bar_h // 2, bar_w, bar_h, dur_val)

    # 插件版本号独立保留在画布最右下角
    draw_version_watermark(canvas, version, right_pad=8, bottom_pad=2)
    return canvas.convert("RGB")


def render_game_end_image(player_name, avatar_path, game_name, cover_path, end_time_str, tip_text, duration_h, font_path=None, avatar_frame_path=None, horizontal_cover_path=None, style="classic", version=None, game_id=None):
    duration_h = finite_number(duration_h)
    if duration_h is not None and duration_h < 0:
        duration_h = None
    if normalize_render_style(style, default="classic") == STYLE_GLASS:
        return _render_game_end_glass(
            player_name,
            avatar_path,
            game_name,
            cover_path,
            end_time_str,
            tip_text,
            duration_h,
            font_path=font_path,
            avatar_frame_path=avatar_frame_path,
            horizontal_cover_path=horizontal_cover_path,
            version=version,
            game_id=game_id,
        )
    # 字体
    font_title = load_truetype("NotoSansHans-Medium.otf", 28)
    font_game = load_truetype("NotoSansHans-Regular.otf", 22)
    font_tip = load_truetype("NotoSansHans-Regular.otf", 16)
    font_luck = load_truetype("NotoSansHans-Regular.otf", 14)
    font_time = load_truetype("NotoSansHans-Regular.otf", 8)

    # 先量封面宽度，再按长玩家名决定是否加宽画布。
    new_w, cover, overlay = _prepare_classic_cover(cover_path, horizontal_cover_path, IMG_H)

    avatar_x = new_w + 24
    text_x = avatar_x + AVATAR_SIZE + 20
    try:
        from datetime import datetime
        t = datetime.strptime(end_time_str, "%Y-%m-%d %H:%M")
        time_str = t.strftime("%H:%M")
    except Exception:
        time_str = str(end_time_str or "")[-5:]
    time_w = _measure_text_width(time_str, font_time) + 18
    player_lines, img_w = fit_end_card_player_name(player_name, font_title, text_x, extra_right=time_w)
    if new_w > img_w:
        img_w = new_w

    img = render_gradient_bg(img_w, IMG_H, BG_COLOR_TOP, BG_COLOR_BOTTOM).convert("RGBA")
    draw = ImageDraw.Draw(img)

    _paste_stars(img, 0.3)
    _paste_classic_cover(img, new_w, cover, overlay)

    # 3. 头像（仅圆角，无柔光特效）
    avatar_y = 16
    avatar_source = load_image_rgba(avatar_path)
    if avatar_source is not None:
        try:
            print(f"[game_end_render] 尝试打开头像: {avatar_path}")
            avatar = avatar_source.resize((AVATAR_SIZE, AVATAR_SIZE))
            # 圆角遮罩
            mask = Image.new("L", (AVATAR_SIZE, AVATAR_SIZE), 0)
            draw_mask = ImageDraw.Draw(mask)
            draw_mask.rounded_rectangle((0, 0, AVATAR_SIZE, AVATAR_SIZE), radius=AVATAR_SIZE//5, fill=255)
            avatar_rgba = avatar.copy()
            avatar_rgba.putalpha(mask)
            img.alpha_composite(avatar_rgba, (avatar_x, avatar_y))
            frame_source = load_image_rgba(avatar_frame_path)
            if frame_source is not None:
                try:
                    frame_size = AVATAR_SIZE + 12
                    frame_offset = (frame_size - AVATAR_SIZE) // 2
                    frame_img = frame_source.resize((frame_size, frame_size), Image.LANCZOS)
                    img.alpha_composite(frame_img, (avatar_x - frame_offset, avatar_y - frame_offset))
                except Exception as e:
                    print(f"[game_end_render] 头像框渲染失败: {e}")
        except Exception as e:
            import traceback
            print(f"[game_end_render] 头像加载失败: {e}\n{traceback.format_exc()}")

    # 今日人品（0~100），显示在头像正下方，字体更小，每个steamid每天固定
    import random, datetime, hashlib
    today = datetime.date.today().isoformat()
    luck_seed = f"{str(player_name)[:512]}_{today}".encode("utf-8", errors="replace")
    today_luck = int(hashlib.md5(luck_seed).hexdigest(), 16) % 101
    luck_text = f"今日人品：{today_luck}"
    luck_font_y = avatar_y + AVATAR_SIZE + 8
    draw.text((avatar_x, luck_font_y), luck_text, font=font_luck, fill=(200,220,255,220), stroke_width=1, stroke_fill=(0,0,0,255))

    # 当前时间叠加在最上方右上角，字号更小
    bbox = draw.textbbox((0,0), time_str, font=font_time, stroke_width=2)
    time_x = img_w - bbox[2] + bbox[0] - 18  # 右上角，留边距
    time_y = 6
    draw.text((time_x, time_y), time_str, font=font_time, fill=(255,255,255,220), stroke_width=2, stroke_fill=(0,0,0,255))

    # 4. 玩家名 + 「结束游戏」：与开始卡相同，按文字拉长画布，超宽换行。
    title_x = text_x
    title_y = 16
    title_line_h = font_px(font_title, 28) + 2
    for idx, line in enumerate(player_lines):
        draw.text((title_x, title_y + idx * title_line_h), line, font=font_title, fill=(180,160,255,255), stroke_width=2, stroke_fill=(0,0,0,255))

    # 5. 游戏名，头像右侧居左，玩家名下方自动换行
    game_name_y = title_y + len(player_lines) * title_line_h + 6
    max_game_name_w = img_w - title_x - 24
    game_name_lines = text_wrap(game_name, font_game, max_game_name_w, max_lines=1 if len(player_lines) > 2 else 2)
    game_line_h = font_px(font_game, 22) + 2
    for idx, line in enumerate(game_name_lines):
        draw_text_clipped(img, (title_x - 3, game_name_y, img_w - 8, IMG_H - 48),
                          (title_x, game_name_y + idx * game_line_h), line, font_game,
                          fill=(220,220,255,255), stroke_width=2, stroke_fill=(0,0,0,255))

    # 6. 进度条和时长文本，放在头像列的底部，与今日人品同列
    bar_x = avatar_x
    bar_y = IMG_H - 24
    min_text = _duration_label(duration_h, classic=True)
    # 文字略抬高，进度条略降低
    draw.text((bar_x, bar_y-2), min_text, font=font_tip, fill=(180, 220, 255, 220), stroke_width=1, stroke_fill=(0,0,0,255))
    min_text_bbox = draw.textbbox((bar_x, bar_y-2), min_text, font=font_tip)
    bar_start_x = min_text_bbox[2] + 6
    bar_w = img_w - bar_start_x - 18  # 进度条延伸到画布结尾，右侧留18px
    bar_h = 6
    if bar_w > 0:
        draw_duration_bar(draw, bar_start_x, bar_y+6, bar_w, bar_h, duration_h or 0.0)
    else:
        print(f"[game_end_render] 跳过进度条渲染，bar_w={bar_w}")

    # 7. 友好提示词，玩家名列底部，且与进度条有间隔
    tip_y = bar_y - font_px(font_tip, 16) - 8
    draw.text((bar_x, tip_y), truncate_line(draw, tip_text, font_tip, img_w - bar_x - 18), font=font_tip, fill=(200,180,255,200), stroke_width=1, stroke_fill=(0,0,0,255))
    return img.convert("RGB")

# render_game_end 里 await get_cover_path
async def render_game_end(data_dir, steamid, player_name, avatar_url, gameid, game_name, end_time_str, tip_text, duration_h, sgdb_api_key=None, font_path=None, sgdb_game_name=None, appid=None, proxy=None, api_key=None, sgdb_api_base=None, steam_store_base=None, version=None, style="classic"):
    async def resolve_avatar_frame():
        avatar_frame_path = await get_avatar_frame_path(data_dir, steamid, proxy=proxy)
        if avatar_frame_path:
            return avatar_frame_path
        avatar_frame_url = await get_avatar_frame_url(steamid, proxy=proxy)
        if not avatar_frame_url:
            return None
        return await get_avatar_frame_path(data_dir, steamid, avatar_frame_url, proxy=proxy)

    avatar_path, cover_path, horizontal_cover_path, avatar_frame_path = await asyncio.gather(
        get_avatar_path(data_dir, steamid, avatar_url, proxy=proxy),
        get_cover_path(
            data_dir, gameid, game_name, sgdb_api_key=sgdb_api_key,
            sgdb_game_name=sgdb_game_name, appid=appid, proxy=proxy,
            api_key=api_key, sgdb_api_base=sgdb_api_base,
            steam_store_base=steam_store_base,
        ),
        get_horizontal_cover_path(
            data_dir, gameid, appid=appid, proxy=proxy,
            steam_store_base=steam_store_base,
        ),
        resolve_avatar_frame(),
    )
    return await run_render(
        _render_game_end_png, player_name, avatar_path, game_name, cover_path, end_time_str,
        tip_text, duration_h, font_path=font_path,
        avatar_frame_path=avatar_frame_path,
        horizontal_cover_path=horizontal_cover_path,
        style=style,
        version=version,
        game_id=str(appid or gameid or "").strip(),
    )


def _render_game_end_png(*args, **kwargs):
    return encode_png(render_game_end_image(*args, **kwargs))
