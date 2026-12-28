"""One-time on-disk migration of retired CLI command paths and HTTP op names.

This module holds the single table of retired command paths and HTTP op names
from issue #2181 and rewrites existing result manifests, personal reports,
saved server job records, last-run records, step journals, sample workspace
output indexes and dependent cohort SHA-256 bindings on disk in place.

It is scheduled to be deleted in a later release once existing workspaces have
migrated. No CLI alias, HTTP alias or read-time fallback exists: readers only
understand current command paths and op names. The CLI's usage errors use the
same table to name the command that replaced a retired one.
"""

from __future__ import annotations

import argparse
import contextlib
import itertools
import json
import logging
import math
import os
import stat
import sys
import time
from collections.abc import Collection, Iterator, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path, PurePath
from types import MappingProxyType
from typing import Any, BinaryIO

from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.paths import is_reparse_link
from wgsextract_cli.core.sample_workspace_format import tomllib

from ._command_migration_rewrite import (
    _HEX64_RX,
    _is_excluded,
    _is_network_root,
    _migrate_paths_with_digests,
    _path_parts,
    _repair_cohorts_in_roots,
    _resolve_exclude_path,
    _resolve_root,
    _resolved_excludes,
    _rewrite_step_argv,
    _step_journal_needs_migration,
)
from ._command_migration_rewrite import (
    MigrationSummary as MigrationSummary,
)

# Increment whenever a reorganisation phase adds entries to RENAMED_COMMANDS or
# extends the fields rewritten, so the automatic one-time migration runs once
# after upgrade.
MIGRATION_VERSION = 16

MARKER_SCHEMA = "wgsextract.command-migration/1"
MARKER_FILENAME = "command-migration.json"
DIGEST_JOURNAL_FILENAME = "command-migration.digests.jsonl"
IN_PROGRESS_FILENAME = "command-migration.in-progress.json"
_AUTO_LOCK_TIMEOUT = 10.0
_EXPLICIT_LOCK_TIMEOUT = 120.0
_MAX_MIGRATION_METADATA_BYTES = 10 << 20  # 10 MiB, matches Go's config cap
# Earlier releases didn't limit what they wrote, so read more than is written now.
_MAX_MARKER_READ_BYTES = 64 << 20  # matches Go's maxMigrationMarkerBytes
_MAX_MARKER_WRITE_BYTES = 8 << 20  # below the 10 MiB earlier releases can read
_MARKER_READ_ATTEMPTS = 5
# About 140 bytes each. A dropped digest only means that a cohort still naming
# that old result has to be pointed at the current file by hand.
_MAX_MARKER_DIGESTS = 20_000
_MAX_MARKER_SKIPPED_FILES = 1_000

LEGACY_CUSTOM_EXTRACT = "extract custom"
LEGACY_LIBRARY_COMMANDS = frozenset(
    {
        "example-genome list",
        "example-genome download",
        "ref test-genome",
        "mygenomes list",
        "mygenomes show",
        "mygenomes scan",
        "mygenomes import",
        "mygenomes add",
        "mygenomes remove",
        "mygenomes set",
        "mygenomes migrate",
    }
)
LEGACY_REF_LIBRARY = "ref library"
LEGACY_REF_DENSE_SA = "ref dense-sa"
LEGACY_VCF_INFO = "vcf info"
LEGACY_DATA_COMMANDS: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "ref aadr": ("aadr", "install_or_delete"),
        "ref acmg-data": ("acmg-data", "acmg"),
        "ref alphamissense": ("alphamissense", "get_or_delete"),
        "ref ancestry": ("ancestry", "install_or_delete"),
        "ref bootstrap": ("bootstrap", "get_only"),
        "ref cadd": ("cadd", "get_or_delete"),
        "ref clinvar": ("clinvar", "get_or_delete"),
        "ref cytobands": ("cytobands", "opt_in"),
        "ref dbsnp": ("dbsnp", "get_or_delete"),
        "ref gene-map": ("gene-map", "get_or_delete"),
        "ref gerp": ("gerp", "get_or_delete"),
        "ref gnomad": ("gnomad", "opt_in"),
        "ref gnomad-sv": ("gnomad-sv", "install_or_delete"),
        "ref gtex": ("gtex", "opt_in_no_delete"),
        "ref haplogrep": ("haplogrep", "install_or_delete"),
        "ref imputation": ("imputation", "install_or_delete"),
        "ref microarray-targets": ("microarray-targets", "check_or_delete"),
        "ref pharmgkb": ("pharmgkb", "get_or_delete"),
        "ref phylop": ("phylop", "get_or_delete"),
        "ref regulatory": ("regulatory", "regulatory"),
        "ref revel": ("revel", "get_or_delete"),
        "ref somalier": ("somalier", "install_or_delete"),
        "ref spliceai": ("spliceai", "get_or_delete"),
        "ref ybrowse": ("ybrowse", "install_or_delete"),
        "ref yleaf": ("yleaf", "install_or_delete"),
        "vep download": ("vep", "get_only"),
        "vep verify": ("vep", "check_only"),
        "vep delete": ("vep", "remove_only"),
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
        # Phase 2: reads
        "align": "reads align",
        "realign": "reads realign",
        "basecall": "reads basecall",
        "bam sort": "reads sort",
        "bam unsort": "reads unsort",
        "bam index": "reads index",
        "bam unindex": "reads unindex",
        "bam merge": "reads merge",
        "fastq split": "reads split",
        "extract bam-subset": "reads subset",
        "repair ftdna-bam": "reads repair",
        "fastq archive": "reads archive",
        "fastq restore": "reads restore",
        # Phase 3: call, consensus, VCF and annotation
        "extract mito-fasta": "consensus mt",
        "extract mito-vcf": "call mt",
        "extract ydna-vcf": "call y",
        "vcf call": "call all",
        "vcf annotate": "annotate custom",
        "vcf table": "vcf export",
        "vcf prepare": "vcf repair",
        "vcf clinvar": "annotate clinvar",
        "vcf revel": "annotate revel",
        "vcf gnomad": "annotate gnomad",
        "vcf sv-freq": "annotate gnomad-sv",
        "vcf pharmgkb": "annotate pharmgkb",
        "vcf regulatory": "annotate regulatory",
        "vcf gtex": "annotate gtex",
        "vcf bgzf": "vcf compress",
        "vep run": "annotate vep",
        "vcf to-fasta": "consensus apply",
        "vcf cnv": "call cnv",
        "vcf sv": "call sv",
        "vcf phase": "call phase",
        "vcf impute": "call impute",
        "vcf phylop": "annotate phylop",
        "vcf cadd": "annotate cadd",
        "vcf gerp": "annotate gerp",
        "vcf spliceai": "annotate spliceai",
        "vcf alphamissense": "annotate alphamissense",
        "vcf chain-annotate": "annotate chain",
        "raw to-fasta": "consensus cfasta",
        "consensus dfasta": "consensus cfasta",
        "raw from-fasta": "consensus to-gvcf",
        "repair ftdna-vcf": "vcf repair",
        "vcf variantqc": "qc vcf",
        "vcf granite-qc": "qc vcf",
        "extract mt-bam": "reads extract",
        "extract ydna-bam": "reads extract",
        "extract y-mt-extract": "reads extract",
        "extract unmapped": "reads extract",
        LEGACY_CUSTOM_EXTRACT: "reads extract",
        "vcf snp": "call small",
        "vcf indel": "call small",
        "vcf freebayes": "call small",
        "vcf gatk": "call small",
        "vcf deepvariant": "call small",
        "vcf clair3": "call small",
        # Phase 4: report, lookup, workflow
        "report": "report make",
        "report-delta": "report diff",
        "lookup": "lookup variant",
        "info gene": "lookup gene",
        "analyze comprehensive": "workflow run",
        "analyze batch-gen": "workflow batch",
        # Phase 4: tools and dev
        "deps list": "tools list",
        "deps check": "tools check",
        "deps ready": "tools ready",
        "deps install": "tools get",
        "deps uninstall": "tools remove",
        "ref needs": "tools needs",
        "ref clair3-onnx": "tools model clair3-onnx",
        "qc fake-data": "dev fake-data",
        "benchmark": "dev benchmark",
        # Phase 4: reads consolidations
        "fastq merge": "reads merge",
        "pet-align": "reads align",
        # Phase 4: qc coverage & vcf convert
        "info calculate-coverage": "qc coverage",
        "info coverage-sample": "qc coverage",
        "vcf gvcf-to-vcf": "vcf convert",
        # Phase 4: reads convert
        "bam to-cram": "reads convert",
        "bam to-bam": "reads convert",
        "bam unalign": "reads convert",
        "bam to-ubam": "reads convert",
        # Phase 4: qc consolidations
        "qc multiqc-metrics": "qc multiqc",
        # Phase 5: library group
        "mygenomes list": "library list",
        "mygenomes show": "library show",
        "mygenomes scan": "library scan",
        "mygenomes import": "library import",
        "mygenomes add": "library add",
        "mygenomes remove": "library remove",
        "mygenomes set": "library set",
        "mygenomes migrate": "library migrate",
        "sample show": "library facts show",
        "sample set": "library facts set",
        "sample unset": "library facts unset",
        "sample detect-sex": "library facts detect-sex",
        "example-genome list": "library examples list",
        "example-genome download": "library examples get",
        "ref test-genome": "library examples list",
        # Phase 4: ref reference-genome verbs
        "ref dense-sa": "ref index",
        "ref verify": "ref check",
        "ref count-ns": "ref check",
        "ref download": "ref get",
        "ref library": "ref get",
        "ref library-list": "ref list",
        "ref library-delete": "ref remove",
        # Phase 5: inspect group
        "info": "inspect",
        "vcf info": "inspect",
        "fastq info": "inspect",
        "raw info": "inspect",
        "bam identify": "inspect build",
        # Phase 5: retire extract group and move clair3-onnx under call
        "extract region": "reads region",
        "extract hirisplex-s": "report hirisplex-s",
        "vcf clair3-onnx": "call clair3-onnx",
        # Phase 5: consensus compare and phase (retires raw group)
        "raw compare": "consensus compare",
        "raw phase": "consensus phase",
        # Phase 5: microarray group
        "microarray": "microarray make",
        "info chip": "microarray identify",
        # Phase 5: data group (annotation & analysis datasets, VEP cache, bootstrap)
        "ref aadr": "data get",
        "ref acmg-data": "data get",
        "ref alphamissense": "data get",
        "ref ancestry": "data get",
        "ref bootstrap": "data get",
        "ref cadd": "data get",
        "ref clinvar": "data get",
        "ref cytobands": "data get",
        "ref dbsnp": "data get",
        "ref gene-map": "data get",
        "ref gerp": "data get",
        "ref gnomad": "data get",
        "ref gnomad-sv": "data get",
        "ref gtex": "data get",
        "ref haplogrep": "data get",
        "ref imputation": "data get",
        "ref microarray-targets": "data check",
        "ref pharmgkb": "data get",
        "ref phylop": "data get",
        "ref recheck": "data recheck",
        "ref regulatory": "data get",
        "ref revel": "data get",
        "ref somalier": "data get",
        "ref spliceai": "data get",
        "ref ybrowse": "data get",
        "ref yleaf": "data get",
        "vep download": "data get",
        "vep verify": "data check",
        "vep delete": "data remove",
        # #3074: one verb each for listing, getting and removing. Retired mode
        # flags (library examples --download, ref index --dense-sa --list, ...)
        # are resolved by _current_request and _current_argv.
        "tools install": "tools get",
        "library facts": "library facts show",
        "library examples": "library examples list",
    }
)

# Retired commands whose new entry point needs a selector to do the same work.
RENAMED_COMMAND_ARGUMENTS: Mapping[str, Mapping[str, str | bool]] = MappingProxyType(
    {
        "repair ftdna-vcf": {"source": "ftdna"},
        "vcf variantqc": {"engine": "variantqc"},
        "vcf granite-qc": {"engine": "granite"},
        "extract mt-bam": {"region": "mt"},
        "extract ydna-bam": {"region": "y"},
        "extract y-mt-extract": {"region": "ymt"},
        "extract unmapped": {"region": "unmapped"},
        "vcf snp": {"caller": "bcftools", "variants": "snp"},
        "vcf indel": {"caller": "bcftools", "variants": "indel"},
        "vcf freebayes": {"caller": "freebayes"},
        "vcf gatk": {"caller": "gatk"},
        "vcf deepvariant": {"caller": "deepvariant"},
        "vcf clair3": {"caller": "clair3"},
        "info coverage-sample": {"quick": "true"},
        "vcf gvcf-to-vcf": {"to": "vcf"},
        "bam to-cram": {"to": "cram"},
        "bam to-bam": {"to": "bam"},
        "bam unalign": {"to": "fastq"},
        "bam to-ubam": {"to": "ubam"},
        "qc multiqc-metrics": {"metrics_only": True},
        "ref test-genome": {"test_genome": True},
        "ref dense-sa": {"dense_sa": True},
        "ref count-ns": {"count_ns": True},
    }
)


# Retired HTTP op name ("group/verb") -> current HTTP op name.
RENAMED_OPS: Mapping[str, str] = MappingProxyType(
    {
        old.replace(" ", "/"): new.replace(" ", "/")
        for old, new in RENAMED_COMMANDS.items()
    }
)


def current_command(argv: Sequence[str]) -> list[str] | None:
    """The command line that replaced a retired one, or None if ``argv`` isn't
    retired. Only for usage errors: nothing runs the retired spelling."""
    return _rewrite_step_argv(list(argv), RENAMED_COMMANDS)


def migrate_paths(
    roots: Sequence[Path], *, exclude_dirs: Sequence[Path] = ()
) -> MigrationSummary:
    """Walk ``roots`` and atomically rewrite retired command/op names in place."""
    summary, _, _, _ = _migrate_paths_with_digests(
        roots,
        version=MIGRATION_VERSION,
        renamed_commands=RENAMED_COMMANDS,
        renamed_ops=RENAMED_OPS,
        exclude_dirs=exclude_dirs,
    )
    return summary


def migrate_step_journal(path: Path) -> None:
    """Migrate an on-disk journal even when its output folder isn't a known root."""
    if not _step_journal_needs_migration(path, RENAMED_COMMANDS):
        return
    if not migrate_paths([path]).rewritten and _step_journal_needs_migration(
        path, RENAMED_COMMANDS
    ):
        from wgsextract_cli.core.utils import WGSExtractError

        raise WGSExtractError(
            f"Could not migrate step journal {path}. Check for another writer or "
            "a read-only journal and run 'wgsextract library migrate' to retry."
        )


@contextlib.contextmanager
def _acquire_jobs_dir_lock(jobs_dir: Path) -> Iterator[bool]:
    """Hold ``jobs_dir/owner.guard`` across migration when ``jobs_dir`` exists.

    Fails closed (yields ``False``) if ``jobs_dir`` or ``owner.guard`` is a
    symlink, if ``jobs_dir`` is not a directory, or if acquiring the lock fails
    with ``OSError``. Only yields ``True`` when ``jobs_dir`` does not exist or
    ``owner.guard`` was genuinely locked via ``try_local_lock``.
    """
    guard = jobs_dir / "owner.guard"
    with contextlib.ExitStack() as stack:
        acquired = False
        try:
            if jobs_dir.is_symlink():
                acquired = False
            elif not jobs_dir.exists():
                acquired = True
            elif jobs_dir.is_dir() and not guard.is_symlink():
                if not guard.exists():
                    with contextlib.suppress(FileExistsError):
                        os.close(
                            os.open(guard, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o666)
                        )
                if not guard.is_symlink():
                    from wgsextract_cli.core.file_lock import try_local_lock

                    acquired = stack.enter_context(try_local_lock(guard))
        except OSError:
            acquired = False
        yield acquired


def _append_local_root(
    target: list[Path],
    raw: str | os.PathLike[str],
    *,
    warn_on_network: bool = False,
) -> None:
    """Append ``raw`` as a local ``Path`` only if it is not a UNC/device path."""
    if _is_network_root(raw):
        if warn_on_network:
            logging.warning(
                "Skipping network/device path during command-name migration: %s",
                os.fspath(raw),
            )
        return
    target.append(Path(os.path.expanduser(os.fspath(raw))))


def _resolve_jobs_dir(resolved_state: Path, jobs_dir: Path | None) -> Path:
    if jobs_dir is not None:
        return Path(os.path.expanduser(os.fspath(jobs_dir)))
    return resolved_state / "server" / "jobs"


def _derive_isolated_state_dir(
    *,
    state_dir: Path | None,
    jobs_dir: Path | None,
    workspace_dir: Path | None,
) -> Path | None:
    """Resolve the authoritative state directory for isolated mode.

    Matches Go's ``ResolveMigrationStateDir`` 1:1:
    - explicit ``state_dir`` wins;
    - ``<state>/server/jobs`` resolves to ``<state>``;
    - any other ``jobs_dir`` resolves to ``jobs_dir.parent``;
    - otherwise explicit ``workspace_dir``.
    Returns ``None`` when none of those were supplied (never falls back to
    ambient ``state_directory()``).
    """
    if state_dir is not None:
        return Path(os.path.expanduser(os.fspath(state_dir)))
    if jobs_dir is not None:
        expanded = Path(os.path.expanduser(os.fspath(jobs_dir)))
        parent = expanded.parent
        if (
            expanded.name == "jobs"
            and parent.name == "server"
            and parent.parent != parent
        ):
            return parent.parent
        return parent
    if workspace_dir is not None:
        return Path(os.path.expanduser(os.fspath(workspace_dir)))
    return None


def _distinct_canonical_jobs_stores(
    *,
    resolved_state: Path,
    resolved_jobs_dir: Path,
    workspace_dir: Path | None,
    include_ambient_roots: bool,
) -> list[Path]:
    """Return canonical ``<state>/server/jobs`` and ``<workspace>/server/jobs``
    paths whose resolved location is distinct from ``resolved_jobs_dir``."""
    jobs_resolved = _resolve_exclude_path(resolved_jobs_dir, keep_missing=True)
    jobs_key = _path_parts(jobs_resolved) if jobs_resolved is not None else None
    candidates: list[Path] = [resolved_state / "server" / "jobs"]
    if workspace_dir is not None:
        if not _is_network_root(workspace_dir):
            candidates.append(
                Path(os.path.expanduser(os.fspath(workspace_dir))) / "server" / "jobs"
            )
    elif include_ambient_roots:
        from wgsextract_cli.core.users_workspace import users_workspace

        with contextlib.suppress(OSError):
            ws = users_workspace()
            if not _is_network_root(ws):
                candidates.append(ws / "server" / "jobs")

    distinct: list[Path] = []
    seen: set[tuple[str, ...]] = set()
    for candidate in candidates:
        resolved_candidate = _resolve_exclude_path(candidate, keep_missing=True)
        if resolved_candidate is None:
            continue
        key = _path_parts(resolved_candidate)
        if key == jobs_key or key in seen:
            continue
        seen.add(key)
        distinct.append(candidate)
    return distinct


def _reserved_non_jobs_excludes(
    *,
    resolved_state: Path,
    resolved_jobs_dir: Path,
    workspace_dir: Path | None,
    include_ambient_roots: bool,
) -> list[Path]:
    """Reserved jobs-store paths excluded from unlocked walks even when absent."""
    out: list[Path] = []
    if not _is_network_root(resolved_jobs_dir):
        out.append(resolved_jobs_dir)
    out.extend(
        _distinct_canonical_jobs_stores(
            resolved_state=resolved_state,
            resolved_jobs_dir=resolved_jobs_dir,
            workspace_dir=workspace_dir,
            include_ambient_roots=include_ambient_roots,
        )
    )
    return out


_ISOLATED_CONFIG_STRING_KEYS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("mygenomes_library", ("dataset_library", "genome_library", "genomes")),
    ("output_directory", ("outdir",)),
    ("reference_library", ("reflib",)),
    ("reference_genome_library", ()),
    ("temp_directory", ()),
)


def _read_regular_file_bytes(
    path: Path, *, max_bytes: int = _MAX_MIGRATION_METADATA_BYTES
) -> bytes | None:
    """Read a regular non-symlink file without following symlinks or blocking on FIFOs."""
    try:
        linfo = os.lstat(path)
    except OSError:
        return None
    if (
        stat.S_ISLNK(linfo.st_mode)
        or is_reparse_link(linfo)
        or not stat.S_ISREG(linfo.st_mode)
        or linfo.st_size > max_bytes
    ):
        return None

    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    stream = None
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_size > max_bytes:
            return None
        if os.name != "nt" and not os.path.samestat(linfo, opened):
            return None
        if os.name == "nt" and linfo.st_ino and opened.st_ino != linfo.st_ino:
            return None
        stream = os.fdopen(fd, "rb")
        fd = -1
        raw = stream.read(max_bytes + 1)
    except OSError:
        return None
    finally:
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()
        elif fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
    if len(raw) > max_bytes:
        return None
    return raw


def _read_isolated_config_values(config_path: Path) -> dict[str, Any]:
    """Read ONLY migration root/exclude settings from ``config_path`` without
    layering ambient user or machine-wide defaults. Matches Go's
    ``readMigrationConfig`` 1:1."""
    expanded = Path(os.path.expanduser(os.fspath(config_path)))
    raw = _read_regular_file_bytes(expanded)
    if raw is None:
        return {}
    try:
        doc = tomllib.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {}
    if not isinstance(doc, dict):
        return {}

    values: dict[str, Any] = {}
    for canonical, aliases in _ISOLATED_CONFIG_STRING_KEYS:
        chosen = ""
        if canonical in doc:
            raw_val = doc[canonical]
            if isinstance(raw_val, str):
                chosen = raw_val.strip()
        else:
            for alias in aliases:
                if alias in doc:
                    raw_val = doc[alias]
                    if isinstance(raw_val, str):
                        chosen = raw_val.strip()
                    break
        if chosen:
            values[canonical] = chosen

    raw_allowed = doc.get("server_allowed_paths")
    if isinstance(raw_allowed, str):
        if raw_allowed.strip():
            values["server_allowed_paths"] = [raw_allowed.strip()]
    elif isinstance(raw_allowed, list):
        allowed_list = [
            item.strip()
            for item in raw_allowed
            if isinstance(item, str) and item.strip()
        ]
        if allowed_list:
            values["server_allowed_paths"] = allowed_list
    return values


def _default_targets(
    *,
    library: Path | None = None,
    extra_roots: Sequence[Path] = (),
    exclude_dirs: Sequence[Path] = (),
    state_dir: Path | None = None,
    jobs_dir: Path | None = None,
    workspace_dir: Path | None = None,
    include_ambient_roots: bool = True,
    warn_network_explicit: bool = False,
) -> tuple[list[Path], list[Path], list[Path], Path]:
    from wgsextract_cli.core.config import (
        configured_mygenomes_library,
        ensure_settings_loaded,
        mygenomes_library,
        settings,
    )
    from wgsextract_cli.core.last_run import state_directory
    from wgsextract_cli.core.users_workspace import users_workspace

    ensure_settings_loaded()
    configured_roots: list[Path] = []
    optional_roots: list[Path] = []

    if library is not None:
        _append_local_root(
            configured_roots, library, warn_on_network=warn_network_explicit
        )
    elif explicit_lib := configured_mygenomes_library():
        _append_local_root(configured_roots, explicit_lib)
    elif include_ambient_roots and (fallback_lib := mygenomes_library()):
        _append_local_root(optional_roots, fallback_lib)

    if outdir := settings.get("output_directory"):
        _append_local_root(configured_roots, str(outdir))

    allowed = settings.get("server_allowed_paths") or []
    if isinstance(allowed, str):
        allowed = [allowed]
    for raw_allowed in allowed:
        if isinstance(raw_allowed, str) and raw_allowed.strip():
            _append_local_root(configured_roots, raw_allowed)

    for extra in extra_roots:
        _append_local_root(
            configured_roots, extra, warn_on_network=warn_network_explicit
        )

    if workspace_dir is not None:
        if not _is_network_root(workspace_dir):
            expanded_ws = Path(os.path.expanduser(os.fspath(workspace_dir)))
            try:
                if expanded_ws.is_dir():
                    optional_roots.append(expanded_ws)
            except OSError as exc:
                logging.warning(
                    "Skipping inaccessible workspace %s during migration: %s",
                    workspace_dir,
                    exc,
                )
        elif warn_network_explicit:
            logging.warning(
                "Skipping network/device path during command-name migration: %s",
                os.fspath(workspace_dir),
            )
    elif include_ambient_roots:
        try:
            workspace = users_workspace()
            if not _is_network_root(workspace) and workspace.is_dir():
                optional_roots.append(workspace)
        except OSError as exc:
            logging.warning(
                "Skipping inaccessible users workspace during migration: %s", exc
            )

    resolved_state = state_dir or state_directory()
    resolved_jobs_dir = _resolve_jobs_dir(resolved_state, jobs_dir)
    if jobs_dir is not None and _is_network_root(jobs_dir):
        if warn_network_explicit:
            logging.warning(
                "Skipping network/device path during command-name migration: %s",
                os.fspath(jobs_dir),
            )
    else:
        _append_local_root(optional_roots, resolved_jobs_dir)
    for candidate in (
        resolved_state / "last-run.json",
        resolved_state / "last-failed-run.json",
    ):
        _append_local_root(optional_roots, candidate)

    excludes: list[Path] = []
    for key in ("reference_library", "reference_genome_library", "temp_directory"):
        if value := settings.get(key):
            _append_local_root(excludes, str(value))
    for excl in exclude_dirs:
        _append_local_root(excludes, excl, warn_on_network=warn_network_explicit)
    return configured_roots, optional_roots, excludes, resolved_jobs_dir


def marker_path(state_dir: Path | None = None) -> Path:
    from wgsextract_cli.core.last_run import state_directory

    return (state_dir or state_directory()) / MARKER_FILENAME


class SavedDataError(WGSExtractError):
    """This release must not write to the saved data."""


class NewerDataError(SavedDataError):
    """The saved data was migrated by a later release than this one."""


class UnreadableMarkerError(SavedDataError):
    """A marker exists but doesn't say which release migrated the data."""


def _marker_bytes(path: Path) -> bytes | None:
    """The marker's content, or None only if there is no such file.

    Retries, because another process replacing the file looks like a failed read."""
    from wgsextract_cli.core.dataless_io import OnlineOnlyError

    for attempt in range(_MARKER_READ_ATTEMPTS):
        if attempt:
            time.sleep(0.05)
        try:
            return _read_anchored_marker(path)
        except OnlineOnlyError:
            raise _unreadable_marker(
                path, "it is stored online only; download it first"
            ) from None
        except (OSError, ValueError, RuntimeError):
            continue
    raise _unreadable_marker(path, "not a readable file, or too large")


def _read_anchored_marker(path: Path) -> bytes | None:
    """Resolve the marker's folder once, then open that path from the drive root
    without following links, so a link swapped in for a parent can't redirect the
    read. The marker itself is never followed. None if there is no such file."""
    from wgsextract_cli.core.folder_scope import (
        open_anchored_root_fd,
        supports_safe_dir_fd_links,
    )

    try:
        root = path.parent.resolve(strict=True)
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not root.is_dir():
        return None
    if sys.platform == "win32":
        from wgsextract_cli.core.windows_no_reparse import (
            on_local_drive,
            open_windows_viewer,
        )

        if on_local_drive(root):
            try:
                with open_windows_viewer(
                    root,
                    (path.name,),
                    share_write=True,
                    share_delete=True,
                    check_offline=True,
                ) as stream:
                    return _bounded_marker(stream, path)
            except FileNotFoundError:
                return None
    if sys.platform == "win32" or not supports_safe_dir_fd_links():
        # Windows can't open network folders component by component.
        anchored = root / path.name
        try:
            os.lstat(anchored)
        except (FileNotFoundError, NotADirectoryError):
            return None
        # Any other error (access denied, network failure) must refuse writes,
        # never read as "no marker".
        raw = _read_regular_file_bytes(anchored, max_bytes=_MAX_MARKER_READ_BYTES)
        if raw is None:
            raise OSError(f"Not a readable file: {path}")
        return raw
    folder = open_anchored_root_fd(root)
    assert folder is not None
    try:
        try:
            info = os.stat(path.name, dir_fd=folder, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"Not a regular file: {path}")
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder
        )
        with os.fdopen(fd, "rb") as stream:
            return _bounded_marker(stream, path)
    finally:
        os.close(folder)


def _bounded_marker(stream: BinaryIO, path: Path) -> bytes:
    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        raise OSError(f"Not a regular file: {path}")
    raw = stream.read(_MAX_MARKER_READ_BYTES + 1)
    if len(raw) > _MAX_MARKER_READ_BYTES:
        raise OSError(f"Too large: {path}")
    return raw


def _unreadable_marker(path: Path, reason: str) -> UnreadableMarkerError:
    return UnreadableMarkerError(
        f"Cannot tell which WGS Extract version last updated this data, so nothing "
        f"was changed: {path} can't be read ({reason}). Restore the file from a "
        "backup. If you have never used a newer WGS Extract with this folder, you "
        "can delete the file instead."
    )


def _stored_marker(path: Path) -> dict[str, Any] | None:
    """The marker or in-progress record at ``path``, whichever version wrote it;
    None only if there is no such file.

    Raises ``SavedDataError`` for a later version or a file that can't be read:
    this release can't tell what changed, so nothing may be written."""
    raw = _marker_bytes(path)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _unreadable_marker(path, "damaged") from None
    if (
        not isinstance(data, dict)
        or data.get("schema") != MARKER_SCHEMA
        or type(data.get("version")) is not int
    ):
        raise _unreadable_marker(path, "damaged")
    if data["version"] > MIGRATION_VERSION:
        raise NewerDataError(
            f"This data was written by a newer WGS Extract (data version "
            f"{data['version']}; this version supports up to "
            f"{MIGRATION_VERSION}). Update WGS Extract to use it: {path.parent}"
        )
    return data


def _read_marker(path: Path) -> dict[str, Any] | None:
    """The marker, if this version's migration wrote it."""
    marker = _stored_marker(path)
    return marker if marker and marker["version"] == MIGRATION_VERSION else None


def refuse_newer_data(state_dir: Path | None = None) -> None:
    """Raise ``SavedDataError`` if a later release migrated, or began migrating,
    the data this state folder tracks, or if that can't be told. Reads only.

    Every process that can write saved data calls this before its first write."""
    marker = marker_path(state_dir)
    for path in (marker, _in_progress_path(marker)):
        _stored_marker(path)


def _marker_strings(marker: Mapping[str, Any] | None, key: str) -> set[str]:
    raw = marker.get(key) if marker else None
    return (
        {item for item in raw if isinstance(item, str) and item}
        if isinstance(raw, list)
        else set()
    )


def _marker_root_targets(marker: Mapping[str, Any] | None) -> dict[str, str]:
    raw = marker.get("checked_root_targets") if marker else None
    if not isinstance(raw, dict):
        return {}
    return {
        k: v
        for k, v in raw.items()
        if isinstance(k, str) and k and isinstance(v, str) and v
    }


def _marker_pending_cohort_repairs(
    marker: Mapping[str, Any] | None,
) -> dict[str, dict[str, str]]:
    raw = marker.get("pending_cohort_repairs") if marker else None
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for root, raw_digests in raw.items():
        if not isinstance(root, str) or not root or not isinstance(raw_digests, dict):
            continue
        valid = {
            k: v
            for k, v in raw_digests.items()
            if isinstance(k, str)
            and isinstance(v, str)
            and _HEX64_RX.fullmatch(k) is not None
            and _HEX64_RX.fullmatch(v) is not None
        }
        if valid:
            out[root] = valid
    return out


def _anchor_root(raw: str | os.PathLike[str]) -> str:
    """Normalize a local root spelling anchored to cwd without resolving symlinks."""
    return os.path.normpath(os.path.abspath(os.path.expanduser(os.fspath(raw))))


def _is_root_recorded(
    raw: str | os.PathLike[str],
    migrated_roots: set[str],
    checked_root_targets: Mapping[str, str],
    pending_cohort_repairs: Mapping[str, Mapping[str, str]] = MappingProxyType({}),
) -> bool:
    """Whether ``raw`` resolves to an already-migrated root.

    Every checked root is resolved with ``os.path.realpath(..., strict=True)``
    so retargeting a symlink or replacing an ordinary root (or its ancestor)
    with a symlink invalidates the lock-free fast path. Relative roots are
    anchored to the current working directory.
    """
    anchored = _anchor_root(raw)
    recorded_target = checked_root_targets.get(anchored)
    expected = recorded_target if recorded_target is not None else anchored
    if expected not in migrated_roots:
        return False
    if pending_cohort_repairs.get(expected):
        return False
    try:
        actual = os.path.realpath(anchored, strict=True)
    except OSError:
        return False
    return actual == expected


def _updated_checked_root_targets(
    prior: Mapping[str, str],
    *,
    migrated_roots: set[str],
    roots: Sequence[Path],
    excludes: Collection[PurePath],
    jobs_dir: Path,
    jobs_resolved: Path | None,
) -> dict[str, str]:
    updated = {k: v for k, v in prior.items() if v in migrated_roots}
    for root in roots:
        if _is_network_root(root):
            continue
        resolved = _resolve_root(root, excludes)
        if resolved is None or str(resolved) not in migrated_roots:
            continue
        anchored = _anchor_root(root)
        if anchored != str(resolved):
            updated[anchored] = str(resolved)
        else:
            updated.pop(anchored, None)
    if jobs_resolved is not None and str(jobs_resolved) in migrated_roots:
        anchored_jobs = _anchor_root(jobs_dir)
        if anchored_jobs != str(jobs_resolved):
            updated[anchored_jobs] = str(jobs_resolved)
        else:
            updated.pop(anchored_jobs, None)
    return updated


def _in_progress_path(marker: Path) -> Path:
    return marker.with_name(IN_PROGRESS_FILENAME)


def _read_in_progress_roots(path: Path) -> set[str] | None:
    """Read roots from an interrupted rewrite marker, or None if unreadable."""
    data = _stored_marker(path)
    if (
        isinstance(data, dict)
        and data.get("schema") == MARKER_SCHEMA
        and isinstance(data.get("roots"), list)
        and all(isinstance(item, str) and item for item in data["roots"])
    ):
        return set(data["roots"])
    return None


def _write_in_progress(
    path: Path,
    *,
    roots: Sequence[str],
    incremental: bool,
) -> bool:
    payload: dict[str, Any] = {
        "schema": MARKER_SCHEMA,
        "version": MIGRATION_VERSION,
        "pid": os.getpid(),
        "started": datetime.now(timezone.utc).isoformat(),
        "incremental": incremental,
        "roots": sorted(set(roots)),
    }
    encoded = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        from wgsextract_cli.core.atomic_output import atomic_write

        atomic_write(path, encoded)
        return True
    except OSError as exc:
        logging.warning(
            "Could not write command migration in-progress marker %s: %s", path, exc
        )
        return False


def _update_marker_checked_targets(
    path: Path,
    existing: Mapping[str, Any],
    checked_root_targets: Mapping[str, str],
) -> None:
    payload = dict(existing)
    if checked_root_targets:
        payload["checked_root_targets"] = dict(sorted(checked_root_targets.items()))
    else:
        payload.pop("checked_root_targets", None)
    encoded = _encode_marker(payload)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        from wgsextract_cli.core.atomic_output import atomic_write

        atomic_write(path, encoded)
    except OSError as exc:
        logging.warning("Could not update command migration marker %s: %s", path, exc)


def _newest(digests: Mapping[str, str], limit: int) -> dict[str, str]:
    """The last ``limit`` entries; digests are kept oldest first."""
    return dict(itertools.islice(digests.items(), max(0, len(digests) - limit), None))


def _encode_marker(payload: Mapping[str, Any]) -> bytes:
    """The marker as JSON, small enough for every release to read.

    Its history grows with each migration, so only the newest part is kept. If
    long paths still make it too large, whole optional parts go: a folder no
    longer listed as migrated is only scanned again."""
    bounded = dict(payload)
    bounded["skipped_files"] = list(bounded.get("skipped_files") or ())[
        :_MAX_MARKER_SKIPPED_FILES
    ]
    digests = bounded.get("migrated_digests") or {}
    if len(digests) > _MAX_MARKER_DIGESTS:
        bounded["migrated_digests"] = _newest(digests, _MAX_MARKER_DIGESTS)
        logging.warning(
            "Kept the newest %d of %d result checksums changed by command-name "
            "migration. A cohort that still names an older result may need that "
            "result added again.",
            _MAX_MARKER_DIGESTS,
            len(digests),
        )
    if pending := bounded.get("pending_cohort_repairs"):
        # Every folder keeps an entry, so it is still repaired when it returns;
        # migrated_digests supplies the rest.
        share = max(1, _MAX_MARKER_DIGESTS // len(pending))
        bounded["pending_cohort_repairs"] = {
            root: _newest(owed, share) for root, owed in pending.items()
        }
    for optional in (
        None,
        "skipped_files",
        "checked_root_targets",
        "pending_cohort_repairs",
        "migrated_digests",
        "migrated_roots",
        "missing_roots",
    ):
        if optional is not None:
            bounded.pop(optional, None)
            logging.warning(
                "The command-name migration record is too large; left out %s.", optional
            )
        encoded = (json.dumps(bounded, indent=2) + "\n").encode("utf-8")
        if len(encoded) <= _MAX_MARKER_WRITE_BYTES:
            break
    return encoded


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


def _digest_journal_path(marker: Path) -> Path:
    return marker.with_name(DIGEST_JOURNAL_FILENAME)


def _read_digest_journal(path: Path) -> dict[str, str]:
    """Recover pre-rewrite digest transitions written before an interrupted pass."""
    digests: dict[str, str] = {}
    try:
        raw = path.read_bytes()
    except OSError:
        return digests
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        old_sha, new_sha = entry.get("old"), entry.get("new")
        if (
            isinstance(old_sha, str)
            and isinstance(new_sha, str)
            and _HEX64_RX.fullmatch(old_sha) is not None
            and _HEX64_RX.fullmatch(new_sha) is not None
        ):
            digests[old_sha] = new_sha
    return digests


def _append_digest_journal(path: Path, old_sha: str, new_sha: str) -> None:
    """Persist one digest transition to disk before replacing the manifest."""
    line = json.dumps({"old": old_sha, "new": new_sha}) + "\n"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        logging.warning(
            "Could not append command migration digest journal %s: %s", path, exc
        )
        raise


def _write_marker(
    path: Path,
    summary: MigrationSummary,
    *,
    migrated_roots: Sequence[str],
    checked_root_targets: Mapping[str, str] = MappingProxyType({}),
    skipped_files: Sequence[str],
    missing_roots: Sequence[str],
    migrated_digests: Mapping[str, str],
    pending_cohort_repairs: Mapping[str, Mapping[str, str]] = MappingProxyType({}),
) -> bool:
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
    if checked_root_targets:
        payload["checked_root_targets"] = dict(sorted(checked_root_targets.items()))
    if migrated_digests:
        payload["migrated_digests"] = dict(migrated_digests)
    if pending_cohort_repairs:
        normalized_pending = {
            root: digests
            for root, digests in sorted(pending_cohort_repairs.items())
            if digests
        }
        if normalized_pending:
            payload["pending_cohort_repairs"] = normalized_pending
    encoded = _encode_marker(payload)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        from wgsextract_cli.core.atomic_output import atomic_write

        atomic_write(path, encoded)
        return True
    except OSError as exc:
        logging.warning("Could not write command migration marker %s: %s", path, exc)
        return False


def _log_summary(summary: MigrationSummary) -> None:
    log = (
        logging.info
        if (summary.rewritten or summary.skipped or summary.skipped_roots)
        else logging.debug
    )
    skipped_roots_note = (
        f", skipped {len(summary.skipped_roots)} locked folder(s)"
        if summary.skipped_roots
        else ""
    )
    log(
        "Command-name migration (v%d): scanned %d file(s), "
        "rewrote %d, left %d unchanged, skipped %d%s.",
        summary.version,
        summary.scanned,
        summary.rewritten,
        summary.unchanged,
        summary.skipped,
        skipped_roots_note,
    )
    if summary.skipped_files:
        logging.warning(
            "Command-name migration skipped %d file(s) (read-only, unreadable or "
            "checksum-protected); resolve them and run 'wgsextract library migrate'.",
            len(summary.skipped_files),
        )
    if summary.missing_roots:
        logging.warning(
            "Command-name migration could not reach %d configured folder(s) (%s); "
            "once available, run 'wgsextract library migrate'.",
            len(summary.missing_roots),
            ", ".join(summary.missing_roots),
        )


def _partition_targets(
    configured_roots: Sequence[Path],
    optional_roots: Sequence[Path],
    excludes: Sequence[Path],
    *,
    reserved_excludes: Sequence[Path] = (),
    already_migrated: set[str] | None = None,
) -> tuple[list[Path], tuple[str, ...]]:
    excluded = _resolved_excludes(excludes, reserved_exclude_dirs=reserved_excludes)
    selected: list[Path] = []
    seen: set[tuple[str, ...]] = set()
    missing: list[str] = []

    for root, record_missing in (
        *((r, True) for r in configured_roots),
        *((r, False) for r in optional_roots),
    ):
        if _is_network_root(root):
            continue
        try:
            exists = root.exists()
        except OSError:
            exists = False
        if not exists:
            if record_missing:
                missing.append(str(root))
            continue
        resolved = _resolve_root(root, excluded)
        if resolved is None:
            continue
        resolved_key = _path_parts(resolved)
        if resolved_key in seen:
            continue
        if already_migrated is not None and str(resolved) in already_migrated:
            continue
        seen.add(resolved_key)
        selected.append(root)
    return selected, tuple(dict.fromkeys(missing))


def _merge_summaries(
    summaries: Sequence[MigrationSummary],
    *,
    version: int,
    missing_roots: tuple[str, ...],
    skipped_roots: tuple[str, ...],
) -> MigrationSummary:
    return MigrationSummary(
        version=version,
        scanned=sum(item.scanned for item in summaries),
        rewritten=sum(item.rewritten for item in summaries),
        unchanged=sum(item.unchanged for item in summaries),
        skipped=sum(item.skipped for item in summaries),
        roots=tuple(dict.fromkeys(r for item in summaries for r in item.roots)),
        skipped_files=tuple(
            dict.fromkeys(f for item in summaries for f in item.skipped_files)
        ),
        missing_roots=missing_roots,
        skipped_roots=tuple(
            dict.fromkeys(
                (*skipped_roots, *(r for item in summaries for r in item.skipped_roots))
            )
        ),
    )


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
                "to finish and run 'wgsextract library migrate' if needed."
            ) from None
        yield


def _migrate_jobs_pass(
    *,
    jobs_dir: Path,
    jobs_resolved: Path,
    excludes: Sequence[Path],
    reserved_excludes: Sequence[Path] = (),
    prior_digests: Mapping[str, str],
) -> tuple[MigrationSummary | None, dict[str, str], str | None]:
    """Migrate ``jobs_dir`` under ``owner.guard``, releasing the lock immediately after."""
    if jobs_dir.is_symlink():
        logging.warning(
            "Skipping symlinked jobs directory %s during command-name migration; "
            "refusing to rewrite a symlinked jobs store without owner.guard.",
            jobs_dir,
        )
        return None, {}, str(jobs_resolved)
    # Drop reserved stores that are ancestors of (or equal to) jobs_resolved so a
    # nested custom --jobs-dir (e.g. <ws>/server/jobs/profile-a) is not excluded
    # from its own Pass 1 migration after acquiring its own owner.guard, while
    # sibling/child reserved stores remain excluded.
    jobs_resolved_parts = _path_parts(jobs_resolved)
    effective_reserved_excludes: list[Path] = []
    for candidate in reserved_excludes:
        resolved_candidate = _resolve_exclude_path(candidate, keep_missing=True)
        if resolved_candidate is None:
            continue
        cand_parts = _path_parts(resolved_candidate)
        if (
            len(cand_parts) <= len(jobs_resolved_parts)
            and jobs_resolved_parts[: len(cand_parts)] == cand_parts
        ):
            continue
        effective_reserved_excludes.append(candidate)
    with _acquire_jobs_dir_lock(jobs_dir) as locked:
        if locked:
            summary, digests, _, _ = _migrate_paths_with_digests(
                [jobs_dir],
                version=MIGRATION_VERSION,
                renamed_commands=RENAMED_COMMANDS,
                renamed_ops=RENAMED_OPS,
                exclude_dirs=excludes,
                reserved_exclude_dirs=effective_reserved_excludes,
                skip_guarded_subdirs=True,
                allow_guarded_roots=(jobs_resolved,),
                prior_digests=prior_digests,
            )
            return summary, digests, None
    guard = jobs_dir / "owner.guard"
    if guard.is_symlink():
        logging.warning(
            "Skipping %s during command-name migration because its lock file %s "
            "is a symlink.",
            jobs_dir,
            guard,
        )
    else:
        logging.info(
            "Skipping %s during command-name migration because a wgsextract "
            "server holds its lock; stop the server and run 'wgsextract "
            "library migrate' if old job records remain.",
            jobs_dir,
        )
    return None, {}, str(jobs_resolved)


def _is_migration_current_lock_free(
    marker: Path,
    *,
    extra_roots: Sequence[Path],
    state_dir: Path | None,
    jobs_dir: Path | None = None,
    workspace_dir: Path | None = None,
    include_ambient_roots: bool = True,
) -> bool:
    """Lock-free startup check: True when the marker is already at
    ``MIGRATION_VERSION``, no active rewrite pass, journal or previously
    missing roots remain, and every configured root still resolves to an
    already-migrated destination without walking roots or acquiring the lock."""
    existing = _read_marker(marker)
    if existing is None:
        return False
    if _in_progress_path(marker).exists():
        return False
    if _digest_journal_path(marker).exists():
        return False
    if _marker_strings(existing, "missing_roots"):
        return False

    migrated_roots = _marker_strings(existing, "migrated_roots")
    checked_root_targets = _marker_root_targets(existing)
    pending_cohort_repairs = _marker_pending_cohort_repairs(existing)

    from wgsextract_cli.core.config import (
        configured_mygenomes_library,
        ensure_settings_loaded,
        mygenomes_library,
        settings,
    )
    from wgsextract_cli.core.last_run import state_directory
    from wgsextract_cli.core.users_workspace import users_workspace

    ensure_settings_loaded()

    configured_raw: list[str | os.PathLike[str]] = []
    explicit_lib = configured_mygenomes_library()
    if explicit_lib:
        configured_raw.append(explicit_lib)
    if outdir := settings.get("output_directory"):
        configured_raw.append(str(outdir))
    allowed = settings.get("server_allowed_paths") or []
    if isinstance(allowed, str):
        allowed = [allowed]
    for raw_allowed in allowed:
        if isinstance(raw_allowed, str) and raw_allowed.strip():
            configured_raw.append(raw_allowed)
    configured_raw.extend(extra_roots)

    for raw in configured_raw:
        if _is_network_root(raw):
            continue
        if not _is_root_recorded(
            raw, migrated_roots, checked_root_targets, pending_cohort_repairs
        ):
            return False

    # Optional state/workspace roots: skip stat when already recorded; if not
    # recorded yet, only trigger locked migration when they now exist on disk.
    resolved_state = state_dir or state_directory()
    resolved_jobs_dir = _resolve_jobs_dir(resolved_state, jobs_dir)
    state_candidates: list[Path] = [
        resolved_jobs_dir,
        resolved_state / "last-run.json",
        resolved_state / "last-failed-run.json",
    ]
    for candidate in state_candidates:
        if _is_network_root(candidate):
            continue
        if _is_root_recorded(
            candidate, migrated_roots, checked_root_targets, pending_cohort_repairs
        ):
            continue
        expanded_path = Path(os.path.expanduser(os.fspath(candidate)))
        try:
            if expanded_path.exists():
                return False
        except OSError:
            continue

    if workspace_dir is not None:
        if not _is_network_root(workspace_dir) and not _is_root_recorded(
            workspace_dir,
            migrated_roots,
            checked_root_targets,
            pending_cohort_repairs,
        ):
            expanded_ws = Path(os.path.expanduser(os.fspath(workspace_dir)))
            try:
                if expanded_ws.is_dir():
                    return False
            except OSError:
                pass
    elif include_ambient_roots:
        try:
            workspace = users_workspace()
            if not _is_network_root(workspace) and not _is_root_recorded(
                workspace,
                migrated_roots,
                checked_root_targets,
                pending_cohort_repairs,
            ):
                if workspace.is_dir():
                    return False
        except OSError:
            pass

    if include_ambient_roots and not explicit_lib:
        fallback_lib = mygenomes_library()
        if fallback_lib and not _is_network_root(fallback_lib):
            if not _is_root_recorded(
                fallback_lib,
                migrated_roots,
                checked_root_targets,
                pending_cohort_repairs,
            ):
                fallback_path = Path(os.path.expanduser(fallback_lib))
                try:
                    if fallback_path.exists():
                        return False
                except OSError:
                    pass

    return True


def _run_migration_locked(
    *,
    marker: Path,
    library: Path | None,
    extra_roots: Sequence[Path],
    exclude_dirs: Sequence[Path],
    state_dir: Path | None,
    jobs_dir: Path | None,
    workspace_dir: Path | None,
    include_ambient_roots: bool,
    incremental: bool,
) -> MigrationSummary | None:
    refuse_newer_data(marker.parent)
    existing = _read_marker(marker)
    # An older version's marker doesn't mean its folders are done, but its digest
    # changes and unfinished cohort repairs still apply.
    recorded = _stored_marker(marker)
    in_progress = _in_progress_path(marker)
    had_in_progress = in_progress.exists()
    interrupted_roots = (
        _read_in_progress_roots(in_progress) if had_in_progress else set()
    )
    journal = _digest_journal_path(marker)
    journal_digests = _read_digest_journal(journal)
    already_migrated = _marker_strings(existing, "migrated_roots")
    effective_already_migrated = (
        set() if interrupted_roots is None else already_migrated - interrupted_roots
    )
    prior_checked_targets = _marker_root_targets(existing) if incremental else {}
    prior_skipped = _marker_strings(existing, "skipped_files") if incremental else set()
    known_roots = _marker_strings(recorded, "migrated_roots")
    prior_pending_repairs = _marker_pending_cohort_repairs(recorded)
    prior_digests = {**_marker_digests(recorded), **journal_digests}

    from wgsextract_cli.core.last_run import state_directory

    resolved_state = state_dir or state_directory()
    configured_roots, optional_roots, excludes, resolved_jobs_dir = _default_targets(
        library=library,
        extra_roots=extra_roots,
        exclude_dirs=exclude_dirs,
        state_dir=resolved_state,
        jobs_dir=jobs_dir,
        workspace_dir=workspace_dir,
        include_ambient_roots=include_ambient_roots,
        warn_network_explicit=not incremental,
    )
    jobs_resolved = _resolve_root(resolved_jobs_dir, _resolved_excludes(excludes))
    needs_jobs = jobs_resolved is not None and not (
        incremental
        and existing is not None
        and str(jobs_resolved) in effective_already_migrated
    )

    jobs_pass_reserved_excludes = _distinct_canonical_jobs_stores(
        resolved_state=resolved_state,
        resolved_jobs_dir=resolved_jobs_dir,
        workspace_dir=workspace_dir,
        include_ambient_roots=include_ambient_roots,
    )
    other_reserved_excludes = _reserved_non_jobs_excludes(
        resolved_state=resolved_state,
        resolved_jobs_dir=resolved_jobs_dir,
        workspace_dir=workspace_dir,
        include_ambient_roots=include_ambient_roots,
    )
    targets, missing_roots = _partition_targets(
        configured_roots,
        optional_roots,
        excludes,
        reserved_excludes=other_reserved_excludes,
        already_migrated=effective_already_migrated
        if (incremental and existing is not None)
        else None,
    )
    resolved_other_excludes = _resolved_excludes(
        excludes, reserved_exclude_dirs=other_reserved_excludes
    )
    resolved_reserved_non_jobs = _resolved_excludes(
        (), reserved_exclude_dirs=other_reserved_excludes
    )
    requested_scope: set[str] | None = None
    if not include_ambient_roots:
        requested_scope = set()
        for root in (*configured_roots, *optional_roots):
            resolved_root = _resolve_root(root, resolved_other_excludes)
            if resolved_root is not None:
                requested_scope.add(str(resolved_root))

    if requested_scope is not None:
        pending_in_scope = {
            r: d for r, d in prior_pending_repairs.items() if r in requested_scope
        }
        pending_out_of_scope = {
            r: d for r, d in prior_pending_repairs.items() if r not in requested_scope
        }
    else:
        pending_in_scope = {
            r: d
            for r, d in prior_pending_repairs.items()
            if not _is_excluded(Path(r), resolved_other_excludes)
        }
        pending_out_of_scope = {
            r: d
            for r, d in prior_pending_repairs.items()
            if _is_excluded(Path(r), resolved_other_excludes)
            and not _is_excluded(Path(r), resolved_reserved_non_jobs)
        }

    for pending_digests in pending_in_scope.values():
        prior_digests.update(pending_digests)

    if (
        incremental
        and existing is not None
        and not needs_jobs
        and not targets
        and not journal_digests
        and not had_in_progress
        and not pending_in_scope
    ):
        refreshed_targets = _updated_checked_root_targets(
            prior_checked_targets,
            migrated_roots=already_migrated,
            roots=(*configured_roots, *optional_roots),
            excludes=resolved_other_excludes,
            jobs_dir=resolved_jobs_dir,
            jobs_resolved=jobs_resolved,
        )
        if refreshed_targets != prior_checked_targets:
            _update_marker_checked_targets(marker, existing, refreshed_targets)
        return None

    planned_roots: list[str] = []
    if needs_jobs and jobs_resolved is not None:
        planned_roots.append(str(jobs_resolved))
    for target in targets:
        resolved_target = _resolve_root(target, resolved_other_excludes)
        if resolved_target is not None:
            planned_roots.append(str(resolved_target))
    if pending_in_scope:
        planned_roots.extend(sorted(pending_in_scope))
    if interrupted_roots:
        planned_roots.extend(sorted(interrupted_roots))
    if not _write_in_progress(
        in_progress,
        roots=planned_roots,
        incremental=incremental,
    ):
        if incremental:
            return None
        raise WGSExtractError(
            f"Could not write command migration in-progress marker {in_progress}."
        )

    # Pass 1: migrate state/server/jobs in its own short pass holding owner.guard
    # only for that walk so a concurrently starting server isn't blocked by library walks.
    passes: list[MigrationSummary] = []
    jobs_digests: dict[str, str] = {}
    skipped_roots: list[str] = []

    if needs_jobs and jobs_resolved is not None:
        jobs_summary, jobs_digests, skipped_root = _migrate_jobs_pass(
            jobs_dir=resolved_jobs_dir,
            jobs_resolved=jobs_resolved,
            excludes=excludes,
            reserved_excludes=jobs_pass_reserved_excludes,
            prior_digests=prior_digests,
        )
        if jobs_summary is not None:
            passes.append(jobs_summary)
        if skipped_root is not None:
            skipped_roots.append(skipped_root)

    # Pass 2: migrate all non-jobs roots with jobs_dir excluded (owner.guard released).
    def _record_journal(old_sha: str, new_sha: str) -> None:
        _append_digest_journal(journal, old_sha, new_sha)

    other_digests: dict[str, str] = {}
    rewritten_by_path: dict[tuple[str, ...], tuple[str, str]] = {}
    other_skipped_cohorts: tuple[Path, ...] = ()
    if targets or (not passes and not journal_digests and not pending_in_scope):
        (
            other_summary,
            other_digests,
            rewritten_by_path,
            other_skipped_cohorts,
        ) = _migrate_paths_with_digests(
            targets,
            version=MIGRATION_VERSION,
            renamed_commands=RENAMED_COMMANDS,
            renamed_ops=RENAMED_OPS,
            exclude_dirs=excludes,
            reserved_exclude_dirs=other_reserved_excludes,
            skip_guarded_subdirs=True,
            prior_digests=prior_digests,
            missing_roots=missing_roots,
            on_before_rewrite=_record_journal,
        )
        passes.append(other_summary)

    # Pass 3: when non-jobs manifests were rewritten (now or recovered from the
    # crash journal), or when previously deferred isolated roots return into
    # scope, rescan cohort documents in eligible already-migrated roots so
    # reverse-order, interrupted-pass, and A->B->A cohort SHA-256 bindings get
    # repaired without touching out-of-scope roots during isolated runs.
    new_digests = {**journal_digests, **other_digests}
    all_digests = {**prior_digests, **jobs_digests, **other_digests}
    just_scanned = {r for item in passes for r in item.roots}
    next_pending_repairs: dict[str, dict[str, str]] = {
        r: dict(d) for r, d in pending_out_of_scope.items()
    }

    rescan_set: set[str] = set()
    if new_digests and known_roots:
        candidate_cohort_roots = (
            known_roots & requested_scope
            if requested_scope is not None
            else known_roots
        )
        rescan_set.update(candidate_cohort_roots)
    if pending_in_scope:
        rescan_set.update(pending_in_scope)

    cohort_rescan_root_strs = [
        root_str
        for root_str in sorted(rescan_set)
        if root_str not in just_scanned
        and not _is_excluded(Path(root_str), resolved_other_excludes)
    ]
    cohort_rescan_roots = [Path(root_str) for root_str in cohort_rescan_root_strs]
    failed_cohort_roots: set[str] = set()
    if cohort_rescan_roots:
        cohort_summary, failed_cohort_roots = _repair_cohorts_in_roots(
            cohort_rescan_roots,
            version=MIGRATION_VERSION,
            exclude_dirs=excludes,
            reserved_exclude_dirs=other_reserved_excludes,
            skip_guarded_subdirs=True,
            rewritten_by_path=rewritten_by_path,
            prior_digests=all_digests,
        )
        passes.append(cohort_summary)

    for skipped_cohort in other_skipped_cohorts:
        try:
            resolved_skipped = skipped_cohort.resolve()
        except OSError:
            resolved_skipped = skipped_cohort
        for root_str in just_scanned:
            if _is_excluded(resolved_skipped, (Path(root_str),)) and (
                root_str in pending_in_scope or new_digests
            ):
                failed_cohort_roots.add(root_str)

    for root_str in sorted(failed_cohort_roots):
        retained: dict[str, str] = {}
        if root_str in pending_in_scope:
            retained.update(pending_in_scope[root_str])
        if new_digests:
            retained.update(new_digests)
        if retained:
            next_pending_repairs.setdefault(root_str, {}).update(retained)

    rescanned_roots = set(cohort_rescan_root_strs) - failed_cohort_roots
    if new_digests and known_roots:
        for root_str in sorted(known_roots):
            if root_str in just_scanned or root_str in rescanned_roots:
                continue
            root_path = Path(root_str)
            # Only omit reserved jobs stores and state manifest files; keep
            # previously migrated roots even if the active config temporarily
            # excludes them (e.g. via temp_directory or reference_library) so
            # switching back repairs their cohort digests without walking them now.
            if _is_excluded(root_path, resolved_reserved_non_jobs):
                continue
            if root_path.name in {"last-run.json", "last-failed-run.json"}:
                continue
            next_pending_repairs.setdefault(root_str, {}).update(new_digests)

    summary = _merge_summaries(
        passes,
        version=MIGRATION_VERSION,
        missing_roots=missing_roots,
        skipped_roots=tuple(skipped_roots),
    )
    _log_summary(summary)
    all_migrated = effective_already_migrated | set(summary.roots)
    checked_root_targets = _updated_checked_root_targets(
        prior_checked_targets,
        migrated_roots=all_migrated,
        roots=(*configured_roots, *optional_roots),
        excludes=resolved_other_excludes,
        jobs_dir=resolved_jobs_dir,
        jobs_resolved=jobs_resolved,
    )
    if _write_marker(
        marker,
        summary,
        migrated_roots=sorted(all_migrated),
        checked_root_targets=checked_root_targets,
        skipped_files=sorted(prior_skipped | set(summary.skipped_files)),
        missing_roots=sorted(set(summary.missing_roots)),
        migrated_digests=all_digests,
        pending_cohort_repairs=next_pending_repairs,
    ):
        with contextlib.suppress(OSError):
            journal.unlink()
        with contextlib.suppress(OSError):
            in_progress.unlink()
    return summary


def _run_migration(
    *,
    library: Path | None,
    extra_roots: Sequence[Path],
    exclude_dirs: Sequence[Path] = (),
    state_dir: Path | None,
    jobs_dir: Path | None = None,
    workspace_dir: Path | None = None,
    include_ambient_roots: bool = True,
    incremental: bool,
    lock_timeout: float | None = None,
) -> MigrationSummary | None:
    from wgsextract_cli.core.utils import WGSExtractError

    if not include_ambient_roots and state_dir is None:
        derived = _derive_isolated_state_dir(
            state_dir=None,
            jobs_dir=jobs_dir,
            workspace_dir=workspace_dir,
        )
        if derived is None:
            raise WGSExtractError(
                "Isolated command-name migration requires state_dir, jobs_dir, or workspace_dir."
            )
        state_dir = derived

    marker = marker_path(state_dir)
    refuse_newer_data(marker.parent)
    if (
        incremental
        and library is None
        and _is_migration_current_lock_free(
            marker,
            extra_roots=extra_roots,
            state_dir=state_dir,
            jobs_dir=jobs_dir,
            workspace_dir=workspace_dir,
            include_ambient_roots=include_ambient_roots,
        )
    ):
        return None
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
                    "Could not acquire command-name migration lock for %s: %s; "
                    "skipping automatic migration.",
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
            exclude_dirs=exclude_dirs,
            state_dir=state_dir,
            jobs_dir=jobs_dir,
            workspace_dir=workspace_dir,
            include_ambient_roots=include_ambient_roots,
            incremental=incremental,
        )


def ensure_migrated(
    *,
    extra_roots: Sequence[Path] = (),
    exclude_dirs: Sequence[Path] = (),
    state_dir: Path | None = None,
    jobs_dir: Path | None = None,
    workspace_dir: Path | None = None,
    include_ambient_roots: bool = True,
    lock_timeout: float | None = None,
) -> MigrationSummary | None:
    """Run one-time on-disk migration for any roots not yet recorded in the marker."""
    return _run_migration(
        library=None,
        extra_roots=extra_roots,
        exclude_dirs=exclude_dirs,
        state_dir=state_dir,
        jobs_dir=jobs_dir,
        workspace_dir=workspace_dir,
        include_ambient_roots=include_ambient_roots,
        incremental=True,
        lock_timeout=lock_timeout,
    )


def migrate_workspace(
    extra_paths: Sequence[Path] = (),
    *,
    library: Path | None = None,
    exclude_dirs: Sequence[Path] = (),
    state_dir: Path | None = None,
    jobs_dir: Path | None = None,
    workspace_dir: Path | None = None,
    include_ambient_roots: bool = True,
    lock_timeout: float | None = None,
) -> MigrationSummary:
    """Explicitly migrate manifests and saved job records (for scripts/CLI)."""
    summary = _run_migration(
        library=library,
        extra_roots=extra_paths,
        exclude_dirs=exclude_dirs,
        state_dir=state_dir,
        jobs_dir=jobs_dir,
        workspace_dir=workspace_dir,
        include_ambient_roots=include_ambient_roots,
        incremental=False,
        lock_timeout=lock_timeout,
    )
    assert summary is not None
    return summary


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m wgsextract_cli.core.command_migration",
        description="Run idempotent on-disk command/op name migration.",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="Directory holding command-migration.json and migration locks.",
    )
    parser.add_argument(
        "--jobs-dir",
        type=Path,
        default=None,
        help="Explicit jobs directory to lock via owner.guard and migrate.",
    )
    parser.add_argument(
        "--workspace-dir",
        type=Path,
        default=None,
        help="Explicit workspace directory to migrate instead of ambient users_workspace().",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Explicit config.toml path to load without ambient user config fallback.",
    )
    parser.add_argument(
        "--extra-root",
        action="append",
        dest="extra_roots",
        type=Path,
        default=[],
        help="Additional root directory to scan and migrate (repeatable).",
    )
    parser.add_argument(
        "--exclude-dir",
        action="append",
        dest="exclude_dirs",
        type=Path,
        default=[],
        help="Additional directory to exclude from scanning and migration (repeatable).",
    )
    parser.add_argument(
        "--isolated",
        action="store_true",
        help=(
            "Only migrate explicitly specified/configured roots; skip ambient "
            "defaults and require --state-dir, --jobs-dir, or --workspace-dir."
        ),
    )
    parser.add_argument(
        "--lock-timeout",
        type=float,
        default=None,
        help="Seconds to wait for the command-migration lock before skipping.",
    )
    return parser


def _cli_main(argv: Sequence[str] | None = None) -> int:
    from wgsextract_cli.core._context_state import ConfigState
    from wgsextract_cli.core.config import scoped_config
    from wgsextract_cli.core.execution_context import bound
    from wgsextract_cli.core.utils import WGSExtractError

    args = _build_cli_parser().parse_args(list(argv) if argv is not None else None)

    if args.lock_timeout is not None and (
        not math.isfinite(args.lock_timeout) or args.lock_timeout < 0
    ):
        print(
            "command_migration: --lock-timeout must be a non-negative finite number, "
            f"got {args.lock_timeout}",
            file=sys.stderr,
        )
        return 2

    effective_state_dir = args.state_dir
    if args.isolated:
        effective_state_dir = _derive_isolated_state_dir(
            state_dir=args.state_dir,
            jobs_dir=args.jobs_dir,
            workspace_dir=args.workspace_dir,
        )
        if effective_state_dir is None:
            print(
                "command_migration: --isolated requires --state-dir, --jobs-dir, "
                "or --workspace-dir",
                file=sys.stderr,
            )
            return 2

    config_ctx: contextlib.AbstractContextManager[object]
    if args.isolated:
        isolated_values = (
            _read_isolated_config_values(args.config) if args.config is not None else {}
        )
        config_ctx = bound(
            config=ConfigState(
                path=args.config,
                values=isolated_values,
                loaded=True,
            )
        )
    elif args.config is not None:
        config_ctx = scoped_config(args.config)
    else:
        config_ctx = contextlib.nullcontext()

    try:
        with config_ctx:
            summary = ensure_migrated(
                extra_roots=tuple(args.extra_roots),
                exclude_dirs=tuple(args.exclude_dirs),
                state_dir=effective_state_dir,
                jobs_dir=args.jobs_dir,
                workspace_dir=args.workspace_dir,
                include_ambient_roots=not args.isolated,
                lock_timeout=args.lock_timeout,
            )
    except (WGSExtractError, OSError) as exc:
        print(f"command_migration: {exc}", file=sys.stderr)
        return 1
    if summary is not None and summary.skipped_roots:
        print(
            "command_migration: skipped locked or symlinked jobs store(s): "
            + ", ".join(summary.skipped_roots),
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(_cli_main())
