"""Isolated disk failures: never touch a live plugin directory."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.application.services.monitor_control import MonitorControlService
from src.application.services.session_service import SessionService
from src.domain.monitoring.session import PlayingSession
from src.presentation.commands.monitor import addid, clear_groupids
from src.presentation.web.admin_api import WebAdminAPI
from .test_shell_import import OTHER, SESSION, SID, Plugin, deletion_plugin, joined_platform, request


def files(plugin):
    return {f.name: f.read_bytes() for f in Path(plugin.data_dir).iterdir() if f.is_file()}


def playing_plugin(tmp_path):
    p = deletion_plugin(tmp_path)
    p.session_service = p._session_service = SessionService(p)
    del p._save_persistent_data, p._save_group_switches, p._save_bind_data
    p.playing_sessions["123", SID] = PlayingSession(SID, "42", 101, "playing", "123")
    p.group_last_states["123"] = {SID: {"gameid": "42"}}
    p._session_meta = {("123", SID): {"game_name": "test"}}
    p.next_poll_time["123"] = {SID: 201}
    p._save_group_steam_ids()
    p._save_persistent_data(force=True)
    return p


def fail_replace(filename):
    replace = os.replace

    def failing(src, dst):
        if Path(dst).name == filename:
            raise PermissionError("private path")
        return replace(src, dst)

    return patch("os.replace", side_effect=failing)


@pytest.mark.parametrize("target", ["steam_groups.json", ".shell_mapping.json"])
def test_shell_progress_commits_with_relations_or_retries(tmp_path, target):
    from src.infrastructure.persistence.monitor_write import MonitorWriteError
    from src.plugin.shell_import import import_rows

    p = Plugin(tmp_path)
    legacy = [f"{SID}|123", f"{OTHER}|123"]
    p.max_group_size = 1
    assert not import_rows(p, legacy)
    before = files(p)
    p.max_group_size = 2
    with fail_replace(target), pytest.raises(MonitorWriteError):
        import_rows(p, legacy)
    assert files(p) == before
    assert p.group_steam_ids == {"123": [SID]}

    restored = Plugin(tmp_path)
    with patch.object(restored.monitor_admin, "add_player", wraps=restored.monitor_admin.add_player) as add:
        assert import_rows(restored, legacy)
        add.assert_called_once_with("123", OTHER)
    assert Plugin(tmp_path).group_steam_ids == {"123": [SID, OTHER]}


def assert_original(p):
    assert p.monitor_admin.primary_group_of(SID) == "123"
    assert p.push_groups == {SID: ["456", "789", "999"]}
    assert p.notify_sessions["123"] == "bot:GroupMessage:0_123"
    assert p.group_last_states["123"][SID] == {"gameid": "42"}
    assert p.session_service.get("123", SID).started_at == 101
    assert p.session_service.get("456", SID) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["push_groups.json", "playing_sessions.json", "notify_sessions.json"])
async def test_failed_clear_restores_memory_disk_and_reload(tmp_path, target):
    p = playing_plugin(tmp_path)
    task = Mock()
    task.done.return_value = False
    p.achievement_poll_tasks = {("123", SID, "42"): task}
    p.achievement_periodic_check = AsyncMock()
    p.owned_games = Mock()
    before = files(p)
    with fail_replace(target):
        response = await WebAdminAPI(p)._api_groups_delete_group(request({"group_id": "123"}))
    assert response.status_code == 500
    message = json.loads(response.body)["error"]
    assert "保存失败" in message and "private path" not in message
    assert files(p) == before
    assert_original(p)
    assert p.next_poll_time == {"123": {SID: 201}}
    assert p.running_groups == {"123", "456"}
    task.cancel.assert_not_called()
    assert p.achievement_poll_tasks["123", SID, "42"] is task
    p.owned_games.prune_orphans.assert_not_called()
    restored = Plugin(tmp_path)
    restored.session_service = SessionService(restored)
    restored._load_persistent_data()
    assert_original(restored)


@pytest.mark.asyncio
async def test_add_batch_saves_each_relation_once_and_reports_binding_failure(tmp_path):
    p = Plugin(tmp_path)
    p.resolve_steam_input = AsyncMock(side_effect=lambda raw: raw)
    p._bind_data = {}
    api = WebAdminAPI(p)
    payload = {"group_ids": [SESSION, "bot:GroupMessage:0_456"],
               "text": f"{SID} 100 first\n{OTHER} 101 second"}
    with fail_replace("bind_data.json"):
        response = await api._api_groups_import_batch(request(payload))
    assert response.status_code == 500
    assert not p.group_steam_ids and not p.push_groups and not p.notify_sessions and not p._bind_data
    assert not files(p)
    with patch("os.replace", wraps=os.replace) as replace:
        response = await api._api_groups_import_batch(request(payload))
    assert json.loads(response.body)["imported"] == 4
    destinations = [Path(call.args[1]).name for call in replace.call_args_list]
    for filename in ("steam_groups.json", "push_groups.json", "notify_sessions.json", "bind_data.json"):
        assert destinations.count(filename) == 1
    restored = Plugin(tmp_path)
    restored._load_bind_data()
    assert restored.group_steam_ids == {"123": [SID, OTHER], "456": []}
    assert restored.push_groups == {SID: ["456"], OTHER: ["456"]}
    assert restored._bind_data == p._bind_data and len(restored._bind_data) == 2


@pytest.mark.asyncio
async def test_mixed_batch_failure_does_not_leave_added_route(tmp_path):
    p = playing_plugin(tmp_path)
    joined_platform(p, "555")
    before = files(p)
    payload = {
        "group_ids": ["123"], "steamids": [SID], "per_player": {SID: ["123"]},
        "snapshot": {SID: {"primary": "123", "routes": ["456", "789", "999"]}},
        "additions": {"555": {"platform": "bot", "players": [SID]}},
        "preferred": {SID: "555"},
    }
    with fail_replace("steam_groups.json"):
        response = await WebAdminAPI(p)._api_groups_change_batch(request(payload))
    assert response.status_code == 500
    assert_original(p)
    assert "555" not in p.notify_sessions
    assert files(p) == before


@pytest.mark.asyncio
async def test_command_reports_save_failure_and_retains_relations(tmp_path):
    p = playing_plugin(tmp_path)
    event = Mock()
    event.plain_result.side_effect = lambda message: message
    before = files(p)
    with patch.object(p, "_save_push_groups", side_effect=OSError("private path")):
        messages = [message async for message in clear_groupids(p, event, "123")]
    assert len(messages) == 1 and "保存失败" in messages[0] and "private path" not in messages[0]
    assert files(p) == before
    assert_original(p)


def test_single_save_serialization_failure_leaves_valid_original(tmp_path):
    p = Plugin(tmp_path)
    p.monitor_admin.add_player("123", SID)
    before = files(p)
    p.group_steam_ids["123"].append(object())
    with pytest.raises(OSError, match="保存失败"):
        p._save_group_steam_ids()
    assert files(p) == before
    assert Plugin(tmp_path).group_steam_ids == {"123": [SID]}


@pytest.mark.asyncio
async def test_interrupted_rollback_blocks_new_edits_until_reload(tmp_path):
    p = playing_plugin(tmp_path)
    before = files(p)
    replace = os.replace
    first = None

    def interrupt(src, dst):
        nonlocal first
        if Path(dst).name.startswith("."):
            return replace(src, dst)
        if first is None:
            first = Path(dst)
            return replace(src, dst)
        # Both the next replacement and restoration of the first one fail.
        raise PermissionError("offline")

    with patch("os.replace", side_effect=interrupt):
        response = await WebAdminAPI(p)._api_groups_delete_group(request({"group_id": "123"}))
    assert response.status_code == 500 and "重载" in json.loads(response.body)["error"]
    assert first is not None and first.read_bytes() != before.get(first.name)
    assert_original(p)
    with pytest.raises(OSError, match="重载"):
        p.monitor_admin.add_player("123", OTHER)
    assert p.group_steam_ids["123"] == [SID]
    restored = Plugin(tmp_path)
    restored.session_service = SessionService(restored)
    restored._load_persistent_data()
    assert_original(restored)
    assert files(restored) == before


@pytest.mark.asyncio
async def test_batch_delete_flushes_once_and_clears_retired_state_on_reload(tmp_path):
    p = playing_plugin(tmp_path)
    p.monitor_admin.add_player("123", OTHER)
    p.monitor_admin.add_player("789", OTHER)
    payload = {"group_ids": ["123", "999"], "steamids": [SID, OTHER]}
    with patch.object(p, "_save_group_steam_ids", wraps=p._save_group_steam_ids) as groups, \
            patch.object(p, "_save_push_groups", wraps=p._save_push_groups) as routes, \
            patch.object(p, "_save_persistent_data", wraps=p._save_persistent_data) as states:
        response = await WebAdminAPI(p)._api_groups_delete_batch(request(payload))
    assert json.loads(response.body)["promoted"] == {SID: "456", OTHER: "789"}
    groups.assert_called_once()
    routes.assert_called_once()
    states.assert_called_once_with(force=True)
    assert p.monitor_admin.add_group("123").changed
    restored = Plugin(tmp_path)
    restored.session_service = SessionService(restored)
    restored._load_persistent_data()
    assert not restored.group_last_states.get("123")
    assert restored.group_last_states["456"][SID]["gameid"] == "42"
    assert restored.session_service.get("456", SID).started_at == 101
    assert restored.group_steam_ids["789"] == [OTHER]


@pytest.mark.asyncio
async def test_command_add_batch_restores_switch_and_platform_on_failure(tmp_path):
    p = Plugin(tmp_path)
    p.monitor_control = MonitorControlService(p)
    p.resolve_steam_input = AsyncMock(side_effect=lambda raw: raw)
    p.group_monitor_enabled["123"] = False
    p._save_group_switches()
    before = files(p)
    event = SimpleNamespace(get_group_id=lambda: "123", unified_msg_origin=SESSION,
                            plain_result=lambda text: text)
    with fail_replace("steam_groups.json"):
        messages = [message async for message in addid(p, event, f"{SID},{OTHER}")]
    assert len(messages) == 1 and "保存失败" in messages[0]
    assert p.group_monitor_enabled == {"123": False}
    assert not p.group_steam_ids and not p.notify_sessions and not p.running_groups
    assert p._platform_id is None and files(p) == before


def test_sync_failure_never_replaces_original_or_leaves_temporary_file(tmp_path):
    p = Plugin(tmp_path)
    p.monitor_admin.add_player("123", SID)
    before = files(p)
    with patch("os.fsync", side_effect=OSError("disk full")), pytest.raises(OSError, match="保存失败"):
        p.monitor_admin.add_player("123", OTHER)
    assert p.group_steam_ids == {"123": [SID]}
    assert files(p) == before
