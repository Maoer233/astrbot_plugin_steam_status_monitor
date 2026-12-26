import json
import os
import asyncio
import httpx
from itertools import islice
import aiohttp
from PIL import Image, ImageChops, ImageDraw
from typing import Set, Optional, Dict, Any

from ...shared.fonts import load_truetype
from ...shared.render_images import MAX_SOURCE_BYTES, decode_image, encode_png, require_target_size
from ...shared.render_worker import RenderBusyError, run_render
from ...shared.logging import logger
from ...infrastructure.clients.steam import pooled_get
from ...shared.network import aiohttp_connector, httpx_client_kwargs
from ...infrastructure.persistence.achievement_blacklist_store import (
    REASON_NO_STATS,
    SOURCE_AUTO,
    AchievementBlacklistStore,
)
from ...presentation.renderers.glass_theme import (
    COLOR_GOLD,
    COLOR_ONLINE,
    PILL_DARK_FILL,
    PILL_DARK_OUTLINE,
    PILL_DARK_TEXT,
    STYLE_GLASS,
    TEXT_BODY,
    TEXT_PRIMARY,
    TEXT_SUBTLE,
    draw_glass_panel,
    draw_glass_pill,
    draw_glass_progress,
    draw_version_watermark,
    finite_number,
    fit_single_line,
    load_default_avatar,
    load_glass_font,
    normalize_render_style,
    paste_glowing_avatar,
    prepare_blurred_backdrop,
    render_aurora_canvas,
    text_width,
    truncate_line,
    wrap_lines,
)


MAX_ACHIEVEMENT_CARDS = 40


def _unlock_percent(value):
    pct = finite_number(value)
    return min(100.0, max(0.0, pct)) if pct is not None else None


def _prepare_icon(source, size):
    image = decode_image(source)
    if image is None:
        return None
    image = image.resize((size, size), Image.Resampling.LANCZOS)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size - 1, size - 1), 12, fill=255)
    image.putalpha(ImageChops.multiply(image.getchannel("A"), mask))
    return image


class AchievementMonitor:
    def __init__(self, data_dir: str, steam_api_base: str = "https://api.steampowered.com", proxy: str = None):
        self.data_dir = data_dir
        self.steam_api_base = (steam_api_base or "https://api.steampowered.com").rstrip("/")
        self.proxy = proxy
        self.initial_achievements = {}  # {(group_id, steamid, appid): set_of_achievement_names}
        os.makedirs(data_dir, exist_ok=True)
        self.achievements_file = os.path.join(data_dir, "achievements_cache.json")
        self._load_achievements_cache()
        self.details_cache = {}  # (group_id, appid) -> details 缓存
        self.blacklist_store = AchievementBlacklistStore(data_dir)

    # ---------- 黑名单：唯一事实源为 blacklist_store ----------

    @property
    def achievement_blacklist(self):
        """只读兼容：返回当前名单快照；写入请走 add_to_blacklist / remove_appids。"""
        return set(self.blacklist_store.entries)

    def is_blacklisted(self, appid) -> bool:
        return self.blacklist_store.contains(appid)

    def add_to_blacklist(self, appid, reason, game_name="", source=SOURCE_AUTO) -> bool:
        return self.blacklist_store.add(
            appid, reason=reason, game_name=game_name, source=source
        )

    def remove_appids(self, appids):
        return self.blacklist_store.remove(appids)

    def clear_blacklist(self) -> int:
        return self.blacklist_store.clear()

    def list_entries(self):
        return self.blacklist_store.items()

    def _save_blacklist(self):
        """兼容旧调用点。"""
        return self.blacklist_store.save()

    def is_blacklist_verified(self) -> bool:
        return os.path.exists(os.path.join(self.data_dir, "achievement_blacklist_verified.flag"))

    async def verify_blacklist_once(self):
        """首次启动校验历史黑名单：用全局成就接口判断黑名单里的游戏是否本身有成就，
        有成就则视为历史误拉黑（旧逻辑把“描述为空/网络失败”当无成就）并移出。
        仅在未校验过时执行一次（标记文件），避免每次重启重复请求。"""
        if self.is_blacklist_verified():
            return
        try:
            await self._verify_blacklist_entries()
        except Exception as e:
            logger.warning(f"[成就黑名单校验] 校验异常: {e}")
        finally:
            try:
                with open(
                    os.path.join(self.data_dir, "achievement_blacklist_verified.flag"),
                    "w",
                    encoding="utf-8",
                ) as f:
                    f.write("1")
            except Exception:
                pass

    async def _verify_blacklist_entries(self):
        entries = self.list_entries()
        if not entries:
            return
        url = f"{self.steam_api_base}/ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2/"
        removed = []
        for appid, meta in entries:
            if str(meta.get("source") or "") == "manual":
                continue  # 手动加入的条目永不被自动校验移除
            keep = True  # 默认保留；只有确认“本身有成就”才移出
            try:
                async with httpx.AsyncClient(timeout=15, **httpx_client_kwargs(self.proxy)) as client:
                    resp = await client.get(url, params={"gameid": appid})
                    if resp.status_code == 200:
                        data = resp.json()
                        achievements = (data.get("achievementpercentages") or {}).get("achievements") or []
                        if achievements:
                            keep = False  # 游戏本身有成就 → 历史误拉黑
            except Exception:
                keep = True  # 网络失败：保留，避免误删真正无成就的
            if not keep:
                removed.append(appid)
            await asyncio.sleep(0.3)
        if removed:
            self.remove_appids(removed)
            logger.info(f"[成就黑名单校验] 移出 {len(removed)} 个历史误拉黑游戏（本身有成就）: {removed}")
        else:
            logger.info("[成就黑名单校验] 未发现历史误拉黑条目")

    def _load_achievements_cache(self):
        """加载成就缓存"""
        try:
            if os.path.exists(self.achievements_file):
                with open(self.achievements_file, 'r', encoding='utf-8') as f:
                    self.initial_achievements = json.load(f)
        except Exception as e:
            print(f"加载成就缓存失败: {e}")
            self.initial_achievements = {}
    
    def _save_achievements_cache(self):
        """保存成就缓存"""
        try:
            with open(self.achievements_file, 'w', encoding='utf-8') as f:
                json.dump(self.initial_achievements, f, ensure_ascii=False)
        except Exception as e:
            print(f"保存成就缓存失败: {e}")
    
    async def _request(self, client, url, params):
        return await pooled_get(getattr(self, "key_owner", None), client, url, params, "achievement")

    async def get_player_achievements(self, api_key: str, group_id: str, steamid: str, appid: int, game_name: str = "") -> Optional[Set[str]]:
        """
        获取指定玩家在指定游戏中的已解锁成就 apiname 集合。
        - 返回 set（可能为空集）= 查询成功（HTTP 200 + success=true，即使 0 解锁/无描述）；
        - 返回 None = 本次未取到（隐私 401 / 网络失败等），不拉黑，按正常轮询重试。
        仅当 HTTP 400 且返回 no stats（游戏本身无成就统计）时才加入黑名单并跳过后续轮询。
        """
        # 黑名单机制
        if self.blacklist_store.contains(appid):
            return None
        url = f"{self.steam_api_base}/ISteamUserStats/GetPlayerAchievements/v1/"
        lang_list = ["schinese", "english", "en"]
        saw_no_stats = False
        for lang in lang_list:
            if saw_no_stats:
                break
            params = {
                "key": api_key,
                "steamid": steamid,
                "appid": appid,
                "l": lang
            }
            for attempt in range(3):
                try:
                    async with httpx.AsyncClient(timeout=15, **httpx_client_kwargs(self.proxy)) as client:
                        response = await self._request(client, url, params)
                        if response is None:
                            return None
                        status = response.status_code
                        if status == 200:
                            data = response.json()
                            stats = data.get("playerstats") or {}
                            if stats.get("success"):
                                # 成功：只要 success=true 即视为拿到数据（描述为空、0 解锁都属正常）
                                achievements = stats.get("achievements") or []
                                return {
                                    ach["apiname"] for ach in achievements
                                    if ach.get("achieved", 0) == 1
                                }
                            # success=false：检查是否为“无成就统计”
                            err = str(stats.get("error") or "").lower()
                            if "no stats" in err:
                                saw_no_stats = True
                                break
                            # 其它（如隐私：Profile is not public）→ 换语言/重试
                            logger.info(f"[成就获取] appid={appid} lang={lang} success=false error={stats.get('error')}")
                        elif status == 401:
                            logger.info(f"[成就获取] 玩家 {steamid} 游戏 {appid} 成就隐私，跳过")
                            return None
                        elif status == 400:
                            # 400 通常表示该游戏没有成就统计（no stats）
                            try:
                                err = str((response.json().get("playerstats") or {}).get("error") or "").lower()
                            except Exception:
                                err = ""
                            if "no stats" in err:
                                saw_no_stats = True
                                break
                            logger.warning(f"[成就获取] appid={appid} HTTP 400 非 no stats（{err or '未知'}）")
                        else:
                            # 5xx / 429 等网络类错误：不拉黑，按正常轮询重试
                            logger.warning(f"[成就获取] appid={appid} HTTP {status} (第{attempt+1}次, lang={lang})")
                except Exception as e:
                    logger.warning(f"[成就获取] appid={appid} 请求异常: {type(e).__name__} (第{attempt+1}次, lang={lang})")
        if saw_no_stats:
            name = game_name or self.blacklist_store.name_of(appid)
            added = self.add_to_blacklist(
                appid, reason=REASON_NO_STATS, game_name=name, source=SOURCE_AUTO
            )
            print(f"游戏 {appid} 已加入成就黑名单（无成就统计）")
            logger.info(
                f"[成就黑名单] 游戏 {appid} 无成就统计，已加入黑名单并跳过轮询"
                f"{'' if added else '（已存在，保留首次记录）'}"
            )
        return None

    async def get_achievement_details(self, group_id: str, appid: int, lang: str = "schinese", api_key: str = "", steamid: str = "") -> Dict[str, Any]:
        """
        获取游戏全部成就的详细信息（apiname -> {name, description, icon, percent}）
        icon/icongray 字段自动拼接为标准URL（如不是完整URL）
        若 description 为空，自动尝试多语言
        """
        # 黑名单机制
        if self.blacklist_store.contains(appid):
            return {}
        # 优先用缓存
        cache_key = (group_id, appid)
        if cache_key in self.details_cache:
            return self.details_cache[cache_key]
        lang_list = [lang, "schinese", "english", "en"]
        url_stats = f"{self.steam_api_base}/ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2/?gameid={appid}"
        details = {}
        for try_lang in lang_list:
            url = f"{self.steam_api_base}/ISteamUserStats/GetSchemaForGame/v2/"
            try:
                async with httpx.AsyncClient(timeout=15, **httpx_client_kwargs(self.proxy)) as client:
                    # 成就元数据
                    resp = await self._request(client, url, {"appid": appid, "key": api_key, "l": try_lang})
                    if resp is None:
                        return {}
                    if resp.status_code == 400:
                        print(f"获取成就schema失败: HTTP 400，通常为appid错误或该游戏无成就，appid={appid}，尝试降级用GetPlayerAchievements")
                        if not api_key or not steamid:
                            print("降级拉取成就详情失败：未传递api_key或steamid参数")
                            return {}
                        # 降级多语言重试
                        for lang2 in lang_list:
                            params = {
                                "key": api_key,
                                "steamid": steamid,
                                "appid": appid,
                                "l": lang2
                            }
                            resp2 = await self._request(client,
                                f"{self.steam_api_base}/ISteamUserStats/GetPlayerAchievements/v1/",
                                params=params,
                            )
                            if resp2 is None:
                                return {}
                            if resp2.status_code == 200:
                                try:
                                    data = resp2.json()
                                    if "playerstats" in data and "achievements" in data["playerstats"]:
                                        for ach in data["playerstats"]["achievements"]:
                                            details[ach["apiname"]] = {
                                                "name": ach.get("name", ach["apiname"]),
                                                "description": ach.get("description", ""),
                                                "icon": None,
                                                "icon_gray": None,
                                                "percent": None
                                            }
                                        # 检查是否有描述
                                        if any(a.get("description") for a in data["playerstats"]["achievements"]):
                                            break
                                except Exception as e:
                                    print(f"降级解析GetPlayerAchievements json失败: {e} resp.text={resp2.text[:200]}")
                            else:
                                print(f"降级GetPlayerAchievements失败: HTTP {resp2.status_code}")
                        return details
                    if resp.status_code != 200:
                        print(f"获取成就schema失败: HTTP {resp.status_code} url={url}")
                        continue
                    try:
                        schema = resp.json()
                    except Exception as e:
                        print(f"解析成就schema json失败: {e} resp.text={resp.text[:200]}")
                        continue
                    achievements = {}
                    if "game" in schema and "availableGameStats" in schema["game"]:
                        for ach in schema["game"]["availableGameStats"].get("achievements", []):
                            def to_icon_url(val):
                                if not val:
                                    return None
                                if val.startswith("http://") or val.startswith("https://"):
                                    return val
                                return f"https://cdn.akamai.steamstatic.com/steamcommunity/public/images/apps/{appid}/{val}.jpg"
                            achievements[ach["name"]] = {
                                "name": ach.get("displayName", ach["name"]),
                                "description": ach.get("description", ""),
                                "icon": to_icon_url(ach.get("icon")),
                                "icon_gray": to_icon_url(ach.get("icongray"))
                            }
                    resp2 = await client.get(url_stats)
                    if resp2.status_code != 200:
                        print(f"获取成就解锁率失败: HTTP {resp2.status_code} url={url_stats}")
                        percents = {}
                    else:
                        try:
                            stats = resp2.json()
                        except Exception as e:
                            print(f"解析成就解锁率json失败: {e} resp.text={resp2.text[:200]}")
                            stats = {}
                        percents = {}
                        if "achievementpercentages" in stats and "achievements" in stats["achievementpercentages"]:
                            for ach in stats["achievementpercentages"]["achievements"]:
                                percents[ach["name"]] = ach.get("percent")
                    for apiname, ach in achievements.items():
                        details[apiname] = {
                            "name": ach["name"],
                            "description": ach["description"],
                            "icon": ach["icon"],
                            "icon_gray": ach["icon_gray"],
                            "percent": percents.get(apiname)
                        }
                    # 检查是否有描述
                    if any(a.get("description") for a in achievements.values()):
                        break
            except Exception as e:
                print(f"获取成就详细信息异常: {type(e).__name__}")
        # 获取成功后写入缓存
        self.details_cache[cache_key] = details
        return details
    
    async def check_new_achievements(self, api_key: str, group_id: str, steamid: str, appid: int, player_name: str, game_name: str) -> Set[str]:
        key = (group_id, steamid, appid)
        current_achievements = await self.get_player_achievements(
            api_key, group_id, steamid, appid, game_name=game_name
        )
        if current_achievements is None:
            return set()
        initial_achievements = self.initial_achievements.get(str(key), set())
        new_achievements = current_achievements - set(initial_achievements)
        self.initial_achievements[str(key)] = list(current_achievements)
        self._save_achievements_cache()
        return new_achievements
    
    def clear_game_achievements(self, group_id: str, steamid: str, appid: str):
        key = (group_id, steamid, appid)
        if str(key) in self.initial_achievements:
            del self.initial_achievements[str(key)]
            self._save_achievements_cache()

    def render_achievement_message(self, achievement_details: dict, new_achievements: set, player_name: str = "") -> str:
        lines = []
        trophy = "🏆"
        for apiname in new_achievements:
            detail = achievement_details.get(apiname)
            if not detail:
                continue
            icon_url = detail.get("icon")
            percent_val = _unlock_percent(detail.get("percent"))
            percent_str = f"{percent_val:.1f}%" if percent_val is not None else "未知"
            name = detail.get("name", apiname)
            desc = detail.get("description", "")
            lines.append(
                f"{trophy}{player_name}解锁了成就\n"
                f"| ![{name}]({icon_url}) | <div align='left'>**{name}**<br>{desc}<br>全球解锁率：{percent_str}</div> |\n"
                f"|:---:|:---|\n"
            )
        return "\n".join(lines)
    
    def _wrap_text(self, text, font, max_width, *, max_lines=3):
        with Image.new("RGB", (1, 1)) as scratch:
            return wrap_lines(ImageDraw.Draw(scratch), text, font, max_width, max_lines=max_lines)

    async def _prefetch_achievement_icons(self, achievement_details: dict, new_achievements, icon_size: int = 64) -> dict:
        connector = aiohttp_connector()
        limit = asyncio.Semaphore(4)
        async with aiohttp.ClientSession(connector=connector, trust_env=True) as session:
            async def fetch_icon(apiname):
                detail = achievement_details.get(apiname) or {}
                icon_url = detail.get("icon")
                gray = detail.get("icon_gray")
                candidates = []
                if icon_url:
                    candidates.extend((icon_url, icon_url.replace("steamcdn-a.akamaihd.net", "cdn.akamai.steamstatic.com")))
                if gray:
                    candidates.append(gray)
                async with limit:
                    for candidate in dict.fromkeys(candidates):
                        try:
                            async with session.get(candidate, proxy=self.proxy, timeout=aiohttp.ClientTimeout(total=10)) as response:
                                if response.status != 200:
                                    continue
                                body = bytearray()
                                async for chunk in response.content.iter_chunked(65536):
                                    if len(body) + len(chunk) > MAX_SOURCE_BYTES:
                                        break
                                    body.extend(chunk)
                                else:
                                    icon = await run_render(_prepare_icon, body, icon_size)
                                    if icon is not None:
                                        return apiname, icon
                        except RenderBusyError:
                            raise
                        except Exception:
                            continue
                return apiname, None

            results = await asyncio.gather(*(fetch_icon(apiname) for apiname in new_achievements), return_exceptions=True)
            for result in results:
                if isinstance(result, RenderBusyError):
                    raise result
            return dict(result for result in results if not isinstance(result, BaseException))

    def _render_achievement_glass(
        self,
        achievement_details: dict,
        new_achievements: set,
        player_name: str = "",
        unlocked_achievements: int = 0,
        total_achievements: int = 0,
        progress_percent: int | None = None,
        icon_images=None,
        omitted=0,
        font_path=None,
        version: str = None,
    ) -> bytes:
        import datetime

        width = 468
        pad_x = 18
        pad_top = 18
        card_gap = 12
        icon_size = 64
        inner_w = width - pad_x * 2

        font_game = load_glass_font(14, weight="regular", font_path=font_path)
        font_name = load_glass_font(16, weight="bold", font_path=font_path)
        font_desc = load_glass_font(13, weight="regular", font_path=font_path)
        font_pct = load_glass_font(12, weight="medium", font_path=font_path)
        font_pill = load_glass_font(11, weight="regular", font_path=font_path)

        game_name = next(
            (
                d.get("game_name") or d.get("game")
                for d in achievement_details.values()
                if isinstance(d, dict) and (d.get("game_name") or d.get("game"))
            ),
            "",
        ) or "未知游戏"
        now_str = datetime.datetime.now().strftime("%m-%d %H:%M")

        measure = ImageDraw.Draw(Image.new("RGB", (4, 4)))
        text_left_offset = 16 + icon_size + 14
        max_text_w = inner_w - text_left_offset - 16

        ach_list = list(new_achievements)
        prepared_cards = []
        for apiname in ach_list:
            detail = achievement_details.get(apiname)
            if not detail:
                prepared_cards.append(None)
                continue
            name = str(detail.get("name") or apiname)
            desc = str(detail.get("description") or "")
            pct_val = _unlock_percent(detail.get("percent"))
            pct_str = f"{pct_val:.1f}%" if pct_val is not None else "未知"
            is_rare = pct_val is not None and pct_val < 10.0

            name_lines = wrap_lines(measure, name, font_name, max_text_w, max_lines=2)
            desc_lines = wrap_lines(measure, desc, font_desc, max_text_w, max_lines=3) if desc else []
            text_h = len(name_lines) * 21 + (len(desc_lines) * 18 + 4 if desc_lines else 0) + 28
            card_h = max(icon_size + 28, text_h + 22)
            prepared_cards.append((apiname, name_lines, desc_lines, pct_str, pct_val, is_rare, card_h))

        header_panel_h = 100
        cards_total_h = sum((item[6] if item else 84) for item in prepared_cards)
        if prepared_cards:
            cards_total_h += card_gap * (len(prepared_cards) - 1)
        total_height = pad_top + header_panel_h + 14 + cards_total_h + (44 if omitted else 24)

        has_any_rare = any(item and item[5] for item in prepared_cards)
        canvas = render_aurora_canvas(
            width,
            total_height,
            accent_primary=(156, 162, 76) if has_any_rare else (58, 164, 226),
            accent_secondary=(48, 152, 144),
        )
        blurred_bg = prepare_blurred_backdrop(canvas, blur_radius=20)

        # 1. 顶部总览毛玻璃面板
        hx0, hy0 = pad_x, pad_top
        hx1, hy1 = width - pad_x, pad_top + header_panel_h
        draw_glass_panel(
            canvas,
            (hx0, hy0, hx1, hy1),
            radius=16,
            tint=(212, 238, 255, 20),
            sheen_top_alpha=34,
            preblurred_bg=blurred_bg,
        )
        draw = ImageDraw.Draw(canvas)
        time_pw = text_width(draw, now_str, font_pill) + 18
        draw_glass_pill(
            canvas,
            (hx1 - time_pw - 14, hy0 + 14),
            now_str,
            font_pill,
            text_color=PILL_DARK_TEXT,
            fill=PILL_DARK_FILL,
            outline=PILL_DARK_OUTLINE,
            pad_x=9,
            pad_y=3,
        )

        title_raw = f"{str(player_name or '玩家')[:256]} 解锁新成就"
        fitted_title, font_title = fit_single_line(
            draw,
            title_raw,
            max(140, inner_w - time_pw - 42),
            sizes=(20, 18, 16),
            weight="bold",
            font_path=font_path,
        )
        draw.text((hx0 + 16, hy0 + 14), fitted_title, font=font_title, fill=TEXT_PRIMARY)

        fitted_game, _ = fit_single_line(
            draw, game_name, inner_w - 32, sizes=(14,), weight="regular", font_path=font_path
        )
        draw.text((hx0 + 16, hy0 + 44), fitted_game, font=font_game, fill=TEXT_SUBTLE)

        prog_text = (f"全成就进度 {unlocked_achievements}/{total_achievements} ({progress_percent}%)"
                     if progress_percent is not None else "全成就进度 未知")
        prog_tw = text_width(draw, prog_text, font_pct)
        bar_x0 = hx0 + 16
        bar_y0 = hy0 + 73
        bar_x1 = max(bar_x0 + 60, hx1 - prog_tw - 26)
        draw_glass_progress(
            canvas,
            (bar_x0, bar_y0, bar_x1, bar_y0 + 10),
            progress_percent / 100.0 if progress_percent is not None else None,
            fill_color=COLOR_ONLINE,
        )
        draw.text((hx1 - prog_tw - 16, bar_y0 - 3), prog_text, font=font_pct, fill=(*COLOR_ONLINE, 245))

        # 2. 并发拉取图标 + 逐条毛玻璃成就子卡片
        icon_images = icon_images or {}
        cy = hy1 + 14
        for item in prepared_cards:
            if item is None:
                cy += 84 + card_gap
                continue
            apiname, name_lines, desc_lines, pct_str, pct_val, is_rare, card_h = item
            cx0, cy0, cx1, cy1 = pad_x, int(cy), width - pad_x, int(cy + card_h)
            draw_glass_panel(
                canvas,
                (cx0, cy0, cx1, cy1),
                radius=14,
                tint=(255, 236, 190, 22) if is_rare else (212, 238, 255, 18),
                sheen_top_alpha=30 if is_rare else 26,
                border_highlight=(255, 228, 132, 205) if is_rare else (255, 255, 255, 106),
                border_muted=(212, 172, 76, 75) if is_rare else (215, 238, 255, 28),
                border_width=1.6 if is_rare else 1.15,
                shadow=True,
                preblurred_bg=blurred_bg,
            )

            icon_img = icon_images.get(apiname)
            ix = cx0 + 16
            iy = cy0 + (card_h - icon_size) // 2
            paste_glowing_avatar(
                canvas,
                icon_img,
                (ix, iy),
                icon_size,
                circle=False,
                radius=12,
                halo_color=(255, 206, 78, 175) if is_rare else (102, 196, 255, 95),
                halo_blur=8 if is_rare else 5,
                rim_color=(255, 232, 156, 230) if is_rare else (206, 236, 255, 165),
            )

            tx = cx0 + text_left_offset
            ty = cy0 + 12
            name_color = (*COLOR_GOLD, 255) if is_rare else TEXT_PRIMARY
            for line in name_lines:
                draw.text((tx, ty), line, font=font_name, fill=name_color)
                ty += 21
            if desc_lines:
                ty += 2
                for line in desc_lines:
                    draw.text((tx, ty), line, font=font_desc, fill=TEXT_BODY)
                    ty += 18

            py = cy1 - 24
            accent_col = COLOR_GOLD if is_rare else COLOR_ONLINE
            label_str = "全球解锁率 "
            lw = text_width(draw, label_str, font_pct)
            pct_Slot_w = max(text_width(draw, "100.0%", font_pct), text_width(draw, pct_str, font_pct))
            vw = text_width(draw, pct_str, font_pct)
            draw.text((tx, py), label_str, font=font_pct, fill=(*accent_col, 240))
            bx0 = tx + lw + 6
            bx1 = max(bx0 + 36, cx1 - 16 - pct_Slot_w - 10)
            draw_glass_progress(
                canvas,
                (bx0, py + 4, bx1, py + 12),
                pct_val / 100.0 if pct_val is not None else None,
                fill_color=accent_col,
            )
            draw.text((cx1 - 16 - vw, py), pct_str, font=font_pct, fill=(*accent_col, 248))
            cy += card_h + card_gap

        if omitted:
            draw.text((pad_x, total_height - 30), f"其余 {omitted} 项未显示", font=font_pct, fill=TEXT_SUBTLE)
        draw_version_watermark(canvas, version, right_pad=8, bottom_pad=4)
        return encode_png(canvas.convert("RGB"))

    async def render_achievement_image(self, achievement_details: dict, new_achievements: set, player_name: str = "", steamid: str = None, appid: int = None, unlocked_set: set = None, font_path=None, group_id: str = "", style: str = "classic", version: str = None) -> bytes:
        if unlocked_set is None and steamid is not None and appid is not None:
            unlocked_set = await self.get_player_achievements(
                os.environ.get('STEAM_API_KEY', ''), group_id, steamid, appid
            )
        total = len(achievement_details)
        unlocked = min(len(unlocked_set), total) if unlocked_set is not None else None
        progress_percent = unlocked * 100 // total if unlocked is not None and total else None
        entries = list(islice(new_achievements, MAX_ACHIEVEMENT_CARDS))
        omitted = max(0, len(new_achievements) - len(entries))
        icons = await self._prefetch_achievement_icons(achievement_details, entries) if entries else {}
        render = self._render_achievement_glass if normalize_render_style(style, default="classic") == STYLE_GLASS else self._render_achievement_classic
        return await run_render(render, achievement_details, entries, player_name=player_name,
                                unlocked_achievements=unlocked, total_achievements=total,
                                progress_percent=progress_percent, font_path=font_path,
                                version=version, icon_images=icons, omitted=omitted)

    def _render_achievement_classic(self, achievement_details, new_achievements, *, player_name,
                                    unlocked_achievements, total_achievements, progress_percent,
                                    font_path, version, icon_images, omitted):
        # 风格化：圆角卡片、icon透明、自动换行、无表情符号、官方风格进度条
        width = 420
        padding_v = 18
        padding_h = 18
        card_gap = 14
        card_radius = 9  # 圆角减半
        card_inner_bg = (38, 44, 56, 220)
        card_base_bg = (35, 38, 46, 255)
        progress_color = (49, 52, 62, 255)
        icon_size = 64
        icon_margin_right = 16
        text_margin_top = 10
        max_text_width = width - padding_h * 2 - icon_size - icon_margin_right - 18

        extra = (font_path,) if font_path else ()
        font_title = load_truetype("NotoSansHans-Medium.otf", 20, fallbacks=extra)
        font_game = load_truetype("NotoSansHans-Regular.otf", 15, fallbacks=extra)
        font_name = load_truetype("NotoSansHans-Medium.otf", 16, fallbacks=extra)
        font_desc = load_truetype("NotoSansHans-Regular.otf", 13, fallbacks=extra)
        font_percent = load_truetype("NotoSansHans-Regular.otf", 12, fallbacks=extra)
        font_game_small = load_truetype("NotoSansHans-Regular.otf", 12, fallbacks=extra)
        font_time = load_truetype("NotoSansHans-Regular.otf", 10, fallbacks=extra)

        # 标题与游戏名
        title_text = f"{str(player_name or '玩家')[:256]} 解锁新成就"
        game_name = ""
        for detail in achievement_details.values():
            if detail and detail.get("name"):
                game_name = detail.get("game_name", "") or detail.get("game", "") or ""
                break
        if not game_name:
            game_name = next((d.get("game_name") for d in achievement_details.values() if d and d.get("game_name")), "")
        if not game_name:
            game_name = "未知游戏"

        # 获取当前时间字符串
        import datetime
        now_str = datetime.datetime.now().strftime("%m-%d %H:%M")

        # 预留高度：标题+游戏名+全成就进度条
        dummy_img = Image.new("RGB", (10, 10))
        dummy_draw = ImageDraw.Draw(dummy_img)
        time_w = text_width(dummy_draw, now_str, font_time)
        title_text = truncate_line(dummy_draw, title_text, font_title, width - padding_h * 2 - time_w - 12)
        title_bbox = dummy_draw.textbbox((0, 0), title_text, font=font_title)
        title_h = title_bbox[3] - title_bbox[1]
        game_name = truncate_line(dummy_draw, game_name, font_game_small, width - padding_h * 2)
        game_bbox = dummy_draw.textbbox((0, 0), game_name, font=font_game_small)
        game_h = game_bbox[3] - game_bbox[1]
        progress_bar_h = 12
        progress_bar_margin = 8
        # 增加玩家名和游戏名之间的间距
        title_game_gap = 8
        header_h = title_h + title_game_gap + game_h + progress_bar_h + progress_bar_margin * 3

        # 预处理每个成就卡片的文本和高度
        card_heights = []
        card_texts = []
        percents = []
        for apiname in new_achievements:
            detail = achievement_details.get(apiname)
            if not detail:
                # 占位，防止后续索引错位
                card_heights.append(80)
                card_texts.append(([''], [''], '未知'))
                percents.append(0)
                continue
            name = detail.get("name", apiname)
            desc = detail.get("description", "")
            percent_num = _unlock_percent(detail.get("percent"))
            percent_str = f"{percent_num:.1f}%" if percent_num is not None else "未知"
            name_lines = self._wrap_text(name, font_name, max_text_width, max_lines=2)
            desc_lines = self._wrap_text(desc, font_desc, max_text_width)
            # 估算卡片高度
            card_h = max(icon_size + 24, len(name_lines)*22 + len(desc_lines)*18 + 60)
            card_heights.append(card_h)
            card_texts.append((name_lines, desc_lines, percent_str))
            percents.append(percent_num)
        total_height = int(padding_v + header_h + padding_v + sum(card_heights) + card_gap * (len(card_heights) - 1) + padding_v + (20 if omitted else 0))

        img = Image.new('RGBA', require_target_size((width, total_height)), (20, 26, 33, 255))
        draw = ImageDraw.Draw(img)

        # 标题区域
        # 玩家名解锁新成就（大字）
        draw.text((padding_h, padding_v), title_text, fill=(255, 255, 255), font=font_title)
        # 游戏名（更小更淡，换行在下方，增加间距）
        draw.text((padding_h, padding_v + title_h + title_game_gap), game_name, fill=(160, 160, 160), font=font_game_small)
        # 当前时间（右上角，更小更淡）
        draw.text((width - padding_h - time_w, padding_v), now_str, fill=(168, 168, 168), font=font_time)

        # 全成就进度条
        bar_x = padding_h
        bar_y = padding_v + title_h + title_game_gap + game_h + progress_bar_margin
        bar_w = width - padding_h * 2
        bar_h = progress_bar_h
        bar_radius = bar_h // 2
        # 底色
        draw.rounded_rectangle((bar_x, bar_y, bar_x + bar_w, bar_y + bar_h), radius=bar_radius, fill=(60, 62, 70, 180))
        # 高亮色
        progress_fill = (26, 159, 255, 255)
        fill_w = int(bar_w * (progress_percent or 0) / 100)
        if fill_w > 0:
            draw.rounded_rectangle((bar_x, bar_y, bar_x + fill_w, bar_y + bar_h), radius=bar_radius, fill=progress_fill)
        # 文字
        progress_text = (f"{unlocked_achievements}/{total_achievements} ({progress_percent}%)"
                         if progress_percent is not None else "进度未知")
        progress_text_bbox = draw.textbbox((0, 0), progress_text, font=font_percent)
        progress_text_w = progress_text_bbox[2] - progress_text_bbox[0]
        draw.text((bar_x + bar_w - progress_text_w - 6, bar_y - 2), progress_text, fill=(142, 207, 255), font=font_percent)

        y = padding_v + header_h + padding_v

        idx = 0
        for apiname in new_achievements:
            detail = achievement_details.get(apiname)
            if not detail:
                y += card_heights[idx] + card_gap
                idx += 1
                continue
            name_lines, desc_lines, percent_str = card_texts[idx]
            percent_num = percents[idx]
            is_rare = percent_num is not None and percent_num < 10
            card_h = card_heights[idx]
            card_x0 = padding_h
            card_x1 = width - padding_h
            card_y0 = int(y)
            card_y1 = int(y + card_h)
            card_w = card_x1 - card_x0
            card_hh = card_y1 - card_y0

            card_bg = Image.new("RGBA", (card_w, card_hh), card_base_bg)

            card = Image.new("RGBA", (card_w, card_hh), (0, 0, 0, 0))
            mask = Image.new("L", (card_w, card_hh), 0)
            mask_draw = ImageDraw.Draw(mask)
            mask_draw.rounded_rectangle((0, 0, card_w, card_hh), radius=card_radius, fill=255)
            card.paste(card_bg, (0, 0), mask)

            # 如果全球解锁率低于10%，添加淡金色描边
            if is_rare:
                border_draw = ImageDraw.Draw(card)
                gold_color = (255, 215, 128, 255)  # 淡金色
                border_width = 3
                border_rect = (border_width//2, border_width//2, card_w - border_width//2 - 1, card_hh - border_width//2 - 1)
                border_draw.rounded_rectangle(border_rect, radius=card_radius, outline=gold_color, width=border_width)

            # 进度条（卡片底部，横向，圆角）
            bar_margin_x = 18
            bar_margin_y = 12
            bar_height = 8
            bar_radius2 = bar_height // 2
            bar_x0 = bar_margin_x
            bar_x1 = card_w - bar_margin_x
            bar_y1 = card_hh - bar_margin_y
            bar_y0 = bar_y1 - bar_height
            card_draw = ImageDraw.Draw(card)
            card_draw.rounded_rectangle((bar_x0, bar_y0, bar_x1, bar_y1), radius=bar_radius2, fill=(60, 62, 70, 180))
            if percent_num is not None and percent_num > 0:
                fill_w = int((bar_x1 - bar_x0) * percent_num / 100)
                if fill_w > 0:
                    card_draw.rounded_rectangle((bar_x0, bar_y0, bar_x0 + fill_w, bar_y1), radius=bar_radius2, fill=(26, 159, 255, 255))

            # 半透明前景
            card_fg = Image.new("RGBA", (card_w, card_hh), card_inner_bg)
            card.paste(card_fg, (0, 0), mask)

            img.alpha_composite(card, (card_x0, card_y0))

            # 使用前面并发预取的图标，绘制阶段不再等待网络请求。
            icon_img = icon_images.get(apiname) or _prepare_icon(load_default_avatar(), icon_size)
            icon_x = card_x0 + 12
            icon_y = card_y0 + (card_h - icon_size) // 2
            if icon_img:
                if is_rare:
                    # 更小更集中的金色发光，不遮挡图标
                    glow_size = 10  # 范围更小
                    canvas_size = icon_size + 2 * glow_size
                    icon_canvas = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
                    glow = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
                    glow_draw = ImageDraw.Draw(glow)
                    for r in range(canvas_size//2, icon_size//2, -1):
                        alpha = int(120 * (canvas_size//2 - r) / glow_size)
                        color = (255, 220, 60, max(0, alpha))
                        glow_draw.ellipse([
                            canvas_size//2 - r, canvas_size//2 - r,
                            canvas_size//2 + r, canvas_size//2 + r
                        ], outline=None, fill=color)
                    icon_canvas = Image.alpha_composite(icon_canvas, glow)
                    # 图标始终在最上层
                    icon_canvas.paste(icon_img, (glow_size, glow_size), icon_img)
                    img.alpha_composite(icon_canvas, (icon_x - glow_size, icon_y - glow_size))
                else:
                    img.alpha_composite(icon_img, (icon_x, icon_y))

            # 右侧文本
            text_x = icon_x + icon_size + icon_margin_right
            text_y = card_y0 + text_margin_top
            for i, line in enumerate(name_lines):
                draw.text((text_x, text_y + i * 22), line, fill=(255, 255, 255), font=font_name)
            desc_y = text_y + len(name_lines) * 22 + 2
            for i, line in enumerate(desc_lines):
                draw.text((text_x, desc_y + i * 18), line, fill=(187, 187, 187), font=font_desc)
            percent_y = desc_y + len(desc_lines) * 18 + 6

            # 进度条行
            percent_label = "全球解锁率："
            percent_label_font = font_percent
            percent_value_str = percent_str
            percent_value_font = font_percent
            percent_label_bbox = draw.textbbox((0, 0), percent_label, font=percent_label_font)
            label_w = percent_label_bbox[2] - percent_label_bbox[0]
            bar_x = text_x + label_w + 4
            bar_y = percent_y + 4
            bar_height = 10
            bar_length = card_x1 - bar_x - 48
            bar_radius3 = bar_height // 2
            # 发光效果：全球解锁率<10%时，label和value发光
            if is_rare:
                # 绘制发光背景
                glow_color = (255, 220, 60, 120)
                glow_radius = 16
                # label发光
                for r in range(glow_radius, 0, -4):
                    draw.text((text_x, percent_y), percent_label, fill=(255, 220, 60, int(60 * r / glow_radius)), font=percent_label_font)
                # value发光
                percent_value_bbox = draw.textbbox((0, 0), percent_value_str, font=percent_value_font)
                value_w = percent_value_bbox[2] - percent_value_bbox[0]
                value_x = bar_x + bar_length + 8
                value_y = percent_y
                for r in range(glow_radius, 0, -4):
                    draw.text((value_x, value_y), percent_value_str, fill=(255, 220, 60, int(60 * r / glow_radius)), font=percent_value_font)
            # 正常文字
            draw.text((text_x, percent_y), percent_label, fill=(255, 220, 60) if is_rare else (142, 207, 255), font=percent_label_font)
            draw.rounded_rectangle(
                (bar_x, bar_y, bar_x + bar_length, bar_y + bar_height),
                radius=bar_radius3,
                fill=(60, 62, 70, 180)
            )
            if percent_num is not None and percent_num > 0:
                fill_w = int(bar_length * percent_num / 100)
                if fill_w > 0:
                    draw.rounded_rectangle(
                        (bar_x, bar_y, bar_x + fill_w, bar_y + bar_height),
                        radius=bar_radius3,
                        fill=(26, 159, 255, 255)
                    )
            percent_value_bbox = draw.textbbox((0, 0), percent_value_str, font=percent_value_font)
            value_w = percent_value_bbox[2] - percent_value_bbox[0]
            value_x = bar_x + bar_length + 8
            value_y = percent_y
            draw.text((value_x, value_y), percent_value_str, fill=(255, 220, 60) if is_rare else (142, 207, 255), font=percent_value_font)

            y += card_h + card_gap
            idx += 1

        if omitted:
            draw.text((padding_h, total_height - 24), f"其余 {omitted} 项未显示", font=font_percent, fill=(168, 168, 168))
        return encode_png(img.convert("RGB"))
