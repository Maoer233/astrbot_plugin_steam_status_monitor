from PIL import ImageFont

from src.presentation.renderers.game_end import (
    AVATAR_SIZE,
    COVER_W,
    IMG_H,
    IMG_W,
    fit_end_card_player_name,
    render_game_end_image,
)


LONG_NAME = "迦勒底冠位御主藤丸立香"
TEXT_X = COVER_W + 24 + AVATAR_SIZE + 20


def test_long_name_keeps_end_suffix_and_stretches_canvas(steam_render_font):
    font = ImageFont.truetype(str(steam_render_font), 28)
    lines, width = fit_end_card_player_name(LONG_NAME, font, TEXT_X)
    assert lines[-1] == "结束游戏"
    assert "".join(lines[:-1]) == LONG_NAME
    assert width > IMG_W


def test_short_name_keeps_default_canvas(steam_render_font):
    font = ImageFont.truetype(str(steam_render_font), 28)
    lines, width = fit_end_card_player_name("Alice", font, TEXT_X)
    assert lines == ["Alice", "结束游戏"]
    assert width == IMG_W


def test_render_long_name_does_not_clip_to_default_width(steam_render_font):
    with render_game_end_image(
        player_name=LONG_NAME,
        avatar_path=None,
        game_name="魔法使之夜",
        cover_path=None,
        end_time_str="2026-09-02 11:26",
        tip_text="风扇都没转热，主人就结束了？",
        duration_h=1 / 60,
        style="classic",
    ) as img:
        assert img.width > IMG_W
        assert img.height == IMG_H
