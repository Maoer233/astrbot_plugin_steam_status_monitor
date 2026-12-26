"""列表类命令在渲染队列已满时的降级：回复友好提示而不是把 RenderBusyError 抛给框架。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.application.services import steam_list as list_service
from src.presentation.commands import monitor as monitor_commands
from src.shared.render_worker import RENDER_BUSY_HINT, RenderBusyError


async def _busy_render(*args, **kwargs):
    raise RenderBusyError("synthetic render queue full")


class _Event:
    def get_group_id(self):
        return "g1"

    def plain_result(self, text):
        return ("plain", text)


@pytest.mark.asyncio
async def test_handle_steam_list_returns_busy_hint(monkeypatch):
    view = SimpleNamespace(build_group_rows=AsyncMock(return_value=[]))
    plugin = SimpleNamespace(player_status_view=view)
    monkeypatch.setattr(list_service, "render_user_list_bytes", _busy_render)

    results = [
        item async for item in list_service.handle_steam_list(plugin, _Event(), group_id="g1")
    ]

    assert results == [("plain", RENDER_BUSY_HINT)]


@pytest.mark.asyncio
async def test_who_returns_busy_hint(monkeypatch):
    view = SimpleNamespace(
        primary_group_of=lambda sid, group_id: "g1",
        build_row=AsyncMock(return_value={"sid": "76561198000000001"}),
    )
    plugin = SimpleNamespace(
        _bind_data={"12345": {"sid": "76561198000000001"}},
        fetch_player_status=AsyncMock(return_value={"name": "P"}),
        player_status_view=view,
        proxy=None,
    )
    monkeypatch.setattr(monitor_commands, "parse_mentioned_user_id", lambda *a, **k: "12345")
    monkeypatch.setattr(monitor_commands, "resolve_font_path", lambda *a, **k: None)
    monkeypatch.setattr(monitor_commands, "render_user_list_bytes", _busy_render)

    results = [item async for item in monitor_commands.who(plugin, _Event(), "12345")]

    assert results == [("plain", RENDER_BUSY_HINT)]


@pytest.mark.asyncio
async def test_alllist_returns_busy_hint(monkeypatch):
    plugin = SimpleNamespace(
        player_status_view=SimpleNamespace(build_all_rows=AsyncMock(return_value=[])),
        proxy=None,
    )
    monkeypatch.setattr(monitor_commands, "sort_rows_for_image", lambda rows: rows)
    monkeypatch.setattr(monitor_commands, "resolve_font_path", lambda *a, **k: None)
    monkeypatch.setattr(monitor_commands, "render_user_list_bytes", _busy_render)

    results = [item async for item in monitor_commands.alllist(plugin, _Event())]

    assert results == [("plain", RENDER_BUSY_HINT)]


@pytest.mark.asyncio
async def test_alllist_text_mode_does_not_touch_render(monkeypatch):
    plugin = SimpleNamespace(
        player_status_view=SimpleNamespace(
            build_all_rows=AsyncMock(return_value=[])
        ),
        proxy=None,
    )
    monkeypatch.setattr(monitor_commands, "render_user_list_bytes", _busy_render)

    results = [item async for item in monitor_commands.alllist(plugin, _Event(), mode="text")]

    assert len(results) == 1 and results[0][0] == "plain"
