#!/usr/bin/env python3
"""Record, build, and verify one local AstrBot candidate without Git or network I/O."""
import argparse
import ast
import hashlib
import json
from pathlib import Path
import re
import stat
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile, ZipInfo


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PROJECT_SLUG = "astrbot_plugin_steam_status_monitor"
RUNTIME_PATH = "src/plugin/steam_status_monitor.py"
SOURCE_MANIFEST = "source-manifest.json"
ARCHIVE_MANIFEST = "archive-manifest.json"
# The runtime can safely default every setting. Never read the workspace's
# config.json, even if it currently appears to be an empty template.
GENERATED_MEMBERS = {"config.json": b"{}\n"}

# Each candidate member needs an explicit review. In particular, do NOT recurse
# through src, pages or assets: files can be present locally without belonging
# to the distributable plugin (including font binaries or an internal test).
SOURCE_FILES = tuple("""
.astrbot-plugin/i18n/en-US.json
.astrbot-plugin/i18n/zh-CN.json
LICENSE
README.md
_conf_schema.json
assets/abilities_all_ages.txt
assets/fonts/manifest.json
assets/images/busy.png
assets/images/friends_search.png
assets/images/missingcover.jpg
assets/images/parent_status.png
assets/images/unknown_avatar.jpg
assets/images/zzz_online.png
assets/images/随机散布的小星星767x809xp.png
logo.png
main.py
metadata.yaml
pages/steam-monitor/app.js
pages/steam-monitor/diagnostics.js
pages/steam-monitor/group-draft.js
pages/steam-monitor/index.html
pages/steam-monitor/management.js
pages/steam-monitor/style.css
requirements.txt
src/__init__.py
src/application/__init__.py
src/application/services/__init__.py
src/application/services/achievement_monitor.py
src/application/services/achievement_tracking.py
src/application/services/monitor_admin.py
src/application/services/monitor_backup.py
src/application/services/monitor_control.py
src/application/services/monitor_groups.py
src/application/services/monitor_health.py
src/application/services/monitor_restore.py
src/application/services/notification_queue.py
src/application/services/notification_tracking.py
src/application/services/openbox.py
src/application/services/owned_games.py
src/application/services/player_status_view.py
src/application/services/polling_tracking.py
src/application/services/price_candidates.py
src/application/services/price_query.py
src/application/services/qq_menu_management.py
src/application/services/rank_view.py
src/application/services/ranking.py
src/application/services/session_quit.py
src/application/services/session_service.py
src/application/services/status_change_tracking.py
src/application/services/steam_list.py
src/domain/__init__.py
src/domain/monitoring/__init__.py
src/domain/monitoring/game_filter.py
src/domain/monitoring/notification_policy.py
src/domain/monitoring/polling.py
src/domain/monitoring/presence.py
src/domain/monitoring/session.py
src/domain/monitoring/state.py
src/domain/monitoring/transitions.py
src/domain/price/__init__.py
src/domain/price/models.py
src/domain/ranking/__init__.py
src/domain/ranking/push_scopes.py
src/infrastructure/__init__.py
src/infrastructure/cache/__init__.py
src/infrastructure/cache/inflight.py
src/infrastructure/cache/price_cache.py
src/infrastructure/clients/__init__.py
src/infrastructure/clients/errors.py
src/infrastructure/clients/itad.py
src/infrastructure/clients/legacy_wordlist.py
src/infrastructure/clients/qqofficial_panel.py
src/infrastructure/clients/qqofficial_panel_local.py
src/infrastructure/clients/status_keys.py
src/infrastructure/clients/steam.py
src/infrastructure/fonts/__init__.py
src/infrastructure/fonts/pack_service.py
src/infrastructure/persistence/__init__.py
src/infrastructure/persistence/achievement_blacklist_store.py
src/infrastructure/persistence/data_dir.py
src/infrastructure/persistence/monitor_backup_store.py
src/infrastructure/persistence/monitor_write.py
src/infrastructure/persistence/owned_games_store.py
src/infrastructure/persistence/plugin_data.py
src/plugin/__init__.py
src/plugin/runtime_config.py
src/plugin/settings_update.py
src/plugin/shell_import.py
src/plugin/steam_status_monitor.py
src/plugin/web_fields.py
src/presentation/__init__.py
src/presentation/commands/__init__.py
src/presentation/commands/achievement_admin.py
src/presentation/commands/monitor.py
src/presentation/commands/ops.py
src/presentation/commands/rank.py
src/presentation/commands/store.py
src/presentation/formatters/status.py
src/presentation/renderers/__init__.py
src/presentation/renderers/achievement_blacklist.py
src/presentation/renderers/game_detail.py
src/presentation/renderers/game_end.py
src/presentation/renderers/game_start.py
src/presentation/renderers/glass_theme.py
src/presentation/renderers/image_crop.py
src/presentation/renderers/owned_game.py
src/presentation/renderers/owned_games_batch.py
src/presentation/renderers/presence.py
src/presentation/renderers/rank.py
src/presentation/renderers/steam_cover.py
src/presentation/renderers/steam_list.py
src/presentation/renderers/superpower.py
src/presentation/web/__init__.py
src/presentation/web/admin_api.py
src/presentation/web/group_names.py
src/presentation/web/maintenance.py
src/presentation/web/qqofficial_settings.py
src/presentation/web/response_cache.py
src/presentation/web/statistics.py
src/shared/__init__.py
src/shared/config_policy.py
src/shared/fonts.py
src/shared/logging.py
src/shared/message_images.py
src/shared/network.py
src/shared/paths.py
src/shared/render_images.py
src/shared/render_worker.py
src/shared/utils/__init__.py
src/shared/utils/mentions.py
src/shared/utils/notify_session.py
src/shared/utils/price.py
src/shared/utils/quiet_hours.py
""".strip().splitlines())
MEMBERS = sorted((*SOURCE_FILES, *GENERATED_MEMBERS))
VERSION = re.compile(r"\d+\.\d+\.\d+")


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _read_regular(root, name):
    """Check each path component, including Windows junctions, before reading."""
    path = root
    parts = name.split("/")
    for i, part in enumerate(parts):
        path /= part
        info = path.lstat()
        is_expected_type = stat.S_ISREG if i == len(parts) - 1 else stat.S_ISDIR
        reparse_point = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        if not is_expected_type(info.st_mode) or reparse_point:
            raise ValueError(f"Expected a regular, non-linked allowlist path: {name}")
    return path.read_bytes()


def _version(files):
    metadata = files["metadata.yaml"].decode("utf-8")
    # This repository uses a top-level plain scalar (optionally quoted).
    values = re.findall(r"^version:[ \t]*([^\r\n#]+)", metadata, flags=re.MULTILINE)
    if len(values) != 1:
        raise ValueError("metadata.yaml must declare one top-level version")
    version = values[0].strip()
    if len(version) >= 2 and version[0] in "\"'" and version[-1] == version[0]:
        version = version[1:-1]
    if not VERSION.fullmatch(version):
        raise ValueError("metadata.yaml must declare a numeric x.y.z candidate version")

    tree = ast.parse(files[RUNTIME_PATH], filename=RUNTIME_PATH)
    assignments = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        for target in (node.targets if isinstance(node, ast.Assign) else (node.target,))
        if isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id == "self" and target.attr == "_plugin_version"
    ]
    if len(assignments) != 1 or not isinstance(assignments[0], ast.Constant) or assignments[0].value != version:
        raise ValueError("metadata.yaml version and runtime _plugin_version must match")
    return version


def collect_snapshot(source_root):
    root = source_root.resolve(strict=True)
    files = dict(GENERATED_MEMBERS)
    for name in SOURCE_FILES:
        files[name] = _read_regular(root, name)
    manifest = {
        "schema_version": 1,
        "version": _version(files),
        "generated": sorted(GENERATED_MEMBERS),
        "files": [
            {"path": name, "bytes": len(files[name]), "sha256": _sha256(files[name])}
            for name in MEMBERS
        ],
    }
    return manifest, files


def _json_bytes(value):
    return (json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def _write_json(path, value):
    with path.open("xb") as dst:
        dst.write(_json_bytes(value))


def _read_manifest(path):
    raw = path.read_bytes()
    manifest = json.loads(raw)
    if not isinstance(manifest, dict):
        raise ValueError("Invalid source manifest")
    version, files = manifest.get("version"), manifest.get("files")
    if (manifest.get("schema_version") != 1 or not isinstance(version, str)
            or not VERSION.fullmatch(version) or not isinstance(files, list)
            or manifest.get("generated") != sorted(GENERATED_MEMBERS)
            or not all(isinstance(item, dict) for item in files)
            or [item.get("path") for item in files] != MEMBERS):
        raise ValueError("Source manifest does not match the candidate allowlist")
    for item in files:
        size, digest = item.get("bytes"), item.get("sha256")
        if type(size) is not int or size < 0 or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(f"Invalid source manifest hash or size: {item['path']}")
        if item["path"] in GENERATED_MEMBERS:
            data = GENERATED_MEMBERS[item["path"]]
            if size != len(data) or digest != _sha256(data):
                raise ValueError(f"Invalid generated member: {item['path']}")
    if raw != _json_bytes(manifest):
        raise ValueError("Source manifest must be the unmodified snapshot output")
    return manifest


def _archive_name(version):
    return f"{PROJECT_SLUG}-{version}.zip"


def _write_archive(path, files):
    with ZipFile(path, "x") as archive:
        for name in MEMBERS:
            member = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            member.create_system = 3
            member.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(member, files[name], compress_type=ZIP_DEFLATED, compresslevel=9)


def _inspect_archive(path, manifest):
    hashed_files = {}
    with ZipFile(path) as archive:
        infos = archive.infolist()
        if [info.filename for info in infos] != MEMBERS:
            raise ValueError("ZIP member list is not exactly the candidate allowlist")
        for info, entry in zip(infos, manifest["files"]):
            if not stat.S_ISREG(info.external_attr >> 16) or info.file_size != entry["bytes"]:
                raise ValueError(f"ZIP member type or size differs: {info.filename}")
            data = archive.read(info)
            if _sha256(data) != entry["sha256"]:
                raise ValueError(f"ZIP member content differs from the tested snapshot: {info.filename}")
            if info.filename in {"metadata.yaml", RUNTIME_PATH}:
                hashed_files[info.filename] = data
    if _version(hashed_files) != manifest["version"]:
        raise ValueError("ZIP version differs from the tested snapshot")
    with path.open("rb") as archive_file:
        digest = hashlib.file_digest(archive_file, "sha256").hexdigest()
    return {
        "schema_version": 1,
        "archive": path.name,
        "sha256": digest,
        "source_manifest_sha256": _sha256(_json_bytes(manifest)),
        "members": MEMBERS,
    }


def _require_external(root, path):
    if path.resolve().is_relative_to(root.resolve()):
        raise ValueError("Write release evidence and candidate files outside the source tree")


def build_candidate(source_root, tested_manifest_path, output_dir):
    _require_external(source_root, output_dir)
    expected = _read_manifest(tested_manifest_path)
    actual, files = collect_snapshot(source_root)
    if actual != expected:
        actual_entries = {item["path"]: item for item in actual["files"]}
        changed = [item["path"] for item in expected["files"] if item != actual_entries[item["path"]]]
        raise ValueError(f"Source differs from tested snapshot: {', '.join(changed) or 'manifest metadata'}")

    archive_path = output_dir / _archive_name(actual["version"])
    source_copy = output_dir / SOURCE_MANIFEST
    archive_manifest = output_dir / ARCHIVE_MANIFEST
    output_dir.mkdir()  # require a new directory; never overwrite a build
    try:
        _write_archive(archive_path, files)
        evidence = _inspect_archive(archive_path, actual)
        _write_json(source_copy, actual)
        _write_json(archive_manifest, evidence)
    except BaseException:
        for path in (archive_path, source_copy, archive_manifest):
            path.unlink(missing_ok=True)
        output_dir.rmdir()
        raise
    return evidence


def verify_candidate(tested_manifest_path, output_dir):
    expected = _read_manifest(tested_manifest_path)
    if _read_manifest(output_dir / SOURCE_MANIFEST) != expected:
        raise ValueError("Candidate source manifest differs from tested snapshot")
    archive_path = output_dir / _archive_name(expected["version"])
    evidence = _inspect_archive(archive_path, expected)
    if json.loads((output_dir / ARCHIVE_MANIFEST).read_bytes()) != evidence:
        raise ValueError("ZIP SHA-256 or member manifest differs from the recorded evidence")
    return evidence


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    snapshot = commands.add_parser("snapshot", help="record the source you are about to test; do not build a ZIP")
    snapshot.add_argument("--output", required=True, type=Path)
    for name in ("build", "verify"):
        command = commands.add_parser(name)
        command.add_argument("--tested-manifest", required=True, type=Path)
        command.add_argument("--output-dir", required=True, type=Path)
    for command in (snapshot, commands.choices["build"]):
        command.add_argument("--source-root", type=Path, default=PROJECT_ROOT)
    args = parser.parse_args(argv)
    try:
        if args.command == "snapshot":
            _require_external(args.source_root, args.output)
            manifest, _ = collect_snapshot(args.source_root)
            _write_json(args.output, manifest)
            print(f"Recorded {len(manifest['files'])} candidate members at {args.output}")
            return 0
        if args.command == "build":
            evidence = build_candidate(args.source_root, args.tested_manifest, args.output_dir)
        else:
            evidence = verify_candidate(args.tested_manifest, args.output_dir)
        print(f"{evidence['archive']}: {len(evidence['members'])} members; SHA-256 {evidence['sha256']}")
    except (BadZipFile, OSError, SyntaxError, ValueError) as exc:
        parser.exit(1, f"candidate: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
