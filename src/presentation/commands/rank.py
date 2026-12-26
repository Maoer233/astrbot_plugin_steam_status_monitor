from ...application.services.rank_view import parse_rank_period
from ...shared.logging import logger
from ...shared.utils.notify_session import BINDING_CONFLICT, accepts_binding


async def render_and_send(plugin, event, group_id, days, period_label, is_all=False):
    try:
        tmp_path = await plugin.rank_view.render_aggregated(
            days=days,
            period_label=period_label,
            group_id=None if is_all else group_id,
        )
        if not tmp_path:
            yield event.plain_result(f"暂无{period_label}游玩记录，玩家游戏结束后才会有数据。")
            return
        yield event.image_result(tmp_path)
    except Exception as exc:
        # 只回显异常类型帮助排查，不拼接异常文本（可能包含代理地址或密钥）。
        logger.error("[排行榜] 渲染失败: %s", type(exc).__name__)
        yield event.plain_result(f"排行榜生成失败（{type(exc).__name__}），请稍后重试。")


async def rank(plugin, event, period: str = ""):
    group_id = event.get_group_id() or "default"
    days, label = parse_rank_period(period)
    async for result in render_and_send(plugin, event, group_id, days, label, is_all=False):
        yield result


async def allrank(plugin, event, period: str = ""):
    days, label = parse_rank_period(period)
    async for result in render_and_send(plugin, event, None, days, label, is_all=True):
        yield result


async def rank_on(plugin, event, param: str = ""):
    group = str(event.get_group_id() or "default")
    if group != "default" and not accepts_binding(plugin, group, getattr(event, "unified_msg_origin", None)):
        yield event.plain_result(BINDING_CONFLICT)
        return
    result = plugin.rank_view.configure_push(param, group)
    yield event.plain_result(result.message)
    if result.should_push:
        await plugin.rank_view.push_daily()
