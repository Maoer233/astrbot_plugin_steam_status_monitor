"""Run in a fresh process per SDK to check the installed adapter, without sending."""
import ast
from importlib.util import find_spec
from pathlib import Path

from src.plugin import steam_status_monitor
from src.shared.utils.notify_session import group_transport_block_reason


def test_optional_pages_import():
    assert (steam_status_monitor.WebAdminAPI is not None) == (find_spec("astrbot.api.web") is not None)


def test_no_known_qq_truncation_path_is_enabled():
    adapter = Path(find_spec("astrbot").origin).parent / "core/platform/sources/qqofficial/qqofficial_platform_adapter.py"
    tree = ast.parse(adapter.read_text(encoding="utf8"))
    splits = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
              and isinstance(node.func, ast.Attribute) and node.func.attr in {"split", "rsplit"}
              and ast.unparse(node.func.value).endswith("session_id")
              and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "_"]
    if splits:
        assert group_transport_block_reason("qq_official", "GROUP_OPENID_1")
    assert not group_transport_block_reason("qq_official", "GROUPOPENID1")
