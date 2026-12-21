"""游戏库实际路由、合并发送和快照重载；Steam 与宿主均为本地桩。"""

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.application.services import notification_tracking, owned_games
from src.application.services.notification_tracking import NotificationTrackingMixin
from src.application.services.owned_games import OwnedGamesService
from src.shared.utils import quiet_hours
from tests.unit.test_owned_games_service import PluginStub, SID, games


MAIN = "test:GroupMessage:0_111"
PUSH = "test:GroupMessage:7_222"
OTHER = "test:GroupMessage:team_openid"


class Monitor(NotificationTrackingMixin, PluginStub):
    def __init__(self, root, style):
        super().__init__(str(root))
        self.config.update(
            owned_games_notify_style=style, owned_games_compact_page_size=1,
            notify_send_text=True, notify_send_image=False,
        )
        self.notify_sessions = {
            "111": MAIN, "222": PUSH, "team_openid": OTHER, "333": "test:GroupMessage:0_333",
        }
        self.push_groups = {SID: ["222", "222", "team_openid", "333"]}
        self.group_monitor_enabled["333"] = False
        self.notification_overrides = {}
        self.context = SimpleNamespace(send_message=AsyncMock(return_value=True))
        self.get_game_names = AsyncMock(wraps=self.get_game_names)
        self.owned_games = OwnedGamesService(self)

    @property
    def pending(self):
        return self.owned_games.players[SID]["pending"]

    @property
    def recipients(self):
        return [call.args[0] for call in self.context.send_message.await_args_list]

    async def discover(self, *appids):
        self.fetch_queue = [games(1), games(1, *appids)]
        assert (await self.owned_games.sync_all())["baselines"] == 1
        assert not self.recipients
        summary = await self.owned_games.sync_all()
        assert summary["failed"] == 0 and len(self.fetch_calls) == 2
        return summary["added"]


@pytest.fixture
def store_dir():
    with TemporaryDirectory(dir=Path(__file__).resolve().parent) as folder:
        yield folder


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        current = datetime(2026, 1, 1, 23, 0)

        @classmethod
        def now(cls):
            return cls.current

    for module in (owned_games, notification_tracking, quiet_hours):
        monkeypatch.setattr(module, "datetime", Clock)
    return Clock


@pytest.mark.asyncio
@pytest.mark.parametrize("style", ["detailed", "compact"])
async def test_global_off_receiver_opt_in_and_player_quiet_exception(store_dir, clock, style):
    p = Monitor(store_dir, style)
    p.config.update(enable_owned_games_notify=False, notify_quiet_hours="23,8")
    p.notification_overrides = {
        "222": {"types": {"owned": True}, "players": {SID: {"notify_quiet_hours": "0,0"}}},
        "team_openid": {"types": {"owned": True}, "notify_quiet_hours": "0,0",
                        "players": {SID: {"types": {"owned": False}}}},
        "333": {"types": {"owned": True}, "notify_quiet_hours": "0,0"},
    }
    assert await p.discover(2) == 1
    assert p.recipients == [PUSH] and not p.pending
    event = next(iter(p._sent_notification_events))
    assert event[3] == ("owned_batch" if style == "compact" else "owned")
    assert p.owned_games.players[SID]["ids"] == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("style", ["detailed", "compact"])
async def test_all_quiet_updates_snapshot_without_enrichment_or_replay(store_dir, clock, style):
    p = Monitor(store_dir, style)
    p.config["notify_quiet_hours"] = "23,8"
    p.owned_games._enrich_card = AsyncMock()
    clock.current = datetime(2026, 1, 2, 7, 59)
    assert await p.discover(2, 3) == 0
    assert not p.pending and not p.recipients
    p.get_game_names.assert_not_awaited()
    p.owned_games._enrich_card.assert_not_awaited()
    p.owned_games.store.flush()
    clock.current = datetime(2026, 1, 2, 8)
    fresh = Monitor(store_dir, style)
    fresh.config["notify_quiet_hours"] = "23,8"
    assert fresh.owned_games.players[SID]["ids"] == [1, 2, 3]
    fresh.fetch_queue = [games(1, 2, 3), games(1, 2, 3, 4)]
    assert await fresh.owned_games.retry_pending() == 0
    assert (await fresh.owned_games.sync_all())["added"] == 0
    assert not fresh.recipients
    assert (await fresh.owned_games.sync_all())["added"] == 1
    assert sorted(fresh.recipients) == sorted([MAIN, PUSH, OTHER])


@pytest.mark.asyncio
@pytest.mark.parametrize("style", ["detailed", "compact"])
async def test_restart_retries_only_failed_game_or_page_and_session(store_dir, clock, style):
    p = Monitor(store_dir, style)
    p.notification_overrides = {"team_openid": {"notify_quiet_hours": "23,8"}}

    async def send(session, message):
        if session == PUSH and "游戏3" in message.chain[0].text:
            if style == "compact":
                raise RuntimeError("offline")
            return False
        return True

    p.context.send_message.side_effect = send
    assert await p.discover(2, 3) == 2
    assert sorted(p.recipients) == sorted([MAIN, PUSH] * 2)
    assert len(p.pending) == 1
    item = p.pending[0]
    assert not item["groups"] and len(item["deliveries"]) == 1
    failed = item["deliveries"][0]["noti"]
    assert failed["_target_session"] == PUSH
    assert failed.get("page") == 2 if style == "compact" else failed["gameid"] == "3"
    p.owned_games.store.flush()

    clock.current = datetime(2026, 1, 2, 8)
    fresh = Monitor(store_dir, style)
    fresh.config["enable_owned_games_notify"] = False
    fresh.notification_overrides = {"222": {"players": {SID: {"types": {"owned": True}}}}}
    assert await fresh.owned_games.retry_pending() == 1
    assert fresh.recipients == [PUSH] and not fresh.pending
    assert not fresh.fetch_calls
    fresh.get_game_names.assert_not_awaited()
    fresh.owned_games.store.flush()
    again = Monitor(store_dir, style)
    assert await again.owned_games.retry_pending() == 0
    assert not again.recipients and not again.pending


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["quiet", "off", "removed", "replaced", "global_off"])
async def test_retry_policy_only_narrows_saved_targets(store_dir, clock, change):
    p = Monitor(store_dir, "detailed")
    p.context.send_message.side_effect = lambda session, chain: session != PUSH
    await p.discover(2)
    assert len(p.pending) == 1
    p.owned_games.store.flush()
    fresh = Monitor(store_dir, "detailed")
    if change == "quiet":
        fresh.notification_overrides = {"222": {"notify_quiet_hours": "23,8"}}
    elif change == "off":
        fresh.notification_overrides = {"222": {"types": {"owned": False}}}
    elif change == "removed":
        fresh.push_groups[SID] = ["team_openid"]
    elif change == "replaced":
        fresh.notify_sessions["222"] = "new:GroupMessage:0_222"
    else:
        fresh.config["enable_owned_games_notify"] = False
    await fresh.owned_games.retry_pending()
    assert not fresh.recipients and not fresh.pending
    fresh.owned_games.store.flush()
    again = Monitor(store_dir, "detailed")
    assert await again.owned_games.retry_pending() == 0
    assert not again.recipients


@pytest.mark.asyncio
async def test_lookup_crossing_quiet_boundary_never_expands_initial_targets(store_dir, clock):
    p = Monitor(store_dir, "compact")
    p.notification_overrides = {
        "111": {"notify_quiet_hours": "23,8"},
        "team_openid": {"notify_quiet_hours": "8,12"},
    }

    async def lookup(appid):
        clock.current = datetime(2026, 1, 2, 8)
        return "title", None

    p.get_game_names.side_effect = lookup
    assert await p.discover(2) == 1
    assert p.recipients == [PUSH] and not p.pending
