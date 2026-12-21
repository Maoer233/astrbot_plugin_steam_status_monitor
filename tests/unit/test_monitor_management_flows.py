"""Cross-service regressions for management and polling."""
import json
from datetime import datetime
from unittest.mock import AsyncMock, Mock

import pytest

from src.application.services.polling_tracking import PollingTrackingMixin
from src.plugin.runtime_config import apply_hot_update
from tests.unit.test_shell_import import OTHER, WebAdminAPI, deletion_plugin, request


@pytest.mark.asyncio
async def test_capacity_matching_reassigns_first_choice(tmp_path):
    p = deletion_plugin(tmp_path)
    ids = [str(int(OTHER) + i) for i in range(3)]
    p.max_group_size = 1
    p.running_groups.clear()
    p.group_steam_ids.clear()
    p.push_groups.clear()
    owners = ["121", "122", "123"]
    for gid, sid in zip(owners, ids):
        p.notify_sessions[gid] = "bot:GroupMessage:0_" + gid
        p.group_steam_ids[gid] = [sid]
        p.push_groups[sid] = ["456", "789" if sid == ids[0] else "999"]
    response = await WebAdminAPI(p)._api_groups_delete_batch(request({"group_ids": owners, "steamids": ids}))
    assert response.status_code == 200
    promoted = json.loads(response.body)["promoted"]
    assert promoted[ids[0]] == "789" and set(promoted.values()) == {"456", "789", "999"}


@pytest.mark.asyncio
async def test_rank_late_wakeup_once_and_reload(tmp_path):
    p = deletion_plugin(tmp_path)
    p.rank_push_groups, p.rank_push_all = ["123"], False
    p.ranking_service = Mock()
    p.ranking_service.day_key.return_value = "2026-01-01"
    p.rank_view = Mock(push_daily=AsyncMock())
    p.rank_view.scheduled_targets.return_value = {("123","123"): "session"}
    p._last_rank_push_date = None
    for minute in (31, 32):
        PollingTrackingMixin._schedule_daily_rank(p, datetime(2026, 1, 2, 8, minute))
        p._last_rank_push_date = None
        p._load_rank_push_groups()
    assert p.rank_view.push_daily.call_count == 1


@pytest.mark.asyncio
async def test_rank_orphans_visible_and_write_rollback(tmp_path, monkeypatch):
    p = deletion_plugin(tmp_path)
    p.rank_push_groups, p.rank_push_all = ["123"], False
    p._save_rank_push_groups()
    p.monitor_admin.remove_group("123")
    api = WebAdminAPI(p)
    data = json.loads((await api._api_push_settings(None)).body)
    assert "123" in data["all_groups"] and "123" in data["orphan_groups"]
    monkeypatch.setattr(p, "_save_rank_push_groups", Mock(side_effect=PermissionError()))
    for action, args in [(api._api_push_group_add, {"group_id": "456"}),
                         (api._api_push_group_remove, {"group_id": "123"}),
                         (api._api_push_rank_scope, {"scope": "global"})]:
        assert (await action(request(args))).status_code == 500
        assert p.rank_push_groups == ["123"] and not p.rank_push_all


def test_cli_live_settings_rollback(tmp_path):
    p = deletion_plugin(tmp_path)
    p.config.update(max_group_size=20, detailed_poll_log=True)
    p.detailed_poll_log = True
    assert apply_hot_update(p, "max_group_size", "30")[0] and p.max_group_size == 30
    assert apply_hot_update(p, "detailed_poll_log", "false")[0] and p.detailed_poll_log is False
    p.config.save_config = Mock(return_value=False)
    assert not apply_hot_update(p, "max_group_size", "40")[0]
    assert p.config["max_group_size"] == p.max_group_size == 30


@pytest.mark.asyncio
async def test_mapping_session_conflict_before_write(tmp_path):
    p = deletion_plugin(tmp_path)
    response = await WebAdminAPI(p)._api_settings_update(request({
        "steam_group_mapping": [OTHER + "|second:GroupMessage:0_123"]}))
    assert response.status_code == 409
    assert OTHER not in p.group_steam_ids["123"] and not p.config.get("steam_group_mapping")


def configured(tmp_path):
    from tests.unit.test_shell_import import joined_platform
    p = deletion_plugin(tmp_path)
    joined_platform(p, "123").get_group_list.return_value.extend({"group_id": g} for g in ("456", "789", "999"))
    p.config.update(steam_api_key="not-for-export", max_group_size=20)
    p.group_achievement_enabled = {}
    p.rank_push_groups, p.rank_push_all = ["123"], False
    p._load_notification_overrides()
    return p


async def manage(api, kind, user="test", expected=200, **data):
    req = request({"kind": kind, **data})
    req.username = user
    r = await api._api_maintenance(req)
    assert r.status_code == expected, r.body
    return json.loads(r.body)


@pytest.mark.asyncio
async def test_repair_fresh_bound_and_no_implicit_primary(tmp_path):
    p = configured(tmp_path)
    p.push_groups[OTHER] = ["789"]
    p.push_groups[next(iter(p.push_groups))].extend(["456", "123"])
    api = WebAdminAPI(p)
    await manage(api, "repair", user=None, expected=401)
    p._save_push_groups()
    first = await manage(api, "repair")
    assert first["lines"] and OTHER in p.push_groups
    await manage(api, "repair", user="unrelated", token=first["token"], confirmed=True, expected=409)
    p.push_groups[OTHER].append("456")
    p._save_push_groups()
    await manage(api, "repair", token=first["token"], confirmed=True, expected=409)
    second = await manage(api, "repair")
    await manage(api, "repair", token=second["token"], confirmed=True)
    assert list(p.push_groups.values()) == [["456", "789", "999"]]
    assert not (await manage(api, "repair"))["lines"]
    assert (await manage(api, "history"))["history"][0]["action"] == "分发"


@pytest.mark.asyncio
async def test_config_round_trip_replay_drift_and_secret_exclusion(tmp_path):
    p = configured(tmp_path)
    api = WebAdminAPI(p)
    p.notification_overrides = {"123": {"types": {"start": False}}}
    raw = json.dumps((await manage(api, "export"))["file"])
    assert "not-for-export" not in raw and "steam_api_key" not in raw
    p.rank_push_groups = ["456"]
    p.notification_overrides = {}
    p.config["max_group_size"] = p.max_group_size = 42
    await manage(api, "delivery", raw=raw.replace("123", "555"), expected=409)
    preview = await manage(api, "delivery", raw=raw)
    assert preview["lines"] and p.rank_push_groups == ["456"]
    await manage(api, "delivery", raw=raw, confirmed=True, token=preview["token"])
    p._load_notification_overrides()
    p._load_rank_push_groups()
    assert p.notification_overrides["123"]["types"]["start"] is False
    assert p.rank_push_groups == ["123"] and p.max_group_size == 42
    await manage(api, "delivery", raw=raw, confirmed=True, token=preview["token"], expected=409)
    preview = await manage(api, "settings", raw=raw)
    await manage(api, "settings", raw=raw, confirmed=True, token=preview["token"])
    assert p.max_group_size == 20 and p.config["steam_api_key"] == "not-for-export"


@pytest.mark.asyncio
async def test_delivery_restore_atomic_failure(tmp_path, monkeypatch):
    p = configured(tmp_path)
    api = WebAdminAPI(p)
    raw = json.dumps((await manage(api, "export"))["file"])
    p.rank_push_groups = ["456"]
    preview = await manage(api, "delivery", raw=raw)
    monkeypatch.setattr(p, "_save_notification_overrides", Mock(side_effect=PermissionError()))
    await manage(api, "delivery", raw=raw, confirmed=True, token=preview["token"], expected=500)
    assert p.rank_push_groups == ["456"]


@pytest.mark.asyncio
async def test_import_validated_offline_snapshot_rotation(tmp_path):
    from tests.unit.test_monitor_backup_api import backups
    from src.infrastructure.persistence.monitor_backup_store import MonitorBackupStore
    case = backups.__wrapped__(tmp_path)
    store = MonitorBackupStore(tmp_path)
    store.daily(case.plugin, "2026-01-01", 1)
    store.daily(case.plugin, "2026-01-01", 1)
    item, = store.list_backups(max_group_size=3)
    raw = json.dumps((await manage(case.api, "download", id=item["id"]))["file"])
    await manage(case.api, "upload", raw=raw.replace("456", "999"), expected=409)
    imported = (await manage(case.api, "upload", raw=raw))["backup"]
    store.daily(case.plugin, "2026-01-02", 1)
    remaining = store.list_backups(max_group_size=3)
    assert len(remaining) == 2 and imported in remaining and item not in remaining


@pytest.mark.asyncio
async def test_optional_health_suggestions_and_live_notification_sources(tmp_path):
    from types import SimpleNamespace
    from tests.unit.test_shell_import import SID

    p = configured(tmp_path)
    p.group_monitor_enabled["123"] = False
    p.notification_overrides = {"456": {"players": {SID: {"types": {"start": False}}}}}
    p.manual_poll_wait = lambda: 10
    api = WebAdminAPI(p)
    req = SimpleNamespace(username="admin", query={"suggest": "1"})
    response = await api._api_groups_health(req)
    assert json.loads(response.body)["suggestions"][0]["target"] == "456"
    req.query = {"steamid": SID}
    response = await api._api_player_poll(req)
    view = json.loads(response.body)
    assert view["policies"]["123"]["start"]["enabled"] is True
    assert view["policies"]["456"]["start"]["source"] == "player"
    assert view["policies"]["456"]["start"]["allowed"] is False
    req.username = None
    assert (await api._api_player_poll(req)).status_code == 401


@pytest.mark.asyncio
async def test_rotation_failure_does_not_override_manual_backup(tmp_path):
    from tests.unit.test_monitor_backup_api import backups
    from src.infrastructure.persistence.monitor_backup_store import MonitorBackupStore
    from src.application.services.monitor_backup import MonitorBackupError, project_monitor_payload

    case = backups.__wrapped__(tmp_path)
    store = MonitorBackupStore(tmp_path)
    manual = store.create(project_monitor_payload(case.plugin), max_group_size=3)
    (tmp_path / ".daily-monitor.json").write_text('{"ids":["../bad"]}')
    with pytest.raises(MonitorBackupError):
        store.daily(case.plugin, "2026-01-03", 1)
    assert store.list_backups(max_group_size=3) == [manual]
