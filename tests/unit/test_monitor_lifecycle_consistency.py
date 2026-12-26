"""Offline regressions for lifecycle, stale operations and delivery boundaries."""
import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest

from src.application.services.monitor_control import MonitorControlService
from src.application.services.polling_tracking import PollingTrackingMixin
from src.application.services.rank_view import RankViewService
from src.infrastructure.clients.status_keys import status_key_report
from src.infrastructure.clients.steam import pooled_get
from src.infrastructure.persistence.monitor_backup_store import MonitorBackupStore
from src.presentation.commands.rank import rank_on
from src.presentation.web.response_cache import AsyncTTLCache
from tests.unit.test_notification_recovery import notifications, plugin
from tests.unit.test_shell_import import SID, OTHER, SESSION, WebAdminAPI, read, write, request
from tests.unit.test_monitor_management_flows import configured, manage
from tests.unit.test_migration_and_readback import boot, polling_plugin
from tests.unit.test_status_keys import Client


def legacy(root):
    old = root / "steam_status_monitor"
    new = root / "steam_status_monitor_V3"
    old.mkdir()
    new.mkdir()
    write(old / "steam_groups.json", {"123": [SID]})
    write(old / "notify_sessions.json", {"123": SESSION})
    write(old / "group_123_states.json", {SID: {"gameid": "42"}})
    return old, new


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix,value", [
    ("start_play_times", {"42": -1}), ("pending_quit", ["invalid"]), ("states", "bad"),
])
async def test_incomplete_migration_keeps_original_and_resumes(tmp_path, suffix, value):
    old, new = legacy(tmp_path)
    name = f"group_123_{suffix}.json"
    write(old / name, {SID: value})
    original = (old / name).read_bytes()
    p = boot(tmp_path)
    await p.terminate()
    assert p._shell_incomplete and p._storage_errors and not (new / ".shell_data_done").exists()
    assert (old / name).read_bytes() == original
    assert read(new / name) == {SID: value}
    write(new / "group_123_states.json", {SID: {"gameid": "42"}})
    write(new / "group_123_start_play_times.json", {SID: {"42": 12345}})
    write(new / "group_123_pending_quit.json", {})
    p = boot(tmp_path)
    await p.terminate()
    assert not p._shell_incomplete and (new / ".shell_data_done").exists()
    assert read(new / "playing_sessions.json")["123"][SID]["started_at"] == 12345


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, [], {"sid": ""}, {"sid": SID, "nickname": []}])
async def test_nested_bad_binding_preserved(tmp_path, value):
    _, new = legacy(tmp_path)
    write(new / "bind_data.json", {"111": value})
    p = boot(tmp_path)
    await p.terminate()
    assert "bind_data.json" in p._storage_errors
    assert p._resolve_bind_name(SID) == SID
    assert read(new / "bind_data.json") == {"111": value}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["playing_sessions.json", "group_123_states.json"])
async def test_external_change_survives_shutdown(tmp_path, name):
    _, new = legacy(tmp_path)
    p = boot(tmp_path)
    write(new / name, {"external": 1})
    await p.terminate()
    assert name in p._storage_errors and read(new / name) == {"external": 1}


@pytest.mark.asyncio
async def test_boot_invalid_config_and_repeated_reload(tmp_path):
    _, new = legacy(tmp_path)
    write(tmp_path / "target.json", {"fixed_poll_interval": -3, "retry_times": 0, "max_group_size": 1})
    write(new / "steam_groups.json", {"123": [SID, OTHER]})
    for _ in range(4):
        p = boot(tmp_path)
        await p.terminate()
        assert (p.fixed_poll_interval, p.RETRY_TIMES, p.max_group_size) == (0, 3, 2)
        assert {"fixed_poll_interval", "retry_times", "max_group_size"} <= p._invalid_runtime_settings
        assert read(new / "steam_groups.json") == {"123": [SID, OTHER]}
    assert read(tmp_path / "target.json")["max_group_size"] == 1


@pytest.mark.asyncio
async def test_late_startup_response_cannot_overwrite_scheduled_game(tmp_path):
    p = polling_plugin(tmp_path)
    p.config["enable_achievement_poll"] = False
    p.running_groups.clear()
    p._session_service = p.session_service
    p._last_round_logs = []
    p._poll_gate = asyncio.Lock()
    p._run_shared_poll = PollingTrackingMixin._run_shared_poll.__get__(p)
    started, release = asyncio.Event(), asyncio.Event()

    async def older(ids):
        started.set()
        await release.wait()
        return {SID: {"name": "older", "personastate": 0}}

    p.fetch_player_statuses_batch = older
    start = asyncio.create_task(MonitorControlService(p).start("123", p.notify_sessions["123"]))
    try:
        await asyncio.wait_for(started.wait(), 2)
        scheduled = asyncio.create_task(PollingTrackingMixin._run_scheduled_poll(p, {"123": [SID]}))
        await asyncio.sleep(0)
        assert not scheduled.done()
    finally:
        release.set()
        result = await start
    poll = await asyncio.wait_for(scheduled, 2)
    assert result.ok and poll["outcome"] == "success"
    assert p.group_last_states["123"][SID]["gameid"] == "12345"
    assert p.session_service.get("123", SID).state == "playing"


@pytest.mark.asyncio
async def test_on_uses_existing_gate_and_releases_on_cancel(tmp_path):
    p = configured(tmp_path)
    p.running_groups.clear()
    p._poll_gate = asyncio.Lock()
    started = asyncio.Event()

    async def fetch(ids):
        started.set()
        await asyncio.Event().wait()

    p.fetch_player_statuses_batch = fetch
    task = asyncio.create_task(MonitorControlService(p).start("123", p.notify_sessions["123"]))
    await asyncio.wait_for(started.wait(), 2)
    assert p._poll_gate.locked()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not p._poll_gate.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["remove", "disabled", "rebind", "preference", "rejected"])
async def test_delivery_rechecks_after_render(change):
    p = plugin()
    p.config.update(notify_send_image=True)
    p.notify_sessions["456"] = "test:GroupMessage:456"
    p.push_groups["sid"] = ["456"]

    async def render(item, *, style=None):
        if change == "remove":
            p.push_groups.clear()
        if change == "disabled":
            p.group_monitor_enabled["456"] = False
        if change == "rebind":
            p.notify_sessions["456"] = "new:GroupMessage:456"
        if change == "preference":
            p.notification_overrides = {"456": {"types": {"start": False}}}

    p._render_notification_image = render
    if change == "rejected":
        p.context.send_message = AsyncMock(return_value=False)
    failed = await p._send_merged_notification("123", notifications(2))
    assert not p._inflight_notification_events
    if change == "rejected":
        assert len(failed) == 4 and not p._sent_notification_events
    else:
        assert not failed and [s for s, _ in p.sent] == ["test:GroupMessage:123"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["rebind", "remove", "binding", "during_resolution"])
async def test_delete_stale_graph_rejected(tmp_path, change):
    p = configured(tmp_path)
    api = WebAdminAPI(p)
    data = json.loads((await api._api_groups_list(NS(query={"compact": "1"}))).body)
    payload = {"group_ids": ["123"], "steamids": [SID], "graph_revision": data["graph_revision"]}
    if change == "rebind":
        p.notify_sessions["456"] = "other:GroupMessage:0_456"
        p._save_notify_session()
    elif change == "remove":
        for gid in list(p.push_groups[SID]):
            p.monitor_admin.remove_player(gid, SID)
    elif change == "binding":
        p._bind_data["111"] = {"sid": SID}
    else:
        async def resolve(raw):
            p.group_monitor_enabled["456"] = False
            return raw
        p.resolve_steam_input = resolve
    assert (await api._api_groups_delete_batch(request(payload))).status_code == 409
    assert p.monitor_admin.primary_group_of(SID) == "123"


@pytest.mark.asyncio
async def test_legacy_delete_cannot_silently_unbind(tmp_path):
    p = configured(tmp_path)
    p._bind_data["111"] = {"sid": SID}
    p.push_groups.clear()
    payload = {"group_ids": ["123"], "steamids": [SID]}
    assert (await WebAdminAPI(p)._api_groups_delete_batch(request(payload))).status_code == 409
    assert p._bind_data and p.monitor_admin.primary_group_of(SID) == "123"


@pytest.mark.asyncio
async def test_repair_verifies_expected_snapshot_not_just_clean_graph(tmp_path):
    p = configured(tmp_path)
    api = WebAdminAPI(p)
    p.push_groups[SID].append("456")
    p._save_push_groups()
    plan = await manage(api, "repair")
    await manage(api, "repair", token=plan["token"], confirmed=True)
    verify = dict(verify_only=True, target_digest=plan["expected"])
    assert (await manage(api, "repair", **verify))["matches"]
    p.push_groups[SID].remove("456")
    p._save_push_groups()
    assert not (await manage(api, "repair", **verify))["matches"]


@pytest.mark.asyncio
async def test_damaged_snapshot_isolated_and_rotation_recovers(tmp_path):
    p = configured(tmp_path)
    p.config["daily_monitor_backups"] = 1
    api = WebAdminAPI(p)
    root = Path(p.data_dir)
    index = root / ".daily-monitor.json"
    PollingTrackingMixin._schedule_backup(p, datetime(2026, 1, 1))
    bad = root / "monitor_backups" / read(index)["ids"][0] / "snapshot.json"
    bad.write_bytes(b"{")
    assert (await manage(api, "history"))["backup"]["state"] == "damaged"
    response = await api._api_groups_health(NS(username="test"))
    assert "backup_damaged" in {x["code"] for x in json.loads(response.body)["issues"]}
    for day in range(2, 7):
        PollingTrackingMixin._schedule_backup(p, datetime(2026, 1, day))
        assert len(read(index)["ids"]) == 1 and p._backup_status["state"] == "ok"
        assert bad.read_bytes() == b"{"
    rows = MonitorBackupStore(root).list_backups(max_group_size=20)
    assert len(rows) == 2 and sum(row["valid"] for row in rows) == 1


@pytest.mark.asyncio
async def test_rank_account_and_nonce(tmp_path):
    p = configured(tmp_path)
    api = WebAdminAPI(p)
    p.rank_view = RankViewService(p)
    event = NS(get_group_id=lambda: "123", unified_msg_origin="other:GroupMessage:0_123", plain_result=str)
    assert "账号" in [m async for m in rank_on(p, event, "all")][0] and not p.rank_push_all
    assert (await api._api_push_group_add(request({"group_id": "88888"}))).status_code == 409
    old = p.notify_sessions["123"]
    result = await api._api_groups_import_batch(request({"text": OTHER, "group_ids": ["bot:GroupMessage:42_123"]}))
    assert result.status_code == 200 and p.notify_sessions["123"] == old


@pytest.mark.asyncio
async def test_hot_deadline_auto_start_and_eligibility(tmp_path):
    p = configured(tmp_path)
    api = WebAdminAPI(p)
    p.next_poll_time["123"] = {SID: 9999999999}
    assert (await api._api_settings_update(request({"fixed_poll_interval": 60}))).status_code == 200
    assert not p.next_poll_time and p.fixed_poll_interval == 60
    p.group_monitor_enabled["456"] = False
    p.manual_poll_wait = lambda: 0
    result = await api._api_player_poll(NS(username="admin", query={"steamid": SID}))
    assert not json.loads(result.body)["policies"]["456"]["start"]["allowed"]
    p.monitor_control = MonitorControlService(p)
    p.running_groups.clear()
    p.API_KEY = ""
    assert not p.monitor_admin.add_players("999", [OTHER], notify_session=p.notify_sessions["999"]).started
    assert not p.running_groups


def test_retired_primary_still_receives_other_player(tmp_path):
    p = configured(tmp_path)
    p.monitor_admin.add_player("456", OTHER)
    p.monitor_admin.add_player("123", OTHER)
    p.monitor_admin.remove_player("123", SID, successor="456")
    assert "123" not in p.running_groups
    assert p.push_groups[OTHER] == ["123"] and p.notify_sessions["123"]


@pytest.mark.asyncio
async def test_auxiliary_auth_diagnostic():
    c = Client()
    c.configure("a,b")
    await pooled_get(c, NS(get=AsyncMock(return_value=httpx.Response(403))), "https://example.invalid", {}, "vanity")
    first, second = status_key_report(c)["keys"]
    assert first["auxiliary_error"] == "auth" and first["cooldown_seconds"]
    assert not first["failures"] and not second["cooldown_seconds"]


@pytest.mark.asyncio
async def test_cache_bound_and_idle_expiration():
    cache = AsyncTTLCache(capacity=8)
    for i in range(100):
        await cache.get_or_create(("heatmap", i), .05, lambda: asyncio.sleep(0, result=True))
    await asyncio.sleep(.001)
    assert 0 < len(cache._values) <= 8
    await asyncio.sleep(.1)
    assert not cache._values and cache._expiry is None
