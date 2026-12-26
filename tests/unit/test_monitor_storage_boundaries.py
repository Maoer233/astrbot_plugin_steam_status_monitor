"""Offline regression for real store, service, Dashboard and lifecycle boundaries."""
import asyncio
import base64
from datetime import datetime
import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.application.services.monitor_health import build_monitor_health
from src.application.services.polling_tracking import PollingTrackingMixin
from src.infrastructure.clients.status_keys import probe_status_key, status_key_report
from src.infrastructure.persistence.monitor_backup_store import MonitorBackupStore
from src.infrastructure.persistence.monitor_write import MonitorWriteError
from src.plugin.runtime_config import apply_hot_update, validated_patch
from tests.unit.test_monitor_backup_api import backups
from tests.unit.test_poll_diagnostics import Monitor
from tests.unit.test_shell_import import SID, OTHER, SESSION, Plugin, WebAdminAPI, read, write, request, Config
from tests.unit.test_monitor_management_flows import configured, manage
from tests.unit.test_status_keys import Client


@pytest.mark.parametrize("raw", ["{", "[]", '{"123":[],"123":[]}', '{"123":"invalid"}'])
@pytest.mark.asyncio
async def test_group_read_error_never_reclassifies_all_routes_as_orphans(tmp_path, raw):
    p = configured(tmp_path)
    root = Path(p.data_dir)
    routes = (root / "push_groups.json").read_bytes()
    path = root / "steam_groups.json"
    path.write_text(raw)
    p._load_group_steam_ids()
    assert p.group_steam_ids["123"] == [SID]
    assert {"code": "storage_readonly"} in build_monitor_health(p, {})["issues"]
    await manage(WebAdminAPI(p), "repair", expected=409)
    with pytest.raises(MonitorWriteError):
        p.monitor_admin.add_player("123", OTHER)
    assert OTHER not in p.group_steam_ids["123"]
    assert (root / "push_groups.json").read_bytes() == routes and path.read_text() == raw


@pytest.mark.asyncio
async def test_repair_protects_invalid_graph_and_refuses_drift(tmp_path):
    p = configured(tmp_path)
    api = WebAdminAPI(p)
    root = Path(p.data_dir)
    p.push_groups[OTHER] = ["789"]
    p._save_push_groups()
    path = root / "push_groups.json"
    raw = path.read_bytes()
    ticket = await manage(api, "repair")
    path.write_text("{}")
    await manage(api, "repair", expected=500, confirmed=True, token=ticket["token"])
    assert path.read_text() == "{}" and OTHER in p.push_groups
    path.write_bytes(raw)
    p._load_push_groups()
    ticket = await manage(api, "repair")
    result = await manage(api, "repair", confirmed=True, token=ticket["token"])
    protected = read(root / result["protection"])
    assert base64.b64decode(protected["push_groups.json"]) == raw and OTHER not in read(path)


@pytest.mark.asyncio
async def test_partial_account_directory_not_unique(tmp_path):
    p = configured(tmp_path)
    del p.notify_sessions["123"]
    p._save_notify_session()
    p.context.platform_manager.platform_insts.append(
        NS(meta=lambda: NS(id="other"), get_group_list=AsyncMock(return_value=[{}])))
    result = await manage(WebAdminAPI(p), "repair")
    assert result == {"lines": [], "token": None}


@pytest.mark.asyncio
async def test_delivery_preview_rechecks_live_account_and_membership(tmp_path):
    p = configured(tmp_path)
    api = WebAdminAPI(p)
    raw = json.dumps((await manage(api, "export"))["file"])
    p.rank_push_groups = []
    preview = await manage(api, "delivery", raw=raw)
    assert "bot" in str(preview["lines"])
    bot = p.context.platform_manager.platform_insts[0]
    bot.get_group_list.return_value = []
    await manage(api, "delivery", raw=raw, token=preview["token"], confirmed=True, expected=409)
    bot.get_group_list.return_value = [{"group_id": "123"}]
    await manage(api, "delivery", raw=raw, token=preview["token"], confirmed=True, expected=409)
    bot.meta = lambda: NS(id="another")
    p.notify_sessions["123"] = "another:GroupMessage:0_123"
    p._save_notify_session()
    await manage(api, "delivery", raw=raw, expected=409)
    assert not p.rank_push_groups


def test_conflict_skips_state_and_bare_mapping_until_fixed(tmp_path):
    old, new = tmp_path / "steam_status_monitor", tmp_path / "steam_status_monitor_V3"
    old.mkdir()
    new.mkdir()
    write(old / "steam_groups.json", {"123": [SID], "456": [OTHER]})
    write(old / "notify_sessions.json", {"123": SESSION})
    write(old / "group_123_states.json", {SID: {"gameid": "5"}})
    write(new / "notify_sessions.json", {"123": "another:GroupMessage:0_123"})
    write(tmp_path / "target.json", {"steam_group_mapping": [SID + "|123"]})
    assert Plugin(tmp_path).group_steam_ids == {"456": [OTHER]}
    assert not (new / ".shell_data_done").exists() and not (new / "group_123_states.json").exists()
    write(new / "notify_sessions.json", {"123": "bot:GroupMessage:0_123"})
    assert Plugin(tmp_path).group_steam_ids["123"] == [SID]
    assert (new / ".shell_data_done").exists() and (new / "group_123_states.json").is_file()


@pytest.mark.asyncio
async def test_rank_unreadable_no_overwrite(tmp_path):
    p = configured(tmp_path)
    p._save_rank_push_groups()
    path = Path(p.data_dir) / "rank_push_groups.json"
    path.write_text("{")
    p._load_rank_push_groups()
    response = await WebAdminAPI(p)._api_push_group_add(request({"group_id": "456"}))
    assert response.status_code == 500 and path.read_text() == "{" and p.rank_push_groups == ["123"]


@pytest.mark.asyncio
async def test_cli_web_backup_same_intervals_and_resume(tmp_path):
    p = configured(tmp_path)
    p.running_groups.clear()
    p.API_KEY = ""
    p.config.update(steam_api_key="", smart_poll_intervals="1,3,5")
    assert apply_hot_update(p, "steam_api_key", "fixture")[0]
    assert p.running_groups == {"123"}
    assert apply_hot_update(p, "smart_poll_intervals", "9,12,15")[0]
    api = WebAdminAPI(p)
    response = await api._api_settings_update(request({"smart_poll_intervals": "9,12,15"}))
    assert response.status_code == 200 and p.smart_poll_intervals == [9, 12, 15, 10, 20, 30]
    raw = json.dumps((await manage(api, "export"))["file"])
    assert not (await manage(api, "settings", raw=raw))["lines"]
    with pytest.raises(ValueError):
        validated_patch({"smart_poll_intervals": "1,0,3"})
    assert apply_hot_update(p, "steam_api_key", "")[0] and not p.running_groups


@pytest.mark.asyncio
async def test_owned_busy_cancel_releases_probe_slot():
    c = Client()
    c.configure("fixture")
    started = asyncio.Event()

    async def block(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    with patch("src.infrastructure.clients.steam.httpx.AsyncClient") as client:
        client.return_value.__aenter__.return_value.get = block
        task = asyncio.create_task(c.fetch_owned_games(SID))
        await asyncio.wait_for(started.wait(), timeout=3)
        try:
            report = status_key_report(c)
            assert report["keys"][0]["in_flight"] == 1
            assert await probe_status_key(c, 1, report["revision"]) == "busy"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert status_key_report(c)["keys"][0]["in_flight"] == 0


@pytest.mark.parametrize("change", ["disable", "switch"])
@pytest.mark.asyncio
async def test_scope_changed_is_not_success_or_transport_failure(change):
    p = Monitor()
    p._poll_failure_streak = 2

    async def fetch(*args, **kwargs):
        if change == "disable":
            p.running_groups.clear()
        else:
            p.group_steam_ids["main"] = []
        return {"private-sid": {"name": "test", "personastate": 1}}

    p._fetch_statuses_while_ticking = fetch
    _, result = await p.manual_poll(steam_id="private-sid")
    assert result["received"] == 1 and result["processed"] == 0 and result["outcome"] != "success"
    assert result["reasons"] == ["scope_changed"] and p._poll_failure_streak == 2
    p.session_service.handle.assert_not_awaited()


def test_backup_retry_bounded_and_status(tmp_path):
    p = configured(tmp_path)
    p.config["daily_monitor_backups"] = 1
    with patch.object(MonitorBackupStore, "daily", side_effect=[PermissionError(), None]) as daily:
        for _ in range(5):
            PollingTrackingMixin._schedule_backup(p, datetime(2026, 1, 1))
        assert daily.call_count == 2 and p._backup_status["state"] == "ok"
    with patch.object(MonitorBackupStore, "daily", side_effect=OSError()) as daily:
        for _ in range(5):
            PollingTrackingMixin._schedule_backup(p, datetime(2026, 1, 2))
        assert daily.call_count == 3 and p._backup_status["state"] == "failed"
        assert p._backup_status["day"] == "2026-01-02" and "latest" not in p._backup_status


def test_cleanup_debt_retried_without_republishing(tmp_path):
    p = backups.__wrapped__(tmp_path).plugin
    store = MonitorBackupStore(tmp_path)
    store.daily(p, "2026-01-01", 1)
    old = store.list_backups(max_group_size=3)[0]["id"]
    with patch.object(Path, "unlink", side_effect=PermissionError()):
        with pytest.raises(PermissionError):
            store.daily(p, "2026-01-02", 1)
    ids = read(tmp_path / ".daily-monitor.json")["ids"]
    assert ids[1:] == [old]
    store.daily(p, "2026-01-02", 1)
    assert [row["id"] for row in store.list_backups(max_group_size=3)] == ids[:1]


def test_recover_after_publish_before_index_commit(tmp_path, monkeypatch):
    from src.infrastructure.persistence import monitor_backup_store as storage
    p = backups.__wrapped__(tmp_path).plugin
    store = MonitorBackupStore(tmp_path)
    atomic = storage._atomic_write

    def interrupt(path, data):
        if path.name == ".daily-monitor.json" and "pending" not in json.loads(data):
            raise PermissionError
        atomic(path, data)

    with monkeypatch.context() as m:
        m.setattr(storage, "_atomic_write", interrupt)
        with pytest.raises(PermissionError):
            store.daily(p, "2026-01-01", 1)
    first = store.list_backups(max_group_size=3)
    store.daily(p, "2026-01-01", 1)
    assert len(first) == 1 and store.list_backups(max_group_size=3) == first


@pytest.mark.asyncio
async def test_real_plugin_migrate_unload_and_reload_offline(tmp_path, monkeypatch):
    from src.plugin.steam_status_monitor import SteamStatusMonitorV3
    from src.infrastructure.persistence import data_dir

    old, new = tmp_path / "steam_status_monitor", tmp_path / "steam_status_monitor_V3"
    old.mkdir()
    new.mkdir()
    monkeypatch.setattr(data_dir, "ensure_plugin_data_dir", lambda: new)
    write(old / "steam_groups.json", {"123": [SID]})
    write(old / "notify_sessions.json", {"123": SESSION})
    write(tmp_path / "steam_status_monitor_shell_config.json", {"steam_api_key": ["one", "two"]})
    context = NS(register_web_api=Mock())
    for _ in range(2):
        cfg = Config(read(tmp_path / "target.json"))
        cfg.config_path = tmp_path / "target.json"
        cfg["font_download_enabled"] = False
        p = SteamStatusMonitorV3(context, cfg)
        try:
            assert p.group_steam_ids["123"] == [SID] and p.running_groups == {"123"}
            assert p.steam_api_keys == ["one", "two"] and context.register_web_api.called
        finally:
            await p.terminate()
        assert p._rank_loop_task.done() and p._poll_loop_task.done() and p._owned_games_task.done()


@pytest.mark.parametrize("name", ["playing_sessions.json", "play_records.json", "session_records.json",
                                  "group_123_states.json", "presence_online_since.json"])
@pytest.mark.asyncio
async def test_corrupt_runtime_file_survives_unload(tmp_path, monkeypatch, name):
    from src.plugin.steam_status_monitor import SteamStatusMonitorV3
    from src.infrastructure.persistence import data_dir

    monkeypatch.setattr(data_dir, "ensure_plugin_data_dir", lambda: tmp_path)
    write(tmp_path / "steam_groups.json", {"123": [SID]})
    (tmp_path / name).write_bytes(b"{")
    p = SteamStatusMonitorV3(NS(register_web_api=Mock()), {"font_download_enabled": False})
    await p.terminate()
    assert name in p._storage_errors
    assert (tmp_path / name).read_bytes() == b"{"


@pytest.mark.asyncio
async def test_invalid_key_input_preserves_pool(tmp_path):
    p = configured(tmp_path)
    api = WebAdminAPI(p)
    saved = dict(p.config)
    for bad in [True, None, ["valid", 42]]:
        response = await api._api_settings_update(request({"steam_api_key": bad}))
        assert response.status_code == 400 and dict(p.config) == saved


@pytest.mark.asyncio
async def test_health_reports_external_change_without_write(tmp_path):
    p = configured(tmp_path)
    path = Path(p.data_dir) / "steam_groups.json"
    path.write_bytes(b"{}")
    result = await WebAdminAPI(p)._api_groups_health(NS(username="admin", query={}))
    assert {"code": "storage_readonly"} in json.loads(result.body)["issues"]
    assert path.read_bytes() == b"{}" and SID in p.group_steam_ids["123"]
