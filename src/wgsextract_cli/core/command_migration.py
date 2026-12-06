"""One-time on-disk migration of retired CLI command paths and HTTP op names.

This module holds the single table of retired command paths and HTTP op names
from issue #2181 and rewrites existing result manifests, personal reports,
saved server job records, last-run records and dependent cohort SHA-256
bindings on disk in place.

It is scheduled to be deleted in a later release once existing workspaces have
migrated. No CLI alias, HTTP alias or read-time fallback exists: readers only
understand current command paths and op names.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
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
_AUTO_LOCK_TIMEOUT = 10.0
_EXPLICIT_LOCK_TIMEOUT = 120.0

_RESULT_SCHEMA = "wgsextract.result/1"
_JOB_SCHEMA = "wgsextract.job/1"
_LAST_RUN_SCHEMA = "wgsextract.last-run/1"
_REPORT_SCHEMA = "wgsextract.report/1"
_COHORT_SCHEMA = "wgsextract.cohort/1"

_SCHEMA_PREFIX_BYTES = b'"wgsextract.'
_HEX64_RX = re.compile(r"^[a-f0-9]{64}$")
_REMOTE_SCHEME_RX = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]+:/")
_PS_BARE = re.compile(r"[a-zA-Z0-9_/.:+=-]+")
_PS_QUOTES = str.maketrans({quote: quote * 2 for quote in "'‘’‚‛"})

_INVOCATION_VALUE_FLAGS = frozenset(
    {
        "--config",
        "--working-copies",
        "--working-copy-dir",
        "--working-copy-max-size",
        "--working-copy-idle-hours",
    }
)
_INVOCATION_BOOL_FLAGS = frozenset(
    {"--debug", "--card", "--no-card", "--quiet", "--json"}
)
_MAX_JSON_BYTES = 50 * 1024 * 1024
_SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        ".pixi",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
    }
)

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
    skipped_files: tuple[str, ...] = ()
    missing_roots: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "scanned": self.scanned,
            "rewritten": self.rewritten,
            "unchanged": self.unchanged,
            "skipped": self.skipped,
            "roots": list(self.roots),
            "skipped_files": list(self.skipped_files),
            "missing_roots": list(self.missing_roots),
        }


def _powershell_quote(value: str) -> str:
    if _PS_BARE.fullmatch(value):
        return value
    return "'" + value.translate(_PS_QUOTES) + "'"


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
        sources = section.get("sources") if isinstance(section, dict) else None
        if isinstance(sources, list):
            for source in sources:
                if isinstance(source, dict) and _rewrite_command_field(source):
                    changed = True
    return changed


def _rewrite_result_dict(document: dict[str, Any]) -> bool:
    changed = _rewrite_command_field(document)

    run = document.get("run")
    children = run.get("children") if isinstance(run, dict) else None
    if isinstance(children, list):
        for child in children:
            if isinstance(child, dict) and _rewrite_command_field(child):
                changed = True

    for list_key in ("inputs", "outputs"):
        entries = document.get(list_key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            artifact = entry.get("artifact") if isinstance(entry, dict) else None
            producer = artifact.get("producer") if isinstance(artifact, dict) else None
            if isinstance(producer, dict) and _rewrite_command_field(producer):
                changed = True

    metrics = document.get("metrics")
    result_runs = metrics.get("result_runs") if isinstance(metrics, dict) else None
    if isinstance(result_runs, list):
        for item in result_runs:
            if isinstance(item, dict) and _rewrite_command_field(item):
                changed = True

    details = document.get("details")
    if isinstance(details, dict) and _rewrite_report_sections(details.get("sections")):
        changed = True
    return changed


def _rewrite_job_invocation(document: dict[str, Any], old_op: str, new_op: str) -> None:
    """Update a job's Copy Command ``invocation`` when ``op`` changed, else drop it."""
    invocation = document.get("invocation")
    if invocation is None:
        return
    if not isinstance(invocation, dict):
        document.pop("invocation", None)
        return

    argv, shell = invocation.get("argv"), invocation.get("shell")
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(token, str) for token in argv)
        or argv[0] != "wgsextract"
        or shell not in ("posix", "powershell")
    ):
        document.pop("invocation", None)
        return

    old_words, new_words = old_op.split("/"), new_op.split("/")
    index = 1
    while index < len(argv) and argv[index].startswith("-"):
        token = argv[index]
        if "=" in token or token in _INVOCATION_BOOL_FLAGS:
            index += 1
        elif token in _INVOCATION_VALUE_FLAGS:
            index += 2
        else:
            break

    if argv[index : index + len(old_words)] != old_words:
        document.pop("invocation", None)
        return

    updated_argv = [*argv[:index], *new_words, *argv[index + len(old_words) :]]
    invocation["argv"] = updated_argv
    invocation["command"] = (
        " ".join(_powershell_quote(t) for t in updated_argv)
        if shell == "powershell"
        else shlex.join(updated_argv)
    )


def _rewrite_document(document: dict[str, Any]) -> bool:
    """Rewrite retired command/op names in ``document`` in place."""
    schema = document.get("schema")
    if schema == _RESULT_SCHEMA:
        return _rewrite_result_dict(document)
    if schema == _JOB_SCHEMA:
        changed = False
        op = document.get("op")
        if isinstance(op, str) and op in RENAMED_OPS:
            new_op = RENAMED_OPS[op]
            document["op"] = new_op
            _rewrite_job_invocation(document, op, new_op)
            changed = True
        result = document.get("result")
        if isinstance(result, dict) and _rewrite_result_dict(result):
            changed = True
        return changed
    if schema == _LAST_RUN_SCHEMA:
        result = document.get("result")
        return isinstance(result, dict) and _rewrite_result_dict(result)
    if schema == _REPORT_SCHEMA:
        return _rewrite_report_sections(document.get("sections"))
    return False


def _is_remote_cohort_path(value: str) -> bool:
    return (
        "://" in value
        or _REMOTE_SCHEME_RX.match(value) is not None
        or "##idx##" in value
        or value.replace("\\", "/").startswith("//")
    )


def _file_sha256(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(1 << 20):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _cohort_result_bindings(document: dict[str, Any]) -> Iterator[dict[str, Any]]:
    participants = document.get("participants")
    if isinstance(participants, list):
        for row in participants:
            if not isinstance(row, dict):
                continue
            for key in ("ancestry", "contamination"):
                if isinstance(binding := row.get(key), dict):
                    yield binding
    relatedness = document.get("relatedness")
    if isinstance(relatedness, dict) and isinstance(
        result_binding := relatedness.get("result"), dict
    ):
        yield result_binding


def _rewrite_cohort_bindings(
    cohort_path: Path,
    document: dict[str, Any],
    rewritten_by_path: Mapping[Path, tuple[str, str]],
    prior_digests: Mapping[str, str],
) -> bool:
    """Update ``wgsextract.cohort/1`` SHA-256 bindings only when original hash matched."""
    changed = False
    base = cohort_path.parent
    for binding in _cohort_result_bindings(document):
        raw_path, raw_sha = binding.get("path"), binding.get("sha256")
        if (
            not isinstance(raw_path, str)
            or not raw_path.strip()
            or not isinstance(raw_sha, str)
            or _is_remote_cohort_path(raw_path)
        ):
            continue
        recorded_sha = raw_sha.strip().lower()
        if _HEX64_RX.fullmatch(recorded_sha) is None:
            continue
        try:
            target = (base / Path(raw_path).expanduser()).resolve()
        except (OSError, ValueError, RuntimeError):
            continue
        if _is_remote_cohort_path(str(target)):
            continue

        if target in rewritten_by_path:
            old_sha, new_sha = rewritten_by_path[target]
            if recorded_sha == old_sha:
                binding["sha256"] = new_sha
                changed = True
        elif recorded_sha in prior_digests:
            expected_new = prior_digests[recorded_sha]
            if _file_sha256(target) == expected_new:
                binding["sha256"] = expected_new
                changed = True
    return changed


def _atomic_rewrite_text(path: Path, text: str) -> None:
    """Atomically replace ``path`` with UTF-8 ``text``, preserving mode and refusing read-only."""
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


def _resolve_root(root: Path, excluded: frozenset[Path]) -> Path | None:
    """Resolve an existing non-excluded root, following top-level directory symlinks only."""
    try:
        if not root.exists() or (root.is_file() and root.is_symlink()):
            return None
        resolved = root.resolve(strict=True)
    except OSError:
        return None
    return None if resolved in excluded else resolved


def _walk_json_files(
    roots: Sequence[Path], *, exclude_dirs: frozenset[Path] = frozenset()
) -> Iterator[Path]:
    seen_dirs: set[Path] = set()
    seen_files: set[Path] = set()
    for root in roots:
        resolved_root = _resolve_root(root, exclude_dirs)
        if resolved_root is None:
            continue
        try:
            if root.is_file():
                if resolved_root not in seen_files:
                    seen_files.add(resolved_root)
                    yield root
                continue
            if not root.is_dir():
                continue
        except OSError:
            continue

        if resolved_root in seen_dirs:
            continue
        for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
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
                    if child.is_symlink() or child.resolve() in exclude_dirs:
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


def _resolved_excludes(exclude_dirs: Sequence[Path]) -> frozenset[Path]:
    excluded: set[Path] = set()
    for folder in exclude_dirs:
        with contextlib.suppress(OSError):
            if folder.exists():
                excluded.add(folder.resolve())
    return frozenset(excluded)


def _migrate_paths_with_digests(
    roots: Sequence[Path],
    *,
    exclude_dirs: Sequence[Path] = (),
    prior_digests: Mapping[str, str] = MappingProxyType({}),
    missing_roots: tuple[str, ...] = (),
) -> tuple[MigrationSummary, dict[str, str]]:
    excluded = _resolved_excludes(exclude_dirs)
    scanned = rewritten = unchanged = skipped = 0
    skipped_files: list[str] = []
    existing_roots: list[str] = []
    seen_roots: set[Path] = set()
    for root in roots:
        resolved = _resolve_root(root, excluded)
        if resolved is not None and resolved not in seen_roots:
            seen_roots.add(resolved)
            existing_roots.append(str(resolved))

    rewritten_by_path: dict[Path, tuple[str, str]] = {}
    rewritten_digests: dict[str, str] = {}
    cohort_docs: list[tuple[Path, dict[str, Any]]] = []

    for path in _walk_json_files(roots, exclude_dirs=excluded):
        scanned += 1
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_JSON_BYTES:
                unchanged += 1
                continue
            raw_bytes = path.read_bytes()
        except OSError as exc:
            logging.warning(
                "Skipping unreadable file during migration %s: %s", path, exc
            )
            skipped += 1
            skipped_files.append(str(path))
            continue

        # Fast path: skip foreign JSON files without UTF-8 decoding or parsing.
        if _SCHEMA_PREFIX_BYTES not in raw_bytes:
            unchanged += 1
            continue

        try:
            raw = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            logging.warning(
                "Skipping unreadable file during migration %s: %s", path, exc
            )
            skipped += 1
            skipped_files.append(str(path))
            continue

        try:
            document = json.loads(raw)
        except (ValueError, RecursionError):
            unchanged += 1
            continue

        if not isinstance(document, dict):
            unchanged += 1
            continue
        if document.get("schema") == _COHORT_SCHEMA:
            cohort_docs.append((path, document))
            continue
        if not _rewrite_document(document):
            unchanged += 1
            continue

        old_sha = hashlib.sha256(raw_bytes).hexdigest()
        indent = 1 if document.get("schema") == _JOB_SCHEMA else 2
        updated = json.dumps(document, indent=indent) + "\n"
        try:
            _atomic_rewrite_text(path, updated)
        except OSError as exc:
            logging.warning("Could not rewrite %s during migration: %s", path, exc)
            skipped += 1
            skipped_files.append(str(path))
            continue
        new_sha = hashlib.sha256(updated.encode("utf-8")).hexdigest()
        with contextlib.suppress(OSError):
            rewritten_by_path[path.resolve()] = (old_sha, new_sha)
        rewritten_digests[old_sha] = new_sha
        rewritten += 1

    for cohort_path, document in cohort_docs:
        if not (rewritten_by_path or prior_digests) or not _rewrite_cohort_bindings(
            cohort_path, document, rewritten_by_path, prior_digests
        ):
            unchanged += 1
            continue
        try:
            _atomic_rewrite_text(cohort_path, json.dumps(document, indent=2) + "\n")
        except OSError as exc:
            logging.warning(
                "Could not rewrite cohort manifest %s during migration: %s",
                cohort_path,
                exc,
            )
            skipped += 1
            skipped_files.append(str(cohort_path))
            continue
        rewritten += 1

    return (
        MigrationSummary(
            version=MIGRATION_VERSION,
            scanned=scanned,
            rewritten=rewritten,
            unchanged=unchanged,
            skipped=skipped,
            roots=tuple(existing_roots),
            skipped_files=tuple(skipped_files),
            missing_roots=missing_roots,
        ),
        rewritten_digests,
    )


def migrate_paths(
    roots: Sequence[Path], *, exclude_dirs: Sequence[Path] = ()
) -> MigrationSummary:
    """Walk ``roots`` and atomically rewrite retired command/op names in place."""
    summary, _ = _migrate_paths_with_digests(roots, exclude_dirs=exclude_dirs)
    return summary


@contextlib.contextmanager
def _acquire_jobs_dir_lock(jobs_dir: Path) -> Iterator[bool]:
    """Hold ``jobs_dir/owner.guard`` across migration when ``jobs_dir`` exists."""
    guard = jobs_dir / "owner.guard"
    with contextlib.ExitStack() as stack:
        acquired = True
        try:
            if (
                jobs_dir.is_dir()
                and not jobs_dir.is_symlink()
                and not guard.is_symlink()
            ):
                if not guard.exists():
                    with contextlib.suppress(FileExistsError):
                        os.close(
                            os.open(guard, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o666)
                        )
                from wgsextract_cli.core.file_lock import try_local_lock

                acquired = stack.enter_context(try_local_lock(guard))
        except OSError:
            acquired = True
        yield acquired


def _default_targets(
    *,
    library: Path | None = None,
    extra_roots: Sequence[Path] = (),
    state_dir: Path | None = None,
) -> tuple[list[Path], list[Path], list[Path], Path]:
    from wgsextract_cli.core.config import (
        configured_mygenomes_library,
        ensure_settings_loaded,
        mygenomes_library,
        settings,
    )
    from wgsextract_cli.core.folder_scope import is_network_path
    from wgsextract_cli.core.last_run import state_directory
    from wgsextract_cli.core.users_workspace import users_workspace

    ensure_settings_loaded()
    configured_roots: list[Path] = []
    optional_roots: list[Path] = []

    if library is not None:
        configured_roots.append(library)
    elif explicit_lib := configured_mygenomes_library():
        configured_roots.append(Path(os.path.expanduser(explicit_lib)))
    elif fallback_lib := mygenomes_library():
        optional_roots.append(Path(os.path.expanduser(fallback_lib)))

    if outdir := settings.get("output_directory"):
        configured_roots.append(Path(os.path.expanduser(str(outdir))))

    allowed = settings.get("server_allowed_paths") or []
    if isinstance(allowed, str):
        allowed = [allowed]
    for raw_allowed in allowed:
        if isinstance(raw_allowed, str) and raw_allowed.strip():
            candidate = Path(os.path.expanduser(raw_allowed))
            if not is_network_path(str(candidate)):
                configured_roots.append(candidate)

    configured_roots.extend(extra_roots)

    try:
        workspace = users_workspace()
        if workspace.is_dir():
            optional_roots.append(workspace)
    except OSError as exc:
        logging.warning(
            "Skipping inaccessible users workspace during migration: %s", exc
        )

    resolved_state = state_dir or state_directory()
    jobs_dir = resolved_state / "server" / "jobs"
    optional_roots.extend(
        (
            jobs_dir,
            resolved_state / "last-run.json",
            resolved_state / "last-failed-run.json",
        )
    )
    excludes = [
        Path(os.path.expanduser(str(value)))
        for key in ("reference_library", "reference_genome_library", "temp_directory")
        if (value := settings.get(key))
    ]
    return configured_roots, optional_roots, excludes, jobs_dir


def marker_path(state_dir: Path | None = None) -> Path:
    from wgsextract_cli.core.last_run import state_directory

    return (state_dir or state_directory()) / MARKER_FILENAME


def _read_marker(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        isinstance(data, dict)
        and data.get("schema") == MARKER_SCHEMA
        and isinstance(data.get("version"), int)
        and data["version"] >= MIGRATION_VERSION
    ):
        return data
    return None


def _marker_strings(marker: Mapping[str, Any] | None, key: str) -> set[str]:
    raw = marker.get(key) if marker else None
    return (
        {item for item in raw if isinstance(item, str) and item}
        if isinstance(raw, list)
        else set()
    )


def _marker_digests(marker: Mapping[str, Any] | None) -> dict[str, str]:
    raw = marker.get("migrated_digests") if marker else None
    if not isinstance(raw, dict):
        return {}
    return {
        k: v
        for k, v in raw.items()
        if isinstance(k, str)
        and isinstance(v, str)
        and _HEX64_RX.fullmatch(k) is not None
        and _HEX64_RX.fullmatch(v) is not None
    }


def _write_marker(
    path: Path,
    summary: MigrationSummary,
    *,
    migrated_roots: Sequence[str],
    skipped_files: Sequence[str],
    missing_roots: Sequence[str],
    migrated_digests: Mapping[str, str],
) -> None:
    payload: dict[str, Any] = {
        "schema": MARKER_SCHEMA,
        "version": summary.version,
        "finished": datetime.now(timezone.utc).isoformat(),
        "migrated_roots": sorted(set(migrated_roots)),
        "missing_roots": sorted(set(missing_roots)),
        "skipped_files": sorted(set(skipped_files)),
        "scanned": summary.scanned,
        "rewritten": summary.rewritten,
        "unchanged": summary.unchanged,
        "skipped": summary.skipped,
    }
    if migrated_digests:
        payload["migrated_digests"] = dict(sorted(migrated_digests.items()))
    encoded = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        from wgsextract_cli.core.atomic_output import atomic_write

        atomic_write(path, encoded)
    except OSError as exc:
        logging.warning("Could not write command migration marker %s: %s", path, exc)


def _log_summary(summary: MigrationSummary) -> None:
    log = logging.info if (summary.rewritten or summary.skipped) else logging.debug
    log(
        "Command-name migration (v%d): scanned %d JSON file(s), "
        "rewrote %d, left %d unchanged, skipped %d.",
        summary.version,
        summary.scanned,
        summary.rewritten,
        summary.unchanged,
        summary.skipped,
    )
    if summary.skipped_files:
        logging.warning(
            "Command-name migration skipped %d file(s) (read-only or unreadable); "
            "fix permissions and run 'wgsextract mygenomes migrate'.",
            len(summary.skipped_files),
        )
    if summary.missing_roots:
        logging.warning(
            "Command-name migration could not reach %d configured folder(s) (%s); "
            "once available, run 'wgsextract mygenomes migrate'.",
            len(summary.missing_roots),
            ", ".join(summary.missing_roots),
        )


def _partition_targets(
    configured_roots: Sequence[Path],
    optional_roots: Sequence[Path],
    excludes: Sequence[Path],
    *,
    already_migrated: set[str] | None = None,
) -> tuple[list[Path], tuple[str, ...]]:
    excluded = _resolved_excludes(excludes)
    selected: list[Path] = []
    seen: set[Path] = set()
    missing: list[str] = []

    for root, record_missing in (
        *((r, True) for r in configured_roots),
        *((r, False) for r in optional_roots),
    ):
        try:
            exists = root.exists()
        except OSError:
            exists = False
        if not exists:
            if record_missing:
                missing.append(str(root))
            continue
        resolved = _resolve_root(root, excluded)
        if resolved is None or resolved in seen:
            continue
        if already_migrated is not None and str(resolved) in already_migrated:
            continue
        seen.add(resolved)
        selected.append(root)
    return selected, tuple(dict.fromkeys(missing))


@contextlib.contextmanager
def _migration_lock(marker: Path, *, timeout: float) -> Iterator[None]:
    """Serialize marker read, file rewrites and marker publication across processes."""
    from wgsextract_cli.core.file_lock import exclusive_lock
    from wgsextract_cli.core.utils import WGSExtractError

    marker.parent.mkdir(parents=True, exist_ok=True)
    lock_target = marker.parent.resolve() / marker.name
    guard = Path(f"{lock_target}.guard")
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(exclusive_lock(lock_target, timeout=timeout))
        except WGSExtractError as exc:
            if isinstance(exc.__cause__, PermissionError):
                raise PermissionError(str(exc)) from exc.__cause__
            raise WGSExtractError(
                f"Timed out after {timeout:g}s waiting for command-name migration "
                f"lock ({guard}): another migration is still running. Wait for it "
                "to finish and run 'wgsextract mygenomes migrate' if needed."
            ) from None
        yield


def _run_migration_locked(
    *,
    marker: Path,
    library: Path | None,
    extra_roots: Sequence[Path],
    state_dir: Path | None,
    incremental: bool,
    write_marker: bool,
) -> MigrationSummary | None:
    existing = _read_marker(marker)
    already_migrated = _marker_strings(existing, "migrated_roots")
    prior_skipped = _marker_strings(existing, "skipped_files") if incremental else set()
    prior_digests = _marker_digests(existing)

    configured_roots, optional_roots, excludes, jobs_dir = _default_targets(
        library=library, extra_roots=extra_roots, state_dir=state_dir
    )
    jobs_resolved = _resolve_root(jobs_dir, _resolved_excludes(excludes))
    needs_jobs = jobs_resolved is not None and not (
        incremental and existing is not None and str(jobs_resolved) in already_migrated
    )
    with contextlib.ExitStack() as jobs_stack:
        if needs_jobs and not jobs_stack.enter_context(
            _acquire_jobs_dir_lock(jobs_dir)
        ):
            logging.warning(
                "Skipping %s during command-name migration because a wgsextract "
                "server holds its lock; stop the server and run 'wgsextract "
                "mygenomes migrate' if old job records remain.",
                jobs_dir,
            )
            excludes.append(jobs_dir)

        targets, missing_roots = _partition_targets(
            configured_roots,
            optional_roots,
            excludes,
            already_migrated=already_migrated
            if (incremental and existing is not None)
            else None,
        )
        if incremental and existing is not None and not targets:
            return None

        summary, new_digests = _migrate_paths_with_digests(
            targets,
            exclude_dirs=excludes,
            prior_digests=prior_digests,
            missing_roots=missing_roots,
        )
    _log_summary(summary)
    if write_marker:
        _write_marker(
            marker,
            summary,
            migrated_roots=sorted(already_migrated | set(summary.roots)),
            skipped_files=sorted(prior_skipped | set(summary.skipped_files)),
            missing_roots=sorted(set(summary.missing_roots)),
            migrated_digests={**prior_digests, **new_digests},
        )
    return summary


def _run_migration(
    *,
    library: Path | None,
    extra_roots: Sequence[Path],
    state_dir: Path | None,
    incremental: bool,
    write_marker: bool,
    lock_timeout: float | None = None,
) -> MigrationSummary | None:
    from wgsextract_cli.core.utils import WGSExtractError

    marker = marker_path(state_dir)
    timeout = (
        lock_timeout
        if lock_timeout is not None
        else (_AUTO_LOCK_TIMEOUT if incremental else _EXPLICIT_LOCK_TIMEOUT)
    )
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(_migration_lock(marker, timeout=timeout))
        except WGSExtractError as exc:
            if incremental:
                logging.warning(
                    "%s Skipping automatic migration for now; it will retry "
                    "on the next start.",
                    exc,
                )
                return None
            raise
        except OSError as exc:
            if incremental:
                logging.warning(
                    "Could not write command migration marker %s "
                    "(could not acquire migration lock: %s); skipping "
                    "automatic migration.",
                    marker,
                    exc,
                )
                return None
            raise WGSExtractError(
                f"Could not acquire command-name migration lock for {marker}: {exc}"
            ) from exc

        return _run_migration_locked(
            marker=marker,
            library=library,
            extra_roots=extra_roots,
            state_dir=state_dir,
            incremental=incremental,
            write_marker=write_marker,
        )


def ensure_migrated(
    *,
    extra_roots: Sequence[Path] = (),
    state_dir: Path | None = None,
    lock_timeout: float | None = None,
) -> MigrationSummary | None:
    """Run one-time on-disk migration for any roots not yet recorded in the marker."""
    return _run_migration(
        library=None,
        extra_roots=extra_roots,
        state_dir=state_dir,
        incremental=True,
        write_marker=True,
        lock_timeout=lock_timeout,
    )


def migrate_workspace(
    extra_paths: Sequence[Path] = (),
    *,
    library: Path | None = None,
    state_dir: Path | None = None,
    write_marker: bool = True,
    lock_timeout: float | None = None,
) -> MigrationSummary:
    """Explicitly migrate manifests and saved job records (for scripts/CLI)."""
    summary = _run_migration(
        library=library,
        extra_roots=extra_paths,
        state_dir=state_dir,
        incremental=False,
        write_marker=write_marker,
        lock_timeout=lock_timeout,
    )
    assert summary is not None
    return summary
