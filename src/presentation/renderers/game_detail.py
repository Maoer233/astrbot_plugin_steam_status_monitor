"""Steam 游戏详情卡片渲染。"""

import io
import os
import re
from html import unescape
from itertools import islice

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps

from ...shared.fonts import load_truetype
from ...shared.network import httpx_client_kwargs
from ...shared.render_images import contain_size, decode_image, require_target_size
from ...shared.render_worker import RenderBusyError, run_render
from ...shared.utils.price import normalize_price_currency, price_amount, steam_store_price_fields
from .glass_theme import (
    STYLE_GLASS,
    TEXT_BODY,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SUBTLE,
    draw_alpha_line,
    draw_glass_panel,
    draw_glass_pill,
    draw_text_soft_shadow,
    draw_version_watermark,
    extract_accent_color,
    fit_single_line,
    load_glass_font,
    normalize_render_style,
    paste_rounded_image,
    prepare_blurred_backdrop,
    render_aurora_canvas,
    text_width,
    truncate_line,
    wrap_lines,
)


CARD_WIDTH = 820
CARD_HEIGHT = 560
PADDING = 22


STEAM_PAGE = (27, 40, 56)
STEAM_CARD = (22, 32, 45)
STEAM_BORDER = (42, 71, 94)
STEAM_BLUE = (102, 192, 244)
STEAM_BLUE_SOFT = (172, 219, 245)
STEAM_TEXT = (199, 213, 224)
STEAM_WHITE = (255, 255, 255)
STEAM_MUTED = (143, 152, 160)
STEAM_STRIKE = (115, 136, 149)
STEAM_GREEN = (164, 208, 7)
STEAM_GREEN_BG = (76, 107, 34)
STEAM_GREEN_TOP = (92, 126, 16)

# 货币符号（ITAD currency 代码 → 符号）
CURRENCY_SYMBOL = {
    "CNY": "¥", "USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥",
    "KRW": "₩", "RUB": "₽", "UAH": "₴", "TRY": "₺", "PLN": "zł",
    "BRL": "R$", "INR": "₹", "HKD": "HK$",
    "TWD": "NT$", "SGD": "S$",
}

# 地区代码 → 显示名。未列出的地区直接显示其国家代码。纯文字绘制，避免字体缺字形成豆腐块。
COUNTRY_LABEL = {
    "CN": "国区",
    "RU": "俄区",
    "UA": "乌区",
    "US": "美区",
    "JP": "日区",
    "KR": "韩区",
    "TR": "土区",
    "GB": "英区",
    "DE": "德区",
    "PL": "波区",
    "HK": "港区",
    "TW": "台区",
    "MO": "澳区",
    "SG": "新区",
}


def _font(path, size):
    extra = (path,) if path else ()
    return load_truetype("NotoSansHans-Regular.otf", size, fallbacks=extra)


def _fit_font(draw, value, path, max_size, min_size, max_width):
    """在指定宽度内为标题选择合适字号。"""
    value = str(value or "")
    for size in range(max_size, min_size - 1, -1):
        font = _font(path, size)
        if text_width(draw, value, font) <= max_width:
            return font
    return _font(path, min_size)


def _plain_text(value):
    value = str(value or "")[:4096]
    value = re.sub(r"<img[^>]*>", "", value or "", flags=re.I)
    value = re.sub(r"<script[^>]*>.*?</script>", "", value or "", flags=re.I | re.S)
    value = re.sub(r"<br\s*/?>", "\n", value or "", flags=re.I)
    value = re.sub(r"<[^>]+>", "", value or "")
    return re.sub(r"\s+", " ", unescape(value)).strip()


def _wrap(draw, value, font, max_width, max_lines=None):
    return wrap_lines(draw, value or "暂无简介", font, max_width, max_lines=max_lines)


def _classic_cover_height(cover, width):
    if cover is not None:
        natural = round(width * cover.height / cover.width)
        if 80 <= natural <= 360:
            return natural
    return 220


def _currency_symbol(currency):
    return CURRENCY_SYMBOL.get((currency or "").upper(), "")


def _country_display(code):
    code = (code or "").upper()
    return COUNTRY_LABEL.get(code, code)


def _value_text(value, currency):
    value = price_amount(value)
    currency = normalize_price_currency(currency)
    if value is None or not currency:
        return "暂无"
    amount = f"{value:.2f}".rstrip("0").rstrip(".")
    # 人民币与日元共用 ¥；日元保留币种代码以免混币时误读。
    symbol = _currency_symbol(currency) if currency != "JPY" else ""
    return f"{symbol}{amount}" if symbol else f"{amount} {currency}"


def _discount_text(cut):
    value = price_amount(cut)
    return f"-{int(value)}%" if value is not None and 1 <= value <= 100 else ""


def _regular_text(current, regular, currency, discount):
    current, regular = price_amount(current), price_amount(regular)
    if discount and current is not None and regular is not None and regular > current:
        return _value_text(regular, currency)
    return ""


def _price_summary_rows(summary, history):
    """每行只按自身来源与币种展示；全店最低不是 Steam 史低。"""
    if history.get("source") == "itad_steam_store_low":
        steam_low, steam_currency, steam_cut = history.get("value"), history.get("currency"), history.get("cut")
    else:
        steam_low = summary.get("steam_low")
        steam_currency = summary.get("steam_low_currency")
        steam_cut = summary.get("steam_low_cut")
    steam_text = _value_text(steam_low, steam_currency)

    if summary.get("history_low") is not None:
        all_low = summary.get("history_low")
        all_currency = summary.get("history_low_currency")
    elif summary.get("lowest") is not None:
        all_low = summary.get("lowest")
        all_currency = summary.get("lowest_currency") or summary.get("history_low_currency")
    elif history.get("source") == "itad_history":
        # 兼容曾经单独传入全店史低 DTO 的调用。
        all_low, all_currency = history.get("value"), history.get("currency")
    else:
        all_low, all_currency = None, None

    cdk_shop = str(summary.get("cdk_shop") or "").strip()
    cdk_text = _value_text(summary.get("cdk_amount"), summary.get("cdk_currency")) if cdk_shop else "暂无"
    all_text = _value_text(all_low, all_currency)
    return (
        ("Steam 史低", steam_text, _discount_text(steam_cut) if steam_text != "暂无" else "", ""),
        ("第三方报价", cdk_text, _discount_text(summary.get("cdk_cut")) if cdk_text != "暂无" else "",
         f"({cdk_shop})" if cdk_text != "暂无" else ""),
        ("全店史低", all_text, "", "(ITAD)" if all_text != "暂无" else ""),
    )


def _price_fallback_note(current_price):
    if not current_price.get("is_fallback"):
        return ""
    actual = _country_display(current_price.get("actual_region"))
    requested = _country_display(current_price.get("requested_region"))
    if actual and requested:
        return f"{requested}不可购买，价格来自{actual}回退"
    return f"价格来自{actual}回退" if actual else "价格来自回退区"


def _region_difference_note(rows):
    if len(rows) < 2:
        return ""
    currencies = {row["currency"] for row in rows}
    if len(currencies) != 1 or "" in currencies:
        return ""
    cheapest = min(row["price"] for row in rows)
    expensive = max(rows, key=lambda row: row["price"])
    diff = round(expensive["price"] - cheapest, 2)
    if diff <= 0:
        return ""
    note = f"{expensive['label']}更贵，多花{_value_text(diff, expensive['currency'])}"
    return f"{note} (+{diff / cheapest * 100:.2f}%)" if cheapest > 0 else note


def _discount_tag(draw, x, y, text, font, small=False):
    if not text:
        return 0
    width = max(38 if small else 46, draw.textbbox((0, 0), text, font=font)[2] + 14)
    height = 24 if small else 30
    draw.rounded_rectangle(
        (x, y, x + width, y + height),
        radius=3,
        fill=STEAM_GREEN_BG,
        outline=STEAM_GREEN_TOP,
    )
    draw.text((x + width / 2, y + height / 2), text, font=font, fill=(210, 243, 76), anchor="mm")
    return width


async def _download_image(url, proxy=None):
    if not url:
        return None
    try:
        async with httpx.AsyncClient(timeout=15, **httpx_client_kwargs(proxy)) as client:
            response = await client.get(url)
            response.raise_for_status()
        return await run_render(decode_image, response.content, "RGB")
    except RenderBusyError:
        raise
    except Exception:
        return None


async def render_game_detail_image(
    game, font_path=None, proxy=None, itad_summary=None, region_prices=None,
    current_price=None, history_low=None, style="classic", version=None,
):
    """Fetch artwork asynchronously; render and encode in the bounded worker."""
    header, alternate = game.get("header_image"), game.get("image")
    cover = await _download_image(header or alternate, proxy)
    if cover is None and header and alternate and alternate != header:
        cover = await _download_image(alternate, proxy)
    return await run_render(_render_game_detail, game, cover, font_path, itad_summary,
                            region_prices, current_price, history_low, style, version)


def _render_game_detail(game, cover, font_path, itad_summary, region_prices, current_price, history_low, style, version):
    cover = decode_image(cover, "RGB")
    title_font = _font(font_path, 25)
    english_font = _font(font_path, 15)
    body_font = _font(font_path, 16)
    small_font = _font(font_path, 14)
    price_font = _font(font_path, 34)
    tag_font = _font(font_path, 13)
    mini_font = _font(font_path, 10)

    current_price = current_price or {}
    source = current_price.get("source")
    if source in {"steam_store", "itad_steam"}:
        value = current_price.get("value")
        regular = current_price.get("regular")
        currency = current_price.get("currency")
        cut = current_price.get("cut")
    elif not source:
        price = steam_store_price_fields(game.get("price_overview"))
        value, regular = price["current_price"], price["current_regular"]
        currency, cut = price["currency"], price["cut"]
    else:
        value = regular = currency = cut = None

    fallback_note = ""
    current_text, discount_text, regular_text = "暂无", "", ""
    if game.get("is_free") is True:
        current_text = "免费"
    else:
        current_text = _value_text(value, currency)
        if current_text != "暂无":
            discount_text = _discount_text(cut)
            regular_text = _regular_text(value, regular, currency, discount_text)
            fallback_note = _price_fallback_note(current_price)
    price_rows = _price_summary_rows(itad_summary or {}, history_low or {})

    title = game.get("name") or "未知游戏"
    english_title = game.get("english_name") or game.get("original_name") or ""
    release_date = (game.get("release_date") or {}).get("date") or "未知"
    genres = [x.get("description", "") for x in game.get("genres", []) if x.get("description")]
    categories = [x.get("description", "") for x in game.get("categories", []) if x.get("description")]
    tags = list(dict.fromkeys(genres + categories))[:8]
    developers = "、".join(str(value)[:128] for value in islice(game.get("developers") or (), 12)) or "未知"
    publishers = "、".join(str(value)[:128] for value in islice(game.get("publishers") or (), 12)) or "未知"
    description = _plain_text(game.get("short_description") or game.get("about_the_game"))

    left_x, right_x = PADDING, 344
    left_width, right_width = 300, 454
    cover_top = 22
    cover_height = _classic_cover_height(cover, right_width)
    measure_draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    description_lines = _wrap(measure_draw, description, body_font, right_width, max_lines=7)
    tags = [truncate_line(measure_draw, tag, tag_font, right_width - 20) for tag in tags]
    tag_rows = []
    tag_x = 0
    for tag in tags:
        tag_width = measure_draw.textbbox((0, 0), tag, font=tag_font)[2] + 18
        if tag_x and tag_x + tag_width > right_width:
            tag_rows.append(tag_x)
            tag_x = 0
        tag_x += tag_width + 6
    if tags:
        tag_rows.append(tag_x)
    tag_height = len(tag_rows) * 28

    section_gap = 8
    region_rows = []
    for code, region_summary in islice((region_prices or {}).items(), 24):
        region_summary = region_summary or {}
        region_price = price_amount(region_summary.get("current_price"))
        region_currency = normalize_price_currency(region_summary.get("currency"))
        if region_price is None or not region_currency:
            continue
        label = _country_display(code)
        if region_summary.get("is_fallback"):
            label = f"{label}回退"
        discount = _discount_text(region_summary.get("cut"))
        region_rows.append({
            "label": label,
            "price": region_price,
            "currency": region_currency,
            "discount_text": discount,
            "regular_text": _regular_text(region_price, region_summary.get("current_regular"), region_currency, discount),
        })
    region_note = _region_difference_note(region_rows)
    region_height = max(86, 26 + len(region_rows) * 36 + (26 if region_note else 16))
    section_heights = (150, 172, region_height)

    right_content_bottom = cover_top + cover_height + 20 + len(description_lines) * 24 + 8 + tag_height + 40 + 46
    left_content_bottom = PADDING + sum(section_heights) + 2 * section_gap
    card_height = max(left_content_bottom + PADDING, right_content_bottom + PADDING)

    if normalize_render_style(style, default="classic") == STYLE_GLASS:
        return _render_game_detail_glass(
            game=game,
            font_path=font_path,
            cover=cover,
            title=title,
            english_title=english_title,
            release_date=release_date,
            tags=tags,
            developers=developers,
            publishers=publishers,
            description=description,
            current_text=current_text,
            discount_text=discount_text,
            regular_text=regular_text,
            fallback_note=fallback_note,
            price_rows=price_rows,
            region_rows=region_rows,
            region_note=region_note,
            version=version,
        )

    image = Image.new("RGB", require_target_size((CARD_WIDTH, card_height)), STEAM_PAGE)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, CARD_WIDTH - 1, card_height - 1), radius=10, fill=STEAM_CARD, outline=STEAM_BORDER, width=2)
    section_top = [
        PADDING,
        PADDING + section_heights[0] + section_gap,
        PADDING + section_heights[0] + section_gap + section_heights[1] + section_gap,
    ]
    for top in section_top[1:]:
        separator_y = top - section_gap // 2
        draw.line((left_x, separator_y, left_x + left_width, separator_y), fill=STEAM_BORDER, width=1)
    draw.rounded_rectangle(
        (left_x, section_top[2], left_x + left_width, section_top[2] + section_heights[2]),
        radius=8,
        fill=(28, 45, 61),
        outline=STEAM_BORDER,
    )

    title_font = _fit_font(draw, title, font_path, 25, 12, left_width - 24)
    title = truncate_line(draw, title, title_font, left_width - 24)
    title_y = section_top[0] + 12
    draw.text((left_x + 12, title_y), title, font=title_font, fill=STEAM_WHITE)
    if english_title and english_title != title:
        title_width = draw.textbbox((0, 0), title, font=title_font)[2]
        remaining_width = max(0, left_width - 24 - title_width - 10)
        english_font = _fit_font(draw, english_title, font_path, 15, 10, remaining_width)
        draw.text((left_x + 12 + title_width + 10, title_y + 7), truncate_line(draw, english_title, english_font, remaining_width), font=english_font, fill=STEAM_MUTED)
    review_all = game.get("review_all") or {}
    review_zh = game.get("review_schinese") or {}

    # 评分等级 → 颜色（好评绿 / 褒贬不一黄 / 差评红）
    def _review_color(text):
        if text == "好评如潮":
            return (129, 173, 81)
        if text in ("特别好评", "多半好评"):
            return (130, 200, 90)
        if text == "好评":
            return (150, 205, 95)
        if text == "褒贬不一":
            return (222, 180, 60)
        if text in ("多半差评", "特别差评"):
            return (225, 120, 70)
        if text in ("差评", "差评如潮"):
            return (225, 80, 80)
        return STEAM_BLUE

    def _draw_review_row(y, label, r):
        r = r or {}
        text = r.get("text") or "暂无评价"
        total = r.get("total")
        pct = r.get("percent")
        data = []
        if pct is not None:
            data.append(f"{pct}%")
        if total is not None and total > 0:
            data.append(f"({total:,})")
        # 列1：类别（灰色小字）  列2：评分等级（着色）  列3：百分比/数量（灰色小字）
        draw.text((left_x + 12, y), label, font=small_font, fill=STEAM_MUTED)
        draw.text((left_x + 104, y), text, font=body_font, fill=_review_color(text))
        if data:
            draw.text((left_x + 200, y), " ".join(data), font=small_font, fill=STEAM_MUTED)

    # 行1：全部评测
    _draw_review_row(section_top[0] + 70, "全部评测", review_all)
    # 行2：中文评测
    _draw_review_row(section_top[0] + 92, "中文评测", review_zh)
    # 发行日期（下移到两行评价之下）
    draw.text((left_x + 12, section_top[0] + 128), "发行日期", font=small_font, fill=STEAM_MUTED)
    draw.text((left_x + 80, section_top[0] + 128), truncate_line(draw, release_date, small_font, left_width - 92), font=small_font, fill=STEAM_TEXT)

    price_top = section_top[1]
    draw.text((left_x + 12, price_top + 8), "Steam 现价", font=small_font, fill=STEAM_MUTED)
    price_y = price_top + 27
    draw.text((left_x + 12, price_y), current_text, font=price_font, fill=STEAM_WHITE)
    if fallback_note:
        draw.text((left_x + 12, price_top + 68), fallback_note, font=mini_font, fill=(255, 178, 44))
    cursor = left_x + 12 + text_width(draw, current_text, price_font) + 10
    cursor += _discount_tag(draw, cursor, price_y + 8, discount_text, tag_font)
    if regular_text:
        draw.text((cursor + 10, price_y + 14), regular_text, font=small_font, fill=STEAM_STRIKE)
        regular_width = text_width(draw, regular_text, small_font)
        draw.line((cursor + 10, price_y + 22, cursor + 10 + regular_width, price_y + 22), fill=STEAM_STRIKE)

    for index, (label, value_text, discount, source_note) in enumerate(price_rows):
        y = price_top + (90 if fallback_note else 76) + index * 25
        draw.text((left_x + 12, y), label, font=small_font, fill=STEAM_MUTED)
        value_x = left_x + 96
        draw.text((value_x, y), value_text, font=small_font, fill=STEAM_TEXT)
        x = value_x + text_width(draw, value_text, small_font) + 8
        x += _discount_tag(draw, x, y - 3, discount, mini_font, small=True)
        if source_note:
            source_note = truncate_line(draw, source_note, mini_font, left_x + left_width - x - 14)
            draw.text((x + 4, y + 2), source_note, font=mini_font, fill=STEAM_MUTED)

    for index, row in enumerate(region_rows):
        row_y = section_top[2] + 22 + index * 36
        x = left_x + 12
        label_text = row["label"]
        draw.text((x, row_y), label_text, font=tag_font, fill=STEAM_BLUE_SOFT)
        x += draw.textbbox((0, 0), label_text, font=tag_font)[2] + 12
        price_text = _value_text(row["price"], row["currency"])
        draw.text((x, row_y), price_text, font=small_font, fill=STEAM_WHITE)
        x += draw.textbbox((0, 0), price_text, font=small_font)[2] + 10
        if row["discount_text"]:
            x += _discount_tag(draw, x, row_y - 4, row["discount_text"], tag_font, small=True)
            x += 8
        if row["regular_text"]:
            regular_text = row["regular_text"]
            draw.text((x, row_y + 1), regular_text, font=small_font, fill=STEAM_STRIKE)
            regular_width = text_width(draw, regular_text, small_font)
            draw.line((x, row_y + 11, x + regular_width, row_y + 11), fill=STEAM_STRIKE)

    if region_note:
        note_y = section_top[2] + region_height - 24
        draw.text((left_x + 12, note_y), region_note, font=small_font, fill=(255, 178, 44))

    cover_box = (right_width, cover_height)
    cover_left = right_x
    if cover:
        cover = cover.resize(contain_size(cover.size, cover_box), Image.Resampling.LANCZOS)
        cover_x = cover_left + (right_width - cover.width) // 2
        cover_y = cover_top + (cover_height - cover.height) // 2
        draw.rectangle(
            (cover_left, cover_top, cover_left + right_width, cover_top + cover_height),
            fill=(31, 48, 65),
        )
        image.paste(cover, (cover_x, cover_y))
        draw.rectangle(
            (cover_left, cover_top, cover_left + right_width - 1, cover_top + cover_height - 1),
            outline=STEAM_BORDER,
        )
    else:
        draw.rectangle(
            (cover_left, cover_top, cover_left + right_width, cover_top + cover_height),
            fill=(31, 48, 65),
            outline=STEAM_BORDER,
        )
        draw.text((right_x + right_width / 2, cover_top + cover_height / 2), "STEAM", font=title_font, fill=STEAM_BLUE_SOFT, anchor="mm")

    y = cover_top + cover_height + 20
    for line in description_lines:
        draw.text((right_x, y), line, font=body_font, fill=STEAM_TEXT)
        y += 24
    y += 8
    tag_x = right_x
    for tag in tags:
        tag_width = draw.textbbox((0, 0), tag, font=tag_font)[2] + 18
        if tag_x + tag_width > right_x + right_width:
            tag_x, y = right_x, y + 28
        draw.rounded_rectangle((tag_x, y, tag_x + tag_width, y + 23), radius=3, fill=(31, 54, 72), outline=(55, 91, 116))
        draw.text((tag_x + tag_width / 2, y + 11), tag, font=tag_font, fill=STEAM_BLUE_SOFT, anchor="mm")
        tag_x += tag_width + 6
    y += 40
    draw.text((right_x, y), truncate_line(draw, f"开发商：{developers}", small_font, right_width), font=small_font, fill=STEAM_MUTED)
    y += 23
    draw.text((right_x, y), truncate_line(draw, f"发行商：{publishers}", small_font, right_width), font=small_font, fill=STEAM_MUTED)
    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()


def _review_verdict_color(text):
    if text == "好评如潮":
        return (176, 248, 128)
    if text in ("特别好评", "多半好评", "好评"):
        return (162, 238, 126)
    if text == "褒贬不一":
        return (248, 210, 98)
    if text in ("多半差评", "特别差评"):
        return (250, 152, 98)
    if text in ("差评", "差评如潮"):
        return (252, 114, 114)
    return (142, 214, 255)


def _dedupe_english_title(title: str, english_title: str) -> str:
    en = str(english_title or "").strip()
    if not en:
        return ""
    if en.casefold() in str(title or "").casefold():
        return ""
    return en


def _render_game_detail_glass(
    *,
    game,
    font_path,
    cover,
    title,
    english_title,
    release_date,
    tags,
    developers,
    publishers,
    description,
    current_text,
    discount_text,
    regular_text,
    fallback_note,
    price_rows,
    region_rows,
    region_note,
    version,
):
    body_font = load_glass_font(15, weight="regular", font_path=font_path)
    small_font = load_glass_font(13, weight="regular", font_path=font_path)
    review_font = load_glass_font(14, weight="bold", font_path=font_path)
    price_font = load_glass_font(32, weight="bold", font_path=font_path)
    tag_font = load_glass_font(12, weight="bold", font_path=font_path)
    mini_font = load_glass_font(11, weight="regular", font_path=font_path)

    outer_pad = 16
    lx = outer_pad + 18
    lw = 296
    rx = lx + lw + 22
    rw = CARD_WIDTH - outer_pad - 18 - rx
    top_y = outer_pad + 18

    measure = ImageDraw.Draw(Image.new("RGB", (4, 4)))
    cover_h = max(180, min(240, round(rw * cover.height / max(1, cover.width)))) if cover else 212
    desc_lines = _wrap(measure, description, body_font, rw - 6, max_lines=7)
    english_sub = _dedupe_english_title(title, english_title)

    tag_rows_cnt = 0
    if tags:
        tx = 0
        tag_rows_cnt = 1
        for t in tags:
            tw = text_width(measure, t, tag_font) + 20
            if tx and tx + tw > rw:
                tag_rows_cnt += 1
                tx = 0
            tx += tw + 6

    sec0_h = 152 if english_sub else 142
    sec1_h = 163 if fallback_note else 149
    sec2_h = max(86, 26 + len(region_rows) * 34 + (22 if region_note else 12))
    sec_gap = 12

    left_bottom = top_y + sec0_h + sec1_h + sec2_h + sec_gap * 2
    right_bottom = top_y + cover_h + 16 + len(desc_lines) * 23 + (10 + tag_rows_cnt * 27 if tags else 0) + 56
    panel_bottom = max(left_bottom, right_bottom) + 22
    card_height = panel_bottom + outer_pad + 6

    accent = extract_accent_color(cover, fallback=(56, 158, 218))
    canvas = render_aurora_canvas(
        CARD_WIDTH,
        card_height,
        accent_primary=accent,
        accent_secondary=(48, 152, 144),
        cover_backdrop=cover,
        cover_blur_radius=34,
    )
    blurred_bg = prepare_blurred_backdrop(canvas, blur_radius=20)

    draw_glass_panel(
        canvas,
        (outer_pad, outer_pad, CARD_WIDTH - outer_pad - 1, panel_bottom),
        radius=18,
        tint=(212, 238, 255, 20),
        sheen_top_alpha=34,
        shadow=True,
        preblurred_bg=blurred_bg,
    )

    sec_tops = [
        top_y,
        top_y + sec0_h + sec_gap,
        top_y + sec0_h + sec_gap + sec1_h + sec_gap,
    ]
    for sy, sh in zip(sec_tops, (sec0_h, sec1_h, sec2_h)):
        draw_glass_panel(
            canvas,
            (lx, sy, lx + lw, sy + sh),
            radius=13,
            tint=(255, 255, 255, 16),
            sheen_top_alpha=20,
            border_highlight=(255, 255, 255, 88),
            border_muted=(215, 238, 255, 24),
            border_width=1.0,
            shadow=False,
            preblurred_bg=blurred_bg,
        )

    draw = ImageDraw.Draw(canvas)
    # 区段 0：标题 + 英文名（去重） + 评测 + 发行日期
    fitted_title, t_font = fit_single_line(
        draw, title, lw - 24, sizes=(23, 20, 18, 15), weight="bold", font_path=font_path
    )
    draw.text((lx + 12, sec_tops[0] + 12), fitted_title, font=t_font, fill=TEXT_PRIMARY)
    if english_sub:
        fitted_en, en_font = fit_single_line(
            draw, english_sub, lw - 24, sizes=(13, 11), weight="regular", font_path=font_path
        )
        draw.text((lx + 12, sec_tops[0] + 42), fitted_en, font=en_font, fill=TEXT_SUBTLE)

    rev_base_y = sec_tops[0] + (68 if english_sub else 56)
    review_all = game.get("review_all") or {}
    review_zh = game.get("review_schinese") or {}
    for idx_r, (r_label, r_data) in enumerate((("全部评测", review_all), ("中文评测", review_zh))):
        ry = rev_base_y + idx_r * 24
        verdict = (r_data or {}).get("text") or "暂无评价"
        pct = (r_data or {}).get("percent")
        total = (r_data or {}).get("total")
        extra = []
        if pct is not None:
            extra.append(f"{pct}%")
        if total is not None and total > 0:
            extra.append(f"({total:,})")
        draw.text((lx + 12, ry), r_label, font=small_font, fill=TEXT_SUBTLE)
        draw_text_soft_shadow(
            canvas,
            (lx + 80, ry - 1),
            verdict,
            review_font,
            fill=(*_review_verdict_color(verdict), 255),
            alpha=110,
            blur=1.0,
            dy=1,
        )
        if extra:
            draw.text((lx + 168, ry), " ".join(extra), font=small_font, fill=TEXT_SUBTLE)

    rel_y = rev_base_y + 54
    draw.text((lx + 12, rel_y), "发行日期", font=small_font, fill=TEXT_SUBTLE)
    draw.text((lx + 80, rel_y), str(release_date)[:24], font=small_font, fill=TEXT_BODY)

    # 区段 1：Steam 现价、Steam 史低、第三方报价及全店史低
    price_top = sec_tops[1]
    draw.text((lx + 12, price_top + 8), "Steam 现价", font=small_font, fill=TEXT_SUBTLE)
    py = price_top + 24
    draw.text((lx + 12, py), current_text, font=price_font, fill=TEXT_PRIMARY)
    cur_x = lx + 12 + text_width(draw, current_text, price_font) + 10
    if discount_text:
        pw, _ = draw_glass_pill(
            canvas,
            (cur_x, py + 7),
            discount_text,
            tag_font,
            text_color=(214, 252, 142, 255),
            fill=(52, 112, 42, 145),
            outline=(168, 236, 118, 135),
            pad_x=9,
            pad_y=3,
        )
        cur_x += pw + 8
    if regular_text:
        reg_bbox = draw.textbbox((cur_x, py + 13), regular_text, font=small_font)
        reg_mid_y = (reg_bbox[1] + reg_bbox[3]) // 2
        draw_text_soft_shadow(
            canvas,
            (cur_x, py + 13),
            regular_text,
            small_font,
            fill=TEXT_SUBTLE,
            alpha=100,
            blur=1.0,
            dy=1,
        )
        draw_alpha_line(canvas, (reg_bbox[0], reg_mid_y, reg_bbox[2], reg_mid_y), fill=(204, 218, 234, 195), width=1)

    if fallback_note:
        draw.text((lx + 12, price_top + 62), fallback_note, font=mini_font, fill=(255, 204, 92, 248))

    for index, (label, value_text, discount, source_note) in enumerate(price_rows):
        y = price_top + (79 if fallback_note else 65) + index * 25
        draw.text((lx + 12, y), label, font=small_font, fill=TEXT_SUBTLE)
        value_x = lx + 92
        draw.text((value_x, y), value_text, font=small_font, fill=TEXT_BODY)
        x = value_x + text_width(draw, value_text, small_font) + 8
        if discount:
            pw, _ = draw_glass_pill(
                canvas,
                (x, y - 2),
                discount,
                mini_font,
                text_color=(214, 252, 142, 255),
                fill=(52, 112, 42, 135),
                outline=(168, 236, 118, 115),
                pad_x=7,
                pad_y=2,
            )
            x += pw + 6
        if source_note:
            source_note = truncate_line(draw, source_note, mini_font, lx + lw - x - 12)
            draw.text((x, y + 1), source_note, font=mini_font, fill=TEXT_SUBTLE)

    # 区段 2：各区价格对比
    if not region_rows:
        draw.text(
            (lx + lw / 2, sec_tops[2] + sec2_h / 2),
            "暂无多区价格对比",
            font=small_font,
            fill=TEXT_SUBTLE,
            anchor="mm",
        )
    else:
        for idx_reg, row in enumerate(region_rows):
            ry = sec_tops[2] + 16 + idx_reg * 34
            cx_r = lx + 12
            pw, _ = draw_glass_pill(
                canvas,
                (cx_r, ry - 2),
                row["label"],
                mini_font,
                text_color=(196, 234, 255, 250),
                fill=(18, 46, 70, 138),
                outline=(146, 208, 250, 88),
                pad_x=8,
                pad_y=2,
            )
            cx_r += pw + 10
            p_txt = _value_text(row["price"], row["currency"])
            draw.text((cx_r, ry), p_txt, font=small_font, fill=TEXT_PRIMARY)
            cx_r += text_width(draw, p_txt, small_font) + 8
            if row["discount_text"]:
                pw_c, _ = draw_glass_pill(
                    canvas,
                    (cx_r, ry - 2),
                    row["discount_text"],
                    mini_font,
                    text_color=(214, 252, 142, 255),
                    fill=(52, 112, 42, 135),
                    outline=(168, 236, 118, 115),
                    pad_x=7,
                    pad_y=2,
                )
                cx_r += pw_c + 8
            if row["regular_text"]:
                reg_txt = row["regular_text"]
                reg_bbox = draw.textbbox((cx_r, ry + 1), reg_txt, font=mini_font)
                reg_mid_y = (reg_bbox[1] + reg_bbox[3]) // 2
                draw_text_soft_shadow(
                    canvas,
                    (cx_r, ry + 1),
                    reg_txt,
                    mini_font,
                    fill=TEXT_SUBTLE,
                    alpha=110,
                    blur=1.0,
                    dy=1,
                )
                draw_alpha_line(canvas, (reg_bbox[0], reg_mid_y, reg_bbox[2], reg_mid_y), fill=(204, 218, 234, 195), width=1)

        if region_note:
            draw_text_soft_shadow(
                canvas,
                (lx + 12, sec_tops[2] + sec2_h - 24),
                region_note,
                mini_font,
                fill=(255, 206, 94, 250),
                alpha=115,
                blur=1.0,
                dy=1,
            )

    # 右栏：圆角封面 + 简介 + 毛玻璃标签 + 开发/发行商
    paste_rounded_image(
        canvas,
        cover,
        (rx, top_y, rx + rw, top_y + cover_h),
        radius=12,
        fit_mode="contain",
        placeholder_text="STEAM",
    )
    ry = top_y + cover_h + 16
    for line in desc_lines:
        draw.text((rx, ry), line, font=body_font, fill=TEXT_BODY)
        ry += 23
    if tags:
        ry += 8
        tx = rx
        for t in tags:
            tw = text_width(draw, t, tag_font) + 20
            if tx + tw > rx + rw:
                tx = rx
                ry += 27
            pw, _ = draw_glass_pill(
                canvas,
                (tx, ry),
                t,
                tag_font,
                text_color=(206, 238, 255, 250),
                fill=(18, 44, 68, 132),
                outline=(152, 212, 250, 84),
                pad_x=10,
                pad_y=3,
            )
            tx += pw + 6
        ry += 34
    else:
        ry += 12

    draw_text_soft_shadow(
        canvas,
        (rx, ry),
        f"开发商：{developers[:36]}",
        small_font,
        fill=TEXT_SUBTLE,
        alpha=115,
        blur=1.0,
        dy=1,
    )
    draw_text_soft_shadow(
        canvas,
        (rx, ry + 22),
        f"发行商：{publishers[:36]}",
        small_font,
        fill=TEXT_SUBTLE,
        alpha=115,
        blur=1.0,
        dy=1,
    )

    draw_version_watermark(canvas, version, right_pad=10, bottom_pad=3)
    out = io.BytesIO()
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    return out.getvalue()
