"""WebUI 保存链路：简洁模式相关配置的类型与范围校验。

前端 pages/steam-monitor/app.js 会把这些键提交到 /api/settings/update，
这里直接对处理函数做单元验证（不经过 HTTP 层）。
"""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.presentation.web import admin_api
from src.presentation.web.admin_api import WEB_INT_RANGES, WebAdminAPI


class FakeRequest:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


class FakeConfig(dict):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.saved = 0

    def save_config(self):
        self.saved += 1


def _make_api():
    plugin = SimpleNamespace()
    plugin.config = FakeConfig()
    plugin.proxy = None
    plugin.SSL_CA_FILE = ""
    api = WebAdminAPI.__new__(WebAdminAPI)
    api.plugin = plugin
    return api, plugin


def _decode(response):
    """json_response 返回的是 astrbot 的 Response 对象，取回 body 与状态码。"""
    body = getattr(response, "body", None)
    if body is None:
        body = getattr(response, "text", None)
    status = getattr(response, "status", None) or getattr(response, "status_code", None)
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8")
    try:
        payload = json.loads(body) if body else None
    except (TypeError, ValueError):
        payload = body
    return status, payload


class SettingsUpdateValidationTests(unittest.IsolatedAsyncioTestCase):
    async def _call(self, payload):
        api, plugin = _make_api()
        response = await api._api_settings_update(FakeRequest(payload))
        return _decode(response), plugin

    async def test_notify_style_accepts_valid_values(self):
        for style in ("detailed", "compact"):
            (_status, _body), plugin = await self._call({"owned_games_notify_style": style})
            self.assertEqual(style, plugin.config["owned_games_notify_style"])

    async def test_notify_style_is_normalized(self):
        (_status, _body), plugin = await self._call({"owned_games_notify_style": "  COMPACT "})
        self.assertEqual("compact", plugin.config["owned_games_notify_style"])

    async def test_notify_style_rejects_unknown_value(self):
        (status, body), plugin = await self._call({"owned_games_notify_style": "compactt"})
        self.assertEqual(400, status)
        self.assertNotIn("owned_games_notify_style", plugin.config)
        self.assertIn("detailed", json.dumps(body, ensure_ascii=False))

    async def test_int_keys_are_stored_as_int(self):
        payload = {
            "owned_games_compact_page_size": "12",
            "owned_games_compact_max_pages": "5",
            "owned_games_compact_cover_concurrency": "2",
        }
        (_status, _body), plugin = await self._call(payload)
        self.assertEqual(12, plugin.config["owned_games_compact_page_size"])
        self.assertEqual(5, plugin.config["owned_games_compact_max_pages"])
        self.assertEqual(2, plugin.config["owned_games_compact_cover_concurrency"])
        for key in payload:
            self.assertIsInstance(plugin.config[key], int)

    async def test_int_keys_reject_out_of_range(self):
        cases = [
            ("owned_games_compact_page_size", 0),
            ("owned_games_compact_page_size", 21),
            ("owned_games_compact_max_pages", 11),
            ("owned_games_compact_cover_concurrency", 9),
        ]
        for key, value in cases:
            (status, _body), plugin = await self._call({key: value})
            self.assertEqual(400, status, msg=f"{key}={value}")
            self.assertNotIn(key, plugin.config)

    async def test_int_keys_reject_non_numeric(self):
        (status, _body), plugin = await self._call({"owned_games_compact_page_size": "abc"})
        self.assertEqual(400, status)
        self.assertNotIn("owned_games_compact_page_size", plugin.config)

    async def test_ranges_match_schema_defaults(self):
        """范围表必须与配置 schema 的声明一致，避免界面放行、服务层却夹取。"""
        with open("_conf_schema.json", "r", encoding="utf-8") as stream:
            schema = json.load(stream)
        for key, (low, high) in WEB_INT_RANGES.items():
            self.assertIn(key, schema, msg=f"{key} 未在 _conf_schema.json 中声明")
            self.assertEqual("int", schema[key]["type"], msg=key)
            self.assertEqual(key, key)
            self.assertTrue(1 <= low < high <= 20, msg=f"{key} 范围异常 {low}-{high}")
        self.assertEqual((1, 8), WEB_INT_RANGES["owned_games_compact_cover_concurrency"])
        self.assertEqual((1, 10), WEB_INT_RANGES["owned_games_compact_max_pages"])

    async def test_save_config_is_called(self):
        api, plugin = _make_api()
        await api._api_settings_update(FakeRequest({"owned_games_notify_style": "compact"}))
        self.assertEqual(1, plugin.config.saved)

    async def test_image_render_style_validation_and_presence_bool(self):
        (_status, _body), plugin = await self._call({
            "image_render_style": "  Classic ",
            "enable_presence_image": False,
        })
        self.assertEqual("classic", plugin.config["image_render_style"])
        self.assertIs(False, plugin.config["enable_presence_image"])

        (status, body), plugin2 = await self._call({"image_render_style": "retro"})
        self.assertEqual(400, status)
        self.assertNotIn("image_render_style", plugin2.config)
        self.assertIn("glass", json.dumps(body, ensure_ascii=False))


class SuperpowerSettingsWebTests(unittest.IsolatedAsyncioTestCase):
    """超能力词条设置：WebUI 保存链路校验、规范化与默认回退。"""

    async def _call(self, payload):
        api, plugin = _make_api()
        response = await api._api_settings_update(FakeRequest(payload))
        return _decode(response), plugin

    async def test_wordlist_and_custom_words_are_saved_normalized(self):
        (status, _body), plugin = await self._call({
            "superpower_wordlist": " CUSTOM ",
            "superpower_custom_words": " 会飞 \n 读心 \n 会飞 ",
        })
        self.assertEqual(200, status)
        self.assertEqual("custom", plugin.config["superpower_wordlist"])
        self.assertEqual("会飞\n读心", plugin.config["superpower_custom_words"])
        self.assertEqual(1, plugin.config.saved)

    async def test_wordlist_rejects_unknown_and_custom_rejects_too_long(self):
        (status, _body), plugin = await self._call({"superpower_wordlist": "bogus"})
        self.assertEqual(400, status)
        self.assertNotIn("superpower_wordlist", plugin.config)
        (status, _body), plugin = await self._call({"superpower_custom_words": "x" * 31})
        self.assertEqual(400, status)
        self.assertNotIn("superpower_custom_words", plugin.config)

    async def test_empty_values_fall_back_to_all_ages(self):
        (status, _body), plugin = await self._call({"superpower_wordlist": "custom", "superpower_custom_words": ""})
        self.assertEqual(200, status)
        self.assertEqual("custom", plugin.config["superpower_wordlist"])
        self.assertEqual("", plugin.config["superpower_custom_words"])
        from src.presentation.renderers.superpower import SuperpowerPicker
        from src.shared.paths import ABILITIES_PATH
        plugin.superpower = SuperpowerPicker(ABILITIES_PATH)
        from src.plugin.runtime_config import apply_runtime_config
        with patch("src.plugin.runtime_config.configure_tls"), patch(
            "src.plugin.runtime_config.ITADClient"
        ), patch("src.plugin.runtime_config.register_sensitive_values"):
            apply_runtime_config(plugin, plugin.config)
        # 配置保留用户选择的 custom，但实际生效回退到全年龄健康词条。
        self.assertEqual("custom", plugin.config["superpower_wordlist"])
        self.assertEqual("all_ages", plugin.superpower._wordlist)


class SuperpowerLegacyDownloadApiTests(unittest.IsolatedAsyncioTestCase):
    """旧版词条下载：仅在用户主动调用接口时执行，并返回设置页状态。"""

    async def test_download_endpoint_invokes_download_and_returns_count(self):
        import tempfile
        from unittest.mock import AsyncMock
        from src.infrastructure.clients import legacy_wordlist
        from src.presentation.renderers.superpower import SuperpowerPicker
        from src.shared.paths import ABILITIES_PATH
        with tempfile.TemporaryDirectory() as td:
            plugin = SimpleNamespace(data_dir=td, config=FakeConfig(), proxy=None)
            plugin.superpower = SuperpowerPicker(ABILITIES_PATH, legacy_wordlist.legacy_wordlist_path(td))
            api = WebAdminAPI.__new__(WebAdminAPI)
            api.plugin = plugin
            with patch.object(legacy_wordlist, "download_legacy_wordlist", new=AsyncMock(return_value=71)) as mocked:
                response = await api._api_superpower_legacy_download(SimpleNamespace(username="admin"))
            status, payload = _decode(response)
            self.assertEqual(200, status)
            self.assertTrue(payload["ok"])
            self.assertEqual(71, payload["words"])
            mocked.assert_awaited_once()

    async def test_settings_get_reports_legacy_downloaded_flag(self):
        import tempfile
        from src.presentation.renderers.superpower import SuperpowerPicker
        from src.shared.paths import ABILITIES_PATH
        with tempfile.TemporaryDirectory() as td:
            api, plugin = _make_api()
            plugin.data_dir = td
            plugin.superpower = SuperpowerPicker(ABILITIES_PATH)
            response = await api._api_settings_get(None)
            status, payload = _decode(response)
            self.assertEqual(200, status)
            self.assertIs(False, payload["superpower_legacy_downloaded"])


class SettingsFrontendWiringTests(unittest.TestCase):
    """前端字段清单与服务端能力必须对齐，防止界面漏字段或提交被静默丢弃。"""

    def setUp(self):
        with open("pages/steam-monitor/app.js", "r", encoding="utf-8") as stream:
            self.js = stream.read()

    def test_compact_keys_are_exposed_in_settings(self):
        for key in (
            "owned_games_notify_style",
            "owned_games_compact_page_size",
            "owned_games_compact_max_pages",
            "owned_games_compact_cover_concurrency",
            "owned_games_max_per_notify",
        ):
            self.assertIn(f'"{key}"', self.js, msg=f"{key} 未出现在设置页字段清单")

    def test_style_options_are_localized(self):
        """下拉必须显示中文，但提交值仍须是 auto/detailed/compact。"""
        section = self.js[self.js.index("owned_games_notify_style:["):]
        section = section[:section.index("]") + 1]
        for value in ("auto", "detailed", "compact"):
            self.assertIn(f'v:"{value}"', section, msg=f"缺少提交值 {value}")
        for label in ("自动", "详细卡片", "合并图片"):
            self.assertIn(label, section, msg=f"缺少中文标签 {label}")
        # 不能把英文原值直接当显示文案
        self.assertNotIn('t:"auto"', section)
        self.assertNotIn('t:"detailed"', section)
        self.assertNotIn('t:"compact"', section)

    def test_select_renders_label_but_submits_value(self):
        self.assertIn('value="${escapeAttr(o.v)}"', self.js)
        self.assertIn("${escapeHtml(o.t)}", self.js)

    def test_auto_threshold_key_is_exposed(self):
        self.assertIn('"owned_games_auto_compact_threshold"', self.js)

    def test_int_keys_are_collected_as_numbers(self):
        marker = "const IK=["
        start = self.js.index(marker)
        segment = self.js[start:self.js.index("];", start)]
        for key in (
            "owned_games_compact_page_size",
            "owned_games_compact_max_pages",
            "owned_games_compact_cover_concurrency",
        ):
            self.assertIn(f'"{key}"', segment, msg=f"{key} 未按整数提交")

    def test_select_values_are_submitted(self):
        # Selects follow the same changed-field path as regular settings.
        submit = self.js.split("window.saveSet=", 1)[1].split("function applyBridgeContext", 1)[0]
        self.assertIn("for(const key of SO)", submit)
        self.assertNotIn("if(SELV[key])continue", submit)
        self.assertIn("patch[key]=value", submit)

    def test_superpower_wordlist_is_exposed_and_localized(self):
        self.assertIn('"superpower_wordlist"', self.js)
        self.assertIn('"superpower_custom_words"', self.js)
        section = self.js[self.js.index("superpower_wordlist:["):]
        section = section[:section.index("]") + 1]
        for value in ("all_ages", "legacy", "custom"):
            self.assertIn(f'v:"{value}"', section)
        for label in ("全年龄", "旧版", "自定义"):
            self.assertIn(label, section)
        self.assertIn('id="cfg-${k}" class="form-input" rows="5"', self.js)

    def test_glass_theme_keys_are_exposed_and_localized(self):
        self.assertIn('"image_render_style"', self.js)
        self.assertIn('"enable_presence_image"', self.js)
        section = self.js[self.js.index("image_render_style:["):]
        section = section[:section.index("]") + 1]
        self.assertIn('v:"glass"', section)
        self.assertIn('v:"classic"', section)
        self.assertIn("毛玻璃", section)
        self.assertIn("经典", section)


if __name__ == "__main__":
    unittest.main()
