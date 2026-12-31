"""Use only synthetic source trees; never build a candidate from the workspace."""
import hashlib
import json
import runpy
from pathlib import Path
from zipfile import ZipFile

import pytest


ROOT = Path(__file__).resolve().parents[2]
BUILDER = runpy.run_path(str(ROOT / "scripts/build_candidate.py"))
VERSION = "0.0.0"
DUMMY_ARCHIVE = f"astrbot_plugin_steam_status_monitor-{VERSION}.zip"


def _put(root, name, data):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def snapshot(tmp_path):
    source = tmp_path / "fixture-source"
    for name in BUILDER["SOURCE_FILES"]:
        _put(source, name, b"synthetic member\n")
    _put(source, "metadata.yaml", f'name: synthetic\nversion: "{VERSION}"\n'.encode())
    _put(source, BUILDER["RUNTIME_PATH"], f'self._plugin_version = "{VERSION}"\n'.encode())
    for name in (
        "assets/fonts/HarmonyOS_Sans_SC_Medium.ttf", "assets/fonts/NotoSansHans-Medium.otf",
        "assets/images/str.png", "assets/images/synthetic-preview.png",
        "config.json", "plugin_data/players.json", "data/config/steam_config.json",
        "src/plugin/plugin_data/players.json", "pages/steam-monitor/private.json",
        "src/experimental.py", "src/test_private.py", "src/.pytest_cache/v/cache/nodeids",
        "src/__pycache__/cache.pyc", "src/history/archive.zip", "pages/steam-monitor/ui.zip",
        "tests/test_smoke.py", "requirements-test.txt", "previews/send_example.py",
        ".zcode-share/share.json", "covers.lnk", "app.log", "old.zip",
    ):
        _put(source, name, b"do not distribute this fixture data")

    recorded = tmp_path / "tested.json"
    assert BUILDER["main"]([
        "snapshot", "--source-root", str(source), "--output", str(recorded),
    ]) == 0
    assert not list(tmp_path.rglob(DUMMY_ARCHIVE))
    return source, recorded


def test_allowlist_covers_current_runtime_sources_and_assets():
    names = BUILDER["MEMBERS"]
    assert names == sorted(set(names))
    assert {name for name in names if name.startswith("src/")} == {
        path.relative_to(ROOT).as_posix() for path in (ROOT / "src").rglob("*.py")
        if not any(part in {"tests", "__pycache__"} for part in path.parts)
        and not path.name.startswith("test_")
    }, "Review the allowlist explicitly whenever production modules are added or removed"
    assert {
        "main.py", "metadata.yaml", "_conf_schema.json", "config.json", "requirements.txt",
        "README.md", "LICENSE", "logo.png", "assets/abilities_all_ages.txt", "assets/fonts/manifest.json",
        "assets/images/unknown_avatar.jpg", "assets/images/missingcover.jpg",
        ".astrbot-plugin/i18n/en-US.json", ".astrbot-plugin/i18n/zh-CN.json",
        "pages/steam-monitor/index.html", "pages/steam-monitor/style.css", "pages/steam-monitor/app.js",
    } <= set(names)
    assert {name for name in names if name.startswith("assets/fonts/")} == {"assets/fonts/manifest.json"}
    # 旧版擦边词条与 v5.0.2 曾用过的路径不得随包分发。
    assert not {"assets/abilities.txt", "assets/abilities_legacy.txt"} & set(names)
    assert not any(name.startswith("tests/") or name.endswith((".zip", ".lnk", ".pyc")) for name in names)


def test_roundtrip_and_reproducible_archive_exclude_local_files(tmp_path, snapshot):
    source, recorded = snapshot
    output = tmp_path / "build1"
    assert BUILDER["main"]([
        "build", "--source-root", str(source), "--tested-manifest", str(recorded), "--output-dir", str(output),
    ]) == 0
    archive = output / DUMMY_ARCHIVE
    evidence = json.loads((output / "archive-manifest.json").read_bytes())
    assert evidence["archive"] == DUMMY_ARCHIVE
    assert evidence["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert evidence["source_manifest_sha256"] == hashlib.sha256(recorded.read_bytes()).hexdigest()
    assert (output / "source-manifest.json").read_bytes() == recorded.read_bytes()
    with ZipFile(archive) as pkg:
        assert pkg.namelist() == evidence["members"] == BUILDER["MEMBERS"]
        assert pkg.read("config.json") == b"{}\n"
        entries = json.loads(recorded.read_bytes())["files"]
        for entry in entries:
            data = pkg.read(entry["path"])
            assert b"do not distribute" not in data
            assert len(data) == entry["bytes"]
            assert hashlib.sha256(data).hexdigest() == entry["sha256"]
    assert BUILDER["main"]([
        "verify", "--tested-manifest", str(recorded), "--output-dir", str(output),
    ]) == 0
    assert BUILDER["build_candidate"](source, recorded, tmp_path / "build2") == evidence
    with pytest.raises(FileExistsError):
        BUILDER["build_candidate"](source, recorded, output)


def test_changed_snapshot_or_in_tree_output_cannot_build(tmp_path, snapshot):
    source, recorded = snapshot
    with pytest.raises(ValueError, match="outside the source tree"):
        BUILDER["build_candidate"](source, recorded, source / "not-allowed")
    _put(source, "main.py", b"changed after testing\n")
    with pytest.raises(ValueError, match=r"Source differs.*main\.py"):
        BUILDER["build_candidate"](source, recorded, tmp_path / "no-build")
    assert not (tmp_path / "no-build").exists()


def test_version_mismatch_and_missing_required_file_refuse_snapshot(snapshot):
    source, _ = snapshot
    _put(source, BUILDER["RUNTIME_PATH"], b'self._plugin_version = "0.0.1"\n')
    with pytest.raises(ValueError, match="runtime _plugin_version must match"):
        BUILDER["collect_snapshot"](source)
    (source / "LICENSE").unlink()
    with pytest.raises(FileNotFoundError):
        BUILDER["collect_snapshot"](source)
    (source / "LICENSE").mkdir()
    with pytest.raises(ValueError, match="non-linked allowlist path: LICENSE"):
        BUILDER["collect_snapshot"](source)


@pytest.mark.parametrize("tamper", ["extra-member", "changed-member", "zip-bytes"])
def test_verify_rejects_tampered_archive(tmp_path, snapshot, tamper):
    source, recorded = snapshot
    output = tmp_path / "candidate"
    BUILDER["build_candidate"](source, recorded, output)
    archive = output / DUMMY_ARCHIVE
    if tamper == "extra-member":
        with ZipFile(archive, "a") as pkg:
            pkg.writestr("assets/fonts/unreviewed.ttf", b"unwanted")
        error = "ZIP member list"
    elif tamper == "changed-member":
        replacement = tmp_path / "modified.zip"
        with ZipFile(archive) as original, ZipFile(replacement, "w") as altered:
            for info in original.infolist():
                data = original.read(info)
                if info.filename == "main.py":
                    data = b"X" + data[1:]  # same size; content hash still differs
                altered.writestr(info, data)
        replacement.replace(archive)
        error = "ZIP member content differs"
    else:
        with ZipFile(archive, "a") as pkg:
            pkg.comment = b"same members, different ZIP bytes"
        error = "ZIP SHA-256"
    with pytest.raises(ValueError, match=error):
        BUILDER["verify_candidate"](recorded, output)
