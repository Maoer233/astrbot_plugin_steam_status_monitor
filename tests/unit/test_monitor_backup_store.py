"""Storage only: synthetic payloads and pytest-managed data directories."""

import json
import os
import re
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.application.services.monitor_backup import MonitorBackupError, encode_backup
from src.infrastructure.persistence import monitor_backup_store as storage


SID = "76561198000000001"
PRIVATE = "private-fixture-only"
LIMIT = 2


@pytest.fixture
def payload():
    return {
        "groups": {"123": [SID], "456": []},
        "routes": {SID: ["789", "456"]},
        "sessions": {"123": "bot:GroupMessage:0_123"},
        "switches": {"monitor": {"456": False}, "achievement": {}},
        "bindings": {"account": {"sid": SID, "nickname": PRIVATE}},
    }


@pytest.fixture
def store(tmp_path):
    data = tmp_path / "plugin"
    data.mkdir()
    return storage.MonitorBackupStore(data)


def test_snapshot_published_only_after_verification_and_reload(store, payload, tmp_path):
    data = tmp_path / "plugin"
    root = data / "monitor_backups"
    assert store.list_backups(max_group_size=LIMIT) == []
    assert not root.exists()
    original = storage._atomic_write

    def write(path, raw):
        original(path, raw)
        assert store.list_backups(max_group_size=LIMIT) == []

    with patch.object(storage, "_atomic_write", side_effect=write) as writer:
        item = store.create(payload, max_group_size=LIMIT)
    writer.assert_called_once()
    assert re.fullmatch("[0-9a-f]{32}", item["id"])
    assert set(item) == {"id", "valid", "created_at", "version", "group_count", "player_count"}
    assert item["valid"] and item["version"] == 1
    assert item["group_count"] == 3 and item["player_count"] == 1
    assert len(list(root.iterdir())) == 1
    restored = storage.MonitorBackupStore(str(data))
    assert restored.list_backups(max_group_size=LIMIT) == [item]
    assert restored.load(item["id"], max_group_size=LIMIT)["payload"] == payload
    other = restored.create(payload, max_group_size=LIMIT)
    assert item["id"] != other["id"]
    listing = store.list_backups(max_group_size=LIMIT)
    assert len(listing) == 2 and item in listing and other in listing
    for private in (PRIVATE, SID, "GroupMessage", str(data)):
        assert private not in json.dumps(listing)


@pytest.mark.parametrize("bad", [
    None, 1, [], "", "a" * 31, "a" * 33, "A" * 32, "a" * 32 + "\n", "a" * 32 + ".json",
    "../" + "a" * 32, "..\\steam_groups.json", "/absolute", "C:\\temp", "a" * 30 + ":x",
])
def test_id_rejected_before_filesystem_access(store, bad):
    with patch.object(storage, "_check_entry", side_effect=AssertionError("touched disk")):
        with pytest.raises(MonitorBackupError, match="标识"):
            store.load(bad, max_group_size=LIMIT)


def test_missing_damage_and_oversize_do_not_hide_other_backups(store, payload, tmp_path, monkeypatch):
    with pytest.raises(MonitorBackupError, match="读取"):
        store.load("a" * 32, max_group_size=LIMIT)
    good = store.create(payload, max_group_size=LIMIT)
    bad = store.create(payload, max_group_size=LIMIT)["id"]
    root = tmp_path / "plugin" / "monitor_backups"
    (root / "unrelated").write_bytes(b"unrelated")
    path = root / bad / "snapshot.json"
    body = json.loads(path.read_bytes())
    body["payload"]["groups"]["456"] = ["76561198000000002"]
    path.write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(MonitorBackupError, match="完整性"):
        store.load(bad, max_group_size=LIMIT)
    assert store.list_backups(max_group_size=LIMIT) == [good, {"id": bad, "valid": False}]
    path.write_bytes(b"{")
    with pytest.raises(MonitorBackupError):
        store.load(bad, max_group_size=LIMIT)
    monkeypatch.setattr(storage, "MAX_BACKUP_BYTES", 32)
    path.write_bytes(b"x" * 128)
    with patch.object(Path, "open", side_effect=AssertionError("oversize read")), \
            pytest.raises(MonitorBackupError, match="超过"):
        store.load(bad, max_group_size=LIMIT)


def test_collision_and_unresolved_journal_leave_original_files_untouched(store, payload, tmp_path):
    original = store.create(payload, max_group_size=LIMIT)
    data = tmp_path / "plugin"
    path = data / "monitor_backups" / original["id"] / "snapshot.json"
    before = path.read_bytes()
    payload["bindings"].clear()
    with patch.object(storage.secrets, "token_hex", return_value=original["id"]):
        with pytest.raises(MonitorBackupError, match="冲突"):
            store.create(payload, max_group_size=LIMIT)
    journal = data / ".monitor-rollback.json"
    journal.write_bytes(b"pending")
    with pytest.raises(MonitorBackupError, match="未恢复"):
        store.create(payload, max_group_size=LIMIT)
    assert journal.read_bytes() == b"pending"
    assert path.read_bytes() == before
    assert list(path.parent.parent.iterdir()) == [path.parent]


@pytest.mark.parametrize("failure", ["fsync", "replace", "rename", "read", "mismatch"])
def test_failed_publication_keeps_previous_backup_and_monitor_data(store, tmp_path, payload, failure):
    data = tmp_path / "plugin"
    live = data / "steam_groups.json"
    live.write_bytes(b"fixture")
    old = store.create(payload, max_group_size=LIMIT)
    root = data / "monitor_backups"
    original = (root / old["id"] / "snapshot.json").read_bytes()
    payload["bindings"].clear()
    error = PermissionError(PRIVATE)
    if failure == "mismatch":
        # A different but valid v1 document must not pass verification.
        other = encode_backup(payload, created_at="2000-01-01T00:00:00Z", max_group_size=LIMIT)
        write = storage._atomic_write
        fault = patch.object(storage, "_atomic_write", side_effect=lambda path, raw: write(path, other))
    elif failure == "read":
        fault = patch.object(Path, "open", side_effect=error)
    else:
        fault = patch.object(os, failure, side_effect=error)
    with fault, pytest.raises(MonitorBackupError) as caught:
        store.create(payload, max_group_size=LIMIT)
    assert PRIVATE not in str(caught.value) and str(data) not in str(caught.value)
    assert live.read_bytes() == b"fixture"
    assert [p.name for p in root.iterdir()] == [old["id"]]
    assert (root / old["id"] / "snapshot.json").read_bytes() == original
    assert store.list_backups(max_group_size=LIMIT) == [old]


@pytest.mark.parametrize("component", ["plugin", "monitor_backups", "id", "snapshot.json"])
@pytest.mark.parametrize("kind", ["symlink", "reparse"])
def test_rejects_link_metadata_at_each_boundary(store, payload, component, kind, monkeypatch):
    key = store.create(payload, max_group_size=LIMIT)["id"]
    name = key if component == "id" else component
    real = Path.lstat

    def lstat(path):
        info = real(path)
        if path.name != name:
            return info
        return SimpleNamespace(
            st_mode=stat.S_IFLNK if kind == "symlink" else info.st_mode,
            st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT if kind == "reparse" else 0,
        )

    monkeypatch.setattr(Path, "lstat", lstat)
    with patch.object(Path, "open", side_effect=AssertionError("followed link")):
        with pytest.raises(MonitorBackupError, match="位置"):
            store.load(key, max_group_size=LIMIT)
        if component in ("plugin", "monitor_backups"):
            with pytest.raises(MonitorBackupError, match="位置"):
                store.create(payload, max_group_size=LIMIT)
            with pytest.raises(MonitorBackupError, match="位置"):
                store.list_backups(max_group_size=LIMIT)
        else:
            assert store.list_backups(max_group_size=LIMIT) == [{"id": key, "valid": False}]


def test_real_hardlinked_snapshot_rejected_without_modifying_target(store, payload, tmp_path):
    # 内容本身有效，拒绝原因必须是文件有另一个硬链接，而非格式或摘要错误。
    target = tmp_path / "outside.json"
    original = encode_backup(payload, created_at="2000-01-01T00:00:00Z", max_group_size=LIMIT)
    target.write_bytes(original)
    key = "a" * 32
    snapshot = tmp_path / "plugin" / "monitor_backups" / key / "snapshot.json"
    snapshot.parent.mkdir(parents=True)
    snapshot.hardlink_to(target)
    assert snapshot.samefile(target) and snapshot.lstat().st_nlink == 2
    with pytest.raises(MonitorBackupError, match="位置"):
        store.load(key, max_group_size=LIMIT)
    assert store.list_backups(max_group_size=LIMIT) == [{"id": key, "valid": False}]
    assert target.read_bytes() == original and snapshot.samefile(target)


@pytest.fixture
def other_backup(tmp_path, payload):
    other = tmp_path / "second"
    other.mkdir()
    separate = storage.MonitorBackupStore(other)
    item = separate.create(payload, max_group_size=LIMIT)
    root = other / "monitor_backups"
    snapshot = root / item["id"] / "snapshot.json"
    return root, item, snapshot.read_bytes()


def assert_directory_link_rejected(store, payload, other_backup):
    root, item, original = other_backup
    with pytest.raises(MonitorBackupError, match="位置"):
        store.load(item["id"], max_group_size=LIMIT)
    with pytest.raises(MonitorBackupError, match="位置"):
        store.create(payload, max_group_size=LIMIT)
    with pytest.raises(MonitorBackupError, match="位置"):
        store.list_backups(max_group_size=LIMIT)
    assert list(root.iterdir()) == [root / item["id"]]
    assert (root / item["id"] / "snapshot.json").read_bytes() == original
    assert storage.MonitorBackupStore(root.parent).list_backups(max_group_size=LIMIT) == [item]


def test_real_directory_link_stays_outside_store(store, payload, tmp_path, other_backup):
    outside, _, _ = other_backup
    link = tmp_path / "plugin" / "monitor_backups"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows account lacks symlink privilege")
        raise
    assert link.is_symlink() and link.samefile(outside)
    assert_directory_link_rejected(store, payload, other_backup)


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction")
def test_windows_junction_never_reads_another_store(store, tmp_path, payload, other_backup):
    import _winapi

    outside, _, _ = other_backup
    junction = tmp_path / "plugin" / "monitor_backups"
    _winapi.CreateJunction(str(outside), str(junction))
    assert junction.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    assert junction.samefile(outside)
    assert_directory_link_rejected(store, payload, other_backup)
