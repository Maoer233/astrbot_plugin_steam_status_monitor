"""可选的「旧版超能力词条」下载与旧安装继承（不属于插件发布包）。

审核说明：
- 本模块**不携带任何词条正文**。发布包里的词条资源只有 ``assets/abilities_all_ages.txt``，
  为全年龄健康词条（默认 ``superpower_wordlist="all_ages"`` 的唯一来源）。
- 旧版（≤ v5.0.1）曾在 ``assets/abilities.txt`` 附带含擦边内容的旧词条。v5.0.3 发布包
  **不再包含/不再占用 ``assets/abilities.txt`` 这个路径**，所以老用户升级时旧文件不会被
  覆盖、也不会被删除。
- 启动时若检测到旧安装留下的 ``assets/abilities.txt``（校验为旧版内容的 SHA-256），会把
  它复制到插件数据目录作为本地 legacy 词条，并自动沿用 ``superpower_wordlist="legacy"``
  —— 老用户升级过渡，继续使用原来的词条（原文件保留不动）。新安装没有这个旧文件，
  默认使用全年龄词条。
- 没有旧文件的用户：只有本人在 WebUI 主动点击「下载旧版词条」时，才会向固定的 GitHub
  独立 Release 资源发起一次 HTTPS 请求（见 ``LEGACY_WORDLIST_URL``），校验 SHA-256
  与词条格式后原子写入插件数据目录。启动、升级、默认渲染都不会自动请求它。
"""

import hashlib
import os
import tempfile
from pathlib import Path

import httpx

from ...shared.logging import logger
from ...shared.network import httpx_client_kwargs
from ...shared.paths import OLD_ABILITIES_PATH

LEGACY_WORDLIST_FILENAME = "abilities_legacy.txt"
LEGACY_WORDLIST_TAG = "wordlist-legacy-v1"
LEGACY_WORDLIST_URL = (
    "https://github.com/Maoer233/astrbot_plugin_steam_status_monitor/"
    f"releases/download/{LEGACY_WORDLIST_TAG}/{LEGACY_WORDLIST_FILENAME}"
)
# GitHub 独立 Release 资源使用 LF 规范换行（998 字节）的 SHA-256。
LEGACY_WORDLIST_SHA256 = "1b44db8c6437e41828b2e3f87eb20177c7b1da43c3d1b84c55eefd65304640b9"
# Windows 工作区（git autocrlf）下旧安装的 assets/abilities.txt 为 CRLF（1070 字节）；
# 继承旧安装时同样识别这个哈希，保证旧用户升级可以继续使用。
LEGACY_WORDLIST_SHA256_CRLF = "4d8860a604bde7453fc9bd45c0e4425e9f04bb600ba8d3a73dce8b20b6f851ef"
LEGACY_WORDLIST_MAX_BYTES = 64 * 1024
MAX_LEGACY_WORDS = 200
MAX_LEGACY_WORD_LENGTH = 30
INHERIT_MARKER = ".superpower_wordlist_v503"


class LegacyWordlistError(RuntimeError):
    """下载或校验旧版词条失败时的固定、可公开文案。"""


def legacy_wordlist_path(data_dir):
    """本地 legacy 词条的存放位置（插件数据目录，不在发布包内）。"""
    return os.path.join(str(data_dir), LEGACY_WORDLIST_FILENAME)


def inherit_marker_path(data_dir):
    """老用户继承过渡只执行一次的标记文件（位于插件数据目录）。"""
    return os.path.join(str(data_dir), INHERIT_MARKER)


def validate_legacy_wordlist(raw):
    """校验旧版词条原始字节并返回去除空行后的词条列表。"""
    try:
        text = raw.decode("utf-8-sig")
    except (UnicodeDecodeError, AttributeError):
        raise LegacyWordlistError("旧版词条编码无效，已拒绝保存。") from None
    words = [line.strip() for line in text.splitlines() if line.strip()]
    if not words:
        raise LegacyWordlistError("旧版词条内容为空，已拒绝保存。")
    if len(words) > MAX_LEGACY_WORDS or any(len(word) > MAX_LEGACY_WORD_LENGTH for word in words):
        raise LegacyWordlistError("旧版词条格式不符合要求，已拒绝保存。")
    return words


def _write_atomic(target, raw):
    directory = os.path.dirname(os.path.abspath(target))
    os.makedirs(directory, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=directory, prefix=".abilities-legacy-", suffix=".tmp", delete=False,
        ) as stream:
            temporary = stream.name
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def old_installation_wordlist(bundled_path=None):
    """旧安装遗留的旧版词条字节；仅当 ``assets/abilities.txt`` 存在且哈希匹配时返回。

    新安装的包内没有 ``assets/abilities.txt``（只有 ``assets/abilities_all_ages.txt``）；
    旧版用户升级后这个旧文件原样保留。哈希校验也避免把 v5.0.2 曾发出的健康内容误认成旧版。
    """
    source = Path(bundled_path) if bundled_path is not None else Path(OLD_ABILITIES_PATH)
    try:
        if not source.is_file():
            return None
        raw = source.read_bytes()
    except OSError:
        return None
    if len(raw) > LEGACY_WORDLIST_MAX_BYTES:
        return None
    if hashlib.sha256(raw).hexdigest() not in (LEGACY_WORDLIST_SHA256, LEGACY_WORDLIST_SHA256_CRLF):
        return None
    return raw


def adopt_legacy_installation(data_dir, bundled_path=None):
    """老用户升级过渡：把旧安装的旧词条复制到插件数据目录作为本地 legacy 词条。

    只读旧文件，不删除、不移动、不改写它；目标已存在时不覆盖（视为已可用）。
    返回是否已有可用的本地 legacy 词条；没有旧文件/复制失败返回 False。
    """
    target = legacy_wordlist_path(data_dir)
    raw = old_installation_wordlist(bundled_path)
    if raw is None:
        return os.path.exists(target)
    if os.path.exists(target):
        return True
    try:
        validate_legacy_wordlist(raw)
        _write_atomic(target, raw)
    except (OSError, LegacyWordlistError):
        logger.warning("[Superpower] 旧安装的旧版词条继承失败，可稍后在 WebUI 重新下载")
        return False
    logger.info("[Superpower] 已继承旧安装的旧版词条到插件数据目录（原 assets/abilities.txt 保留）")
    return True


async def download_legacy_wordlist(data_dir, *, proxy=None, url=None, expected_sha256=None):
    """用户点击后下载旧版词条到本地；返回保存的词条数。

    仅此处会联网获取旧版词条（HTTPS，跟随 GitHub Release 资源跳转），默认流程不调用。
    """
    try:
        async with httpx.AsyncClient(
            timeout=20, follow_redirects=True, **httpx_client_kwargs(proxy),
        ) as client:
            response = await client.get(url or LEGACY_WORDLIST_URL)
    except Exception as exc:  # 网络异常只暴露类型，不把下载 URL/正文写入日志
        logger.warning("[Superpower] 旧版词条下载失败: %s", type(exc).__name__)
        raise LegacyWordlistError("下载旧版词条失败，请检查网络或稍后重试。") from None
    if response.status_code != 200:
        raise LegacyWordlistError(f"下载旧版词条失败（HTTP {response.status_code}），请稍后重试。")
    raw = response.content
    if len(raw) > LEGACY_WORDLIST_MAX_BYTES:
        raise LegacyWordlistError("旧版词条文件过大，已拒绝保存。")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != (expected_sha256 or LEGACY_WORDLIST_SHA256):
        raise LegacyWordlistError("旧版词条校验失败，已拒绝保存。")
    words = validate_legacy_wordlist(raw)
    try:
        _write_atomic(legacy_wordlist_path(data_dir), raw)
    except OSError:
        raise LegacyWordlistError("保存旧版词条失败，请检查插件数据目录权限。") from None
    logger.info("[Superpower] 已下载旧版词条到本地（%s 条）", len(words))
    return len(words)
