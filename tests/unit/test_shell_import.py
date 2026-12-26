import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.application.services.achievement_tracking import AchievementTrackingMixin
from src.application.services.monitor_admin import MonitorAdminService
from src.application.services.session_service import SessionService
from src.domain.monitoring import MonitorStateStore, StateBackedMonitorMixin
from src.infrastructure.clients.steam import SteamClientMixin, _status_backoff
from src.infrastructure.persistence.plugin_data import PersistenceMixin
from src.plugin.runtime_config import sync_keys
from src.plugin.shell_import import prepare, import_rows, read, write, mapping
from src.presentation.web.admin_api import WebAdminAPI


SID = "76561198123456789"
OTHER = "76561198123456780"
SESSION = "bot:GroupMessage:42_123"


class Config(dict):
    def save_config(self):
        write(self.config_path, self)


class Plugin(StateBackedMonitorMixin, PersistenceMixin, SteamClientMixin):
    def __init__(self, root):
        dest = root / "steam_status_monitor_V3"
        dest.mkdir(exist_ok=True)
        self.data_dir = str(dest)
        self.config = Config(read(root / "target.json"))
        self.config.config_path = root / "target.json"
        rows = prepare(self.config, dest)
        self.max_group_size = self.config.get("max_group_size", 20)
        self.monitor_state = MonitorStateStore()
        self.monitor_admin = MonitorAdminService(self)
        self._load_group_steam_ids()
        self._load_notify_session()
        self._load_push_groups()
        self._platform_id = None
        self.group_monitor_enabled = {}
        self.running_groups = set()
        sync_keys(self)
        import_rows(self, rows)


def request(payload):
    return SimpleNamespace(json=AsyncMock(return_value=payload))


def test_migrate_reload_and_delete(tmp_path):
    old = tmp_path / "steam_status_monitor"
    old.mkdir()
    write(old / "steam_groups.json", {"123": [SID], "456": [SID]})
    write(old / "group_123_states.json", {SID: {"gameid": "42"}})
    source = tmp_path / "astrbot_plugin_steam_status_monitor_shell_config.json"
    write(source, {"steam_api_key": ["one", "two", "one"], "fixed_poll_interval": 25,
                   "steam_group_mapping": [SID + "|" + SESSION], "sgdb_api_key": "old"})
    write(tmp_path / "target.json", {"sgdb_api_key": "keep"})
    p = Plugin(tmp_path)
    assert p.steam_api_keys == ["one", "two"]
    assert p.config["sgdb_api_key"] == "keep"
    assert p.config["fixed_poll_interval"] == 25
    assert p.config["enable_failure_blacklist"] is False
    assert p.group_steam_ids["123"] == [SID]
    assert p.push_groups == {SID: ["456"]}
    assert p.notify_sessions == {"123": SESSION}
    assert read(tmp_path / "steam_status_monitor_V3/group_123_states.json")[SID]["gameid"] == "42"
    p.group_steam_ids.clear()
    p._save_group_steam_ids()
    assert not Plugin(tmp_path).group_steam_ids
    assert read(source)["sgdb_api_key"] == "old"


def test_partial_legacy_migration_retries_only_failed_player_after_deletion(tmp_path):
    old = tmp_path / "steam_status_monitor"
    old.mkdir()
    source = old / "steam_groups.json"
    write(source, {"123": [SID, OTHER]})
    write(tmp_path / "target.json", {"max_group_size": 1})
    live = tmp_path / "steam_status_monitor_V3" / "steam_groups.json"

    p = Plugin(tmp_path)
    assert p.group_steam_ids == {"123": [SID]}
    assert read(live) == {"123": [SID]}
    p.session_service = SessionService(p)
    assert p.monitor_admin.remove_player("123", SID).changed
    assert not read(live).get("123")

    p.config["max_group_size"] = 2
    p.config.save_config()
    restored = Plugin(tmp_path)
    assert restored.max_group_size == 2
    assert restored.group_steam_ids == {"123": [OTHER]}
    assert read(live) == {"123": [OTHER]}
    assert Plugin(tmp_path).group_steam_ids == {"123": [OTHER]}
    assert read(source) == {"123": [SID, OTHER]}


def test_partial_legacy_progress_survives_mapping_edits(tmp_path):
    p = Plugin(tmp_path)
    p.max_group_size = 1
    p.session_service = SessionService(p)
    legacy = [f"{SID}|123", f"{OTHER}|123"]
    p.config["steam_group_mapping"] = [legacy[0]]
    assert not import_rows(p, legacy)
    assert p.monitor_admin.remove_player("123", SID).changed

    p.config["steam_group_mapping"] = []
    assert import_rows(p)
    with patch.object(p.monitor_admin, "add_player", wraps=p.monitor_admin.add_player) as add:
        assert import_rows(p, legacy)
        add.assert_called_once_with("123", OTHER)
    assert p.group_steam_ids == {"123": [OTHER]}

    # Deliberately re-adding a removed config entry is still an explicit import.
    p.max_group_size = 2
    p.config["steam_group_mapping"] = [legacy[0]]
    assert import_rows(p)
    assert p.group_steam_ids == {"123": [OTHER, SID]}


def test_bad_source_retry(tmp_path):
    file = tmp_path / "steam_status_monitor_shell_config.json"
    file.write_text("{")
    with pytest.raises(ValueError):
        Plugin(tmp_path)
    write(file, {"steam_api_keys": ["one", "two"]})
    assert Plugin(tmp_path).API_KEY == "one"
    assert mapping(SID + "|qq:GroupMessage:ABCDEF_123")[1] == "ABCDEF_123"


@pytest.mark.asyncio
async def test_settings_persist_and_quick_import(tmp_path):
    p = Plugin(tmp_path)
    api = WebAdminAPI(p)
    await api._api_settings_update(request({"steam_api_key": "secret1,secret2",
        "steam_group_mapping": [SID + "|" + SESSION], "retry_times": 5,
        "enable_failure_blacklist": False}))
    assert p.API_KEY == "secret1" and p.RETRY_TIMES == 5
    assert p.running_groups == {"123"}
    result = await api._api_settings_get(request({}))
    assert "secret1" not in str(result.body)
    await api._api_settings_update(request({"steam_api_key": "******", "retry_times": 4}))
    assert p.steam_api_keys == ["secret1", "secret2"]
    p.resolve_steam_input = AsyncMock(return_value=OTHER)
    await api._api_groups_import_batch(request({"group_id": "bot:GroupMessage:42_456", "text": OTHER}))
    new = Plugin(tmp_path)
    assert new.config["retry_times"] == 4
    assert new.config["enable_failure_blacklist"] is False
    assert new.notify_sessions["456"] == "bot:GroupMessage:42_456"
    assert new.group_steam_ids["456"] == [OTHER]
    assert new.group_steam_ids["123"] == [SID]


@pytest.mark.asyncio
async def test_advanced_mapping_patch_readback_and_incremental_removal(tmp_path):
    old = f"{SID}|{SESSION}"
    added = f"{OTHER}|456"
    write(tmp_path / "target.json", {"retry_times": 6, "steam_group_mapping": [old]})
    p = Plugin(tmp_path)
    api = WebAdminAPI(p)
    assert json.loads((await api._api_settings_mapping(SimpleNamespace(username="admin"))).body)["steam_group_mapping"] == [old]
    with patch.object(p.monitor_admin, "add_player", wraps=p.monitor_admin.add_player) as add:
        result = await api._api_settings_update(request({"steam_group_mapping": [old, added]}))
        assert json.loads(result.body)["ok"]
        add.assert_called_once_with("456", OTHER)
    result = await api._api_settings_update(request({"steam_group_mapping": []}))
    assert json.loads(result.body)["ok"]
    settings = json.loads((await api._api_settings_mapping(SimpleNamespace(username="admin"))).body)
    assert settings["steam_group_mapping"] == []
    assert json.loads((await api._api_settings_get(request({}))).body)["retry_times"] == 6
    restored = Plugin(tmp_path)
    assert restored.config["steam_group_mapping"] == []
    assert restored.group_steam_ids == {"123": [SID], "456": [OTHER]}
    assert restored.notify_sessions["123"] == SESSION


@pytest.mark.asyncio
async def test_advanced_mapping_save_failure_preserves_config_and_relations(tmp_path):
    old = f"{SID}|123"
    write(tmp_path / "target.json", {"steam_group_mapping": [old]})
    p = Plugin(tmp_path)
    api = WebAdminAPI(p)
    with patch.object(p.config, "save_config", side_effect=OSError()):
        result = await api._api_settings_update(request({"steam_group_mapping": [f"{OTHER}|456"]}))
    assert result.status_code == 500
    current = json.loads((await api._api_settings_mapping(SimpleNamespace(username="admin"))).body)
    assert current["steam_group_mapping"] == [old]
    restored = Plugin(tmp_path)
    assert restored.config["steam_group_mapping"] == [old]
    assert p.group_steam_ids == restored.group_steam_ids == {"123": [SID]}


@pytest.mark.asyncio
async def test_invalid_mapping_and_write_failure(tmp_path):
    p = Plugin(tmp_path)
    api = WebAdminAPI(p)
    await api._api_settings_update(request({"retry_times": 8, "steam_group_mapping": ["bad"]}))
    assert not p.config
    p.config.save_config = Mock(side_effect=OSError())
    await api._api_settings_update(request({"steam_api_key": "test", "retry_times": 5}))
    assert not p.config and not p.API_KEY


@pytest.mark.asyncio
async def test_status_rotation(tmp_path, monkeypatch):
    p = Plugin(tmp_path)
    p.config.update(steam_api_key="a,b")
    sync_keys(p)
    p.STEAM_API_BASE = "https://example.invalid"
    p.proxy = None
    now = 0

    async def advance(_delay):
        nonlocal now
        now += 1

    monkeypatch.setattr("src.infrastructure.clients.status_keys.monotonic", lambda: now)
    get = AsyncMock(side_effect=[
        Mock(status_code=429, headers={"Retry-After": "2"}), Mock(status_code=200, json=lambda: {"response": {}}),
        Mock(status_code=200, json=lambda: {"response": {"players": [{"steamid": SID}]}})])
    with patch("src.infrastructure.clients.steam.httpx.AsyncClient") as client, patch("asyncio.sleep", advance):
        client.return_value.__aenter__.return_value.get = get
        assert SID in await p.fetch_player_statuses_batch([SID], retry=3)
    assert [call.args[0].split("?key=")[1][0] for call in get.await_args_list] == ["a", "b", "a"]


def test_start_dedup_and_failure_blacklist():
    service = SessionService(None)
    session = SimpleNamespace(group_id="123", sid=SID, gameid="42")
    with patch("src.application.services.session_service.time.monotonic", side_effect=[0, 9, 10]):
        assert not service._duplicate_start(session)
        assert service._duplicate_start(session)
        assert not service._duplicate_start(session)
    owner = SimpleNamespace(config={"enable_failure_blacklist": False}, achievement_monitor=Mock())
    assert not AchievementTrackingMixin._blacklist_game(owner, "42")
    owner.achievement_monitor.add_to_blacklist.assert_not_called()


def test_retry_after_and_large_group(tmp_path):
    response = SimpleNamespace(status_code=429, headers={"Retry-After": "7"})
    assert _status_backoff(response, 1) == 7
    response.headers["Retry-After"] = "Thu, 01 Jan 1970 00:01:00 GMT"
    with patch("src.infrastructure.clients.steam.time.time", return_value=50):
        assert _status_backoff(response, 1) == 10
    old = tmp_path / "steam_status_monitor"
    old.mkdir()
    players = [str(int(SID) + i) for i in range(25)]
    write(old / "steam_groups.json", {"123": players})
    p = Plugin(tmp_path)
    assert p.group_steam_ids["123"] == players
    assert p.max_group_size == 25


@pytest.mark.asyncio
async def test_staged_import_keeps_line_numbers_and_complete_nickname(tmp_path):
    p = Plugin(tmp_path)
    p._bind_data = {}
    p.resolve_steam_input = AsyncMock(side_effect=lambda raw: raw)
    payload = {"group_ids": [SESSION],
               "text": f"# comment\n{SID} openid first player\n\nbad\n{SID} other ignored"}
    response = await WebAdminAPI(p)._api_groups_import_batch(request(payload))
    result = json.loads(response.body)
    assert result["imported"] == result["groups"]["123"]["primary"] == 1
    assert len(result["errors"]) == 1 and "第4行" in result["errors"][0]
    assert p.resolve_steam_input.await_count == 2
    restored = Plugin(tmp_path)
    restored._load_bind_data()
    assert restored._bind_data == {"openid": {"sid": SID, "nickname": "first player"}}
    assert restored.notify_sessions["123"] == SESSION


@pytest.mark.asyncio
async def test_multi_group_routes_skip_and_reload(tmp_path):
    from src.application.services.notification_tracking import NotificationTrackingMixin

    p = Plugin(tmp_path)
    p.resolve_steam_input = AsyncMock(side_effect=lambda raw: raw)
    api = WebAdminAPI(p)
    sessions = [SESSION, "bot:GroupMessage:0_456", "bot:GroupMessage:0_789"]
    payload = {"group_ids": [*sessions, SESSION], "text": "\n".join([SID, OTHER, SID])}
    result = json.loads((await api._api_groups_import_batch(request(payload))).body)
    assert (result["primary"], result["push"], result["skipped"]) == (2, 4, 0)
    assert p.resolve_steam_input.await_count == 2
    new = Plugin(tmp_path)
    assert new.group_steam_ids == {"123": [SID, OTHER], "456": [], "789": []}
    assert new.push_groups == {SID: ["456", "789"], OTHER: ["456", "789"]}
    assert NotificationTrackingMixin._get_notify_sessions(new, "123", SID) == sessions
    new.resolve_steam_input = p.resolve_steam_input
    again = await WebAdminAPI(new)._api_groups_import_batch(request(payload))
    result = json.loads(again.body)
    assert result["skipped"] == 6 and not result["errors"] and not result["imported"]


@pytest.mark.asyncio
async def test_multi_group_full_first_and_existing_external_primary(tmp_path):
    p = Plugin(tmp_path)
    p.max_group_size = 1
    p.monitor_admin.add_player("123", "76561198123456781")
    p.monitor_admin.add_player("999", OTHER)
    p.resolve_steam_input = AsyncMock(side_effect=lambda raw: raw)
    payload = {"group_ids": [SESSION, "bot:GroupMessage:0_456"], "text": "\n".join([SID, OTHER])}
    result = json.loads((await WebAdminAPI(p)._api_groups_import_batch(request(payload))).body)
    assert result["primary"] == 1 and result["push"] == 3
    assert p.group_steam_ids["456"] == [SID] and p.group_steam_ids["999"] == [OTHER]
    assert p.push_groups[SID] == ["123"] and set(p.push_groups[OTHER]) == {"123", "456"}


@pytest.mark.asyncio
async def test_multi_group_session_conflict_no_partial_write(tmp_path):
    p = Plugin(tmp_path)
    p.resolve_steam_input = AsyncMock(return_value=SID)
    p.notify_sessions["456"] = "other:GroupMessage:456"
    payload = {"group_ids": [SESSION, "bot:GroupMessage:0_456"], "text": SID}
    response = await WebAdminAPI(p)._api_groups_import_batch(request(payload))
    assert response.status_code == 400
    assert not p.group_steam_ids and not p.push_groups


def deletion_plugin(tmp_path):
    p = Plugin(tmp_path)
    p.resolve_steam_input = AsyncMock(side_effect=lambda raw: raw)
    p.API_KEY = "test"
    p._save_persistent_data = Mock()
    p._save_group_switches = Mock()
    p.session_service = Mock()
    p._bind_data = {}
    p._save_bind_data = Mock()
    p.notify_sessions = {gid: "bot:GroupMessage:0_" + gid for gid in ("123", "456", "789", "999")}
    p._save_notify_session()
    for gid in p.notify_sessions:
        p.monitor_admin.add_player(gid, SID)
    p.running_groups = {"123", "456"}
    return p


@pytest.mark.asyncio
async def test_batch_delete_promotes_only_survivors_and_persists(tmp_path):
    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("456", OTHER)
    p.group_last_states["123"] = {SID: {"gameid": "42"}}
    p.next_poll_time["123"] = {SID: 17}
    payload = {"group_ids": [p.notify_sessions["123"], "456", "456"], "steamids": [SID, OTHER, SID]}
    api = WebAdminAPI(p)
    data = json.loads((await api._api_groups_delete_batch(request(payload))).body)
    assert data["removed"] == 3 and data["skipped"] == 1
    assert data["promoted"] == {SID: "789"}
    assert p.next_poll_time["789"][SID] == 17 and p.group_last_states["789"][SID]["gameid"] == "42"
    assert "789" in p.running_groups and "123" not in p.running_groups
    p.session_service.discard_player.assert_called_once_with(OTHER)
    restored = Plugin(tmp_path)
    assert restored.group_steam_ids == {"789": [SID], "999": []}
    assert restored.push_groups == {SID: ["999"]}
    assert "999" in restored.notify_sessions
    again = json.loads((await api._api_groups_delete_batch(request(payload))).body)
    assert again["removed"] == 0 and again["skipped"] == 4


@pytest.mark.asyncio
async def test_batch_delete_conflict_invalid_and_all_targets(tmp_path):
    p = deletion_plugin(tmp_path)
    api = WebAdminAPI(p)
    for groups, ids in [(["123", "wrong:GroupMessage:456"], [SID]), (["123"], [SID, "bad"]), ([], [SID])]:
        result = await api._api_groups_delete_batch(request({"group_ids": groups, "steamids": ids}))
        assert result.status_code == 400 and p.group_steam_ids["123"] == [SID]
    result = await api._api_groups_delete_batch(request({"group_ids": list(p.notify_sessions), "steamids": [SID]}))
    assert json.loads(result.body)["removed"] == 4
    assert not p.push_groups and not p.monitor_admin.primary_group_of(SID)
    assert "999" in p.notify_sessions
    p.session_service.discard_player.assert_called_once_with(SID)


@pytest.mark.asyncio
async def test_staged_whole_group_rechecks_confirmed_members_and_routes(tmp_path):
    p = deletion_plugin(tmp_path)
    api = WebAdminAPI(p)
    snapshot = {SID: {"primary": "123", "routes": sorted(p.push_groups[SID])}}
    p.monitor_admin.add_player("999", OTHER)
    p.monitor_admin.add_player("123", OTHER)
    payload = {"group_id": "123", "snapshot": snapshot}
    before = {file: file.read_bytes() for file in tmp_path.rglob("*.json")}
    assert (await api._api_groups_delete_group(request(payload))).status_code == 409
    snapshot[OTHER] = {"primary": "999", "routes": []}
    assert (await api._api_groups_delete_group(request(payload))).status_code == 409
    assert before == {file: file.read_bytes() for file in tmp_path.rglob("*.json")}
    assert p.group_steam_ids["123"] == [SID] and p.push_groups[OTHER] == ["123"]
    snapshot[OTHER]["routes"] = ["123"]
    response = await api._api_groups_delete_group(request(payload))
    assert json.loads(response.body)["promoted"] == {SID: "456"}
    assert "123" not in p.group_steam_ids and p.group_steam_ids["999"] == [OTHER]


@pytest.mark.asyncio
async def test_web_whole_group_promotes_and_preserves_other_routes(tmp_path):
    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("999", OTHER)
    p.monitor_admin.add_player("123", OTHER)
    api = WebAdminAPI(p)
    result = await api._api_groups_delete_group(request({"group_id": "123"}))
    assert json.loads(result.body)["promoted"] == {SID: "456"}
    assert p.group_steam_ids["999"] == [OTHER] and "123" not in p.group_steam_ids
    assert p.push_groups == {SID: ["789", "999"]}
    assert Plugin(tmp_path).group_steam_ids["456"] == [SID]


async def clear_test_group(plugin, entry, gid, *, blocked=False):
    from src.presentation.commands.monitor import clear_groupids

    plugin.web_api = WebAdminAPI(plugin)
    plugin.web_api._invalidate_statistics_cache = Mock()
    if entry == "command":
        event = SimpleNamespace(plain_result=lambda text: text)
        messages = [text async for text in clear_groupids(plugin, event, gid)]
        assert len(messages) == 1
        assert ("没有可晋升" if blocked else "已转移") in messages[0]
    else:
        response = await plugin.web_api._api_groups_delete_group(request({"group_id": gid}))
        body = json.loads(response.body)
        if blocked:
            assert response.status_code == 409 and "没有可晋升" in body["error"]
        else:
            assert response.status_code == 200 and body["promoted"] == {SID: "456"}
    assert plugin.web_api._invalidate_statistics_cache.call_count == int(not blocked)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["command", "web"])
async def test_clear_group_transfers_game_and_preserves_unrelated_routes(tmp_path, entry):
    from src.domain.monitoring.session import PlayingSession

    p = deletion_plugin(tmp_path)
    bot = joined_platform(p, "456")
    bot.get_group_list.return_value.extend({"group_id": gid} for gid in ("123", "789", "999"))
    for gid in ("999", "123", "789"):
        p.monitor_admin.add_player(gid, OTHER)
    p.session_service = p._session_service = SessionService(p)
    del p._save_persistent_data
    p.playing_sessions["123", SID] = PlayingSession(SID, "42", 101, "playing", "123")
    p._session_meta = {("123", SID): {"game_name": "test game"}}
    p.group_last_states["123"] = {SID: {"gameid": "42"}}
    p.group_last_quit_times["123"] = {SID: {"41": 99}}
    p.group_pending_logs["123"] = {SID: {"42": "pending"}}
    p.next_poll_time["123"] = {SID: 205}
    p._pending_end_notifications["123"] = [{"sid": SID}]
    p._presence_online_since = {SID: 90, OTHER: 91}
    p._save_persistent_data(force=True)
    p.running_groups = {"123"}
    await clear_test_group(p, entry, "123")

    assert bot.get_group_list.await_count == 1
    assert p.running_groups == {"456"}
    assert p.next_poll_time["456"][SID] == 205
    assert p._pending_end_notifications == {"456": [{"sid": SID}]}
    restored = Plugin(tmp_path)
    restored.session_service = SessionService(restored)
    restored._load_persistent_data()
    for current in (p, restored):
        assert current.group_steam_ids == {"456": [SID], "789": [], "999": [OTHER]}
        assert current.push_groups == {SID: ["789", "999"], OTHER: ["789"]}
        assert set(current.notify_sessions) == {"456", "789", "999"}
        assert "123" not in current.group_last_states
        assert current.group_last_states["456"][SID]["gameid"] == "42"
        assert current.group_last_quit_times["456"][SID] == {"41": 99}
        assert current.group_pending_logs["456"][SID] == {"42": "pending"}
        assert current.session_service.get("123", SID) is None
        assert current.session_service.get("456", SID).started_at == 101
        assert current._session_meta["456", SID]["game_name"] == "test game"
        assert current._presence_online_since == {SID: 90, OTHER: 91}


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["command", "web"])
async def test_clear_group_blocks_entire_group_if_one_player_has_no_successor(tmp_path, entry):
    p = deletion_plugin(tmp_path)
    # The first player can move to 456. The second only has a departed route.
    p.monitor_admin.add_player("123", OTHER)
    p.monitor_admin.add_player("999", OTHER)
    joined_platform(p, "456")
    p.group_last_states["123"] = {SID: {"gameid": "42"}}
    p.next_poll_time["123"] = {SID: 205}
    before = {file: file.read_bytes() for file in tmp_path.rglob("*.json")}
    await clear_test_group(p, entry, "123", blocked=True)

    assert p.group_steam_ids["123"] == [SID, OTHER]
    assert p.push_groups == {SID: ["456", "789", "999"], OTHER: ["999"]}
    assert p.group_last_states == {"123": {SID: {"gameid": "42"}}}
    assert p.next_poll_time == {"123": {SID: 205}}
    assert p.running_groups == {"123", "456"}
    p.session_service.discard_group.assert_not_called()
    p._save_persistent_data.assert_not_called()
    p._save_group_switches.assert_not_called()
    assert before == {file: file.read_bytes() for file in tmp_path.rglob("*.json")}


@pytest.mark.asyncio
async def test_batch_delete_primary_keeps_group_receiving_another_player(tmp_path):
    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("999", OTHER)
    p.monitor_admin.add_player("123", OTHER)
    api = WebAdminAPI(p)
    await api._api_groups_delete_batch(request({"group_ids": ["123"], "steamids": [SID]}))
    assert "123" in p.notify_sessions and p.group_steam_ids["123"] == []
    assert p.push_groups[OTHER] == ["123"]


@pytest.mark.asyncio
async def test_share_selected_monitors_preserves_owners_and_skips_existing(tmp_path):
    p = Plugin(tmp_path)
    p.resolve_steam_input = AsyncMock(side_effect=lambda raw: raw)
    p.monitor_admin.add_player("123", SID)
    p.monitor_admin.add_player("456", OTHER)
    p.monitor_admin.add_player("789", SID)
    api = WebAdminAPI(p)
    payload = {"group_ids": ["bot:GroupMessage:0_456", "bot:GroupMessage:0_789"],
               "text": "\n".join([SID, OTHER]), "existing_only": True}
    result = json.loads((await api._api_groups_import_batch(request(payload))).body)
    assert (result["primary"], result["push"], result["skipped"]) == (0, 2, 2)
    restored = Plugin(tmp_path)
    assert restored.group_steam_ids == {"123": [SID], "456": [OTHER], "789": []}
    assert restored.push_groups == {SID: ["789", "456"], OTHER: ["789"]}
    again = json.loads((await api._api_groups_import_batch(request(payload))).body)
    assert again["skipped"] == 4 and not again["imported"]


@pytest.mark.asyncio
async def test_share_stale_player_rejects_entire_batch(tmp_path):
    p = Plugin(tmp_path)
    p.resolve_steam_input = AsyncMock(side_effect=lambda raw: raw)
    p.monitor_admin.add_player("123", SID)
    payload = {"group_ids": ["456"], "text": "\n".join([SID, OTHER]), "existing_only": True}
    response = await WebAdminAPI(p)._api_groups_import_batch(request(payload))
    assert response.status_code == 409
    assert p.group_steam_ids == {"123": [SID]} and not p.push_groups


@pytest.mark.asyncio
async def test_promote_players_live_and_reload(tmp_path):
    import asyncio
    from src.domain.monitoring.session import PlayingSession
    from src.application.services.notification_tracking import NotificationTrackingMixin

    p = Plugin(tmp_path)
    p.session_service = p._session_service = SessionService(p)
    p.API_KEY = "test"
    p.notify_sessions = {gid: "bot:GroupMessage:0_" + gid for gid in ("123", "456", "789", "999")}
    p._save_notify_session()
    p.running_groups = {"123", "456"}
    for sid, owner in ((SID, "123"), (OTHER, "456")):
        for gid in (owner, "789", "999"):
            p.monitor_admin.add_player(gid, sid)
    p.group_last_states["123"] = {SID: {"gameid": "42", "name": "test"}}
    p.group_last_quit_times["123"] = {SID: {"41": 100}}
    p.next_poll_time["123"] = {SID: 200}
    p.group_pending_logs["123"] = {SID: {"42": "pending"}}
    p._pending_end_notifications["123"] = [{"sid": SID}, {"sid": OTHER}]
    p.playing_sessions["123", SID] = PlayingSession(SID, "42", 101, "playing", "123")
    p.playing_sessions["456", OTHER] = PlayingSession(OTHER, "43", 111, "confirming_exit", "456", 500, 320)
    p._session_meta = {("123", SID): {"game_name": "game", "player_name": "test"}}
    old_task = asyncio.create_task(asyncio.sleep(60))
    p.achievement_poll_tasks = {("123", SID, "42"): old_task}
    p.achievement_snapshots = {("123", SID, "42"): ["a"]}
    p.achievement_periodic_check = AsyncMock()
    api = WebAdminAPI(p)
    payload = {"target": "789", "owners": {SID: "123", OTHER: "456"}}
    response = await api._api_groups_promote(request(payload))
    assert json.loads(response.body)["changed"] == payload["owners"]
    await asyncio.sleep(0)
    assert old_task.cancelled()
    p.achievement_periodic_check.assert_awaited_once_with("789", SID, "42", "test", "game")
    assert p.achievement_snapshots == {("789", SID, "42"): ["a"]}
    assert p.running_groups == {"789"}
    assert p.next_poll_time["789"][SID] == 200
    assert p._pending_end_notifications["789"] == [{"sid": SID}]
    assert p._pending_end_notifications["123"] == [{"sid": OTHER}]
    assert set(NotificationTrackingMixin._get_notify_sessions(p, "789", SID)) == {
        p.notify_sessions[g] for g in ("123", "789", "999")
    }
    restored = Plugin(tmp_path)
    restored.session_service = SessionService(restored)
    restored._load_persistent_data()
    assert restored.group_steam_ids == {"123": [], "456": [], "789": [SID, OTHER], "999": []}
    assert restored.push_groups == {SID: ["999", "123"], OTHER: ["999", "456"]}
    assert restored.notify_sessions == p.notify_sessions
    assert restored.group_last_states["789"][SID]["gameid"] == "42"
    assert restored.group_last_quit_times["789"][SID] == {"41": 100}
    assert restored.group_pending_logs["789"][SID] == {"42": "pending"}
    assert restored.session_service.get("789", SID).started_at == 101
    assert restored.session_service.get("789", OTHER).exit_deadline == 500
    assert restored.session_service.get("123", SID) is None
    assert restored._session_meta["789", SID]["game_name"] == "game"


@pytest.mark.asyncio
async def test_promote_batch_rejects_stale_or_partial_and_skips_existing(tmp_path):
    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("456", OTHER)
    api = WebAdminAPI(p)
    for target, owners in [("789", {SID: "123", OTHER: "456"}), ("456", {SID: "999"})]:
        response = await api._api_groups_promote(request({"target": target, "owners": owners}))
        assert response.status_code == 409 and p.group_steam_ids["123"] == [SID]
    payload = {"target": "456", "owners": {SID: "123", OTHER: "456"}}
    p.max_group_size = 1
    assert (await api._api_groups_promote(request(payload))).status_code == 409
    p.max_group_size = 2
    p.group_monitor_enabled["456"] = False
    assert (await api._api_groups_promote(request(payload))).status_code == 409
    p.group_monitor_enabled["456"] = True
    p._session_service = SessionService(p)
    async with p._session_service._locks["123", SID]:
        assert (await api._api_groups_promote(request(payload))).status_code == 409
    assert p.group_steam_ids["123"] == [SID]
    result = json.loads((await api._api_groups_promote(request(payload))).body)
    assert result["skipped"] == 1 and result["changed"] == {SID: "123"}
    assert p.push_groups[SID] == ["789", "999", "123"]


def joined_platform(p, gid):
    bot = SimpleNamespace(meta=lambda: SimpleNamespace(id="bot"),
                          get_group_list=AsyncMock(return_value=[{"group_id": gid, "group_name": "目标群"}]))
    p.context = SimpleNamespace(platform_manager=SimpleNamespace(platform_insts=[bot]),
                                get_platform_inst=lambda pid: bot if pid == "bot" else None)
    return bot


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["disabled", "full"])
async def test_batch_delete_skips_ineligible_primary(tmp_path, reason):
    p = deletion_plugin(tmp_path)
    bot = joined_platform(p, "123")
    bot.get_group_list.return_value.extend({"group_id": gid} for gid in ("456", "789", "999"))
    if reason == "disabled":
        p.group_monitor_enabled["456"] = False
        p.running_groups.discard("456")
    else:
        p.max_group_size = 1
        assert p.monitor_admin.add_player("456", OTHER).changed

    # The first surviving route is disabled or running at capacity.
    payload = {"group_ids": ["123", "999"], "steamids": [SID]}
    response = await WebAdminAPI(p)._api_groups_delete_batch(request(payload))
    assert response.status_code == 200
    assert json.loads(response.body)["promoted"] == {SID: "789"}
    assert p.monitor_admin.primary_group_of(SID) == "789"
    assert p.push_groups[SID] == ["456"]
    if reason == "full":
        assert p.group_steam_ids["456"] == [OTHER]


@pytest.mark.asyncio
async def test_batch_delete_no_eligible_primary_preserves_all_relations(tmp_path):
    p = deletion_plugin(tmp_path)
    bot = joined_platform(p, "123")
    bot.get_group_list.return_value.extend({"group_id": gid} for gid in ("456", "789", "999"))
    p.group_monitor_enabled["456"] = False
    p.running_groups.discard("456")
    p.group_last_states["123"] = {SID: {"gameid": "42"}}

    # The only route not selected for removal cannot take ownership.
    payload = {"group_ids": ["123", "789", "999"], "steamids": [SID]}
    response = await WebAdminAPI(p)._api_groups_delete_batch(request(payload))
    assert response.status_code == 409
    assert json.loads(response.body)["error"]
    assert p.group_last_states["123"][SID]["gameid"] == "42"
    for current in (p, Plugin(tmp_path)):
        assert current.monitor_admin.primary_group_of(SID) == "123"
        assert current.push_groups[SID] == ["456", "789", "999"]


@pytest.mark.asyncio
@pytest.mark.parametrize("session", [None, "bot:FriendMessage:456", "bot:GroupMessage:0_789", ":GroupMessage:456"])
async def test_invalid_session_rejected_for_explicit_and_auto_promotion(tmp_path, session):
    p = deletion_plugin(tmp_path)
    p.notify_sessions["456"] = session
    api = WebAdminAPI(p)
    response = await api._api_groups_promote(request({"target": "456", "owners": {SID: "123"}}))
    assert response.status_code == 409
    assert p.monitor_admin.primary_group_of(SID) == "123"
    response = await api._api_groups_delete(request({"group_id": "123", "steamid": SID}))
    assert response.status_code == 200
    assert p.monitor_admin.primary_group_of(SID) == "789"
    assert p.push_groups[SID] == ["456", "999"]


@pytest.mark.asyncio
async def test_departed_route_rejected_before_mixed_writes_and_skipped_on_delete(tmp_path):
    p = deletion_plugin(tmp_path)
    bot = joined_platform(p, "555")
    bot.get_group_list.return_value.append({"group_id": "789"})
    api = WebAdminAPI(p)
    payload = {
        "group_ids": ["123"], "steamids": [SID], "per_player": {SID: ["123"]},
        "snapshot": {SID: {"primary": "123", "routes": ["456", "789", "999"]}},
        "additions": {"555": {"platform": "bot", "players": [SID]}},
        "preferred": {SID: "456"},
    }
    response = await api._api_groups_change_batch(request(payload))
    assert response.status_code == 409 and "456" in json.loads(response.body)["error"]
    assert bot.get_group_list.await_count == 1
    assert "555" not in p.notify_sessions
    assert Plugin(tmp_path).push_groups[SID] == ["456", "789", "999"]
    response = await api._api_groups_promote(request({"target": "456", "owners": {SID: "123"}}))
    assert response.status_code == 409
    response = await api._api_groups_delete_batch(request({"group_ids": ["123"], "steamids": [SID]}))
    assert json.loads(response.body)["promoted"] == {SID: "789"}


@pytest.mark.asyncio
@pytest.mark.parametrize("directory", ["unsupported", "unavailable", "other-account"])
async def test_unknown_membership_keeps_valid_route_eligible(tmp_path, directory):
    p = deletion_plugin(tmp_path)
    bot = joined_platform(p, "789")
    if directory == "unsupported":
        del bot.get_group_list
    elif directory == "unavailable":
        bot.get_group_list.side_effect = OSError("offline")
    else:
        p.notify_sessions["456"] = "other:GroupMessage:0_456"
    response = await WebAdminAPI(p)._api_groups_delete_batch(request({"group_ids": ["123"], "steamids": [SID]}))
    assert json.loads(response.body)["promoted"] == {SID: "456"}


@pytest.mark.asyncio
async def test_unsupported_directory_allows_only_bound_existing_route(tmp_path):
    p = deletion_plugin(tmp_path)
    bot = joined_platform(p, "123")
    del bot.get_group_list
    api = WebAdminAPI(p)
    payload = {"platform": "bot", "target": "456", "owners": {SID: "123"}}
    for invalid in (dict(payload, target="555"), dict(payload, platform="other")):
        response = await api._api_groups_promote(request(invalid))
        assert response.status_code == 409
    response = await api._api_groups_promote(request(payload))
    assert response.status_code == 200
    assert p.monitor_admin.primary_group_of(SID) == "456"


@pytest.mark.asyncio
async def test_confirmed_empty_directory_blocks_single_group_and_command_deletes(tmp_path):
    from src.presentation.commands.monitor import delid

    p = deletion_plugin(tmp_path)
    joined_platform(p, "123").get_group_list.return_value = []
    api = WebAdminAPI(p)
    response = await api._api_groups_delete(request({"group_id": "123", "steamid": SID}))
    assert response.status_code == 409
    response = await api._api_groups_delete_group(request({"group_id": "123"}))
    assert response.status_code == 409
    event = SimpleNamespace(plain_result=lambda message: message)
    messages = [message async for message in delid(p, event, SID, "123")]
    assert "没有可晋升" in messages[0]
    for current in (p, Plugin(tmp_path)):
        assert current.monitor_admin.primary_group_of(SID) == "123"
        assert current.push_groups[SID] == ["456", "789", "999"]


@pytest.mark.asyncio
async def test_batch_reserves_explicit_slot_before_auto_promotion(tmp_path):
    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("999", OTHER)
    p.monitor_admin.add_player("456", OTHER)
    p.max_group_size = 1
    payload = {
        "group_ids": ["123", "999"], "steamids": [SID, OTHER],
        "per_player": {SID: ["123", "999"], OTHER: ["999"]},
        "snapshot": {SID: {"primary": "123", "routes": ["456", "789", "999"]},
                     OTHER: {"primary": "999", "routes": ["456"]}},
        "preferred": {OTHER: "456"},
    }
    api = WebAdminAPI(p)
    p.group_monitor_enabled["789"] = False
    response = await api._api_groups_delete_batch(request(payload))
    assert response.status_code == 409
    assert Plugin(tmp_path).push_groups == {SID: ["456", "789", "999"], OTHER: ["456"]}
    p.group_monitor_enabled["789"] = True
    response = await api._api_groups_delete_batch(request(payload))
    assert json.loads(response.body)["promoted"] == {SID: "789", OTHER: "456"}
    assert Plugin(tmp_path).group_steam_ids == {"456": [OTHER], "789": [SID]}


@pytest.mark.asyncio
async def test_direct_primary_new_group_preserves_routes_and_session(tmp_path):
    from src.domain.monitoring.session import PlayingSession
    from src.application.services.notification_tracking import NotificationTrackingMixin

    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("456", OTHER)
    joined_platform(p, "555")
    p.session_service = p._session_service = SessionService(p)
    del p._save_persistent_data
    p.playing_sessions["123", SID] = PlayingSession(SID, "42", 101, "playing", "123")
    p.group_last_states["123"] = {SID: {"name": "Test", "gameid": "42"}}
    p.next_poll_time["123"] = {SID: 200}
    payload = {"platform": "bot", "target": "555", "owners": {SID: "123", OTHER: "456"}}
    result = json.loads((await WebAdminAPI(p)._api_groups_promote(request(payload))).body)
    assert result["added"] == 2 and result["changed"] == payload["owners"]
    assert p.next_poll_time["555"][SID] == 200
    assert p.running_groups == {"555"}
    restored = Plugin(tmp_path)
    restored.session_service = SessionService(restored)
    restored._load_persistent_data()
    assert restored.notify_sessions["555"] == "bot:GroupMessage:0_555"
    assert restored.group_steam_ids["555"] == [SID, OTHER]
    assert restored.push_groups[SID] == ["456", "789", "999", "123"]
    assert restored.push_groups[OTHER] == ["456"]
    assert restored.session_service.get("555", SID).started_at == 101
    assert restored.group_last_states["555"][SID]["gameid"] == "42"
    assert len(NotificationTrackingMixin._get_notify_sessions(restored, "555", SID)) == 5


@pytest.mark.asyncio
async def test_direct_primary_mixed_batch_and_revalidation(tmp_path):
    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("456", OTHER)
    third = "76561198123456781"
    p.monitor_admin.add_player("789", third)
    bot = joined_platform(p, "789")
    api = WebAdminAPI(p)
    payload = {"platform": "bot", "target": "789", "owners": {SID: "123", OTHER: "456", third: "789"}}
    result = json.loads((await api._api_groups_promote(request(payload))).body)
    assert result["added"] == 1 and result["skipped"] == 1 and len(result["changed"]) == 2
    assert p.group_steam_ids["789"] == [third, SID, OTHER]
    assert p.notify_sessions["789"] == "bot:GroupMessage:0_789"
    assert "789" not in p.push_groups[SID]
    assert p.push_groups[OTHER] == ["456"]
    bot.get_group_list.return_value = []
    response = await api._api_groups_promote(request({"platform": "bot", "target": "777", "owners": {SID: "789"}}))
    assert response.status_code == 409 and "777" not in p.notify_sessions
    assert bot.get_group_list.await_count == 2


@pytest.mark.asyncio
async def test_direct_primary_validation_before_any_writes(tmp_path):
    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("456", OTHER)
    joined_platform(p, "555")
    payload = {"platform": "bot", "target": "555", "owners": {SID: "123", OTHER: "456"}}
    p.max_group_size = 1
    api = WebAdminAPI(p)
    assert (await api._api_groups_promote(request(payload))).status_code == 409
    assert "555" not in p.notify_sessions and "555" not in p.group_steam_ids
    p.max_group_size = 20
    p.notify_sessions["555"] = "other:GroupMessage:0_555"
    assert (await api._api_groups_promote(request(payload))).status_code == 409
    assert p.notify_sessions["555"].startswith("other:")
    assert p.group_steam_ids["123"] == [SID] and OTHER not in p.push_groups


@pytest.mark.asyncio
@pytest.mark.parametrize("keep", [True, False])
async def test_promote_optional_old_route(tmp_path, keep):
    from src.application.services.notification_tracking import NotificationTrackingMixin
    from src.domain.monitoring.session import PlayingSession

    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("456", OTHER)
    p.monitor_admin.add_player("123", OTHER)
    p.playing_sessions["123", SID] = PlayingSession(SID, "42", 101, "playing", "123")
    p.group_last_states["123"] = {SID: {"gameid": "42"}}
    p.next_poll_time["123"] = {SID: 200}
    payload = {"target": "789", "owners": {SID: "123"}, "keep_old": keep}
    result = json.loads((await WebAdminAPI(p)._api_groups_promote(request(payload))).body)
    assert result["keep_old"] is keep
    assert p.running_groups == {"456", "789"}
    assert p.playing_sessions["789", SID].started_at == 101
    assert p.next_poll_time["789"][SID] == 200
    assert p.group_last_states["789"][SID]["gameid"] == "42"
    restored = Plugin(tmp_path)
    assert restored.push_groups[OTHER] == ["123"]
    assert restored.push_groups[SID] == ["456", "999"] + (["123"] if keep else [])
    assert restored.group_steam_ids["789"] == [SID]
    recipients = NotificationTrackingMixin._get_notify_sessions(restored, "789", SID)
    assert (restored.notify_sessions["123"] in recipients) is keep


@pytest.mark.asyncio
async def test_promote_new_group_remove_old_batch_and_validate_flag(tmp_path):
    p = deletion_plugin(tmp_path)
    joined_platform(p, "555")
    p.monitor_admin.add_player("456", OTHER)
    payload = {"platform": "bot", "target": "555", "owners": {SID: "123", OTHER: "456"}}
    api = WebAdminAPI(p)
    invalid = await api._api_groups_promote(request(dict(payload, keep_old="false")))
    assert invalid.status_code == 400 and "555" not in p.notify_sessions
    result = await api._api_groups_promote(request(dict(payload, keep_old=False)))
    assert json.loads(result.body)["changed"] == payload["owners"]
    assert p.running_groups == {"555"}
    restored = Plugin(tmp_path)
    assert restored.push_groups == {SID: ["456", "789", "999"]}
    assert restored.group_steam_ids["555"] == [SID, OTHER]
    assert restored.group_steam_ids["123"] == restored.group_steam_ids["456"] == []


@pytest.mark.asyncio
async def test_edit_routes_mixed_delta_preserves_owners_state_and_untouched_routes(tmp_path):
    from src.domain.monitoring.session import PlayingSession
    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("456", OTHER)
    p.monitor_admin.add_player("789", OTHER)
    p.playing_sessions["123", SID] = PlayingSession(SID, "42", 101, "playing", "123")
    p.next_poll_time["123"] = {SID: 200}
    joined_platform(p, "555")
    p._save_push_groups = Mock(wraps=p._save_push_groups)
    payload = {"owners": {SID: "123", OTHER: "456"}, "edits": {
        "555": {"enabled": True, "previous": [], "platform": "bot"},
        "789": {"enabled": False, "previous": [SID, OTHER]},
        "456": {"enabled": False, "previous": [SID]},
    }}
    response = await WebAdminAPI(p)._api_groups_edit_routes(request(payload))
    assert json.loads(response.body) == {"ok": True, "added": 2, "removed": 3}
    p._save_push_groups.assert_called_once()
    p._save_persistent_data.assert_not_called()
    assert p.playing_sessions["123", SID].started_at == 101
    assert p.next_poll_time["123"][SID] == 200 and p.running_groups == {"123", "456"}
    restored = Plugin(tmp_path)
    assert restored.notify_sessions["555"] == "bot:GroupMessage:0_555"
    assert restored.push_groups == {SID: ["999", "555"], OTHER: ["555"]}
    assert restored.group_steam_ids["123"] == [SID] and restored.group_steam_ids["456"] == [OTHER]


@pytest.mark.asyncio
async def test_edit_routes_partial_fill_and_primary_exclusion(tmp_path):
    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("456", OTHER)
    bot = joined_platform(p, "789")
    bot.get_group_list.return_value.append({"group_id": "123"})
    payload = {"owners": {SID: "123", OTHER: "456"}, "edits": {
        "789": {"enabled": True, "previous": [SID], "platform": "bot"},
        "123": {"enabled": True, "previous": [], "platform": "bot"},
    }}
    response = await WebAdminAPI(p)._api_groups_edit_routes(request(payload))
    assert json.loads(response.body)["added"] == 2
    assert p.push_groups[SID] == ["456", "789", "999"]
    assert set(p.push_groups[OTHER]) == {"123", "789"}


@pytest.mark.asyncio
async def test_edit_routes_reject_stale_batch_before_writing(tmp_path):
    p = deletion_plugin(tmp_path)
    joined_platform(p, "555")
    api = WebAdminAPI(p)
    payload = {"owners": {SID: "123"}, "edits": {
        "555": {"enabled": True, "previous": [], "platform": "bot"},
        "789": {"enabled": False, "previous": []},
    }}
    assert (await api._api_groups_edit_routes(request(payload))).status_code == 409
    payload["edits"]["789"]["previous"] = [SID]
    payload["owners"][SID] = "456"
    assert (await api._api_groups_edit_routes(request(payload))).status_code == 409
    payload["owners"][SID] = "123"
    payload["edits"]["555"]["platform"] = "wrong"
    assert (await api._api_groups_edit_routes(request(payload))).status_code == 409
    payload["edits"]["789"]["enabled"] = "false"
    assert (await api._api_groups_edit_routes(request(payload))).status_code == 400
    assert p.push_groups[SID] == ["456", "789", "999"] and "555" not in p.notify_sessions


@pytest.mark.asyncio
async def test_all_players_delete_snapshot_only_removes_selected(tmp_path):
    p = deletion_plugin(tmp_path)
    third = "76561198123456781"
    p.monitor_admin.add_player("456", OTHER)
    p.monitor_admin.add_player("789", third)
    p.monitor_admin.add_player("123", third)
    p._bind_data = {"qq": {"sid": SID}, "keep": {"sid": third}}
    payload = {
        "group_ids": ["123", "456", "789", "999"], "steamids": [SID, OTHER],
        "snapshot": {SID: {"primary": "123", "routes": ["999", "456", "789"]},
                     OTHER: {"primary": "456", "routes": []}},
    }
    result = json.loads((await WebAdminAPI(p)._api_groups_delete_batch(request(payload))).body)
    assert result["removed"] == 5 and not result["promoted"]
    assert p._bind_data == {"keep": {"sid": third}}
    restored = Plugin(tmp_path)
    assert restored.group_steam_ids["789"] == [third]
    assert restored.push_groups == {third: ["123"]}
    assert not restored.monitor_admin.primary_group_of(SID)
    assert not restored.monitor_admin.primary_group_of(OTHER)


@pytest.mark.asyncio
async def test_all_players_delete_rejects_changed_routes_and_scope(tmp_path):
    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("456", OTHER)
    api = WebAdminAPI(p)
    payload = {
        "group_ids": ["123", "456", "789"], "steamids": [SID, OTHER],
        "snapshot": {SID: {"primary": "123", "routes": ["456", "789"]},
                     OTHER: {"primary": "456", "routes": []}},
    }
    assert (await api._api_groups_delete_batch(request(payload))).status_code == 409
    payload["snapshot"][SID]["routes"].append("999")
    assert (await api._api_groups_delete_batch(request(payload))).status_code == 409
    assert p.group_steam_ids["123"] == [SID] and p.group_steam_ids["456"] == [OTHER]
    assert p.push_groups[SID] == ["456", "789", "999"]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["primary", "push"])
async def test_role_scoped_removal_with_crossed_owners(tmp_path, role):
    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("456", OTHER)
    p.monitor_admin.add_player("123", OTHER)
    payload = {
        "group_ids": ["123", "456"], "steamids": [SID, OTHER], "role": role,
        "snapshot": {SID: {"primary": "123", "routes": ["456", "789", "999"]},
                     OTHER: {"primary": "456", "routes": ["123"]}},
    }
    result = json.loads((await WebAdminAPI(p)._api_groups_delete_batch(request(payload))).body)
    assert result["removed"] == 2
    restored = Plugin(tmp_path)
    if role == "push":
        assert not result["promoted"]
        assert restored.group_steam_ids["123"] == [SID]
        assert restored.group_steam_ids["456"] == [OTHER]
    else:
        assert result["promoted"] == {SID: "456", OTHER: "123"}
        assert restored.group_steam_ids["123"] == [OTHER]
        assert restored.group_steam_ids["456"] == [SID]
    assert restored.push_groups == {SID: ["789", "999"]}


@pytest.mark.asyncio
async def test_role_filter_invalid_or_stale_does_not_delete(tmp_path):
    p = deletion_plugin(tmp_path)
    api = WebAdminAPI(p)
    payload = {"group_ids": ["123"], "steamids": [SID], "role": "push"}
    assert (await api._api_groups_delete_batch(request(payload))).status_code == 400
    payload["snapshot"] = {SID: {"primary": "123", "routes": ["456", "789", "999"]}}
    assert (await api._api_groups_delete_batch(request(payload))).status_code == 409
    payload["role"] = "unsupported"
    assert (await api._api_groups_delete_batch(request(payload))).status_code == 400
    assert p.group_steam_ids["123"] == [SID] and p.push_groups[SID] == ["456", "789", "999"]


@pytest.mark.asyncio
async def test_fill_selected_groups_only_adds_missing_distribution_edges(tmp_path):
    p = Plugin(tmp_path)
    p.resolve_steam_input = AsyncMock(side_effect=lambda raw: raw)
    for sid, groups in ((SID, ["123", "456", "999"]), (OTHER, ["999", "789"])):
        for gid in groups:
            p.monitor_admin.add_player(gid, sid)
    session = "bot:GroupMessage:0_"
    payload = {"group_ids": [session + gid for gid in ("123", "456", "789")],
               "text": chr(10).join([SID, OTHER]), "existing_only": True}
    api = WebAdminAPI(p)
    result = json.loads((await api._api_groups_import_batch(request(payload))).body)
    assert (result["primary"], result["push"], result["skipped"]) == (0, 3, 3)
    assert not result["errors"]
    restored = Plugin(tmp_path)
    assert restored.monitor_admin.primary_group_of(SID) == "123"
    assert restored.monitor_admin.primary_group_of(OTHER) == "999"
    assert restored.push_groups == {SID: ["456", "999", "789"], OTHER: ["789", "123", "456"]}
    again = json.loads((await api._api_groups_import_batch(request(payload))).body)
    assert again["imported"] == 0 and again["skipped"] == 6


@pytest.mark.asyncio
async def test_fill_distinct_player_group_pairs_and_retry(tmp_path):
    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("456", OTHER)
    bot = joined_platform(p, "555")
    bot.get_group_list.return_value.extend({"group_id": gid} for gid in ("666", "777", "789"))
    p._save_push_groups = Mock(wraps=p._save_push_groups)
    payload = {"owners": {SID: "123", OTHER: "456"}, "edits": {
        gid: {"enabled": True, "platform": "bot", "add_only": ids}
        for gid, ids in {"555": [SID, SID], "666": [OTHER], "777": [SID, OTHER], "789": [SID]}.items()
    }}
    api = WebAdminAPI(p)
    result = json.loads((await api._api_groups_edit_routes(request(payload))).body)
    assert result == {"ok": True, "added": 4, "removed": 0}
    again = json.loads((await api._api_groups_edit_routes(request(payload))).body)
    assert again["added"] == again["removed"] == 0
    p._save_push_groups.assert_called_once()
    restored = Plugin(tmp_path)
    assert restored.monitor_admin.primary_group_of(SID) == "123"
    assert restored.monitor_admin.primary_group_of(OTHER) == "456"
    assert restored.push_groups[SID] == ["456", "789", "999", "555", "777"]
    assert restored.push_groups[OTHER] == ["666", "777"]
    assert restored.notify_sessions["555"] == "bot:GroupMessage:0_555"


@pytest.mark.asyncio
async def test_sparse_fill_rejects_invalid_pair_before_writes(tmp_path):
    p = deletion_plugin(tmp_path)
    joined_platform(p, "555")
    api = WebAdminAPI(p)
    edit = {"platform": "bot", "enabled": True, "add_only": [SID]}
    payload = {"owners": {SID: "123"}, "edits": {"555": edit, "666": edit}}
    assert (await api._api_groups_edit_routes(request(payload))).status_code == 409
    for invalid in ({"add_only": []}, {"add_only": [OTHER]}, {"enabled": False}, {"previous": []}):
        payload["edits"]["666"] = {**edit, **invalid}
        assert (await api._api_groups_edit_routes(request(payload))).status_code == 400
    assert p.push_groups[SID] == ["456", "789", "999"] and "555" not in p.notify_sessions


@pytest.mark.asyncio
async def test_per_player_removal_promotes_only_survivors_without_cross_deleting(tmp_path):
    from src.domain.monitoring.session import PlayingSession
    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("456", OTHER)
    p.monitor_admin.add_player("123", OTHER)
    p.monitor_admin.add_player("789", OTHER)
    p.session_service = p._session_service = SessionService(p)
    del p._save_persistent_data
    p.playing_sessions["123", SID] = PlayingSession(SID, "42", 101, "playing", "123")
    p.group_last_states["123"] = {SID: {"name": "One", "gameid": "42"}}
    p.next_poll_time["123"] = {SID: 150}
    payload = {
        "group_ids": [p.notify_sessions[gid] for gid in ("123", "456", "789")],
        "steamids": [SID, OTHER],
        "snapshot": {SID: {"primary": "123", "routes": ["456", "789", "999"]},
                     OTHER: {"primary": "456", "routes": ["123", "789"]}},
        "per_player": {SID: ["123", "456", "456"], OTHER: ["789"]},
    }
    result = json.loads((await WebAdminAPI(p)._api_groups_delete_batch(request(payload))).body)
    assert result["removed"] == 3 and result["skipped"] == 0
    assert result["promoted"] == {SID: "789"}
    assert p.next_poll_time["789"][SID] == 150
    restored = Plugin(tmp_path)
    restored.session_service = SessionService(restored)
    restored._load_persistent_data()
    assert restored.monitor_admin.primary_group_of(SID) == "789"
    assert restored.monitor_admin.primary_group_of(OTHER) == "456"
    assert restored.push_groups == {SID: ["999"], OTHER: ["123"]}
    assert restored.session_service.get("789", SID).started_at == 101
    assert restored.group_last_states["789"][SID]["gameid"] == "42"
    assert "123" in restored.notify_sessions


@pytest.mark.asyncio
async def test_per_player_removal_rejects_stale_invalid_or_wrong_role_before_writes(tmp_path):
    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("456", OTHER)
    api = WebAdminAPI(p)
    data = {"group_ids": ["123", "456"], "steamids": [SID, OTHER],
            "snapshot": {SID: {"primary": "123", "routes": ["456", "789", "999"]},
                         OTHER: {"primary": "456", "routes": []}}}
    for choices, status in [({SID: ["123"]}, 400), ({SID: [], OTHER: ["456"]}, 400),
                            ({SID: ["456"], OTHER: ["123"]}, 409)]:
        response = await api._api_groups_delete_batch(request(dict(data, per_player=choices)))
        assert response.status_code == status
    data["per_player"] = {SID: ["123"], OTHER: ["456"]}
    assert (await api._api_groups_delete_batch(request(dict(data, role="push")))).status_code == 409
    data["snapshot"][OTHER]["routes"] = ["789"]
    assert (await api._api_groups_delete_batch(request(data))).status_code == 409
    assert p.group_steam_ids["123"] == [SID] and p.group_steam_ids["456"] == [OTHER]
    assert p.push_groups == {SID: ["456", "789", "999"]}


@pytest.mark.asyncio
async def test_mixed_changes_promote_new_target_and_keep_other_players(tmp_path):
    from src.domain.monitoring.session import PlayingSession
    p = deletion_plugin(tmp_path)
    third = "76561198123456781"
    p.monitor_admin.add_player("456", OTHER)
    p.monitor_admin.add_player("789", OTHER)
    p.monitor_admin.add_player("999", third)
    bot = joined_platform(p, "555")
    bot.get_group_list.return_value.append({"group_id": "666"})
    p.session_service = p._session_service = SessionService(p)
    del p._save_persistent_data
    p.playing_sessions["123", SID] = PlayingSession(SID, "42", 101, "playing", "123")
    p.next_poll_time["123"] = {SID: 207}
    p.group_last_states["123"] = {SID: {"gameid": "42"}}
    p._bind_data = {"qq": {"sid": SID}}
    payload = {
        "group_ids": ["123", "456", "789", "999"], "steamids": [SID, OTHER, third],
        "per_player": {SID: ["123", "456", "789", "999"], OTHER: ["789"], third: []},
        "snapshot": {SID: {"primary": "123", "routes": ["456", "789", "999"]},
                     OTHER: {"primary": "456", "routes": ["789"]},
                     third: {"primary": "999", "routes": []}},
        "additions": {"555": {"platform": "bot", "players": [SID, third]},
                      "666": {"platform": "bot", "players": [OTHER]}},
    }
    result = json.loads((await WebAdminAPI(p)._api_groups_change_batch(request(payload))).body)
    assert (result["added"], result["removed"], result["promoted"]) == (3, 5, {SID: "555"})
    assert p.next_poll_time["555"][SID] == 207 and "555" in p.running_groups
    assert p._bind_data["qq"]["sid"] == SID
    restored = Plugin(tmp_path)
    restored.session_service = SessionService(restored)
    restored._load_persistent_data()
    assert restored.session_service.get("555", SID).started_at == 101
    assert restored.group_last_states["555"][SID]["gameid"] == "42"
    assert restored.push_groups == {OTHER: ["666"], third: ["555"]}
    assert restored.group_steam_ids["456"] == [OTHER] and restored.group_steam_ids["999"] == [third]


@pytest.mark.asyncio
async def test_mixed_changes_validate_all_before_writing(tmp_path):
    p = deletion_plugin(tmp_path)
    bot = joined_platform(p, "555")
    bot.get_group_list.return_value.append({"group_id": "456"})
    api = WebAdminAPI(p)
    payload = {
        "group_ids": ["123"], "steamids": [SID], "per_player": {SID: ["123"]},
        "snapshot": {SID: {"primary": "123", "routes": ["456", "789", "999"]}},
        "additions": {"666": {"platform": "bot", "players": [SID]}},
    }
    assert (await api._api_groups_change_batch(request(payload))).status_code == 409
    payload["additions"] = {"555": {"platform": "bot", "players": [SID]}}
    assert (await api._api_groups_delete_batch(request(payload))).status_code == 400
    payload["snapshot"][SID]["routes"].pop()
    assert (await api._api_groups_change_batch(request(payload))).status_code == 409
    assert "555" not in p.notify_sessions
    assert p.group_steam_ids["123"] == [SID] and p.push_groups[SID] == ["456", "789", "999"]
    payload["snapshot"][SID]["routes"].append("999")
    result = json.loads((await api._api_groups_change_batch(request(payload))).body)
    assert result["promoted"] == {SID: "456"}
    assert p.push_groups[SID] == ["789", "999", "555"]


@pytest.mark.asyncio
async def test_individual_successors_existing_new_and_auto(tmp_path):
    from src.domain.monitoring.session import PlayingSession
    p = deletion_plugin(tmp_path)
    third = "76561198123456781"
    for sid in (OTHER, third):
        for gid in ("123", "456", "789"):
            p.monitor_admin.add_player(gid, sid)
    bot = joined_platform(p, "555")
    bot.get_group_list.return_value.append({"group_id": "456"})
    bot.get_group_list.return_value.append({"group_id": "999"})
    p.session_service = p._session_service = SessionService(p)
    del p._save_persistent_data
    players = [SID, OTHER, third]
    for i, sid in enumerate(players):
        p.playing_sessions["123", sid] = PlayingSession(sid, "42", 100+i, "playing", "123")
        p.next_poll_time.setdefault("123", {})[sid] = 200+i
    data = {
        "group_ids": ["123", "789"], "steamids": players,
        "per_player": {SID: ["123", "789"], OTHER: ["123"], third: ["123"]},
        "snapshot": {sid: {"primary": "123", "routes": list(p.push_groups[sid])} for sid in players},
        "additions": {"555": {"platform": "bot", "players": [SID, OTHER]}},
        "preferred": {SID: "999", OTHER: "555"},
    }
    response = await WebAdminAPI(p)._api_groups_change_batch(request(data))
    result = json.loads(response.body)
    assert result["promoted"] == {SID: "999", OTHER: "555", third: "456"}
    assert result["removed"] == 4 and result["added"] == 2
    restored = Plugin(tmp_path)
    restored.session_service = SessionService(restored)
    restored._load_persistent_data()
    assert restored.push_groups == {SID: ["456", "555"], OTHER: ["456", "789"], third: ["789"]}
    for i, sid in enumerate(players):
        gid = result["promoted"][sid]
        assert p.next_poll_time[gid][sid] == 200+i
        assert restored.monitor_admin.primary_group_of(sid) == gid
        assert restored.session_service.get(gid, sid).started_at == 100+i


@pytest.mark.asyncio
async def test_preferred_keeps_unremoved_primary_as_route(tmp_path):
    p = deletion_plugin(tmp_path)
    joined_platform(p, "555")
    payload = {"group_ids": [], "steamids": [SID], "per_player": {SID: []},
               "snapshot": {SID: {"primary": "123", "routes": ["456", "789", "999"]}},
               "additions": {"555": {"platform": "bot", "players": [SID]}},
               "preferred": {SID: "555"}}
    response = await WebAdminAPI(p)._api_groups_change_batch(request(payload))
    assert json.loads(response.body)["promoted"] == {SID: "555"}
    restored = Plugin(tmp_path)
    assert restored.push_groups[SID] == ["456", "789", "999", "123"]
    assert restored.group_steam_ids["555"] == [SID]


@pytest.mark.asyncio
async def test_preferred_batch_rejects_conflicts_before_any_write(tmp_path):
    p = deletion_plugin(tmp_path)
    joined_platform(p, "555")
    p.monitor_admin.add_player("456", OTHER)
    data = {"group_ids": ["123", "456"], "steamids": [SID, OTHER],
            "per_player": {SID: ["123", "456"], OTHER: ["456"]},
            "snapshot": {SID: {"primary": "123", "routes": ["456", "789", "999"]},
                         OTHER: {"primary": "456", "routes": []}},
            "additions": {"555": {"platform": "bot", "players": [SID, OTHER]}}}
    api = WebAdminAPI(p)
    for target in ("456", "777", "123"):
        data["preferred"] = {SID: target, OTHER: "555"}
        assert (await api._api_groups_change_batch(request(data))).status_code == 409
    p.max_group_size = 1
    data["preferred"] = {SID: "555", OTHER: "555"}
    assert (await api._api_groups_change_batch(request(data))).status_code == 409
    assert "555" not in p.notify_sessions
    assert p.group_steam_ids["123"] == [SID] and p.group_steam_ids["456"] == [OTHER]
    assert p.push_groups == {SID: ["456", "789", "999"]}


@pytest.mark.asyncio
async def test_common_successor_adds_only_missing_players(tmp_path):
    p = deletion_plugin(tmp_path)
    joined_platform(p, "555")
    p.monitor_admin.add_player("456", OTHER)
    p.monitor_admin.add_player("555", OTHER)
    payload = {
        "group_ids": [], "steamids": [SID, OTHER],
        "per_player": {SID: [], OTHER: []},
        "snapshot": {SID: {"primary": "123", "routes": ["456", "789", "999"]},
                     OTHER: {"primary": "456", "routes": ["555"]}},
        "additions": {"555": {"platform": "bot", "players": [SID]}},
        "preferred": {SID: "555", OTHER: "555"},
        "keep_old_by_player": {SID: True, OTHER: False},
    }
    data = json.loads((await WebAdminAPI(p)._api_groups_change_batch(request(payload))).body)
    assert data["promoted"] == payload["preferred"]
    assert data["added"] == data["removed"] == 1
    restored = Plugin(tmp_path)
    assert sorted(restored.group_steam_ids["555"]) == sorted([SID, OTHER])
    assert restored.push_groups == {SID: ["456", "789", "999", "123"]}


@pytest.mark.asyncio
async def test_common_successor_without_removals(tmp_path):
    p = deletion_plugin(tmp_path)
    p.monitor_admin.add_player("456", OTHER)
    p.monitor_admin.add_player("789", OTHER)
    payload = {
        "role": "primary", "group_ids": [], "steamids": [SID, OTHER],
        "per_player": {SID: [], OTHER: []},
        "snapshot": {SID: {"primary": "123", "routes": ["456", "789", "999"]},
                     OTHER: {"primary": "456", "routes": ["789"]}},
        "preferred": {SID: "789", OTHER: "789"},
        "keep_old_by_player": {SID: True, OTHER: False},
    }
    api = WebAdminAPI(p)
    invalid = dict(payload, preferred={SID: "789"})
    assert (await api._api_groups_delete_batch(request(invalid))).status_code == 400
    data = json.loads((await api._api_groups_delete_batch(request(payload))).body)
    assert data["promoted"] == payload["preferred"]
    assert data["removed"] == 1
    restored = Plugin(tmp_path)
    assert set(restored.group_steam_ids["789"]) == {SID, OTHER}
    assert restored.push_groups == {SID: ["456", "999", "123"]}


@pytest.mark.asyncio
async def test_per_player_keep_policy_mixed_batch_and_reload(tmp_path):
    from src.domain.monitoring.session import PlayingSession
    from src.application.services.notification_tracking import NotificationTrackingMixin
    p = deletion_plugin(tmp_path)
    bot = joined_platform(p, "555")
    bot.get_group_list.return_value.append({"group_id": "789"})
    p.monitor_admin.add_player("456", OTHER)
    p.monitor_admin.add_player("789", OTHER)
    p.session_service = p._session_service = SessionService(p)
    del p._save_persistent_data
    for sid, owner in ((SID, "123"), (OTHER, "456")):
        p.playing_sessions[owner, sid] = PlayingSession(sid, "42", 100, "playing", owner)
        p.next_poll_time[owner] = {sid: 301}
    payload = {
        "group_ids": ["999"], "steamids": [SID, OTHER],
        "per_player": {SID: ["999"], OTHER: []},
        "snapshot": {SID: {"primary": "123", "routes": ["456", "789", "999"]},
                     OTHER: {"primary": "456", "routes": ["789"]}},
        "additions": {"555": {"platform": "bot", "players": [SID, OTHER]}},
        "preferred": {SID: "789", OTHER: "555"},
        "keep_old_by_player": {SID: True, OTHER: False},
    }
    data = json.loads((await WebAdminAPI(p)._api_groups_change_batch(request(payload))).body)
    assert data["promoted"] == payload["preferred"]
    assert data["removed"] == 2 and data["added"] == 2
    restored = Plugin(tmp_path)
    restored.session_service = SessionService(restored)
    restored._load_persistent_data()
    assert restored.push_groups == {SID: ["456", "555", "123"], OTHER: ["789"]}
    assert restored.notify_sessions["456"] in NotificationTrackingMixin._get_notify_sessions(restored, "789", SID)
    assert restored.notify_sessions["456"] not in NotificationTrackingMixin._get_notify_sessions(restored, "555", OTHER)
    for sid, owner in payload["preferred"].items():
        assert p.next_poll_time[owner][sid] == 301
        assert restored.session_service.get(owner, sid).started_at == 100


@pytest.mark.asyncio
async def test_auto_successor_can_keep_old_and_reject_invalid_policy(tmp_path):
    p = deletion_plugin(tmp_path)
    payload = {"group_ids": ["123"], "steamids": [SID], "per_player": {SID: ["123"]},
               "snapshot": {SID: {"primary": "123", "routes": ["456", "789", "999"]}}}
    api = WebAdminAPI(p)
    for invalid in ({SID: "false"}, {OTHER: False}, None):
        response = await api._api_groups_delete_batch(request(dict(payload, keep_old_by_player=invalid)))
        assert response.status_code == 400 and p.group_steam_ids["123"] == [SID]
    payload["keep_old_by_player"] = {SID: True}
    data = json.loads((await api._api_groups_delete_batch(request(payload))).body)
    assert data["removed"] == 0 and data["promoted"] == {SID: "456"}
    assert Plugin(tmp_path).push_groups == {SID: ["789", "999", "123"]}
