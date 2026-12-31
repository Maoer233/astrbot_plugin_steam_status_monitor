"""超能力词条选择与每日抽取。

审核说明（词条内容边界）：
- 发布包内只有 ``assets/abilities.txt``：重新编写的全年龄、健康词条列表，默认
  ``superpower_wordlist="all_ages"`` 只读取它，不含性暗示或低俗内容。新安装和旧版升级
  （配置缺键/值为空）都走此默认。
- 含擦边内容的旧版词条**不在发布包/仓库中**：用户需在 WebUI 主动点击「下载旧版词条」
  （或从旧安装遗留文件复用）后，才会保存到插件数据目录的 ``abilities_legacy.txt``；
  且只有明确选择 ``superpower_wordlist="legacy"`` 时才会读取它。文件缺失时回退全年龄词条。
- ``superpower_wordlist="custom"`` 使用用户在 WebUI 中自行填写的 ``superpower_custom_words``；
  自定义词条为空时回退到全年龄健康词条。
"""

import random
import re
from datetime import date

WORDLIST_ALL_AGES = "all_ages"
WORDLIST_LEGACY = "legacy"
WORDLIST_CUSTOM = "custom"
WORDLIST_MODES = (WORDLIST_ALL_AGES, WORDLIST_LEGACY, WORDLIST_CUSTOM)
DEFAULT_WORDLIST = WORDLIST_ALL_AGES

MAX_CUSTOM_WORDS = 200
MAX_WORD_LENGTH = 30
_CUSTOM_SPLIT = re.compile(r"[\r\n,，、]+")


def normalize_wordlist(value):
    """把空值/未知值统一回全年龄默认词条（用户升级或旧配置缺键时的安全默认）。"""
    if isinstance(value, str):
        mode = value.strip().lower()
        if mode in WORDLIST_MODES:
            return mode
    return DEFAULT_WORDLIST


def split_custom_words(value):
    """把 WebUI 文本拆成词条：每行一条，也接受中英文逗号/顿号分隔。"""
    if not isinstance(value, str) or not value.strip():
        return []
    words = []
    for piece in _CUSTOM_SPLIT.split(value):
        word = piece.strip()
        if word and word not in words:
            words.append(word)
    return words


def normalize_custom_words(value):
    """校验并规范化自定义词条文本（保存时使用）；超出限制时抛出 ValueError。"""
    if not isinstance(value, str):
        raise ValueError("自定义超能力词条必须是文本")
    words = split_custom_words(value)
    if len(words) > MAX_CUSTOM_WORDS:
        raise ValueError(f"自定义超能力词条最多 {MAX_CUSTOM_WORDS} 条")
    for word in words:
        if len(word) > MAX_WORD_LENGTH:
            raise ValueError(f"自定义超能力词条每条最多 {MAX_WORD_LENGTH} 个字符")
        if any(ord(ch) < 32 for ch in word):
            raise ValueError("自定义超能力词条不能包含控制字符")
    return "\n".join(words)


class SuperpowerPicker:
    """按 SteamID + 日期稳定抽取当日超能力。

    ``abilities_path`` 是默认的全年龄健康词条（发布包内）；``legacy_path`` 是插件数据目录中
    用户主动下载（或从旧安装复用）的旧版词条，不存在时回退全年龄词条。是否读取旧版只由
    ``configure(wordlist=...)`` 决定，默认 ``all_ages``。
    """

    def __init__(self, abilities_path, legacy_path=None, *, wordlist=DEFAULT_WORDLIST, custom_words=""):
        self._path = str(abilities_path)
        self._legacy_path = None if legacy_path is None else str(legacy_path)
        self._wordlist = DEFAULT_WORDLIST
        self._custom_words = []
        self._files = {}
        self.cache = {}
        self.configure(wordlist=wordlist, custom_words=custom_words)

    def configure(self, wordlist=DEFAULT_WORDLIST, custom_words=""):
        """应用设置（加载配置 / WebUI 保存 / /steam set 热更新后调用）。"""
        mode = normalize_wordlist(wordlist)
        words = split_custom_words(custom_words) if mode == WORDLIST_CUSTOM else []
        if mode == WORDLIST_CUSTOM and not words:
            # 自定义词条为空 → 回退默认的全年龄健康词条。
            mode = DEFAULT_WORDLIST
        if mode != self._wordlist or words != self._custom_words:
            self.cache.clear()
        self._wordlist = mode
        self._custom_words = words

    def _load(self, path):
        words = self._files.get(path)
        if words is None:
            with open(path, encoding="utf-8") as abilities_file:
                words = [line.strip() for line in abilities_file if line.strip()]
            self._files[path] = words
        return words

    def _words(self):
        if self._wordlist == WORDLIST_CUSTOM and self._custom_words:
            return self._custom_words
        if self._wordlist == WORDLIST_LEGACY and self._legacy_path:
            try:
                words = self._load(self._legacy_path)
            except OSError:
                words = []
            if words:
                return words
        return self._load(self._path)

    def get(self, steamid, today=None):
        today = today or date.today().isoformat()
        cache_key = (steamid, today)
        if cache_key in self.cache:
            return self.cache[cache_key]
        superpower = random.Random(f"{steamid}-{today}").choice(self._words())
        self.cache[cache_key] = superpower
        return superpower

    def clear(self):
        self.cache.clear()

    def refresh(self):
        """本地旧版词条下载/迁移完成后，丢弃文件与抽取缓存。"""
        self._files.clear()
        self.cache.clear()

    def legacy_available(self):
        """旧版词条是否已存在本地（用户下载或从旧安装复用）。"""
        if not self._legacy_path:
            return False
        try:
            return bool(self._load(self._legacy_path))
        except OSError:
            return False
