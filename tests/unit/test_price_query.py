import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from PIL import ImageDraw, ImageFont

from src.application.services.price_query import PriceQueryService
from src.infrastructure.clients.itad import ITADClient, ITADGame
from src.presentation.renderers import game_detail


class PriceQueryServiceTests(unittest.IsolatedAsyncioTestCase):
    def _service(self, **client_methods):
        client = SimpleNamespace(**client_methods)
        plugin = SimpleNamespace(
            ITAD_CLIENT=client,
            config={"price_currency": "CNY", "price_region": "CN", "price_compare_regions": "NONE"},
            fetch_region_price=AsyncMock(return_value=None),
            fetch_game_details=AsyncMock(return_value=None),
            fetch_game_reviews_both=AsyncMock(return_value=None),
        )
        return PriceQueryService(plugin), plugin

    async def test_settings_returns_typed_named_values(self):
        service, _ = self._service()

        settings = service._settings()

        self.assertEqual("CNY", settings.currency)
        self.assertEqual("CN", settings.region)
        self.assertEqual("NONE", settings.compare_region)

    async def test_settings_rejects_unknown_values_and_keeps_twd(self):
        service, plugin = self._service()
        plugin.config = {
            "price_currency": "TWD",
            "price_region": "ZZ",
            "price_compare_regions": "XX,UA",
        }

        settings = service._settings()

        self.assertEqual("TWD", settings.currency)
        self.assertEqual("TW", settings.region)
        self.assertEqual("NONE", settings.compare_region)

    async def test_settings_missing_compare_region_means_no_compare(self):
        service, plugin = self._service()
        plugin.config = {"price_currency": "JPY"}

        settings = service._settings()

        self.assertEqual("JPY", settings.currency)
        self.assertEqual("JP", settings.region)
        self.assertEqual("NONE", settings.compare_region)

    async def test_resolve_games_uses_store_url_lookup(self):
        game = ITADGame(id="itad1", title="Elden Ring", appid="1245620")
        service, plugin = self._service(
            lookup_steam_appid=AsyncMock(return_value=game),
            search_games=AsyncMock(return_value=[]),
        )

        resolved = await service.resolve_games("https://store.steampowered.com/app/1245620/")

        self.assertEqual([game], resolved["games"])
        self.assertEqual("SUCCESS", resolved["status"])
        plugin.ITAD_CLIENT.lookup_steam_appid.assert_awaited_once_with("1245620")
        plugin.ITAD_CLIENT.search_games.assert_not_called()

    async def test_resolve_games_keeps_steam_only_when_lookup_fails(self):
        service, plugin = self._service(
            lookup_steam_appid=AsyncMock(return_value=None),
            search_games=AsyncMock(return_value=[]),
        )

        resolved = await service.resolve_games("https://store.steampowered.com/app/1245620/")

        games = resolved["games"]
        self.assertEqual(1, len(games))
        self.assertEqual("SUCCESS", resolved["status"])
        self.assertEqual("steam:1245620", games[0].id)
        self.assertEqual("", games[0].itad_id)
        self.assertEqual("1245620", games[0].appid)
        plugin.ITAD_CLIENT.search_games.assert_not_called()

    async def test_build_card_skips_itad_price_for_steam_only_identity(self):
        game = ITADGame(id="steam:1245620", title="ELDEN RING", appid="1245620")
        service, plugin = self._service(get_price_summary=AsyncMock(return_value={"current_price": 99}))
        plugin.fetch_game_details = AsyncMock(return_value={
            "name": "ELDEN RING",
            "store_appid": "1245620",
            "price_overview": {"final": 29800, "initial": 29800, "currency": "CNY", "discount_percent": 0},
        })

        card = await service.build_card(game, include_reviews=False)

        plugin.ITAD_CLIENT.get_price_summary.assert_not_called()
        self.assertEqual("ELDEN RING", card.detail["name"])
        self.assertEqual("steam_store", card.current_price["source"])
        self.assertEqual(298, card.current_price["value"])
        self.assertEqual({}, card.summary)

    async def test_resolve_games_translates_chinese_when_search_empty(self):
        translated = ITADGame(id="itad1", title="Elden Ring", appid="1245620")
        translator = AsyncMock(return_value="Elden Ring")
        client = SimpleNamespace(
            lookup_steam_appid=AsyncMock(),
            search_games=AsyncMock(side_effect=[
                {"games": [], "status": "EMPTY", "provider": "steam", "retryable": False, "used_fallback": False},
                {"games": [translated], "status": "SUCCESS", "provider": "itad", "retryable": False, "used_fallback": False},
            ]),
        )
        plugin = SimpleNamespace(ITAD_CLIENT=client, config={})
        service = PriceQueryService(plugin, translator=translator)

        resolved = await service.resolve_games("艾尔登法环")

        self.assertEqual([translated], resolved["games"])
        self.assertTrue(resolved["used_fallback"])
        translator.assert_awaited_once_with("艾尔登法环")
        self.assertEqual(
            [call("艾尔登法环"), call("Elden Ring")],
            client.search_games.await_args_list,
        )

    async def test_resolve_games_does_not_translate_timeout(self):
        translator = AsyncMock(return_value="Elden Ring")
        client = SimpleNamespace(
            lookup_steam_appid=AsyncMock(),
            search_games=AsyncMock(return_value={
                "games": [],
                "status": "TIMEOUT",
                "provider": "itad",
                "retryable": True,
                "used_fallback": True,
            }),
        )
        plugin = SimpleNamespace(ITAD_CLIENT=client, config={})
        service = PriceQueryService(plugin, translator=translator)

        resolved = await service.resolve_games("艾尔登法环")

        self.assertEqual("TIMEOUT", resolved["status"])
        translator.assert_not_awaited()
        client.search_games.assert_awaited_once_with("艾尔登法环")

    async def test_build_card_falls_back_when_primary_itad_region_has_no_price(self):
        game = ITADGame(id="itad1", title="Locked", appid="1")
        service, plugin = self._service(
            get_price_summary=AsyncMock(side_effect=[
                {"current_price": None},
                {"current_price": 99, "currency": "CNY", "region": "HK"},
            ]),
        )
        plugin.fetch_game_details = AsyncMock(return_value={"name": "Locked", "_store_region": "HK", "store_appid": "1"})
        plugin.fetch_game_reviews_both = AsyncMock(return_value={"all": {}, "schinese": {}})
        plugin.fetch_region_price = AsyncMock(return_value=None)

        card = await service.build_card(game)

        self.assertEqual(99, card.summary["current_price"])
        self.assertTrue(card.locked)
        self.assertIn("当前游戏锁", card.store_message)
        self.assertEqual("CN", card.current_price["requested_region"])
        self.assertEqual("HK", card.current_price["actual_region"])
        self.assertTrue(card.current_price["is_fallback"])
        self.assertEqual("itad", card.summary["source"])
        self.assertNotIn("CN", card.region_prices)
        self.assertEqual(
            [call("itad1", "CN", timeout=4), call("itad1", "HK", timeout=4)],
            plugin.ITAD_CLIENT.get_price_summary.await_args_list,
        )

    async def test_steam_fallback_preserves_independent_source_and_requested_region(self):
        primary = {
            "cdk_shop": "Primary Seller", "cdk_amount": 0, "cdk_currency": "USD",
            "history_low": 3, "history_low_currency": "USD",
        }
        fallback = {
            "current_price": 20, "current_regular": 40, "currency": "HKD", "cut": 50,
            "cdk_shop": "Fallback Seller", "cdk_amount": 2, "cdk_currency": "HKD",
            "history_low": 1, "history_low_currency": "HKD",
        }
        provider = AsyncMock(side_effect=lambda game_id, region, **_: {"CN": primary, "HK": fallback}[region])
        service, plugin = self._service(get_price_summary=provider)
        plugin.fetch_game_details.return_value = {
            "name": "Current Steam Store Game", "_store_region": "CN",
            "price_overview": {"currency": "CNY", "final": 3200},
        }
        game = ITADGame(id="itad-fallback", title="Synthetic Game", appid="1")
        card = await service.build_card(game, include_reviews=False)
        self.assertEqual((32, "steam_store", False), tuple(card.current_price[k] for k in ("value", "source", "is_fallback")))
        self.assertEqual((17.15, 34.3, "CNY"), tuple(card.summary[k] for k in ("current_price", "current_regular", "currency")))
        self.assertEqual(("Primary Seller", 0, 20.18), tuple(card.summary[k] for k in ("cdk_shop", "cdk_amount", "history_low")))

        # 切到原回退区时读取该区本来的独立数据，并重建区域标志。
        plugin.config["price_region"] = "HK"
        hk = await service.build_card(game, include_reviews=False)
        self.assertEqual(("HK", "HK", False), tuple(hk.current_price[k] for k in ("requested_region", "actual_region", "is_fallback")))
        self.assertEqual(("Fallback Seller", 1.72, 0.86), tuple(hk.summary[k] for k in ("cdk_shop", "cdk_amount", "history_low")))
        self.assertEqual(["CN", "HK"], [invocation.args[1] for invocation in provider.await_args_list])

    async def test_core_timeout_does_not_wait_for_enhancements(self):
        game = ITADGame(id="itad1", title="Slow", appid="1")
        service, plugin = self._service(get_price_summary=AsyncMock(return_value={}))

        async def slow_detail(*args, **kwargs):
            await asyncio.sleep(0.05)
            return {"name": "Slow"}

        plugin.fetch_game_details = slow_detail
        plugin.fetch_game_reviews_both = AsyncMock(return_value={"all": {"text": "好评"}})
        service.CORE_BUDGET_SECONDS = 0.01
        service.TOTAL_BUDGET_SECONDS = 0.2

        with self.assertRaises(TimeoutError):
            await service.build_card(game)
        plugin.fetch_game_reviews_both.assert_not_called()

    async def test_enhancement_timeout_keeps_core_card(self):
        game = ITADGame(id="itad1", title="Core", appid="1")
        service, plugin = self._service(
            get_price_summary=AsyncMock(return_value={"current_price": 42, "currency": "CNY"}),
        )
        plugin.fetch_game_details = AsyncMock(return_value={"name": "Core", "store_appid": "1"})
        async def region_price(appid, region, deadline=None):
            if region == "UA":
                await asyncio.sleep(0.3)
                return {"current_price": 10, "region": "UA", "currency": "UAH"}
            return {"current_price": 42, "region": region, "currency": "CNY"}

        plugin.fetch_region_price = region_price

        async def slow_reviews(*args, **kwargs):
            await asyncio.sleep(0.3)
            return {"all": {"text": "好评"}}

        plugin.fetch_game_reviews_both = slow_reviews
        plugin.config["price_compare_regions"] = "UA"
        service.CORE_BUDGET_SECONDS = 0.2
        service.TOTAL_BUDGET_SECONDS = 0.23
        service.REGION_ATTEMPT_SECONDS = 0.05

        card = await service.build_card(game)

        self.assertEqual(42, card.summary["current_price"])
        self.assertEqual("Core", card.detail["name"])
        self.assertIsNone(card.reviews)
        self.assertNotIn("UA", card.region_prices)

    async def test_current_price_prefers_itad_over_store(self):
        game = ITADGame(id="itad1", title="Priced", appid="1")
        service, plugin = self._service(
            get_price_summary=AsyncMock(return_value={
                "current_price": 42,
                "current_regular": 60,
                "currency": "CNY",
                "cut": 30,
                "steam_low": 21,
                "steam_low_currency": "CNY",
                "steam_low_cut": 65,
                "history_low": 9,
            }),
        )
        plugin.fetch_game_details = AsyncMock(return_value={
            "name": "Priced",
            "price_overview": {"final": 9900, "initial": 12800, "currency": "CNY", "discount_percent": 23},
        })

        card = await service.build_card(game, include_reviews=False)

        self.assertEqual("itad_steam", card.current_price["source"])
        self.assertEqual(42, card.current_price["value"])
        self.assertEqual("itad_steam_store_low", card.history_low["source"])
        self.assertEqual(21, card.history_low["value"])

    async def test_current_price_uses_store_when_itad_has_no_price(self):
        game = ITADGame(id="itad1", title="Store", appid="1")
        service, plugin = self._service(get_price_summary=AsyncMock(return_value={}))
        plugin.fetch_game_details = AsyncMock(return_value={
            "name": "Store",
            "price_overview": {"final": 9900, "initial": 12800, "currency": "CNY", "discount_percent": 23},
        })

        card = await service.build_card(game, include_reviews=False)

        self.assertEqual("steam_store", card.current_price["source"])
        self.assertEqual(99, card.current_price["value"])
        self.assertFalse(card.current_price["is_fallback"])
        self.assertEqual("none", card.history_low["source"])
        self.assertIsNone(card.history_low["value"])

    async def test_store_fallback_price_is_not_shown_as_primary_region(self):
        game = ITADGame(id="itad1", title="Locked", appid="1")
        service, plugin = self._service(get_price_summary=AsyncMock(return_value={}))
        plugin.fetch_game_details = AsyncMock(return_value={
            "name": "Locked",
            "store_appid": "1",
            "_store_region": "HK",
            "_requested_region": "CN",
            "_store_fallback": True,
            "price_overview": {"final": 12800, "initial": 12800, "currency": "HKD", "discount_percent": 0},
        })
        plugin.fetch_region_price = AsyncMock(return_value={
            "current_price": 128,
            "current_regular": 128,
            "currency": "HKD",
            "cut": 0,
            "region": "HK",
            "requested_region": "CN",
            "is_fallback": True,
            "source": "steam_store",
        })

        card = await service.build_card(game, include_reviews=False)

        self.assertEqual("HK", card.current_price["actual_region"])
        self.assertEqual("CN", card.current_price["requested_region"])
        self.assertTrue(card.current_price["is_fallback"])
        self.assertEqual("steam_store", card.current_price["source"])
        self.assertNotIn("CN", card.region_prices)
        self.assertTrue(card.region_prices["HK"]["is_fallback"])
        self.assertIn("价格来自港区回退", card.store_message)

    async def test_itad_region_fallback_uses_remaining_attempt_budget(self):
        game = ITADGame(id="itad1", title="Fallback", appid="1")
        service, plugin = self._service(get_price_summary=AsyncMock(return_value={"current_price": None}))
        plugin.fetch_game_details = AsyncMock(return_value={"name": "Fallback"})

        card = await service.build_card(game, include_reviews=False)

        self.assertLessEqual(
            plugin.ITAD_CLIENT.get_price_summary.await_args.kwargs.get("timeout", 99),
            service.REGION_ATTEMPT_SECONDS,
        )
        self.assertEqual("none", card.current_price["source"])

    async def _render_price_text(self, card, style):
        text = []
        struck = []
        original_text = ImageDraw.ImageDraw.text
        original_line = ImageDraw.ImageDraw.line

        def record_text(draw, xy, value, *args, **kwargs):
            if draw._image.width == game_detail.CARD_WIDTH:
                text.append((value, xy[1]))
            return original_text(draw, xy, value, *args, **kwargs)

        def record_line(draw, xy, fill=None, *args, **kwargs):
            if fill == game_detail.STEAM_STRIKE:
                struck.append(xy)
            return original_line(draw, xy, fill, *args, **kwargs)

        def record_shadow(canvas, xy, value, *args, **kwargs):
            text.append((value, xy[1]))
            return original_shadow(canvas, xy, value, *args, **kwargs)

        original_shadow = game_detail.draw_text_soft_shadow
        # 固定字体，不依赖操作系统或字体包。捕获实际绘图语义而非 OCR 或 PNG 签名。
        def font(*args, **kwargs):
            return ImageFont.load_default()

        with (
            patch.object(game_detail, "_download_image", AsyncMock(return_value=None)),
            patch.object(game_detail, "_font", font),
            patch.object(game_detail, "load_glass_font", font),
            patch.object(ImageDraw.ImageDraw, "text", record_text),
            patch.object(ImageDraw.ImageDraw, "line", record_line),
            patch.object(game_detail, "draw_text_soft_shadow", record_shadow),
            patch.object(game_detail, "draw_alpha_line", wraps=game_detail.draw_alpha_line) as glass_strikes,
        ):
            await game_detail.render_game_detail_image(
                card.card_data,
                itad_summary=card.summary,
                region_prices=card.region_prices,
                current_price=card.current_price,
                history_low=card.history_low,
                style=style,
            )
            strike_count = len(struck) + glass_strikes.call_count
        return text, strike_count

    def _assert_price_row(self, text, label, amount):
        y = next(y for value, y in text if value == label)
        self.assertIn((amount, y), text)

    async def test_dollar_prices_match_cold_and_warm_cards_in_both_styles(self):
        raw = {
            "current_price": 10, "current_regular": 20, "currency": "USD", "cut": 50,
            "steam_low": 0, "steam_low_currency": "USD", "steam_low_cut": 100,
            "cdk_shop": "Seller", "cdk_amount": 4, "cdk_currency": "USD",
            "history_low": 3, "history_low_currency": "USD",
        }
        provider = AsyncMock(return_value=raw)
        service, plugin = self._service(get_price_summary=provider)
        game = ITADGame(id="itad-usd", title="Synthetic Game")

        cold = await service.build_card(game, include_reviews=False)
        warm = await service.build_card(game, include_reviews=False)
        self.assertEqual(cold.current_price, warm.current_price)
        self.assertEqual((67.25, 134.51, "CNY"), tuple(cold.current_price[k] for k in ("value", "regular", "currency")))
        self.assertEqual(cold.summary, warm.summary)
        self.assertEqual((10, 20, "USD"), tuple(raw[k] for k in ("current_price", "current_regular", "currency")))

        for style in ("classic", "glass"):
            with self.subTest(style=style):
                text, strikes = await self._render_price_text(cold, style)
                self.assertEqual((text, strikes), await self._render_price_text(warm, style))
                self.assertEqual(1, strikes)
                self._assert_price_row(text, "Steam 史低", "¥0")
                self._assert_price_row(text, "第三方报价", "¥26.9")
                self._assert_price_row(text, "全店史低", "¥20.18")
                self.assertTrue({"Steam 现价", "¥67.25", "¥134.51", "(Seller)", "(ITAD)"} <= {value for value, _ in text})

        plugin.config["price_currency"] = "USD"
        in_dollars = await service.build_card(game, include_reviews=False)
        self.assertEqual((10, 20, "USD"), tuple(in_dollars.current_price[k] for k in ("value", "regular", "currency")))
        provider.assert_awaited_once()

    async def test_no_steam_deal_does_not_relabel_third_party_or_all_store_prices(self):
        client = ITADClient(api_key="test")
        client.get_prices = AsyncMock(return_value={
            "deals": [{
                "shop": {"id": 2, "name": "Seller"},
                "price": {"amount": 0, "currency": "SGD"},
                "storeLow": {"amount": 1, "currency": "USD"},
            }],
            "historyLow": {"all": {"amount": 3, "currency": "CAD"}},
        })
        service, plugin = self._service(get_price_summary=client.get_price_summary)
        plugin.fetch_game_details.return_value = {"name": "No Store Price", "price_overview": {"currency": "USD", "initial": 1000}}
        card = await service.build_card(ITADGame(id="itad-no-steam", title="Synthetic Game", appid="1"), include_reviews=False)
        self.assertEqual("none", card.current_price["source"])
        self.assertEqual("none", card.history_low["source"])
        self.assertEqual((0, "SGD"), (card.summary["cdk_amount"], card.summary["cdk_currency"]))
        self.assertEqual((3, "CAD"), (card.summary["history_low"], card.summary["history_low_currency"]))
        for style in ("classic", "glass"):
            with self.subTest(style=style):
                text, strikes = await self._render_price_text(card, style)
                self._assert_price_row(text, "Steam 史低", "暂无")
                self._assert_price_row(text, "第三方报价", "S$0")
                self._assert_price_row(text, "全店史低", "3 CAD")
                price_y = next(y for value, y in text if value == "Steam 现价")
                self.assertTrue(any(value == "暂无" and 0 < y - price_y < 30 for value, y in text))
                self.assertNotIn("$1", {value for value, _ in text})
                self.assertEqual(0, strikes)

    async def test_region_comparison_respects_currency_zero_and_discount(self):
        service, plugin = self._service(get_price_summary=AsyncMock(return_value={}))
        plugin.config.update(price_currency="USD", price_region="US", price_compare_regions="HK")
        primary = {"currency": "USD", "current_price": 2, "current_regular": 15, "cut": 0}
        quote = {"currency": "SGD", "current_price": 8, "current_regular": 9, "cut": 0}
        plugin.fetch_region_price.side_effect = lambda appid, region, **_: primary if region == "US" else quote
        game = ITADGame(id="steam:1", title="Two Region Prices", appid="1")

        mixed = await service.build_card(game, include_reviews=False)
        self.assertEqual(2, mixed.current_price["value"])
        for style in ("classic", "glass"):
            with self.subTest(style=style):
                text, strikes = await self._render_price_text(mixed, style)
                drawn = {value for value, _ in text}
                self.assertTrue({"$2", "S$8"} <= drawn)
                self.assertFalse(any("更贵" in value for value in drawn))
                self.assertFalse({"$15", "S$9"} & drawn)
                self.assertEqual(0, strikes)

        service._cache.clear()
        primary["current_price"] = 0
        quote["currency"] = "USD"
        same_currency = await service.build_card(game, include_reviews=False)
        self.assertEqual(0, same_currency.current_price["value"])
        for style in ("classic", "glass"):
            with self.subTest(style=style):
                text, strikes = await self._render_price_text(same_currency, style)
                self.assertIn("港区更贵，多花$8", {value for value, _ in text})
                self.assertEqual(0, strikes)
