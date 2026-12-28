"""Document rewriting, cohort SHA-256 repair and safe directory walking for command migration."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import stat
import sys
import tempfile
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath
from types import MappingProxyType
from typing import Any

from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.region_selection import READS_EXTRACT_PRESETS
from wgsextract_cli.core.sample_types import SCHEMA_ID as _SAMPLE_SCHEMA
from wgsextract_cli.core.sample_workspace_format import WORKSPACE_FILE, render, tomllib
from wgsextract_cli.core.step_documents import SCHEMA as _STEPS_SCHEMA
from wgsextract_cli.core.step_documents import journal_lock_path, step_key
from wgsextract_cli.core.utils import WGSExtractError

_RESULT_SCHEMA = "wgsextract.result/1"
_JOB_SCHEMA = "wgsextract.job/1"
_LAST_RUN_SCHEMA = "wgsextract.last-run/1"
_REPORT_SCHEMA = "wgsextract.report/1"
_COHORT_SCHEMA = "wgsextract.cohort/1"

_SCHEMA_PREFIX_BYTES = b'"wgsextract.'
_COHORT_SCHEMA_BYTES = b'"wgsextract.cohort/1"'
_HEX64_RX = re.compile(r"^[a-f0-9]{64}$")
_SHA256SUMS_LINE_RX = re.compile(r"^([0-9a-fA-F]{64}) [ *](.+)$")
_CHECKSUM_MANIFEST_NAME = "SHA256SUMS"
_MAX_CHECKSUM_BYTES = 10 * 1024 * 1024
_REMOTE_SCHEME_RX = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]+:/")
_MAX_JSON_BYTES = 50 * 1024 * 1024
_REPORT_COMMAND_SEPARATOR = ", then "
_REPORT_RECOMMENDATION_TOKEN_RX = re.compile(
    r"""(?<![^\s=])(?:"(?:\\.|[^"\\])*"|'[^']*')"""
    rf"|(?P<separator>{re.escape(_REPORT_COMMAND_SEPARATOR)})(?=wgsextract )"
)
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
    skipped_roots: tuple[str, ...] = ()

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
            "skipped_roots": list(self.skipped_roots),
        }


def _rewrite_name_field(
    mapping: dict[str, Any],
    renamed: Mapping[str, str],
    key: str = "command",
) -> bool:
    value = mapping.get(key)
    if isinstance(value, str) and value in renamed:
        mapping[key] = renamed[value]
        return True
    return False


def _renamed_arguments(command: str) -> Mapping[str, str | bool]:
    from .command_migration import RENAMED_COMMAND_ARGUMENTS

    return RENAMED_COMMAND_ARGUMENTS.get(command, {})


def _is_legacy_custom_extract(command: str) -> bool:
    from .command_migration import LEGACY_CUSTOM_EXTRACT

    return command == LEGACY_CUSTOM_EXTRACT


def _param_value(value: str | bool) -> str | bool:
    return True if value == "true" else value


_LEGACY_LIBRARY_PARAM_NAMES = ("target_root", "dataset_library", "genome_library")
_LEGACY_LIBRARY_FLAGS = ("--target-root", "--dataset-library", "--genome-library")


def _is_legacy_library_command(command: str) -> bool:
    from .command_migration import LEGACY_LIBRARY_COMMANDS

    return command in LEGACY_LIBRARY_COMMANDS


def _is_legacy_ref_library(command: str) -> bool:
    from .command_migration import LEGACY_REF_LIBRARY

    return command == LEGACY_REF_LIBRARY


def _is_legacy_ref_dense_sa(command: str) -> bool:
    from .command_migration import LEGACY_REF_DENSE_SA

    return command == LEGACY_REF_DENSE_SA


def _resolved_ref_library_command(document: Mapping[str, Any]) -> str:
    """Choose ``ref list``, ``ref remove``, or ``ref get`` from saved CLI provenance."""
    provenance = document.get("provenance")
    if isinstance(provenance, Mapping):
        params = provenance.get("params")
        if isinstance(params, Mapping):
            if params.get("list") is True:
                return "ref list"
            if params.get("delete"):
                return "ref remove"
            if params.get("install"):
                return "ref get"
        argv = provenance.get("argv")
        if isinstance(argv, list) and all(isinstance(arg, str) for arg in argv):
            if "--list" in argv:
                return "ref list"
            if any(arg == "--delete" or arg.startswith("--delete=") for arg in argv):
                return "ref remove"
            if any(arg == "--install" or arg.startswith("--install=") for arg in argv):
                return "ref get"
    details = document.get("details")
    if isinstance(details, Mapping):
        if "genomes" in details:
            return "ref list"
        if "deleted" in details and "bytes_freed" in details:
            return "ref remove"
    return "ref get"


def _strip_interval_argv(args: list[str]) -> list[str]:
    """Drop ``--interval N`` from dense-SA list/delete argv where it is invalid."""
    if not any(arg in ("--list", "--delete") for arg in args):
        return args
    cleaned: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            cleaned.extend(args[index:])
            break
        if arg == "--interval":
            index += 2
            continue
        if arg.startswith("--interval="):
            index += 1
            continue
        cleaned.append(arg)
        index += 1
    return cleaned


_RETAINED_SUBCOMMANDS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "microarray": frozenset(
            {"make", "compare", "merge", "liftover", "identify", "to-vcf"}
        ),
    }
)
# Retired names that are now groups. Only the word right after one is a
# subcommand: `library facts --workspace DIR set` is still a retired form.
_CURRENT_SUBCOMMANDS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "library examples": frozenset({"list", "get", "remove"}),
        "library facts": frozenset({"show", "set", "unset", "detect-sex"}),
        "lookup": frozenset({"variant", "gene"}),
        "report": frozenset({"make", "diff", "hirisplex-s"}),
    }
)

_REWRITTEN_SUBCOMMANDS: Mapping[tuple[str, str], str] = MappingProxyType(
    {
        ("info", "chip"): "microarray identify",
        # `library facts --workspace DIR set ...` was accepted before #3074.
        ("library facts", "set"): "library facts set",
        ("library facts", "unset"): "library facts unset",
    }
)

_VALUE_OPTIONS = frozenset(
    {
        "--aadr-sample-id",
        "--aadr-sex",
        "--allow-online-only",
        "--config",
        "--conflict",
        "--format",
        "--formats",
        "--genome",
        "--indel-manifest",
        "--input",
        "-i",
        "--input2",
        "--log-dir",
        "--log-file",
        "--memory",
        "-m",
        "--min-dp",
        "--min-gq",
        "--network",
        "--outdir",
        "-o",
        "--output",
        "--parent-pid",
        "--parent-run",
        "--ploidy-file",
        "--qc-min-depth",
        "--quirks",
        "--read-scope",
        "--ref",
        "--ref-vcf-tab",
        "--region",
        "-r",
        "--result-file",
        "--root-run",
        "--run-step",
        "--sample",
        "--source-build",
        "--strand-ambiguous",
        "--table-format",
        "--target",
        "--threads",
        "-t",
        "--tmp-dir",
        "--working-copies",
        "--working-copy-dir",
        "--working-copy-idle-hours",
        "--working-copy-max-size",
        "--workspace",
    }
)


def _find_subcommand_index(
    args: Sequence[str], subcommands: Collection[str]
) -> int | None:
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            return None
        if token in _VALUE_OPTIONS:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return index if token in subcommands else None
    return None


def _has_retained_subcommand(old: str, args: Sequence[str]) -> bool:
    if args and args[0] in _CURRENT_SUBCOMMANDS.get(old, ()):
        return True
    retained = _RETAINED_SUBCOMMANDS.get(old)
    if not retained:
        return False
    return _find_subcommand_index(args, retained) is not None


def _rewrite_trailing_subcommand(
    old: str, args: Sequence[str]
) -> tuple[str, list[str]] | None:
    subs = [sub for parent, sub in _REWRITTEN_SUBCOMMANDS if parent == old]
    if not subs:
        return None
    idx = _find_subcommand_index(args, subs)
    if idx is None:
        return None
    target = _REWRITTEN_SUBCOMMANDS[(old, args[idx])]
    remaining = [*args[:idx], *args[idx + 1 :]]
    return target, remaining


def _vcf_info_argv(args: list[str]) -> list[str]:
    options = args[: args.index("--")] if "--" in args else args
    has_vcf_input = any(
        arg == "--vcf-input" or arg.startswith("--vcf-input=") for arg in options
    )
    rewritten: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            rewritten.extend(args[index:])
            break
        if arg in ("--outdir", "-o"):
            index += 2
            continue
        if arg.startswith("--outdir=") or (arg.startswith("-o") and len(arg) > 2):
            index += 1
            continue
        if has_vcf_input:
            if arg in ("--input", "-i"):
                index += 2
                continue
            if arg.startswith("--input=") or (arg.startswith("-i") and len(arg) > 2):
                index += 1
                continue
        if arg == "--vcf-input":
            rewritten.append("--input")
        elif arg.startswith("--vcf-input="):
            rewritten.append("--input=" + arg.partition("=")[2])
        else:
            rewritten.append(arg)
        index += 1
    return rewritten


_EXAMPLE_MODES = ("download", "install", "delete")
_EXAMPLE_LOCATIONS = frozenset({"mygenomes_library", "ref"})
_EXAMPLE_FIELDS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "list": _EXAMPLE_LOCATIONS | {"tag", "test_genome"},
        "get": _EXAMPLE_LOCATIONS
        | {
            "all",
            "aspera_key",
            "dry_run",
            "example_ids",
            "force",
            "method",
            "starter",
            "tag",
            "test_genome",
        },
        "remove": _EXAMPLE_LOCATIONS | {"test_genome"},
    }
)
_EXAMPLE_VALUE_FLAGS = frozenset(
    {"--tag", "--method", "--aspera-key", "--mygenomes-library"}
)
_EXAMPLE_GET_FLAGS = frozenset({"--all", "--force", "--dry-run", "--starter"})
_DENSE_SA_BUILD_FIELDS = frozenset(
    {
        "aligner",
        "delete",
        "download",
        "interval",
        "list",
        "list_files",
        "preset",
        "threads",
    }
)


def _example_verb(
    current: str, *, test_genome: bool, download: bool, install: bool, delete: bool
) -> str:
    if test_genome:
        return "remove" if delete else "get" if install else current
    return "get" if download else current


def _current_request(command: str, params: object) -> tuple[str, dict[str, Any]] | None:
    """Resolve the mode flags #3074 retired into the command that replaced them."""
    if not isinstance(params, dict):
        return None
    updated = dict(params)
    if command in ("library examples list", "library examples get"):
        modes = {name: bool(updated.pop(name, False)) for name in _EXAMPLE_MODES}
        test_genome = bool(updated.get("test_genome"))
        verb = _example_verb(
            command.rpartition(" ")[2], test_genome=test_genome, **modes
        )
        for name in _EXAMPLE_FIELDS["get"] - _EXAMPLE_FIELDS[verb]:
            updated.pop(name, None)
        if verb == "get" and not any(
            updated.get(name)
            for name in ("example_ids", "tag", "all", "starter", "test_genome")
        ):
            updated["starter"] = True
        command = f"library examples {verb}"
    elif command == "ref index":
        listing = updated.get("list") or updated.get("list_files")
        if updated.get("dense_sa") and (listing or updated.get("delete")):
            command = "ref list" if listing else "ref remove"
            for name in _DENSE_SA_BUILD_FIELDS:
                updated.pop(name, None)
        else:
            for name in ("list", "list_files", "delete"):
                updated.pop(name, None)
    elif command == "library remove" and "delete_outputs" in updated:
        updated["remove_outputs"] = updated.pop("delete_outputs")
    return (command, updated) if updated != params else None


def _current_argv(argv: list[str], *, renamed: bool) -> list[str] | None:
    """``_current_request`` for a command line; None when it is current.

    ``renamed`` says the command itself was retired, so a download without a
    target meant the starter set rather than a mistake."""
    options, separator, rest = argv, [], []
    if "--" in argv:
        end = argv.index("--")
        options, separator, rest = argv[:end], ["--"], argv[end + 1 :]
    if options[:3] in (["library", "examples", "list"], ["library", "examples", "get"]):
        flags = options[3:]
        verb = _example_verb(
            options[2],
            test_genome="--test-genome" in flags,
            download="--download" in flags,
            install="--install" in flags,
            delete="--delete" in flags,
        )
        kept = [f for f in flags if f not in ("--download", "--install", "--delete")]
        if verb != "get":
            kept = _strip_value_flag_argv(
                kept, {"--method", "--aspera-key"}, _EXAMPLE_GET_FLAGS
            )
        elif (
            (renamed or kept != flags)
            and "--test-genome" not in kept
            and not _names_examples(kept)
            and not rest
        ):
            kept.append("--starter")
        updated = ["library", "examples", verb, *kept]
    elif options[:2] == ["ref", "index"] and "--dense-sa" in options:
        if "--list" not in options and "--delete" not in options:
            return None
        verb = "list" if "--list" in options else "remove"
        updated = [
            "ref",
            verb,
            *_strip_value_flag_argv(
                options[2:],
                {"--interval", "--aligner", "--preset", "--threads", "-t"},
                {"--list", "--delete", "--download", "--no-download"},
            ),
        ]
    elif options[:2] == ["library", "remove"]:
        updated = [
            "--remove-outputs" if arg == "--delete-outputs" else arg for arg in options
        ]
    else:
        return None
    return [*updated, *separator, *rest] if updated != options else None


def _names_examples(flags: Sequence[str]) -> bool:
    """Whether ``library examples get`` options select what to download."""
    index = 0
    while index < len(flags):
        flag = flags[index]
        if flag in ("--all", "--starter", "--tag") or flag.startswith("--tag="):
            return True
        if not flag.startswith("-"):
            return True
        takes_value = flag in _EXAMPLE_VALUE_FLAGS or flag in _VALUE_OPTIONS
        index += 2 if takes_value else 1
    return False


def _rewrite_producer_name(
    producer: dict[str, Any], renamed: Mapping[str, str]
) -> bool:
    """Rename the command that made a file; only a download made example files."""
    changed = _rewrite_name_field(producer, renamed)
    if changed and producer["command"] == "library examples list":
        producer["command"] = "library examples get"
    return changed


def _is_legacy_vcf_info(command: str) -> bool:
    from .command_migration import LEGACY_VCF_INFO

    return command == LEGACY_VCF_INFO


def _legacy_data_entry(command: str) -> tuple[str, str] | None:
    from .command_migration import LEGACY_DATA_COMMANDS

    return LEGACY_DATA_COMMANDS.get(command)


def _resolve_data_verb(
    mode: str,
    *,
    delete: bool = False,
    download: bool = False,
    bed: bool = False,
    dry_run: bool = False,
) -> str:
    if mode == "get_only":
        return "get"
    if mode == "check_only":
        return "check"
    if mode == "remove_only":
        return "remove"
    if delete:
        return "remove"
    if mode in ("opt_in", "opt_in_no_delete"):
        return "get" if download else "check"
    if mode == "regulatory":
        return "get" if (download or bed) else "check"
    if mode == "acmg":
        return "get" if (download or dry_run) else "check"
    if mode == "check_or_delete":
        return "check"
    return "get"


_DATA_COMMON_FIELDS = frozenset(
    {
        "allow_large_download",
        "network",
        "dataset",
        "ref",
        "build",
        "release",
        "source",
        "chromosomes",
        "pairs",
        "sa_dir",
        "engine",
        "species",
        "assembly",
        "vep_version",
        "vep_cache",
    }
)
_DATA_VERB_FIELDS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "get": _DATA_COMMON_FIELDS
        | {
            "threads",
            "bed",
            "snapshot",
            "grch37",
            "chain",
            "spliceai_file",
            "ensembl_release",
            "site_data",
            "dry_run",
            "save_config",
            "mirror",
            "variations",
        },
        "check": _DATA_COMMON_FIELDS
        | {
            "spliceai_file",
            "ensembl_release",
            "site_data",
        },
        "remove": _DATA_COMMON_FIELDS,
    }
)
_DATA_JOB_LOCAL_ONLY_FIELDS = frozenset({"save_config"})
_DATA_BUILD_DATASETS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "get": frozenset(
            {
                "cadd",
                "cytobands",
                "dbsnp",
                "gerp",
                "gnomad-sv",
                "phylop",
                "regulatory",
                "yleaf",
            }
        ),
        "check": frozenset(
            {
                "alphamissense",
                "cadd",
                "clinvar",
                "cytobands",
                "dbsnp",
                "gene-map",
                "gerp",
                "gnomad",
                "gnomad-sv",
                "microarray-targets",
                "pharmgkb",
                "phylop",
                "regulatory",
                "revel",
                "spliceai",
                "ybrowse",
                "yleaf",
            }
        ),
        "remove": frozenset(
            {"cadd", "cytobands", "dbsnp", "gerp", "gnomad-sv", "phylop"}
        ),
    }
)
_RETIRED_REF_STATUS_FIELDS = frozenset(
    {"verify_resource", "resource_build", "resource_release"}
)
_REF_STATUS_ONLY_VALUE_FLAGS = frozenset(
    {
        "--input",
        "-i",
        "--annotation-vcf",
        "--mygenomes-library",
        *_LEGACY_LIBRARY_FLAGS,
    }
)
_REF_STATUS_ONLY_BOOL_FLAGS = frozenset({"--inventory-only"})


def _filter_data_params(
    verb: str, params: Mapping[str, Any], *, for_job: bool = False
) -> dict[str, Any]:
    """Filter migrated ``data get|check|remove`` params to destination schema fields."""
    allowed = _DATA_VERB_FIELDS[verb]
    if for_job:
        allowed = allowed - _DATA_JOB_LOCAL_ONLY_FIELDS
    filtered = {k: v for k, v in params.items() if k in allowed}
    dataset = filtered.get("dataset")
    if "build" in filtered and dataset not in _DATA_BUILD_DATASETS[verb]:
        filtered.pop("build", None)
    if "release" in filtered and dataset != "gnomad":
        filtered.pop("release", None)
    return filtered


def _strip_retired_ref_status_params(current: object) -> dict[str, Any] | None:
    if not isinstance(current, dict):
        return None
    if not any(key in current for key in _RETIRED_REF_STATUS_FIELDS):
        return None
    return {k: v for k, v in current.items() if k not in _RETIRED_REF_STATUS_FIELDS}


def _strip_value_flag_argv(
    args: list[str], value_flags: Collection[str], bool_flags: Collection[str] = ()
) -> list[str]:
    cleaned: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            cleaned.extend(args[index:])
            break
        if arg in bool_flags:
            index += 1
            continue
        if arg in value_flags:
            index += 2
            continue
        if any(arg.startswith(f"{flag}=") for flag in value_flags) or (
            "-t" in value_flags and arg.startswith("-t") and len(arg) > 2
        ):
            index += 1
            continue
        cleaned.append(arg)
        index += 1
    return cleaned


def _rewrite_legacy_data_argv(old: str, args: list[str]) -> list[str] | None:
    entry = _legacy_data_entry(old)
    if entry is None:
        return None
    dataset, mode = entry
    delete = False
    download = False
    bed = False
    dry_run = False
    rest: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            rest.extend(args[index:])
            break
        if arg == "--delete":
            delete = True
            index += 1
            continue
        if arg == "--download":
            download = True
            index += 1
            continue
        if arg == "--install":
            index += 1
            continue
        if arg == "--dry-run":
            dry_run = True
        elif arg == "--bed" or arg.startswith("--bed="):
            bed = True
        rest.append(arg)
        index += 1
    verb = _resolve_data_verb(
        mode, delete=delete, download=download, bed=bed, dry_run=dry_run
    )
    if verb in ("check", "remove"):
        drop_value: set[str] = {"--threads", "-t"}
        drop_bool: set[str] = {"--save-config", "--dry-run"}
        if verb == "remove":
            drop_value.update(
                {
                    "--bed",
                    "--snapshot",
                    "--chain",
                    "--spliceai-file",
                    "--ensembl-release",
                    "--site-data",
                }
            )
            drop_bool.add("--grch37")
            if dataset not in _DATA_BUILD_DATASETS["remove"]:
                drop_value.add("--build")
        rest = _strip_value_flag_argv(rest, drop_value, drop_bool)
    return ["data", verb, dataset, *rest]


def _rewrite_legacy_verify_resource_argv(args: list[str]) -> list[str] | None:
    """Rewrite ``ref status --verify-resource ...`` argv to ``data check ...``."""
    dataset: str | None = None
    build: str | None = None
    release: str | None = None
    rest: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            rest.extend(args[index:])
            break
        if arg == "--verify-resource" and index + 1 < len(args):
            dataset = args[index + 1]
            index += 2
            continue
        if arg.startswith("--verify-resource="):
            dataset = arg.partition("=")[2]
            index += 1
            continue
        if arg == "--resource-build" and index + 1 < len(args):
            build = args[index + 1]
            index += 2
            continue
        if arg.startswith("--resource-build="):
            build = arg.partition("=")[2]
            index += 1
            continue
        if arg == "--resource-release" and index + 1 < len(args):
            release = args[index + 1]
            index += 2
            continue
        if arg.startswith("--resource-release="):
            release = arg.partition("=")[2]
            index += 1
            continue
        if arg in _REF_STATUS_ONLY_BOOL_FLAGS:
            index += 1
            continue
        if arg in _REF_STATUS_ONLY_VALUE_FLAGS:
            index += 2
            continue
        if any(arg.startswith(f"{flag}=") for flag in _REF_STATUS_ONLY_VALUE_FLAGS) or (
            arg.startswith("-i") and len(arg) > 2
        ):
            index += 1
            continue
        rest.append(arg)
        index += 1
    if not dataset:
        return None
    rewritten = ["data", "check", dataset]
    if build is not None and dataset in _DATA_BUILD_DATASETS["check"]:
        rewritten.extend(("--build", build))
    if release is not None and dataset == "gnomad":
        rewritten.extend(("--release", release))
    rewritten.extend(rest)
    return rewritten


def _rewrite_legacy_ref_status_argv(args: list[str]) -> list[str] | None:
    """Migrate verification or discard inert resource options from ordinary status."""
    if (verified := _rewrite_legacy_verify_resource_argv(args)) is not None:
        return verified
    cleaned = _strip_value_flag_argv(args, {"--resource-build", "--resource-release"})
    return ["ref", "status", *cleaned] if cleaned != args else None


def _rewrite_legacy_data_params(
    old: str, current: object, *, for_job: bool = False
) -> tuple[str, dict[str, Any]] | None:
    entry = _legacy_data_entry(old)
    if entry is None:
        return None
    dataset, mode = entry
    params = dict(current) if isinstance(current, dict) else {}
    delete = bool(params.pop("delete", False))
    download = bool(params.pop("download", False))
    params.pop("install", None)
    bed = bool(params.get("bed"))
    dry_run = bool(params.get("dry_run"))
    verb = _resolve_data_verb(
        mode, delete=delete, download=download, bed=bed, dry_run=dry_run
    )
    params["dataset"] = dataset
    return f"data {verb}", _filter_data_params(verb, params, for_job=for_job)


def _rewrite_legacy_verify_resource_params(
    current: object, *, for_job: bool = False
) -> tuple[str, dict[str, Any]] | None:
    if not isinstance(current, dict) or not current.get("verify_resource"):
        return None
    params = dict(current)
    dataset = params.pop("verify_resource")
    build = params.pop("resource_build", None)
    release = params.pop("resource_release", None)
    params["dataset"] = dataset
    if build is not None:
        params["build"] = build
    if release is not None:
        params["release"] = release
    return "data check", _filter_data_params("check", params, for_job=for_job)


def _rewritten_params(
    old: str, current: object, *, for_job: bool = False
) -> dict[str, Any] | None:
    params = current if isinstance(current, dict) else {}
    updated = dict(params)
    changed = False
    if (
        _is_legacy_custom_extract(old)
        and updated.get("region") in READS_EXTRACT_PRESETS
    ):
        updated["literal_region"] = updated.pop("region")
        changed = True
    if _is_legacy_library_command(old):
        for legacy_key in _LEGACY_LIBRARY_PARAM_NAMES:
            if legacy_key in updated:
                value = updated.pop(legacy_key)
                if updated.get("mygenomes_library") is None:
                    updated["mygenomes_library"] = value
                changed = True
    if _is_legacy_ref_library(old):
        if "install" in updated and "genome" not in updated:
            updated["genome"] = updated.pop("install")
            changed = True
    if _is_legacy_ref_dense_sa(old):
        if updated.get("list_files") or updated.get("list") or updated.get("delete"):
            if "interval" in updated:
                updated.pop("interval", None)
                changed = True
    if _is_legacy_vcf_info(old):
        if "vcf_input" in updated:
            vcf_input = updated.pop("vcf_input")
            if vcf_input:
                updated["input"] = vcf_input
            changed = True
        if for_job and "outdir" in updated:
            updated.pop("outdir")
            changed = True
    if added := _renamed_arguments(old):
        updated.update({k: _param_value(v) for k, v in added.items()})
        changed = True
    return updated if changed else None


def _canonicalize_library_argv(args: list[str]) -> list[str] | None:
    """Rewrite retired library-folder flags to ``--mygenomes-library``."""
    rewritten = args.copy()
    changed = False
    for index, arg in enumerate(args):
        if arg == "--":
            break
        if arg in _LEGACY_LIBRARY_FLAGS:
            rewritten[index] = "--mygenomes-library"
            changed = True
            continue
        for flag in _LEGACY_LIBRARY_FLAGS:
            if arg.startswith(f"{flag}="):
                rewritten[index] = "--mygenomes-library=" + arg.partition("=")[2]
                changed = True
                break
    return rewritten if changed else None


def _rewrite_ref_library_argv(args: list[str]) -> list[str] | None:
    """Rewrite legacy reference-library mode flags to ``ref list|get|remove``."""
    rest: list[str] = []
    verb: str | None = None
    for arg in args:
        if arg == "--list":
            verb = "list"
        elif arg == "--delete":
            verb = "remove"
        elif arg.startswith("--delete="):
            verb = "remove"
            rest.append(arg.partition("=")[2])
        elif arg == "--install":
            verb = "get"
        elif arg.startswith("--install="):
            verb = "get"
            rest.append(arg.partition("=")[2])
        else:
            rest.append(arg)
    return ["ref", verb, *rest] if verb else None


def _custom_region_argv(args: list[str]) -> list[str] | None:
    """Change the old region option only if its effective value is a preset name."""
    rewritten = args.copy()
    region = None
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            break
        if arg in ("--region", "-r") and index + 1 < len(args):
            rewritten[index] = "--literal-region"
            index += 1
            region = args[index]
        elif arg.startswith(("--region=", "-r")):
            region = (
                arg.partition("=")[2]
                if arg.startswith("--region=")
                else arg[2:].removeprefix("=")
            )
            rewritten[index] = f"--literal-region={region}"
        index += 1
    return rewritten if region in READS_EXTRACT_PRESETS else None


def _renamed_argv(old: str, new: str) -> list[str]:
    argv = new.split()
    for key, value in _renamed_arguments(old).items():
        flag = "--" + key.replace("_", "-")
        if isinstance(value, bool):
            if value:
                argv.append(flag)
        elif value == "true":
            argv.append(flag)
        else:
            argv.extend((flag, value))
    return argv


def _rewrite_op(mapping: dict[str, Any], renamed_ops: Mapping[str, str]) -> bool:
    changed = _rewrite_retired_op(mapping, renamed_ops)
    op = mapping.get("op")
    if isinstance(op, str) and (
        current := _current_request(op.replace("/", " "), mapping.get("params", {}))
    ):
        mapping["op"] = current[0].replace(" ", "/")
        mapping["params"] = current[1]
        changed = True
    return changed


def _rewrite_retired_op(
    mapping: dict[str, Any], renamed_ops: Mapping[str, str]
) -> bool:
    old = mapping.get("op")
    if not isinstance(old, str):
        return False
    old_cmd = old.replace("/", " ")
    if old_cmd == "ref status":
        rewritten = _rewrite_legacy_verify_resource_params(
            mapping.get("params"), for_job=True
        )
        if rewritten is not None:
            new_cmd, new_params = rewritten
            mapping["op"] = new_cmd.replace(" ", "/")
            mapping["params"] = new_params
            return True
        stripped = _strip_retired_ref_status_params(mapping.get("params"))
        if stripped is not None:
            mapping["params"] = stripped
            return True
        return False
    if (
        data_rewrite := _rewrite_legacy_data_params(
            old_cmd, mapping.get("params"), for_job=True
        )
    ) is not None:
        new_cmd, new_params = data_rewrite
        mapping["op"] = new_cmd.replace(" ", "/")
        mapping["params"] = new_params
        return True
    if not _rewrite_name_field(mapping, renamed_ops, "op"):
        return False
    params = _rewritten_params(old_cmd, mapping.get("params"), for_job=True)
    if params is not None:
        mapping["params"] = params
    return True


def _rewrite_command_prefix(
    value: str, renamed_commands: Mapping[str, str]
) -> str | None:
    rewritten = _rewrite_retired_prefix(value, renamed_commands)
    text = value if rewritten is None else rewritten
    prefix = "wgsextract " if text.startswith("wgsextract ") else ""
    with contextlib.suppress(ValueError):
        argv = _current_argv(
            shlex.split(text[len(prefix) :]), renamed=rewritten is not None
        )
        if argv is not None:
            return f"{prefix}{shlex.join(argv)}"
    return rewritten


def _rewrite_retired_prefix(
    value: str, renamed_commands: Mapping[str, str]
) -> str | None:
    prefix = "wgsextract " if value.startswith("wgsextract ") else ""
    body = value[len(prefix) :]
    if body == "ref status" or (
        body.startswith("ref status") and body[len("ref status")].isspace()
    ):
        with contextlib.suppress(ValueError):
            if (
                vr_argv := _rewrite_legacy_ref_status_argv(
                    shlex.split(body[len("ref status") :])
                )
            ) is not None:
                return f"{prefix}{shlex.join(vr_argv)}"
        return None
    # Bare-root commands that became groups (e.g. ``report`` -> ``report make``,
    # ``lookup`` -> ``lookup variant``) must not re-match their own targets.
    for target in set(renamed_commands.values()):
        if body == target or (body.startswith(target) and body[len(target)].isspace()):
            return None
    for old, new in sorted(
        renamed_commands.items(), key=lambda item: len(item[0]), reverse=True
    ):
        if body == old or (body.startswith(old) and body[len(old)].isspace()):
            args = body[len(old) :]
            if old in {*_RETAINED_SUBCOMMANDS, *_CURRENT_SUBCOMMANDS} or any(
                parent == old for parent, _ in _REWRITTEN_SUBCOMMANDS
            ):
                try:
                    tokens = shlex.split(args)
                except ValueError:
                    tokens = args.split()
                if _has_retained_subcommand(old, tokens):
                    return None
                if (trailing := _rewrite_trailing_subcommand(old, tokens)) is not None:
                    target, remaining = trailing
                    tail = (" " + shlex.join(remaining)) if remaining else ""
                    return f"{prefix}{target}{tail}"
            if _is_legacy_ref_library(old):
                with contextlib.suppress(ValueError):
                    if (
                        lib := _rewrite_ref_library_argv(shlex.split(args))
                    ) is not None:
                        return f"{prefix}{shlex.join(lib)}"
            if _legacy_data_entry(old) is not None:
                with contextlib.suppress(ValueError):
                    if (
                        data_argv := _rewrite_legacy_data_argv(old, shlex.split(args))
                    ) is not None:
                        return f"{prefix}{shlex.join(data_argv)}"
            if _is_legacy_ref_dense_sa(old):
                with contextlib.suppress(ValueError):
                    stripped = _strip_interval_argv(shlex.split(args))
                    args = (" " + shlex.join(stripped)) if stripped else ""
            if _is_legacy_custom_extract(old):
                with contextlib.suppress(ValueError):
                    if (literal := _custom_region_argv(shlex.split(args))) is not None:
                        args = " " + shlex.join(literal)
            elif _is_legacy_library_command(old) and args:
                with contextlib.suppress(ValueError):
                    if (
                        canonical := _canonicalize_library_argv(shlex.split(args))
                    ) is not None:
                        args = " " + shlex.join(canonical)
            elif _is_legacy_vcf_info(old) and args.strip():
                with contextlib.suppress(ValueError):
                    cleaned = _vcf_info_argv(shlex.split(args))
                    args = (" " + shlex.join(cleaned)) if cleaned else ""
            return f"{prefix}{shlex.join(_renamed_argv(old, new))}{args}"
    return None


def _rewrite_report_recommendation(
    value: str, renamed_commands: Mapping[str, str]
) -> str | None:
    # Report builders join commands with ", then ". Consume quoted arguments
    # as a unit so the same text inside a path does not start a new command.
    segments = []
    start = 0
    for token in _REPORT_RECOMMENDATION_TOKEN_RX.finditer(value):
        if token["separator"] is not None:
            segments.append(value[start : token.start()])
            start = token.end()
    segments.append(value[start:])
    rewritten = _REPORT_COMMAND_SEPARATOR.join(
        _rewrite_command_prefix(segment, renamed_commands) or segment
        for segment in segments
    )
    return rewritten if rewritten != value else None


def _rewrite_report_sections(
    sections: object, renamed_commands: Mapping[str, str]
) -> bool:
    if not isinstance(sections, dict):
        return False
    changed = False
    for section in sections.values():
        if not isinstance(section, dict):
            continue
        sources = section.get("sources")
        if isinstance(sources, list):
            for source in sources:
                if not isinstance(source, dict):
                    continue
                if _rewrite_name_field(source, renamed_commands):
                    changed = True
                latest_attempt = source.get("latest_attempt")
                if isinstance(latest_attempt, dict) and _rewrite_name_field(
                    latest_attempt, renamed_commands
                ):
                    changed = True
        missing = section.get("missing")
        if isinstance(missing, list):
            for item in missing:
                if not isinstance(item, dict):
                    continue
                command = item.get("command")
                if (
                    isinstance(command, str)
                    and (
                        rewritten := _rewrite_report_recommendation(
                            command, renamed_commands
                        )
                    )
                    is not None
                ):
                    item["command"] = rewritten
                    changed = True
    return changed


def _rewrite_result_runs(metrics: object, renamed_commands: Mapping[str, str]) -> bool:
    runs = metrics.get("result_runs") if isinstance(metrics, dict) else None
    changed = False
    if isinstance(runs, list):
        for item in runs:
            if isinstance(item, dict):
                changed |= _rewrite_name_field(item, renamed_commands)
    return changed


def _rewrite_step_argv(
    argv: object, renamed_commands: Mapping[str, str]
) -> list[str] | None:
    if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
        return None
    rewritten = _rewrite_retired_step_argv(argv, renamed_commands)
    current = _current_argv(
        argv if rewritten is None else rewritten, renamed=rewritten is not None
    )
    return rewritten if current is None else current


def _rewrite_retired_step_argv(
    argv: list[str], renamed_commands: Mapping[str, str]
) -> list[str] | None:
    if argv[:2] == ["ref", "status"]:
        return _rewrite_legacy_ref_status_argv(argv[2:])
    for target in set(renamed_commands.values()):
        target_words = target.split()
        if argv[: len(target_words)] == target_words:
            return None
    for old in sorted(renamed_commands, key=len, reverse=True):
        words = old.split()
        if argv[: len(words)] == words:
            args = argv[len(words) :]
            if _has_retained_subcommand(old, args):
                return None
            if (trailing := _rewrite_trailing_subcommand(old, args)) is not None:
                target, remaining = trailing
                return [*target.split(), *remaining]
            if _is_legacy_ref_library(old) and (lib := _rewrite_ref_library_argv(args)):
                return lib
            if _legacy_data_entry(old) is not None and (
                data_argv := _rewrite_legacy_data_argv(old, args)
            ):
                return data_argv
            if _is_legacy_ref_dense_sa(old):
                args = _strip_interval_argv(args)
            if _is_legacy_custom_extract(old):
                args = _custom_region_argv(args) or args
            elif _is_legacy_library_command(old):
                args = _canonicalize_library_argv(args) or args
            elif _is_legacy_vcf_info(old):
                args = _vcf_info_argv(args)
            return [*_renamed_argv(old, renamed_commands[old]), *args]
    return None


def _rewrite_step_journal(
    document: dict[str, Any], renamed_commands: Mapping[str, str]
) -> bool:
    workflow, steps = document.get("workflow"), document.get("steps")
    if not isinstance(workflow, str) or not isinstance(steps, dict):
        return False
    # Some workflow identifiers (e.g. the reads realignment workflow) were
    # not renamed with their commands. Only change the ones tied to their path.
    current = (
        renamed_commands[workflow]
        if renamed_commands.get(workflow) in {"annotate chain", "workflow run"}
        else workflow
    )
    changed = current != workflow
    document["workflow"] = current
    for name, record in steps.items():
        if not isinstance(record, dict):
            continue
        old_params = record.get("params")
        new_params = old_params
        if current == "workflow run" and isinstance(old_params, dict):
            if (
                argv := _rewrite_step_argv(old_params.get("command"), renamed_commands)
            ) is not None:
                new_params = {**old_params, "command": argv}
                record["params"] = new_params
                changed = True
        version, tools = record.get("version"), record.get("tools")
        # Running records lack version/tool metadata. Keep their opaque keys
        # and tokens; the normal resume path will retry those steps.
        if (
            (current != workflow or new_params is not old_params)
            and record.get("status") == "complete"
            and type(version) is int
            and isinstance(tools, dict)
            and isinstance(old_params, dict)
            and record.get("key")
            == step_key(workflow, name, version, old_params, tools)
        ):
            record["key"] = step_key(current, name, version, new_params, tools)
        changed |= _rewrite_result_runs(record.get("metrics"), renamed_commands)
        outputs = record.get("outputs")
        if isinstance(outputs, list):
            for output in outputs:
                producer = (
                    output.get("result_producer") if isinstance(output, dict) else None
                )
                if isinstance(producer, dict):
                    changed |= _rewrite_producer_name(producer, renamed_commands)
    return changed


def _resolve_result_mode(document: dict[str, Any], old: str) -> bool:
    """Apply ``_current_request`` to a result's command and provenance."""
    provenance = document.get("provenance")
    if not isinstance(provenance, dict):
        return False
    command = document["command"]
    if isinstance(params := provenance.get("params"), dict):
        current = _current_request(command, params)
        if current is None:
            return False
        document["command"], provenance["params"] = current
        return True
    argv = provenance.get("argv")
    if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
        return False
    words = old.split()
    tail = argv[len(words) :] if argv[: len(words)] == words else argv
    renamed = _renamed_argv(old, command)
    resolved = _current_argv([*renamed, *tail], renamed=old != command)
    if resolved is None:
        return False
    size = 3 if resolved[:2] == ["library", "examples"] else 2
    # The argv keeps the old spelling as history, so it resolves again every time.
    document["command"] = " ".join(resolved[:size])
    return bool(document["command"] != command)


def _rewrite_result_dict(
    document: dict[str, Any], renamed_commands: Mapping[str, str]
) -> bool:
    old = document.get("command")
    if isinstance(old, str) and _is_legacy_ref_library(old):
        target = _resolved_ref_library_command(document)
        document["command"] = target
        changed = True
        provenance = document.get("provenance")
        if isinstance(provenance, dict) and isinstance(
            prov_params := provenance.get("params"), dict
        ):
            updated = dict(prov_params)
            if target == "ref list":
                updated.pop("list", None)
            elif target == "ref remove":
                if "delete" in updated:
                    value = updated.pop("delete")
                    if bool(provenance.get("argv")) or "genome" in updated:
                        updated.setdefault("ref_genome", value)
                    else:
                        updated["genome"] = value
            elif target == "ref get":
                if "install" in updated:
                    value = updated.pop("install")
                    if bool(provenance.get("argv")) or "genome" in updated:
                        updated.setdefault("ref_genome", value)
                    else:
                        updated["genome"] = value
            provenance["params"] = updated
    elif isinstance(old, str) and _legacy_data_entry(old) is not None:
        provenance = document.get("provenance")
        prov_params = provenance.get("params") if isinstance(provenance, dict) else None
        prov_argv = provenance.get("argv") if isinstance(provenance, dict) else None
        rewritten = _rewrite_legacy_data_params(old, prov_params)
        assert rewritten is not None
        target, updated_params = rewritten
        if (
            not isinstance(prov_params, dict)
            and isinstance(prov_argv, list)
            and all(isinstance(arg, str) for arg in prov_argv)
        ):
            words = old.split()
            tail = (
                prov_argv[len(words) :]
                if prov_argv[: len(words)] == words
                else prov_argv
            )
            if (argv_rewritten := _rewrite_legacy_data_argv(old, tail)) is not None:
                target = f"{argv_rewritten[0]} {argv_rewritten[1]}"
        document["command"] = target
        changed = True
        if isinstance(provenance, dict) and isinstance(prov_params, dict):
            provenance["params"] = updated_params
    elif isinstance(old, str) and old == "ref status":
        provenance = document.get("provenance")
        prov_params = provenance.get("params") if isinstance(provenance, dict) else None
        prov_argv = provenance.get("argv") if isinstance(provenance, dict) else None
        if (vr := _rewrite_legacy_verify_resource_params(prov_params)) is not None:
            document["command"], provenance["params"] = vr  # type: ignore[index]
            changed = True
        elif (
            isinstance(prov_argv, list)
            and all(isinstance(arg, str) for arg in prov_argv)
            and _rewrite_legacy_verify_resource_argv(
                prov_argv[2:] if prov_argv[:2] == ["ref", "status"] else prov_argv
            )
            is not None
        ):
            document["command"] = "data check"
            changed = True
        elif (stripped := _strip_retired_ref_status_params(prov_params)) is not None:
            provenance["params"] = stripped  # type: ignore[index]
            changed = True
        else:
            changed = False
    else:
        changed = _rewrite_name_field(document, renamed_commands)
        if changed and isinstance(old, str):
            provenance = document.get("provenance")
            if isinstance(provenance, dict):
                params = _rewritten_params(old, provenance.get("params"))
                if params is not None:
                    provenance["params"] = params
    if isinstance(old, str):
        changed |= _resolve_result_mode(document, old)

    run = document.get("run")
    children = run.get("children") if isinstance(run, dict) else None
    if isinstance(children, list):
        for child in children:
            if isinstance(child, dict) and _rewrite_name_field(child, renamed_commands):
                changed = True

    for list_key in ("inputs", "outputs"):
        entries = document.get(list_key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            artifact = entry.get("artifact") if isinstance(entry, dict) else None
            producer = artifact.get("producer") if isinstance(artifact, dict) else None
            if isinstance(producer, dict) and _rewrite_producer_name(
                producer, renamed_commands
            ):
                changed = True

    changed |= _rewrite_result_runs(document.get("metrics"), renamed_commands)

    details = document.get("details")
    if isinstance(details, dict):
        if _rewrite_report_sections(details.get("sections"), renamed_commands):
            changed = True
        interpretation = details.get("interpretation")
        if isinstance(interpretation, dict):
            command = interpretation.get("command")
            if (
                isinstance(command, str)
                and (
                    rewritten_cmd := _rewrite_command_prefix(command, renamed_commands)
                )
                is not None
            ):
                interpretation["command"] = rewritten_cmd
                changed = True
    return changed


def _rewrite_document(
    document: dict[str, Any],
    renamed_commands: Mapping[str, str],
    renamed_ops: Mapping[str, str],
) -> bool:
    """Rewrite retired command/op names in ``document`` in place."""
    schema = document.get("schema")
    if schema == _RESULT_SCHEMA:
        return _rewrite_result_dict(document, renamed_commands)
    if schema == _STEPS_SCHEMA:
        return _rewrite_step_journal(document, renamed_commands)
    if schema == _JOB_SCHEMA:
        changed = _rewrite_op(document, renamed_ops)
        if changed:
            document.pop("invocation", None)
        error = document.get("error")
        if isinstance(error, dict):
            changed |= _rewrite_name_field(error, renamed_ops, "repair_op")
            repair = error.get("repair")
            if isinstance(repair, dict):
                changed |= _rewrite_op(repair, renamed_ops)
        result = document.get("result")
        if isinstance(result, dict) and _rewrite_result_dict(result, renamed_commands):
            changed = True
        return changed
    if schema == _LAST_RUN_SCHEMA:
        result = document.get("result")
        return isinstance(result, dict) and _rewrite_result_dict(
            result, renamed_commands
        )
    if schema == _REPORT_SCHEMA:
        return _rewrite_report_sections(document.get("sections"), renamed_commands)
    return False


def _rewritten_sample_workspace(
    raw: bytes, renamed_commands: Mapping[str, str]
) -> str | None:
    try:
        workspace = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    outputs = workspace.get("outputs")
    if workspace.get("schema") != _SAMPLE_SCHEMA or not isinstance(outputs, dict):
        return None
    changed = False
    for entry in outputs.values():
        if isinstance(entry, dict):
            changed |= _rewrite_name_field(entry, renamed_commands)
    return render(workspace) if changed else None


def _step_journal_needs_migration(
    path: Path, renamed_commands: Mapping[str, str]
) -> bool:
    if _is_network_root(path):
        return False
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_JSON_BYTES:
            return False
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    return (
        isinstance(document, dict)
        and document.get("schema") == _STEPS_SCHEMA
        and _rewrite_step_journal(document, renamed_commands)
    )


def _is_remote_cohort_path(value: str) -> bool:
    return (
        "://" in value
        or _REMOTE_SCHEME_RX.match(value) is not None
        or "##idx##" in value
        or value.replace("\\", "/").startswith("//")
    )


def _file_sha256_checked(path: Path) -> tuple[str | None, bool]:
    """Return ``(sha256, unreadable_or_error)`` for ``path``."""
    try:
        if not path.is_file():
            return None, True
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(1 << 20):
                digest.update(chunk)
        return digest.hexdigest(), False
    except OSError:
        return None, True


def _file_sha256(path: Path) -> str | None:
    digest, _ = _file_sha256_checked(path)
    return digest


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


def _leads_to(digests: Mapping[str, str], start: str, goal: str) -> bool:
    """Whether recorded rewrites, possibly from several migrations, turn the
    file whose digest was ``start`` into the one whose digest is ``goal``."""
    seen: set[str] = set()
    while start in digests and start not in seen:
        seen.add(start)
        start = digests[start]
        if start == goal:
            return True
    return False


def _rewrite_cohort_bindings(
    cohort_path: Path,
    document: dict[str, Any],
    rewritten_by_path: Mapping[tuple[str, ...], tuple[str, str]],
    prior_digests: Mapping[str, str],
) -> tuple[bool, bool]:
    """Update ``wgsextract.cohort/1`` SHA-256 bindings only when original hash matched.

    Returns ``(changed, had_unreadable_target)`` where ``had_unreadable_target``
    is ``True`` when a binding matching ``prior_digests`` could not resolve or
    read its referenced result file.
    """
    changed = False
    had_unreadable_target = False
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
            if recorded_sha in prior_digests:
                had_unreadable_target = True
            continue
        if _is_remote_cohort_path(str(target)):
            continue

        target_key = _path_parts(target)
        if target_key in rewritten_by_path:
            old_sha, new_sha = rewritten_by_path[target_key]
            if recorded_sha == old_sha or _leads_to(
                prior_digests, recorded_sha, old_sha
            ):
                binding["sha256"] = new_sha
                changed = True
        elif recorded_sha in prior_digests:
            actual_sha, unreadable = _file_sha256_checked(target)
            if unreadable:
                had_unreadable_target = True
            elif actual_sha and _leads_to(prior_digests, recorded_sha, actual_sha):
                binding["sha256"] = actual_sha
                changed = True
    return changed, had_unreadable_target


def _is_network_root(raw: str | os.PathLike[str]) -> bool:
    """Reject UNC and Windows device paths lexically before any filesystem probe."""
    text = os.fspath(raw)
    return is_network_path(text) or is_network_path(os.path.expanduser(text))


def _check_writable_regular_file(path: Path) -> int:
    """Verify ``path`` is a writable regular file and return its permission mode."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise PermissionError(f"Not a regular file: {path}")
    mode = stat.S_IMODE(info.st_mode)
    if not (mode & 0o222) or not os.access(path, os.W_OK):
        raise PermissionError(f"File is read-only: {path}")
    return mode


def _atomic_rewrite_text(path: Path, text: str, *, mode: int | None = None) -> None:
    """Atomically replace ``path`` with UTF-8 ``text``, preserving mode and refusing read-only."""
    file_mode = _check_writable_regular_file(path) if mode is None else mode

    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            if hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), file_mode)
            else:
                os.chmod(temporary, file_mode)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _path_parts(path: PurePath) -> tuple[str, ...]:
    return tuple(str(part) for part in path.parts)


def _is_excluded(path: PurePath, excluded: Collection[PurePath]) -> bool:
    if not excluded:
        return False
    path_parts = _path_parts(path)
    for ex in excluded:
        ex_parts = _path_parts(ex)
        if len(path_parts) >= len(ex_parts) and path_parts[: len(ex_parts)] == ex_parts:
            return True
    return False


def _resolve_root(
    root: Path, excluded: Collection[PurePath], *, check_network: bool = True
) -> Path | None:
    """Resolve an existing non-excluded root, following top-level directory symlinks only."""
    if check_network and _is_network_root(root):
        return None
    try:
        if not root.exists() or (root.is_file() and root.is_symlink()):
            return None
        resolved = root.resolve(strict=True)
    except OSError:
        return None
    return None if _is_excluded(resolved, excluded) else resolved


def _resolve_exclude_path(folder: Path, *, keep_missing: bool = False) -> Path | None:
    if _is_network_root(folder):
        return None
    expanded = Path(os.path.expanduser(os.fspath(folder)))
    if _is_network_root(expanded):
        return None
    try:
        if keep_missing:
            return expanded.resolve(strict=False)
        if expanded.exists():
            return expanded.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    return None


def _resolved_excludes(
    exclude_dirs: Sequence[Path],
    *,
    reserved_exclude_dirs: Sequence[Path] = (),
    keep_missing: bool = False,
) -> tuple[Path, ...]:
    excluded: list[Path] = []
    seen: set[tuple[str, ...]] = set()
    for folder, allow_missing in (
        *((f, keep_missing) for f in exclude_dirs),
        *((f, True) for f in reserved_exclude_dirs),
    ):
        resolved = _resolve_exclude_path(folder, keep_missing=allow_missing)
        if resolved is None:
            continue
        key = _path_parts(resolved)
        if key not in seen:
            seen.add(key)
            excluded.append(resolved)
    return tuple(excluded)


def _has_owner_guard(directory: Path) -> bool:
    try:
        return os.path.lexists(directory / "owner.guard")
    except OSError:
        return True


def _is_guarded_top_level_target(
    resolved: Path, allowed_guarded: Collection[tuple[str, ...]]
) -> bool:
    """Return True if ``resolved`` is a guarded directory (or file inside one)
    not explicitly exempted via ``allowed_guarded``."""
    if _path_parts(resolved) in allowed_guarded:
        return False
    try:
        if resolved.is_dir():
            return _has_owner_guard(resolved)
        if resolved.is_file():
            parent = resolved.parent
            if _path_parts(parent) in allowed_guarded:
                return False
            return _has_owner_guard(parent)
    except OSError:
        return True
    return False


def _read_checksum_manifest_targets(manifest: Path) -> set[Path]:
    """Return resolved file paths listed in a ``SHA256SUMS``-format checksum manifest."""
    try:
        info = manifest.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_CHECKSUM_BYTES:
            return set()
        raw_bytes = manifest.read_bytes()
    except OSError:
        return set()
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        if sys.platform != "win32":
            return set()
        try:
            text = raw_bytes.decode("mbcs")
        except UnicodeDecodeError:
            return set()

    base = manifest.parent
    targets: set[Path] = set()
    for raw_line in text.splitlines():
        if not raw_line:
            continue
        match = _SHA256SUMS_LINE_RX.fullmatch(raw_line)
        if match is None:
            return set()
        rel_name = match.group(2)
        if is_network_path(rel_name):
            continue
        try:
            targets.add(base.joinpath(*rel_name.split("/")).resolve())
        except (OSError, ValueError, RuntimeError):
            continue
    return targets


def _collect_walk_targets(
    roots: Sequence[Path],
    *,
    exclude_dirs: Collection[PurePath] = (),
    check_network: bool = True,
    skip_guarded_subdirs: bool = False,
    allow_guarded_roots: Collection[PurePath] = (),
    on_walk_error: Callable[[OSError], None] | None = None,
) -> tuple[list[Path], dict[Path, Path]]:
    """Collect candidate records and any paths protected by ``SHA256SUMS`` manifests."""
    seen_dirs: set[tuple[str, ...]] = set()
    seen_files: set[tuple[str, ...]] = set()
    seen_manifests: set[tuple[str, ...]] = set()
    allowed_guarded = {_path_parts(p) for p in allow_guarded_roots}
    record_files: list[Path] = []
    manifest_files: list[Path] = []

    def _record_manifest(candidate: Path) -> None:
        try:
            if candidate.is_symlink() or not candidate.is_file():
                return
            resolved = candidate.resolve()
        except OSError:
            return
        key = _path_parts(resolved)
        if key not in seen_manifests:
            seen_manifests.add(key)
            manifest_files.append(candidate)

    for root in roots:
        resolved_root = _resolve_root(root, exclude_dirs, check_network=check_network)
        if resolved_root is None:
            continue
        if skip_guarded_subdirs and _is_guarded_top_level_target(
            resolved_root, allowed_guarded
        ):
            continue
        for parent in resolved_root.parents:
            _record_manifest(parent / _CHECKSUM_MANIFEST_NAME)
        resolved_root_key = _path_parts(resolved_root)
        try:
            if root.is_file():
                if resolved_root_key not in seen_files:
                    seen_files.add(resolved_root_key)
                    record_files.append(root)
                continue
            if not root.is_dir():
                continue
        except OSError:
            continue

        if resolved_root_key in seen_dirs:
            continue
        for dirpath, dirnames, filenames in os.walk(
            resolved_root, followlinks=False, onerror=on_walk_error
        ):
            current = Path(dirpath)
            try:
                resolved_dir = current.resolve()
            except OSError:
                dirnames[:] = []
                continue
            resolved_dir_key = _path_parts(resolved_dir)
            if resolved_dir_key in seen_dirs or _is_excluded(
                resolved_dir, exclude_dirs
            ):
                dirnames[:] = []
                continue
            seen_dirs.add(resolved_dir_key)

            kept: list[str] = []
            for name in sorted(dirnames):
                if name in _SKIP_DIR_NAMES:
                    continue
                child = current / name
                try:
                    if child.is_symlink() or _is_excluded(
                        child.resolve(), exclude_dirs
                    ):
                        continue
                except OSError:
                    continue
                if skip_guarded_subdirs and _has_owner_guard(child):
                    continue
                kept.append(name)
            dirnames[:] = kept

            filename_set = set(filenames)
            for name in sorted(filenames):
                if name == _CHECKSUM_MANIFEST_NAME:
                    _record_manifest(current / name)
                elif name.endswith(".sig") and name[:-4] in filename_set:
                    _record_manifest(current / name[:-4])
                if not name.lower().endswith(".json") and name != WORKSPACE_FILE:
                    continue
                candidate = current / name
                try:
                    if candidate.is_symlink():
                        continue
                    resolved_file = candidate.resolve()
                except OSError:
                    continue
                resolved_file_key = _path_parts(resolved_file)
                if resolved_file_key not in seen_files:
                    seen_files.add(resolved_file_key)
                    record_files.append(candidate)

    protected: dict[Path, Path] = {}
    for manifest in manifest_files:
        for target in _read_checksum_manifest_targets(manifest):
            protected.setdefault(target, manifest)
    return record_files, protected


def _migrate_paths_with_digests(
    roots: Sequence[Path],
    *,
    version: int,
    renamed_commands: Mapping[str, str],
    renamed_ops: Mapping[str, str],
    exclude_dirs: Sequence[Path] = (),
    reserved_exclude_dirs: Sequence[Path] = (),
    skip_guarded_subdirs: bool = False,
    allow_guarded_roots: Collection[PurePath] = (),
    prior_digests: Mapping[str, str] = MappingProxyType({}),
    missing_roots: tuple[str, ...] = (),
    on_before_rewrite: Callable[[str, str], None] | None = None,
) -> tuple[
    MigrationSummary,
    dict[str, str],
    dict[tuple[str, ...], tuple[str, str]],
    tuple[Path, ...],
]:
    excluded = _resolved_excludes(
        exclude_dirs, reserved_exclude_dirs=reserved_exclude_dirs
    )
    allowed_guarded = {_path_parts(p) for p in allow_guarded_roots}
    scanned = rewritten = unchanged = skipped = 0
    skipped_files: list[str] = []
    skipped_roots: list[str] = []
    existing_roots: list[str] = []
    seen_roots: set[tuple[str, ...]] = set()
    for root in roots:
        resolved = _resolve_root(root, excluded)
        if resolved is not None:
            key = _path_parts(resolved)
            if skip_guarded_subdirs and _is_guarded_top_level_target(
                resolved, allowed_guarded
            ):
                resolved_str = str(resolved)
                if resolved_str not in skipped_roots:
                    skipped_roots.append(resolved_str)
                continue
            if key not in seen_roots:
                seen_roots.add(key)
                existing_roots.append(str(resolved))

    rewritten_by_path: dict[tuple[str, ...], tuple[str, str]] = {}
    rewritten_digests: dict[str, str] = {}
    cohort_docs: list[tuple[Path, dict[str, Any]]] = []
    record_files, protected = _collect_walk_targets(
        roots,
        exclude_dirs=excluded,
        skip_guarded_subdirs=skip_guarded_subdirs,
        allow_guarded_roots=allow_guarded_roots,
    )

    for path in record_files:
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

        if path.name == WORKSPACE_FILE:
            try:
                updated_workspace = _rewritten_sample_workspace(
                    raw_bytes, renamed_commands
                )
                if updated_workspace is None:
                    unchanged += 1
                    continue
                if manifest := protected.get(path.resolve()):
                    raise PermissionError(f"Covered by {manifest}")
                from wgsextract_cli.core.file_lock import exclusive_lock

                with exclusive_lock(path.with_name(f".{WORKSPACE_FILE}"), timeout=0):
                    mode = _check_writable_regular_file(path)
                    updated_workspace = _rewritten_sample_workspace(
                        path.read_bytes(), renamed_commands
                    )
                    if updated_workspace is None:
                        unchanged += 1
                        continue
                    _atomic_rewrite_text(path, updated_workspace, mode=mode)
                rewritten += 1
            except (OSError, WGSExtractError, ValueError, RecursionError) as exc:
                logging.warning(
                    "Could not rewrite sample workspace %s during migration: %s",
                    path,
                    exc,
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
        if not _rewrite_document(document, renamed_commands, renamed_ops):
            unchanged += 1
            continue

        resolved_path: Path | None = None
        with contextlib.suppress(OSError):
            resolved_path = path.resolve()
        if resolved_path is not None and resolved_path in protected:
            logging.warning(
                "Skipping checksum-protected file %s during migration (covered by %s); "
                "copy it outside the signed bundle before running "
                "'wgsextract library migrate'.",
                path,
                protected[resolved_path],
            )
            skipped += 1
            skipped_files.append(str(path))
            continue

        indent = 1 if document.get("schema") == _JOB_SCHEMA else 2
        try:
            with contextlib.ExitStack() as locks:
                file_mode = _check_writable_regular_file(path)
                if document.get("schema") == _STEPS_SCHEMA:
                    from wgsextract_cli.core.file_lock import build_lock

                    locks.enter_context(
                        build_lock(str(journal_lock_path(path)), timeout=0)
                    )
                    # Do not publish a stale journal if a workflow wrote it after the scan.
                    raw_bytes = path.read_bytes()
                    document = json.loads(raw_bytes.decode("utf-8"))
                    if (
                        not isinstance(document, dict)
                        or document.get("schema") != _STEPS_SCHEMA
                        or not _rewrite_step_journal(document, renamed_commands)
                    ):
                        unchanged += 1
                        continue
                old_sha = hashlib.sha256(raw_bytes).hexdigest()
                updated = json.dumps(document, indent=indent) + "\n"
                new_sha = hashlib.sha256(updated.encode("utf-8")).hexdigest()
                if on_before_rewrite is not None:
                    on_before_rewrite(old_sha, new_sha)
                _atomic_rewrite_text(path, updated, mode=file_mode)
        except (OSError, WGSExtractError, ValueError, RecursionError) as exc:
            logging.warning("Could not rewrite %s during migration: %s", path, exc)
            skipped += 1
            skipped_files.append(str(path))
            continue
        if resolved_path is not None:
            rewritten_by_path[_path_parts(resolved_path)] = (old_sha, new_sha)
        rewritten_digests[old_sha] = new_sha
        rewritten += 1

    cohort_rewritten, cohort_unchanged, cohort_skipped, cohort_skipped_files = (
        _write_cohort_updates(
            cohort_docs,
            protected=protected,
            rewritten_by_path=rewritten_by_path,
            prior_digests=prior_digests,
        )
    )
    rewritten += cohort_rewritten
    unchanged += cohort_unchanged
    skipped += cohort_skipped
    skipped_files.extend(cohort_skipped_files)

    return (
        MigrationSummary(
            version=version,
            scanned=scanned,
            rewritten=rewritten,
            unchanged=unchanged,
            skipped=skipped,
            roots=tuple(existing_roots),
            skipped_files=tuple(skipped_files),
            missing_roots=missing_roots,
            skipped_roots=tuple(skipped_roots),
        ),
        rewritten_digests,
        rewritten_by_path,
        tuple(Path(p) for p in cohort_skipped_files),
    )


def _write_cohort_updates(
    cohort_docs: Sequence[tuple[Path, dict[str, Any]]],
    *,
    protected: Mapping[Path, Path],
    rewritten_by_path: Mapping[tuple[str, ...], tuple[str, str]],
    prior_digests: Mapping[str, str],
) -> tuple[int, int, int, list[str]]:
    """Rewrite cohort manifests whose referenced result SHA-256 digests changed."""
    rewritten = unchanged = skipped = 0
    skipped_files: list[str] = []
    has_digests = bool(rewritten_by_path or prior_digests)
    for cohort_path, document in cohort_docs:
        if not has_digests:
            unchanged += 1
            continue
        changed, had_unreadable_target = _rewrite_cohort_bindings(
            cohort_path, document, rewritten_by_path, prior_digests
        )
        if not changed:
            if had_unreadable_target:
                logging.warning(
                    "Could not verify referenced result file(s) for cohort manifest %s "
                    "during migration; retaining pending cohort repair.",
                    cohort_path,
                )
                skipped += 1
                skipped_files.append(str(cohort_path))
            else:
                unchanged += 1
            continue
        resolved_cohort: Path | None = None
        with contextlib.suppress(OSError):
            resolved_cohort = cohort_path.resolve()
        if resolved_cohort is not None and resolved_cohort in protected:
            logging.warning(
                "Skipping checksum-protected cohort manifest %s during migration "
                "(covered by %s); copy it outside the signed bundle before running "
                "'wgsextract library migrate'.",
                cohort_path,
                protected[resolved_cohort],
            )
            skipped += 1
            skipped_files.append(str(cohort_path))
            continue
        try:
            updated_cohort = json.dumps(document, indent=2) + "\n"
            _atomic_rewrite_text(cohort_path, updated_cohort)
        except (OSError, ValueError, RecursionError) as exc:
            logging.warning(
                "Could not rewrite cohort manifest %s during migration: %s",
                cohort_path,
                exc,
            )
            skipped += 1
            skipped_files.append(str(cohort_path))
            continue
        rewritten += 1
        if had_unreadable_target:
            logging.warning(
                "Could not verify all referenced result file(s) for cohort manifest %s "
                "during migration; retaining pending cohort repair.",
                cohort_path,
            )
            skipped += 1
            skipped_files.append(str(cohort_path))
    return rewritten, unchanged, skipped, skipped_files


def _repair_cohorts_in_roots(
    roots: Sequence[Path],
    *,
    version: int,
    exclude_dirs: Sequence[Path],
    reserved_exclude_dirs: Sequence[Path] = (),
    skip_guarded_subdirs: bool = False,
    rewritten_by_path: Mapping[tuple[str, ...], tuple[str, str]],
    prior_digests: Mapping[str, str],
) -> tuple[MigrationSummary, set[str]]:
    """Rescan cohort files in already-migrated roots when new digests were produced.

    Returns ``(summary, failed_roots)`` where ``failed_roots`` names every input
    root whose cohort repair could not complete cleanly (inaccessible or guarded
    root, directory walk error, unreadable JSON file, or skipped/failed cohort
    rewrite).
    """
    excluded = _resolved_excludes(
        exclude_dirs, reserved_exclude_dirs=reserved_exclude_dirs
    )
    total_scanned = 0
    total_rewritten = 0
    total_unchanged = 0
    total_skipped = 0
    all_skipped_files: list[str] = []
    all_skipped_roots: list[str] = []
    failed_roots: set[str] = set()

    for root in roots:
        root_str = str(root)
        resolved_root = _resolve_root(root, excluded, check_network=False)
        if resolved_root is None:
            failed_roots.add(root_str)
            continue
        if skip_guarded_subdirs and _is_guarded_top_level_target(resolved_root, ()):
            failed_roots.add(root_str)
            resolved_str = str(resolved_root)
            if resolved_str not in all_skipped_roots:
                all_skipped_roots.append(resolved_str)
            continue

        walk_failed = False

        def _on_walk_error(exc: OSError, *, _root: str = root_str) -> None:
            nonlocal walk_failed
            walk_failed = True
            logging.warning(
                "Could not scan directory during cohort repair under %s: %s",
                _root,
                exc,
            )

        json_files, protected = _collect_walk_targets(
            [root],
            exclude_dirs=excluded,
            check_network=False,
            skip_guarded_subdirs=skip_guarded_subdirs,
            on_walk_error=_on_walk_error,
        )

        cohort_docs: list[tuple[Path, dict[str, Any]]] = []
        read_skipped = 0
        for path in json_files:
            if not path.name.lower().endswith(".json"):
                continue
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_JSON_BYTES:
                    continue
                raw_bytes = path.read_bytes()
            except OSError as exc:
                logging.warning(
                    "Skipping unreadable file during cohort repair %s: %s",
                    path,
                    exc,
                )
                read_skipped += 1
                all_skipped_files.append(str(path))
                continue

            if _COHORT_SCHEMA_BYTES not in raw_bytes:
                continue

            try:
                document = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                logging.warning(
                    "Skipping corrupt cohort manifest during cohort repair %s: %s",
                    path,
                    exc,
                )
                read_skipped += 1
                all_skipped_files.append(str(path))
                continue

            if isinstance(document, dict) and document.get("schema") == _COHORT_SCHEMA:
                cohort_docs.append((path, document))

        rewritten, unchanged, write_skipped, skipped_files = _write_cohort_updates(
            cohort_docs,
            protected=protected,
            rewritten_by_path=rewritten_by_path,
            prior_digests=prior_digests,
        )
        total_scanned += len(cohort_docs) + read_skipped
        total_rewritten += rewritten
        total_unchanged += unchanged
        total_skipped += read_skipped + write_skipped
        all_skipped_files.extend(skipped_files)

        if walk_failed or read_skipped > 0 or write_skipped > 0:
            failed_roots.add(root_str)

    return (
        MigrationSummary(
            version=version,
            scanned=total_scanned,
            rewritten=total_rewritten,
            unchanged=total_unchanged,
            skipped=total_skipped,
            roots=(),
            skipped_files=tuple(dict.fromkeys(all_skipped_files)),
            skipped_roots=tuple(all_skipped_roots),
        ),
        failed_roots,
    )
