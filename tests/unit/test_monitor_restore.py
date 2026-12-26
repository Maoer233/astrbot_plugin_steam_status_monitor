"""恢复预览、一次性确认、保护和批次提交。使用隔离备份存储、内存状态和合成目录。"""

import io
import json
import os
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.services import monitor_admin
from src.application.services.monitor_backup import MonitorBackupError, encode_backup, project_monitor_payload
from src.application.services.monitor_control import MonitorControlService
from src.application.services.monitor_restore import RestoreConfirmations, preview_restore
from src.application.services.session_quit import SessionQuitMixin
from src.domain.monitoring import MonitorStateStore, StateBackedMonitorMixin
from src.domain.monitoring.session import PlayingSession
from src.infrastructure.persistence import monitor_backup_store as storage, monitor_write
from src.infrastructure.persistence.plugin_data import PersistenceMixin


A, B, C, OTHER = (str(76561198000000000 + n) for n in range(1, 5))
BOT, NEW = "private-bot", "private-new"
OPEN = "open_group_ABC-123"
DIRECTORY = {BOT: {"10", "20", "30", OPEN}, NEW: {"20", OPEN}}


@pytest.fixture
def plugin():
    return SimpleNamespace(
        monitor_state=SimpleNamespace(group_steam_ids={"10": [A, B], "20": [], "40": []},
                                      playing_sessions={A: "private-playing"}),
        push_groups={A: ["20", "30"], B: ["30"]},
        notify_sessions={"10": BOT + ":GroupMessage:0_10", "20": BOT + ":GroupMessage:0_20",
                         "30": BOT + ":GroupMessage:0_30", "99": "private-outside"},
        group_monitor_enabled={"20": False, "99": False}, group_achievement_enabled={"30": True},
        _bind_data={"private-account": {"sid": A, "nickname": "private-name"},
                    "__remark:" + B: {"sid": B, "nickname": "private-note"},
                    "private-unrelated": {"sid": OTHER, "nickname": "private-other"}},
        max_group_size=3, config={"key": "private-key"},
    )


@pytest.fixture
def target():
    return {
        "groups": {"10": [], "20": [A, C]},
        "routes": {A: [OPEN, "10"]},
        "sessions": {"10": BOT + ":GroupMessage:0_10", "20": NEW + ":GroupMessage:0_20",
                     OPEN: NEW + ":GroupMessage:" + OPEN},
        "switches": {"monitor": {}, "achievement": {"10": False}},
        "bindings": {"private-account": {"sid": A, "nickname": "private-edited"},
                     "private-added": {"sid": C, "nickname": "private-new-name"}},
    }


@pytest.fixture
def preview(tmp_path, plugin, monkeypatch):
    store = storage.MonitorBackupStore(tmp_path)

    def snapshot():
        return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in tmp_path.rglob("*")}

    def run(payload, directory=DIRECTORY, *, prepare=None):
        item = store.create(payload, max_group_size=3)
        if prepare:
            prepare(tmp_path, item["id"])
        files, state, membership = snapshot(), deepcopy(plugin), deepcopy(directory)
        original_open = io.open

        def read_only(path, mode="r", *args, **kwargs):
            assert mode in ("rb", "r")
            return original_open(path, mode, *args, **kwargs)

        try:
            with monkeypatch.context() as guard:
                guard.setattr(io, "open", read_only)
                guard.setattr(storage, "_atomic_write", lambda *_: pytest.fail("preview wrote data"))
                result = preview_restore(plugin, store, item["id"], membership=directory)
        except MonitorBackupError as exc:
            assert "private" not in str(exc) and str(tmp_path) not in str(exc)
            raise
        finally:
            assert snapshot() == files
            assert plugin == state and directory == membership
        public = json.dumps(result, ensure_ascii=False)
        for hidden in ("private", "GroupMessage", "__remark:", OTHER, "sha256", item["id"], str(tmp_path)):
            assert hidden not in public
        return result

    return run


def test_replace_move_stop_add_empty_and_push_only(preview, target):
    result = preview(target)
    assert result["changed"] and result["issues"] == []
    assert result["high_impact"] == {
        "removed_groups": 2, "stopped": 1, "switched": 1, "removed_routes": 3,
        "removed_bindings": 1, "changed_sessions": 3,
    }
    moved, stopped, added = result["players"]
    assert moved == {
        "steamid": A, "before": {"primary": "10", "routes": ["20", "30"]},
        "after": {"primary": "20", "routes": [OPEN, "10"]},
        "added": [OPEN, "10"], "removed": ["20", "30"],
        "bindings": {"added": 0, "removed": 0, "renamed": 1},
    }
    assert stopped["steamid"] == B and stopped["after"]["primary"] is None
    assert stopped["bindings"]["removed"] == 1
    assert added["steamid"] == C and added["before"]["primary"] is None
    assert added["bindings"]["added"] == 1
    groups = {row["group_id"]: row for row in result["groups"]}
    assert groups["10"]["after"] == {
        "registered": True, "primary": [], "push": [A], "session": True,
        "monitor": None, "achievement": False,
    }
    assert groups["20"]["before"]["monitor"] is False and groups["20"]["after"]["monitor"] is None
    assert groups["20"]["session_changed"]
    assert not groups["30"]["before"]["registered"] and groups["30"]["after"] is None
    assert groups["40"]["before"]["registered"] and groups["40"]["after"] is None
    assert groups[OPEN]["before"] is None and groups[OPEN]["after"]["push"] == [A]


def test_no_change_and_warnings_are_distinct(preview, plugin):
    payload = project_monitor_payload(plugin)
    payload["sessions"]["30"] = NEW + ":GroupMessage:0_30"
    plugin.notify_sessions["30"] = payload["sessions"]["30"]
    result = preview(payload, {BOT: {"10"}})
    assert not result["changed"] and not result["players"] and not result["groups"]
    assert {(i["group_id"], i["code"]) for i in result["issues"]} == {
        ("20", "disabled"), ("20", "left_group"), ("30", "directory_unknown"), ("40", "invalid_session"),
    }


def test_empty_target_is_not_noop(preview):
    result = preview({"groups": {}, "routes": {}, "sessions": {}, "bindings": {},
                      "switches": {"monitor": {}, "achievement": {}}}, {})
    assert result["changed"] and result["high_impact"]["stopped"] == 2
    assert result["high_impact"]["removed_groups"] == 4
    assert result["high_impact"]["removed_bindings"] == 2


def test_order_only_and_explicit_empty_are_visible(plugin, preview):
    payload = project_monitor_payload(plugin)
    payload["groups"]["10"].reverse()
    payload["routes"][A].reverse()
    result = preview(payload, {})
    assert [g["group_id"] for g in result["groups"]] == ["10"]
    assert result["groups"][0]["after"]["primary"] == [B, A]
    assert result["players"][0]["after"]["routes"] == ["30", "20"]
    assert not result["players"][0]["removed"] and not result["players"][0]["added"]
    plugin.push_groups.pop(B)
    payload = project_monitor_payload(plugin)
    payload["routes"][B] = []
    row, = preview(payload)["players"]
    assert row["before"]["routes"] is None and row["after"]["routes"] == []


def test_binding_only_reassignment_is_counted_on_both_players(plugin, preview):
    payload = project_monitor_payload(plugin)
    payload["bindings"]["private-account"]["sid"] = B
    result = preview(payload, {})
    assert not result["groups"]
    left, right = result["players"]
    assert left["bindings"]["removed"] == right["bindings"]["added"] == 1


@pytest.mark.parametrize("conflict", ["key", "nickname", "lost", "account", "session_removed", "switch"])
def test_outside_scope_collisions_are_not_overwritten(plugin, target, preview, conflict):
    if conflict == "key":
        target["bindings"]["private-unrelated"] = {"sid": A, "nickname": ""}
    elif conflict == "nickname":
        plugin._bind_data["private-added"] = {"sid": C, "nickname": "private-wrong"}
    elif conflict == "lost":
        plugin._bind_data["private-extra"] = {"sid": C, "nickname": "private-lost"}
    elif conflict == "switch":
        plugin.group_monitor_enabled[OPEN] = False
    else:
        plugin.notify_sessions[OPEN] = BOT + ":GroupMessage:" + OPEN
        if conflict == "session_removed":
            del target["sessions"][OPEN]
    with pytest.raises(MonitorBackupError, match="范围外"):
        preview(target)


def test_matching_external_records_and_missing_session(plugin, target, preview):
    plugin._bind_data["private-added"] = deepcopy(target["bindings"]["private-added"])
    plugin.notify_sessions[OPEN] = target["sessions"][OPEN]
    del target["sessions"]["10"]
    result = preview(target)
    assert result["issues"] == [{"code": "invalid_session", "group_id": "10"}]


@pytest.mark.parametrize("directory, reason", [
    ({BOT: {"10", "20", OPEN}}, "目录未知"), ({BOT: {"10", "20", OPEN}, NEW: {"20"}}, "不在目标群"),
    ({NEW: OPEN}, "数据无效"), ({BOT: {10}}, "数据无效"), (None, "数据无效"),
])
def test_membership_is_per_account_and_strict(target, preview, directory, reason):
    with pytest.raises(MonitorBackupError, match=reason):
        preview(target, directory)


@pytest.mark.parametrize("change", ["session", "route", "switch", "shared"])
def test_recheck_new_delivery_even_for_known_groups(plugin, preview, change):
    if change == "shared":
        plugin.group_monitor_enabled["10"] = False
        plugin.notify_sessions["30"] = NEW + ":GroupMessage:0_30"
    payload = project_monitor_payload(plugin)
    if change == "session":
        payload["sessions"]["10"] = NEW + ":GroupMessage:0_10"
    elif change == "route":
        payload["routes"][B].append("20")
    else:
        payload["switches"]["monitor"].pop("10" if change == "shared" else "20")
    with pytest.raises(MonitorBackupError, match="目录未知"):
        preview(payload, {BOT: {"10", "20"}} if change == "shared" else {})


@pytest.mark.parametrize("fault, reason", [
    ("pending", "尚未提交"), ("invalid", "监控关系"), ("limit", "容量"),
    ("journal", "未恢复"), ("corrupt", "完整性"), ("missing", "读取"),
])
def test_reject_unreliable_baseline_or_backup(plugin, preview, target, fault, reason):
    def prepare(root, ident):
        path = root / "monitor_backups" / ident / "snapshot.json"
        if fault == "pending":
            plugin._monitor_batch = True
        elif fault == "invalid":
            plugin.monitor_state.group_steam_ids["10"].append(A)
        elif fault == "limit":
            plugin.monitor_state.group_steam_ids["10"].remove(B)
            plugin.push_groups.pop(B)
            plugin.max_group_size = 1
        elif fault == "journal":
            (root / ".monitor-rollback.json").write_bytes(b"private-pending")
        elif fault == "corrupt":
            path.write_bytes(path.read_bytes().replace(b"private-edited", b"private-broken"))
        else:
            path.unlink()

    with pytest.raises(MonitorBackupError, match=reason):
        preview(target, prepare=prepare)


def test_uninitialized_proxy_is_not_materialized(tmp_path):
    plugin = StateBackedMonitorMixin()
    with pytest.raises(MonitorBackupError):
        preview_restore(plugin, storage.MonitorBackupStore(tmp_path), "a" * 32, membership={})
    assert not vars(plugin) and not list(tmp_path.iterdir())


ADMIN = "private-admin"


@pytest.fixture
def restore_case(plugin, target, tmp_path):
    store = storage.MonitorBackupStore(tmp_path)
    ident = store.create(target, max_group_size=3)["id"]
    clock = SimpleNamespace(now=1000.0)
    service = RestoreConfirmations(plugin, store, clock=lambda: clock.now)
    path = tmp_path / "monitor_backups" / ident / "snapshot.json"
    return SimpleNamespace(service=service, ident=ident, store=store, path=path, clock=clock)


@pytest.fixture
def pending(restore_case, monkeypatch):
    # 服务只允许读取原文件。模拟备份被替换的用例由测试本身直接修改隔离文件。
    monkeypatch.setattr(storage, "_atomic_write", lambda *_: pytest.fail("unexpected backup write"))
    return restore_case


def issue(pending, username=ADMIN):
    return pending.service.preview(pending.ident, username=username, membership=DIRECTORY)


def consume(pending, token, *, username=ADMIN, confirmed=True, membership=DIRECTORY):
    return pending.service.consume(pending.ident, username=username, token=token,
                                   confirmed=confirmed, membership=membership)


def test_confirm_rereads_once_and_returns_only_fresh_public_diff(plugin, pending, monkeypatch, tmp_path):
    before = deepcopy(plugin)
    files = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file()}
    reads = []
    load = pending.store.load

    def tracked(*args, **kwargs):
        reads.append(args[0])
        return load(*args, **kwargs)

    monkeypatch.setattr(pending.store, "load", tracked)
    reply = issue(pending)
    assert reads == [pending.ident] and reply["expires_in"] == pending.service.TTL_SECONDS
    assert set(reply) == {"preview", "token", "expires_in"}
    token = reply["token"]
    expected = deepcopy(reply["preview"])
    reply["preview"]["players"].clear()
    pending.clock.now += reply["expires_in"] - 0.01
    verified = consume(pending, token)
    assert verified == expected and verified["players"]
    for hidden in (token, pending.ident, "private", "GroupMessage", "sha256", "baseline", "digest"):
        assert hidden not in json.dumps(verified)
    with pytest.raises(MonitorBackupError, match="无效"):
        consume(pending, token)
    assert reads == [pending.ident, pending.ident]
    assert plugin == before
    assert {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file()} == files


def test_cancel_checks_identity_and_never_loads_backup(pending, monkeypatch):
    token = issue(pending)["token"]
    monkeypatch.setattr(pending.store, "load", lambda *_a, **_kw: pytest.fail("unexpected read"))
    with pytest.raises(MonitorBackupError, match="无效"):
        pending.service.cancel(pending.ident, username="other", token=token)
    pending.service.cancel(pending.ident, username=ADMIN, token=token)
    with pytest.raises(MonitorBackupError, match="无效"):
        consume(pending, token)
    with pytest.raises(MonitorBackupError, match="无效"):
        pending.service.cancel(pending.ident, username=ADMIN, token=token)


@pytest.mark.parametrize("username", [None, False, 123, "", "  "])
def test_missing_dashboard_identity_fails_before_access(pending, username, monkeypatch):
    token = issue(pending)["token"]
    monkeypatch.setattr(pending.store, "load", lambda *_a, **_kw: pytest.fail("unexpected read"))
    with pytest.raises(MonitorBackupError, match="登录"):
        issue(pending, username)
    with pytest.raises(MonitorBackupError, match="登录"):
        consume(pending, token, username=username)
    with pytest.raises(MonitorBackupError, match="登录"):
        pending.service.cancel(pending.ident, username=username, token=token)


def test_wrong_owner_id_and_token_do_not_consume_another_preview(pending):
    first = issue(pending)["token"]
    second = issue(pending, "other")["token"]
    assert first != second
    for token in (None, [], 1, "界" * 64, "x" * 64, first + " ", second):
        with pytest.raises(MonitorBackupError, match="无效") as exc:
            consume(pending, token)
        assert "private" not in str(exc.value) and second not in str(exc.value)
    other_id = ("1" if pending.ident[0] == "0" else "0") + pending.ident[1:]
    with pytest.raises(MonitorBackupError, match="无效"):
        pending.service.consume(other_id, username=ADMIN, token=first, confirmed=True, membership=DIRECTORY)
    assert consume(pending, first) == consume(pending, second, username="other")


@pytest.mark.parametrize("confirmed", [None, False, 1, "true", ["yes"]])
def test_require_explicit_boolean_confirmation(pending, confirmed):
    token = issue(pending)["token"]
    with pytest.raises(MonitorBackupError, match="明确确认"):
        consume(pending, token, confirmed=confirmed)
    assert consume(pending, token)["changed"]


def test_only_latest_preview_survives_and_restart_forgets_all(plugin, pending):
    first, latest = issue(pending)["token"], issue(pending)["token"]
    assert first != latest
    with pytest.raises(MonitorBackupError, match="无效"):
        consume(pending, first)
    restarted = RestoreConfirmations(plugin, pending.store)
    with pytest.raises(MonitorBackupError, match="无效"):
        restarted.consume(pending.ident, username=ADMIN, token=latest, confirmed=True, membership=DIRECTORY)
    assert consume(pending, latest)["changed"]


def test_no_change_revokes_previous_without_new_token(plugin, pending, target):
    token = issue(pending)["token"]
    plugin.monitor_state.group_steam_ids = target["groups"]
    plugin.push_groups = target["routes"]
    plugin.notify_sessions = target["sessions"]
    plugin.group_monitor_enabled = target["switches"]["monitor"]
    plugin.group_achievement_enabled = target["switches"]["achievement"]
    plugin._bind_data = target["bindings"]
    reply = issue(pending)
    assert not reply["preview"]["changed"] and reply["token"] is None and reply["expires_in"] == 0
    with pytest.raises(MonitorBackupError, match="无效"):
        consume(pending, token)


def test_expiry_boundary_and_capacity_reclaimed_without_background_job(pending):
    pending.service.MAX_PENDING = 1
    item = issue(pending)
    with pytest.raises(MonitorBackupError, match="过多"):
        issue(pending, "other")
    pending.clock.now += item["expires_in"]
    with pytest.raises(MonitorBackupError, match="过期"):
        consume(pending, item["token"])
    issue(pending)
    pending.clock.now += item["expires_in"]
    assert issue(pending, "other")["token"]


def test_expiry_during_recheck_and_reentrant_replay(pending, monkeypatch):
    token = issue(pending)["token"]
    load = pending.store.load

    def slow(*args, **kwargs):
        with pytest.raises(MonitorBackupError, match="无效"):
            consume(pending, token)
        pending.clock.now += pending.service.TTL_SECONDS
        return load(*args, **kwargs)

    monkeypatch.setattr(pending.store, "load", slow)
    with pytest.raises(MonitorBackupError, match="过期"):
        consume(pending, token)


@pytest.mark.parametrize("change", ["baseline", "backup", "capacity", "directory", "left", "invalid", "scope"])
def test_revalidate_all_inputs_then_burn_on_conflict(pending, plugin, target, change):
    if change == "directory":
        # 群 10 在前后都是 A 的分发目标，不属于新增投递，归属变化只影响提示。
        plugin.monitor_state.group_steam_ids["10"].remove(A)
        plugin.monitor_state.group_steam_ids["40"].append(A)
        plugin.push_groups[A].append("10")
    item = issue(pending)
    directory = deepcopy(DIRECTORY)
    reason = "已变化"
    if change == "baseline":
        plugin._bind_data["private-account"]["nickname"] = "private-changed-again"
    elif change == "backup":
        target["bindings"]["private-account"]["nickname"] = "private-replaced"
        raw = encode_backup(target, created_at="2025-01-01T00:00:00Z", max_group_size=3)
        pending.path.write_bytes(raw)
    elif change == "capacity":
        plugin.max_group_size += 1
    elif change == "directory":
        directory[BOT].remove("10")
    elif change == "left":
        directory[NEW].remove(OPEN)
        reason = "不在目标群"
    elif change == "scope":
        plugin.notify_sessions[OPEN] = BOT + ":GroupMessage:" + OPEN
        reason = "范围外"
    else:
        pending.path.write_bytes(b"private-broken")
        reason = "无效"
    if change in ("baseline", "backup", "capacity"):
        # 脱敏展示完全相同仍须拒绝，不能只绑定可见差异。
        assert preview_restore(plugin, pending.store, pending.ident, membership=directory) == item["preview"]
    before = deepcopy(plugin)
    raw = pending.path.read_bytes()
    with pytest.raises(MonitorBackupError, match=reason) as exc:
        consume(pending, item["token"], membership=directory)
    assert "private" not in str(exc.value) and item["token"] not in str(exc.value)
    with pytest.raises(MonitorBackupError, match="预览无效"):
        consume(pending, item["token"])
    assert plugin == before and raw == pending.path.read_bytes()


@pytest.fixture
def protection(restore_case, plugin, tmp_path):
    plugin.data_dir = str(tmp_path)
    # 用生产保存器建立真实文件格式；不运行可能清理或回写的加载器。
    PersistenceMixin._save_group_steam_ids(plugin)
    PersistenceMixin._save_push_groups(plugin)
    PersistenceMixin._save_notify_session(plugin)
    PersistenceMixin._save_group_switches(plugin)
    PersistenceMixin._save_bind_data(plugin)
    (tmp_path / "playing_sessions.json").write_bytes(b"private-excluded")
    return restore_case


def live_files(root):
    return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in root.iterdir() if p.is_file()}


def prepare(case, token, confirmed=True):
    return case.service.prepare(case.ident, username=ADMIN, token=token,
                                confirmed=confirmed, membership=DIRECTORY)


def test_protection_saves_current_not_target_and_reopens_published_copy(protection, tmp_path, plugin, monkeypatch):
    item = issue(protection)
    before, files = deepcopy(plugin), live_files(tmp_path)
    original = protection.path.read_bytes()
    reads = []
    load = protection.store.load

    def track(key, **kwargs):
        reads.append(key)
        return load(key, **kwargs)

    monkeypatch.setattr(protection.store, "load", track)
    result = prepare(protection, item["token"])
    saved = result["before_backup"]
    assert saved["id"] != protection.ident
    assert reads == [protection.ident, saved["id"]]
    assert result["preview"] == item["preview"]
    reopened = storage.MonitorBackupStore(tmp_path)
    assert len(reopened.list_backups(max_group_size=3)) == 2
    payload = reopened.load(saved["id"], max_group_size=3)["payload"]
    assert payload == project_monitor_payload(before)
    for hidden in ("private-unrelated", "private-outside", "private-playing", "private-key", OTHER):
        assert hidden not in json.dumps(payload)
    for hidden in (item["token"], "private", "GroupMessage", "sha256", str(tmp_path)):
        assert hidden not in json.dumps(result)
    with pytest.raises(MonitorBackupError, match="预览无效"):
        prepare(protection, item["token"])
    assert protection.path.read_bytes() == original
    assert plugin == before and live_files(tmp_path) == files


def test_first_use_absent_empty_files_and_legacy_switches(restore_case, tmp_path, plugin):
    plugin.data_dir = str(tmp_path)
    plugin.monitor_state.group_steam_ids.clear()
    plugin.push_groups.clear()
    plugin._bind_data.clear()
    plugin.notify_sessions.clear()
    plugin.group_monitor_enabled.clear()
    plugin.group_achievement_enabled.clear()
    (tmp_path / "group_switches.json").write_bytes(b'{"monitor":{}}')
    before, files = deepcopy(plugin), live_files(tmp_path)
    saved = prepare(restore_case, issue(restore_case)["token"])["before_backup"]
    assert saved["group_count"] == saved["player_count"] == 0
    assert plugin == before and live_files(tmp_path) == files


@pytest.mark.parametrize("fault", [
    "missing", "duplicate", "corrupt", "wrong_type", "switch_type", "routes", "outside_session",
    "outside_binding", "permission", "wrong_root", "journal", "disappeared", "reparse",
])
def test_unreliable_disk_rejected_before_backup(protection, plugin, tmp_path, monkeypatch, fault):
    token = issue(protection)["token"]
    groups = tmp_path / "steam_groups.json"
    if fault == "missing":
        groups.unlink()
    elif fault == "duplicate":
        groups.write_bytes(b'{"10":[],' + groups.read_bytes()[1:])
    elif fault == "corrupt":
        groups.write_bytes(b"private-error")
    elif fault == "wrong_type":
        groups.write_bytes(b"[]")
    elif fault == "switch_type":
        switches = tmp_path / "group_switches.json"
        switches.write_bytes(switches.read_bytes().replace(b"false", b"0"))
    elif fault == "routes":
        (tmp_path / "push_groups.json").write_text(
            json.dumps({A: ["30", "20"], B: ["30"]}), encoding="utf-8")
    elif fault in ("outside_session", "outside_binding"):
        filename = "notify_sessions.json" if fault == "outside_session" else "bind_data.json"
        path = tmp_path / filename
        path.write_bytes(path.read_bytes().replace(b"private-out", b"private-new").replace(
            b"private-other", b"private-changed"))
    elif fault == "wrong_root":
        plugin.data_dir = str(tmp_path / "other")
    elif fault == "journal":
        (tmp_path / ".monitor-rollback.json").write_bytes(b"private-journal")

    before, files = deepcopy(plugin), live_files(tmp_path)
    monkeypatch.setattr(storage, "_atomic_write", lambda *_: pytest.fail("unexpected write"))
    with monkeypatch.context() as guard:
        if fault in ("permission", "disappeared"):
            original = Path.open

            def fail_read(path, *args, **kwargs):
                if path == groups:
                    error = PermissionError if fault == "permission" else FileNotFoundError
                    raise error("private-read")
                return original(path, *args, **kwargs)

            guard.setattr(Path, "open", fail_read)
        elif fault == "reparse":
            lstat = Path.lstat

            def linked(path):
                info = lstat(path)
                if path == groups:
                    return SimpleNamespace(st_mode=info.st_mode,
                                           st_file_attributes=storage.stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return info

            guard.setattr(Path, "lstat", linked)
        with pytest.raises(MonitorBackupError, match="持久化|未恢复") as exc:
            prepare(protection, token)
    assert "private" not in str(exc.value) and str(tmp_path) not in str(exc.value)
    assert plugin == before and live_files(tmp_path) == files
    assert list(protection.path.parent.parent.iterdir()) == [protection.path.parent]
    with pytest.raises(MonitorBackupError, match="预览无效"):
        prepare(protection, token)


@pytest.mark.parametrize("fault", ["write", "staged", "published", "different", "drift", "memory", "outside"])
def test_failed_protection_never_commits_or_retries(protection, plugin, tmp_path, monkeypatch, fault):
    token = issue(protection)["token"]
    before, files = deepcopy(plugin), live_files(tmp_path)
    original = protection.path.read_bytes()
    write, read = storage._atomic_write, storage._read
    writes = []

    def inject_write(path, raw):
        writes.append(path)
        if fault == "write":
            raise PermissionError("private-write")
        write(path, original if fault == "staged" else raw)

    def inject_read(folder, limit, **kwargs):
        if folder != protection.path.parent and not folder.name.startswith(".pending-"):
            if fault == "published":
                raise OSError("private-read")
            if fault == "different":
                return read(protection.path.parent, limit)
            if fault == "drift":
                (tmp_path / "push_groups.json").write_bytes(b"{}")
            if fault == "memory":
                plugin.push_groups[A].reverse()
                before.push_groups[A].reverse()
            if fault == "outside":
                plugin.notify_sessions[OPEN] = before.notify_sessions[OPEN] = BOT + ":GroupMessage:" + OPEN
                PersistenceMixin._save_notify_session(plugin)
                files["notify_sessions.json"] = live_files(tmp_path)["notify_sessions.json"]
        return read(folder, limit, **kwargs)

    monkeypatch.setattr(storage, "_atomic_write", inject_write)
    monkeypatch.setattr(storage, "_read", inject_read)
    reason = {"memory": "状态已变化", "outside": "范围外", "drift": "持久化"}.get(fault, "保存|读取|回读")
    with pytest.raises(MonitorBackupError, match=reason) as exc:
        prepare(protection, token)
    assert "private" not in str(exc.value) and str(tmp_path) not in str(exc.value)
    with pytest.raises(MonitorBackupError, match="预览无效"):
        prepare(protection, token)
    assert len(writes) == 1 and protection.path.read_bytes() == original and plugin == before
    after = live_files(tmp_path)
    if fault == "drift":
        assert after.pop("push_groups.json")[1] == b"{}"  # 保留外部变化，不回写。
        files.pop("push_groups.json")
    assert after == files
    published = list(protection.path.parent.parent.iterdir())
    assert len(published) == (1 if fault in ("write", "staged") else 2)
    assert all(not path.name.startswith(".pending-") for path in published)


def test_noop_or_unconfirmed_never_creates_protection(protection, plugin, tmp_path, monkeypatch):
    item = issue(protection)
    before, files = deepcopy(plugin), live_files(tmp_path)
    same = protection.store.create(project_monitor_payload(plugin), max_group_size=3)["id"]
    monkeypatch.setattr(storage, "_atomic_write", lambda *_: pytest.fail("unexpected write"))
    with pytest.raises(MonitorBackupError, match="明确确认"):
        prepare(protection, item["token"], confirmed=False)
    protection.ident = same
    noop = issue(protection)
    assert not noop["preview"]["changed"] and noop["token"] is None
    with pytest.raises(MonitorBackupError, match="预览无效"):
        prepare(protection, noop["token"])
    assert len(protection.store.list_backups(max_group_size=3)) == 2
    assert plugin == before and live_files(tmp_path) == files


def commit(case, token, *, confirmed=True):
    return case.service.commit(case.ident, username=ADMIN, token=token,
                               confirmed=confirmed, membership=DIRECTORY)


def assert_protected(case, expected):
    items = case.store.list_backups(max_group_size=3)
    assert len(items) == 2 and all(item["valid"] for item in items)
    saved, = [item for item in items if item["id"] != case.ident]
    assert case.store.load(saved["id"], max_group_size=3)["payload"] == expected
    return saved


def test_commit_matches_preview_one_batch_and_keeps_unrelated_records(protection, plugin, tmp_path,
                                                                     target, monkeypatch):
    plugin._bind_data["private-account"]["local"] = "private-extra"
    plugin._bind_data["private-unrelated"]["local"] = "private-outside"
    PersistenceMixin._save_bind_data(plugin)
    before = deepcopy(plugin)
    original = protection.path.read_bytes()
    excluded = live_files(tmp_path)["playing_sessions.json"]
    groups = plugin.monitor_state.group_steam_ids
    bindings = plugin._bind_data
    batches = []
    write = monitor_write._commit

    def track(directory, updates):
        assert_protected(protection, project_monitor_payload(before))
        batches.append(set(updates))
        write(directory, updates)

    monkeypatch.setattr(monitor_write, "_commit", track)
    item = issue(protection)
    result = commit(protection, item["token"])
    assert batches == [{"steam_groups.json", "push_groups.json", "notify_sessions.json",
                        "group_switches.json", "bind_data.json"}]
    assert result["preview"] == item["preview"]
    assert result["before_backup"] == assert_protected(protection, project_monitor_payload(before))
    assert not hasattr(plugin, "_monitor_batch") and not (tmp_path / ".monitor-rollback.json").exists()
    assert protection.path.read_bytes() == original
    assert groups is plugin.monitor_state.group_steam_ids and bindings is plugin._bind_data
    assert project_monitor_payload(plugin) == target
    assert not issue(protection)["preview"]["changed"]
    assert plugin.notify_sessions == {**target["sessions"], "99": before.notify_sessions["99"]}
    assert plugin.group_monitor_enabled == {"99": False}
    assert plugin.group_achievement_enabled == {"10": False}
    assert bindings["private-account"]["local"] == "private-extra"
    assert bindings["private-unrelated"] == before._bind_data["private-unrelated"]
    assert "__remark:" + B not in bindings
    assert plugin.monitor_state.playing_sessions == before.monitor_state.playing_sessions
    assert live_files(tmp_path)["playing_sessions.json"] == excluded
    for name, expected in {
        "steam_groups.json": target["groups"], "push_groups.json": target["routes"],
        "notify_sessions.json": plugin.notify_sessions, "bind_data.json": bindings,
        "group_switches.json": {"monitor": {"99": False}, "achievement": {"10": False}},
    }.items():
        assert json.loads((tmp_path / name).read_bytes()) == expected
    for hidden in (item["token"], "private", "GroupMessage", "sha256", str(tmp_path)):
        assert hidden not in json.dumps(result)
    result["preview"]["players"][0]["after"]["routes"].clear()
    assert plugin.push_groups == target["routes"]
    with pytest.raises(MonitorBackupError, match="预览无效"):
        commit(protection, item["token"])
    assert len(batches) == 1


def test_commit_empty_removes_only_monitored_records(protection, plugin):
    empty = {"groups": {}, "routes": {}, "sessions": {}, "bindings": {},
             "switches": {"monitor": {}, "achievement": {}}}
    protection.ident = protection.store.create(empty, max_group_size=3)["id"]
    item = issue(protection)
    assert item["preview"]["high_impact"]["stopped"] == 2
    assert commit(protection, item["token"])["preview"] == item["preview"]
    assert project_monitor_payload(plugin) == empty
    assert set(plugin._bind_data) == {"private-unrelated"}
    assert plugin.notify_sessions == {"99": "private-outside"}
    assert plugin.group_monitor_enabled == {"99": False}


def test_binding_only_commit_preserves_other_files_and_does_not_transfer_metadata(protection, plugin, tmp_path):
    plugin._bind_data["private-account"]["local"] = "private-old-owner"
    PersistenceMixin._save_bind_data(plugin)
    payload = project_monitor_payload(plugin)
    payload["bindings"]["private-account"]["sid"] = B
    protection.ident = protection.store.create(payload, max_group_size=3)["id"]
    files = live_files(tmp_path)
    commit(protection, issue(protection)["token"])
    after = live_files(tmp_path)
    assert after.pop("bind_data.json") != files.pop("bind_data.json")
    assert after == files
    assert plugin._bind_data["private-account"] == payload["bindings"]["private-account"]
    assert project_monitor_payload(plugin) == payload


@pytest.mark.parametrize("filename", [
    ".monitor-rollback.json", "steam_groups.json", "push_groups.json", "notify_sessions.json",
    "group_switches.json", "bind_data.json",
])
def test_commit_replace_failure_rolls_back_memory_and_original_bytes(protection, plugin, tmp_path,
                                                                  filename, monkeypatch):
    before = deepcopy(plugin)
    original = protection.path.read_bytes()
    files = {name: raw for name, (_, raw) in live_files(tmp_path).items()}
    groups, routes = plugin.monitor_state.group_steam_ids, plugin.push_groups
    replace = os.replace
    failures = []

    def fail(src, dst):
        if Path(dst) == tmp_path / filename:
            failures.append(filename)
            raise PermissionError("private-error")
        replace(src, dst)

    token = issue(protection)["token"]
    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(monitor_write.MonitorWriteError, match="保存失败") as exc:
        commit(protection, token)
    assert "private" not in str(exc.value) and str(tmp_path) not in str(exc.value)
    assert failures == [filename] and protection.path.read_bytes() == original
    assert plugin == before and not hasattr(plugin, "_monitor_batch")
    assert plugin.monitor_state.group_steam_ids is groups and plugin.push_groups is routes
    assert {name: raw for name, (_, raw) in live_files(tmp_path).items()} == files
    assert_protected(protection, project_monitor_payload(before))
    with pytest.raises(MonitorBackupError, match="预览无效"):
        commit(protection, token)


def test_commit_late_failure_removes_new_files_and_restores_legacy_groups(restore_case, plugin,
                                                                        tmp_path, monkeypatch):
    plugin.data_dir = str(tmp_path)
    plugin.group_steam_ids = {}
    del plugin.monitor_state
    for mapping in (plugin.push_groups, plugin.notify_sessions, plugin.group_monitor_enabled,
                    plugin.group_achievement_enabled, plugin._bind_data):
        mapping.clear()
    before = deepcopy(plugin)
    write = monitor_write._atomic_write

    def fail_last(path, contents):
        if path.name == "bind_data.json":
            assert (tmp_path / "steam_groups.json").is_file()
            raise PermissionError("private-error")
        write(path, contents)

    monkeypatch.setattr(monitor_write, "_atomic_write", fail_last)
    with pytest.raises(monitor_write.MonitorWriteError, match="保存失败"):
        commit(restore_case, issue(restore_case)["token"])
    assert plugin == before and live_files(tmp_path) == {}
    assert_protected(restore_case, project_monitor_payload(before))


@pytest.mark.parametrize("failure", ["expired", "target", "protection"])
def test_commit_stops_before_relation_write_on_guard_failure(protection, plugin, tmp_path, monkeypatch, failure):
    token = issue(protection)["token"]
    before, files = deepcopy(plugin), live_files(tmp_path)
    create = protection.store.create

    def intercept(*args, **kwargs):
        if failure == "protection":
            raise MonitorBackupError("保存监控备份失败")
        saved = create(*args, **kwargs)
        if failure == "expired":
            protection.clock.now += protection.service.TTL_SECONDS
        else:
            protection.path.write_bytes(encode_backup(project_monitor_payload(plugin),
                                                       created_at="2025-01-01T00:00:00Z", max_group_size=3))
        return saved

    monkeypatch.setattr(protection.store, "create", intercept)
    monkeypatch.setattr(monitor_write, "_commit", lambda *_: pytest.fail("unexpected relation write"))
    expected = {"expired": "过期", "target": "目标已变化", "protection": "备份失败"}
    with pytest.raises(MonitorBackupError, match=expected[failure]):
        commit(protection, token)
    assert plugin == before and live_files(tmp_path) == files
    if failure != "protection":
        assert_protected(protection, project_monitor_payload(before))


def test_post_commit_check_failure_reports_saved_not_rollback(protection, plugin, target, monkeypatch):
    original = project_monitor_payload(plugin)
    verify = protection.store.verify_baseline

    def verify_before_only(instance, payload):
        if payload == target:
            raise MonitorBackupError("private-error")
        verify(instance, payload)

    monkeypatch.setattr(protection.store, "verify_baseline", verify_before_only)
    token = issue(protection)["token"]
    with pytest.raises(monitor_write.MonitorWriteError, match="已提交.*勿重复") as exc:
        commit(protection, token)
    assert "private" not in str(exc.value)
    assert project_monitor_payload(plugin) == target
    verify(plugin, target)
    assert_protected(protection, original)
    with pytest.raises(MonitorBackupError, match="预览无效"):
        commit(protection, token)


class RuntimePlugin(StateBackedMonitorMixin, PersistenceMixin, SessionQuitMixin):
    pass


@pytest.fixture
def runtime(plugin, target, tmp_path, monkeypatch):
    p = RuntimePlugin()
    vars(p).update(vars(plugin))
    p.monitor_state = MonitorStateStore(group_steam_ids=plugin.monitor_state.group_steam_ids)
    p.group_steam_ids["30"] = [OTHER]
    target["groups"]["30"] = [OTHER]
    target["sessions"]["30"] = p.notify_sessions["30"]
    target["bindings"]["private-unrelated"] = p._bind_data["private-unrelated"].copy()
    p.data_dir = str(tmp_path)
    p.monitor_admin = monitor_admin.MonitorAdminService(p)
    p.monitor_control = MonitorControlService(p)
    p.running_groups = {"10", "30"}
    p.API_KEY = "fake"
    p.config = {"enable_game_end_notify": False}
    p.ranking_service = Mock()
    p.owned_games = Mock()
    p._presence_online_since = {A: 101, B: 102, OTHER: 103}
    p._presence_pending_offline = {B: {"time": 104}}
    p._presence_settled_offline_at = {B: 100}
    p._session_meta = {}
    p.achievement_snapshots = {}
    p.achievement_poll_tasks = {}
    p.achievement_periodic_check = Mock()
    # 不启动真实协程；在调用边界检查任务操作严格晚于批次提交。
    def after_commit(*args):
        assert not hasattr(p, "_monitor_batch")
        assert not (tmp_path / ".monitor-rollback.json").exists()
        assert json.loads((tmp_path / "playing_sessions.json").read_bytes()) == p.session_service.dump()

    create = Mock(side_effect=lambda coro: after_commit() or Mock())
    monkeypatch.setattr(monitor_admin, "asyncio", SimpleNamespace(create_task=create))
    p.owned_games.forget_and_flush.side_effect = after_commit
    for gid, sid in (("10", A), ("10", B), ("30", OTHER)):
        p.playing_sessions[gid, sid] = PlayingSession(
            sid, "42", 100, "confirming_exit" if sid == A else "playing", gid,
            exit_deadline=400 if sid == A else None, exited_at=220 if sid == A else None,
        )
        p._session_meta[gid, sid] = {"game_name": "game", "player_name": sid}
        p.group_last_states.setdefault(gid, {})[sid] = {"gameid": "42"}
        p.group_last_quit_times.setdefault(gid, {})[sid] = {"41": 90}
        p.group_pending_logs.setdefault(gid, {})[sid] = {"42": {"notified": True}}
        p.next_poll_time.setdefault(gid, {})[sid] = 300
        p._pending_end_notifications.setdefault(gid, []).append({"sid": sid})
        p.achievement_snapshots[gid, sid, "42"] = {"value": 1}
        task = Mock()
        task.done.return_value = False
        task.cancel.side_effect = after_commit
        p.achievement_poll_tasks[gid, sid, "42"] = task
    with monitor_write.monitor_batch(p):
        p._save_group_steam_ids()
        p._save_push_groups()
        p._save_notify_session()
        p._save_group_switches()
        p._save_bind_data()
        p._save_persistent_data(force=True)
    store = storage.MonitorBackupStore(tmp_path)
    return SimpleNamespace(plugin=p, store=store, service=RestoreConfirmations(p, store),
                           tasks=p.achievement_poll_tasks.copy(), create=create)


def runtime_ticket(case, payload):
    case.ident = case.store.create(payload, max_group_size=3)["id"]
    return issue(case)["token"]


@pytest.mark.asyncio
async def test_restore_runtime_moves_once_stops_without_settling_and_keeps_other(runtime, target,
                                                                                tmp_path, monkeypatch):
    p = runtime.plugin
    untouched = p.session_service.get("30", OTHER)
    token = runtime_ticket(runtime, target)
    write = monitor_write._commit
    batches = []

    def track(directory, updates):
        batches.append(set(updates))
        assert not runtime.create.called and not p.owned_games.forget_and_flush.called
        assert all(not task.cancel.called for task in runtime.tasks.values())
        write(directory, updates)

    monkeypatch.setattr(monitor_write, "_commit", track)
    commit(runtime, token)
    assert len(batches) == 1
    assert {"steam_groups.json", "playing_sessions.json", "group_20_states.json"} <= batches[0]
    assert project_monitor_payload(p) == target
    assert p.running_groups == {"20", "30"}
    assert sorted(sid for gid in p.running_groups for sid in p.group_steam_ids[gid]) == [A, C, OTHER]
    assert p.next_poll_time == {"20": {A: 300}, "30": {OTHER: 300}}
    assert p.group_last_states["20"] == {A: {"gameid": "42"}}
    assert p.group_last_quit_times["20"] == {A: {"41": 90}}
    assert p.group_pending_logs["20"] == {A: {"42": {"notified": True}}}
    assert p._pending_end_notifications == {"20": [{"sid": A}], "30": [{"sid": OTHER}]}
    assert p._presence_online_since == {A: 101, OTHER: 103}
    assert not p._presence_pending_offline and not p._presence_settled_offline_at
    assert set(p.playing_sessions) == set(p._session_meta) == {("20", A), ("30", OTHER)}
    assert p.session_service.get("30", OTHER) is untouched
    assert p.session_service.get("20", A) == PlayingSession(A, "42", 100, "confirming_exit", "20", 400, 220)
    assert json.loads((tmp_path / "playing_sessions.json").read_bytes()) == p.session_service.dump()
    assert json.loads((tmp_path / "group_10_states.json").read_bytes()) == {}
    p.owned_games.forget_and_flush.assert_called_once_with(B)
    runtime.tasks["10", A, "42"].cancel.assert_called_once()
    runtime.tasks["10", B, "42"].cancel.assert_called_once()
    runtime.tasks["30", OTHER, "42"].cancel.assert_not_called()
    assert set(p.achievement_snapshots) == set(p.achievement_poll_tasks) == {("20", A, "42"), ("30", OTHER, "42")}
    p.achievement_periodic_check.assert_called_once_with("20", A, "42", A, "game")
    runtime.create.assert_called_once()
    await p.session_service.tick_due(399)
    p.ranking_service.record_closed.assert_not_called()
    await p.session_service.tick_due(400)
    await p.session_service.tick_due(401)
    p.ranking_service.record_closed.assert_called_once()
    args = p.ranking_service.record_closed.call_args.args
    assert args[:5] == (A, "42", "game", 100, 220) and args[-1] == "20"


@pytest.mark.parametrize("reason", ["disabled", "missing_key", "missing_session"])
def test_restore_inactive_destination_never_restarts_tasks(runtime, target, reason):
    p = runtime.plugin
    if reason == "disabled":
        target["switches"]["monitor"]["20"] = False
    elif reason == "missing_key":
        p.API_KEY = ""
    else:
        del target["sessions"]["20"]
    commit(runtime, runtime_ticket(runtime, target))
    assert "20" not in p.running_groups and "20" not in p.next_poll_time
    assert p.session_service.get("20", A).started_at == 100
    runtime.tasks["10", A, "42"].cancel.assert_called_once()
    runtime.create.assert_not_called()
    assert project_monitor_payload(p) == target


def test_restore_only_routes_preserves_sessions_and_polling(runtime, tmp_path):
    p = runtime.plugin
    target = project_monitor_payload(p)
    target["routes"][A].remove("30")
    original = p.session_service.get("10", A)
    files = live_files(tmp_path)
    commit(runtime, runtime_ticket(runtime, target))
    after = live_files(tmp_path)
    assert after.pop("push_groups.json") != files.pop("push_groups.json")
    assert after == files
    assert p.session_service.get("10", A) is original
    assert p.running_groups == {"10", "30"} and p.achievement_poll_tasks == runtime.tasks
    assert all(not task.cancel.called for task in runtime.tasks.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("sid", [A, B])
async def test_restore_busy_player_rejected_before_migration(runtime, target, tmp_path, sid):
    p = runtime.plugin
    token = runtime_ticket(runtime, target)
    before = live_files(tmp_path)
    async with p.session_service._locks["10", sid]:
        with pytest.raises(MonitorBackupError, match="正在更新"):
            commit(runtime, token)
    assert live_files(tmp_path) == before and p.running_groups == {"10", "30"}
    assert p.achievement_poll_tasks == runtime.tasks and not runtime.create.called
    assert all(not task.cancel.called for task in runtime.tasks.values())


def test_restore_runtime_failure_restores_sessions_files_and_live_handles(runtime, target, tmp_path, monkeypatch):
    p = runtime.plugin
    token = runtime_ticket(runtime, target)
    state = deepcopy(p.monitor_state)
    baseline = project_monitor_payload(p)
    files = live_files(tmp_path)
    write = monitor_write._atomic_write

    def fail(path, contents):
        if path.name == "playing_sessions.json":
            assert json.loads((tmp_path / "steam_groups.json").read_bytes()) == target["groups"]
            assert p.session_service.get("20", A) and not p.session_service.get("10", B)
            raise PermissionError("synthetic")
        write(path, contents)

    monkeypatch.setattr(monitor_write, "_atomic_write", fail)
    with pytest.raises(monitor_write.MonitorWriteError, match="保存失败"):
        commit(runtime, token)
    assert p.monitor_state == state and project_monitor_payload(p) == baseline
    assert p.running_groups == {"10", "30"} and p.achievement_poll_tasks == runtime.tasks
    assert set(p._session_meta) == set(state.playing_sessions)
    assert p._presence_online_since[B] == 102 and p._presence_settled_offline_at[B] == 100
    assert all(not task.cancel.called for task in runtime.tasks.values())
    runtime.create.assert_not_called()
    p.owned_games.forget_and_flush.assert_not_called()
    p.ranking_service.record_closed.assert_not_called()
    assert {k: v[1] for k, v in live_files(tmp_path).items()} == {k: v[1] for k, v in files.items()}
    assert_protected(runtime, baseline)


def reload_runtime(root, ranking):
    """仅启动生产数据加载链；不构造宿主、联网客户端或后台任务。"""
    p = RuntimePlugin()
    p.data_dir = str(root)
    p.config = {"enable_game_end_notify": False}
    p.API_KEY = "fake"
    p.max_group_size = 3
    p.monitor_state = MonitorStateStore()
    p._presence_settled_offline_at = {}
    p.ranking_service = ranking
    p._load_group_steam_ids()
    p._load_notify_session()
    p._load_push_groups()
    p.monitor_admin = monitor_admin.MonitorAdminService(p)
    p._load_persistent_data()
    p.achievement_poll_tasks = {}
    p.achievement_snapshots = {}
    p._load_group_switches()
    p._platform_id = None
    p._auto_fill_notify_sessions()
    p.running_groups = p.monitor_admin.pollable_groups(p.notify_sessions)
    p.monitor_control = MonitorControlService(p)
    p._load_bind_data()
    store = storage.MonitorBackupStore(root)
    return SimpleNamespace(plugin=p, store=store, service=RestoreConfirmations(p, store))


@pytest.mark.asyncio
@pytest.mark.parametrize("close_before_reverse", [False, True])
async def test_reload_and_reverse_from_protection_settle_exactly_once(runtime, target, tmp_path,
                                                                    close_before_reverse):
    p = runtime.plugin
    ranking = p.ranking_service
    # 使用可通过正常启动校验的范围外会话，并保留不受监控的账号和扩展字段。
    outside = {"sid": "76561198000000005", "nickname": "outside", "local": 7}
    p.notify_sessions["99"] = BOT + ":GroupMessage:0_99"
    p._bind_data["outside"] = outside.copy()
    p._bind_data["private-account"]["local"] = 8
    with monitor_write.monitor_batch(p):
        p._save_notify_session()
        p._save_bind_data()
    baseline = project_monitor_payload(p)
    original = p.session_service.get("30", OTHER)
    forward = commit(runtime, runtime_ticket(runtime, target))
    protection_id = forward["before_backup"]["id"]

    def read_back(expected, primary, *, closed):
        files = live_files(tmp_path)
        case = reload_runtime(tmp_path, ranking)
        loaded = case.plugin
        assert live_files(tmp_path) == files
        assert project_monitor_payload(loaded) == expected
        case.store.verify_baseline(loaded, expected)
        assert loaded.notify_sessions["99"] == BOT + ":GroupMessage:0_99"
        assert loaded.group_monitor_enabled["99"] is False
        assert loaded._bind_data["outside"] == outside
        assert loaded._bind_data["private-account"]["local"] == 8
        assert loaded.running_groups == {primary, "30"}
        assert loaded._presence_online_since == {A: 101, OTHER: 103}
        assert not loaded._presence_pending_offline
        assert loaded.session_service.get("30", OTHER) == original
        assert loaded.group_last_states[primary] == {A: {"gameid": "42"}}
        assert loaded.group_pending_logs[primary] == {A: {"42": {"notified": True}}}
        assert loaded.group_last_quit_times[primary][A]["41"] == 90
        assert not loaded.group_last_states["10" if primary == "20" else "20"]
        keys = {("30", OTHER)}
        if not closed:
            keys.add((primary, A))
            assert loaded.session_service.get(primary, A) == PlayingSession(
                A, "42", 100, "confirming_exit", primary, 400, 220
            )
            assert loaded._session_meta[primary, A]["game_name"] == "game"
        assert set(loaded.playing_sessions) == set(loaded._session_meta) == keys
        return case

    first = read_back(target, "20", closed=False)
    assert first.store.load(protection_id, max_group_size=3)["payload"] == baseline
    await first.plugin.session_service.tick_due(399)
    ranking.record_closed.assert_not_called()
    if close_before_reverse:
        await first.plugin.session_service.tick_due(400)
        ranking.record_closed.assert_called_once()

    # 反向恢复必须使用首次提交给出的正式标识，重新预览、确认并生成独立保护副本。
    first.ident = protection_id
    preview = issue(first)
    assert preview["preview"]["high_impact"]["switched"] == 1
    reverse = commit(first, preview["token"])
    assert reverse["preview"] == preview["preview"]
    assert first.plugin.running_groups == {"10", "30"}
    assert project_monitor_payload(first.plugin) == baseline
    second = read_back(baseline, "10", closed=close_before_reverse)
    second_id = reverse["before_backup"]["id"]
    assert len({runtime.ident, protection_id, second_id}) == 3
    assert second.store.load(second_id, max_group_size=3)["payload"] == target
    assert second.store.load(protection_id, max_group_size=3)["payload"] == baseline
    assert second.store.load(runtime.ident, max_group_size=3)["payload"] == target
    # 恢复关系不复活已停监玩家的旧游戏，也不回滚已经发生的结算。
    await second.plugin.session_service.tick_due(400)
    with monitor_write.monitor_batch(second.plugin):
        second.plugin._save_persistent_data(force=True)
    final = read_back(baseline, "10", closed=True)
    await final.plugin.session_service.tick_due(401)
    ranking.record_closed.assert_called_once()
    args = ranking.record_closed.call_args.args
    assert args[:5] == (A, "42", "game", 100, 220)
    assert args[-1] == ("20" if close_before_reverse else "10")


@pytest.mark.parametrize("rollback_at", ["push_groups.json", "playing_sessions.json"])
def test_restore_interrupted_rollback_blocks_writes_until_reload(runtime, target, tmp_path,
                                                                 monkeypatch, rollback_at):
    p = runtime.plugin
    # main 的 presence_state.json 使用自校验条目：旧夹具的 {"time": 104} 不是合法结构，
    # 重载时会被丢弃并触发重写，干扰本用例的逐字节比较。这里统一为合法的空 pending。
    p._presence_pending_offline = {}
    p._save_presence_state()
    # 使用合法的范围外投递，避免启动清理无效会话干扰逐字节比较。
    p.notify_sessions["99"] = BOT + ":GroupMessage:0_99"
    p._save_notify_session()
    target["groups"]["50"] = []  # 提交时新增的分群文件在回滚后也应消失。
    token = runtime_ticket(runtime, target)
    baseline = project_monitor_payload(p)
    state = deepcopy(p.monitor_state)
    # 非默认排版用于区分原字节恢复与从内存重新序列化。
    groups = tmp_path / "steam_groups.json"
    groups.write_bytes(json.dumps(baseline["groups"]).encode() + b"\n")
    before = {name: raw for name, (_, raw) in live_files(tmp_path).items()}
    journal = tmp_path / ".monitor-rollback.json"
    write = monitor_write._atomic_write
    failures = []

    def interrupt(path, contents):
        # main 的 presence_state.json 由独立原子写保存（不在 monitor_write 的受管文件中）；
        # 批次内最后一个受管文件是 playing_sessions.json：先让它写入成功，再抛错，
        # 模拟「所有数据文件已替换、journal 尚未删除」时的中断，使回滚必须修复它们。
        if path.name == "playing_sessions.json" and not failures:
            write(path, contents)
            assert journal.is_file() and json.loads(groups.read_bytes()) == target["groups"]
            assert (tmp_path / "playing_sessions.json").read_bytes() != before["playing_sessions.json"]
            assert (tmp_path / "group_50_states.json").is_file()
            failures.append("commit")
            raise PermissionError("synthetic write failure")
        if path.name == rollback_at and failures == ["commit"]:
            assert contents == before[rollback_at] and groups.read_bytes() == before[groups.name]
            failures.append("rollback")
            raise PermissionError("synthetic rollback failure")
        write(path, contents)

    with monkeypatch.context() as fault:
        fault.setattr(monitor_write, "_atomic_write", interrupt)
        with pytest.raises(monitor_write.MonitorWriteError, match="未恢复.*重载") as exc:
            commit(runtime, token)
    assert failures == ["commit", "rollback"] and "synthetic" not in str(exc.value)
    assert journal.is_file() and (tmp_path / rollback_at).read_bytes() != before[rollback_at]
    assert p.monitor_state == state and project_monitor_payload(p) == baseline
    assert p.running_groups == {"10", "30"} and p.achievement_poll_tasks == runtime.tasks
    assert all(not task.cancel.called for task in runtime.tasks.values())
    runtime.create.assert_not_called()
    p.owned_games.forget_and_flush.assert_not_called()
    assert not hasattr(p, "_monitor_batch")

    # 注入已撤销。此处必须由未决日志本身阻止新写入，而非故障仍在生效。
    partial = live_files(tmp_path)
    backups = runtime.store.list_backups(max_group_size=3)
    assert len(backups) == 2 and all(item["valid"] for item in backups)
    protected_id, = [item["id"] for item in backups if item["id"] != runtime.ident]
    with pytest.raises(monitor_write.MonitorWriteError, match="重载"):
        p.monitor_control.set_achievement("10", False)
    with pytest.raises(MonitorBackupError, match="未恢复"):
        runtime.store.create(baseline, max_group_size=3)
    with pytest.raises(MonitorBackupError, match="未恢复"):
        issue(runtime)
    assert live_files(tmp_path) == partial and project_monitor_payload(p) == baseline
    assert runtime.store.list_backups(max_group_size=3) == backups

    recovered = reload_runtime(tmp_path, p.ranking_service)
    loaded = recovered.plugin
    assert not journal.exists()
    assert {name: raw for name, (_, raw) in live_files(tmp_path).items()} == before
    assert project_monitor_payload(loaded) == baseline
    recovered.store.verify_baseline(loaded, baseline)
    assert loaded.running_groups == {"10", "30"}
    assert loaded.playing_sessions == state.playing_sessions
    assert set(loaded._session_meta) == set(state.playing_sessions)
    for gid in ("10", "30"):
        assert loaded.group_last_states[gid] == state.group_last_states[gid]
        assert loaded.group_last_quit_times[gid] == state.group_last_quit_times[gid]
        assert loaded.group_pending_logs[gid] == state.group_pending_logs[gid]
    assert loaded._presence_online_since == {A: 101, B: 102, OTHER: 103}
    assert loaded._presence_pending_offline == {}
    p.ranking_service.record_closed.assert_not_called()
    assert recovered.store.load(protected_id, max_group_size=3)["payload"] == baseline
    assert recovered.store.load(runtime.ident, max_group_size=3)["payload"] == target
    recovered.ident = protected_id
    assert not issue(recovered)["preview"]["changed"]
