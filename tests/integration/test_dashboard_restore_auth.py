"""在隔离 ASTRBOT_ROOT 下运行：真实 Dashboard 登录、鉴权和插件分派，不监听端口。"""

import asyncio
import secrets
from unittest.mock import Mock

import httpx
import pytest

from src.application.services.monitor_backup import project_monitor_payload
from tests.unit.test_monitor_backup_api import PATH, backups, restore  # noqa: F401


BACKUPS = "/api/plug" + PATH


@pytest.mark.asyncio
async def test_dashboard_login_owns_restore_ticket(restore, tmp_path, monkeypatch):
    from astrbot.api.star import Context
    from astrbot.core.utils.auth_password import hash_dashboard_password
    from astrbot.dashboard import server

    password = secrets.token_urlsafe(24)
    account = {
        "username": "reviewer",
        "pbkdf2_password": hash_dashboard_password(password),
        "password_storage_upgraded": True,
        "password_change_required": False,
        "jwt_secret": secrets.token_hex(32),
    }
    config = {"dashboard": account}
    context = Context(
        event_queue=None, config=config, db=None, provider_manager=None,
        platform_manager=restore.plugin.context.platform_manager, conversation_manager=None,
        message_history_manager=None, persona_manager=None, astrbot_config_mgr=None,
        knowledge_base_manager=None, cron_manager=None,
    )
    # 宿主默认的路由表是类属性，避免改动其他测试的注册项。
    context.registered_web_apis = []
    restore.api.register_routes(context)
    lifecycle = Mock(astrbot_config=config, star_context=context, log_broker=None)
    monkeypatch.setattr(server, "APP", None)
    dashboard = server.AstrBotDashboard(
        lifecycle, db=None, shutdown_event=asyncio.Event(), webui_dir=str(tmp_path),
    )

    def client():
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=dashboard.asgi_app),
            base_url="https://dashboard.invalid", trust_env=False,
        )

    async def login(browser):
        response = await browser.post("/api/auth/login", json={
            "username": account["username"], "password": password,
        })
        assert response.status_code == 200
        assert response.json()["data"]["username"] == account["username"]
        assert server.DASHBOARD_JWT_COOKIE_NAME in browser.cookies

    selector = {"backup_id": restore.id}
    async with client() as guest, client() as owner, client() as other:
        assert (await guest.get(BACKUPS)).status_code == 401
        for suffix in ("", "/preview", "/cancel", "/confirm"):
            response = await guest.post(BACKUPS + suffix, json=selector)
            assert response.status_code == 401
        restore.lookup.assert_not_awaited()
        assert restore.api._restore_confirmations is None

        await login(owner)
        listing = await owner.get(BACKUPS)
        assert listing.status_code == 200
        assert [row["id"] for row in listing.json()["backups"]] == [restore.id]
        preview = await owner.post(BACKUPS + "/preview", json=selector)
        assert preview.status_code == 200
        assert preview.headers["cache-control"] == "no-store"
        assert set(restore.api._restore_confirmations._pending) == {"reviewer"}
        ticket = {**selector, "token": preview.json()["token"]}
        confirm = {**ticket, "confirmed": True}
        assert (await guest.post(BACKUPS + "/confirm", json=confirm)).status_code == 401

        # Dashboard 为单账号配置。只切换内存中的测试账号，第二个客户端独立登录。
        with monkeypatch.context() as second:
            second.setitem(account, "username", "another-reviewer")
            await login(other)
            assert (await other.get(BACKUPS)).status_code == 200
            for action, body in (("cancel", ticket), ("confirm", confirm)):
                denied = await other.post(f"{BACKUPS}/{action}", json=body)
                assert denied.status_code == 409
                assert ticket["token"] not in denied.text
        assert project_monitor_payload(restore.plugin) == restore.before
        restore.store.verify_baseline(restore.plugin, restore.before)
        assert len(restore.store.list_backups(max_group_size=3)) == 1

        receipt = await owner.post(BACKUPS + "/confirm", json=confirm)
        assert receipt.status_code == 200
        assert receipt.json()["preview"] == preview.json()["preview"]
        assert ticket["token"] not in receipt.text
        saved = receipt.json()["before_backup"]["id"]
        assert restore.store.load(saved, max_group_size=3)["payload"] == restore.before
        assert project_monitor_payload(restore.plugin) == restore.target
        restore.store.verify_baseline(restore.plugin, restore.target)
        assert (await owner.post(BACKUPS + "/confirm", json=confirm)).status_code == 409
        assert len(restore.store.list_backups(max_group_size=3)) == 2
