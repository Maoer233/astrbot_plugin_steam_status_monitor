from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ASSETS_DIR = PROJECT_ROOT / "assets"
FONTS_DIR = ASSETS_DIR / "fonts"
FONT_MANIFEST_PATH = FONTS_DIR / "manifest.json"
IMAGES_DIR = ASSETS_DIR / "images"
# 发布包内唯一的词条资源：全年龄健康词条（默认来源）。
ABILITIES_PATH = ASSETS_DIR / "abilities_all_ages.txt"
# 旧版（≤ v5.0.1）遗留的旧词条路径：新包不再包含/不再占用，仅用于升级时检测与继承。
OLD_ABILITIES_PATH = ASSETS_DIR / "abilities.txt"
CONFIG_PATH = PROJECT_ROOT / "config.json"
PAGES_DIR = PROJECT_ROOT / "pages"

REQUIRED_FONT_FILES = (
    "NotoSansHans-Regular.otf",
    "NotoSansHans-Medium.otf",
    "MiSans-Regular.ttf",
    "MiSans-Bold.ttf",
    "MiSans-Light.ttf",
)


def asset_path(*parts: str) -> str:
    return str(ASSETS_DIR.joinpath(*parts))
