import os
from itertools import islice
import math
import time
import hashlib
import asyncio
import httpx
from PIL import Image, ImageDraw, ImageFont
from ...shared.fonts import load_truetype
from ...shared.paths import IMAGES_DIR
from ...shared.logging import logger
from ...shared.network import httpx_client_kwargs
from ...shared.render_images import cache_image, contain_size, encode_png, require_target_size
from ...shared.render_worker import RenderBusyError, run_render
from .glass_theme import (
    COLOR_AWAY,
    COLOR_BUSY,
    COLOR_OFFLINE,
    COLOR_ONLINE,
    COLOR_PLAYING,
    PILL_DARK_FILL,
    PILL_DARK_OUTLINE,
    PILL_DARK_TEXT,
    STYLE_GLASS,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SUBTLE,
    draw_glass_panel,
    draw_glass_pill,
    draw_glowing_dot,
    draw_text_soft_shadow,
    draw_version_watermark,
    fit_single_line,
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

# ============ 样式参考 nonebot-plugin-steam-info 的 draw_friends_status ============
WIDTH = 400
PARENT_AVATAR_SIZE = 72
MEMBER_AVATAR_SIZE = 50
MEMBER_AVATAR_X = 22          # 行内头像左上角 x
MEMBER_AVATAR_Y = 8           # 行内头像左上角 y
ROW_HEIGHT = 64
MAX_LIST_ROWS = 60
ROW_STEP = MEMBER_AVATAR_SIZE + 16  # 66，行与行之间留 2px 间隙
SECTION_HEADER_H = 64
SECTION_BOTTOM_PAD = 16

BG_COLOR = (30, 32, 36)                # 1e2024
SEARCH_BAR_BG = (67, 73, 83)           # 434953
SEARCH_TEXT_COLOR = (183, 204, 213)    # b7ccd5
SECTION_TITLE_COLOR = (197, 214, 212)  # c5d6d4
COUNT_COLOR = (103, 102, 92)           # 67665c
DIVIDER_COLOR = (51, 52, 57)           # 333439
PARENT_NAME_COLOR = (109, 207, 246)    # 6dcff6
PARENT_STATUS_COLOR = (76, 145, 172)   # 4c91ac

# 分组标题后人数计数的 x 坐标（与 nonebot-plugin-steam-info 硬编码一致），其余分组按标题宽度计算
SECTION_COUNT_X = {'在线好友': 115, '离线': 72}

# (名字色, 状态文字色)，与 nonebot-plugin-steam-info personastate_colors 对应
STATUS_COLORS = {
    'playing': ((227, 255, 194), (142, 190, 86)),   # e3ffc2 / 8ebe56
    'online':  ((109, 206, 245), (76, 145, 172)),   # 6dcef5 / 4c91ac
    'busy':    ((109, 206, 245), (76, 145, 172)),
    'snooze':  ((109, 206, 245), (76, 145, 172)),
    'away':    ((69, 119, 142), (54, 89, 105)),     # 45778e / 365969
    'offline': ((150, 150, 151), (101, 101, 101)),  # 969697 / 656565
    'error':   ((215, 110, 110), (180, 90, 90)),
}

RES_DIR = str(IMAGES_DIR)


def _res(name):
    path = os.path.join(RES_DIR, name)
    return path if os.path.exists(path) else None


def _load_image(path, size=None):
    image = load_image_rgba(path)
    return image.resize(size, Image.Resampling.BICUBIC) if image is not None and size else image


def _small_avatar(image):
    if image is not None and max(image.size) > 200:
        return image.resize(contain_size(image.size, (200, 200)), Image.Resampling.LANCZOS)
    return image


def _load_avatar(path):
    return _small_avatar(load_image_rgba(path))


def _cache_avatar(path, payload):
    return _small_avatar(cache_image(path, payload))


PARENT_AVATAR_REFRESH_TTL = 6 * 3600


async def fetch_avatar(avatar_url, data_dir, sid, proxy=None):
    if not avatar_url:
        return None
    avatar_dir = os.path.join(data_dir, "avatars")
    os.makedirs(avatar_dir, exist_ok=True)
    path = os.path.join(avatar_dir, f"{sid}.jpg")
    if os.path.exists(path):
        cached = await run_render(_load_avatar, path)
        if cached is not None:
            return cached
    try:
        async with httpx.AsyncClient(timeout=10, **httpx_client_kwargs(proxy)) as client:
            resp = await client.get(avatar_url)
            if resp.status_code == 200:
                return await run_render(_cache_avatar, path, resp.content)
    except RenderBusyError:
        raise
    except Exception:
        pass
    return None


async def _try_download_cached_url(url_str: str, avatar_dir: str, *, proxy=None):
    url_hash = hashlib.md5(url_str.encode("utf-8")).hexdigest()[:16]
    cache_path = os.path.join(avatar_dir, f"parent_{url_hash}.jpg")
    cache_exists = os.path.exists(cache_path)
    need_refresh = True
    if cache_exists:
        if "qlogo.cn" in url_str:
            try:
                age = time.time() - os.path.getmtime(cache_path)
                need_refresh = age >= PARENT_AVATAR_REFRESH_TTL
            except OSError:
                need_refresh = False
        else:
            # Steam CDN 头像 URL 自身包含图片哈希，URL 未变即无需重复下载
            need_refresh = False

    if cache_exists and not need_refresh:
        cached = await run_render(_load_avatar, cache_path)
        if cached is not None:
            return cached

    try:
        async with httpx.AsyncClient(timeout=10, **httpx_client_kwargs(proxy)) as client:
            resp = await client.get(url_str)
            if resp.status_code == 200 and resp.content:
                image = await run_render(_cache_avatar, cache_path, resp.content)
                if image is not None:
                    return image
    except RenderBusyError:
        raise
    except Exception:
        pass

    return await run_render(_load_avatar, cache_path) if cache_exists else None


async def fetch_parent_avatar(
    avatar_url,
    data_dir,
    *,
    proxy=None,
    fallback_sid=None,
    fallback_url=None,
):
    """获取列表顶栏发起者头像。

    按 avatar_url 的摘要独立命名缓存文件（避免硬编码 parent.jpg 导致多人共用首个发起者头像）；
    优先使用绑定的 Steam 头像（含本地 sid 缓存兜底），不可用或未绑定时回退至发起者自身 ID 头像。
    """
    avatar_dir = os.path.join(data_dir, "avatars")
    os.makedirs(avatar_dir, exist_ok=True)

    url_str = str(avatar_url or "").strip()
    if url_str:
        img = await _try_download_cached_url(url_str, avatar_dir, proxy=proxy)
        if img is not None:
            return img

    sid_clean = str(fallback_sid or "").strip()
    if sid_clean:
        sid_cache = os.path.join(avatar_dir, f"{sid_clean}.jpg")
        if os.path.exists(sid_cache):
            image = await run_render(_load_avatar, sid_cache)
            if image is not None:
                return image

    fb_str = str(fallback_url or "").strip()
    if fb_str and fb_str != url_str:
        img = await _try_download_cached_url(fb_str, avatar_dir, proxy=proxy)
        if img is not None:
            return img
    return None


def get_status_color(status):
    if status == 'playing':
        return (80, 220, 120)  # 绿色
    elif status == 'online':
        return (80, 180, 255)  # 蓝色
    elif status == 'away':
        return (178, 138, 255)  # 紫色（离开，与打盹统一）
    elif status == 'snooze':
        return (178, 138, 255)  # 紫色（打盹）
    elif status == 'busy':
        return (255, 100, 100)  # 红色
    elif status == 'offline':
        return (255, 255, 255)  # 白色
    else:
        return (180, 80, 80)


def get_name_color(status):
    if status == 'playing':
        return (227,255,194)
    elif status == 'online':
        return (80, 180, 255)
    elif status == 'away':
        return (178, 138, 255)
    elif status == 'snooze':
        return (178, 138, 255)
    elif status == 'busy':
        return (255, 100, 100)
    elif status == 'offline':
        return (220, 220, 220)
    else:
        return (255, 120, 120)


def get_status_text(status):
    if status == 'playing':
        return "正在游戏"
    elif status == 'online':
        return "在线"
    elif status == 'away':
        return "离开"
    elif status == 'snooze':
        return "打盹"
    elif status == 'busy':
        return "忙碌"
    elif status == 'offline':
        return "离线"
    else:
        return "异常"


def load_font(size, weight='regular', font_path=None):
    """加载字体：优先 MiSans（与 nonebot-plugin-steam-info 一致），缺失时回退 NotoSansHans / 传入 font_path / 系统字体"""
    if weight == 'bold':
        primary, fallbacks = 'MiSans-Bold.ttf', ('NotoSansHans-Medium.otf',)
    elif weight == 'light':
        primary, fallbacks = 'MiSans-Light.ttf', ('NotoSansHans-Regular.otf',)
    else:
        primary, fallbacks = 'MiSans-Regular.ttf', ('NotoSansHans-Regular.otf',)
    extra = (font_path,) if font_path else ()
    return load_truetype(primary, size, fallbacks=(*fallbacks, *extra))


_fit_text = truncate_line


def draw_parent_status(parent_name, sub_text, fonts, parent_avatar=None):
    """顶部横幅：bot 头像 + 名称 + 状态（参照 nonebot-plugin-steam-info draw_parent_status）"""
    canvas = _load_image(_res('parent_status.png'), (WIDTH, 120))
    if canvas is None:
        canvas = Image.new('RGBA', (WIDTH, 120), (39, 79, 96, 255))
    if parent_avatar is not None:
        avatar = parent_avatar.resize((PARENT_AVATAR_SIZE, PARENT_AVATAR_SIZE), Image.BICUBIC)
    else:
        avatar = _load_image(_res('unknown_avatar.jpg'), (PARENT_AVATAR_SIZE, PARENT_AVATAR_SIZE))
    if avatar is not None:
        avatar_y = 120 - 16 - PARENT_AVATAR_SIZE
        canvas.paste(avatar, (16, avatar_y), avatar)
    draw = ImageDraw.Draw(canvas)
    text_x = 16 + PARENT_AVATAR_SIZE + 16
    name = _fit_text(draw, str(parent_name), fonts['parent_name'], WIDTH - text_x - 12)
    draw.text((text_x, 44), name, font=fonts['parent_name'], fill=PARENT_NAME_COLOR)
    sub = _fit_text(draw, str(sub_text), fonts['parent_sub'], WIDTH - text_x - 12)
    draw.text((text_x, 68), sub, font=fonts['parent_sub'], fill=PARENT_STATUS_COLOR)
    return canvas


def draw_friends_search(fonts):
    """“好友”搜索条（参照 nonebot-plugin-steam-info draw_friends_search）"""
    canvas = Image.new('RGB', (WIDTH, 50), SEARCH_BAR_BG)
    icon = _load_image(_res('friends_search.png'))
    if icon is not None:
        canvas.paste(icon, (WIDTH - icon.width, 0), icon)
    draw = ImageDraw.Draw(canvas)
    draw.text((24, 10), '好友', SEARCH_TEXT_COLOR, font=fonts['search'])
    return canvas


def draw_friend_status(user, avatar, fonts, avatar_frame_paths=None):
    """渲染单行玩家状态（参照 nonebot-plugin-steam-info draw_friend_status，64px 高）"""
    avatar = avatar.convert('RGBA').resize((MEMBER_AVATAR_SIZE, MEMBER_AVATAR_SIZE), Image.BICUBIC)
    canvas = Image.new('RGB', (WIDTH, ROW_HEIGHT), BG_COLOR)
    draw = ImageDraw.Draw(canvas)

    name_color, status_color = STATUS_COLORS.get(user.get('status'), STATUS_COLORS['error'])
    # 不渲染 SteamID：名字缺失或等于 SteamID 时显示“未知玩家”
    raw_name = str(user.get('name') or '')
    display_name = raw_name if raw_name and raw_name != str(user.get('sid')) else '未知玩家'

    # 右侧附加信息：时长（不渲染群名 / SteamID / 下次轮询时间）
    right2_parts = []
    if user.get('status') == 'playing' and user.get('play_str'):
        right2_parts.append(str(user['play_str']))
    right2 = ' | '.join(right2_parts)

    # 第一行：玩家名（忙碌/打盹追加图标）
    icon_reserve = 30 if user.get('status') in ('busy', 'snooze') else 0
    name_x = MEMBER_AVATAR_X + MEMBER_AVATAR_SIZE + 18
    max_name_w = WIDTH - name_x - 12 - icon_reserve
    name_text = _fit_text(draw, display_name, fonts['name'], max_name_w)
    draw.text((name_x, 12), name_text, font=fonts['name'], fill=name_color)
    name_w = int(draw.textlength(name_text, font=fonts['name']))
    icon = None
    if user.get('status') == 'busy':
        icon = _load_image(_res('busy.png'))
    elif user.get('status') == 'snooze':
        icon = _load_image(_res('zzz_online.png'))
    if icon is not None:
        # busy 图标 +4、打盹图标 +8（与 nonebot-plugin-steam-info draw_friend_status 一致）
        icon_x = MEMBER_AVATAR_X + MEMBER_AVATAR_SIZE + 16 + name_w + (4 if user.get('status') == 'busy' else 8)
        canvas.paste(icon, (icon_x, 18), icon)

    # 第二行：状态 / 游戏名
    status = user.get('status')
    if status == 'playing':
        status_text = str(user.get('game') or '未知游戏')
    elif status == 'offline':
        status_text = str(user.get('play_str') or '离线')
    elif status == 'error':
        status_text = str(user.get('play_str') or '获取失败')
    else:
        status_text = {'online': '在线', 'away': '离开', 'snooze': '打盹', 'busy': '忙碌'}.get(status, '在线')
    status_x = MEMBER_AVATAR_X + MEMBER_AVATAR_SIZE + 16
    right2 = _fit_text(draw, right2, fonts['extra'], 126)
    if right2:
        right_w = int(draw.textlength(right2, font=fonts['extra']))
        draw.text((WIDTH - right_w - 12, 36), right2, font=fonts['extra'], fill=COUNT_COLOR)
        status_text = _fit_text(draw, status_text, fonts['status'], WIDTH - status_x - right_w - 12 - 12)
    else:
        status_text = _fit_text(draw, status_text, fonts['status'], WIDTH - status_x - 12)
    draw.text((status_x, 36), status_text, font=fonts['status'], fill=status_color)

    # 头像 + 头像框
    canvas.paste(avatar, (MEMBER_AVATAR_X, MEMBER_AVATAR_Y), avatar)
    if avatar_frame_paths and str(user.get('sid')) in avatar_frame_paths:
        try:
            frame = _load_image(avatar_frame_paths[str(user['sid'])])
            if frame is None:
                return canvas
            frame_size = MEMBER_AVATAR_SIZE + 8
            frame = frame.resize((frame_size, frame_size), Image.BICUBIC)
            fx = MEMBER_AVATAR_X - (frame_size - MEMBER_AVATAR_SIZE) // 2
            fy = MEMBER_AVATAR_Y - (frame_size - MEMBER_AVATAR_SIZE) // 2
            canvas.paste(frame, (fx, fy), frame)
        except Exception as e:
            logger.warning(f"[steam_list_render] 头像框渲染失败: {e}")
    return canvas


def draw_section(title, rows, fonts, show_count=False):
    """渲染一个分组：标题（+人数）+ N 行玩家（参照 nonebot draw_*_friends_status）"""
    canvas = Image.new('RGB', (WIDTH, SECTION_HEADER_H + ROW_STEP * len(rows) + SECTION_BOTTOM_PAD), BG_COLOR)
    draw = ImageDraw.Draw(canvas)
    draw.text((22, 22), title, font=fonts['title'], fill=SECTION_TITLE_COLOR)
    if show_count:
        x = SECTION_COUNT_X.get(title, 22 + int(draw.textlength(title, font=fonts['title'])) + 8)
        draw.text((x, 25), f"({len(rows)})", font=fonts['count'], fill=COUNT_COLOR)
    for i, row in enumerate(rows):
        canvas.paste(row, (0, SECTION_HEADER_H + ROW_STEP * i))
    return canvas


def _render_steam_style(user_list, avatars, parent_avatar, font_path, avatar_frame_paths, parent_name, parent_sub, total):
    """Steam classic Friends layout; assets were fetched by the async entrypoint."""
    fonts = {
        'name':        load_font(20, 'bold', font_path),
        'title':       load_font(22, 'regular', font_path),
        'search':      load_font(20, 'regular', font_path),
        'status':      load_font(18, 'regular', font_path),
        'count':       load_font(18, 'regular', font_path),
        'parent_name': load_font(20, 'bold', font_path),
        'parent_sub':  load_font(18, 'light', font_path),
        'extra':       load_font(14, 'light', font_path),
    }
    logger.info(f"[Font] render_steam_list_image 传入字体路径: {font_path}，实际使用 MiSans（插件内置）")

    user_list = user_list or []
    # 分组（参照 nonebot-plugin-steam-info draw_friends_status 的 section 划分）
    gaming = [u for u in user_list if u.get('status') == 'playing']
    online = [u for u in user_list if u.get('status') in ('online', 'busy', 'snooze', 'away')]
    # 按 nonebot-plugin-steam-info 的 1, 2, 4, 5, 6, 3 顺序：在线 > 忙碌 > 打盹 > 离开
    online.sort(key=lambda u: {'online': 0, 'busy': 1, 'snooze': 2, 'away': 3}.get(u.get('status'), 9))
    offline = [u for u in user_list if u.get('status') == 'offline']
    error = [u for u in user_list if u.get('status') not in ('playing', 'online', 'busy', 'snooze', 'away', 'offline')]

    default_avatar = _load_image(_res('unknown_avatar.jpg'))
    av_map = {
        str(u.get('sid')): (av or default_avatar) if (av or default_avatar) is not None else Image.new('RGBA', (1, 1))
        for u, av in zip(user_list, avatars)
    }

    def make_rows(group):
        return [draw_friend_status(u, av_map[str(u.get('sid'))], fonts, avatar_frame_paths) for u in group]

    # nonebot-plugin-steam-info 的“家长状态”条：bot 身份 + 监控信息）
    if parent_name is None:
        parent_name = 'Steam 状态监控'
    if parent_sub is None:
        parent_sub = f"监控中 · {len(user_list)} 位玩家"
    if total > len(user_list):
        parent_sub = f"显示 {len(user_list)}/{total} 位玩家 · {parent_sub}"
    banner = draw_parent_status(parent_name, parent_sub, fonts, parent_avatar=parent_avatar)
    search_bar = draw_friends_search(fonts)

    sections = []
    if gaming:
        sections.append(draw_section('游戏中', make_rows(gaming), fonts))
    if online:
        sections.append(draw_section('在线好友', make_rows(online), fonts, show_count=True))
    if offline:
        sections.append(draw_section('离线', make_rows(offline), fonts, show_count=True))
    if error:
        sections.append(draw_section('异常', make_rows(error), fonts, show_count=True))

    # 拼合图片（参照 nonebot-plugin-steam-info draw_friends_status）
    height = banner.height + search_bar.height + sum(s.height for s in sections)
    canvas = Image.new('RGB', require_target_size((WIDTH, height)), BG_COLOR)
    canvas.paste(banner.convert('RGB'), (0, 0))
    canvas.paste(search_bar, (0, banner.height))
    y = banner.height + search_bar.height
    for i, section in enumerate(sections):
        canvas.paste(section, (0, y))
        y += section.height
        if i != len(sections) - 1:
            ImageDraw.Draw(canvas).rectangle([0, y - 1, WIDTH, y], fill=DIVIDER_COLOR)

    return encode_png(canvas)


# ============ 旧版卡片风格（enable_steam_style 关闭时使用） ============

STEAM_BG_TOP = (44, 62, 80)
STEAM_BG_BOTTOM = (24, 32, 44)
CARD_BG = (38, 44, 56, 230)
CARD_RADIUS = 12
COVER_LIST_W, COVER_LIST_H = 50, 75
AVATAR_SIZE = 72
AVATAR_RADIUS = 12
CARD_HEIGHT = 110
CARD_MARGIN = 18
CARD_GAP = 12
FONT_PATH_BOLD = "msyhbd.ttc"
FONT_PATH = "msyh.ttc"

# 状态色渐变参数
GRADIENT_ALPHA_START = 77  # 30% of 255
GRADIENT_STOP_FRAC = 0.70  # 70% 处完全透明


def make_status_gradient(card_w, card_h, status_color, status):
    """生成卡片状态色左到右渐变 α 叠加层；离线不叠加；圆角裁剪匹配 CARD_RADIUS"""
    if status == 'offline':
        return None
    overlay = Image.new('RGBA', (card_w, card_h), (0, 0, 0, 0))
    r, g, b = status_color
    stop_x = int(card_w * GRADIENT_STOP_FRAC)
    for x in range(stop_x):
        ratio = 1.0 - (x / stop_x)
        alpha = int(GRADIENT_ALPHA_START * ratio)
        if alpha <= 0:
            continue
        overlay.paste((r, g, b, alpha), (x, 0, x + 1, card_h))
    # 圆角裁剪：mask 与渐变原有 alpha 合并，保留渐变值且裁剪为圆角
    alpha = overlay.getchannel('A')
    mask = Image.new("L", (card_w, card_h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, card_w-1, card_h-1), radius=CARD_RADIUS, fill=255)
    masked_alpha = Image.composite(alpha, Image.new('L', (card_w, card_h), 0), mask)
    overlay.putalpha(masked_alpha)
    return overlay


def _render_card_style(user_list, avatars, font_path, avatar_frame_paths, covers, total):
    """Original classic V3 card layout."""
    extra = (font_path,) if font_path else ()
    font_title = load_truetype("NotoSansHans-Regular.otf", 28, fallbacks=extra)
    font_name = load_truetype("NotoSansHans-Regular.otf", 22, fallbacks=extra)
    font_game = load_truetype("NotoSansHans-Regular.otf", 18, fallbacks=extra)
    font_status = load_truetype("NotoSansHans-Medium.otf", 16, fallbacks=extra)
    font_small = load_truetype("NotoSansHans-Regular.otf", 14, fallbacks=extra)

    n = len(user_list)
    width = 600
    height = CARD_MARGIN + n * (CARD_HEIGHT + CARD_GAP) + CARD_MARGIN + 50
    img = Image.new('RGBA', require_target_size((width, height)), STEAM_BG_TOP)
    draw = ImageDraw.Draw(img)
    # 渐变背景
    for y in range(height):
        ratio = y / (height-1)
        r = int(STEAM_BG_TOP[0]*(1-ratio) + STEAM_BG_BOTTOM[0]*ratio)
        g = int(STEAM_BG_TOP[1]*(1-ratio) + STEAM_BG_BOTTOM[1]*ratio)
        b = int(STEAM_BG_TOP[2]*(1-ratio) + STEAM_BG_BOTTOM[2]*ratio)
        draw.line([(0, y), (width, y)], fill=(r, g, b))
    # 标题
    title = "Steam 玩家状态列表"
    title_bbox = draw.textbbox((0,0), title, font=font_title)
    draw.text(((width-title_bbox[2]+title_bbox[0])//2, 12), title, font=font_title, fill=(255,255,255))
    # 卡片
    for idx, user in enumerate(user_list):
        top = CARD_MARGIN + idx * (CARD_HEIGHT + CARD_GAP) + 50
        left = CARD_MARGIN
        # 卡片底
        card = Image.new('RGBA', (width-2*CARD_MARGIN, CARD_HEIGHT), (0,0,0,0))
        card_draw = ImageDraw.Draw(card)
        card_draw.rounded_rectangle((0,0,width-2*CARD_MARGIN,CARD_HEIGHT), radius=CARD_RADIUS, fill=CARD_BG)
        # 叠加状态色渐变
        gradient = make_status_gradient(width-2*CARD_MARGIN, CARD_HEIGHT, get_status_color(user['status']), user['status'])
        if gradient is not None:
            card = Image.alpha_composite(card, gradient)
            card_draw = ImageDraw.Draw(card)
        # 头像（正方形+小圆角）
        avatar = avatars[idx]
        if avatar:
            avatar = avatar.resize((AVATAR_SIZE, AVATAR_SIZE), Image.LANCZOS)
            mask = Image.new("L", (AVATAR_SIZE, AVATAR_SIZE), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0,0,AVATAR_SIZE,AVATAR_SIZE), radius=AVATAR_RADIUS, fill=255)
            card.paste(avatar, (18, (CARD_HEIGHT-AVATAR_SIZE)//2), mask)
            # 头像框
            if avatar_frame_paths and user["sid"] in avatar_frame_paths:
                try:
                    frame_path = avatar_frame_paths[user["sid"]]
                    frame_size = AVATAR_SIZE + 12
                    frame_offset = (frame_size - AVATAR_SIZE) // 2
                    frame_img = load_image_rgba(frame_path).resize((frame_size, frame_size), Image.LANCZOS)
                    frame_x = 18 - frame_offset
                    frame_y = (CARD_HEIGHT-AVATAR_SIZE)//2 - frame_offset
                    card.alpha_composite(frame_img, (frame_x, frame_y))
                except Exception as e:
                    print(f"[steam_list_render] 头像框渲染失败: {e}")
        # 顺序：玩家名（游戏时浅绿色），在线状态/游戏名（深绿色），上次在线/已游玩时间
        name_x = 18+AVATAR_SIZE+18
        name_y = 18
        limit = width - 2 * CARD_MARGIN - name_x - (COVER_LIST_W + 28 if covers and user.get('sid') in covers else 18)
        # 玩家名颜色
        if user['status'] == 'playing':
            name_color = (227,255,194)
        else:
            name_color = get_name_color(user['status'])
        card_draw.text((name_x, name_y), truncate_line(card_draw, user['name'], font_name, limit), font=font_name, fill=name_color)
        # 在线状态/游戏名
        status_y = name_y + 28
        info_y = status_y  # 默认值，online/away/snooze/busy/offline无play_str时回退
        if user['status'] == 'playing':
            # 游戏名深绿色
            card_draw.text((name_x, status_y), truncate_line(card_draw, f"正在玩：{user['game']}", font_game, limit), font=font_game, fill=(131,175,80))
            # 已游玩时间
            info_y = status_y + 26
            card_draw.text((name_x, info_y), truncate_line(card_draw, f"时长：{user['play_str']}", font_small, limit), font=font_small, fill=(180,220,180))
        elif user['status'] in ('online', 'away', 'snooze', 'busy'):
            # 其它在线状态
            card_draw.text((name_x, status_y), get_status_text(user['status']), font=font_game, fill=get_status_color(user['status']))
            # 不显示时长
        elif user['status'] == 'offline' and user['play_str']:
            # 离线状态白色
            card_draw.text((name_x, status_y), "离线", font=font_game, fill=(255,255,255))
            info_y = status_y + 26
            card_draw.text((name_x, info_y), truncate_line(card_draw, user['play_str'], font_small, limit), font=font_small, fill=(180,180,180))
        elif user['status'] == 'error':
            card_draw.text((name_x, status_y), "异常", font=font_game, fill=(255,120,120))
            info_y = status_y + 26
            card_draw.text((name_x, info_y), truncate_line(card_draw, user['play_str'], font_small, limit), font=font_small, fill=(255,120,120))
        # 群号 + SteamID（alllist专用）
        sid_y = info_y + 22 if (user.get('play_str') or user['status'] != 'error') else status_y + 24
        if user.get('group_id'):
            card_draw.text((name_x, sid_y), truncate_line(card_draw, f"群: {user['group_id']} | {user['sid']}", font_small, limit), font=font_small, fill=(120,140,160))
        # 下次轮询时间
        if user.get('poll_str'):
            poll_y = sid_y + 18
            card_draw.text((name_x, poll_y), truncate_line(card_draw, user['poll_str'], font_small, limit), font=font_small, fill=(100,120,140))
        # 游戏竖版封面（右侧）
        if covers and user.get('sid') in covers:
            try:
                cover_img = load_image_rgba(covers[user['sid']])
                cw, ch = COVER_LIST_W, COVER_LIST_H
                cover_img = cover_img.resize((cw, ch), Image.LANCZOS)
                cx = width-2*CARD_MARGIN - cw - 18
                cy = (CARD_HEIGHT - ch) // 2
                # 画框边框
                card_draw.rounded_rectangle((cx-2, cy-2, cx+cw+2, cy+ch+2), radius=4, outline=(255,255,255,180), width=2)
                card.alpha_composite(cover_img, (cx, cy))
            except Exception as e:
                print(f"[steam_list_render] 封面渲染失败: {e}")
        img.alpha_composite(card, (left, top))
    # 统计
    stat_str = f"在线: {sum(1 for u in user_list if u['status'] in ('playing','online','away','snooze','busy'))} / 总数: {len(user_list)}"
    if total > n:
        draw.text((CARD_MARGIN, height - 36), f"显示 {n}/{total} 位玩家", font=font_small, fill=(180,220,255))
    draw.text((width-220, height-36), stat_str, font=font_small, fill=(180,220,255))
    # 输出
    return encode_png(img.convert("RGB"))


def _glass_status_meta(status):
    mapping = {
        "playing": (COLOR_PLAYING, (104, 224, 110, 175), "正在游玩"),
        "online": (COLOR_ONLINE, (96, 198, 255, 170), "在线"),
        "busy": (COLOR_BUSY, (255, 110, 110, 165), "忙碌"),
        "away": (COLOR_AWAY, (172, 138, 255, 160), "离开"),
        "snooze": (COLOR_AWAY, (172, 138, 255, 160), "打盹"),
        "offline": (COLOR_OFFLINE, (158, 172, 190, 135), "离线"),
    }
    return mapping.get(status, ((230, 112, 112), (230, 100, 100, 160), "异常"))


def _render_glass_style(users, user_avatars, parent_avatar, font_path, avatar_frame_paths, covers,
                        parent_name, parent_sub, parent_avatar_sid, version, total):
    """Glass list layouts share prefetched material with the classic layouts."""
    width = 540
    pad_x = 18
    pad_top = 18
    inner_w = width - pad_x * 2

    gaming = [u for u in users if u.get("status") == "playing"]
    online = [u for u in users if u.get("status") in ("online", "busy", "snooze", "away")]
    online.sort(key=lambda u: {"online": 0, "busy": 1, "snooze": 2, "away": 3}.get(u.get("status"), 9))
    offline = [u for u in users if u.get("status") == "offline"]
    errors = [u for u in users if u.get("status") not in ("playing", "online", "busy", "snooze", "away", "offline")]

    sections = []
    if gaming:
        sections.append(("游戏中", gaming, COLOR_PLAYING))
    if online:
        sections.append(("在线好友", online, COLOR_ONLINE))
    if offline:
        sections.append(("离线", offline, COLOR_OFFLINE))
    if errors:
        sections.append(("异常", errors, COLOR_BUSY))

    has_admin_meta = any(u.get("group_id") or u.get("poll_str") for u in users)
    row_h = 84 if has_admin_meta else 72
    row_gap = 9
    sec_hdr_h = 34
    sec_gap = 12
    banner_h = 88

    body_h = 0
    if sections:
        for _title, group_users, _col in sections:
            body_h += sec_hdr_h + len(group_users) * row_h + max(0, len(group_users) - 1) * row_gap + sec_gap
        body_h -= sec_gap
    else:
        body_h = 76

    total_h = pad_top + banner_h + 16 + body_h + 26

    av_map = {
        str(u.get("sid")): (None if isinstance(av, BaseException) else av)
        for u, av in zip(users, user_avatars)
    }
    if parent_avatar is None and parent_avatar_sid:
        parent_avatar = av_map.get(str(parent_avatar_sid))

    canvas = render_aurora_canvas(
        width,
        total_h,
        accent_primary=(58, 166, 228),
        accent_secondary=(48, 158, 148),
    )
    blurred_bg = prepare_blurred_backdrop(canvas, blur_radius=20)

    font_sec = load_glass_font(15, weight="bold", font_path=font_path)
    font_name = load_glass_font(18, weight="bold", font_path=font_path)
    font_status = load_glass_font(14, weight="regular", font_path=font_path)
    font_meta = load_glass_font(12, weight="regular", font_path=font_path)
    font_pill = load_glass_font(12, weight="bold", font_path=font_path)

    # 1. 顶部总览毛玻璃横幅
    bx0, by0 = pad_x, pad_top
    bx1, by1 = width - pad_x, pad_top + banner_h
    draw_glass_panel(
        canvas,
        (bx0, by0, bx1, by1),
        radius=16,
        tint=(212, 240, 255, 20),
        sheen_top_alpha=34,
        shadow=True,
        preblurred_bg=blurred_bg,
    )
    paste_glowing_avatar(
        canvas,
        parent_avatar,
        (bx0 + 16, by0 + (banner_h - 56) // 2),
        56,
        circle=True,
        halo_color=(116, 208, 255, 160),
        halo_blur=7,
    )

    draw = ImageDraw.Draw(canvas)
    online_total = len(gaming) + len(online)
    offline_total = len(offline)
    error_total = len(errors)
    stat_badge = f"在线 {online_total} / {len(users)}"
    pill_bbox = draw.textbbox((0, 0), stat_badge, font=font_pill)
    stat_pw = max(1, int(pill_bbox[2] - pill_bbox[0])) + 22
    pill_x = bx1 - stat_pw - 16
    pill_y = by0 + 17
    _, pill_h = draw_glass_pill(
        canvas,
        (pill_x, pill_y),
        stat_badge,
        font_pill,
        text_color=PILL_DARK_TEXT,
        fill=PILL_DARK_FILL,
        outline=PILL_DARK_OUTLINE,
        pad_x=11,
        pad_y=4,
    )

    hdr_title = str(parent_name or "Steam 状态监控")
    if parent_sub:
        hdr_sub = str(parent_sub)
    else:
        sub_parts = [
            f"游戏中 {len(gaming)} 人",
            f"闲置在线 {len(online)} 人",
            f"离线 {offline_total} 人",
        ]
        if error_total:
            sub_parts.append(f"异常 {error_total} 人")
        hdr_sub = " · ".join(sub_parts)

    if total > len(users):
        hdr_sub = f"显示 {len(users)}/{total} 位玩家 · {hdr_sub}"

    htx = bx0 + 16 + 56 + 16
    hdr_max_w = max(110, pill_x - 12 - htx)
    fitted_hdr, font_hdr = fit_single_line(
        draw, hdr_title, hdr_max_w, sizes=(20, 18, 16), weight="bold", font_path=font_path
    )
    draw.text((htx, by0 + 17), fitted_hdr, font=font_hdr, fill=TEXT_PRIMARY)

    # 胶囊上移与主标题同行后，副标题置于胶囊下方安全净空处，整行可用宽度不再与胶囊冲突
    sub_y = max(by0 + 50, pill_y + pill_h + 8)
    sub_max_w = max(140, bx1 - 16 - htx)
    fitted_sub, font_sub = fit_single_line(
        draw, hdr_sub, sub_max_w, sizes=(14, 13, 12), weight="regular", font_path=font_path
    )
    draw.text(
        (htx, sub_y),
        fitted_sub,
        font=font_sub,
        fill=TEXT_SUBTLE,
    )

    # 2. 各状态分组与玩家毛玻璃卡片
    cy = by1 + 16
    if not sections:
        draw_glass_panel(
            canvas,
            (bx0, cy, bx1, cy + 68),
            radius=14,
            tint=(212, 238, 255, 18),
            shadow=False,
            preblurred_bg=blurred_bg,
        )
        draw.text((width / 2, cy + 34), "暂无监控玩家", font=font_status, fill=TEXT_SUBTLE, anchor="mm")
    else:
        for sec_title, group_users, sec_col in sections:
            draw_glowing_dot(canvas, (bx0 + 8, cy + 15), sec_col, (*sec_col, 180), core_radius=3, glow_radius=7)
            draw_text_soft_shadow(
                canvas,
                (bx0 + 20, cy + 5),
                sec_title,
                font_sec,
                fill=TEXT_PRIMARY,
                alpha=125,
                blur=1.2,
                dy=1,
            )
            cnt_x = bx0 + 24 + text_width(draw, sec_title, font_sec)
            draw_text_soft_shadow(
                canvas,
                (cnt_x, cy + 7),
                f"({len(group_users)})",
                font_meta,
                fill=TEXT_SUBTLE,
                alpha=115,
                blur=1.0,
                dy=1,
            )
            cy += sec_hdr_h

            for idx, user in enumerate(group_users):
                rx0, ry0 = bx0, cy
                rx1, ry1 = bx1, cy + row_h
                st = user.get("status")
                dot_col, glow_col, st_label = _glass_status_meta(st)

                border_hi = (
                    (192, 250, 184, 145)
                    if st == "playing"
                    else (255, 255, 255, 108)
                    if st in ("online", "busy", "away", "snooze")
                    else (225, 240, 255, 72)
                )
                draw_glass_panel(
                    canvas,
                    (rx0, ry0, rx1, ry1),
                    radius=13,
                    tint=(212, 242, 255, 22) if st != "offline" else (196, 222, 246, 14),
                    sheen_top_alpha=28 if st != "offline" else 16,
                    border_highlight=border_hi,
                    border_muted=(84, 126, 160, 44),
                    border_width=1.15,
                    shadow=False,
                    preblurred_bg=blurred_bg,
                )

                sid_str = str(user.get("sid") or "")
                av_sz = 48
                avx = rx0 + 14
                avy = ry0 + (row_h - av_sz) // 2
                frame_path = (avatar_frame_paths or {}).get(sid_str)
                paste_glowing_avatar(
                    canvas,
                    av_map.get(sid_str),
                    (avx, avy),
                    av_sz,
                    circle=True,
                    halo_color=glow_col if st != "offline" else (130, 155, 180, 75),
                    halo_blur=6,
                    avatar_frame=frame_path,
                )

                # 右侧封面缩略图（仅正在游戏且存在封面时渲染）
                right_limit = rx1 - 14
                cover_path = (covers or {}).get(sid_str) if st == "playing" else None
                if cover_path:
                    cw, ch = 40, row_h - 16
                    cx0 = rx1 - 14 - cw
                    cy0 = ry0 + 8
                    paste_rounded_image(
                        canvas,
                        load_image_rgba(cover_path),
                        (cx0, cy0, cx0 + cw, cy0 + ch),
                        radius=6,
                        fit_mode="cover",
                        placeholder_text=None,
                    )
                    right_limit = cx0 - 12

                # 右侧游玩时长胶囊
                play_str = str(user.get("play_str") or "").strip()
                if st == "playing" and play_str:
                    play_badge = truncate_line(draw, play_str, font_meta, 118)
                    pw = text_width(draw, play_badge, font_meta) + 18
                    draw_glass_pill(
                        canvas,
                        (right_limit - pw, ry0 + 13),
                        play_badge,
                        font_meta,
                        text_color=(194, 246, 166, 240),
                        fill=(34, 78, 46, 115),
                        outline=(138, 220, 120, 90),
                        pad_x=9,
                        pad_y=2,
                    )
                    name_right_limit = right_limit - pw - 8
                else:
                    name_right_limit = right_limit

                raw_name = str(user.get("name") or "")
                disp_name = raw_name if raw_name and raw_name != sid_str else (raw_name or "未知玩家")
                ntx = avx + av_sz + 14
                name_text = truncate_line(draw, disp_name, font_name, max(80, name_right_limit - ntx))
                name_top = ry0 + (10 if has_admin_meta else 13)
                name_col = TEXT_PRIMARY if st != "offline" else (206, 214, 224, 240)
                draw.text((ntx, name_top), name_text, font=font_name, fill=name_col)

                # 第二行：状态或游戏名
                st_y = name_top + 25
                if st == "playing":
                    detail_text = f"正在玩 · {user.get('game') or '未知游戏'}"
                elif st in ("offline", "error") and play_str:
                    detail_text = play_str
                else:
                    detail_text = st_label
                detail_fitted = truncate_line(draw, detail_text, font_status, max(80, right_limit - ntx))
                detail_col = (176, 242, 150, 255) if st == "playing" else (*dot_col, 244)
                draw.text((ntx, st_y), detail_fitted, font=font_status, fill=detail_col)

                # 第三行（仅 alllist 传入群号/下次轮询信息时展示）
                if has_admin_meta:
                    meta_parts = []
                    if user.get("group_id"):
                        meta_parts.append(f"群 {user['group_id']}")
                    if sid_str:
                        meta_parts.append(sid_str)
                    if user.get("poll_str"):
                        meta_parts.append(str(user["poll_str"]))
                    if meta_parts:
                        meta_line = truncate_line(draw, " · ".join(meta_parts), font_meta, max(80, right_limit - ntx))
                        draw.text((ntx, st_y + 20), meta_line, font=font_meta, fill=TEXT_MUTED)

                cy += row_h + (row_gap if idx < len(group_users) - 1 else 0)
            cy += sec_gap

    draw_version_watermark(canvas, version, right_pad=8, bottom_pad=4)
    return encode_png(canvas.convert("RGB"))


async def _async_empty():
    return None


async def render_steam_list_image(data_dir, user_list, font_path=None, proxy=None,
                                  avatar_frame_paths=None, covers=None,
                                  parent_name=None, parent_sub=None, parent_avatar_url=None,
                                  steam_style=False, *, parent_avatar_sid=None,
                                  parent_fallback_url=None, style="classic", version=None):
    """渲染 Steam 玩家状态列表图片。

    style="glass"：使用全新毛玻璃极光列表风格；
    style="classic"：按 steam_style 二选一（True=好友列表风，False=V3.3.3 卡片风）。
    """
    total = len(user_list or ())
    users = list(islice(user_list or (), MAX_LIST_ROWS))
    is_glass = normalize_render_style(style, default="classic") == STYLE_GLASS
    limit = asyncio.Semaphore(4)

    async def get_avatar(user):
        async with limit:
            return await fetch_avatar(user.get("avatar_url"), data_dir, str(user.get("sid", "")), proxy=proxy)

    parent_task = None
    if is_glass or steam_style:
        fallback_sid = parent_avatar_sid if is_glass else None
        fallback_url = parent_fallback_url if is_glass else None
        if parent_avatar_url or fallback_sid or fallback_url:
            parent_task = fetch_parent_avatar(parent_avatar_url, data_dir, proxy=proxy,
                                              fallback_sid=fallback_sid, fallback_url=fallback_url)
    fetched = await asyncio.gather(*(get_avatar(user) for user in users), parent_task or _async_empty(), return_exceptions=True)
    for value in fetched:
        if isinstance(value, RenderBusyError):
            raise value
    avatars, parent_avatar = fetched[:-1], fetched[-1]
    avatars = [None if isinstance(value, BaseException) else value for value in avatars]
    if isinstance(parent_avatar, BaseException):
        parent_avatar = None
    if is_glass:
        return await run_render(_render_glass_style, users, avatars, parent_avatar, font_path,
                                avatar_frame_paths, covers, parent_name, parent_sub, parent_avatar_sid, version, total)
    if steam_style:
        return await run_render(_render_steam_style, users, avatars, parent_avatar, font_path,
                                avatar_frame_paths, parent_name, parent_sub, total)
    return await run_render(_render_card_style, users, avatars, font_path, avatar_frame_paths, covers, total)
