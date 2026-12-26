"""通知偏好只读加载、接收范围校验和真实文件事务；仅使用 pytest 隔离目录。"""

import json
import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from src.application.services.monitor_admin import MonitorAdminService
from src.application.services.monitor_backup import project_monitor_payload
from src.domain.monitoring import MonitorStateStore, StateBackedMonitorMixin
from src.domain.monitoring.notification_policy import resolve_notification_policy
from src.infrastructure.persistence import plugin_data
from src.infrastructure.persistence.monitor_write import (
    NOTIFICATION_OVERRIDES_FILE, MonitorWriteError, monitor_batch, recover_monitor_files,
)
from src.infrastructure.persistence.plugin_data import PersistenceMixin

SID = "76561198000000001"
OTHER = "76561198000000002"
PUSH = "team_openid"


class Plugin(StateBackedMonitorMixin, PersistenceMixin):
    max_group_size = 20

    def __init__(self, root):
        self.data_dir = str(root)
        recover_monitor_files(root)
        self.monitor_state = MonitorStateStore(group_steam_ids={"111": [SID], "222": [OTHER]})
        self.push_groups = {SID: [PUSH]}
        self.rank_push_groups = ["333"]
        self.notify_sessions = {gid: f"bot:GroupMessage:{gid}" for gid in ("111", "222", PUSH)}
        self._bind_data = {}
        self._load_group_switches()
        self._load_notification_overrides()
        self.admin = MonitorAdminService(self)

    def policy(self, gid=PUSH, sid=SID, kind="end"):
        return resolve_notification_policy(
            {"notify_quiet_hours": "23,8"}, recipient_group_id=gid, kind=kind, sid=sid,
            overrides=self.notification_overrides, group_achievement_enabled=self.group_achievement_enabled,
        )


def test_legacy_switches_no_write_and_v1_projection_unchanged(tmp_path):
    switches = tmp_path / "group_switches.json"
    original = b'{"achievement":{"111":false}}'
    switches.write_bytes(original)
    p = Plugin(tmp_path)
    assert not p.notification_overrides and list(tmp_path.iterdir()) == [switches]
    assert not p.policy("111", kind="achievement").enabled
    before = project_monitor_payload(p)
    p.admin.set_notification_overrides("111", {"types": {"achievement": True}})
    fresh = Plugin(tmp_path)
    assert fresh.policy("111", kind="achievement").enabled
    assert switches.read_bytes() == original and project_monitor_payload(fresh) == before
    fresh.admin.set_notification_overrides("111", {})
    assert not Plugin(tmp_path).policy("111", kind="achievement").enabled


def test_sparse_roundtrip_and_reset_isolate_recipients(tmp_path):
    p = Plugin(tmp_path)
    data = {"types": {"end": False}, "notify_quiet_hours": [22, 7],
            "players": {SID: {"types": {"end": True}, "notify_quiet_hours": "8,8"}}}
    with monitor_batch(p):
        assert p.admin.set_notification_overrides(PUSH, data).changed
        p.admin.set_notification_overrides("333", {"types": {"rank": False}})
        assert not list(tmp_path.iterdir())
    data["players"][SID]["types"]["end"] = False
    assert p.policy().enabled
    saved = json.loads((tmp_path / NOTIFICATION_OVERRIDES_FILE).read_text(encoding="utf-8"))
    assert saved[PUSH]["notify_quiet_hours"] == "22,7"
    fresh = Plugin(tmp_path)
    assert saved == fresh.notification_overrides
    assert fresh.policy().enabled and fresh.policy().quiet_hours is None
    assert not fresh.policy(sid=None).enabled and fresh.policy(sid=None).quiet_hours == (22, 7)
    assert fresh.policy("111").quiet_hours == (23, 8)
    assert not fresh.policy("333", kind="rank").enabled
    with patch("os.replace") as replace:
        assert not fresh.admin.set_notification_overrides(PUSH, saved[PUSH]).changed
        replace.assert_not_called()
    assert fresh.admin.set_notification_overrides(PUSH, {"types": {}, "players": {SID: {}}}).changed
    p._load_notification_overrides()
    assert p.notification_overrides == {"333": saved["333"]}
    assert p.policy().quiet_hours == (23, 8)


@pytest.mark.parametrize("gid,entry", [
    ("default", {}), (" 111", {}), ("444", {"types": {"rank": True}}),
    (PUSH, None), (PUSH, {"unknown": "private"}), (PUSH, {"notify_quiet_hours": "24,8"}),
    (PUSH, {"types": {"end": 0}}), (PUSH, {"types": {"new": True}}),
    (PUSH, {"players": {"bad": {"types": {"end": True}}}}),
    (PUSH, {"players": {SID: {"types": {"rank": False}}}}),
    (PUSH, {"players": {OTHER: {"types": {"end": True}}}}),
    ("333", {"players": {SID: {"types": {"end": True}}}}),
])
def test_invalid_or_unrelated_submission_rejected_before_write(tmp_path, gid, entry):
    p = Plugin(tmp_path)
    with pytest.raises(ValueError) as error:
        p.admin.set_notification_overrides(gid, entry)
    assert "private" not in str(error.value)
    assert not p.notification_overrides and not list(tmp_path.iterdir())


def test_invalid_disk_fields_inherit_without_discarding_valid_siblings(tmp_path):
    path = tmp_path / NOTIFICATION_OVERRIDES_FILE
    original = json.dumps({PUSH: {
        "types": {"end": False}, "notify_quiet_hours": "24,8",
        "players": {SID: {"types": {"end": "false", "start": False, "rank": True}}},
    }})
    path.write_text(original, encoding="utf-8")
    p = Plugin(tmp_path)
    assert not p.policy().enabled and p.policy().enabled_source == "group"
    assert p.policy().quiet_source == "global" and p.policy().quiet_hours == (23, 8)
    assert not p.policy(kind="start").enabled
    assert p.policy(kind="rank").enabled_source == "global"
    with pytest.raises(MonitorWriteError, match="重载"):
        p.admin.set_notification_overrides(PUSH, {})
    assert not p.policy().enabled and path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("raw", [b'{"private":', b"[]", b'{"111":{},"111":{}}', b"\xff"])
def test_unreadable_reload_protects_disk_and_last_valid_state(tmp_path, monkeypatch, raw):
    log = Mock()
    monkeypatch.setattr(plugin_data, "logger", log)
    p = Plugin(tmp_path)
    p.admin.set_notification_overrides(PUSH, {"types": {"end": False}})
    path = tmp_path / NOTIFICATION_OVERRIDES_FILE
    path.write_bytes(raw)
    p._load_notification_overrides()
    assert not p.policy().enabled and not Plugin(tmp_path).notification_overrides
    with pytest.raises(MonitorWriteError):
        p.admin.set_notification_overrides(PUSH, {})
    assert path.read_bytes() == raw and "private" not in repr(log.mock_calls)
    path.write_bytes(b"{}")
    p._load_notification_overrides()
    assert p.admin.set_notification_overrides(PUSH, {"types": {"end": False}}).changed


@pytest.mark.parametrize("fail_on", [NOTIFICATION_OVERRIDES_FILE, "steam_groups.json"])
def test_replace_failure_rolls_back_memory_and_files(tmp_path, fail_on):
    p = Plugin(tmp_path)
    p.admin.set_notification_overrides(PUSH, {"types": {"end": False}})
    p._save_group_steam_ids()
    original = p.notification_overrides
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    replace = os.replace

    def fail(src, dst):
        if Path(dst).name == fail_on:
            raise PermissionError("private")
        replace(src, dst)

    with patch("os.replace", side_effect=fail), pytest.raises(MonitorWriteError) as error:
        with monitor_batch(p):
            p.admin.set_notification_overrides(PUSH, {})
            if fail_on == "steam_groups.json":
                p.admin.add_group("444")
    assert "private" not in str(error.value)
    assert p.notification_overrides is original and not p.policy().enabled
    assert "444" not in p.group_steam_ids
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before
    assert not Plugin(tmp_path).policy().enabled
