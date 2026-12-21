"""Offline install/upgrade contracts for the real persistence and migration layers."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.plugin.runtime_config import ConfigSaveError
from src.plugin.shell_import import prepare, write
from tests.unit.test_shell_import import Config, Plugin, SID, SESSION


def test_empty_install_reload_is_not_a_migration(tmp_path):
    for _ in range(2):
        plugin = Plugin(tmp_path)
        assert not plugin.group_steam_ids
        assert not plugin.push_groups
        assert not plugin.notify_sessions
    assert not (tmp_path / "target.json").exists()
    assert not (tmp_path / "steam_status_monitor").exists()


def test_upgrade_preserves_upstream_relationships_and_files(tmp_path):
    dest = tmp_path / "steam_status_monitor_V3"
    dest.mkdir()
    fixtures = {
        dest / "steam_groups.json": {"123": [SID]},
        dest / "push_groups.json": {SID: ["456"]},
        dest / "notify_sessions.json": {"123": SESSION, "456": "bot:GroupMessage:0_456"},
        dest / "group_123_states.json": {SID: {"gameid": "42"}},
        tmp_path / "target.json": {"steam_api_key": "fixture-only", "fixed_poll_interval": 30},
    }
    for path, value in fixtures.items():
        write(path, value)
    before = {p: p.read_bytes() for p in fixtures}
    for _ in range(2):
        plugin = Plugin(tmp_path)
        assert plugin.group_steam_ids == {"123": [SID]}
        assert plugin.push_groups == {SID: ["456"]}
        assert plugin.notify_sessions["123"] == SESSION
        assert plugin.config["fixed_poll_interval"] == 30
        assert not getattr(plugin, "_storage_errors", set())
    assert before == {p: p.read_bytes() for p in fixtures}


@pytest.mark.parametrize("failure", [False, OSError("fixture")])
def test_shell_failed_save_is_retriable_without_marking_imported(tmp_path, failure):
    dest = tmp_path / "steam_status_monitor_V3"
    dest.mkdir()
    source = tmp_path / "steam_status_monitor_shell_config.json"
    write(source, {"steam_api_key": "fixture-only", "fixed_poll_interval": 60})
    old = source.read_bytes()
    cfg = Config(retry_times=7)
    cfg.config_path = tmp_path / "target.json"
    cfg.save_config = Mock(return_value=False, side_effect=failure or None)
    with pytest.raises(ConfigSaveError):
        prepare(cfg, dest)
    assert cfg == {"retry_times": 7}
    assert not list(dest.glob(".imported_*"))
    assert not cfg.config_path.exists()
    del cfg.save_config
    prepare(cfg, dest)
    assert cfg["retry_times"] == 7 and cfg["fixed_poll_interval"] == 60
    assert source.read_bytes() == old
    assert (dest / ".imported_steam_status_monitor_shell").is_file()


def test_shell_preflight_uses_same_qq_identity_as_import(tmp_path):
    # The prefix looks like a OneBot self ID but belongs to a QQ OpenID.
    gid = "12345_67890"
    old, dest = tmp_path / "steam_status_monitor", tmp_path / "steam_status_monitor_V3"
    old.mkdir()
    dest.mkdir()
    state = f"group_{gid}_states.json"
    write(old / state, {SID: {"gameid": "42"}})
    write(old / "steam_groups.json", {gid: [SID]})
    write(dest / "notify_sessions.json", {gid: "original:GroupMessage:" + gid})
    cfg = Config(steam_group_mapping=[SID + "|other:GroupMessage:" + gid])
    context = SimpleNamespace(get_platform_inst=lambda _: SimpleNamespace(
        meta=lambda: SimpleNamespace(name="qq_official")))
    prepare(cfg, dest, SimpleNamespace(context=context))
    assert not (dest / state).exists()
    assert (old / state).is_file()
