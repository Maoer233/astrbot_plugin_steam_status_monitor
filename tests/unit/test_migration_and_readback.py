"""Regression coverage for safe migration, route ownership and dashboard readback."""
import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from src.application.services import status_change_tracking as tracking
from src.application.services.monitor_backup import project_monitor_payload
from src.application.services.monitor_control import MonitorControlService
from src.application.services.notification_tracking import NotificationTrackingMixin
from src.application.services.polling_tracking import PollingTrackingMixin
from src.application.services.session_service import SessionService
from src.infrastructure.clients.status_keys import probe_status_key, status_key_report
from src.infrastructure.clients.steam import pooled_get
from src.infrastructure.persistence import data_dir
from src.infrastructure.persistence.monitor_backup_store import MonitorBackupStore
from src.infrastructure.persistence.plugin_data import PersistenceMixin
from src.plugin.runtime_config import apply_hot_update
from src.plugin.steam_status_monitor import SteamStatusMonitorV3
from src.presentation.commands import monitor
from src.presentation.web.maintenance import export_settings
from tests.unit.test_poll_diagnostics import Monitor
from tests.unit.test_shell_import import SID, OTHER, SESSION, Plugin, WebAdminAPI, read, write, request, Config
from tests.unit.test_monitor_management_flows import configured, manage
from tests.unit.test_status_keys import Client


def boot(root):
    cfg = Config(read(root / "target.json"))
    cfg.config_path = root / "target.json"
    cfg.update(font_download_enabled=False)
    with patch.object(data_dir, "ensure_plugin_data_dir", return_value=root / "steam_status_monitor_V3"):
        return SteamStatusMonitorV3(NS(register_web_api=Mock()), cfg)


@pytest.mark.parametrize("mode", ["direct", "conflict", "nested", "missingid", "malformed"])
@pytest.mark.asyncio
async def test_boot_session_recovery(tmp_path, mode):
    old = tmp_path / "steam_status_monitor"
    new = tmp_path / "steam_status_monitor_V3"
    old.mkdir()
    new.mkdir()
    write(old / "steam_groups.json", {"123": [SID]})
    write(old / "notify_sessions.json", {"123": SESSION})
    write(old / "group_123_states.json", {SID: {"gameid": "42"}})
    write(old / "group_123_start_play_times.json", {SID: {"42": "oops" if mode == "malformed" else 54321}})
    path = new / "playing_sessions.json"
    marker = new / ".shell_data_done"
    if mode == "conflict":
        write(new / "notify_sessions.json", {"123": "second:GroupMessage:0_123"})
    if mode in ("nested", "missingid"):
        row = {"gameid": "42", "started_at": "invalid"} if mode == "nested" else {"started_at": 54321}
        write(path, {"123": {SID: row}})
        original = path.read_bytes()
    p = boot(tmp_path)
    await p.terminate()
    if mode == "conflict":
        assert not marker.exists() and not p.group_steam_ids and p._shell_incomplete
        write(new / "notify_sessions.json", {"123": SESSION})
        p = boot(tmp_path)
        await p.terminate()
    if mode in ("nested", "missingid", "malformed"):
        assert path.name in p._storage_errors and not marker.exists()
        if mode != "malformed":
            assert path.read_bytes() == original
        return
    assert marker.exists() and not p._shell_incomplete
    assert read(path)["123"][SID]["started_at"] == 54321
    # A later intentional removal must not replay the old timestamp.
    write(path, {})
    p = boot(tmp_path)
    await p.terminate()
    assert read(path) == {}


@pytest.mark.parametrize("name", ["astrbot_plugin_steam_status_monitor_shell", "steam_status_monitor_shell"])
def test_mapping_only_capacity(tmp_path, name):
    rows = [f"{int(SID)+i}|123" for i in range(21)]
    write(tmp_path / (name + "_config.json"), {"steam_group_mapping": rows})
    p = Plugin(tmp_path)
    assert p.max_group_size == len(p.group_steam_ids["123"]) == 21
    assert set(read(Path(p.data_dir) / ".shell_mapping.json")["rows"]) == set(rows)


@pytest.mark.asyncio
async def test_rejected_writes_keep_previous_binding_and_session(tmp_path):
    p = configured(tmp_path)
    p.max_group_size = 1
    p._save_bind_data = PersistenceMixin._save_bind_data.__get__(p)
    p.monitor_admin.bind_player(SID, qq="111", nickname="existing")
    p.monitor_admin.add_players("123", [OTHER], bind_qq="111", bind_nickname="failed")
    assert not p.monitor_admin.primary_group_of(OTHER)
    assert read(Path(p.data_dir) / "bind_data.json")["111"]["sid"] == SID
    previous = p.notify_sessions.copy()
    p.monitor_admin.add_players("456", [SID], notify_session="second:GroupMessage:0_456")
    assert not p.monitor_admin.add_push_route("123", SID, notify_session=previous["123"]).changed
    p.running_groups.discard("123")
    p.group_monitor_enabled["123"] = False
    origin = "second:GroupMessage:0_123"
    result = await MonitorControlService(p).start("123", notify_session=origin)
    assert result.code == "account_conflict" and not p.group_monitor_enabled["123"]
    assert read(Path(p.data_dir) / "notify_sessions.json") == p.notify_sessions == previous
    event = NS(get_group_id=lambda: "123", unified_msg_origin=origin, plain_result=str)
    assert "账号" in [r async for r in monitor.off(p, event)][0]
    p.group_monitor_enabled["456"] = False
    p.running_groups.discard("456")
    result = await MonitorControlService(p).start("456", notify_session=previous["456"])
    assert result.ok and "456" not in p.running_groups
    assert previous["456"] in NotificationTrackingMixin._get_notify_sessions(p, "123", SID)


def polling_plugin(tmp_path):
    p = configured(tmp_path)
    p.session_service = SessionService(p)
    p.achievement_poll_tasks, p.achievement_snapshots, p._startup_stale_groups = {}, {}, {}
    p.config.update(enable_game_start_notify=False, enable_achievement_poll=True)
    p.fixed_poll_interval, p.smart_poll_intervals = 0, [1, 3, 5, 10, 20, 30]
    p._session_meta, p.achievement_fail_count = {}, {}
    p._track_presence = Mock()
    p.get_chinese_game_name = AsyncMock(return_value="name")
    p.check_status_change = tracking.StatusChangeTrackingMixin.check_status_change.__get__(p)
    p._poll_round = PollingTrackingMixin._poll_round.__get__(p)
    p._observe_poll_health = PollingTrackingMixin._observe_poll_health.__get__(p)
    p._tick_and_flush = AsyncMock()
    p._settle_pending_offline_presence = Mock()
    p._flush_pending_end_notifications = AsyncMock()
    p._fetch_statuses_while_ticking = AsyncMock(return_value={SID: {"name": "N", "gameid": "12345", "personastate": 1}})
    return p


@pytest.mark.asyncio
async def test_late_achievement_does_not_restart_old_owner(tmp_path):
    p = polling_plugin(tmp_path)
    started, done = asyncio.Event(), asyncio.Event()

    async def achievements(*args, **kwargs):
        started.set()
        await done.wait()
        return []

    p.achievement_monitor = NS(get_player_achievements=achievements)
    p.achievement_periodic_check = AsyncMock()
    task = asyncio.create_task(PollingTrackingMixin._run_shared_poll(p, {"123": [SID]}, "manual"))
    try:
        await asyncio.wait_for(started.wait(), 2)
        p.monitor_admin.promote_players("456", {SID: "123"}, keep_old=False)
    finally:
        done.set()
        result = await task
    assert result["reasons"] == ["scope_changed"] and not result["processed"]
    assert list(p.playing_sessions) == [("456", SID)] and not p.achievement_poll_tasks
    assert SID not in p.group_last_states.get("123", {}) and SID not in p.next_poll_time.get("123", {})


@pytest.mark.parametrize("seconds", [90, 120, 599, 600, 650, 1800])
@pytest.mark.asyncio
async def test_fixed_deadline_not_smart_aligned(seconds):
    p = Monitor()
    p.fixed_poll_interval = seconds
    with patch.object(tracking, "time", NS(time=lambda: 1140)):
        await p.check_status_change("main", single_sid="private-sid", status_override={"name": "N", "personastate": 1})
    gap = p.next_poll_time["main"]["private-sid"] - 1140
    assert seconds <= gap < seconds + 60
    assert p._player_poll["private-sid"]["interval"] == seconds


@pytest.mark.asyncio
async def test_configuration_paths_share_limits_and_readback(tmp_path):
    p = configured(tmp_path)
    api = WebAdminAPI(p)
    p.monitor_admin.add_player("123", OTHER)
    for key, value in [("max_group_size", 1), ("smart_poll_intervals", "0,2,3")]:
        assert not apply_hot_update(p, key, str(value))[0]
        assert (await api._api_settings_update(request({key: value}))).status_code == 400
    assert p.max_group_size == 20
    raw = json.dumps(export_settings(p))
    p.config["retry_times"] = 0
    preview = await manage(api, "settings", raw=raw)
    assert "当前值无效" in preview["lines"][0]
    assert not (await manage(api, "settings", raw=raw, verify_only=True))["matches"]
    await manage(api, "settings", raw=raw, confirmed=True, token=preview["token"])
    assert (await manage(api, "settings", raw=raw, verify_only=True)) == {"matches": True}


@pytest.mark.asyncio
async def test_delivery_stale_player_and_revision(tmp_path):
    p = configured(tmp_path)
    api = WebAdminAPI(p)
    settings = {"players": {OTHER: {"types": {"start": False}}}}
    p.notification_overrides = {"123": settings}
    raw = json.dumps(export_settings(p))
    p.notification_overrides = {}
    await manage(api, "delivery", raw=raw, expected=409)
    revision = api._notification_view("123")["revision"]
    p.notify_sessions["123"] = "new:GroupMessage:0_123"
    p._save_notify_session()
    req = request({"group_id": "123", "revision": revision, "settings": {"types": {"start": False}}})
    req.username = "admin"
    assert (await api._api_save_notification_preferences(req)).status_code == 409
    assert not p.notification_overrides


@pytest.mark.parametrize("source", ["manual", "imported", "protection"])
def test_manifest_alone_never_grants_deletion(tmp_path, source):
    p = configured(tmp_path)
    store = MonitorBackupStore(p.data_dir)
    original = store.create(project_monitor_payload(p), max_group_size=20, source=source)
    write(Path(p.data_dir) / ".daily-monitor.json", {"ids": [original["id"]], "day": "2026-01-01"})
    store.daily(p, "2026-01-02", 1)
    assert original in store.list_backups(max_group_size=20)


@pytest.mark.asyncio
async def test_damaged_daily_and_health_checks(tmp_path):
    p = configured(tmp_path)
    p.config["daily_monitor_backups"] = 2
    root = Path(p.data_dir)
    store = MonitorBackupStore(root)
    store.daily(p, "2026-01-01", 2)
    ident = read(root / ".daily-monitor.json")["ids"][0]
    (root / "monitor_backups" / ident / "snapshot.json").write_text("{")
    for _ in range(4):
        PollingTrackingMixin._schedule_backup(p, datetime(2026, 1, 1))
    assert p._backup_status["state"] == "failed" and p._backup_status["attempts"] == 3
    p._shell_incomplete = True
    p.playing_sessions = {("456", SID): NS(gameid="42")}
    p.achievement_poll_tasks = {("456", SID, "123"): Mock()}
    p.notification_overrides = {"123": {"players": {OTHER: {"types": {"start": False}}}}}
    api = WebAdminAPI(p)
    response = await api._api_groups_health(NS(username="test"))
    issues = json.loads(response.body)["issues"]
    assert {"backup_failed", "migration_pending", "orphan_session", "stale_preference", "stale_achievement"} <= {
        issue["code"] for issue in issues}
    assert "not-for-export" not in str(issues)


@pytest.mark.asyncio
async def test_empty_primary_table_blocks_wholesale_orphan_cleanup(tmp_path):
    p = configured(tmp_path)
    write(Path(p.data_dir) / "steam_groups.json", {})
    p._load_group_steam_ids()
    p._load_push_groups()
    await manage(WebAdminAPI(p), "repair", expected=409)
    assert p.push_groups[SID]


@pytest.mark.asyncio
async def test_pool_readd_during_owned_request(tmp_path):
    c = Client()
    c.configure("a,b")
    start, finish = asyncio.Event(), asyncio.Event()

    async def get(url, **kw):
        start.set()
        await finish.wait()
        return httpx.Response(200, json={"response": {"game_count": 0}})

    with patch("src.infrastructure.clients.steam.httpx.AsyncClient") as client:
        client.return_value.__aenter__.return_value.get = get
        task = asyncio.create_task(c.fetch_owned_games(SID))
        try:
            await asyncio.wait_for(start.wait(), timeout=2)
            c.configure("b")
            c.configure("a,b")
            report = status_key_report(c)
            assert report["keys"][0]["in_flight"] == 1
            assert await probe_status_key(c, 1, report["revision"]) == "busy"
        finally:
            finish.set()
            await task
    assert status_key_report(c)["keys"][0]["in_flight"] == 0


@pytest.mark.asyncio
async def test_auxiliary_rate_limit_and_privacy():
    c = Client()
    c.configure("a,b")
    get = AsyncMock(side_effect=[httpx.Response(429), httpx.Response(401)])
    for kind in ["vanity", "achievement"]:
        await pooled_get(c, NS(get=get), "https://example.invalid", {}, kind)
    first, second = status_key_report(c)["keys"]
    assert first["auxiliary_limits"] == 1 and first["cooldown_seconds"]
    assert second["auxiliary"] == {"achievement": 1} and not second["cooldown_seconds"]


@pytest.mark.asyncio
async def test_compact_snapshot_roundtrip_and_subscription_history(tmp_path):
    p = configured(tmp_path)
    api = WebAdminAPI(p)
    compact = json.loads((await api._api_groups_list(NS(query={"compact": "1"}))).body)
    full = json.loads((await api._api_groups_list(NS(query={}))).body)["groups"]
    assert compact["format"] == "groups-v1" and len(compact["players"]) == 1
    assert full == {
        gid: [dict(compact["players"][sid], is_push_group=push) for sid, push in rows]
        for gid, rows in compact["groups"].items()
    }
    p._load_rank_push_groups()
    assert (await api._api_push_group_add(request({"group_id": "123"}))).status_code == 200
    assert (await manage(api, "history"))["history"][0]["action"] == "榜单订阅"


def test_misdirected_session_is_not_delivered():
    p = NS(notify_sessions={123: "bot:GroupMessage:0_123", "456": "bot:GroupMessage:0_789"},
           push_groups={int(SID): ["456", "123"]})
    assert NotificationTrackingMixin._get_notify_sessions(p, "123", SID) == ["bot:GroupMessage:0_123"]


def test_shell_invalid_intervals_do_not_override_valid_defaults(tmp_path):
    write(tmp_path / "steam_status_monitor_shell_config.json",
          {"fixed_poll_interval": -1, "retry_times": 0, "steam_group_mapping": [SID + "|123"]})
    p = Plugin(tmp_path)
    assert p.config.get("fixed_poll_interval", 0) == 0 and p.config.get("retry_times", 3) == 3
    assert p.group_steam_ids["123"] == [SID]
