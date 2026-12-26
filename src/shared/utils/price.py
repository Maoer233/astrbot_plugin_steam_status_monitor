# 价格折算工具：将 ITAD/Steam 返回的各地区货币统一折算为目标主货币（默认 CNY，可在配置 price_currency 修改）。
# 汇率表为 open.er-api.com 与 frankfurter.app 双源交叉核验值（差异 <0.4%，UTC 2026-09-10 更新）；
# 可直接修改 RATES 维护。金额按“外币 → CNY → 目标币种”两步折算。
import re
from math import isfinite

RATES = {
    "CNY": 1.0,     # 人民币
    "USD": 6.7254,  # 美元
    "EUR": 7.8167,  # 欧元
    "JPY": 0.0438,  # 日元
    "KRW": 0.005,   # 韩元
    "RUB": 0.078,   # 俄罗斯卢布
    "UAH": 0.1506,  # 乌克兰格里夫纳
    "TRY": 0.1392,  # 土耳其里拉
    "GBP": 9.1017,  # 英镑
    "PLN": 1.8211,  # 波兰兹罗提
    "BRL": 1.3186,  # 巴西雷亚尔
    "INR": 0.0708,  # 印度卢比
    "HKD": 0.8576,  # 港元
    "TWD": 0.2142,  # 新台币（按 USD 交叉估算）
}

# 主货币 → ITAD/Steam 查询区映射（主货币决定查询哪个国家/地区的商店价）
CURRENCY_REGION = {
    "CNY": "CN",
    "JPY": "JP",
    "USD": "US",
    "EUR": "DE",
    "GBP": "GB",
    "KRW": "KR",
    "RUB": "RU",
    "UAH": "UA",
    "TRY": "TR",
    "PLN": "PL",
    "BRL": "BR",
    "INR": "IN",
    "HKD": "HK",
    "TWD": "TW",
}

# 国区锁区时的商店回退顺序：港、台、日、美。
STORE_REGION_FALLBACKS = ("HK", "TW", "JP", "US")


def store_region_candidates(preferred="CN"):
    """主区优先，其后追加未锁区回退，去重且保持顺序。"""
    preferred = str(preferred or "CN").strip().upper() or "CN"
    ordered = []
    for code in (preferred, *STORE_REGION_FALLBACKS):
        if code and code not in ordered:
            ordered.append(code)
    return ordered


def is_store_region_locked(preferred, actual_region=None, region_prices=None):
    """主区无商店价、且实际命中了其它区时，视为锁区。"""
    preferred = str(preferred or "").strip().upper()
    if not preferred:
        return False
    actual = str(actual_region or "").strip().upper()
    available = {str(code).upper() for code in (region_prices or {})}
    if preferred in available:
        return False
    if actual and actual != preferred:
        return True
    return bool(available - {preferred})


def extract_price_query(raw_msg: str, prefix: str) -> str:
    """从完整消息中剥掉 /steam price（或 px）前缀，保留含空格的游戏名。"""
    return re.sub(
        rf"^[/.。／]*\s*(?:steam\s+)?{re.escape(prefix)}\s*",
        "",
        str(raw_msg or "").strip(),
        count=1,
        flags=re.IGNORECASE,
    ).strip()


def extract_steam_appid(text):
    """从 Steam 商店链接提取 appid（如 https://store.steampowered.com/app/412020/_/ → 412020）；非链接返回 None。"""
    match = re.search(r"(?:store\.)?steampowered\.com/app/(\d+)", str(text or ""))
    return match.group(1) if match else None


def normalize_price_currency(value):
    code = str(value or "").strip().upper()
    return code if re.fullmatch(r"[A-Z]{3}", code) else ""


def price_amount(value):
    """解析可信的非负金额；缺失与明确的零元分开。"""
    if isinstance(value, bool):
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return amount if isfinite(amount) and amount >= 0 else None


def steam_store_price_fields(price_overview):
    """Steam appdetails 的价格以最小单位返回；不为缺失字段补零。"""
    price = price_overview if isinstance(price_overview, dict) else {}
    currency = normalize_price_currency(price.get("currency"))
    final = price_amount(price.get("final")) if currency else None
    initial = price_amount(price.get("initial")) if currency else None
    return {
        "currency": currency,
        "current_price": final / 100 if final is not None else None,
        "current_regular": initial / 100 if initial is not None else None,
        "cut": price.get("discount_percent") or 0,
    }


def _converted_amount(price, source, target, table):
    amount = price_amount(price)
    if amount is None or not source or not target:
        return None
    if source == target:
        return amount
    source_rate = price_amount(table.get(source))
    target_rate = price_amount(table.get(target))
    if not source_rate or not target_rate:
        return None
    result = amount * source_rate / target_rate
    return round(result, 2) if isfinite(result) else None


def convert(price, from_currency, to_currency, rates=None):
    """折算金额；币种或金额无法折算时原样返回。"""
    source = normalize_price_currency(from_currency)
    target = normalize_price_currency(to_currency)
    if source == target:
        return price
    converted = _converted_amount(price, source, target, RATES if rates is None else rates)
    return price if converted is None else converted


def summary_to_currency(summary, target="CNY", rates=None):
    """从原币种摘要换汇，现价及原价作为一组转换，始终返回副本。"""
    raw = summary or {}
    out = dict(raw)
    target = normalize_price_currency(target or "CNY")
    table = RATES if rates is None else rates
    groups = (
        ("currency", ("current_price", "current_regular")),
        ("steam_low_currency", ("steam_low",)),
        ("history_low_currency", ("history_low",)),
        ("lowest_currency", ("lowest",)),
        ("cdk_currency", ("cdk_amount",)),
    )
    for currency_field, fields in groups:
        source = normalize_price_currency(raw.get(currency_field))
        if not source and currency_field == "lowest_currency":
            # lowest 是历史最低的旧字段，旧摘要可能只带 history_low_currency。
            source = normalize_price_currency(raw.get("history_low_currency"))
        amounts = {field: price_amount(raw[field]) for field in fields if field in raw}
        if not amounts:
            continue
        out.update(amounts)
        if source or currency_field in raw:
            out[currency_field] = source
        known = {field: amount for field, amount in amounts.items() if amount is not None}
        if not known or not source or not target or source == target:
            continue
        converted = {
            field: _converted_amount(amount, source, target, table) for field, amount in known.items()
        }
        if all(amount is not None for amount in converted.values()):
            out.update(converted)
            out[currency_field] = target
    return out
