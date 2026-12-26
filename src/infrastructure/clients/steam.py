import asyncio
import json
import math
import os
import random
from email.utils import parsedate_to_datetime
import time

import httpx

from ...domain.monitoring.presence import normalize_personastate
from ...infrastructure.clients.errors import ProviderError
from ...infrastructure.clients.status_keys import available_index, status_keys, take_index, unavailable_reason
from ...shared.logging import format_exception, logger
from ...shared.network import httpx_client_kwargs
from ...shared.utils.price import steam_store_price_fields, store_region_candidates

# 成人内容/年龄墙：无 Cookie 时 appdetails 常返回 success=false。
STEAM_STORE_COOKIES = {
    "birthtime": "0",
    "lastagecheckage": "1-0-1970",
    "mature_content": "1",
    "wants_mature_content": "1",
}
STEAM_STORE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
}

# Steam EUserReviewScore（GetAppReviews 的 review_score 字段）
REVIEW_SCORE_LABELS = {
    1: "差评如潮",
    2: "特别差评",
    3: "差评",
    4: "多半差评",
    5: "褒贬不一",
    6: "多半好评",
    7: "好评",
    8: "特别好评",
    9: "好评如潮",
}
# review_score 缺失时的英文档位兜底
REVIEW_SCORE_DESC_LABELS = {
    "overwhelmingly negative": "差评如潮",
    "very negative": "特别差评",
    "negative": "差评",
    "mostly negative": "多半差评",
    "mixed": "褒贬不一",
    "mostly positive": "多半好评",
    "positive": "好评",
    "very positive": "特别好评",
    "overwhelmingly positive": "好评如潮",
}


def _review_label_from_percent(percent):
    """好评率兜底分档：仅在 review_score 与 review_score_desc 都缺失时使用。"""
    if percent >= 95:
        return "好评如潮"
    if percent >= 80:
        return "特别好评"
    if percent >= 70:
        return "多半好评"
    if percent >= 40:
        return "褒贬不一"
    if percent >= 20:
        return "多半差评"
    return "差评"


def steam_store_client_kwargs(proxy=None):
    """商店接口共用代理、年龄墙 Cookie 与浏览器头。"""
    return {
        "cookies": STEAM_STORE_COOKIES,
        "headers": STEAM_STORE_HEADERS,
        **httpx_client_kwargs(proxy),
    }


async def _get_steam_store_client(owner):
    """返回当前实例的 Store client；未初始化或跨 loop 时使用临时 client。"""
    client = getattr(owner, "_steam_store_http_client", None)
    if client is not None:
        try:
            if getattr(owner, "_steam_store_http_client_loop", None) is asyncio.get_running_loop():
                return client, False
        except RuntimeError:
            pass
    return httpx.AsyncClient(
        timeout=15,
        **steam_store_client_kwargs(getattr(owner, "proxy", None)),
    ), True


async def initialize_steam_store_client(owner):
    """在当前事件循环创建 Steam Store 连接池。"""
    loop = asyncio.get_running_loop()
    current = getattr(owner, "_steam_store_http_client", None)
    if current is not None and getattr(owner, "_steam_store_http_client_loop", None) is loop:
        return current
    await close_steam_store_client(owner)
    owner._steam_store_http_client = httpx.AsyncClient(
        timeout=15,
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        **steam_store_client_kwargs(owner.proxy),
    )
    owner._steam_store_http_client_loop = loop
    return owner._steam_store_http_client


async def close_steam_store_client(owner):
    """关闭当前实例的 Steam Store 连接池。"""
    client = getattr(owner, "_steam_store_http_client", None)
    owner._steam_store_http_client = None
    owner._steam_store_http_client_loop = None
    if client is not None:
        await client.aclose()


class SteamClientError(RuntimeError):
    """Steam 客户端调用失败。"""


class OwnedGamesRateLimited(SteamClientError):
    """游戏库接口被 Steam 限流（HTTP 429），调用方应统一退避后重试。"""


class OwnedGamesInvisible(SteamClientError):
    """玩家「游戏详情」隐私不可见，本轮不更新基线、不播报。"""


def continue_store_region_fallback(error: ProviderError) -> bool:
    """锁区、无商品和可重试的网络失败继续换区；协议或鉴权错误不再消耗预算。"""
    return error.code in {"REGION_LOCKED", "NOT_FOUND", "TIMEOUT", "UPSTREAM_ERROR"}


def _region_attempt_timeout(deadline):
    """单次回退不能用满客户端默认超时，否则五个区会吃光查询预算。"""
    if deadline is None:
        return None
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise TimeoutError("Steam 商店区域回退预算已用尽")
    return remaining


def classify_steam_store_error(exc) -> ProviderError:
    """把 Steam 商店请求异常分成可诊断状态，不包含锁区或无商品。"""
    if isinstance(exc, ProviderError):
        return exc
    if isinstance(exc, httpx.TimeoutException):
        return ProviderError("TIMEOUT", "Steam 商店请求超时", retryable=True)
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == 429:
            return ProviderError("RATE_LIMITED", "Steam 商店请求受限", status_code=status, retryable=True)
        if status in (401, 403):
            return ProviderError("AUTH_ERROR", "Steam 商店拒绝访问", status_code=status)
        if status == 404:
            return ProviderError("NOT_FOUND", "Steam 商店未找到商品", status_code=status)
        return ProviderError(
            "UPSTREAM_ERROR",
            "Steam 商店上游失败",
            status_code=status,
            retryable=status >= 500,
        )
    if isinstance(exc, (json.JSONDecodeError, ValueError)):
        return ProviderError("INVALID_RESPONSE", "Steam 商店响应无法解析")
    if isinstance(exc, httpx.RequestError):
        return ProviderError("UPSTREAM_ERROR", "Steam 商店网络失败", retryable=True)
    return ProviderError("UPSTREAM_ERROR", "Steam 商店请求失败", retryable=True)


def _status_backoff(response, delay):
    if _status_limited(response):
        value = getattr(response, "headers", {}).get("Retry-After")
        if isinstance(value, str):
            try:
                seconds = float(value)
            except ValueError:
                try:
                    seconds = parsedate_to_datetime(value).timestamp() - time.time()
                except (ValueError, TypeError, OverflowError, OSError):
                    seconds = None
            if seconds is not None and math.isfinite(seconds):
                # 只设置单 Key 的恢复时间，不阻塞整个轮询；尊重较长的 Retry-After。
                return max(0, seconds)
    return random.uniform(0.5, 1.5) * delay


def _status_url(owner, ids, probe=None):
    if probe is None:
        index = take_index(owner)
        if index is None:
            return None
    else:
        index, revision = probe
        if revision != owner._status_key_revision or status_keys(owner)[index] is not owner._status_probe:
            return None
    pool = owner.steam_api_keys
    url = (f"{owner.STEAM_API_BASE}/ISteamUser/GetPlayerSummaries/v2/"
           f"?key={pool[index]}&steamids={ids}")
    return status_keys(owner)[index], url


def _status_limited(response):
    return (getattr(response, "status_code", None) in (420, 429)
            or getattr(response, "headers", {}).get("x-eresult") == "84")


async def pooled_get(owner, client, url, params, kind):
    """One auxiliary request; the caller retains its existing retry budget and privacy semantics."""
    if owner is None:
        return await client.get(url, params=params)
    index = take_index(owner)
    if index is None:
        return None
    state = status_keys(owner)[index]
    state.auxiliary_busy += 1
    state.auxiliary[kind] = state.auxiliary.get(kind, 0) + 1
    try:
        response = await client.get(url, params={**params, "key": owner.steam_api_keys[index]})
        if _status_limited(response):
            state.auxiliary_error = "rate_limited"
            state.auxiliary_limits += 1
            state.cool(max(1, _status_backoff(response, 60)))
        elif response.status_code == 403 or (response.status_code == 401 and kind != "achievement"):
            state.auxiliary_error = "auth"
            state.cool(300)
        elif response.status_code >= 500:
            state.auxiliary_error = "http"
        elif response.status_code == 200 and not state.cooldown_until:
            state.auxiliary_error = ""
        return response
    except httpx.RequestError:
        state.auxiliary_error = "network"
        raise
    finally:
        state.auxiliary_busy -= 1


def _status_response(response):
    if _status_limited(response):
        return "rate_limited", None
    if response.status_code in (401, 403):
        return "auth", None
    if response.status_code != 200:
        return "http", None
    payload = response.json().get("response")
    players = payload.get("players") if isinstance(payload, dict) else None
    if not isinstance(players, list) or not all(isinstance(p, dict) for p in players):
        return "invalid_response", None
    return "", players


def _player_status(player):
    """Build one monitoring snapshot from a Steam player summary.

    PR74 的字段集合 + main 的 personastate 规范化：只有 0–6 的整数才写入，
    缺失或非法值保持“未知”，不能被显示默认值误判为离线。
    """
    status = {
        "name": player.get("personaname"),
        "gameid": player.get("gameid"),
        "lastlogoff": player.get("lastlogoff"),
        "gameextrainfo": player.get("gameextrainfo"),
        "avatarfull": player.get("avatarfull"),
        "avatar": player.get("avatar"),
    }
    state = normalize_personastate(player.get("personastate"))
    # Do not write a display default back to the monitoring state.
    if state is not None:
        status["personastate"] = state
    return status


# main 的旧名称保留为别名：PR74 把构造逻辑改名为 _player_status，调用方无需感知。
_map_player_status = _player_status


class StatusBatch(dict):
    """保持 SID → 状态的字典接口。失败分类仅随本次调用返回，不进入玩家数据。"""

    def __init__(self):
        super().__init__()
        self.failure_reasons = set()


class SteamClientMixin:
    def _remember_store_error(self, error: ProviderError):
        self.last_store_error = error
        return error

    def _clear_store_error(self):
        self.last_store_error = None

    async def fetch_player_summary(self, steam_id):
        """获取 Steam 玩家原始摘要，由应用层负责字段本地化与展示。"""
        if not self.API_KEY:
            raise SteamClientError("未配置 Steam API Key")
        players = await self._fetch_status_players(steam_id, 1)
        if players is None:
            raise SteamClientError("Steam API 请求失败，请查看 Key 状态与冷却时间")
        return players[0] if players else None

    async def _fetch_status_players(self, ids, attempts, *, probe=None, failure_reasons=None):
        """单查和每个批次共用同一尝试上限，换 Key 不补发额外请求。"""
        reason = None
        for attempt in range(attempts):
            if probe is None and available_index(self) is None:
                break
            state = resp = None
            try:
                async with httpx.AsyncClient(timeout=15, **httpx_client_kwargs(self.proxy)) as client:
                    # 进入异步上下文期间可能已重载配置或触发冷却，发送前再取一次。
                    selected = _status_url(self, ids, probe)
                    if selected is None:
                        break
                    state, url = selected
                    failures_at_start = state.failures
                    state.requests += 1
                    from time import perf_counter
                    started = perf_counter()
                    try:
                        resp = await client.get(url)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        state.elapsed_ms += (perf_counter() - started) * 1000
                        raise
                    state.elapsed_ms += (perf_counter() - started) * 1000
                reason, players = _status_response(resp)
                if not reason:
                    state.succeed(failures_at_start)
                    return players
            except asyncio.CancelledError:
                if state is not None:
                    state.cancelled += 1
                raise
            except Exception:
                # URL、响应正文和底层异常可能含凭据，只记录固定错误分类。
                reason = "invalid_response" if resp is not None else "network"

            delay = 2 ** min(attempt, 6)
            if state is not None:
                cooldown = 0
                if reason == "rate_limited":
                    cooldown = max(1, _status_backoff(resp, 2 ** min(state.streak + 1, 8)))
                elif reason == "auth":
                    cooldown = 300
                elif state.streak >= 2:
                    cooldown = _status_backoff(None, 2 ** min(state.streak, 6))
                state.fail(reason, cooldown)
            logger.warning("Steam 状态查询失败 (%s, 尝试 %s/%s)", reason, attempt + 1, attempts)
            if attempt + 1 < attempts and available_index(self) is not None:
                # Retry-After 约束失败的 Key，其他 Key 仍执行有抖动的指数退避。
                await asyncio.sleep(_status_backoff(None, delay))
        # 重试后成功的分片不会走到这里，避免把已恢复的瞬时错误记为轮询失败。
        if failure_reasons is not None and reason:
            failure_reasons.add(reason)
        return None

    async def fetch_player_status(self, steam_id, retry=None):
        """单查与批查共享轮换、冷却和统计。"""
        players = await self._fetch_status_players(steam_id, self.RETRY_TIMES if retry is None else retry)
        return _player_status(players[0]) if players else None

    async def fetch_player_statuses_batch(self, steam_ids, retry=None):
        """每批最多 100 个 ID。缺失或失败的玩家不串行补查。"""
        result = StatusBatch()
        if not steam_ids:
            return result
        if not self.API_KEY:
            result.failure_reasons.add("no_key")
            return result
        attempts = self.RETRY_TIMES if retry is None else retry
        if attempts <= 0:
            result.failure_reasons.add("disabled")
            return result
        for start in range(0, len(steam_ids), 100):
            batch = steam_ids[start:start + 100]
            players = await self._fetch_status_players(
                ",".join(batch), attempts, failure_reasons=result.failure_reasons,
            )
            if players is None:
                if available_index(self) is None:
                    result.failure_reasons.add(unavailable_reason(self))
                    break
                continue
            for player in players:
                sid = player.get("steamid")
                if sid and sid in batch:
                    result[sid] = _player_status(player)
            missing_count = sum(sid not in result for sid in batch)
            if missing_count:
                result.failure_reasons.add("missing_players")
                logger.warning("[批量查询] 响应中缺少 %s 名玩家（可能无效或受隐私设置限制）", missing_count)
        return result

    async def fetch_owned_games(self, steam_id, include_appinfo=False, include_played_free_games=True, retry=None):
        '''读取玩家可见的完整游戏库（IPlayerService/GetOwnedGames/v1，无分页）。

        - 返回 list[dict]：每项至少含 appid；include_appinfo=True 时附带 name 等字段；
        - 空库返回 []；「游戏详情」私密时抛 OwnedGamesInvisible（不得当作空库处理）；
        - HTTP 429 抛 OwnedGamesRateLimited，由调用方统一退避；
        - 其余网络/协议失败按 RETRY_TIMES 指数退避重试，最终抛 SteamClientError。
        安全：API Key 经 params 传递，异常文案与日志均不包含完整 URL 或请求参数，
        避免 Key 进入日志（与 fork 的安全注释思路一致，不沿用拼 URL 的旧写法）。
        '''
        if not self.API_KEY:
            raise SteamClientError("未配置 Steam API Key")
        sid = str(steam_id or "").strip()
        if not sid.isdigit():
            raise SteamClientError("SteamID 格式无效")
        url = f"{self.STEAM_API_BASE}/IPlayerService/GetOwnedGames/v1/"
        params = {
            "steamid": sid,
            "include_appinfo": 1 if include_appinfo else 0,
            "include_played_free_games": 1 if include_played_free_games else 0,
        }
        attempts = retry if retry is not None else self.RETRY_TIMES
        delay = 1
        last_error = None
        for attempt in range(attempts):
            try:
                async with httpx.AsyncClient(timeout=20, **httpx_client_kwargs(self.proxy)) as client:
                    resp = await pooled_get(self, client, url, params, "owned")
                    if resp is None:
                        raise OwnedGamesRateLimited("暂无可用 Key，请稍后重试")
                if _status_limited(resp):
                    raise OwnedGamesRateLimited("Steam 游戏库接口请求受限（HTTP 429）")
                if resp.status_code >= 500:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                if resp.status_code != 200:
                    raise SteamClientError(f"Steam 游戏库请求失败（HTTP {resp.status_code}）")
                try:
                    payload = resp.json().get("response")
                except (ValueError, AttributeError) as exc:
                    raise RuntimeError(f"响应 JSON 解析失败: {type(exc).__name__}") from exc
                if not isinstance(payload, dict):
                    raise RuntimeError(f"响应结构异常（类型={type(payload).__name__}）")
                games = payload.get("games")
                count = payload.get("game_count")
                if isinstance(games, list):
                    if isinstance(count, int) and count != len(games):
                        # 个别账号存在下架/未审核条目导致计数不一致：仅告警，按实际列表处理
                        logger.warning(
                            f"[游戏库] game_count 与列表长度不一致: {count} != {len(games)} (SteamID: {sid})"
                        )
                    return [
                        game for game in games
                        if isinstance(game, dict) and isinstance(game.get("appid"), int)
                    ]
                if count == 0:
                    return []
                if "game_count" not in payload:
                    raise OwnedGamesInvisible("Steam 游戏库不可见（请检查该账号「游戏详情」隐私设置）")
                raise RuntimeError(f"响应缺少游戏列表（game_count={count!r}）")
            except (OwnedGamesRateLimited, OwnedGamesInvisible, SteamClientError):
                raise
            except Exception as exc:
                last_error = exc
                logger.warning(
                    f"读取 Steam 游戏库失败: {format_exception(exc)} (SteamID: {sid}, 第{attempt+1}次尝试)"
                )
                if attempt < attempts - 1:
                    await asyncio.sleep(delay)
                    delay *= 2
        raise SteamClientError("Steam 游戏库请求失败") from last_error

    async def resolve_steam_input(self, raw):
        '''将多种格式的 Steam 输入统一解析为 17 位 SteamID64。
        支持：
        - 17 位纯数字 SteamID64
        - https://steamcommunity.com/profiles/<steamid64>
        - https://steamcommunity.com/id/<vanity>  （自定义 ID，调 ResolveVanityURL）
        - https://s.team/p/<steamid64> 或 s.team/p/<steamid64>
        - 8 位好友码（SteamID32 + 76561197960265728 = SteamID64）
        返回 SteamID64 字符串；解析失败返回 None。
        '''
        if not raw or not isinstance(raw, str):
            return None
        s = raw.strip()
        # 1) 纯 17 位数字
        if s.isdigit() and len(s) == 17:
            return s
        # 2) URL：提取路径段
        lowered = s.lower()
        if 'steamcommunity.com' in lowered or 's.team/p/' in lowered:
            # 去掉 query 和 fragment
            path = s.split('?')[0].split('#')[0].rstrip('/')
            segments = path.split('/')
            # 例: https://steamcommunity.com/profiles/76561198xxx
            #     https://steamcommunity.com/id/customname
            #     https://s.team/p/76561198xxx
            if len(segments) >= 2:
                last = segments[-1]
                last2 = segments[-2] if len(segments) >= 2 else ''
                if last2 == 'profiles' and last.isdigit() and len(last) == 17:
                    return last
                if last2 == 'id' and last:
                    # 自定义 vanity URL，需调用 API 解析
                    return await self._resolve_vanity_url(last)
                # s.team/p/<id>
                if 's.team' in lowered and last.isdigit() and len(last) == 17:
                    return last
        # 3) 8 位好友码（SteamID32）
        if s.isdigit() and len(s) <= 10:
            try:
                steamid64 = str(int(s) + 76561197960265728)
                if len(steamid64) == 17:
                    return steamid64
            except Exception:
                pass
        return None

    async def _resolve_vanity_url(self, vanity):
        '''调用 Steam ResolveVanityURL 接口把自定义 ID 转成 SteamID64'''
        if not self.API_KEY or not vanity:
            return None
        url = f"{self.STEAM_API_BASE}/ISteamUser/ResolveVanityURL/v1/"
        try:
            async with httpx.AsyncClient(timeout=15, **httpx_client_kwargs(self.proxy)) as client:
                resp = await pooled_get(self, client, url, {"vanityurl": vanity}, "vanity")
                if resp is None:
                    return None
                if resp.status_code != 200:
                    logger.warning(f"[vanity解析] HTTP {resp.status_code} (vanity={vanity})")
                    return None
                data = resp.json()
                resp_data = data.get('response')
                if not isinstance(resp_data, dict):
                    resp_data = {}
                success = resp_data.get('success', 0)
                steamid = resp_data.get('steamid')
                if success == 1 and steamid:
                    return steamid
                logger.warning(f"[vanity解析] 失败 success={success} (vanity={vanity})")
                return None
        except Exception as e:
            logger.warning("[vanity解析] 异常: %s", type(e).__name__)
            return None

    async def _review_summary(self, appid, language="all"):
        """获取 Steam 评价摘要（IUserReviewsService/GetAppReviews v1）。

        language 传 'all' 表示所有语言（缺省），否则为指定语言。
        返回 {"text","percent","total"} 或 None。

        旧接口 store.steampowered.com/appreviews/<appid>?json=1 已被 Steam 标记废弃，
        现在一律 302 跳转到商店首页（跟随重定向只会拿到 HTML），故改用 Web API。
        """
        gid = str(appid).strip()
        # str.isdigit() 的接受域比 int() 宽（如 "²" 通过 isdigit 但 int() 抛错），
        # 这里统一按 ASCII 数字收口，避免非法 appid 把异常漏到 gather 之外。
        if not (gid.isascii() and gid.isdigit()):
            return None
        url = f"{self.STEAM_API_BASE}/IUserReviewsService/GetAppReviews/v1/"
        # 该接口只接受 GET（POST 返回 405）；num_per_page 必须为 1，
        # 传 0 会把整页评价正文一并带回来。
        params = {
            "input_json": json.dumps(
                {
                    "appid": int(gid),
                    "languages": self._review_languages(language),
                    "review_type": 0,
                    "num_per_page": 1,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        }
        client, owned = await _get_steam_store_client(self)
        try:
            response = await client.get(url, params=params)
            response.raise_for_status()
            body = response.json()
            root = body.get("response") if isinstance(body, dict) else None
            summary = root.get("query_summary") if isinstance(root, dict) else None
            if not isinstance(summary, dict):
                # 下架/非法 appid 返回 HTTP 200 + {"response":{}}：确实取不到评价数据，
                # 返回 None 让卡片整体降级，而不是画两行「暂无评价」占位。
                self._clear_store_error()
                return None
            total = self._as_int(summary.get("total_reviews"))
            positive = self._as_int(summary.get("total_positive"))
            if total <= 0:
                # 正常返回但总数为 0：这是「确实没有评价」，与取不到数据区分开
                self._clear_store_error()
                return {"text": "暂无评价", "percent": None, "total": 0}
            percent = round(positive * 100 / total)
            self._clear_store_error()
            return {
                "text": self._review_label(summary, percent),
                "percent": percent,
                "total": total,
            }
        except Exception as exc:
            error = self._remember_store_error(classify_steam_store_error(exc))
            logger.warning(
                "获取 Steam 评价摘要失败 [%s]: %s (appid=%s, language=%s)",
                error.code,
                exc,
                gid,
                language,
            )
            return None
        finally:
            if owned:
                await client.aclose()

    @staticmethod
    def _review_languages(language):
        """旧 language 参数 → GetAppReviews 的 languages 数组。"""
        value = str(language or "all").strip()
        return [value or "all"]

    @staticmethod
    def _as_int(value):
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    @classmethod
    def _review_label(cls, summary, percent):
        """优先取 Steam 官方评分档位（加权口径，与商店页文案一致），缺失时回落好评率阈值。"""
        score = cls._as_int(summary.get("review_score"))
        label = REVIEW_SCORE_LABELS.get(score)
        if label:
            return label
        desc = str(summary.get("review_score_desc") or "").strip().lower()
        label = REVIEW_SCORE_DESC_LABELS.get(desc)
        if label:
            return label
        return _review_label_from_percent(percent)

    async def fetch_game_reviews_both(self, appid):
        """同时获取「全部语言」与「简体中文」两份评价摘要，供卡片并列显示。

        单侧异常只丢该侧结果，不影响另一侧已取到的摘要。
        """
        all_review, zh_review = await asyncio.gather(
            self._review_summary(appid, None),
            self._review_summary(appid, "schinese"),
            return_exceptions=True,
        )
        if isinstance(all_review, BaseException):
            logger.warning("获取 Steam 全语言评价失败 (appid=%s): %s", appid, all_review)
            all_review = None
        if isinstance(zh_review, BaseException):
            logger.warning("获取 Steam 中文评价失败 (appid=%s): %s", appid, zh_review)
            zh_review = None
        return {"all": all_review, "schinese": zh_review}

    async def _request_appdetails(self, client, gid, language=None, country=None, timeout=None):
        """请求 appdetails。

        锁区返回 REGION_LOCKED，响应里没有该商品返回 NOT_FOUND。
        网络、HTTP 和 JSON 错误抛出 ProviderError，供区域回退继续尝试。
        """
        # appids 必须放进 params。httpx 的 params 会整段替换 URL 查询串，
        # 写在 ?appids= 上会被 cc/l 覆盖，商店接口直接 400。
        params = {"appids": gid}
        if language:
            params["l"] = language
        if country:
            params["cc"] = str(country).lower()
        url = f"{self.STEAM_STORE_BASE}/api/appdetails"
        try:
            response = await client.get(url, params=params, timeout=timeout)
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:
            raise classify_steam_store_error(exc) from exc
        item = self._appdetails_item(payload, gid)
        if item is None:
            raise ProviderError("NOT_FOUND", "Steam 商店未找到商品")
        if not item.get("success"):
            raise ProviderError("REGION_LOCKED", "Steam 商店当前区域不可用")
        data = item.get("data")
        if not isinstance(data, dict):
            raise ProviderError("NOT_FOUND", "Steam 商店未返回商品详情")
        return data

    @staticmethod
    def _appdetails_item(payload, gid):
        """取出本次请求对应的商店详情。

        Steam 有时把响应挂在另一个商品 ID 上，同时在 data.steam_appid
        保留请求的 AppID。只按请求键查找会把有价格的详情误判成未找到。
        """
        if not isinstance(payload, dict) or not payload:
            return None
        direct = payload.get(str(gid))
        if isinstance(direct, dict):
            return direct
        requested = str(gid)
        for item in payload.values():
            if not isinstance(item, dict):
                continue
            data = item.get("data")
            if isinstance(data, dict) and str(data.get("steam_appid") or "") == requested:
                return item
        if len(payload) == 1:
            item = next(iter(payload.values()))
            if isinstance(item, dict):
                return item
        return None

    async def fetch_game_details(self, appid, language="schinese", country="CN", deadline=None):
        """获取 Steam 商店游戏详情。主区锁区时按港/台/日/美回退；简体失败再试英文。"""
        gid = str(appid).strip()
        if not gid.isdigit():
            return None
        preferred = str(country or "CN").strip().upper() or "CN"
        languages = []
        if language:
            languages.append(language)
        if language not in ("english", "en"):
            languages.append("english")
        client, owned = await _get_steam_store_client(self)
        errors = []
        self._clear_store_error()
        try:
            for lang in languages:
                for cc in store_region_candidates(preferred):
                    try:
                        attempt_timeout = _region_attempt_timeout(deadline)
                    except TimeoutError:
                        self._remember_store_error(
                            ProviderError("TIMEOUT", "Steam 商店区域回退预算已用尽", retryable=True)
                        )
                        return None
                    try:
                        data = await self._request_appdetails(
                            client,
                            gid,
                            language=lang,
                            country=cc,
                            timeout=attempt_timeout,
                        )
                    except ProviderError as exc:
                        errors.append({"region": cc, "language": lang, "code": exc.code})
                        self._remember_store_error(exc)
                        logger.warning(
                            "获取 Steam %s 区详情失败 [%s]: %s (appid=%s, lang=%s)",
                            cc,
                            exc.code,
                            exc,
                            gid,
                            lang,
                        )
                        if not continue_store_region_fallback(exc):
                            return None
                        continue
                    data["_store_region"] = cc
                    data["_store_language"] = lang
                    data["_requested_region"] = preferred
                    data["_store_fallback"] = cc != preferred
                    data["_store_status"] = "REGION_LOCKED" if cc != preferred else "SUCCESS"
                    data["_store_errors"] = errors
                    if cc != preferred:
                        logger.info(
                            "Steam %s 区锁区或无详情，改用 %s 区 (appid=%s)",
                            preferred,
                            cc,
                            gid,
                        )
                    self._clear_store_error()
                    return data
            if errors:
                logger.warning(
                    "获取 Steam 游戏详情失败 [%s] (appid=%s)",
                    errors[-1]["code"],
                    gid,
                )
            else:
                logger.info("Steam 各区均无商店详情 (appid=%s, preferred=%s)", gid, preferred)
            return None
        finally:
            if owned:
                await client.aclose()

    async def fetch_region_price(self, appid, country="CN", deadline=None):
        """获取指定国家区 Steam 商店价格（含币种、折后价/原价/折扣）。
        主区锁区或无价时回退未锁区，返回 dict 的 region 为实际命中区。"""
        gid = str(appid).strip()
        if not gid.isdigit():
            return None
        preferred = str(country or "CN").strip().upper() or "CN"
        client, owned = await _get_steam_store_client(self)
        errors = []
        saw_product = False
        self._clear_store_error()
        try:
            for cc in store_region_candidates(preferred):
                try:
                    attempt_timeout = _region_attempt_timeout(deadline)
                except TimeoutError:
                    self._remember_store_error(
                        ProviderError("TIMEOUT", "Steam 商店区域回退预算已用尽", retryable=True)
                    )
                    return None
                try:
                    data = await self._request_appdetails(
                        client, gid, country=cc, timeout=attempt_timeout
                    )
                except ProviderError as exc:
                    errors.append({"region": cc, "code": exc.code})
                    self._remember_store_error(exc)
                    logger.warning(
                        "获取 Steam %s 区价格失败 [%s]: %s (appid=%s)",
                        cc,
                        exc.code,
                        exc,
                        gid,
                    )
                    if not continue_store_region_fallback(exc):
                        return None
                    continue
                saw_product = True
                price = steam_store_price_fields(data.get("price_overview"))
                if price["current_price"] is None:
                    no_price = ProviderError("NO_PRICE", "Steam 商店当前区域无价格")
                    errors.append({"region": cc, "code": no_price.code})
                    self._remember_store_error(no_price)
                    continue
                if cc != preferred:
                    logger.info(
                        "Steam %s 区无价格，改用 %s 区 (appid=%s)",
                        preferred,
                        cc,
                        gid,
                    )
                self._clear_store_error()
                return {
                    **price,
                    "region": cc,
                    "requested_region": preferred,
                    "is_fallback": cc != preferred,
                    "status": "REGION_LOCKED" if cc != preferred else "SUCCESS",
                    "errors": errors,
                }
            if saw_product and any(item["code"] == "NO_PRICE" for item in errors):
                self._remember_store_error(ProviderError("NO_PRICE", "Steam 商店各区均无价格"))
            return None
        finally:
            if owned:
                await client.aclose()

    async def get_chinese_game_name(self, gameid, fallback_name=None):
        '''
        优先通过 Steam 商店API获取游戏中文名（l=schinese），若无则返回英文名（l=en），最后才返回 fallback_name 或“未知游戏”
        '''
        if not gameid:
            return fallback_name or "未知游戏"
        gid = str(gameid)
        if gid in self._game_name_cache:
            cached = self._game_name_cache[gid]
            # get_game_names 会缓存 (name_zh, name_en) 元组，需取中文名
            if isinstance(cached, tuple):
                return cached[0] if cached[0] else (cached[1] if len(cached) > 1 else "未知游戏")
            return cached
        # 优先查中文名（l=schinese），再查英文名（l=en）
        url_zh = f"{self.STEAM_STORE_BASE}/api/appdetails?appids={gid}&l=schinese"
        url_en = f"{self.STEAM_STORE_BASE}/api/appdetails?appids={gid}&l=en"
        try:
            async with httpx.AsyncClient(timeout=10, proxy=self.proxy) as client:
                # 查中文名
                resp_zh = await client.get(url_zh)
                data_zh = resp_zh.json()
                info_zh = data_zh.get(gid, {}).get("data", {})
                name_zh = info_zh.get("name")
                if name_zh:
                    self._game_name_cache[gid] = name_zh
                    return name_zh
                # 查英文名
                resp_en = await client.get(url_en)
                data_en = resp_en.json()
                info_en = data_en.get(gid, {}).get("data", {})
                name_en = info_en.get("name")
                if name_en:
                    self._game_name_cache[gid] = name_en
                    return name_en
        except Exception as e:
            logger.warning(f"获取游戏名失败: {e} (gameid={gid})")
        # 不缓存 fallback，让下次还能重试
        return fallback_name or "未知游戏"

    async def get_game_online_count(self, gameid):
        """通过 Steam Web API 获取当前游戏在线人数。"""
        if not gameid:
            return None
        url = f"{self.STEAM_API_BASE}/ISteamUserStats/GetNumberOfCurrentPlayers/v1/?appid={gameid}"
        try:
            async with httpx.AsyncClient(timeout=10, **httpx_client_kwargs(self.proxy)) as client:
                resp = await client.get(url)
                if resp.status_code == 200:
                    data = resp.json()
                    return data.get("response", {}).get("player_count")
        except Exception as e:
            logger.warning(f"获取在线人数失败: {e} (gameid={gameid})")
        return None

    async def get_game_names(self, gameid, fallback_name=None):
        '''
        返回 (中文名, 英文名)，如无则 fallback_name 或 "未知游戏"
        '''
        if not gameid:
            return (fallback_name or "未知游戏", fallback_name or "未知游戏")
        gid = str(gameid)
        if gid in self._game_name_cache:
            cached = self._game_name_cache[gid]
            if isinstance(cached, tuple):
                return cached
            else:
                return (cached, cached)
        url_zh = f"{self.STEAM_STORE_BASE}/api/appdetails?appids={gid}&l=schinese"
        url_en = f"{self.STEAM_STORE_BASE}/api/appdetails?appids={gid}&l=en"
        name_zh = name_en = fallback_name or "未知游戏"
        try:
            async with httpx.AsyncClient(timeout=10, proxy=self.proxy) as client:
                resp_zh = await client.get(url_zh)
                data_zh = resp_zh.json()
                info_zh = data_zh.get(gid, {}).get("data", {})
                name_zh = info_zh.get("name") or name_zh
                resp_en = await client.get(url_en)
                data_en = resp_en.json()
                info_en = data_en.get(gid, {}).get("data", {})
                name_en = info_en.get("name") or name_en
        except Exception as e:
            logger.warning(f"获取游戏名失败: {e} (gameid={gid})")
        self._game_name_cache[gid] = (name_zh, name_en)
        return (name_zh, name_en)

    async def get_game_names_batch(self, appids, lang="schinese", concurrency=6):
        """批量获取游戏名，返回 {appid: name}。

        Steam 的 appdetails 一次只接受一个 appid（传逗号列表会返回 400/null），
        因此这里用限流并发逐条查询；查不到的条目不会出现在结果里。
        """
        wanted = []
        for raw in appids or []:
            gid = str(raw or "").strip()
            if gid and gid.isdigit() and gid not in wanted:
                wanted.append(gid)
        if not wanted:
            return {}

        url = f"{self.STEAM_STORE_BASE}/api/appdetails"
        names = {}
        semaphore = asyncio.Semaphore(max(1, int(concurrency)))

        async with httpx.AsyncClient(
            timeout=12, **httpx_client_kwargs(self.proxy)
        ) as client:

            async def fetch_one(gid) -> None:
                async with semaphore:
                    for query_lang in (lang, "en"):
                        try:
                            resp = await client.get(
                                url,
                                params={"appids": gid, "l": query_lang},
                                cookies=STEAM_STORE_COOKIES,
                                headers=STEAM_STORE_HEADERS,
                            )
                            if resp.status_code != 200:
                                continue
                            data = resp.json()
                        except Exception as exc:
                            logger.warning(f"获取游戏名失败: {exc} (gameid={gid})")
                            continue
                        info = data.get(gid) if isinstance(data, dict) else None
                        if not isinstance(info, dict) or not info.get("success"):
                            continue
                        name = str((info.get("data") or {}).get("name") or "").strip()
                        if name:
                            names[gid] = name
                            self._game_name_cache[gid] = name
                            return

            await asyncio.gather(*(fetch_one(gid) for gid in wanted))
        return names

    async def get_game_cover_url(self, gameid, force_update=False):
        '''
        获取游戏封面图本地路径（优先小图，失败自动尝试日文/英文区域），自动缓存到本地，定期刷新
        force_update: True 时强制重新下载覆盖本地
        '''
        from ...shared.render_images import cache_image, decode_image
        from ...shared.render_worker import RenderBusyError, run_render

        if not gameid:
            return None
        gid = str(gameid)
        cover_dir = os.path.join(self.data_dir, "covers")
        os.makedirs(cover_dir, exist_ok=True)
        cover_path = os.path.join(cover_dir, f"{gid}.jpg")
        refresh_interval = 30 * 24 * 3600
        try:
            fresh = time.time() - os.path.getmtime(cover_path) <= refresh_interval
        except OSError:
            fresh = False
        if fresh and not force_update and await run_render(decode_image, cover_path) is not None:
            return cover_path
        if not force_update and not os.path.exists(cover_path):
            cached = getattr(self, "_game_cover_cache", {}).get(gid)
            if cached and await run_render(decode_image, cached) is not None:
                return cached
        # 多区域尝试
        lang_list = ["schinese", "japanese", "en"]
        try:
            async with httpx.AsyncClient(timeout=10, proxy=self.proxy) as client:
                for lang in lang_list:
                    url = f"{self.STEAM_STORE_BASE}/api/appdetails?appids={gid}&l={lang}"
                    resp = await client.get(url)
                    if resp.status_code != 200:
                        logger.warning(f"获取游戏封面API失败: HTTP {resp.status_code} (gameid={gid}, lang={lang})")
                        continue
                    data = resp.json()
                    info = data.get(gid, {}).get("data", {})
                    header_img = info.get("header_image")
                    if not header_img:
                        logger.info(f"未找到游戏封面字段 header_image (gameid={gid}, lang={lang})，API返回data: {repr(info)[:200]}")
                        continue
                    small_img = header_img.replace("_header.jpg", "_capsule_184x69.jpg")
                    img_resp = await client.get(small_img)
                    if img_resp.status_code == 200:
                        cached = await run_render(cache_image, cover_path, img_resp.content, require_persisted=True)
                        if cached is not None:
                            return cover_path
                    else:
                        logger.warning(f"封面图片下载失败: HTTP {img_resp.status_code} (gameid={gid}, lang={lang})")
        except RenderBusyError:
            raise
        except Exception as e:
            logger.warning(f"获取/缓存游戏封面异常: {e} (gameid={gid})")
        # 只有实际仍可解码的旧图才作为回退。
        if os.path.exists(cover_path) and await run_render(decode_image, cover_path) is not None:
            return cover_path
        return None
