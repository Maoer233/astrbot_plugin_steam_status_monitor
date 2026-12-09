import asyncio
import os
import time
import httpx
from PIL import Image, ImageDraw, ImageOps
import random
from .image_crop import crop_image_auto
from .steam_cover import get_steam_library_cover_url
from .glass_theme import (
    COLOR_PLAYING,
    COLOR_SUPERPOWER,
    PILL_DARK_FILL,
    PILL_DARK_OUTLINE,
    PILL_DARK_TEXT,
    STYLE_GLASS,
    TEXT_PRIMARY,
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

from ...shared.fonts import font_px, load_truetype
from ...shared.paths import IMAGES_DIR
from ...shared.logging import logger
from ...shared.network import httpx_client_kwargs
from ...shared.render_images import cache_image, contain_size, encode_png, require_target_size
from ...shared.render_worker import RenderBusyError, run_render

BG_COLOR_TOP = (49, 80, 66)
BG_COLOR_BOTTOM = (28, 35, 44)
AVATAR_SIZE = 80

_cache_config = {"avatar":86400,"avatar_frame":604800,"cover_vertical":0}
COVER_W, COVER_H = 80, 120
IMG_W, IMG_H = 512, 192  # 16:6，画布高度减少三分之一


async def get_avatar_path(data_dir, steamid, url, force_update=False, proxy=None):
    avatar_dir = os.path.join(data_dir, "avatars")
    os.makedirs(avatar_dir, exist_ok=True)
    path = os.path.join(avatar_dir, f"{steamid}.jpg")
    refresh_interval = _cache_config.get("avatar", 86400)
    if refresh_interval > 0 and os.path.exists(path) and not force_update:
        if time.time() - os.path.getmtime(path) < refresh_interval:
            return path
    elif refresh_interval == 0 and os.path.exists(path):
        return path
    if not url:
        return path if os.path.exists(path) else None
    try:
        async with httpx.AsyncClient(timeout=10, **httpx_client_kwargs(proxy)) as client:
            resp = await client.get(url)
        if resp.status_code == 200 and await _cache_download(path, resp.content):
            return path
    except RenderBusyError:
        raise
    except Exception:
        pass
    return path if os.path.exists(path) else None


def set_cache_config(config_dict):
    global _cache_config
    _cache_config.update(config_dict)


_frame_url_cache = {}  # {steamid: (url_or_None, timestamp)}

async def get_avatar_frame_url(steamid, proxy=None):
    import re, json, time
    cache_ttl = _cache_config.get("avatar_frame", 604800)
    if steamid in _frame_url_cache:
        cached_url, cached_time = _frame_url_cache[steamid]
        if cache_ttl == 0 or time.time() - cached_time < cache_ttl:
            return cached_url
    try:
        url = f"https://steamcommunity.com/profiles/{steamid}/?l=english"
        async with httpx.AsyncClient(timeout=10, follow_redirects=True, **httpx_client_kwargs(proxy)) as client:
            resp = await client.get(url)
            if resp.status_code == 200:
                div_match = re.search(r'<div class="profile_avatar_frame">(.*?)</div>', resp.text, re.DOTALL)
                if div_match:
                    sources = re.findall(r'srcset="([^"]+)"', div_match.group(1))
                    if sources:
                        result = sources[-1]
                        print(f"[get_avatar_frame_url] 找到头像框: {result[:80]}...")
                        _frame_url_cache[steamid] = (result, time.time())
                        return result
                g_match = re.search(r'g_rgProfileData\s*=\s*({.+?});', resp.text, re.DOTALL)
                if g_match:
                    try:
                        raw = g_match.group(1).replace(r'\/', '/')
                        profile = json.loads(raw)
                        avatar_frame = profile.get('avatar_frame')
                        if avatar_frame and isinstance(avatar_frame, dict) and avatar_frame.get('url'):
                            result = avatar_frame['url']
                            print(f"[get_avatar_frame_url] 找到头像框(JSON): {result[:80]}...")
                            _frame_url_cache[steamid] = (result, time.time())
                            return result
                    except: pass
                _frame_url_cache[steamid] = (None, time.time())
            print(f"[get_avatar_frame_url] 无头像框: steamid={steamid}")
    except Exception as e:
        print(f"[get_avatar_frame_url] 异常: {e}")
    return None

async def get_avatar_frame_path(data_dir, steamid, url=None, proxy=None):
    import hashlib, time
    frame_dir = os.path.join(data_dir, "avatar_frames")
    os.makedirs(frame_dir, exist_ok=True)
    refresh_interval = _cache_config.get("avatar_frame", 604800)
    # 优先本地扫描：检查是否有该 steamid 的缓存文件
    if os.path.exists(frame_dir):
        for fname in os.listdir(frame_dir):
            if fname.startswith(f"{steamid}_") and fname.endswith(".png"):
                path = os.path.join(frame_dir, fname)
                if refresh_interval > 0 and time.time() - os.path.getmtime(path) < refresh_interval:
                    return path
                elif refresh_interval == 0:
                    return path
    # 本地无缓存 + 有URL → 下载
    if not url:
        return None
    url_hash = hashlib.md5(url.encode()).hexdigest()[:12]
    path = os.path.join(frame_dir, f"{steamid}_{url_hash}.png")
    if refresh_interval > 0 and os.path.exists(path) and time.time() - os.path.getmtime(path) < refresh_interval:
        return path
    elif refresh_interval == 0 and os.path.exists(path):
        return path
    try:
        async with httpx.AsyncClient(timeout=10, **httpx_client_kwargs(proxy)) as client:
            resp = await client.get(url)
            if resp.status_code == 200 and await _cache_download(path, resp.content):
                return path
    except RenderBusyError:
        raise
    except Exception:
        pass
    return path if os.path.exists(path) else None

async def get_sgdb_vertical_cover(game_name, sgdb_api_key=None, sgdb_game_name=None, appid=None, proxy=None, sgdb_api_base=None):
    import httpx
    import urllib.parse
    if not sgdb_api_key:
        return None
    headers = {"Authorization": f"Bearer {sgdb_api_key}"}
    search_name = sgdb_game_name if sgdb_game_name else game_name
    sgdb_base = (sgdb_api_base or "https://www.steamgriddb.com").rstrip("/")
    search_url = f"{sgdb_base}/api/v2/search/autocomplete/{urllib.parse.quote(search_name)}"
    async with httpx.AsyncClient(timeout=10, **httpx_client_kwargs(proxy)) as client:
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
                # 主查查不到封面时也兜底
                if appid:
                    print(f"[SGDB主查兜底] appid={appid}，尝试通过appid查SGDB name")
                    game_url = f"{sgdb_base}/api/v2/games/steam/{appid}"
                    resp_game = await client.get(game_url, headers=headers)
                    data_game = resp_game.json()
                    if data_game.get("success") and data_game.get("data") and data_game["data"].get("name"):
                        sgdb_name = data_game["data"]["name"]
                        print(f"[SGDB主查兜底] appid={appid}，查到SGDB name={sgdb_name}，再次尝试查封面")
                        search_url2 = f"{sgdb_base}/api/v2/search/autocomplete/{sgdb_name}"
                        resp2 = await client.get(search_url2, headers=headers)
                        data2 = resp2.json()
                        if data2.get("success") and data2.get("data"):
                            sgdb_game_id = data2["data"][0]["id"]
                            grid_url = f"{sgdb_base}/api/v2/grids/game/{sgdb_game_id}?dimensions=600x900&type=static&limit=1"
                            resp3 = await client.get(grid_url, headers=headers)
                            data3 = resp3.json()
                            if data3.get("success") and data3.get("data"):
                                print(f"[SGDB主查兜底] 成功获取到封面: {data3['data'][0]['url']}")
                                return data3["data"][0]["url"]
                        print(f"[SGDB主查兜底] 通过SGDB name未查到封面: {sgdb_name}")
                print(f"[SGDB主查兜底] 兜底流程未查到封面 appid={appid}")
                return None
            if data2.get("success") and data2.get("data"):
                # 遍历前3个封面，优先选静态
                for idx, grid in enumerate(data2["data"][:3]):
                    grid_type = grid.get("type")
                    grid_url = grid.get("url")
                    print(f"[SGDB遍历] idx={idx} type={grid_type} url={grid_url}")
                    if grid_type == "static":
                        print(f"[SGDB遍历] 选中静态封面: {grid_url}")
                        return grid_url
                # 如果没有静态，返回第一个可用封面
                if data2["data"]:
                    print(f"[SGDB遍历] 未找到静态，返回第一个封面: {data2['data'][0]['url']}")
                    return data2["data"][0]["url"]
            print(f"[SGDB主查] 成功获取到封面: {data2['data'][0]['url']}")
            return data2["data"][0]["url"]
        except Exception as e:
            print(f"[get_sgdb_vertical_cover] SGDB API异常: {e}")
            return None
async def get_cover_path(data_dir, gameid, game_name, force_update=False, sgdb_api_key=None, sgdb_game_name=None, appid=None, proxy=None, api_key=None, sgdb_api_base=None, steam_api_base=None):
    import httpx
    cover_dir = os.path.join(data_dir, "covers_v")
    os.makedirs(cover_dir, exist_ok=True)
    steam_path = os.path.join(cover_dir, f"{gameid}_library_capsule_2x.jpg")
    fallback_path = os.path.join(cover_dir, f"{gameid}.jpg")
    # 只在本地不存在时才云端获取
    cover_refresh = _cache_config.get("cover_vertical", 0)

    def is_cache_valid(path):
        if force_update or not os.path.exists(path):
            return False
        return cover_refresh == 0 or time.time() - os.path.getmtime(path) < cover_refresh

    if api_key and is_cache_valid(steam_path) and await _valid_cached_image(steam_path):
        return steam_path

    steam_appid = appid or gameid
    if api_key:
        url = await get_steam_library_cover_url(steam_appid, api_key, proxy=proxy, steam_api_base=steam_api_base)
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

async def get_horizontal_cover_path(data_dir, gameid, appid=None, proxy=None, steam_store_base=None):
    cover_dir = os.path.join(data_dir, "covers_h")
    os.makedirs(cover_dir, exist_ok=True)
    path = os.path.join(cover_dir, f"{gameid}.jpg")
    if os.path.exists(path) and await _valid_cached_image(path):
        return path
    if not appid:
        return None
    try:
        store_base = (steam_store_base or "https://store.steampowered.com").rstrip("/")
        url = f"{store_base}/api/appdetails?appids={appid}&l=schinese"
        async with httpx.AsyncClient(timeout=10, **httpx_client_kwargs(proxy)) as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                return None
            data = resp.json()
            info = data.get(str(appid), {}).get("data", {})
            header_img = info.get("header_image")
            if not header_img:
                return None
            img_resp = await client.get(header_img)
            if img_resp.status_code == 200 and await _cache_download(path, img_resp.content):
                return path
    except RenderBusyError:
        raise
    except Exception as e:
        print(f"[get_horizontal_cover_path] 获取横版封面异常: {e}")
    return None


async def _valid_cached_image(path) -> bool:
    return await run_render(load_image_rgba, path) is not None


async def _cache_download(path, content) -> bool:
    return await run_render(cache_image, path, content, require_persisted=True) is not None


def text_wrap(text, font, max_width, *, max_lines=2):
    with Image.new("RGB", (1, 1)) as scratch:
        return wrap_lines(ImageDraw.Draw(scratch), text, font, max_width, max_lines=max_lines)


def _load_card_covers(cover, horizontal):
    primary = load_image_rgba(cover)
    secondary = load_image_rgba(horizontal)
    placeholder = isinstance(cover, (str, os.PathLike)) and os.path.basename(cover) == "missingcover.jpg"
    foreground = (secondary or primary) if placeholder or primary is None else primary
    return foreground, secondary or (None if placeholder else primary)


def _prepare_classic_cover(cover, horizontal, height):
    """Pick a bounded slot before computing any destination allocation."""
    primary = load_image_rgba(cover)
    width = COVER_W
    if primary is not None:
        natural = int(primary.width * (height / primary.height))
        if 48 <= natural <= 480:
            width = natural
            primary = primary.resize(require_target_size((width, height)), Image.Resampling.LANCZOS)
        else:
            primary = ImageOps.fit(primary, (width, height), method=Image.Resampling.LANCZOS)
    placeholder = isinstance(cover, (str, os.PathLike)) and os.path.basename(cover) == "missingcover.jpg"
    overlay = load_image_rgba(horizontal) if primary is None or placeholder else None
    if overlay is not None:
        if overlay.height * width <= overlay.width * height:
            # Keep the classic floor rounding for an ordinary horizontal header.
            size = (width, max(1, int(overlay.height * (width / overlay.width))))
        else:
            size = contain_size(overlay.size, (width, height))
        overlay = overlay.resize(size, Image.Resampling.LANCZOS)
    elif primary is None:
        placeholder_image = load_image_rgba(IMAGES_DIR / "missingcover.jpg")
        if placeholder_image is not None:
            primary = ImageOps.fit(placeholder_image, (width, height), method=Image.Resampling.LANCZOS)
    return width, primary, overlay


def _paste_classic_cover(canvas, width, primary, overlay):
    if primary is not None:
        canvas.paste(primary, (0, 0), primary)
    if overlay is not None:
        canvas.paste(overlay, ((width - overlay.width) // 2, (canvas.height - overlay.height) // 2), overlay)


def get_chinese_length(text):
    """估算中文字符长度（1中文=2英文）"""
    length = 0
    for c in text[:512]:
        if '\u4e00' <= c <= '\u9fff':
            length += 1
        else:
            length += 0.5
    return int(length + 0.5)

def pad_game_name(game_name, min_cn_len=10):
    """游戏名后方补空格，渲染满10个中文字符宽度"""
    game_name = str(game_name or "")
    if len(game_name) > 40:
        return game_name
    cur_len = get_chinese_length(game_name)
    pad_len = max(0, min_cn_len - cur_len)
    return game_name + "　" * pad_len + "   "  # 中文全角空格+3半角空格

def render_gradient_bg(img_w, img_h, color_top, color_bottom):
    """生成竖向渐变背景"""
    base = Image.new("RGB", require_target_size((img_w, img_h)), color_top)
    draw = ImageDraw.Draw(base)
    top_r, top_g, top_b = color_top
    bot_r, bot_g, bot_b = color_bottom
    for y in range(img_h):
        ratio = y / max(1, img_h - 1)
        r = int(top_r * (1 - ratio) + bot_r * ratio)
        g = int(top_g * (1 - ratio) + bot_g * ratio)
        b = int(top_b * (1 - ratio) + bot_b * ratio)
        draw.line((0, y, img_w - 1, y), fill=(r, g, b))
    return base

async def get_playtime_hours(api_key, steamid, appid, retry_times=3, proxy=None):
    """通过 Steam Web API 获取某玩家某游戏的总游玩小时数（异步实现，失败自动重试）"""
    import asyncio
    url = (
        f"https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/"
        f"?key={api_key}&steamid={steamid}&include_appinfo=0&include_played_free_games=1&appids_filter[0]={appid}"
    )
    for attempt in range(retry_times):
        try:
            async with httpx.AsyncClient(timeout=10, **httpx_client_kwargs(proxy)) as client:
                resp = await client.get(url)
                if resp.status_code == 200:
                    data = resp.json()
                    print(f"[get_playtime_hours] API返回: {data}")
                    games = data.get("response", {}).get("games", [])
                    for g in games:
                        if str(g.get("appid")) == str(appid):
                            playtime_min = g.get("playtime_forever", 0)
                            minutes = finite_number(playtime_min)
                            return round(minutes / 60, 1) if minutes is not None and minutes >= 0 else None
                    return 0.0  # valid response without the requested game
        except Exception:
            pass
        if attempt < retry_times - 1:
            await asyncio.sleep(1)
    return None

def _format_online_badge(online_count) -> str:
    raw = str(online_count if online_count is not None else "")[:24]
    value = finite_number(raw.replace(",", "").strip())
    return f"在线 {int(value):,}" if value is not None and 0 <= value <= 10**12 else ""


def _playtime_label(hours, unowned):
    value = finite_number(hours)
    if value is None or value < 0:
        return ""
    if unowned:
        return "游戏时间 缺省"
    shown = str(hours)[:18] if value < 10**9 else f"{value:.2e}"
    return f"游戏时间 {shown} 小时"


def _render_game_start_glass(
    player_name,
    avatar_path,
    game_name,
    cover_path,
    playtime_hours=None,
    superpower=None,
    online_count=None,
    font_path=None,
    playtime_unowned=False,
    avatar_frame_path=None,
    horizontal_cover_path=None,
    version=None,
    game_id=None,
):
    measure = ImageDraw.Draw(Image.new("RGB", (4, 4)))
    font_name_probe = load_glass_font(26, weight="bold", font_path=font_path)
    font_status = load_glass_font(17, weight="regular", font_path=font_path)
    font_game = load_glass_font(19, weight="bold", font_path=font_path)
    font_small = load_glass_font(14, weight="regular", font_path=font_path)
    font_pill = load_glass_font(11, weight="regular", font_path=font_path)
    font_power_title = load_glass_font(12, weight="regular", font_path=font_path)

    panel_mx = 14
    panel_top = 13
    panel_bot = IMG_H - 17
    panel_h = panel_bot - panel_top
    cover_w = 118
    avatar_sz = 68 if superpower else 74
    avatar_x = panel_mx + cover_w + 10  # 142
    text_x = avatar_x + avatar_sz + 16  # 226（有超能力时）

    online_badge = _format_online_badge(online_count)
    badge_reserve = (text_width(measure, online_badge, font_pill) + 28) if online_badge else 0

    name_probe_w = text_width(measure, str(player_name or ""), font_name_probe)
    game_probe_w = text_width(measure, str(game_name or ""), font_game)
    desired_text_w = max(220, min(370, max(name_probe_w + badge_reserve, min(game_probe_w, 340))))
    img_w = max(IMG_W, min(640, text_x + desired_text_w + panel_mx + 18))
    img_h = IMG_H

    display_cover, backdrop_cover = _load_card_covers(cover_path, horizontal_cover_path)
    accent = extract_accent_color(backdrop_cover or avatar_path, fallback=(56, 158, 132))
    canvas = render_aurora_canvas(
        img_w,
        img_h,
        accent_primary=accent,
        accent_secondary=(48, 148, 128),
        cover_backdrop=backdrop_cover,
        cover_blur_radius=32,
    )

    panel_right = img_w - panel_mx - 1
    panel_box = (panel_mx, panel_top, panel_right, panel_bot)
    # B′ 顺序：毛玻璃面板（暂不描边） -> 左贴边右缘渐隐封面 -> 统一重描整卡连续外边框
    draw_glass_panel(
        canvas,
        panel_box,
        radius=16,
        blur_radius=20,
        tint=(212, 240, 255, 20),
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
        border_muted=(220, 244, 255, 28),
        border_width=1.25,
    )

    # 左列头像 + 双行超能力整体垂直居中（y 39..148，上下留白对称 26/27px）
    avatar_y = (
        panel_top + 26
        if superpower
        else panel_top + ((panel_h - avatar_sz) // 2)
    )
    paste_glowing_avatar(
        canvas,
        avatar_path,
        (avatar_x, avatar_y),
        avatar_sz,
        circle=True,
        halo_color=(116, 228, 156, 165),
        halo_blur=8,
        rim_color=(224, 252, 234, 225),
        avatar_frame=avatar_frame_path,
    )

    draw = ImageDraw.Draw(canvas)
    if superpower:
        avatar_cx = avatar_x + avatar_sz / 2
        power_col_w = avatar_sz + 32
        title_y = avatar_y + avatar_sz + 9
        draw_text_soft_shadow(
            canvas,
            (avatar_cx, title_y),
            "今天的超能力",
            font_power_title,
            fill=(255, 255, 255, 242),
            anchor="mt",
            alpha=115,
            blur=1.0,
            dy=1,
        )
        fitted_power, font_power_val = fit_single_line(
            draw,
            str(superpower),
            power_col_w,
            sizes=(16, 15, 13),
            weight="bold",
            font_path=font_path,
        )
        draw_text_soft_shadow(
            canvas,
            (avatar_cx, title_y + 17),
            fitted_power,
            font_power_val,
            fill=(*COLOR_SUPERPOWER, 255),
            anchor="mt",
            alpha=135,
            blur=1.2,
            dy=1,
        )

    pill_w = 0
    if online_badge:
        pill_probe_w = text_width(draw, online_badge, font_pill) + 18
        pill_x = panel_right - pill_probe_w - 16
        pill_w, _ = draw_glass_pill(
            canvas,
            (pill_x, panel_top + 12),
            online_badge,
            font_pill,
            text_color=PILL_DARK_TEXT,
            fill=PILL_DARK_FILL,
            outline=PILL_DARK_OUTLINE,
            pad_x=9,
            pad_y=3,
        )

    # GameId 绘制在毛玻璃圆角面板内部右下角（与右上胶囊同为 right_pad=16）
    gid_reserved_w = draw_panel_game_id(
        canvas,
        panel_box,
        game_id,
        right_pad=16,
        bottom_pad=12,
    )

    right_inner = panel_right - 16
    name_max_w = max(110, right_inner - text_x - (pill_w + 10 if pill_w else 0))
    fitted_name, font_name = fit_single_line(
        draw,
        str(player_name or "Steam 玩家"),
        name_max_w,
        sizes=(26, 23, 20, 18),
        weight="bold",
        font_path=font_path,
    )

    body_max_w = max(120, right_inner - text_x)
    game_lines = wrap_lines(draw, str(game_name or "未知游戏"), font_game, body_max_w, max_lines=2)

    name_step = font_px(font_name, 24) + 8
    playtime_str = _playtime_label(playtime_hours, playtime_unowned)
    playtime_h = 18 if playtime_str else 0
    block_h = name_step + 24 + len(game_lines) * 23 + playtime_h
    cur_y = panel_top + max(14, (panel_h - block_h) // 2)

    draw.text((text_x, cur_y), fitted_name, font=font_name, fill=TEXT_PRIMARY)
    cur_y += name_step

    draw_glowing_dot(
        canvas,
        (text_x + 4, cur_y + 10),
        COLOR_PLAYING,
        (104, 228, 114, 190),
        core_radius=3,
        glow_radius=7,
    )
    draw.text((text_x + 15, cur_y), "正在游玩", font=font_status, fill=(*COLOR_PLAYING, 255))
    cur_y += 24

    for line in game_lines:
        draw.text((text_x, cur_y), line, font=font_game, fill=(224, 252, 206, 255))
        cur_y += 23

    if playtime_str:
        playtime_max_w = max(90, body_max_w - gid_reserved_w)
        fitted_pt = truncate_line(draw, playtime_str, font_small, playtime_max_w)
        time_y = min(panel_bot - 24, cur_y + 2)
        draw.text((text_x, time_y), fitted_pt, font=font_small, fill=(166, 218, 255, 255))

    # 插件版本号独立保留在面板外部、整张画布最右下角
    draw_version_watermark(canvas, version, right_pad=8, bottom_pad=2)
    return canvas.convert("RGB")


def render_game_start_image(player_name, avatar_path, game_name, cover_path, playtime_hours=None, superpower=None, online_count=None, font_path=None, playtime_unowned=False, avatar_frame_path=None, horizontal_cover_path=None, version=None, game_id=None, style="classic"):
    if normalize_render_style(style, default="classic") == STYLE_GLASS:
        return _render_game_start_glass(
            player_name,
            avatar_path,
            game_name,
            cover_path,
            playtime_hours=playtime_hours,
            superpower=superpower,
            online_count=online_count,
            font_path=font_path,
            playtime_unowned=playtime_unowned,
            avatar_frame_path=avatar_frame_path,
            horizontal_cover_path=horizontal_cover_path,
            version=version,
            game_id=game_id,
        )
    # 字体
    font = load_truetype("NotoSansHans-Regular.otf", 22)
    font_small = load_truetype("NotoSansHans-Regular.otf", 16)

    # 先测量在线人数，给右上角固定预留区域，避免与玩家名发生碰撞。
    measure_img = Image.new("RGB", (1, 1))
    measure_draw = ImageDraw.Draw(measure_img)
    online_text = None
    online_text_w = 0
    online_badge = _format_online_badge(online_count)
    if online_badge:
        font_online = load_truetype("NotoSansHans-Regular.otf", 7)
        online_text = "●玩家人数" + online_badge.removeprefix("在线 ").replace(",", "")
        online_bbox = measure_draw.textbbox((0, 0), online_text, font=font_online)
        online_text_w = online_bbox[2] - online_bbox[0] + 18

    # 1. 先计算封面宽度，再根据玩家名动态扩展画布。
    new_w, cover, overlay = _prepare_classic_cover(cover_path, horizontal_cover_path, IMG_H)

    avatar_size = AVATAR_SIZE
    avatar_margin = 24
    cover_right = int(new_w)
    avatar_x = cover_right + avatar_margin
    text_x = avatar_x + avatar_size + avatar_margin
    name_font_size = 28
    player_font = load_truetype("NotoSansHans-Medium.otf", name_font_size)
    name_width = text_width(measure_draw, player_name, player_font)
    max_name_line_w = 360
    name_line_w = min(max(name_width, 220), max_name_line_w)
    img_w = max(IMG_W, text_x + name_line_w + avatar_margin)
    img_h = IMG_H

    img = render_gradient_bg(img_w, img_h, BG_COLOR_TOP, BG_COLOR_BOTTOM).convert("RGBA")
    draw = ImageDraw.Draw(img)

    _paste_classic_cover(img, new_w, cover, overlay)

    # 3. 文本区域不再为在线人数预留宽度（玩家人数叠于右上角空白处），长玩家名自动换行。
    text_area_w = img_w - text_x - avatar_margin
    player_lines = wrap_lines(measure_draw, player_name, player_font, min(max_name_line_w, text_area_w), max_lines=2)
    game_name_padded = pad_game_name(game_name, min_cn_len=10)
    playtime_str = _playtime_label(playtime_hours, playtime_unowned)
    game_name_lines = wrap_lines(measure_draw, game_name_padded, font, text_area_w, max_lines=1 if len(player_lines) == 2 and playtime_str else 2)
    line_height = 36
    block_height = line_height * (1 + len(player_lines) + len(game_name_lines)) + 10 + font_px(font_small, 16) + 4
    # 有玩家人数时，为右上角玩家人数预留少量顶部空间，避免玩家名与它重叠
    top_pad = 15 if online_text else 8
    text_y = max(top_pad, (img_h - block_height) // 2)

    # 将头像Y坐标与玩家名对齐，并下移10像素
    avatar_y = text_y + 10

    # 头像渲染（只保留一次）
    avatar_source = load_image_rgba(avatar_path)
    if avatar_source is not None:
        try:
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
                    frame_img = frame_source.resize((frame_size, frame_size), Image.Resampling.LANCZOS)
                    img.alpha_composite(frame_img, (avatar_x - frame_offset, avatar_y - frame_offset))
                except Exception as e:
                    print(f"[render_game_start_image] 头像框渲染失败: {e}")
            # 超能力文本渲染（头像下方居中两行）
            if superpower:
                font_power_title = load_truetype("NotoSansHans-Regular.otf", 16)
                font_power = load_truetype("NotoSansHans-Regular.otf", 18)
                power_x = avatar_x + AVATAR_SIZE // 2
                power_y = avatar_y + AVATAR_SIZE + 8
                title_text = "今天的超能力"
                ability_text = truncate_line(draw, superpower, font_power, AVATAR_SIZE + 24)
                title_bbox = draw.textbbox((0, 0), title_text, font=font_power_title)
                title_w = title_bbox[2] - title_bbox[0]
                title_h = title_bbox[3] - title_bbox[1]
                ability_bbox = draw.textbbox((0, 0), ability_text, font=font_power)
                ability_w = ability_bbox[2] - ability_bbox[0]
                ability_h = ability_bbox[3] - ability_bbox[1]
                title_color = (255, 255, 255, 128)
                ability_color = (120, 180, 255, 128)
                draw.text(
                    (avatar_x + (AVATAR_SIZE - title_w) // 2, power_y),
                    title_text, font=font_power_title, fill=title_color
                )
                draw.text(
                    (avatar_x + (AVATAR_SIZE - ability_w) // 2, power_y + title_h + 2),
                    ability_text, font=font_power, fill=ability_color
                )
        except Exception as e:
            print(f"[render_game_start_image] 头像/超能力渲染失败: {e}")

    # 玩家名按可用宽度换行；在线人数使用右上角独立预留区域。
    name_x = text_x + 8
    for idx, line in enumerate(player_lines):
        draw_text_clipped(img, (name_x - 2, text_y, img_w - 8, text_y + len(player_lines) * line_height),
                          (name_x, text_y + idx * line_height), line, player_font, fill=(255,255,255,255))

    # “正在玩”
    status_y = text_y + len(player_lines) * line_height
    draw.text((name_x, status_y), "正在玩", font=font, fill=(200,255,200,255))
    # 游戏名多行（亮绿色 129,173,81）
    game_y = status_y + line_height
    for idx, line in enumerate(game_name_lines):
        draw_text_clipped(img, (name_x - 2, game_y, img_w - 8, min(img_h - 4, game_y + len(game_name_lines) * line_height)),
                          (name_x, game_y + idx * line_height), line, font, fill=(129,173,81,255))
    # 游戏时长（紧跟在最后一行游戏名下方，无多余空行）
    if playtime_str:
        y_time = game_y + len(game_name_lines) * line_height + 4
        fitted_time = truncate_line(draw, playtime_str, font_small, img_w - name_x - 96)
        draw.text((name_x, y_time), fitted_time, font=font_small, fill=(120,180,255,255))

    # GameId：右下角最底部，与版本号上下堆叠
    game_id_text = str(game_id or "").strip()
    appid_top = None
    if len(game_id_text) <= 20 and game_id_text.isdigit() and game_id_text.lstrip("0"):
        font_appid = load_truetype("NotoSansHans-Medium.otf", 9)
        appid_text = f"GameId:{game_id_text}"
        appid_bbox = draw.textbbox((0, 0), appid_text, font=font_appid)
        appid_w = appid_bbox[2] - appid_bbox[0]
        appid_h = appid_bbox[3] - appid_bbox[1]
        appid_y = img_h - appid_h - 4
        appid_top = appid_y + appid_bbox[1]
        draw.text(
            (img_w - appid_w - 6, appid_y),
            appid_text, font=font_appid, fill=(115, 150, 105),
        )

    # 在线人数渲染（放在最后，确保不会被玩家名遮挡）
    if online_text:
        draw.text((img_w - online_text_w, 10), online_text, font=font_online, fill=(120,180,255,180))

    # 右下角版本号水印（7px 低饱和绿；有 GameId 时堆叠在它上方 4px）
    if version:
        font_version = load_truetype("NotoSansHans-Medium.otf", 7)
        v_text = truncate_line(draw, f"v{str(version)[:64]}", font_version, img_w // 3)
        v_bbox = draw.textbbox((0, 0), v_text, font=font_version)
        v_w = v_bbox[2] - v_bbox[0]
        v_h = v_bbox[3] - v_bbox[1]
        if appid_top is not None:
            v_y = appid_top - 4 - v_bbox[3]
        else:
            v_y = img_h - v_h - 4
        draw.text(
            (img_w - v_w - 6, v_y),
            v_text, font=font_version, fill=(115, 150, 105),
        )

    return img.convert("RGB")
async def render_game_start(data_dir, steamid, player_name, avatar_url, gameid, game_name, api_key=None, superpower=None, online_count=None, sgdb_api_key=None, font_path=None, sgdb_game_name=None, appid=None, proxy=None, version=None, sgdb_api_base=None, steam_store_base=None, steam_api_base=None, style="classic", *, auto_crop=False):

    async def resolve_avatar_frame():
        avatar_frame_path = await get_avatar_frame_path(data_dir, steamid, proxy=proxy)
        if avatar_frame_path:
            return avatar_frame_path
        avatar_frame_url = await get_avatar_frame_url(steamid, proxy=proxy)
        if not avatar_frame_url:
            return None
        return await get_avatar_frame_path(data_dir, steamid, avatar_frame_url, proxy=proxy)

    avatar_path, cover_path, horizontal_cover_path, playtime_hours, avatar_frame_path = await asyncio.gather(
        get_avatar_path(data_dir, steamid, avatar_url, proxy=proxy),
        get_cover_path(
            data_dir, gameid, game_name, sgdb_api_key=sgdb_api_key,
            sgdb_game_name=sgdb_game_name, appid=appid, proxy=proxy,
            api_key=api_key, sgdb_api_base=sgdb_api_base,
            steam_api_base=steam_api_base,
        ),
        get_horizontal_cover_path(
            data_dir, gameid, appid=appid, proxy=proxy,
            steam_store_base=steam_store_base,
        ),
        get_playtime_hours(api_key, steamid, gameid, proxy=proxy) if api_key else _async_none(),
        resolve_avatar_frame(),
    )
    playtime_unowned = api_key is not None and playtime_hours == 0.0
    return await run_render(
        _render_game_start_png, auto_crop, player_name, avatar_path, game_name, cover_path, playtime_hours,
        superpower, online_count, font_path=font_path,
        playtime_unowned=playtime_unowned, avatar_frame_path=avatar_frame_path,
        horizontal_cover_path=horizontal_cover_path, version=version,
        game_id=str(appid or gameid or "").strip(),
        style=style,
    )


def _render_game_start_png(auto_crop, *args, **kwargs):
    img = render_game_start_image(*args, **kwargs)
    if auto_crop and normalize_render_style(kwargs.get("style"), default="classic") != STYLE_GLASS:
        img = crop_image_auto(img, bg_color=(51, 81, 66), threshold=15)
    return encode_png(img)


async def _async_none():
    return None
