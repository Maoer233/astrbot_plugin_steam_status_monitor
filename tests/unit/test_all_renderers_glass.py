"""全插件 9 类既有图片渲染器的毛玻璃（glass）与经典（classic）双分支回归测试。"""
import datetime
import io
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image, ImageChops, ImageDraw
import pytest

from src.application.services.achievement_monitor import AchievementMonitor
from src.presentation.renderers.achievement_blacklist import render_achievement_blacklist_image
from src.presentation.renderers.game_detail import render_game_detail_image
from src.presentation.renderers.game_end import render_game_end_image
from src.presentation.renderers.game_start import render_game_start_image
from src.presentation.renderers.owned_game import render_owned_game_image
from src.presentation.renderers.owned_games_batch import BATCH_WIDTH, render_owned_games_batch_image
from src.presentation.renderers.presence import render_presence_image
from src.presentation.renderers.rank import render_rank_image
from src.presentation.renderers.steam_list import render_steam_list_image


TEST_VERSION = "4.15.0"


def _assert_label_pixels(render, label, region):
    """Compare full rendering with only this exact foreground text suppressed.

    Keep inputs, avatar layout, other labels and even the soft text shadow
    unchanged. Comparing with an unset superpower or GameId does not give
    that guarantee, and can pass even if the letters were never painted.
    """
    draw_text = ImageDraw.ImageDraw.text

    def omit_foreground(draw, xy, text, *args, **kwargs):
        fill = kwargs.get("fill", args[0] if args else None)
        if text == label and isinstance(fill, tuple) and any(fill[:3]):
            return None
        return draw_text(draw, xy, text, *args, **kwargs)

    with render() as drawn:
        with patch.object(ImageDraw.ImageDraw, "text", omit_foreground):
            without_text = render()
        with without_text:
            bbox = ImageChops.difference(drawn, without_text).getbbox()
        assert bbox is not None, f"{label!r} has no painted foreground glyphs"
        x0, y0, x1, y1 = region(drawn.size)
        assert x0 <= bbox[0] < bbox[2] <= x1, (label, bbox, (x0, y0, x1, y1))
        assert y0 <= bbox[1] < bbox[3] <= y1, (label, bbox, (x0, y0, x1, y1))
        assert bbox[2] - bbox[0] >= 8 and bbox[3] - bbox[1] >= 4, (label, bbox)


def _glass_start_card():
    return render_game_start_image(
        "浅仓透", None, "Fixture Game", None, superpower="诱惑术",
        game_id="413150", version=TEST_VERSION, style="glass",
    )


def _glass_end_card():
    return render_game_end_image(
        "浅仓透", None, "Fixture Game", None, "2026-12-07 01:20", "",
        duration_h=0.6, game_id="413150", version=TEST_VERSION, style="glass",
    )


@pytest.mark.parametrize(("label", "vertical_bounds"), [
    ("今天的超能力", (113, 132)),
    ("诱惑术", (132, 155)),
])
def test_game_start_glass_paints_superpower_text(steam_render_font, label, vertical_bounds):
    _assert_label_pixels(
        _glass_start_card, label, lambda _: (122, vertical_bounds[0], 226, vertical_bounds[1])
    )


def test_game_start_glass_paints_panel_gameid_and_outer_version(steam_render_font):
    _assert_label_pixels(
        _glass_start_card, "GameId:413150", lambda size: (size[0] - 140, 145, size[0] - 29, 175)
    )
    _assert_label_pixels(
        _glass_start_card, f"v{TEST_VERSION}", lambda size: (size[0] - 80, 175, size[0], size[1])
    )


def test_game_end_glass_paints_status_luck_panel_gameid_and_outer_version(steam_render_font, monkeypatch):
    class FixedDate(datetime.date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 7)

    monkeypatch.setattr(datetime, "date", FixedDate)
    # The end card displays daily luck, not the start card's superpower.
    _assert_label_pixels(_glass_end_card, "结束游戏", lambda _: (228, 60, 338, 92))
    _assert_label_pixels(_glass_end_card, "人品 8", lambda _: (132, 105, 222, 130))
    _assert_label_pixels(
        _glass_end_card, "GameId:413150", lambda size: (size[0] - 140, 145, size[0] - 29, 175)
    )
    _assert_label_pixels(
        _glass_end_card, f"v{TEST_VERSION}", lambda size: (size[0] - 80, 175, size[0], size[1])
    )


@pytest.mark.parametrize(("kind", "labels"), [
    ("online", ("已上线",)),
    ("offline", ("已离线", "本次在线 45.0分钟")),
])
def test_presence_glass_paints_direction_and_duration(steam_render_font, kind, labels):
    def render():
        return render_presence_image("合成玩家", kind, online_minutes=45, event_time="12:05")

    with render() as card:
        assert card.size == (512, 192)
    # 状态文案与时长胶囊都在头像右侧的面板文字列内（右侧留给大号时间块）
    for label in labels:
        _assert_label_pixels(render, label, lambda size: (156, 50, size[0] - 28, 150))


@pytest.mark.usefixtures("steam_render_font")
class AllRenderersDualStyleTests(unittest.IsolatedAsyncioTestCase):
    def test_game_start_and_end_dual_styles(self):
        for style in ("classic", "glass"):
            start_img = render_game_start_image(
                "浅仓透",
                None,
                "Counter-Strike 2",
                None,
                playtime_hours=128.5,
                superpower="子弹时间",
                online_count=987654,
                version=TEST_VERSION,
                game_id="730",
                style=style,
            )
            self.assertEqual(192, start_img.height)
            self.assertGreaterEqual(start_img.width, 512)

            end_img = render_game_end_image(
                "月島 沙織",
                None,
                "魔法使之夜",
                None,
                "2026-12-07 01:20",
                "沉浸在游戏世界，时间过得飞快喵！",
                duration_h=0.6,
                style=style,
                version=TEST_VERSION,
                game_id="2052410",
            )
            self.assertEqual(192, end_img.height)
            self.assertGreaterEqual(end_img.width, 512)

    async def test_achievement_monitor_dual_styles(self):
        details = {
            "ACH_COMMON": {
                "name": "初出茅庐",
                "description": "完成新手教程关卡",
                "percent": 64.2,
                "game_name": "艾尔登法环",
            },
            "ACH_RARE": {
                "name": "艾尔登之王",
                "description": "达成稀有结局并收集全部传说武器",
                "percent": 4.8,
                "game_name": "艾尔登法环",
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            monitor = AchievementMonitor(tmp)
            with patch.object(
                monitor,
                "_prefetch_achievement_icons",
                new=AsyncMock(return_value={}),
            ):
                classic_png = await monitor.render_achievement_image(
                    details,
                    {"ACH_COMMON", "ACH_RARE"},
                    player_name="褪色者",
                    unlocked_set={"ACH_COMMON", "ACH_RARE"},
                    style="classic",
                )
                glass_png = await monitor.render_achievement_image(
                    details,
                    {"ACH_COMMON", "ACH_RARE"},
                    player_name="褪色者",
                    unlocked_set={"ACH_COMMON", "ACH_RARE"},
                    style="glass",
                    version=TEST_VERSION,
                )
        for payload, expected_width in ((classic_png, 420), (glass_png, 468)):
            with Image.open(io.BytesIO(payload)) as image:
                image.load()
                self.assertEqual("PNG", image.format)
                self.assertEqual(expected_width, image.width)

    def test_owned_game_and_batch_dual_styles(self):
        card_data = {
            "short_description": "一款关于探索与建造的独立冒险游戏。",
            "genres": [{"description": "冒险"}, {"description": "独立"}],
            "developers": ["Studio A"],
            "publishers": ["Pub B"],
            "release_date": {"date": "2026-10-01"},
            "review_all": {"text": "好评如潮", "percent": 96, "total": 5200},
            "review_schinese": {"text": "特别好评", "percent": 91, "total": 1300},
        }
        for style in ("classic", "glass"):
            rich = render_owned_game_image(
                "玩家A",
                "星海旅人",
                card_data=card_data,
                owned_count=188,
                added_at=1760000000,
                version=TEST_VERSION,
                style=style,
            )
            self.assertEqual(820, rich.width)
            self.assertGreaterEqual(rich.height, 280)

            items = [{"appid": str(570 + i), "name": "超长入库游戏名称单行截断测试" * 4} for i in range(4)]
            batch = render_owned_games_batch_image(
                "玩家A",
                items,
                page=1,
                pages=2,
                owned_count=188,
                added_count=12,
                added_at=1760000000,
                version=TEST_VERSION,
                style=style,
            )
            self.assertEqual(BATCH_WIDTH, batch.width)

        # 验证 glass 模式下合并图高度同样仅由行数决定，长短名高度一致
        b_short = render_owned_games_batch_image("玩家", [{"appid": "1", "name": "短名"}], style="glass")
        b_long = render_owned_games_batch_image("玩家", [{"appid": "1", "name": "超长名称" * 20}], style="glass")
        self.assertEqual(b_short.size, b_long.size)

    async def test_steam_list_three_modes(self):
        users = [
            {"sid": "1", "name": "玩家1", "status": "playing", "game": "CS2", "play_str": "2.4小时", "avatar_url": ""},
            {"sid": "2", "name": "玩家2", "status": "online", "game": "", "play_str": "", "avatar_url": ""},
            {"sid": "3", "name": "玩家3", "status": "offline", "game": "", "play_str": "上次在线 3.5 小时前", "avatar_url": ""},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            # The legacy positional boolean still selects the two classic modes.
            old_args = (tmp, users, None, None, None, None, None, None, None)
            classic_card = await render_steam_list_image(*old_args, False, style="classic")
            classic_steam = await render_steam_list_image(*old_args, True, style="classic")
            glass_list = await render_steam_list_image(tmp, users, style="glass", version=TEST_VERSION)

            alllist_users = [dict(u, group_id="10001", poll_str="下次轮询3分钟后") for u in users]
            glass_alllist = await render_steam_list_image(tmp, alllist_users, style="glass", version=TEST_VERSION)

            # 多用户 4 分组（游戏中 + 在线 + 离线 + 异常）长副标题不应侵入右上「在线 X / Y」胶囊区域
            crowded_users = (
                [{"sid": f"g{i}", "name": f"玩家G{i}", "status": "playing", "game": "CS2", "play_str": "2.4小时", "avatar_url": ""} for i in range(4)]
                + [{"sid": f"o{i}", "name": f"玩家O{i}", "status": "online", "game": "", "play_str": "", "avatar_url": ""} for i in range(5)]
                + [{"sid": f"f{i}", "name": f"玩家F{i}", "status": "offline", "game": "", "play_str": "上次在线 3.5 小时前", "avatar_url": ""} for i in range(3)]
                + [{"sid": "e0", "name": "异常玩家", "status": "error", "game": "", "play_str": "获取失败", "avatar_url": ""}]
            )
            short_sub_png = await render_steam_list_image(
                tmp, crowded_users, parent_sub="监控中", style="glass"
            )
            long_sub_png = await render_steam_list_image(
                tmp,
                crowded_users,
                parent_sub="监控中 · 游戏中 4 人 · 在线 5 人 · 离线 3 人 · 异常 1 人",
                style="glass",
            )

        with Image.open(io.BytesIO(classic_card)) as classic, Image.open(io.BytesIO(classic_steam)) as steam:
            self.assertEqual((600, 400), (classic.width, steam.width))
        # 右上胶囊所在矩形 (x: 390..508, y: 33..60) 在短/长副标题下像素应完全一致（零碰撞）
        pill_box = (390, 33, 508, 60)
        with Image.open(io.BytesIO(short_sub_png)) as short, Image.open(io.BytesIO(long_sub_png)) as long:
            pill_short = short.convert("RGB").crop(pill_box)
            pill_long = long.convert("RGB").crop(pill_box)
            self.assertIsNone(ImageChops.difference(pill_short, pill_long).getbbox())
        with Image.open(io.BytesIO(glass_list)) as glass, Image.open(io.BytesIO(glass_alllist)) as all_groups:
            self.assertEqual(540, glass.width)
            self.assertGreater(all_groups.height, glass.height)

    async def test_rank_glass_empty_and_25_players_bounded(self):
        empty_png = await render_rank_image("", [], "今日", style="glass", version=TEST_VERSION)
        self.assertTrue(empty_png.startswith(b"\x89PNG"))

        rank_data = []
        for i in range(25):
            games = [{"name": f"Game{j}", "minutes": 100 - j} for j in range(30)]
            rank_data.append({
                "sid": f"s{i}",
                "name": f"Player{i}",
                "total_minutes": sum(g["minutes"] for g in games),
                "avatar_url": None,
                "games": games,
            })
        glass_png = await render_rank_image("", rank_data, "最近30天", style="glass", version=TEST_VERSION)
        self.assertTrue(glass_png.startswith(b"\x89PNG"))
        with Image.open(io.BytesIO(glass_png)) as img:
            self.assertEqual(680, img.width)
            self.assertLessEqual(img.height, 11200)
            self.assertLessEqual(img.width * img.height, 8_000_000)

    async def test_game_detail_and_blacklist_dual_styles(self):
        game_payload = {
            "name": "艾尔登法环",
            "english_name": "ELDEN RING",
            "short_description": "走向辽阔的场景与地下迷宫探索未知，挑战困难重重的险境。",
            "genres": [{"description": "动作"}, {"description": "角色扮演"}],
            "developers": ["FromSoftware, Inc."],
            "publishers": ["Bandai Namco"],
            "release_date": {"date": "2022 年 2 月 25 日"},
            "review_all": {"text": "特别好评", "percent": 93, "total": 680000},
            "review_schinese": {"text": "多半好评", "percent": 79, "total": 210000},
        }
        current_price = {
            "value": 178.8,
            "regular": 298.0,
            "currency": "CNY",
            "cut": 40,
            "source": "itad_steam",
            "is_fallback": True,
            "requested_region": "CN",
            "actual_region": "HK",
        }
        history_low = {"value": 149.0, "currency": "CNY", "cut": 50, "source": "itad_steam_store_low"}
        regions = {
            "CN": {"current_price": 178.8, "current_regular": 298.0, "currency": "CNY", "cut": 40},
            "JP": {"current_price": 215.0, "current_regular": 358.0, "currency": "CNY", "cut": 40},
        }
        with patch("src.presentation.renderers.game_detail._download_image", new=AsyncMock(return_value=None)):
            classic_detail = await render_game_detail_image(
                game_payload,
                itad_summary={"currency": "CNY", "cdk_shop": "Fanatical", "cdk_amount": 155.0, "cdk_cut": 48},
                region_prices=regions,
                current_price=current_price,
                history_low=history_low,
                style="classic",
            )
            glass_detail = await render_game_detail_image(
                game_payload,
                itad_summary={"currency": "CNY", "cdk_shop": "Fanatical", "cdk_amount": 155.0, "cdk_cut": 48},
                region_prices=regions,
                current_price=current_price,
                history_low=history_low,
                style="glass",
                version=TEST_VERSION,
            )
        self.assertEqual(820, Image.open(io.BytesIO(classic_detail)).width)
        self.assertEqual(820, Image.open(io.BytesIO(glass_detail)).width)

        entries = [
            ("730", {"game_name": "Counter-Strike 2", "added_at": 1760000000, "reason": "manual"}),
            ("431960", {"game_name": "Wallpaper Engine", "added_at": 0, "reason": "no_stats"}),
        ]
        bl_classic = render_achievement_blacklist_image(entries, style="classic")
        bl_glass = render_achievement_blacklist_image(entries, style="glass", version=TEST_VERSION)
        self.assertTrue(bl_classic.startswith(b"\x89PNG"))
        self.assertTrue(bl_glass.startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main()
