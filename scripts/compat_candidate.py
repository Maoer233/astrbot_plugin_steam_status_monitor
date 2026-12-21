"""Extend PR #73's reviewed release allowlist without copying its packager.

Run this instead of build_candidate.py in an integration checkout containing
both files. Only runtime sources go here; never auto-discover local data.
"""
import sys
from pathlib import Path

FORK_FILES = tuple("""
pages/steam-monitor/diagnostics.js
pages/steam-monitor/group-draft.js
pages/steam-monitor/management.js
src/application/services/monitor_backup.py
src/application/services/monitor_groups.py
src/application/services/monitor_health.py
src/application/services/monitor_restore.py
src/domain/monitoring/notification_policy.py
src/infrastructure/clients/status_keys.py
src/infrastructure/persistence/monitor_backup_store.py
src/infrastructure/persistence/monitor_write.py
src/plugin/shell_import.py
src/plugin/web_fields.py
src/presentation/web/group_names.py
src/presentation/web/maintenance.py
""".split())


def extend_builder(builder):
    builder.SOURCE_FILES = tuple(sorted(set(builder.SOURCE_FILES).union(FORK_FILES)))
    builder.MEMBERS = sorted((*builder.SOURCE_FILES, *builder.GENERATED_MEMBERS))


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        root = Path(__file__).resolve().parents[1]
        missing = [name for name in FORK_FILES if not (root / name).is_file()]
        if missing:
            raise SystemExit("Missing sources: " + ", ".join(missing))
        print(f"Checked {len(FORK_FILES)} additional runtime files")
        raise SystemExit(0)
    if not Path(__file__).with_name("build_candidate.py").is_file():
        raise SystemExit("Requires scripts/build_candidate.py from upstream PR #73")
    import build_candidate

    extend_builder(build_candidate)
    raise SystemExit(build_candidate.main())
