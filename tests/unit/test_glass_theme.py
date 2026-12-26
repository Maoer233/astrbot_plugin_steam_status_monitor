"""毛玻璃主题底层组件（glass_theme）单元测试。"""
import unittest

from PIL import Image, ImageChops, ImageDraw

from src.presentation.renderers.glass_theme import (
    STYLE_CLASSIC,
    STYLE_GLASS,
    draw_alpha_line,
    draw_glass_border,
    draw_glass_panel,
    draw_glass_pill,
    draw_glass_progress,
    draw_glowing_dot,
    draw_panel_game_id,
    draw_text_soft_shadow,
    draw_version_watermark,
    extract_accent_color,
    fit_single_line,
    load_glass_font,
    normalize_render_style,
    paste_feathered_left_cover,
    paste_glowing_avatar,
    paste_rounded_image,
    prepare_blurred_backdrop,
    render_aurora_canvas,
    resolve_plugin_style,
    should_render_presence_image,
    text_width,
    truncate_line,
    wrap_lines,
)


class GlassThemeConfigTests(unittest.TestCase):
    def test_normalize_and_resolve_style(self):
        self.assertEqual(STYLE_GLASS, normalize_render_style("  GLASS "))
        self.assertEqual(STYLE_CLASSIC, normalize_render_style("Classic"))
        # 默认主题为 classic；非法值回退到默认值。
        self.assertEqual(STYLE_CLASSIC, normalize_render_style("invalid"))
        self.assertEqual(STYLE_CLASSIC, normalize_render_style("invalid", default=STYLE_CLASSIC))

        self.assertEqual(STYLE_CLASSIC, resolve_plugin_style(None))
        self.assertEqual(STYLE_CLASSIC, resolve_plugin_style({"image_render_style": "classic"}))
        self.assertEqual(STYLE_GLASS, resolve_plugin_style(None, override="glass"))
        self.assertEqual(
            STYLE_GLASS,
            resolve_plugin_style({"image_render_style": "classic"}, override="glass"),
        )

    def test_should_render_presence_image_matrix(self):
        # 默认关闭：旧配置缺键时不改变既有上下线通知的纯文本行为
        self.assertFalse(should_render_presence_image({}))
        # 默认主题是 classic，即使打开上下线图片偏好也不会渲染；需要显式 glass。
        self.assertFalse(should_render_presence_image({"enable_presence_image": True}))
        self.assertTrue(
            should_render_presence_image({
                "image_render_style": "glass",
                "notify_send_image": True,
                "enable_presence_image": True,
            })
        )
        self.assertFalse(
            should_render_presence_image({
                "image_render_style": "classic",
                "notify_send_image": True,
                "enable_presence_image": True,
            })
        )
        self.assertFalse(
            should_render_presence_image({
                "image_render_style": "glass",
                "notify_send_image": False,
                "enable_presence_image": True,
            })
        )
        self.assertFalse(
            should_render_presence_image({
                "image_render_style": "glass",
                "notify_send_image": True,
                "enable_presence_image": False,
            })
        )


class GlassThemePrimitivesTests(unittest.TestCase):
    def test_aurora_canvas_and_backdrop_blur(self):
        cover = Image.new("RGB", (64, 64), (180, 90, 40))
        accent = extract_accent_color(cover)
        self.assertEqual(3, len(accent))
        canvas = render_aurora_canvas(512, 192, accent_primary=accent, cover_backdrop=cover)
        self.assertEqual((512, 192), canvas.size)
        self.assertEqual("RGBA", canvas.mode)

        preblurred = prepare_blurred_backdrop(canvas)
        self.assertEqual((512, 192), preblurred.size)

        before = canvas.convert("RGB")
        draw_glass_panel(canvas, (16, 20, 495, 171), radius=16, preblurred_bg=preblurred)
        self.assertIsNotNone(ImageChops.difference(before, canvas.convert("RGB")).getbbox())

    def test_glowing_avatar_keeps_frame_transparency_and_fallbacks(self):
        canvas = render_aurora_canvas(220, 220)
        avatar = Image.new("RGBA", (100, 100), (220, 35, 35, 255))
        frame = Image.new("RGBA", (120, 120), (0, 0, 0, 0))
        ImageDraw.Draw(frame).ellipse((2, 2, 117, 117), outline=(255, 210, 60, 255), width=6)

        paste_glowing_avatar(canvas, avatar, (60, 60), 80, circle=True, avatar_frame=frame)
        center = canvas.convert("RGB").getpixel((100, 100))
        self.assertGreater(center[0], 150)
        self.assertLess(center[1], 80)

        # 缺失头像文件时自动降级默认头像不抛异常
        paste_glowing_avatar(canvas, None, (10, 10), 40, circle=True)

    def test_circular_avatar_is_concentric_without_right_crescent(self):
        canvas = Image.new("RGBA", (180, 180), (15, 30, 50, 255))
        # 构造非正方形且带透明侧边的输入，验证居中满幅与同心底板消除新月空隙
        src = Image.new("RGBA", (140, 100), (235, 60, 60, 255))
        paste_glowing_avatar(
            canvas,
            src,
            (45, 45),
            90,
            circle=True,
            halo_color=(0, 0, 0, 0),
            halo_blur=0,
            rim_color=(240, 250, 255, 230),
        )
        rgb = canvas.convert("RGB")
        # 左右对称内侧点 (45+5=50, 90) 与 (45+90-6=129, 90) 均应为高红头像像素，无背景暗色漏出
        left_inner = rgb.getpixel((50, 90))
        right_inner = rgb.getpixel((129, 90))
        self.assertGreater(left_inner[0], 180)
        self.assertGreater(right_inner[0], 180)
        self.assertAlmostEqual(left_inner[0], right_inner[0], delta=10)

    def test_text_fitting_pill_progress_and_watermark(self):
        canvas = render_aurora_canvas(360, 160)
        draw = ImageDraw.Draw(canvas)
        font = load_glass_font(18, weight="bold")

        short = truncate_line(draw, "浅仓透", font, 200)
        self.assertEqual("浅仓透", short)

        truncated = truncate_line(draw, "一段非常非常长的测试玩家名称字符串" * 4, font, 120)
        self.assertTrue(truncated.endswith("…"))

        fitted, used_font = fit_single_line(draw, "超长名称测试" * 6, 130, sizes=(28, 22, 18))
        self.assertTrue(fitted.endswith("…"))
        self.assertIsNotNone(used_font)

        wrapped = wrap_lines(draw, "第一行内容测试自动折行与最大行数省略号" * 3, font, 140, max_lines=2)
        self.assertEqual(2, len(wrapped))

        pw, ph = draw_glass_pill(canvas, (20, 20), "游戏库 128 款", load_glass_font(13))
        self.assertGreater(pw, 40)
        self.assertGreater(ph, 16)

        draw_glowing_dot(canvas, (30, 80), (142, 220, 255))
        draw_glass_progress(canvas, (20, 110, 200, 120), 0.65)
        paste_rounded_image(canvas, None, (220, 20, 330, 90), radius=8)

        before_wm = canvas.convert("RGB")
        draw_panel_game_id(canvas, (14, 13, 345, 143), "413150")
        draw_version_watermark(canvas, "4.13.3")
        bbox = ImageChops.difference(before_wm, canvas.convert("RGB")).getbbox()
        self.assertIsNotNone(bbox)
        # The fallback typeface can be wider; both badges must remain in the
        # bottom-right third, including the GameId's soft-shadow pixels.
        gid_width = text_width(draw, "GameId:413150", load_glass_font(11, weight="medium"))
        self.assertGreaterEqual(bbox[0], min(canvas.width * 2 // 3, 345 - 16 - gid_width - 6))
        self.assertGreater(bbox[1], 115)
        self.assertLessEqual(bbox[2], canvas.width)
        self.assertLessEqual(bbox[3], canvas.height)

    def test_highlight_soft_knee_alpha_line_and_feathered_left_cover(self):
        # 1. G1 软膝高光压缩：高白背景经过 draw_glass_panel 后应被压制到可读安全亮度，且保持全不透明 A=255
        bright_canvas = Image.new("RGBA", (240, 120), (245, 240, 225, 255))
        draw_glass_panel(bright_canvas, (14, 12, 225, 107), radius=14, border_width=0.0, shadow=False)
        mid_px = bright_canvas.getpixel((160, 60))
        self.assertEqual(255, mid_px[3])
        self.assertLess(mid_px[0], 145)

        # 2. G3 真 Alpha 叠加：半透明线段与柔影文字不应破坏底层 RGBA 画布的 A=255 通道
        draw_alpha_line(bright_canvas, (30, 50, 210, 50), fill=(180, 220, 255, 48), width=1)
        draw_text_soft_shadow(
            bright_canvas,
            (40, 60),
            "测试柔影文字",
            load_glass_font(14, weight="bold"),
            fill=(255, 255, 255, 255),
        )
        self.assertEqual(255, bright_canvas.getpixel((80, 50))[3])

        # 3. B′ 左贴边 + 右缘渐隐封面 + 连续外描边
        cover = Image.new("RGBA", (120, 180), (220, 50, 40, 255))
        paste_feathered_left_cover(bright_canvas, cover, (14, 12, 225, 107), cover_w=88, radius=14, feather_w=20)
        draw_glass_border(bright_canvas, (14, 12, 225, 107), radius=14)
        left_solid = bright_canvas.convert("RGB").getpixel((32, 60))
        feather_edge = bright_canvas.convert("RGB").getpixel((96, 60))
        self.assertGreater(left_solid[0], feather_edge[0] + 35)


if __name__ == "__main__":
    unittest.main()
