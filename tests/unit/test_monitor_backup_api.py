"""以隔离目录及 Dashboard 请求上下文验证监控备份 API，不启动宿主。"""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from astrbot.api.web import PluginRequest, bind_request_context
from starlette.requests import Request

from src.application.services.monitor_backup import project_monitor_payload
from src.domain.monitoring import MonitorStateStore
from src.infrastructure.persistence import monitor_backup_store as storage
from src.infrastructure.persistence.plugin_data import PersistenceMixin
from src.presentation.web import admin_api
from tests.unit.test_monitor_restore import reload_runtime


SID = "76561198000000001"
PREFIX = f"/{admin_api.PLUGIN_NAME}"
PATH = PREFIX + "/groups/backups"


@pytest.fixture
def backups(tmp_path):
    p = NS(
        data_dir=str(tmp_path), max_group_size=3, API_KEY="private-key",
        monitor_state=MonitorStateStore(group_steam_ids={"123": [SID]}),
        push_groups={SID: ["456"]},
        notify_sessions={"123": "private-bot:GroupMessage:0_123", "456": "private-bot:GroupMessage:0_456"},
        group_monitor_enabled={"999": False}, group_achievement_enabled={"456": False},
        _bind_data={"private-account": {"sid": SID, "nickname": "private-name", "local": "excluded"}},
    )
    for save in (PersistenceMixin._save_group_steam_ids, PersistenceMixin._save_push_groups,
                 PersistenceMixin._save_notify_session, PersistenceMixin._save_group_switches,
                 PersistenceMixin._save_bind_data):
        save(p)
    return registered_case(p, tmp_path)


def registered_case(p, tmp_path):
    context = NS(register_web_api=Mock())
    api = admin_api.WebAdminAPI(p)
    api.register_routes(context)
    registered = [call.args for call in context.register_web_api.call_args_list]
    routes = [route for route in registered if route[0] == PATH]
    assert sorted(route[2] for route in routes) == [["GET"], ["POST"]]
    handlers = {route[2][0]: route[1] for route in routes}
    for action in ("preview", "cancel", "confirm"):
        route, = [r for r in registered if r[0] == PATH + "/" + action]
        assert route[2] == ["POST"]
        handlers[action] = route[1]
    for name in ("groups", "bindings"):
        route, = [r for r in registered if r[0] == PREFIX + "/" + name and r[2] == ["GET"]]
        handlers[name] = route[1]
    return NS(plugin=p, api=api, routes=handlers, root=tmp_path / "monitor_backups")


async def request_route(handler, method, path, *, username="private-admin", body=b"{}",
                        query_string=b"username=admin&path=private"):
    if isinstance(body, dict):
        body = json.dumps(body).encode()
    receive = AsyncMock(return_value={"type": "http.request", "body": body, "more_body": False})
    req = Request({
        "type": "http", "method": method, "path": path,
        "query_string": query_string,
        "headers": [(b"content-type", b"application/json"), (b"x-user", b"admin")],
    }, receive)
    with bind_request_context(PluginRequest(req, plugin_name=admin_api.PLUGIN_NAME, username=username)):
        response = await handler()
    if method == "GET" or response.status_code == 401:
        receive.assert_not_called()
    return response


async def dispatch(case, method, *, username="private-admin", body=b"{}"):
    restore = method in ("preview", "cancel", "confirm")
    response = await request_route(
        case.routes[method], "POST" if restore else method, PATH + "/" + method if restore else PATH,
        username=username, body=body,
    )
    assert response.headers["cache-control"] == "no-store"
    data = json.loads(response.body)
    encoded = json.dumps(data, ensure_ascii=False)
    for hidden in ("private", "GroupMessage", "sha256", "payload", "snapshot.json", case.root.parent.name):
        assert hidden not in encoded
    if not restore or response.status_code != 200:
        assert SID not in encoded
    if method != "preview" or response.status_code != 200:
        assert "token" not in data
    return response.status_code, data


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST", "preview", "cancel", "confirm"])
async def test_backups_require_bound_identity_before_reading_body_or_storage(backups, method, monkeypatch):
    access = Mock(side_effect=AssertionError("unexpected storage access"))
    monkeypatch.setattr(admin_api, "MonitorBackupStore", access)
    response = await backups.routes[method]()
    assert response.status_code == 401 and response.headers["cache-control"] == "no-store"
    for username in (None, "", "   ", False, 123):
        status, result = await dispatch(backups, method, username=username, body=b'{"username":"admin"}')
        assert status == 401 and "登录" in result["message"]
    access.assert_not_called()
    assert not backups.root.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b'{"path":"private"}', b'{"payload":{}}', b'{"username":"admin"}',
                                  b"[]", b"null", b"{"])
async def test_create_rejects_client_fields_and_invalid_json(backups, body):
    status, result = await dispatch(backups, "POST", body=body)
    assert status == 400 and "空 JSON 对象" in result["message"]
    assert not backups.root.exists()


@pytest.mark.asyncio
async def test_create_and_list_verified_summaries_without_cache_or_relation_writes(backups, tmp_path):
    p = backups.plugin
    before = deepcopy(p)
    files = {path: path.read_bytes() for path in tmp_path.iterdir()}
    assert await dispatch(backups, "GET") == (200, {"backups": []})
    assert not backups.root.exists()
    status, result = await dispatch(backups, "POST")
    assert status == 200 and set(result) == {"ok", "backup"} and result["ok"] is True
    item = result["backup"]
    assert set(item) == {"id", "valid", "created_at", "version", "group_count", "player_count"}
    assert item["valid"] is True and item["version"] == 1
    assert item["group_count"] == 2 and item["player_count"] == 1
    assert await dispatch(backups, "GET") == (200, {"backups": [item]})
    stored = storage.MonitorBackupStore(tmp_path).load(item["id"], max_group_size=3)
    assert stored["payload"] == project_monitor_payload(before)
    assert "excluded" not in json.dumps(stored) and "private-key" not in json.dumps(stored)
    assert p == before and {path: path.read_bytes() for path in tmp_path.iterdir() if path.is_file()} == files
    (backups.root / item["id"] / "snapshot.json").write_bytes(b"private-damaged")
    assert await dispatch(backups, "GET") == (200, {"backups": [{"id": item["id"], "valid": False}]})


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["pending", "invalid", "drift", "journal"])
async def test_create_requires_valid_committed_state(backups, tmp_path, fault):
    if fault == "pending":
        backups.plugin._monitor_batch = True
    elif fault == "invalid":
        backups.plugin.push_groups[SID].append("123")
    elif fault == "drift":
        (tmp_path / "bind_data.json").write_bytes(b"{}")
    else:
        (tmp_path / ".monitor-rollback.json").write_bytes(b"private-journal")
    files = {path: path.read_bytes() for path in tmp_path.iterdir()}
    status, result = await dispatch(backups, "POST")
    assert status == 409
    assert ("重载" if fault in ("drift", "journal") else "健康") in result["message"]
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == files


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_backup_errors_are_actionable_redacted_and_not_retried(backups, method, monkeypatch, caplog):
    fail = Mock(side_effect=PermissionError("private-diagnostic-error"))
    if method == "GET":
        monkeypatch.setattr(storage.MonitorBackupStore, "list_backups", fail)
    else:
        monkeypatch.setattr(storage, "_atomic_write", fail)
    status, result = await dispatch(backups, method)
    assert status == 500 and "权限" in result["message"]
    assert "private-diagnostic-error" not in caplog.text
    fail.assert_called_once()
    assert not backups.root.exists() or not list(backups.root.iterdir())


def mock_directory(p):
    lookup = AsyncMock(return_value=[{"group_id": gid} for gid in ("123", "456", "789")])
    platform = NS(meta=lambda: NS(id="private-bot"), bot=NS(call_action=lookup))
    p.context = NS(platform_manager=NS(platform_insts=[platform]))
    return lookup


@pytest.fixture
def restore(backups):
    p = backups.plugin
    backups.lookup = mock_directory(p)
    backups.store = storage.MonitorBackupStore(p.data_dir)
    backups.before = project_monitor_payload(p)
    target = deepcopy(backups.before)
    target["routes"][SID].append("789")
    target["sessions"]["789"] = "private-bot:GroupMessage:0_789"
    backups.target = target
    backups.id = backups.store.create(target, max_group_size=p.max_group_size)["id"]
    return backups


async def preview(case):
    status, result = await dispatch(case, "preview", body={"backup_id": case.id})
    assert status == 200 and result["ok"] and result["expires_in"] > 0
    assert result["preview"]["players"][0]["added"] == ["789"]
    assert result["token"]
    return result["preview"], {"backup_id": case.id, "token": result["token"]}


async def read_relations(case):
    """走页面实际使用的两个注册 GET，包括群关系缓存，不从插件内存拼回读结果。"""
    async def read(name):
        response = await request_route(case.routes[name], "GET", PREFIX + "/" + name)
        assert response.status_code == 200
        return json.loads(response.body)[name]

    groups = await read("groups")
    roles = {gid: [(row["sid"], row["is_push_group"]) for row in rows] for gid, rows in groups.items()}
    return roles, await read("bindings")


@pytest.mark.asyncio
async def test_registered_restore_across_dashboard_context_and_disk_reload(backups, tmp_path):
    """模拟平台目录与登录身份，走 SDK 请求上下文、注册包装器和生产持久化加载链。"""
    def restart():
        plugin = reload_runtime(tmp_path, Mock()).plugin
        mock_directory(plugin)
        return registered_case(plugin, tmp_path)

    status, created = await dispatch(backups, "POST")
    assert status == 200 and created["ok"]
    target = created["backup"]
    original = project_monitor_payload(backups.plugin)
    expected = ({"123": [(SID, False)], "456": [(SID, True)]},
                [{"qq": "private-account", "steamid": SID, "nickname": "private-name"}])

    # 备份之后另存一条分发和新备注，使未刷新、未落盘都能被识别。
    current = restart()
    assert await read_relations(current) == expected
    p = current.plugin
    p.push_groups[SID].append("789")
    p.notify_sessions["789"] = "private-bot:GroupMessage:0_789"
    p._bind_data["private-account"]["nickname"] = "private-changed"
    p._save_push_groups()
    p._save_notify_session()
    p._save_bind_data()
    changed = project_monitor_payload(p)
    selector = {"backup_id": target["id"]}
    status, old = await dispatch(current, "preview", body=selector)
    assert status == 200 and old["token"]

    # 重新注册丢弃尚未使用的凭据；已持久化的备份和关系仍可读取。
    active = restart()
    assert (await dispatch(active, "confirm", body={**selector, "token": old["token"], "confirmed": True}))[0] == 409
    assert await dispatch(active, "GET") == (200, {"backups": [target]})
    status, review = await dispatch(active, "preview", body=selector)
    assert status == 200 and review["preview"] == old["preview"]
    player, = review["preview"]["players"]
    assert player["removed"] == ["789"] and player["bindings"]["renamed"] == 1
    confirm = {**selector, "token": review["token"], "confirmed": True}
    assert (await dispatch(active, "confirm", username=None, body=confirm))[0] == 401
    assert await dispatch(active, "GET") == (200, {"backups": [target]})
    roles, bindings = await read_relations(active)
    assert roles == {**expected[0], "789": [(SID, True)]}
    assert bindings[0]["nickname"] == "private-changed"

    status, receipt = await dispatch(active, "confirm", body=confirm)
    assert status == 200 and receipt["ok"] and receipt["preview"] == review["preview"]
    protection = receipt["before_backup"]
    assert protection["id"] != target["id"]
    assert await read_relations(active) == expected

    restored = restart()
    assert await read_relations(restored) == expected
    assert project_monitor_payload(restored.plugin) == original
    assert restored.plugin.running_groups == {"123"}
    assert (await dispatch(restored, "GET", username=None))[0] == 401
    status, listing = await dispatch(restored, "GET")
    assert status == 200 and len(listing["backups"]) == 2
    assert target in listing["backups"] and protection in listing["backups"]
    restored.id = protection["id"]
    store = storage.MonitorBackupStore(tmp_path)
    assert store.load(restored.id, max_group_size=3)["payload"] == changed
    _, ticket = await preview(restored)
    assert (await dispatch(restored, "cancel", body=ticket))[0] == 200
    assert await read_relations(restored) == expected
    store.verify_baseline(restored.plugin, original)


@pytest.mark.asyncio
@pytest.mark.parametrize("action,body", [
    ("preview", b"{"), ("preview", {"backup_id": 123}), ("preview", {"username": "admin"}),
    ("cancel", {"token": []}), ("confirm", {"token": "x", "confirmed": 1}),
    ("confirm", {"token": "x", "confirmed": "true"}), ("confirm", {"token": "x"}),
    ("confirm", {"token": "x", "confirmed": True, "payload": {}}),
])
async def test_restore_rejects_invalid_fields_before_directory(restore, action, body):
    if isinstance(body, dict):
        body = {"backup_id": restore.id, **body}
    status, _ = await dispatch(restore, action, body=body)
    assert status == 400
    restore.lookup.assert_not_called()
    assert restore.api._restore_confirmations is None


@pytest.mark.asyncio
async def test_cancel_is_read_only_and_bound_to_owner(restore, tmp_path):
    def files():
        return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    original = files()
    _, ticket = await preview(restore)
    assert (await dispatch(restore, "cancel", username="other", body=ticket))[0] == 409
    assert await dispatch(restore, "cancel", body=ticket) == (200, {"ok": True})
    restore.lookup.assert_awaited_once_with("get_group_list", no_cache=True)
    assert (await dispatch(restore, "confirm", body={**ticket, "confirmed": True}))[0] == 409
    assert files() == original and project_monitor_payload(restore.plugin) == restore.before


@pytest.mark.asyncio
async def test_confirm_rechecks_owner_directory_snapshot_and_invalidates_cache(restore):
    report, ticket = await preview(restore)
    body = {**ticket, "confirmed": True}
    assert (await dispatch(restore, "confirm", username="other", body=body))[0] == 409
    assert (await dispatch(restore, "confirm", body={**body, "confirmed": False}))[0] == 400
    assert project_monitor_payload(restore.plugin) == restore.before
    cache = restore.api._response_cache
    for key in ("dashboard", "groups", "group_names", "heatmap", "player_search_index", "other"):
        cache._values[(key, 1)] = (float("inf"), "old")
    old = asyncio.get_running_loop().create_future()
    cache._inflight[("groups", 2)] = old
    restore.lookup.reset_mock()
    status, result = await dispatch(restore, "confirm", body=body)
    restore.lookup.assert_awaited_once_with("get_group_list", no_cache=True)
    assert status == 200 and result["ok"] and result["preview"] == report
    assert ticket["token"] not in json.dumps(result)
    assert project_monitor_payload(restore.plugin) == restore.target
    restore.store.verify_baseline(restore.plugin, restore.target)
    saved = result["before_backup"]["id"]
    assert restore.store.load(saved, max_group_size=3)["payload"] == restore.before
    old.set_result("stale")
    await cache._complete(("groups", 2), old, 60)
    assert set(cache._values) == {("other", 1)}
    assert (await dispatch(restore, "confirm", body=body))[0] == 409
    assert len(restore.store.list_backups(max_group_size=3)) == 2
    status, same = await dispatch(restore, "preview", body={"backup_id": restore.id})
    assert status == 200 and not same["preview"]["changed"] and same["token"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["expired", "departed", "unknown", "baseline", "damaged"])
async def test_confirmation_conflict_burns_ticket_before_writing(restore, fault, monkeypatch):
    _, ticket = await preview(restore)
    service = restore.api._restore_confirmations
    with monkeypatch.context() as patch:
        if fault == "expired":
            deadline = service._clock() + service.TTL_SECONDS
            patch.setattr(service, "_clock", lambda: deadline)
        elif fault == "departed":
            patch.setattr(restore.lookup, "return_value", [{"group_id": "123"}])
        elif fault == "unknown":
            patch.setattr(restore.lookup, "side_effect", OSError("private-directory"))
        elif fault == "baseline":
            patch.setitem(restore.plugin.group_monitor_enabled, "123", False)
        else:
            path = restore.root / restore.id / "snapshot.json"
            original = path.read_bytes()
            path.write_bytes(b"private-damaged")
        body = {**ticket, "confirmed": True}
        status, result = await dispatch(restore, "confirm", body=body)
        assert status == 409 and "重新预览" in result["message"]
        if fault == "damaged":
            path.write_bytes(original)
    assert (await dispatch(restore, "confirm", body=body))[0] == 409
    assert project_monitor_payload(restore.plugin) == restore.before
    restore.store.verify_baseline(restore.plugin, restore.before)
    assert len(restore.store.list_backups(max_group_size=3)) == 1


@pytest.mark.asyncio
async def test_post_commit_failure_is_redacted_and_refreshes_without_retry(restore, monkeypatch, caplog):
    _, ticket = await preview(restore)
    service = restore.api._restore_confirmations
    commit = service.commit

    def failed_readback(**kwargs):
        commit(**kwargs)
        raise admin_api.MonitorWriteError("private-diagnostic-error")

    attempt = Mock(side_effect=failed_readback)
    monkeypatch.setattr(service, "commit", attempt)
    cache = restore.api._response_cache
    cache._values[("groups",)] = (float("inf"), "old")
    status, result = await dispatch(restore, "confirm", body={**ticket, "confirmed": True})
    assert status == 500 and "勿重复提交" in result["message"]
    assert ticket["token"] not in caplog.text and "private-diagnostic-error" not in caplog.text
    attempt.assert_called_once()
    assert not cache._values and project_monitor_payload(restore.plugin) == restore.target
