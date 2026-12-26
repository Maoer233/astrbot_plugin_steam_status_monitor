"""Synchronous monitor edits. Never hold a batch across an await."""
import hashlib
import base64
import json
import os
import re
import tempfile
from contextlib import contextmanager
from copy import deepcopy
from functools import wraps
from pathlib import Path

from ...shared.logging import logger


class MonitorWriteError(OSError):
    """An actionable, path-free failure for commands and Plugin Pages."""


_FAILURE = "监控关系保存失败，请检查数据目录写入权限和磁盘空间后重试。"
_RECOVERY = "监控关系保存失败，存在未恢复的批次。请检查目录权限和磁盘空间后重载插件。"
_JOURNAL = ".monitor-rollback.json"
NOTIFICATION_OVERRIDES_FILE = "notification_overrides.json"
_FILES = {
    NOTIFICATION_OVERRIDES_FILE, "rank_push_groups.json",
    "steam_groups.json", "push_groups.json", "notify_sessions.json",
    "group_switches.json", "group_aliases.json", "bind_data.json", "playing_sessions.json",
    "play_records.json", "session_records.json",
    "presence_online_since.json", "presence_pending_offline.json", ".shell_mapping.json",
}


def _target(root, name):
    if name not in _FILES and not re.fullmatch(
        r"group_[a-zA-Z0-9_-]+_(states|last_quit_times|pending_logs|recent_games)[.]json", name
    ):
        raise ValueError("invalid monitor filename")
    path = root / name
    if path.is_symlink():
        raise ValueError("unexpected monitor symlink")
    return path


def _atomic_write(path, contents):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".monitor-", delete=False) as temp:
            tmp = Path(temp.name)
            temp.write(contents)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(tmp, path)
    except BaseException:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        raise


def _previous(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def recover_monitor_files(directory):
    """Rollback is idempotent: a second interruption leaves the journal intact."""
    root = Path(directory)
    journal = root / _JOURNAL
    try:
        if journal.is_symlink():
            raise ValueError("unexpected journal symlink")
        raw = _previous(journal)
        if raw is None:
            return
        previous = json.loads(raw)
        originals = {
            _target(root, name): None if data is None else base64.b64decode(data, validate=True)
            for name, data in previous.items()
        }
        for path, data in originals.items():
            if _previous(path) == data:
                continue
            if data is None:
                path.unlink(missing_ok=True)
            else:
                _atomic_write(path, data)
        journal.unlink()
    except Exception as exc:
        raise MonitorWriteError(_RECOVERY) from exc


def _encode(value):
    return json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")


def _commit(directory, updates):
    root = Path(directory)
    journal = root / _JOURNAL
    if journal.exists() or journal.is_symlink():
        raise MonitorWriteError(_RECOVERY)
    if len(updates) == 1:
        # Periodic state saves must refresh mtime even if a player is idle.
        name, value = next(iter(updates.items()))
        _atomic_write(_target(root, name), _encode(value))
        return
    # Serialize every file before replacing the first one.
    pending, originals = {}, {}
    for name, value in updates.items():
        path = _target(root, name)
        data = _encode(value)
        old = _previous(path)
        if old != data:
            pending[path] = data
            originals[name] = None if old is None else base64.b64encode(old).decode("ascii")
    if len(pending) < 2:
        for path, data in pending.items():
            _atomic_write(path, data)
        return
    _atomic_write(journal, json.dumps(originals).encode("utf-8"))
    try:
        for path, data in pending.items():
            _atomic_write(path, data)
        journal.unlink()
    except Exception:
        recover_monitor_files(root)
        raise


_GRAPH = {"steam_groups.json", "push_groups.json", "notify_sessions.json",
          "group_switches.json", "bind_data.json"}


def _digest(raw):
    return None if raw is None else hashlib.sha256(raw).digest()


def decode_json(raw):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("重复的 JSON 字段")
        return result

    def reject(_):
        raise ValueError("无效数值")

    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique, parse_constant=reject)


def guarded_load(plugin, name, default, decode, previous, *, track=True):
    """Only a genuinely absent first-install file is empty. Never sanitize by rewriting."""
    versions = vars(plugin).setdefault("_storage_versions", {})
    errors = vars(plugin).setdefault("_storage_errors", set())
    try:
        raw = _previous(_target(Path(plugin.data_dir), name))
        if raw is None and versions.get(name) is not None:
            raise ValueError
        value = decode(raw) if raw is not None else default
    except (OSError, ValueError, TypeError, RecursionError, AttributeError):
        errors.add(name)
        logger.warning("%s 读取失败，已保护原文件，请检查格式及权限后重载。", name)
        return previous
    if track:
        versions[name] = _digest(raw)
    errors.discard(name)
    return value


def check_storage(plugin, names):
    versions = getattr(plugin, "_storage_versions", {})
    errors = getattr(plugin, "_storage_errors", set())
    names = set(names)
    if names & _GRAPH:
        names.update(_GRAPH)
    for name in names:
        if name not in versions and name not in errors:
            continue
        try:
            if name not in errors and versions[name] == _digest(_previous(_target(Path(plugin.data_dir), name))):
                continue
        except (OSError, ValueError):
            pass
        errors.add(name)
        raise MonitorWriteError(f"{name} 读取失败或已在外部变更，请检查原文件后重载插件。")


def _guarded_commit(plugin, files):
    check_storage(plugin, files)
    versions = getattr(plugin, "_storage_versions", {})
    new = {name: _digest(_encode(files[name])) for name in versions.keys() & files.keys()}
    _commit(plugin.data_dir, files)
    versions.update(new)


def save_monitor_json(plugin, name, value):
    batch = getattr(plugin, "_monitor_batch", None)
    if batch is not None:
        batch.files[name] = value
        return
    try:
        _guarded_commit(plugin, {name: value})
    except MonitorWriteError:
        raise
    except Exception as exc:
        raise MonitorWriteError(_FAILURE) from exc


# Keep references held by the poller and SessionService valid on rollback.
_RUNTIME = (
    "push_groups", "notify_sessions", "running_groups", "group_monitor_enabled",
    "notification_overrides", "rank_push_groups", "rank_push_all",
    "group_achievement_enabled", "_bind_data", "_session_meta", "_platform_id",
    "_presence_online_since", "_presence_pending_offline", "_presence_settled_offline_at",
    "achievement_snapshots", "achievement_fail_count", "achievement_poll_tasks",
)


class _Batch:
    def __init__(self, plugin):
        self.initial_groups = set(getattr(plugin, "group_steam_ids", {}))
        self.files = {}
        self.saves = {}
        self.after_commit = []
        self.before = []
        state = getattr(plugin, "monitor_state", None)
        attrs = list(_RUNTIME)
        if state is not None:
            self.snapshot(state, vars(state))
        else:
            attrs.extend(("group_last_states", "next_poll_time", "_pending_end_notifications"))
        self.snapshot(plugin, attrs)

    def snapshot(self, owner, names):
        for name in names:
            original = getattr(owner, name, None)
            # Tasks are live handles. Cancellation is deferred until commit.
            value = original.copy() if name == "achievement_poll_tasks" and original else deepcopy(original)
            self.before.append((owner, name, hasattr(owner, name), original, value))

    def restore(self):
        for owner, name, existed, original, value in self.before:
            if not existed:
                if hasattr(owner, name):
                    delattr(owner, name)
                continue
            if isinstance(original, (dict, set)):
                original.clear()
                original.update(value)
            setattr(owner, name, original)

    def save(self, callback, **kwargs):
        self.saves[callback] = kwargs

    def flush(self, plugin):
        try:
            for callback, kwargs in self.saves.items():
                if callback(**kwargs) is False:
                    raise MonitorWriteError(_FAILURE)
            if self.files:
                _guarded_commit(plugin, self.files)
        except MonitorWriteError:
            raise
        except Exception as exc:
            raise MonitorWriteError(_FAILURE) from exc


@contextmanager
def monitor_batch(plugin):
    current = getattr(plugin, "_monitor_batch", None)
    if current is not None:
        yield current
        return
    batch = _Batch(plugin)
    plugin._monitor_batch = batch
    try:
        yield batch
        batch.flush(plugin)
    except BaseException as exc:
        batch.restore()
        if isinstance(exc, OSError) and not isinstance(exc, MonitorWriteError):
            raise MonitorWriteError(_FAILURE) from exc
        raise
    finally:
        del plugin._monitor_batch
    failed = False
    try:
        labels = {"steam_groups.json": "主群", "push_groups.json": "分发",
                  "notify_sessions.json": "投递会话", "group_switches.json": "群开关",
                  "bind_data.json": "玩家绑定", NOTIFICATION_OVERRIDES_FILE: "通知偏好",
                  "rank_push_groups.json": "榜单订阅", ".shell_mapping.json": "映射"}
        changes = [label for name, label in labels.items() if name in batch.files]
        if changes:
            from time import time
            history = getattr(plugin, "_monitor_history", ())
            plugin._monitor_history = [{"at": int(time()), "action": "、".join(changes)}, *history[:49]]
    except Exception:
        logger.warning("近期变更记录不可用，监控保存已完成")
    for callback in batch.after_commit:
        try:
            callback()
        except Exception as exc:
            failed = True
            logger.warning(f"监控关系已保存，后续清理异常：{type(exc).__name__}")
    if failed:
        raise MonitorWriteError("监控关系已保存，但后续任务或清理失败。请刷新核对并检查日志，勿重复提交。")


def monitor_mutation(method):
    @wraps(method)
    def mutate(self, *args, **kwargs):
        with monitor_batch(self._plugin):
            return method(self, *args, **kwargs)
    return mutate
