"""One-time on-disk migration of retired CLI command paths and HTTP op names.

This module holds the single table of retired command paths and HTTP op names
from issue #2181 and rewrites existing result manifests, personal reports,
saved server job records and last-run records on disk in place.

It is scheduled to be deleted in a later release once existing workspaces have
migrated. No CLI alias, HTTP alias or read-time fallback exists: readers only
understand current command paths and op names.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import stat
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any

# Increment whenever a reorganisation phase adds entries to RENAMED_COMMANDS so
# the automatic one-time migration runs once after upgrade.
MIGRATION_VERSION = 1

MARKER_SCHEMA = "wgsextract.command-migration/1"
MARKER_FILENAME = "command-migration.json"

_RESULT_SCHEMA = "wgsextract.result/1"
_JOB_SCHEMA = "wgsextract.job/1"
_LAST_RUN_SCHEMA = "wgsextract.last-run/1"
_REPORT_SCHEMA = "wgsextract.report/1"

_MAX_JSON_BYTES = 50 * 1024 * 1024
_SKIP_DIR_NAMES = frozenset({".git", ".pixi", "node_modules", "__pycache__"})

# Retired CLI command path -> current CLI command path.
# Only include commands renamed in landed/current phases; later phases append here.
RENAMED_COMMANDS: Mapping[str, str] = MappingProxyType(
    {
        # Phase 1: ancestry, lineage, health
        "qc ancestry": "ancestry admixture",
        "qc relate": "ancestry relate",
        "qc roh": "ancestry roh",
        "lineage y-haplogroup": "lineage y",
        "lineage mt-haplogroup": "lineage mt",
        "vcf acmg": "health acmg",
        "vcf pharmcat": "health pgx",
        "vcf callability": "health callability",
        "typing cyp2d6": "health cyp2d6",
        "typing hla": "health hla",
        "typing smn": "health smn",
        "typing str": "health repeats",
        "typing paraphase": "health paralogs",
        "typing target-cnv": "health target-cnv",
        "score pgs": "health pgs",
        "panel bed": "health panel bed",
        "panel check": "health panel check",
        "panel audit": "health panel audit",
    }
)

# Retired HTTP op name ("group/verb") -> current HTTP op name.
RENAMED_OPS: Mapping[str, str] = MappingProxyType(
    {
        old.replace(" ", "/"): new.replace(" ", "/")
        for old, new in RENAMED_COMMANDS.items()
    }
)


@dataclass(frozen=True)
class MigrationSummary:
    """Outcome of one on-disk manifest and job-record migration pass."""

    version: int
    scanned: int
    rewritten: int
    unchanged: int
    skipped: int
    roots: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "scanned": self.scanned,
            "rewritten": self.rewritten,
            "unchanged": self.unchanged,
            "skipped": self.skipped,
            "roots": list(self.roots),
        }


def _rewrite_command_field(mapping: dict[str, Any], key: str = "command") -> bool:
    value = mapping.get(key)
    if isinstance(value, str) and value in RENAMED_COMMANDS:
        mapping[key] = RENAMED_COMMANDS[value]
        return True
    return False


def _rewrite_report_sections(sections: object) -> bool:
    if not isinstance(sections, dict):
        return False
    changed = False
    for section in sections.values():
        if not isinstance(section, dict):
            continue
        sources = section.get("sources")
        if isinstance(sources, list):
            for source in sources:
                if isinstance(source, dict) and _rewrite_command_field(source):
                    changed = True
    return changed


def _rewrite_result_dict(document: dict[str, Any]) -> bool:
    changed = _rewrite_command_field(document)

    run = document.get("run")
    if isinstance(run, dict):
        children = run.get("children")
        if isinstance(children, list):
            for child in children:
                if isinstance(child, dict) and _rewrite_command_field(child):
                    changed = True

    outputs = document.get("outputs")
    if isinstance(outputs, list):
        for output in outputs:
            if not isinstance(output, dict):
                continue
            artifact = output.get("artifact")
            if isinstance(artifact, dict):
                producer = artifact.get("producer")
                if isinstance(producer, dict) and _rewrite_command_field(producer):
                    changed = True

    metrics = document.get("metrics")
    if isinstance(metrics, dict):
        result_runs = metrics.get("result_runs")
        if isinstance(result_runs, list):
            for item in result_runs:
                if isinstance(item, dict) and _rewrite_command_field(item):
                    changed = True

    details = document.get("details")
    if isinstance(details, dict) and _rewrite_report_sections(details.get("sections")):
        changed = True

    return changed


def _rewrite_document(document: dict[str, Any]) -> bool:
    """Rewrite retired command/op names in ``document`` in place.

    Returns True iff ``document`` is a recognized WGS Extract schema and at
    least one field changed. Foreign JSON documents return False untouched.
    """
    schema = document.get("schema")
    if schema == _RESULT_SCHEMA:
        return _rewrite_result_dict(document)
    if schema == _JOB_SCHEMA:
        changed = False
        op = document.get("op")
        if isinstance(op, str) and op in RENAMED_OPS:
            document["op"] = RENAMED_OPS[op]
            changed = True
        result = document.get("result")
        if isinstance(result, dict) and _rewrite_result_dict(result):
            changed = True
        return changed
    if schema == _LAST_RUN_SCHEMA:
        result = document.get("result")
        if isinstance(result, dict):
            return _rewrite_result_dict(result)
        return False
    if schema == _REPORT_SCHEMA:
        return _rewrite_report_sections(document.get("sections"))
    return False


def _atomic_rewrite_text(path: Path, text: str) -> None:
    """Atomically replace ``path`` with ``text`` (UTF-8), preserving mode.

    Refuses read-only files so they are skipped cleanly instead of silently
    overwriting read-only permissions on POSIX.
    """
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise PermissionError(f"Not a regular file: {path}")
    mode = stat.S_IMODE(info.st_mode)
    if not (mode & 0o222) or not os.access(path, os.W_OK):
        raise PermissionError(f"File is read-only: {path}")

    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            if hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), mode)
            else:
                os.chmod(temporary, mode)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _walk_json_files(
    roots: Sequence[Path], *, exclude_dirs: frozenset[Path] = frozenset()
) -> Iterator[Path]:
    seen_dirs: set[Path] = set()
    seen_files: set[Path] = set()
    for root in roots:
        try:
            if not root.exists():
                continue
            if root.is_file() and not root.is_symlink():
                resolved = root.resolve()
                if resolved not in seen_files:
                    seen_files.add(resolved)
                    yield root
                continue
            if not root.is_dir() or root.is_symlink():
                continue
        except OSError:
            continue

        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            current = Path(dirpath)
            try:
                resolved_dir = current.resolve()
            except OSError:
                dirnames[:] = []
                continue
            if resolved_dir in seen_dirs or resolved_dir in exclude_dirs:
                dirnames[:] = []
                continue
            seen_dirs.add(resolved_dir)

            kept: list[str] = []
            for name in sorted(dirnames):
                if name in _SKIP_DIR_NAMES:
                    continue
                child = current / name
                try:
                    if child.is_symlink():
                        continue
                    if child.resolve() in exclude_dirs:
                        continue
                except OSError:
                    continue
                kept.append(name)
            dirnames[:] = kept

            for name in sorted(filenames):
                if not name.lower().endswith(".json"):
                    continue
                candidate = current / name
                try:
                    if candidate.is_symlink():
                        continue
                    resolved_file = candidate.resolve()
                except OSError:
                    continue
                if resolved_file not in seen_files:
                    seen_files.add(resolved_file)
                    yield candidate


def migrate_paths(
    roots: Sequence[Path],
    *,
    exclude_dirs: Sequence[Path] = (),
) -> MigrationSummary:
    """Walk ``roots`` and atomically rewrite retired command/op names in place.

    Idempotent: files already using current names and non-WGS-Extract JSON
    files are left untouched. Unreadable, malformed or read-only files are
    logged and skipped without aborting the migration.
    """
    excluded: set[Path] = set()
    for folder in exclude_dirs:
        with contextlib.suppress(OSError):
            if folder.exists():
                excluded.add(folder.resolve())

    scanned = 0
    rewritten = 0
    unchanged = 0
    skipped = 0
    existing_roots: list[str] = []
    seen_roots: set[Path] = set()
    for root in roots:
        try:
            if root.exists():
                resolved = root.resolve()
                if resolved not in seen_roots:
                    seen_roots.add(resolved)
                    existing_roots.append(str(root))
        except OSError:
            continue

    for path in _walk_json_files(roots, exclude_dirs=frozenset(excluded)):
        scanned += 1
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_JSON_BYTES:
                unchanged += 1
                continue
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logging.warning(
                "Skipping unreadable file during migration %s: %s", path, exc
            )
            skipped += 1
            continue

        try:
            document = json.loads(raw)
        except ValueError:
            # Foreign or malformed JSON: leave untouched.
            unchanged += 1
            continue

        if not isinstance(document, dict) or not _rewrite_document(document):
            unchanged += 1
            continue

        indent = 1 if document.get("schema") == _JOB_SCHEMA else 2
        updated = json.dumps(document, indent=indent) + "\n"
        try:
            _atomic_rewrite_text(path, updated)
        except OSError as exc:
            logging.warning("Could not rewrite %s during migration: %s", path, exc)
            skipped += 1
            continue
        rewritten += 1

    return MigrationSummary(
        version=MIGRATION_VERSION,
        scanned=scanned,
        rewritten=rewritten,
        unchanged=unchanged,
        skipped=skipped,
        roots=tuple(existing_roots),
    )


def _default_targets(
    *,
    library: Path | None = None,
    extra_roots: Sequence[Path] = (),
    state_dir: Path | None = None,
) -> tuple[list[Path], list[Path]]:
    """Collect configured library/output/workspace/job roots and reference exclusions."""
    from wgsextract_cli.core.config import (
        ensure_settings_loaded,
        mygenomes_library,
        settings,
    )
    from wgsextract_cli.core.last_run import state_directory
    from wgsextract_cli.core.users_workspace import users_workspace

    ensure_settings_loaded()
    roots: list[Path] = []
    if library is not None:
        roots.append(library)
    else:
        configured_lib = mygenomes_library()
        if configured_lib:
            roots.append(Path(os.path.expanduser(configured_lib)))

    if outdir := settings.get("output_directory"):
        roots.append(Path(os.path.expanduser(str(outdir))))

    workspace = users_workspace()
    if workspace.is_dir():
        roots.append(workspace)

    resolved_state = state_dir or state_directory()
    roots.append(resolved_state / "server" / "jobs")
    roots.append(resolved_state / "last-run.json")
    roots.append(resolved_state / "last-failed-run.json")
    roots.extend(extra_roots)

    excludes: list[Path] = []
    for key in ("reference_library", "reference_genome_library", "temp_directory"):
        if value := settings.get(key):
            excludes.append(Path(os.path.expanduser(str(value))))
    return roots, excludes


def marker_path(state_dir: Path | None = None) -> Path:
    from wgsextract_cli.core.last_run import state_directory

    return (state_dir or state_directory()) / MARKER_FILENAME


def _marker_current(path: Path) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (
        isinstance(data, dict)
        and data.get("schema") == MARKER_SCHEMA
        and isinstance(data.get("version"), int)
        and data["version"] >= MIGRATION_VERSION
    )


def _write_marker(path: Path, summary: MigrationSummary) -> None:
    payload = {
        "schema": MARKER_SCHEMA,
        "version": summary.version,
        "finished": datetime.now(timezone.utc).isoformat(),
        "scanned": summary.scanned,
        "rewritten": summary.rewritten,
        "unchanged": summary.unchanged,
        "skipped": summary.skipped,
    }
    encoded = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        from wgsextract_cli.core.atomic_output import atomic_write

        atomic_write(path, encoded)
    except OSError as exc:
        logging.debug("Could not write command migration marker %s: %s", path, exc)


def _log_summary(summary: MigrationSummary) -> None:
    message = (
        "Command-name migration (v%d): scanned %d JSON file(s), "
        "rewrote %d, left %d unchanged, skipped %d."
    )
    if summary.rewritten or summary.skipped:
        logging.info(
            message,
            summary.version,
            summary.scanned,
            summary.rewritten,
            summary.unchanged,
            summary.skipped,
        )
    else:
        logging.debug(
            message,
            summary.version,
            summary.scanned,
            summary.rewritten,
            summary.unchanged,
            summary.skipped,
        )


def ensure_migrated(
    *,
    extra_roots: Sequence[Path] = (),
    state_dir: Path | None = None,
) -> MigrationSummary | None:
    """Run the one-time on-disk migration if the state marker is absent or older."""
    marker = marker_path(state_dir)
    if _marker_current(marker):
        return None
    roots, excludes = _default_targets(extra_roots=extra_roots, state_dir=state_dir)
    summary = migrate_paths(roots, exclude_dirs=excludes)
    _log_summary(summary)
    _write_marker(marker, summary)
    return summary


def migrate_workspace(
    extra_paths: Sequence[Path] = (),
    *,
    library: Path | None = None,
    state_dir: Path | None = None,
    write_marker: bool = True,
) -> MigrationSummary:
    """Explicitly migrate manifests and saved job records (for scripts/CLI)."""
    roots, excludes = _default_targets(
        library=library, extra_roots=extra_paths, state_dir=state_dir
    )
    summary = migrate_paths(roots, exclude_dirs=excludes)
    _log_summary(summary)
    if write_marker:
        _write_marker(marker_path(state_dir), summary)
    return summary
