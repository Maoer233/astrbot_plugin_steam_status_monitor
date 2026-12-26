"""独立的监控快照存储。只接收服务端数据目录和逻辑标识，不接受文件路径。"""

import base64
import json
import os
import re
import secrets
import stat
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from ...application.services.monitor_backup import (
    MAX_BACKUP_BYTES,
    MonitorBackupError,
    decode_backup,
    decode_monitor_object,
    encode_backup,
    same_monitor_data,
)
from .monitor_write import _JOURNAL, _atomic_write, save_monitor_json


_ID = re.compile(r"[0-9a-f]{32}")
_FILENAME = "snapshot.json"
_ORIGIN = ".source.json"
_SOURCES = {"manual", "imported", "protection", "automatic"}
_UNSAFE = "监控备份位置异常，请检查目录、链接和文件类型。"
_READ_ERROR = "读取监控备份失败，请检查备份是否存在及读取权限。"
_WRITE_ERROR = "保存监控备份失败，请检查目录权限和磁盘空间。"
_BASELINE_ERROR = "监控持久化数据不可核实或与当前状态不一致，请检查数据目录并重载后重新预览。"


def _check_entry(path, *, directory=True):
    # lstat 也能识别悬空链接；Windows 目录联接不一定是符号链接。
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise MonitorBackupError(_UNSAFE)
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise MonitorBackupError(_UNSAFE)
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise MonitorBackupError(_UNSAFE)
    return info


def _require_absent(path, message):
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise MonitorBackupError(message)


def _read_bytes(path, original):
    if original.st_size > MAX_BACKUP_BYTES:
        raise MonitorBackupError("监控备份超过大小限制。")
    with path.open("rb") as stream:
        if not os.path.samestat(original, os.fstat(stream.fileno())):
            raise MonitorBackupError(_UNSAFE)
        return stream.read(MAX_BACKUP_BYTES + 1)


def _read(folder, max_group_size, *, expected=None):
    _check_entry(folder)
    path = folder / _FILENAME
    raw = _read_bytes(path, _check_entry(path, directory=False))
    if expected is not None and raw != expected:
        raise MonitorBackupError("监控备份写后回读不一致，已中止保存。")
    return decode_backup(raw, max_group_size=max_group_size)


def _read_relation(path):
    try:
        original = _check_entry(path, directory=False)
    except FileNotFoundError:
        # 首次使用时尚未创建的文件只匹配空状态；检查后消失、打不开或解析失败都中止。
        return {}
    return decode_monitor_object(_read_bytes(path, original))


def _relation_files(plugin, payload):
    # 后三类会整文件保存，范围外记录也须一致；不会将它们写入备份。
    return {
        "groups": ("steam_groups.json", payload["groups"]),
        "routes": ("push_groups.json", payload["routes"]),
        "sessions": ("notify_sessions.json", plugin.notify_sessions),
        "switches": ("group_switches.json", {
            "monitor": plugin.group_monitor_enabled,
            "achievement": plugin.group_achievement_enabled,
        }),
        "bindings": ("bind_data.json", plugin._bind_data),
    }


def _summary(backup_id, body):
    groups = body["payload"]["groups"]
    targets = set(groups)
    for routes in body["payload"]["routes"].values():
        targets.update(routes)
    return {
        "id": backup_id, "valid": True, "created_at": body["created_at"],
        "version": body["version"], "group_count": len(targets),
        "player_count": sum(len(players) for players in groups.values()),
    }


class MonitorBackupStore:
    def __init__(self, data_dir):
        self._data = Path(data_dir).absolute()
        self._root = self._data / "monitor_backups"

    def protect_repair(self, plugin, current):
        """Malformed graphs are not v1 backups. Preserve the exact three source files separately."""
        self.verify_baseline(plugin, current)
        raw = {}
        for key in ("groups", "routes", "sessions"):
            name = _relation_files(plugin, current)[key][0]
            path = self._data / name
            try:
                info = _check_entry(path, directory=False)
            except FileNotFoundError:
                raw[name] = None
            else:
                raw[name] = base64.b64encode(_read_bytes(path, info)).decode("ascii")
        name = ".before-repair-" + secrets.token_hex(16) + ".json"
        path = self._data / name
        data = json.dumps(raw).encode()
        with path.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        _check_entry(path, directory=False)
        if path.read_bytes() != data:
            raise MonitorBackupError(_WRITE_ERROR)
        self.verify_baseline(plugin, current)
        return name

    def verify_baseline(self, plugin, current):
        """只读核对即将替换的五个文件，不调用可能清理、写回或吞错的加载器。"""
        try:
            if Path(plugin.data_dir).absolute() != self._data:
                raise MonitorBackupError(_BASELINE_ERROR)
            _check_entry(self._data)
            _require_absent(self._data / _JOURNAL, _BASELINE_ERROR)
            for name, memory in _relation_files(plugin, current).values():
                persisted = _read_relation(self._data / name)
                if name == "group_switches.json":
                    # 兼容旧版省略的空开关表，不转换显式值或丢弃未知字段。
                    persisted.setdefault("monitor", {})
                    persisted.setdefault("achievement", {})
                if not same_monitor_data(persisted, memory):
                    raise MonitorBackupError(_BASELINE_ERROR)
        except (OSError, AttributeError, TypeError, ValueError, RecursionError):
            raise MonitorBackupError(_BASELINE_ERROR) from None

    def stage_relations(self, plugin, current, target):
        """仅向已有同步批次登记变化文件，禁止退化成逐文件提交。"""
        if getattr(plugin, "_monitor_batch", None) is None or Path(plugin.data_dir).absolute() != self._data:
            raise MonitorBackupError("监控恢复批次或数据目录异常，已中止恢复。")
        for field, (name, value) in _relation_files(plugin, target).items():
            if current[field] != target[field]:
                save_monitor_json(plugin, name, value)

    def create(self, payload, *, max_group_size: int, source="manual") -> dict:
        if source not in _SOURCES - {"automatic"}:
            raise MonitorBackupError(_UNSAFE)
        return self._publish(payload, max_group_size, secrets.token_hex(16), source)

    def _publish(self, payload, max_group_size, backup_id, source):
        """写入、回读并核对原始字节和 v1 内容，最后才向列表发布。"""
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        raw = encode_backup(payload, created_at=stamp, max_group_size=max_group_size)
        target = self._root / backup_id
        try:
            _check_entry(self._data)
            _require_absent(self._data / _JOURNAL, "存在未恢复的监控批次，请先重载插件再备份。")
            try:
                _check_entry(self._root)
            except FileNotFoundError:
                self._root.mkdir(mode=0o700)
                _check_entry(self._root)
            with TemporaryDirectory(dir=self._root, prefix=".pending-") as temp:
                stage = Path(temp)
                _check_entry(stage)
                _atomic_write(stage / _FILENAME, raw)
                body = _read(stage, max_group_size, expected=raw)
                # Local provenance is not imported from user-supplied v1 snapshot data.
                origin = {"id": backup_id, "source": source, "digest": body["sha256"]}
                with (stage / _ORIGIN).open("xb") as stream:
                    stream.write(json.dumps(origin).encode())
                    stream.flush()
                    os.fsync(stream.fileno())
                _check_entry(self._root)
                _require_absent(target, "监控备份标识冲突，原备份已保留。")
                # 同一父目录内发布整个非空目录，既有快照不会被文件替换覆盖。
                stage.rename(target)
        except OSError:
            raise MonitorBackupError(_WRITE_ERROR) from None
        return _summary(backup_id, body)

    def load(self, backup_id: str, *, max_group_size: int) -> dict:
        """仅供内部预览与确认使用；每次重读，不向页面传递原始内容。"""
        if not isinstance(backup_id, str) or not _ID.fullmatch(backup_id):
            raise MonitorBackupError("监控备份标识无效。")
        try:
            _check_entry(self._data)
            _require_absent(self._data / _JOURNAL, "存在未恢复的监控批次，请先重载插件再预览或恢复。")
            _check_entry(self._root)
            return _read(self._root / backup_id, max_group_size)
        except OSError:
            raise MonitorBackupError(_READ_ERROR) from None

    @staticmethod
    def _origin(folder, body):
        path = folder / _ORIGIN
        try:
            info = _check_entry(path, directory=False)
        except FileNotFoundError:
            return "legacy"
        meta = decode_monitor_object(_read_bytes(path, info))
        if (meta.get("id") != folder.name or meta.get("digest") != body["sha256"]
                or not isinstance(meta.get("source"), str) or meta["source"] not in _SOURCES):
            raise MonitorBackupError(_UNSAFE)
        return meta["source"]

    def list_backups(self, *, max_group_size: int, details=False) -> list:
        """单份损坏不隐藏其他可用备份；只展示标识、时间、版本和计数。"""
        summaries = []
        try:
            _check_entry(self._data)
            try:
                _check_entry(self._root)
            except FileNotFoundError:
                return []
            for entry in self._root.iterdir():
                if not _ID.fullmatch(entry.name):
                    continue
                try:
                    body = _read(entry, MAX_BACKUP_BYTES if details else max_group_size)
                    item = _summary(entry.name, body)
                    if details:
                        item["source"] = self._origin(entry, body)
                        if max(map(len, body["payload"]["groups"].values()), default=0) > max_group_size:
                            item.update(valid=False, reason="capacity")
                except (OSError, MonitorBackupError):
                    item = {"id": entry.name, "valid": False}
                summaries.append(item)
        except OSError:
            raise MonitorBackupError(_READ_ERROR) from None
        return sorted(summaries, key=lambda item: (item.get("created_at", ""), item["id"]), reverse=True)

    def _read_index(self):
        _check_entry(self._data)
        manifest = self._data / ".daily-monitor.json"
        try:
            info = _check_entry(manifest, directory=False)
        except FileNotFoundError:
            return {"ids": []}
        index = decode_monitor_object(_read_bytes(manifest, info))
        ids = index.get("ids")
        if (not isinstance(ids, list) or not all(isinstance(i, str) and _ID.fullmatch(i) for i in ids)
                or len(ids) != len(set(ids))):
            raise MonitorBackupError(_UNSAFE)
        return index

    def verify_latest(self, day, limit):
        """Explicit health check, independent of the once-per-day scheduler."""
        index = self._read_index()
        if index.get("day") != day or not index["ids"]:
            raise MonitorBackupError(_UNSAFE)
        ident = index["ids"][0]
        body = self.load(ident, max_group_size=limit)
        if self._origin(self._root / ident, body) not in ("legacy", "automatic"):
            raise MonitorBackupError(_UNSAFE)
        return body["created_at"]

    def daily(self, plugin, day, keep):
        """Persist intent before publishing, and retain cleanup debt until deletion succeeds."""
        if type(keep) is not int or not 1 <= keep <= 30:
            raise MonitorBackupError(_UNSAFE)
        self.latest = None
        self.isolated = 0
        manifest = self._data / ".daily-monitor.json"
        index = self._read_index()
        ids = index["ids"]

        def persist():
            _atomic_write(manifest, json.dumps(index).encode())

        if "pending" in index:
            pending = index.pop("pending")
            if not isinstance(pending, str) or not _ID.fullmatch(pending) or pending in ids:
                raise MonitorBackupError(_UNSAFE)
            try:
                _check_entry(self._root)
                _check_entry(self._root / pending)
            except FileNotFoundError:
                pass  # preceding attempt stopped before rename
            else:
                body = self.load(pending, max_group_size=plugin.max_group_size)
                if self._origin(self._root / pending, body) != "automatic":
                    raise MonitorBackupError(_UNSAFE)
                ids.insert(0, pending)
                index["day"] = index["pending_day"]
            index.pop("pending_day", None)
            persist()
        if index.get("day") != day:
            from ...application.services.monitor_backup import project_monitor_payload

            current = project_monitor_payload(plugin)
            self.verify_baseline(plugin, current)
            ident = secrets.token_hex(16)
            _require_absent(self._root / ident, _UNSAFE)
            index.update(pending=ident, pending_day=day)
            persist()
            self._publish(current, plugin.max_group_size, ident, "automatic")
            ids.insert(0, ident)
            index = {"day": day, "ids": ids}
            persist()

        latest = self.latest = self.verify_latest(day, plugin.max_group_size)
        if len(ids) <= keep:
            return latest
        _check_entry(self._root)
        for ident in ids[keep:]:
            folder = self._root / ident
            try:
                _check_entry(folder)
            except FileNotFoundError:
                continue
            file = folder / _FILENAME
            marker = folder / _ORIGIN
            entries = set(folder.iterdir())
            if file in entries:
                if marker not in entries:
                    continue
                if entries != {file, marker}:
                    raise MonitorBackupError(_UNSAFE)
                try:
                    body = _read(folder, MAX_BACKUP_BYTES)
                    if self._origin(folder, body) != "automatic":
                        continue
                except MonitorBackupError:
                    # Detach damaged files from rotation; preserve the directory for inspection.
                    self.isolated += 1
                    continue
                file.unlink()
            if marker in entries:
                # Interrupted deletion: still require a matching automatic marker.
                try:
                    meta = decode_monitor_object(_read_bytes(marker, _check_entry(marker, directory=False)))
                except MonitorBackupError:
                    self.isolated += 1
                    continue
                if meta.get("source") != "automatic" or meta.get("id") != ident:
                    continue
                marker.unlink()
            folder.rmdir()
        index["ids"] = ids[:keep]
        persist()
        return latest
