from pathlib import Path
from types import SimpleNamespace

from scripts.compat_candidate import FORK_FILES, extend_builder


def test_candidate_allowlist_is_additive_idempotent_and_runtime_only():
    root = Path(__file__).resolve().parents[2]
    builder = SimpleNamespace(SOURCE_FILES=("main.py", FORK_FILES[0]), GENERATED_MEMBERS={"config.json": b"{}"})
    extend_builder(builder)
    extend_builder(builder)
    assert builder.MEMBERS == sorted(["config.json", "main.py", *FORK_FILES])
    assert len(set(FORK_FILES)) == len(FORK_FILES)
    for path in FORK_FILES:
        assert path.startswith(("pages/steam-monitor/", "src/"))
        assert ".." not in Path(path).parts
        assert Path(path).suffix in {".js", ".py"}
        assert (root / path).is_file()
    assert "src/plugin/web_fields.py" in FORK_FILES
    assert {"pages/steam-monitor/" + name for name in
            ("diagnostics.js", "management.js", "group-draft.js")} <= set(FORK_FILES)
