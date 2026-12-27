"""Tests for one-time on-disk command migration, no-alias refusal and stale-name guard."""

from __future__ import annotations

import argparse
import functools
import glob
import json
import logging
import os
import re
import shlex
import string
import subprocess
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

import pytest

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib

from scripts.maintainer_git import git_bytes
from tests.powershell_array import extract_ps_array_tokens
from wgsextract_cli import api
from wgsextract_cli.cli import argv as cli_argv
from wgsextract_cli.cli import help as cli_help
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.core import (
    command_migration,
    multiqc,
    personal_report,
    release_recheck,
    run_delta,
    tool_commands,
)
from wgsextract_cli.core.command_migration import (
    MARKER_FILENAME,
    MARKER_SCHEMA,
    MIGRATION_VERSION,
    RENAMED_COMMAND_ARGUMENTS,
    RENAMED_COMMANDS,
    RENAMED_OPS,
    ensure_migrated,
    migrate_paths,
)
from wgsextract_cli.core.last_run import SCHEMA_ID as LAST_RUN_SCHEMA
from wgsextract_cli.core.personal_report import SCHEMA_ID as REPORT_SCHEMA
from wgsextract_cli.core.results import SCHEMA_ID as RESULT_SCHEMA
from wgsextract_cli.main import main
from wgsextract_cli.server import job_record, operation_specs, path_guard, queries

REPOSITORY_GUARD = True

ROOT = Path(__file__).resolve().parents[1]

_BINARY_SUFFIXES = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".woff",
        ".woff2",
        ".ttf",
        ".pdf",
        ".bam",
        ".cram",
        ".gz",
        ".bgz",
        ".tbi",
        ".csi",
        ".bai",
        ".crai",
        ".zip",
        ".tar",
        ".lock",
        ".sqlite",
        ".db",
        ".bin",
        ".pyc",
        ".bed",
        ".npz",
    }
)
# Files allowed to mention retired command paths (the one-time migration module,
# its tests, the New UI guard that asserts labels never show them, immutable
# historical changelogs, and the #2181 rename-table notes).
_ALLOWED_EXACT = frozenset(
    {
        "src/wgsextract_cli/core/command_migration.py",
        "src/wgsextract_cli/core/_command_migration_rewrite.py",
        "tests/test_command_renames.py",
        "docs/command-name-changes.md",
        "gui/docs/CHANGELOG.md",
        "docs/improvement-audit-2026-12.md",
        "docs/release-notes/unreleased/3074-command-spellings.md",
        "docs/release-notes/unreleased/2181-cli-reorganisation.md",
        "docs/release-notes/unreleased/2181-phase-3-command-renames.md",
        "docs/release-notes/unreleased/2181-qc-multiqc-metrics-only.md",
        "docs/release-notes/unreleased/2181-report-lookup-workflow.md",
        "docs/release-notes/unreleased/2181-tools-and-dev-groups.md",
        "docs/release-notes/unreleased/2181-qc-coverage-vcf-convert.md",
        "docs/release-notes/unreleased/2181-library-group.md",
        "docs/release-notes/unreleased/2181-ref-genome-verbs.md",
        "docs/release-notes/unreleased/2181-data-group.md",
        "docs/release-notes/unreleased/2626-t2t-maskedy-catalog.md",
        "docs/release-notes/unreleased/2720-offline-download-sizes.md",
        "docs/release-notes/unreleased/2721-download-network-speed.md",
        "docs/release-notes/unreleased/2731-info-chip-detailed-list.md",
        "docs/release-notes/unreleased/2733-ftp-genome-downloads.md",
        "docs/release-notes/unreleased/2181-inspect-group.md",
        "docs/release-notes/unreleased/2181-microarray-group.md",
        "docs/release-notes/unreleased/2181-consensus-compare-phase.md",
        "docs/release-notes/unreleased/2181-retire-extract-and-clair3-onnx.md",
        "gui/docs/changelog/unreleased/2181-cli-reorganisation.md",
        "gui/docs/changelog/unreleased/2181-qc-multiqc-metrics-only.md",
        "gui/docs/changelog/unreleased/2181-consensus-compare-phase.md",
        "gui/docs/changelog/unreleased/2181-retire-extract-and-clair3-onnx.md",
        # Guard test listing retired op names so humanised labels never show them.
        "gui/next/tests/humanised-labels.test.ts",
    }
)
_ALLOWED_PREFIXES = ("docs/release-notes/v", "contracts/baselines/")

# Command paths that are also ordinary English words or noun phrases; only match
# them in command/code/op/identifier contexts rather than bare prose.
_ENGLISH_PHRASE_COMMANDS = frozenset({"panel audit", "sample set", "mygenomes import"})
_SINGLE_WORD_COMMANDS = frozenset(
    {"align", "realign", "basecall", "benchmark", "pet-align", "info"}
)
# Bare-root commands that became command groups (e.g. ``report`` -> ``report make``,
# ``lookup`` -> ``lookup variant``); valid when followed by a subcommand or help.
_BARE_GROUP_COMMANDS: dict[str, tuple[str, ...]] = {
    "report": ("make", "diff", "hirisplex-s"),
    "lookup": ("variant", "gene"),
    "microarray": ("make", "compare", "merge", "liftover", "identify", "to-vcf"),
    "library facts": ("show", "set", "unset", "detect-sex"),
    "library examples": ("list", "get", "remove"),
}
_HEALTH_PREFIX_RX = re.compile(r'["\']health["\']\s*,\s*$')


def _is_allowed(rel: str) -> bool:
    return rel in _ALLOWED_EXACT or rel.startswith(_ALLOWED_PREFIXES)


def _manifest(command: str, **extra: object) -> dict[str, object]:
    return {
        "schema": RESULT_SCHEMA,
        "command": command,
        "status": "ok",
        "exit_code": 0,
        "inputs": [{"path": "/tmp/sample.cram", "kind": "cram", "role": "input"}],
        "outputs": [],
        "metrics": {},
        "warnings": [],
        "resources": [],
        "provenance": {"version": "0.14.0", "finished": "2026-12-01T00:00:00+00:00"},
        **extra,
    }


def _job_doc(
    job_id: str,
    op: str,
    command: str,
    *,
    invocation: dict[str, object] | None = None,
) -> dict[str, object]:
    doc: dict[str, object] = {
        "schema": job_record.RECORD_SCHEMA,
        "id": job_id,
        "op": op,
        "kind": "job",
        "params": {"input": "/tmp/sample.cram"},
        "status": "succeeded",
        "created": "2026-12-01T00:00:00+00:00",
        "result": _manifest(command),
    }
    if invocation is not None:
        doc["invocation"] = invocation
    return doc


@pytest.fixture(scope="module")
def _cli_parser_pair() -> tuple[argparse.ArgumentParser, argparse.ArgumentParser]:
    from wgsextract_cli.core.config import settings_suspended

    with settings_suspended():
        return cli_parser.build_parser()


def test_rename_table_targets_exist_and_sources_are_retired(
    _cli_parser_pair: tuple[argparse.ArgumentParser, argparse.ArgumentParser],
) -> None:
    root, _ = _cli_parser_pair
    from wgsextract_cli.cli.help import command_index

    current = {entry.path for entry in command_index(root)}
    assert RENAMED_COMMANDS, "RENAMED_COMMANDS must list renamed commands"
    for old, new in RENAMED_COMMANDS.items():
        assert old not in current, f"Retired command still registered: {old!r}"
        assert new in current, f"Target command missing from CLI: {new!r}"
        assert RENAMED_OPS[old.replace(" ", "/")] == new.replace(" ", "/")


# Fixed historical inventory, not a second runtime rename registry. Keep the
# original 181 source names even when current destinations change.
_ORIGINAL_COMMAND_NAMES = frozenset(
    """info
info calculate-coverage
info coverage-sample
info gene
info chip
microarray
microarray compare
microarray merge
microarray liftover
lineage y-haplogroup
lineage y-str
lineage mt-haplogroup
extract mito-fasta
extract mito-vcf
extract mt-bam
extract ydna-bam
extract ydna-vcf
extract y-mt-extract
extract unmapped
extract custom
extract region
realign
align
vcf snp
vcf indel
vcf call
vcf annotate
vcf filter
vcf table
vcf prepare
vcf compare
vcf clinvar
vcf revel
vcf gnomad
vcf sv-freq
vcf pharmgkb
vcf regulatory
vcf gtex
vcf info
vcf index
vcf unindex
vcf bgzf
vcf gvcf-to-vcf
vcf merge
vcf variantqc
vcf granite-qc
vep download
vep verify
vep delete
vep run
report
ref aadr
ref ybrowse
ref somalier
ref ancestry
ref gnomad-sv
ref imputation
ref download
ref index
ref clair3-onnx
ref dense-sa
ref count-ns
ref verify
ref library
ref status
ref recheck
ref test-genome
ref needs
ref gene-map
ref cytobands
ref regulatory
ref gtex
ref clinvar
ref dbsnp
ref revel
ref phylop
ref gnomad
ref spliceai
ref alphamissense
ref pharmgkb
ref cadd
ref gerp
ref bootstrap
ref acmg-data
ref microarray-targets
deps check
deps list
deps ready
deps install
deps uninstall
example-genome list
example-genome download
mygenomes list
mygenomes show
mygenomes scan
mygenomes import
mygenomes add
mygenomes remove
mygenomes set
sample show
sample set
sample unset
config
report-issue
help
lineage y-private
extract bam-subset
vcf callability
vcf to-fasta
vcf trio
vcf cnv
vcf sv
vcf freebayes
vcf gatk
vcf deepvariant
vcf clair3
vcf clair3-onnx
vcf phase
vcf impute
vcf phylop
vcf cadd
vcf gerp
vcf spliceai
vcf alphamissense
vcf acmg
vcf pharmcat
vcf chain-annotate
bam sort
bam index
bam unindex
bam unsort
bam to-cram
bam to-bam
bam unalign
bam identify
bam merge
bam to-ubam
qc fastp
qc fastqc
qc multiqc
qc multiqc-metrics
qc vcf
qc relate
qc ancestry
qc contamination
qc roh
qc fake-data
fastq info
fastq archive
fastq restore
fastq merge
fastq split
raw to-fasta
raw from-fasta
cohort summarize
cohort export-beacon
cohort export-burden
repair ftdna-bam
repair ftdna-vcf
analyze comprehensive
analyze batch-gen
typing cyp2d6
typing hla
typing paraphase
typing smn
typing str
typing target-cnv
methylation pileup
methylation regions
basecall
panel bed
panel check
panel audit
pet-align
sign create
sign verify
score pgs
lookup
report-delta
benchmark
serve""".splitlines()
)


_UNRELEASED_CROSSWALK_PHASE_ENTRIES = {
    "release-notes/unreleased/3074-command-spellings.md": (
        "- Downloads and removals now use one spelling in every command group"
    ),
    "release-notes/unreleased/2181-data-group.md": (
        "- Moved managed reference datasets, `ref recheck`, and the `vep` cache commands "
        "into the new `data` command group"
    ),
    "release-notes/unreleased/2883-cfasta-part-1.md": (
        "- Renamed `dFASTA` / diploid FASTA (`.dfna`) to `cFASTA` / consensus FASTA (`.cfa`), "
        "added `=` as the insertion-anchored deletion symbol and binary `.bfa` support, and "
        "omitted missing, empty, or female-Y contigs from generated cFASTA files"
    ),
}


def _check_crosswalk_phase(phase: str, expected: str, docs: Path) -> None:
    link = re.fullmatch(r"\[[^]]+\]\(([^)]+)\)", phase)
    assert link is not None, phase
    destination = link[1]
    if expected in _UNRELEASED_CROSSWALK_PHASE_ENTRIES:
        # The release PR retargets unreleased links to the containing release's #changed.
        if destination != expected:
            release = re.fullmatch(
                r"release-notes/v(\d+)\.(\d+)\.(\d+)\.md#changed", destination
            )
            assert release is not None, destination
            # Both phases were still unreleased at 0.17.2.
            assert tuple(map(int, release.groups())) > (0, 17, 2), destination
        note = docs / destination.split("#")[0]
        assert note.is_file(), destination
        changed = re.search(
            r"^## Changed\n(.*?)(?=^## |\Z)",
            note.read_text(encoding="utf-8"),
            re.MULTILINE | re.DOTALL,
        )
        assert changed is not None, destination
        assert _UNRELEASED_CROSSWALK_PHASE_ENTRIES[expected] in " ".join(
            changed[1].split()
        ), destination
    else:
        assert destination == expected, (destination, expected)
        assert (docs / destination.split("#")[0]).is_file(), destination


def _check_command_name_crosswalk(text: str, root: argparse.ArgumentParser) -> None:
    rows = re.findall(
        r"^\| `([^`]+)` \| `([^`]+)` \| (Original|Later) \| (.*?) \| .* \|$",
        text,
        re.MULTILINE,
    )
    table = {old: invocation for old, invocation, _, _ in rows}
    assert len(table) == len(rows), "Each historical command needs exactly one row"
    assert len(_ORIGINAL_COMMAND_NAMES) == 181
    assert {old for old, _, origin, _ in rows if origin == "Original"} == (
        _ORIGINAL_COMMAND_NAMES
    )
    assert {old for old, _, origin, _ in rows if origin == "Later"} == (
        RENAMED_COMMANDS.keys() - _ORIGINAL_COMMAND_NAMES
    )
    assert table.keys() == _ORIGINAL_COMMAND_NAMES | RENAMED_COMMANDS.keys()
    entries = {entry.path: entry for entry in cli_help.command_index(root)}
    alternatives = {
        "extract custom": "reads extract --region LOCUS; reads extract --gene GENE; reads extract --literal-region LOCUS",
        "pet-align": "reads align --species cat; reads align --species dog",
        "ref download": "ref get --url URL",
        "ref library": "ref list; ref get; ref remove",
    }
    resource_actions = {
        "get_only": ("get",),
        "check_only": ("check",),
        "remove_only": ("remove",),
        "check_or_delete": ("check", "remove"),
        "opt_in_no_delete": ("get", "check"),
        "install_or_delete": ("get", "check", "remove"),
        "get_or_delete": ("get", "check", "remove"),
        "opt_in": ("get", "check", "remove"),
        "acmg": ("get", "check", "remove"),
        "regulatory": ("get", "check", "remove"),
    }
    phase15_path = "release-notes/v0.15.0.md#changed"
    phase17_path = "release-notes/v0.17.0.md#changed"
    data_path = "release-notes/unreleased/2181-data-group.md"
    phase15 = (ROOT / "docs" / phase15_path.split("#")[0]).read_text()
    phase15_names = set(re.findall(r"^  \| `([^`]+)` \|", phase15, re.MULTILINE))
    for old, invocation, _, phase in rows:
        command = RENAMED_COMMANDS.get(old, old)
        assert command in entries, old
        expected = command
        for name, value in RENAMED_COMMAND_ARGUMENTS.get(old, {}).items():
            flag = "--" + name.replace("_", "-")
            action = next(
                a for a in entries[command].parser._actions if flag in a.option_strings
            )
            expected += " " + flag
            if action.nargs != 0:
                expected += " " + str(value)
        if old in command_migration.LEGACY_DATA_COMMANDS:
            dataset, mode = command_migration.LEGACY_DATA_COMMANDS[old]
            expected = "; ".join(
                f"data {verb} {dataset}" for verb in resource_actions[mode]
            )
        expected = alternatives.get(old, expected)
        assert invocation == expected, (old, invocation, expected)

        # Check every alternative against actual command paths, option names,
        # enum choices and dataset positional choices, without running commands.
        for alternative in invocation.split("; "):
            path = max(
                (
                    path
                    for path in entries
                    if alternative == path or alternative.startswith(path + " ")
                ),
                key=len,
            )
            parser = entries[path].parser
            tokens = shlex.split(alternative[len(path) :])
            while tokens:
                token = tokens.pop(0)
                if token.startswith("--"):
                    action = next(
                        a for a in parser._actions if token in a.option_strings
                    )
                    if action.nargs == 0:
                        continue
                    value = tokens.pop(0)
                else:
                    action = next(a for a in parser._actions if a.dest == "dataset")
                    value = token
                if action.choices is not None:
                    assert value in action.choices, (old, token, value)

        if old not in RENAMED_COMMANDS:
            assert phase == "Unchanged", old
        else:
            assert old not in entries, old
            if old in command_migration.LEGACY_DATA_COMMANDS or old == "ref recheck":
                expected_phase = data_path
            elif old in ("library examples", "library facts", "tools install"):
                expected_phase = "release-notes/unreleased/3074-command-spellings.md"
            elif old == "consensus dfasta":
                expected_phase = "release-notes/unreleased/2883-cfasta-part-1.md"
            elif old in phase15_names:
                expected_phase = phase15_path
            else:
                expected_phase = phase17_path
            _check_crosswalk_phase(phase, expected_phase, ROOT / "docs")
    assert table["extract region"] == "reads region"
    assert table["vcf clair3-onnx"] == "call clair3-onnx"


@pytest.mark.parametrize("expected", _UNRELEASED_CROSSWALK_PHASE_ENTRIES)
@pytest.mark.parametrize("version", ["0.17.3", "0.18.0", "1.0.0"])
def test_command_name_crosswalk_accepts_released_phase(
    tmp_path: Path, expected: str, version: str
) -> None:
    destination = f"release-notes/v{version}.md#changed"
    note = tmp_path / destination.split("#")[0]
    note.parent.mkdir()
    note.write_text(
        f"## Changed\n\n{_UNRELEASED_CROSSWALK_PHASE_ENTRIES[expected]}\n\n"
        "## New\n\n- An unrelated addition.\n",
        encoding="utf-8",
    )
    _check_crosswalk_phase(f"[Phase]({destination})", expected, tmp_path)


@pytest.mark.parametrize("expected", _UNRELEASED_CROSSWALK_PHASE_ENTRIES)
@pytest.mark.parametrize(
    ("destination", "section", "include_entry", "create_note"),
    [
        ("release-notes/v0.17.0.md#changed", "Changed", True, True),
        ("release-notes/v0.17.2.md#changed", "Changed", True, True),
        ("release-notes/v0.18.0.md#new", "Changed", True, True),
        ("release-notes/v0.18.0.md", "Changed", True, True),
        ("release-notes/v0.18.0.md#changed", "Changed", False, True),
        ("release-notes/v0.18.0.md#changed", "New", True, True),
        ("release-notes/v0.18.0.md#changed", "Changed", True, False),
        ("release-notes/unreleased/other.md", "Changed", True, True),
    ],
)
def test_command_name_crosswalk_rejects_incorrect_released_phase(
    tmp_path: Path,
    expected: str,
    destination: str,
    section: str,
    include_entry: bool,
    create_note: bool,
) -> None:
    if create_note:
        note = tmp_path / destination.split("#")[0]
        note.parent.mkdir(parents=True)
        entry = (
            _UNRELEASED_CROSSWALK_PHASE_ENTRIES[expected]
            if include_entry
            else "- An unrelated change."
        )
        note.write_text(f"## {section}\n\n{entry}\n", encoding="utf-8")
    with pytest.raises(AssertionError):
        _check_crosswalk_phase(f"[Phase]({destination})", expected, tmp_path)


def test_complete_command_name_crosswalk_matches_shipped_commands(
    _cli_parser_pair: tuple[argparse.ArgumentParser, argparse.ArgumentParser],
) -> None:
    text = (ROOT / "docs/command-name-changes.md").read_text(encoding="utf-8")
    _check_command_name_crosswalk(text, _cli_parser_pair[0])


def test_command_name_crosswalk_rejects_dfasta_wrong_phase(
    _cli_parser_pair: tuple[argparse.ArgumentParser, argparse.ArgumentParser],
) -> None:
    text = (ROOT / "docs/command-name-changes.md").read_text(encoding="utf-8")
    wrong_phase, replacements = re.subn(
        r"(?m)^(\| `consensus dfasta` \| `consensus cfasta` \| Later \| )[^|]+",
        r"\g<1>[0.17.0](release-notes/v0.17.0.md#changed) ",
        text,
    )
    assert replacements == 1
    assert wrong_phase != text
    with pytest.raises(AssertionError):
        _check_command_name_crosswalk(wrong_phase, _cli_parser_pair[0])


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("`reads region` | Original", "`reads extract` | Original"),
        ("`call clair3-onnx` | Original", "`call small --caller clair3` | Original"),
        ("`reads convert --to cram`", "`reads convert --to bam`"),
        ("data remove aadr`", "data remove missing-dataset`"),
        ("`ref list; ref get; ref remove`", "`ref list; ref get; retired remove`"),
        ("`microarray compare` | `microarray compare`", "`vcf sort` | `vcf sort`"),
        (
            "`raw compare` | `consensus compare` | Later",
            "`raw compare` | `consensus compare` | Original",
        ),
        (
            "[0.15.0](release-notes/v0.15.0.md#changed)",
            "[0.15.0](release-notes/missing.md)",
        ),
    ],
)
def test_command_name_crosswalk_rejects_drift(
    _cli_parser_pair: tuple[argparse.ArgumentParser, argparse.ArgumentParser],
    before: str,
    after: str,
) -> None:
    text = (ROOT / "docs/command-name-changes.md").read_text(encoding="utf-8")
    assert before in text
    with pytest.raises(AssertionError):
        _check_command_name_crosswalk(
            text.replace(before, after, 1), _cli_parser_pair[0]
        )


@pytest.mark.parametrize(
    "argv",
    [
        ["qc", "ancestry", "--help"],
        ["qc", "relate", "--help"],
        ["qc", "roh", "--help"],
        ["lineage", "y-haplogroup", "--help"],
        ["lineage", "mt-haplogroup", "--help"],
        ["vcf", "acmg", "--help"],
        ["vcf", "pharmcat", "--help"],
        ["vcf", "callability", "--help"],
        ["typing", "cyp2d6", "--help"],
        ["score", "pgs", "--help"],
        ["panel", "bed", "--help"],
        ["align", "--help"],
        ["realign", "--help"],
        ["basecall", "--help"],
        ["ref", "dense-sa", "--help"],
        ["ref", "verify", "--help"],
        ["ref", "count-ns", "--help"],
        ["ref", "download", "--help"],
        ["ref", "library", "--help"],
        ["ref", "library-list", "--help"],
        ["ref", "library-delete", "--help"],
        ["bam", "sort", "--help"],
        ["bam", "unsort", "--help"],
        ["bam", "index", "--help"],
        ["bam", "unindex", "--help"],
        ["bam", "merge", "--help"],
        ["fastq", "split", "--help"],
        ["extract", "bam-subset", "--help"],
        ["repair", "ftdna-bam", "--help"],
        ["repair", "ftdna-vcf", "--help"],
        ["fastq", "archive", "--help"],
        ["fastq", "restore", "--help"],
        ["report", "--workspace", "/tmp/sample"],
        ["report-delta", "--help"],
        ["lookup", "--input", "/tmp/sample.vcf.gz", "--rsid", "rs429358"],
        ["info", "gene", "--help"],
        ["analyze", "comprehensive", "--help"],
        ["analyze", "batch-gen", "--help"],
        ["deps", "list", "--help"],
        ["deps", "check", "--help"],
        ["deps", "ready", "--help"],
        ["deps", "install", "--help"],
        ["deps", "uninstall", "--help"],
        ["tools", "install", "gatk"],
        ["library", "facts", "--genome", "joe"],
        ["library", "examples"],
        ["library", "examples", "--download", "phase3-chrmt-vcf"],
        ["ref", "needs", "--help"],
        ["ref", "clair3-onnx", "--help"],
        ["qc", "fake-data", "--help"],
        ["benchmark", "--help"],
        ["fastq", "merge", "--help"],
        ["pet-align", "--help"],
        ["info", "calculate-coverage", "--help"],
        ["info", "coverage-sample", "--help"],
        ["vcf", "gvcf-to-vcf", "--help"],
        ["bam", "to-cram", "--help"],
        ["bam", "to-bam", "--help"],
        ["bam", "unalign", "--help"],
        ["bam", "to-ubam", "--help"],
        ["qc", "multiqc-metrics", "--help"],
        ["mygenomes", "list", "--help"],
        ["mygenomes", "show", "--help"],
        ["mygenomes", "scan", "--help"],
        ["mygenomes", "import", "--help"],
        ["mygenomes", "add", "--help"],
        ["mygenomes", "remove", "--help"],
        ["mygenomes", "set", "--help"],
        ["mygenomes", "migrate", "--help"],
        ["sample", "show", "--help"],
        ["sample", "set", "--help"],
        ["sample", "unset", "--help"],
        ["sample", "detect-sex", "--help"],
        ["example-genome", "list", "--help"],
        ["example-genome", "download", "--help"],
        ["ref", "test-genome", "--help"],
        ["info", "--input", "/tmp/sample.bam"],
        ["vcf", "info", "--help"],
        ["fastq", "info", "--help"],
        ["raw", "info", "--help"],
        ["bam", "identify", "--help"],
        ["info", "--help"],
        ["info", "chip", "--help"],
        ["microarray", "--input", "/tmp/sample.cram"],
        ["extract", "--help"],
        ["extract", "region", "--help"],
        ["extract", "hirisplex-s", "--help"],
        ["vcf", "clair3-onnx", "--help"],
        ["raw", "--help"],
        ["raw", "compare", "--help"],
        ["raw", "phase", "--help"],
    ],
)
def test_retired_cli_commands_are_rejected_without_aliases(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
    _cli_parser_pair: tuple[argparse.ArgumentParser, argparse.ArgumentParser],
) -> None:
    root, base = _cli_parser_pair
    with pytest.raises(SystemExit) as exc:
        cli_parser.parse_args(root, base, argv)
    assert exc.value.code == 2
    assert capsys.readouterr().err


@pytest.mark.parametrize(
    ("old_cmd", "expected_to"),
    [
        ("bam to-cram", "cram"),
        ("bam to-bam", "bam"),
        ("bam unalign", "fastq"),
        ("bam to-ubam", "ubam"),
    ],
)
def test_reads_convert_migration_injects_to_selector_and_compact_recipe_selector(
    tmp_path: Path, old_cmd: str, expected_to: str
) -> None:
    old_op = old_cmd.replace(" ", "/")
    job_file = tmp_path / "conv-job.json"
    job_file.write_text(
        json.dumps(_job_doc("conv-job", old_op, old_cmd)),
        encoding="utf-8",
    )
    summary = migrate_paths([tmp_path])
    assert summary.rewritten == 1
    migrated = json.loads(job_file.read_text(encoding="utf-8"))
    assert migrated["op"] == "reads/convert"
    assert migrated["params"]["to"] == expected_to
    assert migrated["result"]["command"] == "reads convert"

    loaded = job_record.read_record(job_file)
    assert loaded is not None
    compact = loaded.view(full=False)
    assert compact["recipe_selector"] == expected_to


@pytest.mark.parametrize("old_op", sorted(RENAMED_OPS))
def test_retired_server_ops_are_not_registered(old_op: str) -> None:
    with pytest.raises(path_guard.RequestError) as exc:
        operation_specs.find_spec(old_op)
    assert exc.value.status == 404
    assert exc.value.code == "unknown_op"


def test_readers_have_no_read_time_fallback(tmp_path: Path) -> None:
    """Readers only understand current command/op names; no read-time shim."""
    old_manifest = tmp_path / "legacy.manifest.json"
    old_manifest.write_text(
        json.dumps(
            _manifest(
                "lineage mt-haplogroup",
                metrics={"haplogroup": "H1a", "haplogroup_quality": 0.99},
            )
        ),
        encoding="utf-8",
    )
    docs = multiqc.find_documents(tmp_path)
    assert docs[0][1]["command"] == "lineage mt-haplogroup"
    assert not multiqc.build_sections([docs[0][1]])

    guard = path_guard.PathGuard([tmp_path])
    served = queries.read_manifest(
        guard, queries.ManifestInputs(path=str(old_manifest), full=False)
    )
    assert served["command"] == "lineage mt-haplogroup"

    saved_job = tmp_path / "job-legacy.json"
    saved_job.write_text(
        json.dumps(_job_doc("job-legacy", "qc/ancestry", "qc ancestry")),
        encoding="utf-8",
    )
    loaded = job_record.read_record(saved_job)
    assert loaded is not None
    assert loaded.op == "qc/ancestry"
    assert loaded.result is not None
    assert loaded.result["command"] == "qc ancestry"


def test_migrate_paths_rewrites_tree_and_is_idempotent(tmp_path: Path) -> None:
    """Migration rewrites manifests, reports, jobs and last-run records atomically and idempotently."""
    sample_dir = tmp_path / "mygenomes" / "Alice" / "WGSEv6"
    sample_dir.mkdir(parents=True)
    jobs_dir = tmp_path / "state" / "server" / "jobs"
    jobs_dir.mkdir(parents=True)

    mt_manifest = sample_dir / "sample.mt.manifest.json"
    mt_manifest.write_text(
        json.dumps(
            _manifest(
                "lineage mt-haplogroup",
                metrics={
                    "haplogroup": "H1a",
                    "haplogroup_quality": 0.99,
                    "result_runs": [{"run": "r1", "command": "lineage mt-haplogroup"}],
                },
                run={
                    "id": "r1",
                    "children": [{"step": "mt", "command": "lineage mt-haplogroup"}],
                },
                inputs=[
                    {
                        "path": "/tmp/sample.cram",
                        "kind": "cram",
                        "role": "input",
                        "artifact": {"producer": {"command": "qc ancestry"}},
                    }
                ],
                outputs=[
                    {
                        "path": str(sample_dir / "mt.txt"),
                        "kind": "txt",
                        "role": "report",
                        "artifact": {
                            "producer": {"command": "lineage mt-haplogroup"},
                        },
                    }
                ],
            )
        ),
        encoding="utf-8",
    )

    report_manifest = sample_dir / "report.manifest.json"
    report_manifest.write_text(
        json.dumps(
            _manifest(
                "report",
                details={
                    "schema": REPORT_SCHEMA,
                    "sections": {
                        "pgx": {"sources": [{"command": "vcf pharmcat"}]},
                        "ancestry": {"sources": [{"command": "qc ancestry"}]},
                    },
                },
            )
        ),
        encoding="utf-8",
    )

    standalone_report = sample_dir / "personal.report.json"
    standalone_report.write_text(
        json.dumps(
            {
                "schema": REPORT_SCHEMA,
                "sections": {
                    "acmg_research": {"sources": [{"command": "vcf acmg"}]},
                },
            }
        ),
        encoding="utf-8",
    )

    saved_job = jobs_dir / "job-legacy.json"
    saved_job.write_text(
        json.dumps(
            _job_doc(
                "job-legacy",
                "qc/ancestry",
                "qc ancestry",
                invocation={
                    "argv": [
                        "wgsextract",
                        "--config",
                        "/tmp/c.toml",
                        "--debug",
                        "qc",
                        "ancestry",
                        "--input",
                        "/tmp/my sample.cram",
                    ],
                    "shell": "posix",
                    "command": (
                        "wgsextract --config /tmp/c.toml --debug qc ancestry "
                        "--input '/tmp/my sample.cram'"
                    ),
                },
            )
        ),
        encoding="utf-8",
    )

    last_run = tmp_path / "state" / "last-run.json"
    last_run.write_text(
        json.dumps(
            {
                "schema": LAST_RUN_SCHEMA,
                "result": _manifest("typing cyp2d6"),
                "log_file": None,
                "log_tail": [],
            }
        ),
        encoding="utf-8",
    )

    first = migrate_paths([tmp_path])
    assert first.version == MIGRATION_VERSION
    assert first.scanned == 5
    assert first.rewritten == 5
    assert first.unchanged == 0
    assert first.skipped == 0

    # Verify every rewritten file and that readers now recognise them directly.
    mt_doc = json.loads(mt_manifest.read_text(encoding="utf-8"))
    assert mt_doc["command"] == "lineage mt"
    assert mt_doc["run"]["children"][0]["command"] == "lineage mt"
    assert (
        mt_doc["inputs"][0]["artifact"]["producer"]["command"] == "ancestry admixture"
    )
    assert mt_doc["outputs"][0]["artifact"]["producer"]["command"] == "lineage mt"
    assert mt_doc["metrics"]["result_runs"][0]["command"] == "lineage mt"

    assert any(s.id == "lineage" for s in multiqc.build_sections([mt_doc]))
    assert [s.command for s in personal_report.collect_sources(sample_dir)] == [
        "lineage mt"
    ]
    assert release_recheck.load_manifest(mt_manifest)["command"] == "lineage mt"

    rep_doc = json.loads(report_manifest.read_text(encoding="utf-8"))
    assert (
        rep_doc["details"]["sections"]["pgx"]["sources"][0]["command"] == "health pgx"
    )
    assert (
        rep_doc["details"]["sections"]["ancestry"]["sources"][0]["command"]
        == "ancestry admixture"
    )
    delta = run_delta.compare(mt_manifest, mt_manifest)
    assert delta["before"]["command"] == "lineage mt"

    standalone_doc = json.loads(standalone_report.read_text(encoding="utf-8"))
    assert (
        standalone_doc["sections"]["acmg_research"]["sources"][0]["command"]
        == "health acmg"
    )

    loaded_job = job_record.read_record(saved_job)
    assert loaded_job is not None
    assert loaded_job.op == "ancestry/admixture"
    assert loaded_job.result is not None
    assert loaded_job.result["command"] == "ancestry admixture"
    # Renamed jobs drop the cached Copy Command invocation rather than rebuilding it.
    assert loaded_job.invocation is None

    last_doc = json.loads(last_run.read_text(encoding="utf-8"))
    assert last_doc["result"]["command"] == "health cyp2d6"

    # Idempotent: a second pass rewrites nothing and leaves mtimes intact.
    mtimes_before = {
        p: p.stat().st_mtime_ns
        for p in (mt_manifest, report_manifest, standalone_report, saved_job, last_run)
    }
    second = migrate_paths([tmp_path])
    assert second.scanned == 5
    assert second.rewritten == 0
    assert second.unchanged == 5
    assert second.skipped == 0
    for path, before_ns in mtimes_before.items():
        assert path.stat().st_mtime_ns == before_ns


def test_migrate_paths_leaves_non_manifest_files_untouched(tmp_path: Path) -> None:
    foreign_json = tmp_path / "other.json"
    foreign_text = (
        '{"schema": "other.tool/1", "command": "qc ancestry", "op": "qc/ancestry"}\n'
    )
    foreign_json.write_text(foreign_text, encoding="utf-8")

    malformed_json = tmp_path / "broken.json"
    malformed_text = '{"command": "qc ancestry"'
    malformed_json.write_text(malformed_text, encoding="utf-8")

    plain_text = tmp_path / "notes.txt"
    plain_body = "Ran qc ancestry and vcf pharmcat yesterday.\n"
    plain_text.write_text(plain_body, encoding="utf-8")

    summary = migrate_paths([tmp_path])
    assert summary.scanned == 2
    assert summary.rewritten == 0
    assert summary.unchanged == 2
    assert summary.skipped == 0

    assert foreign_json.read_text(encoding="utf-8") == foreign_text
    assert malformed_json.read_text(encoding="utf-8") == malformed_text
    assert plain_text.read_text(encoding="utf-8") == plain_body


def test_migrate_paths_rewrites_analyze_journal_command_metadata(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core.steps import ResumePolicy, Step, StepJournal

    path = tmp_path / "analyze.steps.json"
    workflow = "analyze comprehensive"
    input_path = str(tmp_path / "vcf chain-annotate.vcf.gz")
    with StepJournal(path, workflow, ResumePolicy()) as journal:
        step = Step(
            "annotate:snp",
            params={"command": ["vcf", "chain-annotate", "--input", input_path]},
        )
        with journal.running(journal.decide(step)) as run:
            run.metrics["result_runs"] = [
                {"run": "child", "command": "vcf chain-annotate"}
            ]
            output = tmp_path / "annotated.vcf"
            output.touch()
            run.add_output(
                output,
                result_producer={"run": "child", "command": "vcf chain-annotate"},
            )
        # Do not turn an unverifiable completion key into a trusted one.
        with journal.running(
            journal.decide(Step("annotate:other", params=step.params))
        ):
            pass
    old = json.loads(path.read_text(encoding="utf-8"))
    old["steps"]["annotate:other"]["key"] = "0" * 64
    path.write_text(json.dumps(old), encoding="utf-8")

    assert migrate_paths([tmp_path]).rewritten == 1
    updated_params = {"command": ["annotate", "chain", "--input", input_path]}
    with StepJournal(path, "workflow run", ResumePolicy()) as journal:
        decision = journal.check(Step("annotate:snp", params=updated_params))
        assert not decision.run
        assert decision.metrics["result_runs"] == [
            {"run": "child", "command": "annotate chain"}
        ]
        assert decision.outputs[0]["result_producer"]["command"] == "annotate chain"
        assert journal.check(Step("annotate:other", params=updated_params)).run
    assert migrate_paths([tmp_path]).rewritten == 0


def test_migrate_paths_rewrites_sample_workspace_output_index(tmp_path: Path) -> None:
    from wgsextract_cli.core.sample_workspace import SampleWorkspace

    workspace = SampleWorkspace(tmp_path)
    workspace.path.write_text(
        "schema = 'wgsextract.sample/1'\n"
        "[override]\n"
        "sex = 'female'\n"
        "[outputs.'sample.manifest.json']\n"
        "command = 'vcf chain-annotate'\n"
        "status = 'ok'\n",
        encoding="utf-8",
    )
    assert migrate_paths([tmp_path]).rewritten == 1
    migrated = workspace.path.read_text(encoding="utf-8")
    assert tomllib.loads(migrated) == {
        "schema": "wgsextract.sample/1",
        "override": {"sex": "female"},
        "outputs": {
            "sample.manifest.json": {"command": "annotate chain", "status": "ok"}
        },
    }
    assert migrate_paths([tmp_path]).rewritten == 0
    assert workspace.path.read_text(encoding="utf-8") == migrated


def test_migrate_paths_survives_read_only_file(tmp_path: Path) -> None:
    readonly = tmp_path / "readonly.manifest.json"
    writable = tmp_path / "writable.manifest.json"
    readonly.write_text(json.dumps(_manifest("vcf pharmcat")), encoding="utf-8")
    writable.write_text(json.dumps(_manifest("typing hla")), encoding="utf-8")
    os.chmod(readonly, 0o444)
    try:
        summary = migrate_paths([tmp_path])
        assert summary.scanned == 2
        assert summary.rewritten == 1
        assert summary.skipped == 1
        assert (
            json.loads(writable.read_text(encoding="utf-8"))["command"] == "health hla"
        )
        assert (
            json.loads(readonly.read_text(encoding="utf-8"))["command"]
            == "vcf pharmcat"
        )
        # No leftover temporary files.
        assert sorted(p.name for p in tmp_path.iterdir()) == [
            "readonly.manifest.json",
            "writable.manifest.json",
        ]
    finally:
        os.chmod(readonly, 0o644)


def test_ensure_migrated_uses_version_marker_in_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    first_file = work_dir / "a.manifest.json"
    first_file.write_text(json.dumps(_manifest("score pgs")), encoding="utf-8")

    # Point default targets away from the host's real workspace.
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.mygenomes_library", lambda: str(work_dir)
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"output_directory": str(work_dir)}
    )

    first = ensure_migrated(state_dir=state_dir)
    assert first is not None
    assert first.rewritten == 1
    assert json.loads(first_file.read_text(encoding="utf-8"))["command"] == "health pgs"

    marker = state_dir / MARKER_FILENAME
    marker_doc = json.loads(marker.read_text(encoding="utf-8"))
    assert marker_doc["schema"] == MARKER_SCHEMA
    assert marker_doc["version"] == MIGRATION_VERSION

    # Second call short-circuits via the marker.
    second_file = work_dir / "b.manifest.json"
    second_file.write_text(json.dumps(_manifest("qc roh")), encoding="utf-8")
    assert ensure_migrated(state_dir=state_dir) is None
    assert json.loads(second_file.read_text(encoding="utf-8"))["command"] == "qc roh"

    # Bumping MIGRATION_VERSION triggers a fresh pass.
    monkeypatch.setattr(command_migration, "MIGRATION_VERSION", MIGRATION_VERSION + 1)
    third = ensure_migrated(state_dir=state_dir)
    assert third is not None
    assert third.rewritten == 1
    assert (
        json.loads(second_file.read_text(encoding="utf-8"))["command"] == "ancestry roh"
    )


def test_mygenomes_migrate_command_rewrites_explicit_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "mygenomes"
    lib.mkdir()
    extra = tmp_path / "extra"
    extra.mkdir()
    state_dir = tmp_path / "state"
    manifest = extra / "sample.manifest.json"
    manifest.write_text(json.dumps(_manifest("panel audit")), encoding="utf-8")

    monkeypatch.setattr(
        "wgsextract_cli.core.last_run.state_directory", lambda: state_dir
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )

    result = api.library.migrate(
        api.library.LibraryMigrateParams(mygenomes_library=lib, paths=(extra,))
    )
    assert result.status == "ok"
    assert result.details is not None
    assert result.details["rewritten"] == 1
    assert (
        json.loads(manifest.read_text(encoding="utf-8"))["command"]
        == "health panel audit"
    )


def test_migrate_follows_top_level_symlink_but_not_nested_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_lib = tmp_path / "external_drive" / "mygenomes"
    real_lib.mkdir(parents=True)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_file = tmp_path / "outside_file.manifest.json"

    in_lib = real_lib / "sample.manifest.json"
    in_lib.write_text(json.dumps(_manifest("vcf acmg")), encoding="utf-8")
    in_outside_dir = outside_dir / "other.manifest.json"
    in_outside_dir.write_text(json.dumps(_manifest("typing smn")), encoding="utf-8")
    outside_file.write_text(json.dumps(_manifest("qc roh")), encoding="utf-8")

    linked_lib = tmp_path / "mygenomes_link"
    try:
        linked_lib.symlink_to(real_lib, target_is_directory=True)
        (real_lib / "nested_dir_link").symlink_to(outside_dir, target_is_directory=True)
        (real_lib / "nested_file.manifest.json").symlink_to(outside_file)
    except OSError:
        pytest.skip("Symlinks not supported in this environment.")

    state_dir = tmp_path / "state"
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"mygenomes_library": str(linked_lib)}
    )

    summary = ensure_migrated(state_dir=state_dir)
    assert summary is not None
    assert summary.rewritten == 1
    assert json.loads(in_lib.read_text(encoding="utf-8"))["command"] == "health acmg"
    assert (
        json.loads(in_outside_dir.read_text(encoding="utf-8"))["command"]
        == "typing smn"
    )
    assert json.loads(outside_file.read_text(encoding="utf-8"))["command"] == "qc roh"


def test_migrate_skips_foreign_json_without_parsing_and_survives_recursion_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    foreign = tmp_path / "huge_foreign.json"
    foreign.write_text('{"tool": "other", "values": [1, 2, 3]}\n', encoding="utf-8")

    deep_load = tmp_path / "deep_load.json"
    deep_load.write_text(
        '{"schema": "wgsextract.result/1", "tag": "load_boom"}', encoding="utf-8"
    )

    deep_dump = tmp_path / "deep_dump.manifest.json"
    deep_dump.write_text(
        json.dumps(_manifest("qc roh", details={"tag": "dump_boom"})), encoding="utf-8"
    )

    valid = tmp_path / "valid.manifest.json"
    valid.write_text(json.dumps(_manifest("typing smn")), encoding="utf-8")

    real_loads = json.loads
    real_dumps = json.dumps
    parsed_payloads: list[str] = []
    loads_recursion_hits = 0
    dumps_recursion_hits = 0

    def tracking_loads(text: str) -> object:
        nonlocal loads_recursion_hits
        parsed_payloads.append(text)
        if "load_boom" in text:
            loads_recursion_hits += 1
            raise RecursionError("maximum recursion depth exceeded")
        return real_loads(text)

    def tracking_dumps(obj: object, *args: object, **kwargs: object) -> str:
        nonlocal dumps_recursion_hits
        if (
            isinstance(obj, dict)
            and isinstance(obj.get("details"), dict)
            and obj["details"].get("tag") == "dump_boom"
        ):
            dumps_recursion_hits += 1
            raise RecursionError("maximum recursion depth exceeded in encoder")
        return real_dumps(obj, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(json, "loads", tracking_loads)
    monkeypatch.setattr(json, "dumps", tracking_dumps)

    with caplog.at_level(logging.WARNING):
        summary = migrate_paths([tmp_path])
    assert loads_recursion_hits == 1
    assert dumps_recursion_hits == 1
    assert summary.scanned == 4
    assert summary.rewritten == 1
    assert summary.unchanged == 2
    assert summary.skipped == 1
    assert str(deep_dump) in summary.skipped_files
    assert any("Could not rewrite" in r.message for r in caplog.records)
    assert real_loads(valid.read_text(encoding="utf-8"))["command"] == "health smn"
    assert real_loads(deep_dump.read_text(encoding="utf-8"))["command"] == "qc roh"
    assert not any("other" in payload for payload in parsed_payloads)


def test_shellcheck_config_keeps_lf_with_windows_autocrlf(tmp_path: Path) -> None:
    """ShellCheck rejects CRLF in its config even when every script has LF."""
    (tmp_path / ".gitattributes").write_bytes((ROOT / ".gitattributes").read_bytes())
    config = tmp_path / ".shellcheckrc"
    config.write_bytes(b"external-sources=true\n")
    for args in (["init", "-q"], ["add", "."]):
        subprocess.run(
            ["git", "-c", "core.autocrlf=true", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
    config.unlink()
    subprocess.run(
        ["git", "-c", "core.autocrlf=true", "checkout-index", "--all"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    assert config.read_bytes() == b"external-sources=true\n"


def test_gitattributes_patterns_match_existing_files() -> None:
    """Every path-bearing pattern in .gitattributes must still match a file."""
    unmatched: list[str] = []
    for line in (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        pattern = stripped.split()[0]
        # Avoid ROOT.glob(var), which ci_test_dependencies treats as a repo-wide "**" input.
        if "/" in pattern and not any(
            glob.iglob(pattern, root_dir=ROOT, recursive=True)
        ):
            unmatched.append(pattern)
    assert not unmatched, f".gitattributes patterns matched no files: {unmatched}"


def test_migrate_paths_rewrites_phase2_reads_and_upgrades_v1_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 2 migrates retired reads manifests/jobs and runs when a v1 marker exists."""
    lib = tmp_path / "mygenomes"
    jobs_dir = tmp_path / "state" / "server" / "jobs"
    lib.mkdir()
    jobs_dir.mkdir(parents=True)
    state_dir = tmp_path / "state"
    (state_dir / MARKER_FILENAME).write_text(
        json.dumps(
            {
                "schema": MARKER_SCHEMA,
                "version": 1,
                "migrated_roots": [str(lib.resolve()), str(jobs_dir.resolve())],
            }
        ),
        encoding="utf-8",
    )
    (lib / "align.manifest.json").write_text(
        json.dumps(_manifest("align")), encoding="utf-8"
    )
    (lib / "sort.manifest.json").write_text(
        json.dumps(_manifest("bam sort")), encoding="utf-8"
    )
    (jobs_dir / "job-realign.json").write_text(
        json.dumps(_job_doc("job-realign", "realign", "realign")), encoding="utf-8"
    )
    (jobs_dir / "job-subset.json").write_text(
        json.dumps(_job_doc("job-subset", "extract/bam-subset", "extract bam-subset")),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"mygenomes_library": str(lib)}
    )

    summary = ensure_migrated(state_dir=state_dir)
    assert summary is not None and summary.version == MIGRATION_VERSION
    assert summary.rewritten == 4
    assert (
        json.loads((lib / "align.manifest.json").read_text())["command"]
        == "reads align"
    )
    assert (
        json.loads((lib / "sort.manifest.json").read_text())["command"] == "reads sort"
    )
    realign_job = json.loads((jobs_dir / "job-realign.json").read_text())
    assert realign_job["op"] == "reads/realign"
    assert realign_job["result"]["command"] == "reads realign"
    subset_job = json.loads((jobs_dir / "job-subset.json").read_text())
    assert subset_job["op"] == "reads/subset"
    assert subset_job["result"]["command"] == "reads subset"


def test_v4_migrates_variant_commands_and_saved_repair_hints_from_v3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "mygenomes"
    state_dir = tmp_path / "state"
    jobs_dir = state_dir / "server" / "jobs"
    library.mkdir()
    jobs_dir.mkdir(parents=True)
    marker = state_dir / MARKER_FILENAME
    marker.write_text(
        json.dumps(
            {
                "schema": MARKER_SCHEMA,
                "version": 3,
                "migrated_roots": [str(library.resolve()), str(jobs_dir.resolve())],
            }
        ),
        encoding="utf-8",
    )
    manifest = library / "sample.manifest.json"
    manifest.write_text(json.dumps(_manifest("vcf clinvar")), encoding="utf-8")
    job = jobs_dir / "job-filter.json"
    # The job itself hasn't changed names, but its saved repair action has.
    doc = _job_doc("job-filter", "vcf/filter", "vcf filter")
    doc["error"] = {"repair_op": "vcf/bgzf", "repair": {"op": "vcf/bgzf"}}
    job.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"mygenomes_library": str(library)}
    )

    summary = ensure_migrated(state_dir=state_dir)

    assert summary is not None and summary.rewritten == 2
    assert (
        json.loads(marker.read_text(encoding="utf-8"))["version"] == MIGRATION_VERSION
    )
    assert (
        json.loads(manifest.read_text(encoding="utf-8"))["command"]
        == "annotate clinvar"
    )
    migrated = json.loads(job.read_text(encoding="utf-8"))
    assert migrated["op"] == "vcf/filter"
    assert migrated["error"] == {
        "repair_op": "vcf/compress",
        "repair": {"op": "vcf/compress"},
    }
    assert ensure_migrated(state_dir=state_dir) is None


_LEFT_CMD = frozenset(string.ascii_letters + string.digits + "_-")
_RIGHT_CMD = frozenset(string.ascii_letters + string.digits + "_/-")
_IDENT_CHARS = frozenset(string.ascii_letters + string.digits + "_")
_QUOTE_CHARS = frozenset("\"'`")
_OP_SEPARATORS = ("/", "%2F", "%2f")
_IDENT_ANCHORS = (
    "api.align",
    "AlignParams",
    "RealignParams",
    "BasecallParams",
    "api.pet",
    "PetAlignParams",
    "api.fastq.merge",
    "FastqMergeParams",
)


def _find_literal_bounded(
    text: str,
    token: str,
    left: frozenset[str],
    right: frozenset[str],
    guard_prefix: str | None = None,
) -> bool:
    n = len(text)
    tlen = len(token)
    pos = text.find(token)
    while pos != -1:
        end = pos + tlen
        if (pos == 0 or text[pos - 1] not in left) and (
            end == n or text[end] not in right
        ):
            if (
                guard_prefix is None
                or text[max(0, pos - len(guard_prefix)) : pos] != guard_prefix
            ):
                return True
        pos = text.find(token, pos + 1)
    return False


@functools.cache
def _retired_scanner_tables() -> tuple[
    tuple[tuple[str, tuple[str, ...]], ...],
    tuple[tuple[str, tuple[str, ...]], ...],
    tuple[str, ...],
    re.Pattern[str],
    re.Pattern[str],
    tuple[
        tuple[tuple[str, str], tuple[tuple[str, str, str, re.Pattern[str]], ...]], ...
    ],
]:
    unambiguous = sorted(
        (
            k
            for k in RENAMED_COMMANDS
            if k not in _ENGLISH_PHRASE_COMMANDS
            and k not in _SINGLE_WORD_COMMANDS
            and k not in _BARE_GROUP_COMMANDS
        ),
        key=len,
        reverse=True,
    )
    unambiguous_ops = sorted(
        (
            k
            for k in RENAMED_OPS
            if "/" in k
            and k not in _SINGLE_WORD_COMMANDS
            and k not in _BARE_GROUP_COMMANDS
        ),
        key=len,
        reverse=True,
    )
    cmd_groups: dict[str, list[str]] = defaultdict(list)
    for k in unambiguous:
        parts = k.split()
        cmd_groups[parts[0] + " " if len(parts) > 1 else k].append(k)
    op_groups: dict[str, list[str]] = defaultdict(list)
    for k in unambiguous_ops:
        group = k.split("/", 1)[0]
        for sep in _OP_SEPARATORS:
            # An encoded separator can't end a name: library%2Ffacts%2Fset is current.
            if sep == "/" or k.replace("/", " ") not in _BARE_GROUP_COMMANDS:
                op_groups[group + sep].append(k.replace("/", sep))

    english_phrases = tuple(sorted(_ENGLISH_PHRASE_COMMANDS, key=len, reverse=True))
    single_words = tuple(sorted(_SINGLE_WORD_COMMANDS, key=len, reverse=True))
    bare_group_patterns = tuple(
        rf"{re.escape(group)}(?![A-Za-z0-9_/-])"
        rf"(?!\s+(?:{'|'.join(re.escape(sub) for sub in subs)}|--help|-h)(?![A-Za-z0-9_-]))"
        for group, subs in sorted(_BARE_GROUP_COMMANDS.items())
    )
    wgse_alternatives = [
        *(
            rf"{re.escape(w)}(?![A-Za-z0-9_/-])"
            for w in sorted((*english_phrases, *single_words), key=len, reverse=True)
        ),
        *bare_group_patterns,
    ]
    wgse_rx = re.compile(r"wgsextract (" + "|".join(wgse_alternatives) + r")")
    ops_single = tuple(
        sorted(
            (*single_words, *(g.replace(" ", "/") for g in _BARE_GROUP_COMMANDS)),
            key=len,
            reverse=True,
        )
    )
    ops_rx = re.compile(
        r"/ops/(" + "|".join(re.escape(w) for w in ops_single) + r")(?![A-Za-z0-9_/-])"
    )

    pair_groups: dict[str, list[tuple[str, str, str, re.Pattern[str]]]] = defaultdict(
        list
    )
    for old in sorted(RENAMED_COMMANDS):
        parts = old.split()
        if len(parts) == 2:
            a, b = parts
            kept = "|".join(_BARE_GROUP_COMMANDS.get(old, ()))
            # A verb held in a variable can't be judged here.
            followed = rf"(?!\s*,\s*(?:[\"'](?:{kept})[\"']|[a-z_]+\b))" if kept else ""
            pair_groups[a].append(
                (
                    old,
                    f'"{b}"',
                    f"'{b}'",
                    re.compile(
                        # A Literal type is a set of values, not CLI arguments.
                        rf'(?<!Literal\[)(["\']){re.escape(a)}\1\s*,\s*(["\']){re.escape(b)}\2{followed}'
                    ),
                )
            )
    return (
        tuple((pfx, tuple(toks)) for pfx, toks in cmd_groups.items()),
        tuple((pfx, tuple(toks)) for pfx, toks in op_groups.items()),
        english_phrases,
        wgse_rx,
        ops_rx,
        tuple(((f'"{a}"', f"'{a}'"), tuple(items)) for a, items in pair_groups.items()),
    )


@functools.cache
def _retired_word_tables() -> tuple[
    tuple[
        tuple[
            bytes,
            tuple[tuple[bytes, str | None, tuple[tuple[bytes, str], ...]], ...],
            tuple[tuple[bytes, str | None, tuple[tuple[bytes, str], ...]], ...],
            tuple[
                tuple[
                    bytes,
                    bytes,
                    tuple[tuple[str, bytes, bytes, re.Pattern[str]], ...],
                ],
                ...,
            ],
        ],
        ...,
    ],
    tuple[tuple[bytes, str, str | None], ...],
    tuple[tuple[bytes, str], ...],
    re.Pattern[str],
    re.Pattern[str],
]:
    """Group cmd, op and argv-pair tables by shared first word for byte prefiltering."""
    (
        cmd_groups,
        op_groups,
        english_phrases,
        wgse_rx,
        ops_rx,
        pair_groups,
    ) = _retired_scanner_tables()
    by_word: dict[
        str,
        tuple[
            list[tuple[bytes, str | None, tuple[tuple[bytes, str], ...]]],
            list[tuple[bytes, str | None, tuple[tuple[bytes, str], ...]]],
            list[
                tuple[
                    bytes,
                    bytes,
                    tuple[tuple[str, bytes, bytes, re.Pattern[str]], ...],
                ]
            ],
        ],
    ] = {}

    def _bucket(word: str):
        bucket = by_word.get(word)
        if bucket is None:
            bucket = ([], [], [])
            by_word[word] = bucket
        return bucket

    for pfx, toks in cmd_groups:
        word = pfx[:-1] if pfx.endswith(" ") else pfx
        # In `tabix -p vcf gnomad.vcf.gz`, `vcf` is the format preset.
        guard = {"panel ": "health ", "vcf ": "tabix -p "}.get(pfx)
        _bucket(word)[0].append(
            (pfx.encode("utf-8"), guard, tuple((t.encode("utf-8"), t) for t in toks))
        )
    for pfx, toks in op_groups:
        for sep in _OP_SEPARATORS:
            if pfx.endswith(sep):
                word = pfx[: -len(sep)]
                if word == "panel":
                    guard = "health" + sep
                elif pfx == "vcf/":
                    # Real Python source paths live under src/wgsextract_cli/commands/vcf/*.py.
                    guard = "commands/"
                else:
                    guard = None
                _bucket(word)[1].append(
                    (
                        pfx.encode("utf-8"),
                        guard,
                        tuple((t.encode("utf-8"), t) for t in toks),
                    )
                )
                break
    for (dq_a, sq_a), items in pair_groups:
        word = dq_a[1:-1]
        _bucket(word)[2].append(
            (
                dq_a.encode("utf-8"),
                sq_a.encode("utf-8"),
                tuple(
                    (label, dq_b.encode("utf-8"), sq_b.encode("utf-8"), rx)
                    for label, dq_b, sq_b, rx in items
                ),
            )
        )
    word_tables = tuple(
        (w.encode("utf-8"), tuple(cmds), tuple(ops), tuple(pairs))
        for w, (cmds, ops, pairs) in by_word.items()
    )
    english_entries = tuple(
        (tok.encode("utf-8"), tok, "health " if tok.startswith("panel ") else None)
        for tok in english_phrases
    )
    ident_entries = tuple((tok.encode("utf-8"), tok) for tok in _IDENT_ANCHORS)
    return word_tables, english_entries, ident_entries, wgse_rx, ops_rx


_CLI_ENTRY_RX = re.compile(
    r"(?:(?<![A-Za-z0-9_./-])(?:wgsextract(?:\.exe)?|run-wgsextract\.(?:sh|ps1))"
    r"|python3?\s+-m\s+wgsextract_cli(?:\.main)?"
    r'|"?\$\{?WGSE\}?"?)'
    r"(?=\s|$)"
)
_PS_WRAPPER_PREFIX_RX = re.compile(
    r'(?:Invoke-Wgse\b|\bW\s+"[^"]+"|\bStep\s+"[^"]+")[^\n@]*@\('
)
_PS_ARRAY_START_RX = re.compile(r"@\(")
_SHELL_STOP_TOKENS = frozenset(
    {";", "|", "&&", "||", "&", ">", ">>", "<", "2>&1", "1>&2"}
)


@functools.cache
def _cli_caller_metadata() -> tuple[frozenset[str], frozenset[str]]:
    from wgsextract_cli.core.config import settings_suspended

    with settings_suspended():
        root_parser, base_parser = cli_parser.build_parser()
    current_top = {
        entry.path.split()[0] for entry in cli_help.command_index(root_parser)
    }
    retired_top = frozenset(k.split()[0] for k in RENAMED_COMMANDS) - current_top
    global_val_opts = frozenset(
        opt
        for action in base_parser._actions
        if action.option_strings and action.nargs != 0
        for opt in action.option_strings
    )
    return retired_top, global_val_opts


def _check_cli_argv(
    tokens: list[str],
    retired_top: frozenset[str],
    global_val_opts: frozenset[str],
) -> set[str]:
    hits: set[str] = set()
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in _SHELL_STOP_TOKENS:
            break
        if tok.startswith("-"):
            i += 2 if ("=" not in tok and tok in global_val_opts) else 1
            continue
        if tok in retired_top:
            hits.add(f"cli:{tok}")
        elif tok in _BARE_GROUP_COMMANDS:
            nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
            if nxt not in (*_BARE_GROUP_COMMANDS[tok], "-h", "--help"):
                hits.add(f"cli:{tok}")
        elif i + 1 < len(tokens) and f"{tok} {tokens[i + 1]}" in RENAMED_COMMANDS:
            pair = f"{tok} {tokens[i + 1]}"
            verb = tokens[i + 2] if i + 2 < len(tokens) else ""
            if verb not in (*_BARE_GROUP_COMMANDS.get(pair, ()), "-h", "--help"):
                hits.add(f"cli:{pair}")
        break
    return hits


def _split_shell_tokens(rest: str) -> list[str]:
    rest = re.split(r"\s+#", rest, maxsplit=1)[0]
    try:
        lex = shlex.shlex(rest, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        return list(lex)
    except ValueError:
        return [tok.strip("\"'") for tok in rest.split() if tok.strip("\"'")]


def _is_cli_caller_file(rel: str) -> bool:
    return (
        rel.endswith((".ps1", ".sh"))
        or rel == "justfile"
        or rel.startswith(".github/workflows/")
        or Path(rel).name == "pixi.toml"
    )


def _scan_cli_caller_text(
    rel: str,
    text: str,
    retired_top: frozenset[str],
    global_val_opts: frozenset[str],
) -> set[str]:
    hits: set[str] = set()
    joined = re.sub(r"(?:\\|`)\r?\n[ \t]*", " ", text)
    for line in joined.splitlines():
        if line.lstrip().startswith("#"):
            continue
        for m in _CLI_ENTRY_RX.finditer(line):
            tokens = _split_shell_tokens(line[m.end() :].strip())
            hits.update(_check_cli_argv(tokens, retired_top, global_val_opts))

    if rel.endswith(".ps1"):
        for m in _PS_WRAPPER_PREFIX_RX.finditer(text):
            tokens = extract_ps_array_tokens(text, m.end() - 1)
            if "wgsextract" in tokens:
                tokens = tokens[tokens.index("wgsextract") + 1 :]
            hits.update(_check_cli_argv(tokens, retired_top, global_val_opts))
        for m in _PS_ARRAY_START_RX.finditer(text):
            tokens = extract_ps_array_tokens(text, m.end() - 1)
            if "wgsextract" in tokens:
                after = tokens[tokens.index("wgsextract") + 1 :]
                hits.update(_check_cli_argv(after, retired_top, global_val_opts))

    if Path(rel).name == "pixi.toml":
        try:
            doc = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            doc = {}
        task_tables: list[dict[str, object]] = []
        if isinstance(doc.get("tasks"), dict):
            task_tables.append(doc["tasks"])
        features = doc.get("feature")
        if isinstance(features, dict):
            for feat in features.values():
                if isinstance(feat, dict) and isinstance(feat.get("tasks"), dict):
                    task_tables.append(feat["tasks"])
        for tbl in task_tables:
            for spec in tbl.values():
                cmd = spec.get("cmd") if isinstance(spec, dict) else spec
                if isinstance(cmd, list):
                    toks = [str(item) for item in cmd]
                    if "wgsextract" in toks:
                        hits.update(
                            _check_cli_argv(
                                toks[toks.index("wgsextract") + 1 :],
                                retired_top,
                                global_val_opts,
                            )
                        )
                    elif (
                        len(toks) >= 3
                        and toks[1] == "-m"
                        and toks[2] in {"wgsextract_cli", "wgsextract_cli.main"}
                    ):
                        hits.update(
                            _check_cli_argv(toks[3:], retired_top, global_val_opts)
                        )
                elif isinstance(cmd, str):
                    for m in _CLI_ENTRY_RX.finditer(cmd):
                        toks = _split_shell_tokens(cmd[m.end() :].strip())
                        hits.update(_check_cli_argv(toks, retired_top, global_val_opts))
    return hits


def _anchored_finditer(
    rx: re.Pattern[str], text: str, anchors: tuple[str, ...]
) -> list[re.Match[str]]:
    """Return ``rx.finditer(text)`` for a pattern whose matches start at an anchor.

    Lookbehinds still see text before the anchor, so trying ``rx.match`` only at
    anchor offsets keeps the same non-overlapping matches without making the
    regex engine try every offset.
    """
    starts: set[int] = set()
    for anchor in anchors:
        pos = text.find(anchor)
        while pos != -1:
            starts.add(pos)
            pos = text.find(anchor, pos + 1)
    matches: list[re.Match[str]] = []
    resume = 0
    for pos in sorted(starts):
        if pos < resume:
            continue
        m = rx.match(text, pos)
        if m is not None:
            matches.append(m)
            resume = m.end()
    return matches


def _bare_group_may_match(text: str, bare: str) -> bool:
    """Cheap necessary condition for the bare-group regex in the scanner.

    Three branches need ``bare`` followed by a quote; the other needs
    ``bare``, whitespace, ``--`` and one of four option names.
    """
    return (
        f'{bare}"' in text
        or f"{bare}'" in text
        or re.search(rf"{re.escape(bare)}\s+--(?:detailed|input|json|no-cache)", text)
        is not None
    )


def _find_retired_command_references(
    root: Path, *, exhaustive_regex_scan: bool = False
) -> list[str]:
    """List tracked files under ``root`` that still name retired commands.

    ``exhaustive_regex_scan`` runs every per-file regex over the whole text, as
    the scanner did before #2297; the default skips offsets and files where a
    match is impossible and must report the same findings.
    """
    (
        word_tables,
        english_entries,
        ident_entries,
        wgse_rx,
        ops_rx,
    ) = _retired_word_tables()
    retired_top, global_val_opts = _cli_caller_metadata()
    findings: list[str] = []
    root_str = str(root)

    # Filter paths before reading files. A whole-tree git grep -E also ran
    # the entire alternation over compressed assets on hosted Macs.
    for name in git_bytes("ls-files", "-z", cwd=root).split(b"\0"):
        if not name:
            continue
        rel = os.fsdecode(name)
        if (
            _is_allowed(rel)
            or "vendor" in rel.split("/")[:-1]
            or Path(rel).suffix.lower() in _BINARY_SUFFIXES
        ):
            continue
        full = os.path.join(root_str, rel)
        if os.path.islink(full):
            continue
        try:
            with open(full, "rb") as handle:
                raw = handle.read()
        except OSError:
            continue
        if rel == "contracts/output-contracts.json":
            # Keep this exact stable field meaning from the shipped baseline.
            raw = raw.replace(b"The subcommand path that ran, e.g. 'vcf snp'.", b"")
        hits: set[str] = set()
        text: str | None = None
        invalid_utf8 = False

        def _ensure_text(payload: bytes = raw) -> str | None:
            nonlocal text, invalid_utf8
            if text is not None:
                return text
            if invalid_utf8:
                return None
            try:
                text = payload.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            except UnicodeDecodeError:
                invalid_utf8 = True
                return None
            return text

        is_schema_json = rel.endswith(".schema.json")
        for w_bytes, cmd_entries, op_entries, pair_entries in word_tables:
            if w_bytes not in raw:
                continue
            for pfx_b, guard, toks in cmd_entries:
                if pfx_b in raw:
                    for tok_b, tok in toks:
                        if tok_b in raw:
                            decoded = _ensure_text()
                            if decoded is None:
                                break
                            if _find_literal_bounded(
                                decoded, tok, _LEFT_CMD, _RIGHT_CMD, guard
                            ):
                                hits.add(tok)
                    if invalid_utf8:
                        break
            if invalid_utf8:
                break
            for pfx_b, guard, toks in op_entries:
                if pfx_b in raw:
                    for tok_b, tok in toks:
                        if tok_b in raw:
                            decoded = _ensure_text()
                            if decoded is None:
                                break
                            if _find_literal_bounded(
                                decoded, tok, _LEFT_CMD, _RIGHT_CMD, guard
                            ):
                                hits.add(tok)
                    if invalid_utf8:
                        break
            if invalid_utf8:
                break
            for dq_a_b, sq_a_b, items in pair_entries:
                if dq_a_b not in raw and sq_a_b not in raw:
                    continue
                for label, dq_b_b, sq_b_b, rx in items:
                    if dq_b_b not in raw and sq_b_b not in raw:
                        continue
                    decoded = _ensure_text()
                    if decoded is None:
                        break
                    # Every argv-pair match starts at the quoted first word.
                    pair_matches = (
                        rx.finditer(decoded)
                        if exhaustive_regex_scan
                        else _anchored_finditer(
                            rx, decoded, (dq_a_b.decode(), sq_a_b.decode())
                        )
                    )
                    for m in pair_matches:
                        before = decoded[max(0, m.start() - 40) : m.start()]
                        if label.startswith("panel ") and _HEALTH_PREFIX_RX.search(
                            before
                        ):
                            continue
                        # JSON Schema enums, like Literal types, are not argv lists.
                        if is_schema_json and re.search(r'"enum"\s*:\s*\[\s*$', before):
                            continue
                        hits.add(f"argv:{label}")
                        break
                if invalid_utf8:
                    break
            if invalid_utf8:
                break
        if invalid_utf8:
            continue
        if b"wgsextract " in raw:
            decoded = _ensure_text()
            if decoded is None:
                continue
            for m in wgse_rx.finditer(decoded):
                hits.add(m.group(1))
        if b"/ops/" in raw:
            decoded = _ensure_text()
            if decoded is None:
                continue
            for m in ops_rx.finditer(decoded):
                hits.add(m.group(1))
        if _BARE_GROUP_COMMANDS and any(
            bare.encode("utf-8") in raw for bare in _BARE_GROUP_COMMANDS
        ):
            decoded = _ensure_text()
            if decoded is not None:
                for bare, kept in _BARE_GROUP_COMMANDS.items():
                    if bare not in decoded:
                        continue
                    if not exhaustive_regex_scan and not _bare_group_may_match(
                        decoded, bare
                    ):
                        continue
                    # Catch bare group invocations in Python/JS callers and help text:
                    # `["info", "--input", ...]`, `["wgsextract-cli", "info", "--..."]`,
                    # `("info", {"input": ...})`, `"op": "info"`, `find("info")`,
                    # `"info --detailed"` (unless followed by a retained subcommand).
                    kept_alt = "|".join(re.escape(sub) for sub in kept)
                    bare_rx = re.compile(
                        rf"""(?:(?:\[|\()\s*(?:["']wgsextract(?:-cli)?["']\s*,\s*)?["']{re.escape(bare)}["']\s*,\s*(?:\{{|["']--(?!help\b)))"""
                        rf"""|(?:\b{re.escape(bare)}\s+--(?!help\b)(?:detailed|input|json|no-cache)\b)"""
                        rf"""|(?:["']?op["']?\s*:\s*["']{re.escape(bare)}["'])"""
                        rf"""|(?:\b(?:find|inspect_submission)\(\s*["']{re.escape(bare)}["']\s*[\),])"""
                    )
                    for m in bare_rx.finditer(decoded):
                        line_start = decoded.rfind("\n", 0, m.start()) + 1
                        line_end = decoded.find("\n", m.end())
                        line = decoded[
                            line_start : line_end if line_end != -1 else len(decoded)
                        ]
                        before = decoded[line_start : m.start()]
                        if bare == "info" and (
                            before.endswith("pixi ")
                            or "pixi" in line.lower()
                            or "cmd[1:3]" in before
                            or "command[1:3]" in before
                        ):
                            continue
                        if bare == "microarray" and before.endswith("taskHref"):
                            continue
                        rest = decoded[
                            m.end() : line_end if line_end != -1 else len(decoded)
                        ]
                        if not re.search(rf"""["'](?:{kept_alt})["']""", rest):
                            hits.add(f"bare:{bare}")
                            break
        for tok_b, tok, guard in english_entries:
            if tok_b in raw:
                decoded = _ensure_text()
                if decoded is None:
                    break
                n = len(decoded)
                pos = decoded.find(tok)
                tlen = len(tok)
                while pos != -1:
                    end = pos + tlen
                    if (
                        pos > 0
                        and end < n
                        and decoded[pos - 1] in _QUOTE_CHARS
                        and decoded[end] in _QUOTE_CHARS
                    ):
                        if (
                            guard is None
                            or decoded[max(0, pos - len(guard)) : pos] != guard
                        ):
                            hits.add(tok)
                            break
                    pos = decoded.find(tok, pos + 1)
        if invalid_utf8:
            continue
        for tok_b, tok in ident_entries:
            if tok_b in raw:
                decoded = _ensure_text()
                if decoded is None:
                    break
                if _find_literal_bounded(decoded, tok, _IDENT_CHARS, _IDENT_CHARS):
                    hits.add(tok)
        if invalid_utf8:
            continue
        if _is_cli_caller_file(rel):
            decoded = _ensure_text()
            if decoded is None:
                continue
            hits.update(
                _scan_cli_caller_text(rel, decoded, retired_top, global_val_opts)
            )
        if hits:
            findings.append(f"{rel}: {', '.join(sorted(hits))}")
    return findings


def test_no_retired_command_paths_remain_in_repository() -> None:
    """Guard driven by core.command_migration.RENAMED_COMMANDS: fails if any
    retired command path, op name or argv pair remains in a tracked file."""
    assert command_migration.RENAMED_COMMANDS
    findings = _find_retired_command_references(ROOT)
    assert not findings, (
        "Retired command paths or op names found (update to new names in "
        "wgsextract_cli.core.command_migration.RENAMED_COMMANDS):\n  "
        + "\n  ".join(findings[:60])
        + (f"\n  ... and {len(findings) - 60} more files" if len(findings) > 60 else "")
    )


_SCANNER_EQUIVALENCE_FIXTURES: dict[str, bytes] = {
    "argv_pairs.py": (
        b'run(["bam", "sort", "--input", x])\n'
        b"run(['bam', 'sort'])\n"
        b"mixed = ['bam', \"sort\"]\n"
        b'wrapped = (\n    "bam",\n    "sort",\n)\n'
        b'Mode = Literal["bam", "sort"]\n'
        b'near = ["bam", "sorted"], ["xbam", "sort"], ["bam" "sort"]\n'
        b'chained = "bam""bam", "sort"\n'
        b'health = ["health", "panel", "bed"]\n'
    ),
    "single_quoted.py": b"run(['bam', 'sort'])\n",
    "literal_only.py": b'Mode = Literal["bam", "sort"]\nother = "bam"\n',
    "enum.schema.json": b'{"enum": ["bam", "sort"], "x": ["bam", "index"]}\n',
    "bare_groups.py": (
        b'subprocess.run(["report", "--input", path])\n'
        b'subprocess.run(["wgsextract-cli", "lookup", {"gene": 1}])\n'
        b'payload = {"op": "microarray"}\n'
        b"spec = find('report')\n"
        b'kept = ["report", "--input", "make"]\n'
        b'helped = ["report", "--help"]\n'
    ),
    "bare_single_quoted.py": b"spec = find('lookup')\n",
    "bare_help.md": b"Run `report --json` or\n`lookup\n  --input x`.\n",
    "bare_near_miss.md": (
        b"reporting --json, reports --input, report --help, the report\n"
        b'"report" alone, lookups --detailed, microarray-data --json\n'
    ),
    "docs_and_comments.md": (
        b"# wgsextract bam sort --input a.bam\n"
        b"Use `wgsextract realign` or `/ops/align`.\n"
        b"xbam sort, bam sorting, bam/sorted, `panel audit`, 'sample set'\n"
        b"api.align(x) and api.aligner(x)\n"
    ),
    "crlf.txt": b'run(["bam", "sort"])\r\nwgsextract report --json\r\n',
    "not_utf8.txt": b'\xff\xfe["bam", "sort"] report --json\n',
    "clean.md": b"wgsextract reads sort --input a.bam\n",
}


def test_retired_name_scan_matches_exhaustive_regex_scan_on_adversarial_fixtures(
    tmp_path: Path,
) -> None:
    """The #2297 anchored and gated regex paths report what full scans report.

    The real-tree comparison is too slow for the suite; out/2297/ records it.
    """
    for rel, payload in _SCANNER_EQUIVALENCE_FIXTURES.items():
        (tmp_path / rel).write_bytes(payload)
    git_bytes("init", "-q", cwd=tmp_path)
    git_bytes("add", "-f", "--", ".", cwd=tmp_path)

    exhaustive = _find_retired_command_references(tmp_path, exhaustive_regex_scan=True)
    assert _find_retired_command_references(tmp_path) == exhaustive
    by_file = {entry.split(": ", 1)[0]: entry.split(": ", 1)[1] for entry in exhaustive}
    assert "argv:bam sort" in by_file["argv_pairs.py"]
    assert "bare:report" in by_file["bare_groups.py"]
    assert "bare:report" in by_file["bare_help.md"]
    assert "bare:lookup" in by_file["bare_single_quoted.py"]
    assert "argv:bam sort" in by_file["crlf.txt"]
    assert "argv:bam sort" in by_file["single_quoted.py"]
    assert not {
        "literal_only.py",
        "bare_near_miss.md",
        "not_utf8.txt",
        "clean.md",
    } & set(by_file)


def test_3010_retired_name_scan_covers_all_tracked_text_extensions(
    tmp_path: Path,
) -> None:
    suffixes = {
        Path(os.fsdecode(name)).suffix.lower()
        for name in git_bytes("ls-files", "-z", cwd=ROOT).split(b"\0")
        if name
    }
    targets = {f"sample{suffix}" for suffix in suffixes - _BINARY_SUFFIXES}
    ignored = {"vendor/library.py", "docs/command-name-changes.md", "archive.gz"}
    sample = "wgsextract extract ydna-vcf\n" + "".join(
        f"{group} --json\n" for group in _BARE_GROUP_COMMANDS
    )
    for rel in targets | ignored:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(sample, encoding="utf-8")
    git_bytes("init", "-q", cwd=tmp_path)
    git_bytes("add", "-f", "--", ".", cwd=tmp_path)

    findings = _find_retired_command_references(tmp_path)
    by_file = dict(entry.split(": ", 1) for entry in findings)
    assert set(by_file) == targets
    for rel, hits in by_file.items():
        assert "extract ydna-vcf" in hits, rel
        for group in _BARE_GROUP_COMMANDS:
            assert f"bare:{group}" in hits, rel


def test_retired_name_scan_ignores_untracked_reference_bootstrap(
    tmp_path: Path,
) -> None:
    git_bytes("init", "-q", cwd=tmp_path)
    readme = tmp_path / "reference" / "00README.txt"
    readme.parent.mkdir()
    readme.write_text("wgsextract extract ydna-vcf --ybrowse\n", encoding="utf-8")

    assert _find_retired_command_references(tmp_path) == []

    git_bytes("add", "-f", "--", "reference/00README.txt", cwd=tmp_path)
    assert _find_retired_command_references(tmp_path) == [
        "reference/00README.txt: extract ydna-vcf"
    ]


def test_retired_name_scan_catches_synthetic_cli_caller_violations(
    tmp_path: Path,
) -> None:
    """Self-test: the scanner flags retired top-level commands like ``realign``
    across PowerShell, shell, justfile, GitHub Actions and pixi.toml tasks."""
    bad = tmp_path / "bad"
    (bad / "scripts").mkdir(parents=True)
    (bad / ".github" / "workflows").mkdir(parents=True)

    (bad / "scripts" / "qualify.ps1").write_text(
        "Invoke-Wgse 'forced_missing_input' @('realign', '--input', "
        "(Join-Path $Root 'missing.bam')) -ExpectedFailure\n"
        "Invoke-Wgse 'with_flag' @('--config', (Join-Path $Root 'c.toml'), "
        "'align', '--r1', $R1)\n",
        encoding="utf-8",
    )
    (bad / "scripts" / "run.sh").write_text(
        '#!/bin/sh\npixi run wgsextract --config "$CFG" \\\n  realign --input "$BAM"\n',
        encoding="utf-8",
    )
    (bad / "justfile").write_text(
        "realign-demo:\n    pixi run wgsextract realign --input sample.bam\n",
        encoding="utf-8",
    )
    (bad / ".github" / "workflows" / "smoke.yml").write_text(
        "jobs:\n  test:\n    steps:\n      - run: |\n"
        "          pixi run wgsextract --threads 2 realign --help\n",
        encoding="utf-8",
    )
    (bad / "pixi.toml").write_text(
        '[tasks]\nlegacy = "wgsextract realign --input sample.bam"\n'
        "[feature.dev.tasks]\n"
        'legacy-list = { cmd = ["wgsextract", "--config", "c.toml", "basecall", "--help"] }\n',
        encoding="utf-8",
    )

    git_bytes("init", "-q", cwd=bad)
    git_bytes("add", "-f", "--", ".", cwd=bad)
    findings = _find_retired_command_references(bad)
    by_file = {entry.split(": ", 1)[0]: entry.split(": ", 1)[1] for entry in findings}
    assert set(by_file) == {
        "scripts/qualify.ps1",
        "scripts/run.sh",
        "justfile",
        ".github/workflows/smoke.yml",
        "pixi.toml",
    }
    assert "cli:realign" in by_file["scripts/qualify.ps1"]
    assert "cli:align" in by_file["scripts/qualify.ps1"]
    assert "cli:realign" in by_file["scripts/run.sh"]
    assert "cli:realign" in by_file["justfile"]
    assert "cli:realign" in by_file[".github/workflows/smoke.yml"]
    assert "cli:realign" in by_file["pixi.toml"]
    assert "cli:basecall" in by_file["pixi.toml"]

    # Path.suffix still scans dotfiles like `.lock` while skipping `*.lock`.
    (bad / ".lock").write_text("wgsextract extract ydna-vcf\n", encoding="utf-8")
    (bad / "skip.lock").write_text("wgsextract extract ydna-vcf\n", encoding="utf-8")
    git_bytes("add", "-f", "--", ".", cwd=bad)
    with_dotfile = {
        entry.split(": ", 1)[0]: entry.split(": ", 1)[1]
        for entry in _find_retired_command_references(bad)
    }
    assert set(with_dotfile) == {*by_file, ".lock"}
    assert "extract ydna-vcf" in with_dotfile[".lock"]
    assert "skip.lock" not in with_dotfile

    # Control tree with current command paths passes cleanly.
    good = tmp_path / "good"
    (good / "scripts").mkdir(parents=True)
    (good / ".github" / "workflows").mkdir(parents=True)
    (good / "scripts" / "qualify.ps1").write_text(
        "Invoke-Wgse 'forced_missing_input' @('reads', 'realign', '--input', $Bam)\n"
        'W "align" @("reads", "align", "--r1", $R1)\n',
        encoding="utf-8",
    )
    (good / "scripts" / "run.sh").write_text(
        '#!/bin/sh\npixi run wgsextract --config "$CFG" reads realign --input "$BAM"\n',
        encoding="utf-8",
    )
    (good / "justfile").write_text(
        "realign-demo:\n    pixi run wgsextract reads realign --input sample.bam\n",
        encoding="utf-8",
    )
    (good / ".github" / "workflows" / "smoke.yml").write_text(
        "jobs:\n  test:\n    steps:\n      - run: pixi run wgsextract reads realign --help\n",
        encoding="utf-8",
    )
    (good / "pixi.toml").write_text(
        '[tasks]\ncurrent = "wgsextract reads realign --help"\n',
        encoding="utf-8",
    )
    git_bytes("init", "-q", cwd=good)
    git_bytes("add", "-f", "--", ".", cwd=good)
    assert _find_retired_command_references(good) == []


def test_retired_name_scan_distinguishes_tabix_preset_from_wgsextract_command(
    tmp_path: Path,
) -> None:
    docs = tmp_path / "roh.md"
    tabix = "tabix -p vcf gnomad.v4.1.chr15.af.vcf.gz"
    docs.write_text(f"```sh\n{tabix}\n```\n", encoding="utf-8")
    git_bytes("init", "-q", cwd=tmp_path)
    git_bytes("add", "-f", "--", "roh.md", cwd=tmp_path)
    assert _find_retired_command_references(tmp_path) == []

    docs.write_text(
        f"```sh\n{tabix} && wgsextract vcf gnomad --input sample.vcf.gz\n```\n",
        encoding="utf-8",
    )
    assert _find_retired_command_references(tmp_path) == ["roh.md: vcf gnomad"]


@pytest.mark.parametrize("sep", _OP_SEPARATORS)
def test_retired_name_scan_catches_operation_in_task_route(
    tmp_path: Path, sep: str
) -> None:
    route = tmp_path / "route.ts"
    route.write_text(
        f'const current = "/next/task/panel?op=health{sep}panel{sep}bed";\n'
        f'const retired = "/next/task/indexes?op=vcf{sep}bgzf";',
        encoding="utf-8",
    )
    git_bytes("init", "-q", cwd=tmp_path)
    git_bytes("add", "-f", "--", "route.ts", cwd=tmp_path)
    assert _find_retired_command_references(tmp_path) == [f"route.ts: vcf{sep}bgzf"]


def test_consolidated_ftdna_vcf_repair_migrates_saved_job_params(
    tmp_path: Path,
) -> None:
    job = tmp_path / "job-repair.json"
    job.write_text(
        json.dumps(_job_doc("job-repair", "repair/ftdna-vcf", "repair ftdna-vcf")),
        encoding="utf-8",
    )

    assert migrate_paths([job]).rewritten == 1
    saved = json.loads(job.read_text(encoding="utf-8"))
    assert saved["op"] == "vcf/repair"
    assert saved["params"] == {"input": "/tmp/sample.cram", "source": "ftdna"}
    assert saved["result"]["command"] == "vcf repair"
    assert migrate_paths([job]).rewritten == 0


@pytest.mark.parametrize(
    "engine,leaf", [("variantqc", "variantqc"), ("granite", "granite-qc")]
)
def test_consolidated_vcf_qc_migrates_engine_in_saved_jobs(
    tmp_path: Path, engine: str, leaf: str
) -> None:
    job = tmp_path / "job-qc.json"
    job.write_text(
        json.dumps(_job_doc("job-qc", f"vcf/{leaf}", f"vcf {leaf}")), encoding="utf-8"
    )

    assert migrate_paths([job]).rewritten == 1
    saved = json.loads(job.read_text(encoding="utf-8"))
    assert saved["op"] == "qc/vcf"
    assert saved["params"]["engine"] == engine
    assert saved["result"]["command"] == "qc vcf"
    assert migrate_paths([job]).rewritten == 0


@pytest.mark.parametrize(
    ("leaf", "old_params", "selector"),
    [
        ("mt-bam", {}, {"region": "mt"}),
        ("ydna-bam", {}, {"region": "y"}),
        ("y-mt-extract", {"t2t": True}, {"region": "ymt", "t2t": True}),
        ("unmapped", {}, {"region": "unmapped"}),
        ("custom", {"region": "chr1:1-100"}, {"region": "chr1:1-100"}),
        *(
            ("custom", {"region": name}, {"literal_region": name})
            for name in ("unmapped", "mt", "y", "ymt")
        ),
    ],
)
def test_consolidated_reads_extract_preserves_the_saved_region(
    tmp_path: Path, leaf: str, old_params: dict, selector: dict
) -> None:
    old_command = f"extract {leaf}"
    doc = _job_doc("job-extract", f"extract/{leaf}", old_command)
    doc["params"] = {"input": "sample.cram", **old_params}
    doc["result"] = _manifest(old_command, provenance={"params": old_params})
    path = tmp_path / "job-extract.json"
    path.write_text(json.dumps(doc), encoding="utf-8")

    assert migrate_paths([path]).rewritten == 1
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["op"] == "reads/extract"
    assert saved["params"] == {"input": "sample.cram", **selector}
    assert saved["result"]["provenance"]["params"] == selector
    assert migrate_paths([path]).rewritten == 0


@pytest.mark.parametrize("args", [("-r", "ymt"), ("--region=ymt",), ("-rymt",)])
def test_consolidated_custom_extract_migrates_workflow_region(tmp_path, args):
    from wgsextract_cli.core.steps import ResumePolicy, Step, StepJournal

    path = tmp_path / "analyze.steps.json"
    workflow = "analyze comprehensive"
    with StepJournal(path, workflow, ResumePolicy()) as journal:
        step = Step("extract", params={"command": ["extract", "custom", *args]})
        with journal.running(journal.decide(step)):
            pass

    assert migrate_paths([path]).rewritten == 1
    doc = json.loads(path.read_text(encoding="utf-8"))
    argv = doc["steps"]["extract"]["params"]["command"]
    assert argv[:2] == ["reads", "extract"]
    assert argv[2:] in (["--literal-region", "ymt"], ["--literal-region=ymt"])
    assert migrate_paths([path]).rewritten == 0


@pytest.mark.parametrize(
    "old,options",
    [
        ("snp", {"caller": "bcftools", "variants": "snp"}),
        ("indel", {"caller": "bcftools", "variants": "indel"}),
        *(
            (name, {"caller": name})
            for name in ("freebayes", "gatk", "deepvariant", "clair3")
        ),
    ],
)
def test_consolidated_small_call_migrates_the_caller(
    tmp_path: Path, old: str, options: dict[str, str]
) -> None:
    job = tmp_path / "job-caller.json"
    job.write_text(
        json.dumps(_job_doc("job-caller", f"vcf/{old}", f"vcf {old}")), encoding="utf-8"
    )

    assert migrate_paths([job]).rewritten == 1
    saved = json.loads(job.read_text(encoding="utf-8"))
    assert saved["op"] == "call/small"
    assert saved["params"] == {"input": "/tmp/sample.cram", **options}
    assert saved["result"]["provenance"]["params"] == options
    assert migrate_paths([job]).rewritten == 0


def test_consolidated_fastq_merge_and_pet_align_migrate_saved_jobs(
    tmp_path: Path,
) -> None:
    fq_job = tmp_path / "job-fastq-merge.json"
    fq_doc = _job_doc("job-fastq-merge", "fastq/merge", "fastq merge")
    fq_doc["params"] = {"input": "/tmp/sample_L001_R1.fastq.gz", "merge_lanes": True}
    fq_job.write_text(json.dumps(fq_doc), encoding="utf-8")

    pet_job = tmp_path / "job-pet-align.json"
    pet_doc = _job_doc("job-pet-align", "pet-align", "pet-align")
    pet_doc["params"] = {"r1": "/tmp/dog_R1.fastq.gz", "species": "dog"}
    pet_job.write_text(json.dumps(pet_doc), encoding="utf-8")

    assert migrate_paths([fq_job, pet_job]).rewritten == 2
    saved_fq = json.loads(fq_job.read_text(encoding="utf-8"))
    assert saved_fq["op"] == "reads/merge"
    assert saved_fq["params"] == {
        "input": "/tmp/sample_L001_R1.fastq.gz",
        "merge_lanes": True,
    }
    assert saved_fq["result"]["command"] == "reads merge"

    saved_pet = json.loads(pet_job.read_text(encoding="utf-8"))
    assert saved_pet["op"] == "reads/align"
    assert saved_pet["params"] == {"r1": "/tmp/dog_R1.fastq.gz", "species": "dog"}
    assert saved_pet["result"]["command"] == "reads align"

    assert migrate_paths([fq_job, pet_job]).rewritten == 0


_MIGRATED_JOB_VIEW_CASES: tuple[tuple[str, str, dict[str, object], str | None], ...] = (
    ("y-mt-extract", "extract", {}, "ymt"),
    ("custom", "extract", {"region": "y"}, None),
    ("custom", "extract", {"region": "/tmp/private.bed"}, None),
    ("deepvariant", "vcf", {}, "deepvariant"),
    ("indel", "vcf", {}, "indel"),
    ("variantqc", "vcf", {}, "variantqc"),
    ("ftdna-vcf", "repair", {}, "ftdna"),
    ("merge", "fastq", {"merge_lanes": True}, "fastq"),
    ("pet-align", "", {"r1": "/tmp/dog_R1.fastq.gz", "species": "dog"}, "dog"),
    ("calculate-coverage", "info", {}, None),
    ("coverage-sample", "info", {}, "quick"),
    ("gvcf-to-vcf", "vcf", {}, None),
    ("multiqc-metrics", "qc", {}, "metrics"),
)


def _migrated_op_and_cmd(group: str, leaf: str) -> tuple[str, str]:
    return (f"{group}/{leaf}", f"{group} {leaf}") if group else (leaf, leaf)


def test_consolidated_qc_coverage_and_vcf_convert_migrate_jobs_and_journals(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core.steps import ResumePolicy, Step, StepJournal

    exact_job = tmp_path / "job-exact.json"
    exact_job.write_text(
        json.dumps(
            _job_doc(
                "job-exact",
                "info/calculate-coverage",
                "info calculate-coverage",
            )
        ),
        encoding="utf-8",
    )
    quick_job = tmp_path / "job-quick.json"
    quick_doc = _job_doc("job-quick", "info/coverage-sample", "info coverage-sample")
    quick_doc["result"] = _manifest(
        "info coverage-sample", provenance={"params": {"input": "/tmp/sample.cram"}}
    )
    quick_job.write_text(json.dumps(quick_doc), encoding="utf-8")

    convert_job = tmp_path / "job-convert.json"
    convert_doc = _job_doc("job-convert", "vcf/gvcf-to-vcf", "vcf gvcf-to-vcf")
    convert_doc["result"] = _manifest(
        "vcf gvcf-to-vcf", provenance={"params": {"vcf_input": "/tmp/sample.g.vcf.gz"}}
    )
    convert_job.write_text(json.dumps(convert_doc), encoding="utf-8")

    journal_path = tmp_path / "analyze.steps.json"
    with StepJournal(journal_path, "analyze comprehensive", ResumePolicy()) as journal:
        for name, argv in (
            ("cov_quick", ["info", "coverage-sample", "--input", "s.cram"]),
            ("cov_exact", ["info", "calculate-coverage", "--input", "s.cram"]),
            ("gvcf", ["vcf", "gvcf-to-vcf", "--vcf-input", "s.g.vcf.gz"]),
        ):
            step = Step(name, params={"command": argv})
            with journal.running(journal.decide(step)):
                pass

    assert migrate_paths([tmp_path]).rewritten == 4

    exact_saved = json.loads(exact_job.read_text(encoding="utf-8"))
    assert exact_saved["op"] == "qc/coverage"
    assert exact_saved["params"] == {"input": "/tmp/sample.cram"}
    assert exact_saved["result"]["command"] == "qc coverage"

    quick_saved = json.loads(quick_job.read_text(encoding="utf-8"))
    assert quick_saved["op"] == "qc/coverage"
    assert quick_saved["params"] == {"input": "/tmp/sample.cram", "quick": True}
    assert quick_saved["result"]["command"] == "qc coverage"
    assert quick_saved["result"]["provenance"]["params"]["quick"] is True

    convert_saved = json.loads(convert_job.read_text(encoding="utf-8"))
    assert convert_saved["op"] == "vcf/convert"
    assert convert_saved["params"] == {"input": "/tmp/sample.cram", "to": "vcf"}
    assert convert_saved["result"]["command"] == "vcf convert"
    assert convert_saved["result"]["provenance"]["params"]["to"] == "vcf"

    steps = json.loads(journal_path.read_text(encoding="utf-8"))["steps"]
    assert steps["cov_quick"]["params"]["command"] == [
        "qc",
        "coverage",
        "--quick",
        "--input",
        "s.cram",
    ]
    assert steps["cov_exact"]["params"]["command"] == [
        "qc",
        "coverage",
        "--input",
        "s.cram",
    ]
    assert steps["gvcf"]["params"]["command"] == [
        "vcf",
        "convert",
        "--to",
        "vcf",
        "--vcf-input",
        "s.g.vcf.gz",
    ]
    assert migrate_paths([tmp_path]).rewritten == 0


@pytest.fixture(scope="module")
def _migrated_job_http_server(tmp_path_factory: pytest.TempPathFactory):
    from tests.server_helpers import _serve

    base = tmp_path_factory.mktemp("migrated-job-http-view")
    directory = base / "state" / "jobs"
    directory.mkdir(parents=True)
    for idx, (leaf, group, params, _selector) in enumerate(_MIGRATED_JOB_VIEW_CASES):
        job_id = f"saved-job-{idx}"
        op, cmd = _migrated_op_and_cmd(group, leaf)
        doc = _job_doc(job_id, op, cmd)
        doc["params"] = {"input": "/tmp/sample.cram", **params}
        (directory / f"{job_id}.json").write_text(json.dumps(doc), encoding="utf-8")
    assert migrate_paths([directory]).rewritten == len(_MIGRATED_JOB_VIEW_CASES)
    with _serve(base, [base]) as client:
        yield client


@pytest.mark.parametrize(
    ("leaf", "group", "params", "selector"),
    list(_MIGRATED_JOB_VIEW_CASES),
)
def test_migrated_job_http_view_discloses_only_known_recipe_selectors(
    tmp_path, _migrated_job_http_server, leaf, group, params, selector
):
    directory = tmp_path / "state" / "jobs"
    directory.mkdir(parents=True)
    path = directory / "saved-job.json"
    op, cmd = _migrated_op_and_cmd(group, leaf)
    doc = _job_doc("saved-job", op, cmd)
    doc["params"] = {"input": "/tmp/sample.cram", **params}
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert migrate_paths([directory]).rewritten == 1
    idx = _MIGRATED_JOB_VIEW_CASES.index((leaf, group, params, selector))
    status, saved = _migrated_job_http_server.request("GET", f"/jobs/saved-job-{idx}")
    assert status == 200
    assert saved.get("recipe_selector") == selector
    assert "params" not in saved


@pytest.mark.parametrize(
    ("old_cmd", "new_cmd"),
    [
        ("report", "report make"),
        ("report-delta", "report diff"),
        ("lookup", "lookup variant"),
        ("info gene", "lookup gene"),
        ("analyze comprehensive", "workflow run"),
        ("analyze batch-gen", "workflow batch"),
    ],
)
def test_report_lookup_workflow_renames_migrate_jobs_manifests_and_are_idempotent(
    tmp_path: Path, old_cmd: str, new_cmd: str
) -> None:
    old_op = old_cmd.replace(" ", "/")
    new_op = new_cmd.replace(" ", "/")
    job_path = tmp_path / f"job-{old_op.replace('/', '_')}.json"
    job_path.write_text(
        json.dumps(_job_doc("job-rlw", old_op, old_cmd)), encoding="utf-8"
    )
    manifest_path = tmp_path / f"manifest-{old_op.replace('/', '_')}.manifest.json"
    manifest_path.write_text(json.dumps(_manifest(old_cmd)), encoding="utf-8")

    assert migrate_paths([tmp_path]).rewritten == 2
    saved_job = json.loads(job_path.read_text(encoding="utf-8"))
    assert saved_job["op"] == new_op
    assert saved_job["result"]["command"] == new_cmd
    saved_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert saved_manifest["command"] == new_cmd

    # Second pass must be a no-op (bare-root commands must not double-rewrite).
    assert migrate_paths([tmp_path]).rewritten == 0
    assert json.loads(job_path.read_text(encoding="utf-8"))["op"] == new_op


def test_bare_group_report_recommendations_migrate_once_and_stay_idempotent(
    tmp_path: Path,
) -> None:
    report_path = tmp_path / "sample_personal_report.json"
    report_doc = {
        "schema": REPORT_SCHEMA,
        "sections": {
            "clinvar": {
                "sources": [{"command": "report"}],
                "missing": [
                    {
                        "what": "personal report",
                        "command": "wgsextract report --input sample.cram",
                    },
                    {
                        "what": "variant lookup",
                        "command": "wgsextract lookup --input sample.vcf.gz --rsid rs429358",
                    },
                    {
                        "what": "gene summary",
                        "command": "wgsextract info gene --gene BRCA1",
                    },
                    {
                        "what": "report diff",
                        "command": "wgsextract report-delta --before a.json --after b.json",
                    },
                ],
            }
        },
    }
    report_path.write_text(json.dumps(report_doc), encoding="utf-8")

    assert migrate_paths([report_path]).rewritten == 1
    migrated = json.loads(report_path.read_text(encoding="utf-8"))
    clinvar = migrated["sections"]["clinvar"]
    assert clinvar["sources"][0]["command"] == "report make"
    assert [item["command"] for item in clinvar["missing"]] == [
        "wgsextract report make --input sample.cram",
        "wgsextract lookup variant --input sample.vcf.gz --rsid rs429358",
        "wgsextract lookup gene --gene BRCA1",
        "wgsextract report diff --before a.json --after b.json",
    ]
    assert migrate_paths([report_path]).rewritten == 0


def test_lookup_interpretation_command_migrates_once_and_is_idempotent(
    tmp_path: Path,
) -> None:
    lookup_details = {
        "schema": "wgsextract.lookup/1",
        "interpretation": {
            "status": "no_report",
            "command": "wgsextract report --input /tmp/sample.vcf.gz",
        },
    }
    manifest_path = tmp_path / "lookup.manifest.json"
    manifest_path.write_text(
        json.dumps(_manifest("lookup", details=lookup_details)), encoding="utf-8"
    )
    job_doc = _job_doc("job-lookup", "lookup", "lookup")
    job_doc["result"] = _manifest("lookup", details=lookup_details)
    job_path = tmp_path / "job-lookup.json"
    job_path.write_text(json.dumps(job_doc), encoding="utf-8")

    assert migrate_paths([tmp_path]).rewritten == 2
    migrated_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert migrated_manifest["command"] == "lookup variant"
    assert (
        migrated_manifest["details"]["interpretation"]["command"]
        == "wgsextract report make --input /tmp/sample.vcf.gz"
    )
    migrated_job = json.loads(job_path.read_text(encoding="utf-8"))
    assert migrated_job["op"] == "lookup/variant"
    assert migrated_job["result"]["command"] == "lookup variant"
    assert (
        migrated_job["result"]["details"]["interpretation"]["command"]
        == "wgsextract report make --input /tmp/sample.vcf.gz"
    )

    # Second pass must be a no-op.
    assert migrate_paths([tmp_path]).rewritten == 0
    assert (
        json.loads(manifest_path.read_text(encoding="utf-8"))["details"][
            "interpretation"
        ]["command"]
        == "wgsextract report make --input /tmp/sample.vcf.gz"
    )


def test_v10_migrates_tools_and_dev_commands_and_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 4 migration rewrites retired deps/ref/qc/benchmark manifests and jobs."""
    cases = [
        ("deps list", "tools list", "deps/list", "tools/list"),
        ("deps check", "tools check", "deps/check", "tools/check"),
        ("deps ready", "tools ready", "deps/ready", "tools/ready"),
        ("deps install", "tools get", "deps/install", "tools/get"),
        ("deps uninstall", "tools remove", "deps/uninstall", "tools/remove"),
        ("ref needs", "tools needs", "ref/needs", "tools/needs"),
        (
            "ref clair3-onnx",
            "tools model clair3-onnx",
            "ref/clair3-onnx",
            "tools/model/clair3-onnx",
        ),
        ("qc fake-data", "dev fake-data", "qc/fake-data", "dev/fake-data"),
        ("benchmark", "dev benchmark", "benchmark", "dev/benchmark"),
        ("qc multiqc-metrics", "qc multiqc", "qc/multiqc-metrics", "qc/multiqc"),
    ]
    library = tmp_path / "mygenomes"
    state_dir = tmp_path / "state"
    jobs_dir = state_dir / "server" / "jobs"
    library.mkdir()
    jobs_dir.mkdir(parents=True)
    for idx, (old_cmd, _new_cmd, old_op, _new_op) in enumerate(cases):
        (library / f"case-{idx}.manifest.json").write_text(
            json.dumps(_manifest(old_cmd)), encoding="utf-8"
        )
        (jobs_dir / f"job-{idx}.json").write_text(
            json.dumps(_job_doc(f"job-{idx}", old_op, old_cmd)), encoding="utf-8"
        )

    marker = state_dir / MARKER_FILENAME
    marker.write_text(
        json.dumps(
            {
                "schema": MARKER_SCHEMA,
                "version": MIGRATION_VERSION - 1,
                "migrated_roots": [str(library.resolve()), str(jobs_dir.resolve())],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"mygenomes_library": str(library)}
    )

    summary = ensure_migrated(state_dir=state_dir)
    assert summary is not None
    assert summary.rewritten == len(cases) * 2
    assert (
        json.loads(marker.read_text(encoding="utf-8"))["version"] == MIGRATION_VERSION
    )

    for idx, (_old_cmd, new_cmd, _old_op, new_op) in enumerate(cases):
        manifest = json.loads(
            (library / f"case-{idx}.manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["command"] == new_cmd
        job = json.loads((jobs_dir / f"job-{idx}.json").read_text(encoding="utf-8"))
        assert job["op"] == new_op
        assert job["result"]["command"] == new_cmd


def test_qc_multiqc_metrics_migration_sets_bool_param_and_flag(tmp_path: Path) -> None:
    """`qc multiqc-metrics` migrates to `qc multiqc --metrics-only` with bool param."""
    job_path = tmp_path / "job-mqc.json"
    doc = _job_doc("job-mqc", "qc/multiqc-metrics", "qc multiqc-metrics")
    doc["params"] = {"input": "/tmp/runs"}
    job_path.write_text(json.dumps(doc), encoding="utf-8")

    report_path = tmp_path / "sample_personal_report.json"
    report_doc = {
        "schema": REPORT_SCHEMA,
        "sections": {
            "qc": {
                "sources": [{"command": "qc multiqc-metrics"}],
                "missing": [
                    {
                        "what": "MultiQC metrics",
                        "command": "wgsextract qc multiqc-metrics --input runs/",
                    }
                ],
            }
        },
    }
    report_path.write_text(json.dumps(report_doc), encoding="utf-8")

    assert migrate_paths([tmp_path]).rewritten == 2
    saved_job = json.loads(job_path.read_text(encoding="utf-8"))
    assert saved_job["op"] == "qc/multiqc"
    assert saved_job["params"] == {"input": "/tmp/runs", "metrics_only": True}
    assert saved_job["result"]["command"] == "qc multiqc"

    saved_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert saved_report["sections"]["qc"]["sources"][0]["command"] == "qc multiqc"
    assert (
        saved_report["sections"]["qc"]["missing"][0]["command"]
        == "wgsextract qc multiqc --metrics-only --input runs/"
    )
    assert migrate_paths([tmp_path]).rewritten == 0


def test_v11_migrates_library_group_commands_and_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 5 migration rewrites retired mygenomes, sample, example-genome and
    ref test-genome manifests and jobs, preserving selector flags."""
    cases: list[tuple[str, str, str, str, dict[str, object], dict[str, object]]] = [
        ("mygenomes list", "library list", "mygenomes/list", "library/list", {}, {}),
        ("mygenomes show", "library show", "mygenomes/show", "library/show", {}, {}),
        ("mygenomes scan", "library scan", "mygenomes/scan", "library/scan", {}, {}),
        (
            "mygenomes import",
            "library import",
            "mygenomes/import",
            "library/import",
            {},
            {},
        ),
        ("mygenomes add", "library add", "mygenomes/add", "library/add", {}, {}),
        (
            "mygenomes remove",
            "library remove",
            "mygenomes/remove",
            "library/remove",
            {},
            {},
        ),
        ("mygenomes set", "library set", "mygenomes/set", "library/set", {}, {}),
        (
            "mygenomes migrate",
            "library migrate",
            "mygenomes/migrate",
            "library/migrate",
            {},
            {},
        ),
        (
            "sample show",
            "library facts show",
            "sample/show",
            "library/facts/show",
            {},
            {},
        ),
        (
            "sample set",
            "library facts set",
            "sample/set",
            "library/facts/set",
            {},
            {},
        ),
        (
            "sample unset",
            "library facts unset",
            "sample/unset",
            "library/facts/unset",
            {},
            {},
        ),
        (
            "sample detect-sex",
            "library facts detect-sex",
            "sample/detect-sex",
            "library/facts/detect-sex",
            {},
            {},
        ),
        (
            "example-genome list",
            "library examples list",
            "example-genome/list",
            "library/examples/list",
            {},
            {},
        ),
        (
            "example-genome download",
            "library examples get",
            "example-genome/download",
            "library/examples/get",
            {"example_ids": ["phase3-chrmt-vcf"]},
            {"example_ids": ["phase3-chrmt-vcf"]},
        ),
        (
            "ref test-genome",
            "library examples list",
            "ref/test-genome",
            "library/examples/get",
            {"install": True},
            {"test_genome": True},
        ),
    ]
    library = tmp_path / "mygenomes"
    state_dir = tmp_path / "state"
    jobs_dir = state_dir / "server" / "jobs"
    library.mkdir()
    jobs_dir.mkdir(parents=True)
    for idx, (
        old_cmd,
        _new_cmd,
        old_op,
        _new_op,
        params,
        _expected_params,
    ) in enumerate(cases):
        (library / f"case-{idx}.manifest.json").write_text(
            json.dumps(_manifest(old_cmd)), encoding="utf-8"
        )
        doc = _job_doc(f"job-{idx}", old_op, old_cmd)
        if params:
            doc["params"] = dict(params)
        (jobs_dir / f"job-{idx}.json").write_text(json.dumps(doc), encoding="utf-8")

    marker = state_dir / MARKER_FILENAME
    marker.write_text(
        json.dumps(
            {
                "schema": MARKER_SCHEMA,
                "version": MIGRATION_VERSION - 1,
                "migrated_roots": [str(library.resolve()), str(jobs_dir.resolve())],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"mygenomes_library": str(library)}
    )

    summary = ensure_migrated(state_dir=state_dir)
    assert summary is not None
    assert summary.rewritten == len(cases) * 2
    assert (
        json.loads(marker.read_text(encoding="utf-8"))["version"] == MIGRATION_VERSION
    )

    for idx, (
        _old_cmd,
        new_cmd,
        _old_op,
        new_op,
        _params,
        expected_params,
    ) in enumerate(cases):
        manifest = json.loads(
            (library / f"case-{idx}.manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["command"] == new_cmd
        job = json.loads((jobs_dir / f"job-{idx}.json").read_text(encoding="utf-8"))
        assert job["op"] == new_op
        assert job["result"]["command"] == new_cmd
        for key, value in expected_params.items():
            assert job["params"][key] == value

    # Second pass must be idempotent.
    assert migrate_paths([library, jobs_dir]).rewritten == 0


def test_library_examples_rejects_legacy_aliases_and_migrates_them_on_disk(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    _cli_parser_pair: tuple[argparse.ArgumentParser, argparse.ArgumentParser],
) -> None:
    """#2181: no live --target-root/target_root aliases; legacy names migrate on disk."""
    root, base = _cli_parser_pair
    for bad_argv in (
        ["library", "examples", "list", "--target-root", str(tmp_path)],
        ["library", "list", "--dataset-library", str(tmp_path)],
        ["library", "list", "--genome-library", str(tmp_path)],
    ):
        with pytest.raises(SystemExit) as exc:
            cli_parser.parse_args(root, base, bad_argv)
        assert exc.value.code == 2
        assert capsys.readouterr().err

    op_spec = operation_specs.find_spec("library/examples/list")
    for bad_field in ("target_root", "dataset_library"):
        with pytest.raises(path_guard.RequestError) as refused:
            path_guard.params_from_json(op_spec, {bad_field: str(tmp_path)})
        assert refused.value.status == 400

    # On-disk migration rewrites legacy target_root / dataset_library params
    # and --target-root argv flags to mygenomes_library / --mygenomes-library.
    job_file = tmp_path / "legacy-example-job.json"
    doc = _job_doc(
        "legacy-ex",
        "example-genome/download",
        "example-genome download",
    )
    doc["params"] = {"example_ids": ["phase3-chrmt-vcf"], "target_root": str(tmp_path)}
    job_file.write_text(json.dumps(doc), encoding="utf-8")

    tg_job_file = tmp_path / "legacy-tg-job.json"
    tg_doc = _job_doc("legacy-tg", "ref/test-genome", "ref test-genome")
    tg_doc["params"] = {"install": True, "dataset_library": str(tmp_path)}
    tg_job_file.write_text(json.dumps(tg_doc), encoding="utf-8")

    assert migrate_paths([tmp_path]).rewritten == 2
    migrated_ex = json.loads(job_file.read_text(encoding="utf-8"))
    assert migrated_ex["op"] == "library/examples/get"
    assert migrated_ex["params"]["mygenomes_library"] == str(tmp_path)
    assert "target_root" not in migrated_ex["params"]

    migrated_tg = json.loads(tg_job_file.read_text(encoding="utf-8"))
    assert migrated_tg["op"] == "library/examples/get"
    assert migrated_tg["params"]["test_genome"] is True
    assert "install" not in migrated_tg["params"]
    assert migrated_tg["params"]["mygenomes_library"] == str(tmp_path)
    assert "dataset_library" not in migrated_tg["params"]


def test_v11_migrates_ref_genome_verbs_and_selectors(tmp_path: Path) -> None:
    """Phase 4 migration rewrites retired ref genome verbs, params, and selectors."""
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()

    dense_job = _job_doc("job-dense", "ref/dense-sa", "ref dense-sa")
    dense_job["params"] = {"ref": "/tmp/hs38.fa", "interval": 8}
    (jobs_dir / "job-dense.json").write_text(json.dumps(dense_job), encoding="utf-8")

    count_job = _job_doc("job-count", "ref/count-ns", "ref count-ns")
    count_job["params"] = {"ref": "/tmp/hs38.fa"}
    (jobs_dir / "job-count.json").write_text(json.dumps(count_job), encoding="utf-8")

    verify_job = _job_doc("job-verify", "ref/verify", "ref verify")
    verify_job["params"] = {"ref": "/tmp/hs38.fa"}
    (jobs_dir / "job-verify.json").write_text(json.dumps(verify_job), encoding="utf-8")

    lib_job = _job_doc("job-lib", "ref/library", "ref library")
    lib_job["params"] = {"install": "hs38", "ref": "/tmp/lib"}
    (jobs_dir / "job-lib.json").write_text(json.dumps(lib_job), encoding="utf-8")

    list_job = _job_doc("job-list", "ref/library-list", "ref library-list")
    list_job["params"] = {"ref": "/tmp/lib"}
    (jobs_dir / "job-list.json").write_text(json.dumps(list_job), encoding="utf-8")

    del_job = _job_doc("job-del", "ref/library-delete", "ref library-delete")
    del_job["params"] = {"genome": "hs38", "ref": "/tmp/lib"}
    (jobs_dir / "job-del.json").write_text(json.dumps(del_job), encoding="utf-8")

    dl_manifest = _manifest("ref download")
    (tmp_path / "dl.manifest.json").write_text(
        json.dumps(dl_manifest), encoding="utf-8"
    )

    summary = migrate_paths([tmp_path])
    assert summary.rewritten == 7

    dense = json.loads((jobs_dir / "job-dense.json").read_text(encoding="utf-8"))
    assert dense["op"] == "ref/index"
    assert dense["params"] == {"ref": "/tmp/hs38.fa", "interval": 8, "dense_sa": True}
    assert dense["result"]["command"] == "ref index"

    count = json.loads((jobs_dir / "job-count.json").read_text(encoding="utf-8"))
    assert count["op"] == "ref/check"
    assert count["params"] == {"ref": "/tmp/hs38.fa", "count_ns": True}
    assert count["result"]["command"] == "ref check"

    verify = json.loads((jobs_dir / "job-verify.json").read_text(encoding="utf-8"))
    assert verify["op"] == "ref/check"
    assert verify["params"] == {"ref": "/tmp/hs38.fa"}
    assert verify["result"]["command"] == "ref check"

    lib = json.loads((jobs_dir / "job-lib.json").read_text(encoding="utf-8"))
    assert lib["op"] == "ref/get"
    assert lib["params"] == {"genome": "hs38", "ref": "/tmp/lib"}
    assert lib["result"]["command"] == "ref get"

    listed = json.loads((jobs_dir / "job-list.json").read_text(encoding="utf-8"))
    assert listed["op"] == "ref/list"
    assert listed["result"]["command"] == "ref list"

    deleted = json.loads((jobs_dir / "job-del.json").read_text(encoding="utf-8"))
    assert deleted["op"] == "ref/remove"
    assert deleted["result"]["command"] == "ref remove"

    dl = json.loads((tmp_path / "dl.manifest.json").read_text(encoding="utf-8"))
    assert dl["command"] == "ref get"

    # Second pass is idempotent.
    assert migrate_paths([tmp_path]).rewritten == 0


def test_v11_migrates_cli_ref_library_modes_and_dense_sa_list_delete(
    tmp_path: Path,
) -> None:
    """CLI manifests/last-runs for ref library --list/--delete/--install and
    ref dense-sa list/delete jobs with default interval migrate cleanly."""
    from wgsextract_cli.core._command_migration_rewrite import _rewrite_step_argv

    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()

    # 1. Real CLI-shaped manifests and last-run records for `ref library` modes.
    list_manifest = _manifest(
        "ref library",
        details={"library": "/tmp/lib", "genomes": []},
        provenance={
            "version": "0.15.0",
            "argv": ["ref", "library", "--list", "--ref", "/tmp/lib"],
            "params": {"list": True, "ref": "/tmp/lib", "remote_sizes": False},
            "finished": "2026-12-01T00:00:00+00:00",
        },
    )
    del_manifest = _manifest(
        "ref library",
        details={"deleted": ["/tmp/lib/genomes/hs38.fa.gz"], "bytes_freed": 100},
        provenance={
            "version": "0.15.0",
            "argv": ["ref", "library", "--delete", "hs38", "--ref", "/tmp/lib"],
            "params": {"genome": None, "delete": "hs38", "ref": "/tmp/lib"},
            "finished": "2026-12-01T00:00:00+00:00",
        },
    )
    install_lastrun = {
        "schema": LAST_RUN_SCHEMA,
        "result": _manifest(
            "ref library",
            provenance={
                "version": "0.15.0",
                "argv": ["ref", "library", "--install", "hs38", "--ref", "/tmp/lib"],
                "params": {"genome": None, "install": "hs38", "ref": "/tmp/lib"},
                "finished": "2026-12-01T00:00:00+00:00",
            },
        ),
    }
    list_lastrun = {
        "schema": LAST_RUN_SCHEMA,
        "result": _manifest(
            "ref library",
            provenance={
                "version": "0.15.0",
                "argv": ["ref", "library", "--list"],
                "finished": "2026-12-01T00:00:00+00:00",
            },
        ),
    }
    api_install_manifest = _manifest(
        "ref library",
        provenance={
            "version": "0.15.0",
            "argv": [],
            "params": {"install": "hs38"},
            "finished": "2026-12-01T00:00:00+00:00",
        },
    )
    (tmp_path / "list.manifest.json").write_text(
        json.dumps(list_manifest), encoding="utf-8"
    )
    (tmp_path / "del.manifest.json").write_text(
        json.dumps(del_manifest), encoding="utf-8"
    )
    (tmp_path / "install.last-run.json").write_text(
        json.dumps(install_lastrun), encoding="utf-8"
    )
    (tmp_path / "list.last-run.json").write_text(
        json.dumps(list_lastrun), encoding="utf-8"
    )
    (tmp_path / "api-install.manifest.json").write_text(
        json.dumps(api_install_manifest), encoding="utf-8"
    )

    # 2. ref/dense-sa jobs with formerly-default interval=16 in list/delete modes.
    dense_list = _job_doc("job-dense-list", "ref/dense-sa", "ref dense-sa")
    dense_list["params"] = {"ref": "/tmp/hs38.fa", "list_files": True, "interval": 16}
    dense_del = _job_doc("job-dense-del", "ref/dense-sa", "ref dense-sa")
    dense_del["params"] = {"ref": "/tmp/hs38.fa", "delete": True, "interval": 16}
    dense_build = _job_doc("job-dense-build", "ref/dense-sa", "ref dense-sa")
    dense_build["params"] = {"ref": "/tmp/hs38.fa", "interval": 8}
    (jobs_dir / "job-dense-list.json").write_text(
        json.dumps(dense_list), encoding="utf-8"
    )
    (jobs_dir / "job-dense-del.json").write_text(
        json.dumps(dense_del), encoding="utf-8"
    )
    (jobs_dir / "job-dense-build.json").write_text(
        json.dumps(dense_build), encoding="utf-8"
    )

    summary = migrate_paths([tmp_path])
    assert summary.rewritten == 8

    got_list = json.loads((tmp_path / "list.manifest.json").read_text(encoding="utf-8"))
    assert got_list["command"] == "ref list"
    assert "list" not in got_list["provenance"]["params"]

    got_del = json.loads((tmp_path / "del.manifest.json").read_text(encoding="utf-8"))
    assert got_del["command"] == "ref remove"
    assert got_del["provenance"]["params"]["genome"] is None
    assert got_del["provenance"]["params"]["ref_genome"] == "hs38"
    assert "delete" not in got_del["provenance"]["params"]

    got_install_lr = json.loads(
        (tmp_path / "install.last-run.json").read_text(encoding="utf-8")
    )
    assert got_install_lr["result"]["command"] == "ref get"
    assert got_install_lr["result"]["provenance"]["params"]["genome"] is None
    assert got_install_lr["result"]["provenance"]["params"]["ref_genome"] == "hs38"
    assert "install" not in got_install_lr["result"]["provenance"]["params"]

    got_list_lr = json.loads(
        (tmp_path / "list.last-run.json").read_text(encoding="utf-8")
    )
    assert got_list_lr["result"]["command"] == "ref list"

    got_api_install = json.loads(
        (tmp_path / "api-install.manifest.json").read_text(encoding="utf-8")
    )
    assert got_api_install["command"] == "ref get"
    assert got_api_install["provenance"]["params"] == {"genome": "hs38"}

    # Every migrated job must validate cleanly against its command's parameters.
    for name, op, cls, expect_interval in (
        ("job-dense-list.json", "ref/list", api.RefListParams, None),
        ("job-dense-del.json", "ref/remove", api.RefRemoveParams, None),
        ("job-dense-build.json", "ref/index", api.RefIndexParams, 8),
    ):
        job = json.loads((jobs_dir / name).read_text(encoding="utf-8"))
        assert job["op"] == op
        parsed = path_guard.params_from_json(
            operation_specs.find_spec(op), job["params"]
        )
        assert isinstance(parsed, cls)
        assert parsed.dense_sa is True
        assert getattr(parsed, "interval", None) == expect_interval

    assert _rewrite_step_argv(
        ["ref", "dense-sa", "--ref", "/tmp/hs38.fa", "--interval", "16", "--list"],
        RENAMED_COMMANDS,
    ) == ["ref", "list", "--dense-sa", "--ref", "/tmp/hs38.fa"]

    # Idempotent second pass.
    assert migrate_paths([tmp_path]).rewritten == 0


_KEPT_FIELDS: dict[str, object] = {"network": None, "allow_large_download": False}
_KEPT_EXAMPLE_FIELDS: dict[str, object] = {"mygenomes_library": None, "ref": None}
_OLD_INDEX_FIELDS: dict[str, object] = {
    "ref": "/r/hs38.fa",
    "aligner": None,
    "preset": None,
    "interval": None,
    "list_files": False,
    "delete": False,
    "threads": None,
    "download": False,
    "network": None,
    "allow_large_download": False,
}
_OLD_EXAMPLE_FIELDS: dict[str, object] = {
    "all": False,
    "aspera_key": None,
    "delete": False,
    "download": False,
    "dry_run": False,
    "example_ids": None,
    "force": False,
    "install": False,
    "method": None,
    "mygenomes_library": None,
    "network": None,
    "ref": None,
    "tag": None,
    "test_genome": False,
    "allow_large_download": False,
}
_V16_REQUESTS = [
    # (old op, old params, new op, new params)
    ("library/facts", {"input": "a.bam"}, "library/facts/show", {"input": "a.bam"}),
    ("library/examples", {}, "library/examples/list", {}),
    (
        "library/examples",
        {"tag": ["pacbio"], "download": False, "method": "auto"},
        "library/examples/list",
        {"tag": ["pacbio"]},
    ),
    (
        "library/examples",
        {"download": True, "network": "low"},
        "library/examples/get",
        {"starter": True, "network": "low"},
    ),
    (
        "library/examples",
        {"download": True, "example_ids": ["phase3-chrmt-vcf"], "force": True},
        "library/examples/get",
        {"example_ids": ["phase3-chrmt-vcf"], "force": True},
    ),
    (
        "library/examples",
        {"test_genome": True},
        "library/examples/list",
        {"test_genome": True},
    ),
    (
        "library/examples",
        {"test_genome": True, "install": True},
        "library/examples/get",
        {"test_genome": True},
    ),
    (
        "library/examples",
        {"test_genome": True, "delete": True},
        "library/examples/remove",
        {"test_genome": True},
    ),
    (
        "ref/index",
        {"ref": "/r/hs38.fa", "dense_sa": True, "list_files": True},
        "ref/list",
        {"ref": "/r/hs38.fa", "dense_sa": True},
    ),
    (
        "ref/index",
        {"ref": "/r/hs38.fa", "dense_sa": True, "delete": True, "aligner": "bwa"},
        "ref/remove",
        {"ref": "/r/hs38.fa", "dense_sa": True},
    ),
    (
        "ref/index",
        {"ref": "/r/hs38.fa", "dense_sa": True, "interval": 8, "delete": False},
        "ref/index",
        {"ref": "/r/hs38.fa", "dense_sa": True, "interval": 8},
    ),
    (
        "library/remove",
        {"entry": "Joe", "delete_outputs": True},
        "library/remove",
        {"entry": "Joe", "remove_outputs": True},
    ),
    # Every field the old forms accepted, as the desktop saves them: unset ones
    # as null or false.
    (
        "ref/index",
        _OLD_INDEX_FIELDS | {"dense_sa": True, "list_files": True},
        "ref/list",
        {"ref": "/r/hs38.fa", "dense_sa": True} | _KEPT_FIELDS,
    ),
    (
        "ref/index",
        _OLD_INDEX_FIELDS | {"dense_sa": True, "delete": True, "threads": 8},
        "ref/remove",
        {"ref": "/r/hs38.fa", "dense_sa": True} | _KEPT_FIELDS,
    ),
    (
        "library/examples",
        _OLD_EXAMPLE_FIELDS,
        "library/examples/list",
        {"tag": None, "test_genome": False} | _KEPT_FIELDS | _KEPT_EXAMPLE_FIELDS,
    ),
    (
        "library/examples",
        _OLD_EXAMPLE_FIELDS | {"test_genome": True, "delete": True},
        "library/examples/remove",
        {"test_genome": True} | _KEPT_FIELDS | _KEPT_EXAMPLE_FIELDS,
    ),
]


@pytest.mark.parametrize(("old_op", "old", "op", "params"), _V16_REQUESTS)
def test_3074_saved_requests_migrate_to_current_verbs(
    tmp_path: Path,
    old_op: str,
    old: dict[str, object],
    op: str,
    params: dict[str, object],
) -> None:
    command = old_op.replace("/", " ")
    doc = _job_doc("job", old_op, command, invocation={"argv": ["stale"]})
    doc["params"] = old
    doc["result"] = _manifest(command, provenance={"params": dict(old)})
    saved = tmp_path / "job.json"
    saved.write_text(json.dumps(doc), encoding="utf-8")

    assert migrate_paths([tmp_path]).rewritten == 1

    job = json.loads(saved.read_text(encoding="utf-8"))
    assert (job["op"], job["params"]) == (op, params)
    assert "invocation" not in job
    assert job["result"]["command"] == op.replace("/", " ")
    assert job["result"]["provenance"]["params"] == params
    # The server can rerun it.
    path_guard.params_from_json(operation_specs.find_spec(op), job["params"])
    assert migrate_paths([tmp_path]).rewritten == 0


def test_3074_results_with_only_an_argv_and_example_files_migrate(
    tmp_path: Path,
) -> None:
    ran = tmp_path / "ran.manifest.json"
    ran.write_text(
        json.dumps(
            _manifest(
                "library examples",
                provenance={"argv": ["library", "examples", "--download", "x"]},
            )
        ),
        encoding="utf-8",
    )
    used = tmp_path / "used.manifest.json"
    used.write_text(
        json.dumps(
            _manifest(
                "inspect",
                inputs=[
                    {
                        "path": "x.bam",
                        "artifact": {"producer": {"command": "library examples"}},
                    }
                ],
            )
        ),
        encoding="utf-8",
    )

    assert migrate_paths([tmp_path]).rewritten == 2

    assert json.loads(ran.read_text(encoding="utf-8"))["command"] == (
        "library examples get"
    )
    (source,) = json.loads(used.read_text(encoding="utf-8"))["inputs"]
    assert source["artifact"]["producer"]["command"] == "library examples get"
    # The recorded argv keeps --download; it doesn't make the file change again.
    once = ran.read_bytes(), used.read_bytes()
    assert migrate_paths([tmp_path]).rewritten == 0
    assert (ran.read_bytes(), used.read_bytes()) == once


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("tools install gatk", "tools get gatk"),
        ("--threads 4 tools install gatk", "--threads 4 tools get gatk"),
        (
            "--ref other.fa ref index --dense-sa --delete",
            "--ref other.fa ref remove --dense-sa",
        ),
        (
            "--config=c.toml --ref other.fa ref --threads 2 index --dense-sa --delete",
            "--config=c.toml --ref other.fa --threads 2 ref remove --dense-sa",
        ),
        ("ref --ref other.fa clinvar --delete", "--ref other.fa data remove clinvar"),
        ("--debug --threads 4 deps install gatk", "--debug --threads 4 tools get gatk"),
        ("library facts --genome joe", "library facts show --genome joe"),
        (
            "library facts --workspace w set --sex Male",
            "library facts set --workspace w --sex Male",
        ),
        ("library examples", "library examples list"),
        ("library examples --download", "library examples get --starter"),
        ("library examples --download --tag hifi", "library examples get --tag hifi"),
        (
            "library examples --download --method https id",
            "library examples get --method https id",
        ),
        (
            "library examples --test-genome --install",
            "library examples get --test-genome",
        ),
        (
            "library examples --test-genome --delete",
            "library examples remove --test-genome",
        ),
        (
            "ref index --dense-sa --ref r.fa --list",
            "ref list --dense-sa --ref r.fa",
        ),
        (
            "ref index --dense-sa --interval 8 --delete --ref r.fa",
            "ref remove --dense-sa --ref r.fa",
        ),
        ("library remove Joe --delete-outputs", "library remove Joe --remove-outputs"),
        ("ref clinvar --delete", "data remove clinvar"),
        ("deps install gatk", "tools get gatk"),
    ],
)
def test_3074_retired_spellings_name_the_new_command(
    old: str,
    new: str,
    capsys: pytest.CaptureFixture[str],
    _cli_parser_pair: tuple[argparse.ArgumentParser, argparse.ArgumentParser],
) -> None:
    root, base = _cli_parser_pair
    with pytest.raises(SystemExit) as exc:
        cli_parser.parse_args(root, base, old.split())
    assert exc.value.code == 2
    assert f"Use 'wgsextract {new}' instead." in capsys.readouterr().err
    # The suggestion is itself a command line the parser accepts.
    cli_parser.parse_args(root, base, new.split())


def test_3074_suggestion_quotes_the_options_it_keeps(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _cli_parser_pair: tuple[argparse.ArgumentParser, argparse.ArgumentParser],
) -> None:
    root, base = _cli_parser_pair
    argv = ["--ref", "my refs/$a's.fa", "ref", "index", "--dense-sa", "--delete"]
    for shell, label, quoted in (
        ("posix", "for sh, bash or zsh", """'my refs/$a'"'"'s.fa'"""),
        ("powershell", "for PowerShell", "'my refs/$a''s.fa'"),
        ("cmd", "for Command Prompt", '"my refs/$a\'s.fa"'),
    ):
        monkeypatch.setattr(cli_argv, "current_shell", lambda shell=shell: shell)
        with pytest.raises(SystemExit):
            cli_parser.parse_args(root, base, argv)
        assert (
            f"Use this instead ({label}):\n"
            f"  wgsextract --ref {quoted} ref remove --dense-sa\n"
        ) in capsys.readouterr().err


_HOSTILE_ARGS = (
    "C:\\refs\\$sample.fa",
    "C:\\refs\\$(1+1)`n.fa",
    "C:\\100%\\%PATH%.fa",
    "C:\\my refs\\a&b^c.fa",
    "C:\\my refs\\",
    "it's \u2019here\u2018",
    'say "hi"',
    "--ref=C:\\a b\\$x.fa",
    "--ref=C:\\r.fa",
    "",
)


def _suggested(shell: cli_argv.Shell, arg: str) -> str:
    """The suggested command line for one argument of a program named ``x``."""
    lines = cli_argv.use_instead(["x", arg, "$y"], shell).splitlines()
    return lines[1].strip()


@pytest.mark.parametrize("arg", _HOSTILE_ARGS)
def test_3074_suggestion_is_literal_in_posix_shells(arg: str) -> None:
    assert shlex.split(_suggested("posix", arg)) == ["x", arg, "$y"]


@pytest.mark.parametrize("arg", _HOSTILE_ARGS)
def test_3074_suggestion_is_literal_or_left_out_in_windows_shells(arg: str) -> None:
    powershell = _suggested("powershell", arg).split(" ", 1)[1]
    cmd = _suggested("cmd", arg).split(" ", 1)[1]

    if '"' in arg or not arg or arg.endswith(" refs\\"):
        assert powershell == "... '$y'"
    else:
        # Single quotes: PowerShell expands nothing between them.
        doubled = re.sub("(['\u2018\u2019])", r"\1\1", arg)
        assert powershell == f"'{doubled}' '$y'"
    if "%" in arg or '"' in arg:
        assert cmd == '... "$y"'
    else:
        assert tool_commands._split_windows_argv(cmd) == [arg, "$y"]
        assert "&" not in re.sub('"[^"]*"', "", cmd)


def test_3074_suggestion_says_when_a_value_was_left_out() -> None:
    message = cli_argv.use_instead(["x", "--ref=%A%.fa", "$y"], "cmd")
    assert message.splitlines()[1:] == [
        '  x --ref=... "$y"',
        "Replace ... with the value you gave; it has characters that can't be "
        "quoted safely there.",
    ]


@pytest.mark.parametrize(
    ("parents", "shell"),
    [
        (["python.exe", "pwsh.exe", "cmd.exe"], "powershell"),
        (["wgsextract.exe", "cmd.exe", "explorer.exe"], "cmd"),
        (["bash.exe", "powershell.exe"], "posix"),
        (["explorer.exe"], "powershell"),
    ],
)
def test_3074_suggestion_is_for_the_nearest_shell_on_windows(
    monkeypatch: pytest.MonkeyPatch, parents: list[str], shell: str
) -> None:
    import psutil

    processes = [SimpleNamespace(name=lambda name=name: name) for name in parents]
    monkeypatch.setattr(
        psutil, "Process", lambda: SimpleNamespace(parents=lambda: processes)
    )
    monkeypatch.setattr(cli_argv, "os", SimpleNamespace(name="nt"))
    assert cli_argv.current_shell() == shell


_IDEMPOTENCE_TAILS = (
    (),
    ("--input", "s.bam"),
    ("--dense-sa", "--list", "--ref", "r.fa"),
    ("--dense-sa", "--delete", "--ref", "r.fa"),
    ("--test-genome", "--delete"),
    ("--test-genome",),
    ("--download",),
    ("--list",),
    ("--delete",),
)


def test_3074_migrating_journals_and_reports_twice_changes_nothing(
    tmp_path: Path,
    _cli_parser_pair: tuple[argparse.ArgumentParser, argparse.ArgumentParser],
) -> None:
    root, _ = _cli_parser_pair
    current = {" ".join(entry.path) for entry in cli_help.walk_commands(root)}
    names = sorted(current | set(RENAMED_COMMANDS))
    lines = [[*name.split(), *tail] for name in names for tail in _IDEMPOTENCE_TAILS]
    journal = tmp_path / "analyze.steps.json"
    report = tmp_path / "sample_personal_report.json"

    from wgsextract_cli.core.steps import ResumePolicy, Step, StepJournal

    with StepJournal(journal, "workflow run", ResumePolicy()) as steps:
        # Every save rewrites the whole journal: write these once, with the last.
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(steps, "_save", lambda: None)
            for number, argv in enumerate(lines[:-1]):
                step = Step(f"s:{number}", params={"command": argv})
                with steps.running(steps.decide(step)):
                    pass
        last = Step(f"s:{len(lines) - 1}", params={"command": lines[-1]})
        with steps.running(steps.decide(last)):
            pass
    assert len(json.loads(journal.read_bytes())["steps"]) == len(lines)
    report.write_text(
        json.dumps(
            {
                "schema": REPORT_SCHEMA,
                "sections": {
                    "all": {
                        "missing": [
                            {"what": "x", "command": f"wgsextract {shlex.join(argv)}"}
                            for argv in lines
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    assert migrate_paths([tmp_path]).rewritten == 2
    once = journal.read_bytes(), report.read_bytes()
    assert migrate_paths([tmp_path]).rewritten == 0
    assert (journal.read_bytes(), report.read_bytes()) == once

    recommended = [
        item["command"].removeprefix("wgsextract ")
        for item in json.loads(once[1])["sections"]["all"]["missing"]
    ]
    for argv, line in zip(lines, recommended, strict=True):
        name = " ".join(argv)
        # Commands that are current, and never were a retired spelling, stay.
        if name in current and name not in RENAMED_COMMANDS:
            assert line == name


def test_3074_help_names_the_new_command(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["help", "tools", "install"])
    assert exc.value.code == 2
    assert "Use 'wgsextract help tools get'." in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["tools"], "give a subcommand: check, list,"),
        (["library", "facts", "shwo"], "Did you mean 'show'"),
        (["tools", "gett"], "Did you mean 'get'"),
        (["library", "examples", "get", "--strater"], "Did you mean '--starter'"),
    ],
)
def test_3074_bare_groups_and_typos_do_not_name_a_retired_command(
    argv: list[str],
    expected: str,
    capsys: pytest.CaptureFixture[str],
    _cli_parser_pair: tuple[argparse.ArgumentParser, argparse.ArgumentParser],
) -> None:
    root, base = _cli_parser_pair
    with pytest.raises(SystemExit):
        cli_parser.parse_args(root, base, argv)
    error = capsys.readouterr().err
    assert expected in error and " instead." not in error


def test_v11_migrates_inspect_group_and_preserves_retained_info_subcommands(
    tmp_path: Path,
) -> None:
    """Phase 5 migration rewrites info/vcf info/fastq info/raw info/bam identify
    (including vcf_input -> input) while leaving info chip untouched and migrating
    info calculate-coverage/coverage-sample to qc coverage."""
    cases = [
        ("info", "inspect", "info", "inspect", {"input": "/tmp/s.bam"}),
        ("vcf info", "inspect", "vcf/info", "inspect", {"vcf_input": "/tmp/s.vcf.gz"}),
        (
            "fastq info",
            "inspect",
            "fastq/info",
            "inspect",
            {"input": "/tmp/s_R1.fq.gz"},
        ),
        ("raw info", "inspect", "raw/info", "inspect", {"input": "/tmp/s.dfna.gz"}),
        (
            "bam identify",
            "inspect build",
            "bam/identify",
            "inspect/build",
            {"input": "/tmp/s.bam"},
        ),
    ]
    for idx, (old_cmd, _new_cmd, old_op, _new_op, params) in enumerate(cases):
        (tmp_path / f"case-{idx}.manifest.json").write_text(
            json.dumps(_manifest(old_cmd, provenance={"params": dict(params)})),
            encoding="utf-8",
        )
        job = _job_doc(f"job-{idx}", old_op, old_cmd)
        job["params"] = dict(params)
        (tmp_path / f"job-{idx}.json").write_text(json.dumps(job), encoding="utf-8")

    # Retained `info chip` in report recommendations (including after flags)
    # must NOT be rewritten, and `vcf info` with both `--input` and `--vcf-input`
    # must keep only the VCF override in either argument order.
    report_path = tmp_path / "report.manifest.json"
    report_path.write_text(
        json.dumps(
            {
                "schema": REPORT_SCHEMA,
                "sections": {
                    "overview": {
                        "missing": [
                            {"command": "wgsextract info --input /tmp/s.bam"},
                            {
                                "command": "wgsextract vcf info --vcf-input /tmp/s.vcf.gz"
                            },
                            {
                                "command": "wgsextract vcf info --input /tmp/old.bam --vcf-input /tmp/s.vcf.gz --outdir /tmp/out"
                            },
                            {
                                "command": "wgsextract vcf info --vcf-input=/tmp/s.vcf.gz -i /tmp/old.bam -o /tmp/out"
                            },
                            {
                                "command": "wgsextract vcf info --input /tmp/s.vcf.gz --outdir=/tmp/out"
                            },
                            {"command": "wgsextract info chip --input /tmp/raw.txt"},
                            {"command": "wgsextract info --input /tmp/raw.txt chip"},
                            {
                                "command": "wgsextract info --allow-online-only /data/ref.fa chip"
                            },
                            {
                                "command": "wgsextract info calculate-coverage --input /tmp/s.bam"
                            },
                            {
                                "command": "wgsextract info coverage-sample --input /tmp/s.bam"
                            },
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    # Saved `vcf/info` job with both vcf_input and outdir strips obsolete outdir on
    # the runnable job params while keeping historical provenance outdir intact.
    vcf_job_path = tmp_path / "job-vcf-outdir.json"
    vcf_job = _job_doc("job-vcf-outdir", "vcf/info", "vcf info")
    vcf_job["params"] = {
        "input": "/tmp/old.bam",
        "vcf_input": "/tmp/s.vcf.gz",
        "outdir": "/tmp/legacy_out",
    }
    vcf_job["result"] = _manifest(
        "vcf info",
        provenance={
            "params": {
                "input": "/tmp/old.bam",
                "vcf_input": "/tmp/s.vcf.gz",
                "outdir": "/tmp/legacy_out",
            }
        },
    )
    vcf_job_path.write_text(json.dumps(vcf_job), encoding="utf-8")

    # Step journal with retained `info --input ... chip` vs `vcf info`
    # with both --input and --vcf-input.
    journal_path = tmp_path / "workflow.steps.json"
    journal_path.write_text(
        json.dumps(
            {
                "schema": "wgsextract.steps/1",
                "workflow": "workflow run",
                "steps": {
                    "s_chip": {
                        "status": "complete",
                        "params": {
                            "command": [
                                "info",
                                "--input",
                                "/tmp/raw.txt",
                                "chip",
                            ]
                        },
                    },
                    "s_vcf": {
                        "status": "complete",
                        "params": {
                            "command": [
                                "vcf",
                                "info",
                                "--input",
                                "/tmp/old.bam",
                                "--vcf-input",
                                "/tmp/s.vcf.gz",
                                "--outdir",
                                "/tmp/out",
                            ]
                        },
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    summary = migrate_paths([tmp_path])
    assert summary.rewritten == len(cases) * 2 + 3

    for idx, (_old_cmd, new_cmd, _old_op, new_op, _params) in enumerate(cases):
        manifest = json.loads(
            (tmp_path / f"case-{idx}.manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["command"] == new_cmd
        job = json.loads((tmp_path / f"job-{idx}.json").read_text(encoding="utf-8"))
        assert job["op"] == new_op
        assert job["result"]["command"] == new_cmd
        if idx == 1:
            assert job["params"] == {"input": "/tmp/s.vcf.gz"}
            assert manifest["provenance"]["params"] == {"input": "/tmp/s.vcf.gz"}

    migrated_vcf_job = json.loads(vcf_job_path.read_text(encoding="utf-8"))
    assert migrated_vcf_job["op"] == "inspect"
    assert migrated_vcf_job["params"] == {"input": "/tmp/s.vcf.gz"}
    assert migrated_vcf_job["result"]["provenance"]["params"] == {
        "input": "/tmp/s.vcf.gz",
        "outdir": "/tmp/legacy_out",
    }
    from wgsextract_cli.server.operations import find as find_op

    path_guard.params_from_json(
        find_op("inspect"), migrated_vcf_job["params"]
    ).preflight()

    migrated_journal = json.loads(journal_path.read_text(encoding="utf-8"))
    assert migrated_journal["steps"]["s_chip"]["params"]["command"] == [
        "microarray",
        "identify",
        "--input",
        "/tmp/raw.txt",
    ]
    assert migrated_journal["steps"]["s_vcf"]["params"]["command"] == [
        "inspect",
        "--input",
        "/tmp/s.vcf.gz",
    ]

    report = json.loads(report_path.read_text(encoding="utf-8"))
    commands = [item["command"] for item in report["sections"]["overview"]["missing"]]
    assert commands == [
        "wgsextract inspect --input /tmp/s.bam",
        "wgsextract inspect --input /tmp/s.vcf.gz",
        "wgsextract inspect --input /tmp/s.vcf.gz",
        "wgsextract inspect --input=/tmp/s.vcf.gz",
        "wgsextract inspect --input /tmp/s.vcf.gz",
        "wgsextract microarray identify --input /tmp/raw.txt",
        "wgsextract microarray identify --input /tmp/raw.txt",
        "wgsextract microarray identify --allow-online-only /data/ref.fa",
        "wgsextract qc coverage --input /tmp/s.bam",
        "wgsextract qc coverage --quick --input /tmp/s.bam",
    ]
    assert migrate_paths([tmp_path]).rewritten == 0


def test_v13_migrates_retired_extract_group_and_clair3_onnx(tmp_path: Path) -> None:
    cases = [
        (
            "extract region",
            "reads region",
            "extract/region",
            "reads/region",
            {"input": "/tmp/sample.cram", "target": "ymt", "formats": "bam,vcf"},
        ),
        (
            "extract hirisplex-s",
            "report hirisplex-s",
            "extract/hirisplex-s",
            "report/hirisplex-s",
            {"input": "/tmp/sample.vcf.gz"},
        ),
        (
            "vcf clair3-onnx",
            "call clair3-onnx",
            "vcf/clair3-onnx",
            "call/clair3-onnx",
            {
                "stage": "pileup",
                "model": "/tmp/pileup.onnx",
                "tensors": "/tmp/pileup.npy",
                "output": "/tmp/pileup.prediction",
            },
        ),
    ]
    for idx, (old_cmd, _new_cmd, old_op, _new_op, params) in enumerate(cases):
        (tmp_path / f"case-{idx}.manifest.json").write_text(
            json.dumps(_manifest(old_cmd, provenance={"params": params})),
            encoding="utf-8",
        )
        job_doc = _job_doc(f"job-{idx}", old_op, old_cmd)
        job_doc["params"] = params
        (tmp_path / f"job-{idx}.json").write_text(json.dumps(job_doc), encoding="utf-8")

    journal_path = tmp_path / "run.steps.json"
    journal_path.write_text(
        json.dumps(
            {
                "schema": "wgsextract.steps/1",
                "workflow": "workflow run",
                "steps": {
                    "s_region": {
                        "status": "complete",
                        "params": {
                            "command": [
                                "extract",
                                "region",
                                "--input",
                                "/tmp/sample.cram",
                                "--target",
                                "mt",
                                "--formats",
                                "fasta",
                            ]
                        },
                        "outputs": [],
                    },
                    "s_hirisplex": {
                        "status": "complete",
                        "params": {
                            "command": [
                                "extract",
                                "hirisplex-s",
                                "--input",
                                "/tmp/sample.vcf.gz",
                            ]
                        },
                        "outputs": [],
                    },
                    "s_clair3": {
                        "status": "complete",
                        "params": {
                            "command": [
                                "vcf",
                                "clair3-onnx",
                                "--stage",
                                "pileup",
                            ]
                        },
                        "outputs": [],
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    summary = migrate_paths([tmp_path])
    assert summary.rewritten == len(cases) * 2 + 1

    for idx, (_old_cmd, new_cmd, _old_op, new_op, _params) in enumerate(cases):
        manifest = json.loads(
            (tmp_path / f"case-{idx}.manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["command"] == new_cmd
        job = json.loads((tmp_path / f"job-{idx}.json").read_text(encoding="utf-8"))
        assert job["op"] == new_op
        assert job["result"]["command"] == new_cmd

    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    assert journal["steps"]["s_region"]["params"]["command"][:2] == ["reads", "region"]
    assert journal["steps"]["s_hirisplex"]["params"]["command"][:2] == [
        "report",
        "hirisplex-s",
    ]
    assert journal["steps"]["s_clair3"]["params"]["command"][:2] == [
        "call",
        "clair3-onnx",
    ]
    assert migrate_paths([tmp_path]).rewritten == 0
    assert not hasattr(api, "extract")


def test_v13_migrates_raw_compare_and_phase_into_consensus(tmp_path: Path) -> None:
    """MIGRATION_VERSION 13 rewrites raw compare/phase into consensus compare/phase
    and retires the raw CLI group and api.raw module."""
    assert not hasattr(api, "raw")
    assert not hasattr(api, "RawCompareParams")
    assert not hasattr(api, "RawPhaseParams")
    assert hasattr(api.consensus, "compare")
    assert hasattr(api.consensus, "phase")
    assert hasattr(api, "ConsensusCompareParams")
    assert hasattr(api, "ConsensusPhaseParams")

    cases = [
        (
            "raw compare",
            "consensus compare",
            "raw/compare",
            "consensus/compare",
            {"input": "/tmp/a.dfna.gz", "input2": "/tmp/b.dfna.gz"},
        ),
        (
            "raw phase",
            "consensus phase",
            "raw/phase",
            "consensus/phase",
            {
                "input": "/tmp/child.dfna.gz",
                "mother": "/tmp/mom.dfna.gz",
                "father": "/tmp/dad.dfna.gz",
            },
        ),
    ]
    for idx, (old_cmd, _new_cmd, old_op, _new_op, params) in enumerate(cases):
        (tmp_path / f"case-{idx}.manifest.json").write_text(
            json.dumps(_manifest(old_cmd, provenance={"params": dict(params)})),
            encoding="utf-8",
        )
        job = _job_doc(f"job-{idx}", old_op, old_cmd)
        job["params"] = dict(params)
        (tmp_path / f"job-{idx}.json").write_text(json.dumps(job), encoding="utf-8")

    journal_path = tmp_path / "workflow.steps.json"
    journal_path.write_text(
        json.dumps(
            {
                "schema": "wgsextract.steps/1",
                "workflow": "workflow run",
                "steps": {
                    "s_cmp": {
                        "status": "complete",
                        "params": {
                            "command": [
                                "raw",
                                "compare",
                                "--input",
                                "/tmp/a.dfna.gz",
                                "--input2",
                                "/tmp/b.dfna.gz",
                            ]
                        },
                    },
                    "s_phase": {
                        "status": "complete",
                        "params": {
                            "command": [
                                "raw",
                                "phase",
                                "--input",
                                "/tmp/child.dfna.gz",
                                "--mother",
                                "/tmp/mom.dfna.gz",
                            ]
                        },
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    report_path = tmp_path / "report.manifest.json"
    report_path.write_text(
        json.dumps(
            {
                "schema": REPORT_SCHEMA,
                "sections": {
                    "overview": {
                        "missing": [
                            {
                                "command": "wgsextract raw compare --input /tmp/a.dfna.gz --input2 /tmp/b.dfna.gz"
                            },
                            {
                                "command": "wgsextract raw phase --input /tmp/child.dfna.gz --mother /tmp/mom.dfna.gz"
                            },
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    summary = migrate_paths([tmp_path])
    assert summary.rewritten == len(cases) * 2 + 2

    from wgsextract_cli.server.operations import find as find_op

    for idx, (_old_cmd, new_cmd, _old_op, new_op, params) in enumerate(cases):
        manifest = json.loads(
            (tmp_path / f"case-{idx}.manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["command"] == new_cmd
        job = json.loads((tmp_path / f"job-{idx}.json").read_text(encoding="utf-8"))
        assert job["op"] == new_op
        assert job["result"]["command"] == new_cmd
        assert job["params"] == params
        path_guard.params_from_json(find_op(new_op), job["params"]).preflight()

    migrated_journal = json.loads(journal_path.read_text(encoding="utf-8"))
    assert migrated_journal["steps"]["s_cmp"]["params"]["command"][:2] == [
        "consensus",
        "compare",
    ]
    assert migrated_journal["steps"]["s_phase"]["params"]["command"][:2] == [
        "consensus",
        "phase",
    ]

    report = json.loads(report_path.read_text(encoding="utf-8"))
    commands = [item["command"] for item in report["sections"]["overview"]["missing"]]
    assert commands == [
        "wgsextract consensus compare --input /tmp/a.dfna.gz --input2 /tmp/b.dfna.gz",
        "wgsextract consensus phase --input /tmp/child.dfna.gz --mother /tmp/mom.dfna.gz",
    ]
    assert migrate_paths([tmp_path]).rewritten == 0


def test_v14_migrates_microarray_group_and_preserves_retained_subcommands(
    tmp_path: Path,
) -> None:
    """Phase 5 v14 migration rewrites bare `microarray` -> `microarray make`
    and `info chip` -> `microarray identify`, while leaving `microarray compare`,
    `microarray merge`, and `microarray liftover` untouched."""
    assert MIGRATION_VERSION >= 14
    cases = [
        ("microarray", "microarray make", "microarray", "microarray/make"),
        ("info chip", "microarray identify", "info/chip", "microarray/identify"),
    ]
    for idx, (old_cmd, _new_cmd, old_op, _new_op) in enumerate(cases):
        (tmp_path / f"case-{idx}.manifest.json").write_text(
            json.dumps(_manifest(old_cmd)),
            encoding="utf-8",
        )
        (tmp_path / f"job-{idx}.json").write_text(
            json.dumps(_job_doc(f"job-{idx}", old_op, old_cmd)),
            encoding="utf-8",
        )

    report_path = tmp_path / "report.manifest.json"
    report_path.write_text(
        json.dumps(
            {
                "schema": REPORT_SCHEMA,
                "sections": {
                    "microarray": {
                        "missing": [
                            {
                                "command": "wgsextract microarray --input /tmp/s.cram --formats 23andme_v5"
                            },
                            {"command": "wgsextract info chip --input /tmp/raw.txt"},
                            {
                                "command": "wgsextract microarray compare --input /tmp/a.txt --input2 /tmp/b.txt"
                            },
                            {
                                "command": "wgsextract microarray merge /tmp/a.txt /tmp/b.txt"
                            },
                            {
                                "command": "wgsextract microarray liftover --input /tmp/a.txt --target 38"
                            },
                            {
                                "command": "wgsextract microarray make --input /tmp/s.cram"
                            },
                            {
                                "command": "wgsextract microarray identify --input /tmp/raw.txt"
                            },
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    journal_path = tmp_path / "steps.json"
    journal_path.write_text(
        json.dumps(
            {
                "schema": "wgsextract.steps/1",
                "workflow": "workflow run",
                "steps": {
                    "s_make": {
                        "status": "ok",
                        "params": {"command": ["microarray", "--input", "/tmp/s.cram"]},
                    },
                    "s_compare": {
                        "status": "ok",
                        "params": {
                            "command": [
                                "microarray",
                                "compare",
                                "--input",
                                "/tmp/a.txt",
                                "--input2",
                                "/tmp/b.txt",
                            ]
                        },
                    },
                    "s_chip": {
                        "status": "ok",
                        "params": {
                            "command": ["info", "chip", "--input", "/tmp/raw.txt"]
                        },
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    summary = migrate_paths([tmp_path])
    assert summary.rewritten == len(cases) * 2 + 2

    for idx, (_old_cmd, new_cmd, _old_op, new_op) in enumerate(cases):
        manifest = json.loads(
            (tmp_path / f"case-{idx}.manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["command"] == new_cmd
        job = json.loads((tmp_path / f"job-{idx}.json").read_text(encoding="utf-8"))
        assert job["op"] == new_op
        assert job["result"]["command"] == new_cmd

    report = json.loads(report_path.read_text(encoding="utf-8"))
    commands = [item["command"] for item in report["sections"]["microarray"]["missing"]]
    assert commands == [
        "wgsextract microarray make --input /tmp/s.cram --formats 23andme_v5",
        "wgsextract microarray identify --input /tmp/raw.txt",
        "wgsextract microarray compare --input /tmp/a.txt --input2 /tmp/b.txt",
        "wgsextract microarray merge /tmp/a.txt /tmp/b.txt",
        "wgsextract microarray liftover --input /tmp/a.txt --target 38",
        "wgsextract microarray make --input /tmp/s.cram",
        "wgsextract microarray identify --input /tmp/raw.txt",
    ]

    migrated_journal = json.loads(journal_path.read_text(encoding="utf-8"))
    assert migrated_journal["steps"]["s_make"]["params"]["command"] == [
        "microarray",
        "make",
        "--input",
        "/tmp/s.cram",
    ]
    assert migrated_journal["steps"]["s_compare"]["params"]["command"] == [
        "microarray",
        "compare",
        "--input",
        "/tmp/a.txt",
        "--input2",
        "/tmp/b.txt",
    ]
    assert migrated_journal["steps"]["s_chip"]["params"]["command"] == [
        "microarray",
        "identify",
        "--input",
        "/tmp/raw.txt",
    ]

    assert not hasattr(api, "info")
    assert not hasattr(api, "ChipParams")
    assert not hasattr(api, "MicroarrayParams")
    assert hasattr(api.microarray, "make")
    assert hasattr(api.microarray, "identify")
    assert not hasattr(api.microarray, "generate")
    assert operation_specs.get_operation_spec("microarray") is None
    assert operation_specs.get_operation_spec("info/chip") is None
    assert operation_specs.get_operation_spec("microarray/make") is not None
    assert operation_specs.get_operation_spec("microarray/identify") is not None

    assert migrate_paths([tmp_path]).rewritten == 0


def test_v14_microarray_migration_preserves_intervening_subcommands_and_value_options(
    tmp_path: Path,
) -> None:
    """#2181 review: valid `microarray --input raw.txt identify` and `make` must
    not be rewritten, while legacy `microarray --input s.bam --aadr-sample-id merge`
    must still migrate to `microarray make`."""
    journal = tmp_path / "edge.steps.json"
    journal.write_text(
        json.dumps(
            {
                "schema": "wgsextract.steps/1",
                "workflow": "workflow run",
                "steps": {
                    "already_identify": {
                        "status": "complete",
                        "params": {
                            "command": [
                                "microarray",
                                "--input",
                                "/tmp/raw.txt",
                                "identify",
                            ]
                        },
                        "outputs": [],
                    },
                    "already_make": {
                        "status": "complete",
                        "params": {
                            "command": [
                                "microarray",
                                "--input",
                                "/tmp/s.bam",
                                "make",
                            ]
                        },
                        "outputs": [],
                    },
                    "legacy_aadr_id_merge": {
                        "status": "complete",
                        "params": {
                            "command": [
                                "microarray",
                                "--input",
                                "/tmp/s.bam",
                                "--aadr-sample-id",
                                "merge",
                            ]
                        },
                        "outputs": [],
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    report = tmp_path / "edge.report.json"
    report.write_text(
        json.dumps(
            {
                "schema": REPORT_SCHEMA,
                "sections": {
                    "overview": {
                        "missing": [
                            {
                                "command": "wgsextract microarray --input /tmp/raw.txt identify"
                            },
                            {
                                "command": "wgsextract microarray --input /tmp/s.bam make"
                            },
                            {
                                "command": "wgsextract microarray --input /tmp/s.bam --aadr-sample-id merge"
                            },
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    summary = migrate_paths([tmp_path])
    assert summary.rewritten == 2

    migrated_journal = json.loads(journal.read_text(encoding="utf-8"))
    assert migrated_journal["steps"]["already_identify"]["params"]["command"] == [
        "microarray",
        "--input",
        "/tmp/raw.txt",
        "identify",
    ]
    assert migrated_journal["steps"]["already_make"]["params"]["command"] == [
        "microarray",
        "--input",
        "/tmp/s.bam",
        "make",
    ]
    assert migrated_journal["steps"]["legacy_aadr_id_merge"]["params"]["command"] == [
        "microarray",
        "make",
        "--input",
        "/tmp/s.bam",
        "--aadr-sample-id",
        "merge",
    ]

    migrated_report = json.loads(report.read_text(encoding="utf-8"))
    cmds = [
        item["command"] for item in migrated_report["sections"]["overview"]["missing"]
    ]
    assert cmds == [
        "wgsextract microarray --input /tmp/raw.txt identify",
        "wgsextract microarray --input /tmp/s.bam make",
        "wgsextract microarray make --input /tmp/s.bam --aadr-sample-id merge",
    ]
    assert migrate_paths([tmp_path]).rewritten == 0


def test_2836_vep_resource_docs_use_current_implementation_paths() -> None:
    """Current source references must not direct developers to pickle shims."""
    retired_paths = (
        "src/wgsextract_cli/commands/_vep_resources.py",
        "src/wgsextract_cli/commands/_vep_rs_cache.py",
    )
    for name in git_bytes("ls-files", "-z", "--", "docs", cwd=ROOT).split(b"\0"):
        if not name:
            continue
        path = ROOT / os.fsdecode(name)
        if path.suffix != ".md" or _is_allowed(path.relative_to(ROOT).as_posix()):
            continue
        text = path.read_text(encoding="utf-8")
        assert all(retired not in text for retired in retired_paths), path


def test_2836_reference_dataset_former_modules_are_import_only() -> None:
    import ast

    former_paths = (
        "src/wgsextract_cli/commands/ref/acmg_data.py",
        "src/wgsextract_cli/commands/ref/cytobands.py",
        "src/wgsextract_cli/commands/ref/gtex.py",
        "src/wgsextract_cli/commands/ref/regulatory.py",
    )
    for relative in former_paths:
        tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
        assert isinstance(tree.body[0], ast.Expr)
        assert isinstance(tree.body[0].value, ast.Constant)
        for node in tree.body[1:]:
            assert isinstance(node, ast.ImportFrom), relative
            assert node.level == 0
            assert node.module is not None
            assert node.module.startswith("wgsextract_cli.commands.data_resources.")
            assert all(alias.name == alias.asname for alias in node.names)


def test_2836_reference_dataset_imports_use_current_implementations() -> None:
    import ast

    moved_modules = ("acmg_data", "cytobands", "gtex", "regulatory")
    moved_module_bytes = tuple(module.encode() for module in moved_modules)
    former_package = "wgsextract_cli.commands.ref"
    retired_references = tuple(
        reference.encode()
        for module in moved_modules
        for reference in (
            f"{former_package}.{module}",
            f"{former_package.replace('.', '/')}/{module}.py",
        )
    )
    # Literal paths: an f-string here reads as the move-blocking input src/*/*.py.
    compatibility_paths = {
        "src/wgsextract_cli/commands/ref/acmg_data.py",
        "src/wgsextract_cli/commands/ref/cytobands.py",
        "src/wgsextract_cli/commands/ref/gtex.py",
        "src/wgsextract_cli/commands/ref/regulatory.py",
        "tests/test_task_parameter_pickle_compatibility.py",
    }
    for name in git_bytes("ls-files", "-z", cwd=ROOT).split(b"\0"):
        if not name:
            continue
        relative = os.fsdecode(name)
        path = ROOT / relative
        if (
            not path.is_file()
            or relative in compatibility_paths
            # Text lockfiles can contain source paths and must still be checked.
            or path.suffix.lower() in _BINARY_SUFFIXES - {".lock"}
        ):
            continue
        text = path.read_bytes()
        if not any(module in text for module in moved_module_bytes):
            continue
        if path.suffix == ".py":
            for node in ast.walk(ast.parse(text, filename=relative)):
                if isinstance(node, ast.ImportFrom) and node.module == former_package:
                    assert not any(
                        alias.name in moved_modules for alias in node.names
                    ), f"{relative}:{node.lineno}: import from former dataset package"
            # The guard itself contains retired references as test inputs, not imports.
            if relative == "tests/test_command_renames.py":
                continue
        elif _is_allowed(relative) or b"\0" in text:
            continue
        assert all(retired not in text for retired in retired_references), path


@pytest.mark.parametrize(
    ("relative", "contents"),
    [
        ("scripts/unrelated.py", b"not valid Python !!!\n"),
        ("docs/image.png", b"wgsextract_cli.commands.ref.gtex\n"),
    ],
)
def test_2836_reference_dataset_guard_skips_non_candidates(
    relative: str,
    contents: bytes,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_bytes(contents)
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)
    monkeypatch.setattr(
        f"{__name__}.git_bytes", lambda *args, **kwargs: relative.encode() + b"\0"
    )

    test_2836_reference_dataset_imports_use_current_implementations()


@pytest.mark.parametrize(
    "source",
    [
        "from wgsextract_cli.commands.ref import (\n    acmg_data as ref_acmg_data,\n)\n",
        "from wgsextract_cli.commands.ref import (\n    cytobands as ref_cytobands,\n)\n",
        "from wgsextract_cli.commands.ref import (\n    gtex as ref_gtex,\n)\n",
        "from wgsextract_cli.commands.ref import (\n    regulatory as ref_regulatory,\n)\n",
    ],
    ids=["acmg_data", "cytobands", "gtex", "regulatory"],
)
@pytest.mark.parametrize(
    "relative", ["src/dispatcher.py", "scripts/dispatcher.py", "tests/dispatcher.py"]
)
def test_2836_reference_dataset_guard_rejects_former_import_from_aliases(
    source: str, relative: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)
    monkeypatch.setattr(
        f"{__name__}.git_bytes", lambda *args, **kwargs: relative.encode() + b"\0"
    )

    with pytest.raises(AssertionError, match="import from former dataset package"):
        test_2836_reference_dataset_imports_use_current_implementations()


@pytest.mark.parametrize("module", ["acmg_data", "cytobands", "gtex", "regulatory"])
@pytest.mark.parametrize(
    ("relative", "reference"),
    {
        "scripts/dispatcher.py": "import wgsextract_cli.commands.ref.{module}\n",
        "tests/dispatcher.py": "from wgsextract_cli.commands.ref.{module} import run\n",
        "docs/dataset.md": "src/wgsextract_cli/commands/ref/{module}.py\n",
        "paths.lock": "wgsextract_cli/commands/ref/{module}.py\n",
    }.items(),
)
def test_2836_reference_dataset_guard_rejects_former_text_references(
    module: str,
    relative: str,
    reference: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(reference.format(module=module), encoding="utf-8")
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)
    monkeypatch.setattr(
        f"{__name__}.git_bytes", lambda *args, **kwargs: relative.encode() + b"\0"
    )

    # The failure names the file as a Path; match its POSIX-style relative tail,
    # which both PosixPath and WindowsPath reprs contain.
    with pytest.raises(AssertionError, match=re.escape(relative)):
        test_2836_reference_dataset_imports_use_current_implementations()


_CLAIR3_MODULES = ("clair3", "clair3_models", "clair3_runtime", "clair3_readiness")
_CLAIR3_FORMER_PATHS = (
    "src/wgsextract_cli/commands/vcf/clair3.py",
    "src/wgsextract_cli/commands/vcf/clair3_models.py",
    "src/wgsextract_cli/commands/vcf/clair3_runtime.py",
    "src/wgsextract_cli/commands/vcf/clair3_readiness.py",
)


def test_2836_clair3_former_modules_are_import_only() -> None:
    import ast

    for relative in _CLAIR3_FORMER_PATHS:
        tree = ast.parse((ROOT / relative).read_bytes())
        assert isinstance(tree.body[0], ast.Expr)
        for node in tree.body[1:]:
            assert isinstance(node, ast.ImportFrom), relative
            assert node.level == 0
            assert node.module is not None
            assert node.module.startswith("wgsextract_cli.commands.call.clair3")
            assert all(alias.name == alias.asname for alias in node.names)


def _clair3_former_imports(text: bytes, relative: str) -> list[int]:
    import ast
    import importlib.util

    tree = ast.parse(text, filename=relative)
    former_package = "wgsextract_cli.commands.vcf"
    package = ".".join(Path(relative).parent.parts[1:])
    aliases = set()
    failures = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                try:
                    module = importlib.util.resolve_name(
                        "." * node.level + module, package
                    )
                except (ImportError, ValueError):
                    continue
            if module == former_package:
                if any(alias.name in _CLAIR3_MODULES for alias in node.names):
                    failures.append(node.lineno)
            elif module == "wgsextract_cli.commands":
                aliases.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "vcf"
                )
            elif any(module == former_package + "." + name for name in _CLAIR3_MODULES):
                failures.append(node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == former_package:
                    aliases.add(alias.asname or alias.name)
                elif any(
                    alias.name == former_package + "." + name
                    for name in _CLAIR3_MODULES
                ):
                    failures.append(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in _CLAIR3_MODULES:
            if ast.unparse(node.value) in aliases:
                failures.append(node.lineno)
    return failures


def test_2836_clair3_consumers_use_task_modules() -> None:
    retired_references = tuple(
        reference.encode()
        for module in _CLAIR3_MODULES
        for reference in (
            "wgsextract_cli.commands.vcf." + module,
            "wgsextract_cli/commands/vcf/" + module + ".py",
        )
    )
    compatibility_paths = {
        *_CLAIR3_FORMER_PATHS,
        "tests/test_task_parameter_pickle_compatibility.py",
    }
    for name in git_bytes("ls-files", "-z", cwd=ROOT).split(b"\0"):
        if not name:
            continue
        relative = os.fsdecode(name)
        path = ROOT / relative
        if (
            not path.is_file()
            or relative in compatibility_paths
            or path.suffix.lower() in _BINARY_SUFFIXES - {".lock"}
        ):
            continue
        text = path.read_bytes()
        if b"clair3" not in text:
            continue
        if path.suffix == ".py":
            assert not _clair3_former_imports(text, relative), relative
            if relative == "tests/test_command_renames.py":
                continue
        elif _is_allowed(relative) or b"\0" in text:
            continue
        assert all(reference not in text for reference in retired_references), relative


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "src/wgsextract_cli/commands/vcf/consumer.py",
            "from .clair3 import run_clair3",
        ),
        (
            "src/wgsextract_cli/commands/vcf/consumer.py",
            "from . import clair3 as caller",
        ),
        (
            "scripts/consumer.py",
            "from wgsextract_cli.commands.vcf import clair3_models as models",
        ),
        (
            "tests/consumer.py",
            "import wgsextract_cli.commands.vcf.clair3_runtime as runtime",
        ),
        (
            "src/wgsextract_cli/commands/consumer.py",
            "from . import vcf as former\nformer.clair3_readiness.clair3_items",
        ),
        (
            "scripts/consumer.py",
            "import wgsextract_cli.commands.vcf as former\nformer.clair3.run_clair3",
        ),
    ],
)
def test_2836_clair3_import_guard_rejects_former_consumers(
    relative: str, text: str
) -> None:
    assert _clair3_former_imports(text.encode(), relative)


def test_2836_clair3_import_guard_accepts_task_and_format_helpers() -> None:
    text = b"from wgsextract_cli.commands.call import clair3\nfrom wgsextract_cli.commands.vcf import caller_ploidy"
    assert not _clair3_former_imports(text, "scripts/consumer.py")


_DEEPVARIANT_MODULES = (
    "deepvariant",
    "deepvariant_readiness",
    "deepvariant_pipeline",
    "deepvariant_pipeline.models",
    "deepvariant_pipeline.resources",
    "deepvariant_pipeline.stages",
)
_DEEPVARIANT_FORMER_PATHS = (
    "src/wgsextract_cli/commands/vcf/deepvariant.py",
    "src/wgsextract_cli/commands/vcf/deepvariant_pipeline/models.py",
    "src/wgsextract_cli/commands/vcf/deepvariant_pipeline/resources.py",
    "src/wgsextract_cli/commands/vcf/deepvariant_pipeline/stages.py",
    "src/wgsextract_cli/commands/vcf/deepvariant_readiness.py",
)


def test_2836_deepvariant_former_modules_are_import_only() -> None:
    import ast

    for relative in _DEEPVARIANT_FORMER_PATHS:
        tree = ast.parse((ROOT / relative).read_bytes())
        assert isinstance(tree.body[0], ast.Expr)
        for node in tree.body[1:]:
            assert isinstance(node, ast.ImportFrom), relative
            assert node.level == 0
            assert node.module is not None
            assert node.module.startswith("wgsextract_cli.commands.call.deepvariant")
            assert all(alias.name == alias.asname for alias in node.names)


def _deepvariant_former_imports(text: bytes, relative: str) -> list[int]:
    import ast
    import importlib.util

    tree = ast.parse(text, filename=relative)
    former_package = "wgsextract_cli.commands.vcf"
    package = ".".join(Path(relative).parent.parts[1:])
    aliases = set()
    failures = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                try:
                    module = importlib.util.resolve_name(
                        "." * node.level + module, package
                    )
                except (ImportError, ValueError):
                    continue
            if module == former_package:
                if any(alias.name in _DEEPVARIANT_MODULES for alias in node.names):
                    failures.append(node.lineno)
            elif module == "wgsextract_cli.commands":
                aliases.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "vcf"
                )
            elif any(
                module == former_package + "." + name for name in _DEEPVARIANT_MODULES
            ):
                failures.append(node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == former_package:
                    aliases.add(alias.asname or alias.name)
                elif any(
                    alias.name == former_package + "." + name
                    for name in _DEEPVARIANT_MODULES
                ):
                    failures.append(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in _DEEPVARIANT_MODULES:
            if ast.unparse(node.value) in aliases:
                failures.append(node.lineno)
    return failures


def test_2836_deepvariant_consumers_use_task_modules() -> None:
    retired_references = tuple(
        reference.encode()
        for module in _DEEPVARIANT_MODULES
        for reference in (
            "wgsextract_cli.commands.vcf." + module,
            "wgsextract_cli/commands/vcf/" + module.replace(".", "/") + ".py",
        )
    )
    compatibility_paths = {
        *_DEEPVARIANT_FORMER_PATHS,
        "tests/test_task_parameter_pickle_compatibility.py",
    }
    for name in git_bytes("ls-files", "-z", cwd=ROOT).split(b"\0"):
        if not name:
            continue
        relative = os.fsdecode(name)
        path = ROOT / relative
        if (
            not path.is_file()
            or relative in compatibility_paths
            or path.suffix.lower() in _BINARY_SUFFIXES - {".lock"}
        ):
            continue
        text = path.read_bytes()
        if b"deepvariant" not in text:
            continue
        if path.suffix == ".py":
            assert not _deepvariant_former_imports(text, relative), relative
            if relative == "tests/test_command_renames.py":
                continue
        elif _is_allowed(relative) or b"\0" in text:
            continue
        assert all(reference not in text for reference in retired_references), relative


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "src/wgsextract_cli/commands/vcf/consumer.py",
            "from .deepvariant import run_deepvariant",
        ),
        (
            "src/wgsextract_cli/commands/vcf/consumer.py",
            "from . import deepvariant as caller",
        ),
        (
            "scripts/consumer.py",
            "from wgsextract_cli.commands.vcf import deepvariant_pipeline as models",
        ),
        (
            "tests/consumer.py",
            "import wgsextract_cli.commands.vcf.deepvariant_pipeline.resources as runtime",
        ),
        (
            "src/wgsextract_cli/commands/consumer.py",
            "from . import vcf as former\nformer.deepvariant_readiness.deepvariant_items",
        ),
        (
            "scripts/consumer.py",
            "import wgsextract_cli.commands.vcf as former\nformer.deepvariant.run_deepvariant",
        ),
    ],
)
def test_2836_deepvariant_import_guard_rejects_former_consumers(
    relative: str, text: str
) -> None:
    assert _deepvariant_former_imports(text.encode(), relative)


def test_2836_deepvariant_import_guard_accepts_task_and_format_helpers() -> None:
    text = b"from wgsextract_cli.commands.call import deepvariant\nfrom wgsextract_cli.commands.vcf import caller_ploidy"
    assert not _deepvariant_former_imports(text, "scripts/consumer.py")


_NEEDS_RECHECK_MODULES = ("needs", "recheck")
_NEEDS_RECHECK_FORMER_PATHS = tuple(
    "src/wgsextract_cli/commands/ref/" + name + ".py" for name in _NEEDS_RECHECK_MODULES
)


def test_2836_needs_recheck_former_modules_are_import_only() -> None:
    import ast

    expected = {
        "needs": [
            "command_config",
            "_with_config",
            "check_command",
            "_missing_tool",
            "parse_command",
            "parse_command_line",
            "run_needs",
        ],
        "recheck": ["run_recheck"],
    }
    for relative in _NEEDS_RECHECK_FORMER_PATHS:
        tree = ast.parse((ROOT / relative).read_bytes())
        assert isinstance(tree.body[0], ast.Expr)
        assert {
            alias.name
            for node in tree.body[1:]
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        } == set(expected[Path(relative).stem])
        for node in tree.body[1:]:
            assert isinstance(node, ast.ImportFrom), relative
            assert node.level == 0
            assert node.module is not None
            assert (
                node.module
                == {
                    "needs": "wgsextract_cli.commands.tools.needs",
                    "recheck": "wgsextract_cli.commands.data_resources.recheck",
                }[Path(relative).stem]
            )
            assert all(alias.name == alias.asname for alias in node.names)


def _needs_recheck_former_imports(text: bytes, relative: str) -> list[int]:
    import ast
    import importlib.util

    tree = ast.parse(text, filename=relative)
    former_package = "wgsextract_cli.commands.ref"
    package = ".".join(Path(relative).parent.parts[1:])
    aliases = set()
    failures = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                try:
                    module = importlib.util.resolve_name(
                        "." * node.level + module, package
                    )
                except (ImportError, ValueError):
                    continue
            if module == former_package:
                if any(alias.name in _NEEDS_RECHECK_MODULES for alias in node.names):
                    failures.append(node.lineno)
            elif module == "wgsextract_cli.commands":
                aliases.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "ref"
                )
            elif any(
                module == former_package + "." + name for name in _NEEDS_RECHECK_MODULES
            ):
                failures.append(node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == former_package:
                    aliases.add(alias.asname or alias.name)
                elif any(
                    alias.name == former_package + "." + name
                    for name in _NEEDS_RECHECK_MODULES
                ):
                    failures.append(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in _NEEDS_RECHECK_MODULES:
            if ast.unparse(node.value) in aliases:
                failures.append(node.lineno)
    if relative != "tests/test_command_renames.py":
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if any(
                    "wgsextract_cli.commands.ref." + name in node.value
                    for name in _NEEDS_RECHECK_MODULES
                ):
                    failures.append(node.lineno)
    return failures


def test_2836_needs_recheck_consumers_use_task_modules() -> None:
    retired_references = tuple(
        reference.encode()
        for module in _NEEDS_RECHECK_MODULES
        for reference in (
            "wgsextract_cli.commands.ref." + module,
            "wgsextract_cli/commands/ref/" + module.replace(".", "/") + ".py",
        )
    )
    compatibility_paths = {
        *_NEEDS_RECHECK_FORMER_PATHS,
        "tests/test_task_parameter_pickle_compatibility.py",
    }
    for name in git_bytes("ls-files", "-z", cwd=ROOT).split(b"\0"):
        if not name:
            continue
        relative = os.fsdecode(name)
        path = ROOT / relative
        if (
            not path.is_file()
            or relative in compatibility_paths
            or path.suffix.lower() in _BINARY_SUFFIXES - {".lock"}
        ):
            continue
        text = path.read_bytes()
        if b"needs" not in text and b"recheck" not in text:
            continue
        if path.suffix == ".py":
            assert not _needs_recheck_former_imports(text, relative), relative
            if relative == "tests/test_command_renames.py":
                continue
        elif _is_allowed(relative) or b"\0" in text:
            continue
        assert all(reference not in text for reference in retired_references), relative


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "src/wgsextract_cli/commands/ref/consumer.py",
            "from .needs import check_command",
        ),
        (
            "src/wgsextract_cli/commands/ref/consumer.py",
            "from . import needs as caller",
        ),
        (
            "scripts/consumer.py",
            "from wgsextract_cli.commands.ref import recheck as models",
        ),
        (
            "tests/consumer.py",
            "import wgsextract_cli.commands.ref.needs as runtime",
        ),
        (
            "src/wgsextract_cli/commands/consumer.py",
            "from . import ref as former\nformer.recheck.run_recheck",
        ),
        (
            "scripts/consumer.py",
            "import wgsextract_cli.commands.ref as former\nformer.needs.check_command",
        ),
    ],
)
def test_2836_needs_recheck_import_guard_rejects_former_consumers(
    relative: str, text: str
) -> None:
    assert _needs_recheck_former_imports(text.encode(), relative)


def test_2836_needs_recheck_import_guard_accepts_task_and_reference_helpers() -> None:
    text = b"from wgsextract_cli.commands.tools import needs\nfrom wgsextract_cli.commands.data_resources import recheck\nfrom wgsextract_cli.commands.ref import managed_resources"
    assert not _needs_recheck_former_imports(text, "scripts/consumer.py")


@pytest.mark.parametrize("module", ["needs", "recheck"])
def test_2836_needs_recheck_guard_rejects_dotted_monkeypatches(
    module: str,
) -> None:
    reference = "wgsextract_cli.commands.ref." + module + ".run_" + module
    assert _needs_recheck_former_imports(
        ("monkeypatch.setattr(" + repr(reference) + ", fake)").encode(),
        "tests/consumer.py",
    )


@pytest.mark.parametrize("module", ["needs", "recheck"])
def test_2836_needs_recheck_guard_rejects_former_source_paths(
    module: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    relative = "docs/consumer.md"
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_text("src/wgsextract_cli/commands/ref/" + module + ".py")
    monkeypatch.setattr(__name__ + ".ROOT", tmp_path)
    monkeypatch.setattr(
        __name__ + ".git_bytes", lambda *args, **kwargs: relative.encode() + b"\0"
    )
    with pytest.raises(AssertionError, match="docs/consumer.md"):
        test_2836_needs_recheck_consumers_use_task_modules()


_BCFTOOLS_MODULES = ("contig_calling", "call_cleanup")
_BCFTOOLS_FORMER_PATHS = (
    "src/wgsextract_cli/commands/vcf/contig_calling.py",
    "src/wgsextract_cli/commands/vcf/call_cleanup.py",
)


def test_2836_bcftools_former_modules_are_import_only() -> None:
    import ast

    for relative in _BCFTOOLS_FORMER_PATHS:
        tree = ast.parse((ROOT / relative).read_bytes())
        assert isinstance(tree.body[0], ast.Expr)
        for node in tree.body[1:]:
            assert isinstance(node, ast.ImportFrom), relative
            assert node.level == 0
            assert node.module is not None
            assert node.module in {
                "wgsextract_cli.commands.call.contig_calling",
                "wgsextract_cli.commands.call.call_cleanup",
            }
            assert all(alias.name == alias.asname for alias in node.names)


def _bcftools_former_imports(text: bytes, relative: str) -> list[int]:
    import ast
    import importlib.util

    tree = ast.parse(text, filename=relative)
    former_package = "wgsextract_cli.commands.vcf"
    package = ".".join(Path(relative).parent.parts[1:])
    aliases = set()
    failures = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                try:
                    module = importlib.util.resolve_name(
                        "." * node.level + module, package
                    )
                except (ImportError, ValueError):
                    continue
            if module == former_package:
                if any(alias.name in _BCFTOOLS_MODULES for alias in node.names):
                    failures.append(node.lineno)
            elif module == "wgsextract_cli.commands":
                aliases.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "vcf"
                )
            elif any(
                module == former_package + "." + name for name in _BCFTOOLS_MODULES
            ):
                failures.append(node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == former_package:
                    aliases.add(alias.asname or alias.name)
                elif any(
                    alias.name == former_package + "." + name
                    for name in _BCFTOOLS_MODULES
                ):
                    failures.append(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in _BCFTOOLS_MODULES:
            if ast.unparse(node.value) in aliases:
                failures.append(node.lineno)
    return failures


def test_2836_bcftools_consumers_use_task_modules() -> None:
    retired_references = tuple(
        reference.encode()
        for module in _BCFTOOLS_MODULES
        for reference in (
            "wgsextract_cli.commands.vcf." + module,
            "wgsextract_cli/commands/vcf/" + module.replace(".", "/") + ".py",
        )
    )
    compatibility_paths = {
        *_BCFTOOLS_FORMER_PATHS,
        "tests/test_task_parameter_pickle_compatibility.py",
    }
    for name in git_bytes("ls-files", "-z", cwd=ROOT).split(b"\0"):
        if not name:
            continue
        relative = os.fsdecode(name)
        path = ROOT / relative
        if (
            not path.is_file()
            or relative in compatibility_paths
            or path.suffix.lower() in _BINARY_SUFFIXES - {".lock"}
        ):
            continue
        text = path.read_bytes()
        if b"contig_calling" not in text and b"call_cleanup" not in text:
            continue
        if path.suffix == ".py":
            assert not _bcftools_former_imports(text, relative), relative
            if relative == "tests/test_command_renames.py":
                continue
        elif _is_allowed(relative) or b"\0" in text:
            continue
        assert all(reference not in text for reference in retired_references), relative


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "src/wgsextract_cli/commands/vcf/consumer.py",
            "from .contig_calling import call_small_variants",
        ),
        (
            "src/wgsextract_cli/commands/vcf/consumer.py",
            "from . import contig_calling as caller",
        ),
        (
            "scripts/consumer.py",
            "from wgsextract_cli.commands.vcf import call_cleanup as models",
        ),
        (
            "tests/consumer.py",
            "import wgsextract_cli.commands.vcf.contig_calling as runtime",
        ),
        (
            "src/wgsextract_cli/commands/consumer.py",
            "from . import vcf as former\nformer.call_cleanup.indel_cleanup_pipeline",
        ),
        (
            "scripts/consumer.py",
            "import wgsextract_cli.commands.vcf as former\nformer.contig_calling.call_small_variants",
        ),
    ],
)
def test_2836_bcftools_import_guard_rejects_former_consumers(
    relative: str, text: str
) -> None:
    assert _bcftools_former_imports(text.encode(), relative)


def test_2836_bcftools_import_guard_accepts_task_and_format_helpers() -> None:
    text = b"from wgsextract_cli.commands.call import contig_calling\nfrom wgsextract_cli.commands.vcf import caller_ploidy"
    assert not _bcftools_former_imports(text, "scripts/consumer.py")


def test_2836_reference_genome_former_definitions_are_import_only() -> None:
    import ast

    source = ROOT / "src/wgsextract_cli/commands/ref/library_commands.py"
    moved = {
        "_library",
        "_record_genome",
        "run_get",
        "run_remove",
        "_catalog_genome",
        "_delete_genome",
        "_install_from_mirrors",
        "cmd_get",
        "cmd_remove",
    }
    exports = set()
    for node in ast.parse(source.read_text(encoding="utf-8")).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            assert node.name not in moved
        elif isinstance(node, ast.ImportFrom) and node.module == "genomes":
            assert node.level == 1
            assert all(alias.name == alias.asname for alias in node.names)
            exports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Assign):
            assert not any(
                isinstance(target, ast.Name) and target.id in moved
                for target in node.targets
            )
    assert exports == moved


def test_2836_reference_genome_consumers_use_task_module() -> None:
    """Scan Python imports and non-Python lazy targets without retiring datasets."""
    import ast

    compatibility_paths = {
        "src/wgsextract_cli/commands/ref/library_commands.py",
        "tests/test_task_parameter_pickle_compatibility.py",
        "tests/test_command_renames.py",
    }
    former = "wgsextract_cli.commands.ref.library_commands"
    genome_names = {
        "_library",
        "_record_genome",
        "run_get",
        "run_remove",
        "_catalog_genome",
        "_delete_genome",
        "_install_from_mirrors",
        "cmd_get",
        "cmd_remove",
    }
    for name in git_bytes("ls-files", "-z", cwd=ROOT).split(b"\0"):
        if not name:
            continue
        relative = os.fsdecode(name)
        path = ROOT / relative
        if (
            relative in compatibility_paths
            or not path.is_file()
            or path.suffix.lower() in _BINARY_SUFFIXES - {".lock"}
        ):
            continue
        text = path.read_bytes()
        if b"library_commands" not in text or b"\0" in text:
            continue
        if path.suffix == ".py":
            tree = ast.parse(text, filename=relative)
            module_aliases = {"library_commands"}
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    module = node.module
                    if node.level:
                        # Resolve relative imports from the consumer's package.
                        package = relative.removeprefix("src/").split("/")[
                            : -node.level
                        ]
                        module = ".".join(package + ([module] if module else []))
                    if module == former:
                        assert not any(a.name in genome_names for a in node.names), path
                    elif module == "wgsextract_cli.commands.ref":
                        module_aliases.update(
                            a.asname or a.name
                            for a in node.names
                            if a.name == "library_commands"
                        )
                elif isinstance(node, ast.Import):
                    module_aliases.update(
                        a.asname for a in node.names if a.name == former and a.asname
                    )
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    if node.func.id == "command_handler" and node.args:
                        assert not (
                            isinstance(node.args[0], ast.Constant)
                            and node.args[0].value == former
                        ), path
                elif isinstance(node, ast.Attribute):
                    receiver = node.value
                    parts = []
                    while isinstance(receiver, ast.Attribute):
                        parts.append(receiver.attr)
                        receiver = receiver.value
                    if isinstance(receiver, ast.Name):
                        receiver_name = ".".join([receiver.id, *reversed(parts)])
                        assert not (
                            (receiver_name == former or receiver_name in module_aliases)
                            and node.attr in genome_names
                        ), path
        elif not _is_allowed(relative):
            assert not any(
                (former + "." + symbol).encode() in text
                or (former + ":" + symbol).encode() in text
                for symbol in genome_names
            ), path


@pytest.mark.parametrize(
    ("relative", "contents"),
    [
        (
            "src/consumer.py",
            "from wgsextract_cli.commands.ref.library_commands import run_get\n",
        ),
        ("tests/consumer.py", "library_commands.run_remove(params)\n"),
        (
            "src/consumer.py",
            "from wgsextract_cli.commands.ref import library_commands as old\n"
            "old.run_get(params)\n",
        ),
        (
            "src/wgsextract_cli/commands/ref/consumer.py",
            "from .library_commands import run_get\n",
        ),
        (
            "src/consumer.py",
            "import wgsextract_cli.commands.ref.library_commands as old\n"
            "old.run_remove(params)\n",
        ),
        (
            "src/wgsextract_cli/commands/ref/consumer.py",
            "from . import library_commands as old\nold.run_get(params)\n",
        ),
        (
            "src/consumer.py",
            "import wgsextract_cli.commands.ref.library_commands\n"
            "wgsextract_cli.commands.ref.library_commands.run_get(params)\n",
        ),
        ("paths.lock", "wgsextract_cli.commands.ref.library_commands:cmd_get\n"),
    ],
)
def test_2836_reference_genome_guard_rejects_former_consumers(
    relative: str, contents: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)
    monkeypatch.setattr(
        f"{__name__}.git_bytes", lambda *args, **kwargs: relative.encode() + b"\0"
    )
    with pytest.raises(AssertionError):
        test_2836_reference_genome_consumers_use_task_module()


@pytest.mark.parametrize(
    ("relative", "contents"),
    [
        ("scripts/unrelated.py", "not valid Python !!!\n"),
        (
            "src/consumer.py",
            "from wgsextract_cli.commands.ref import library_commands as datasets\n"
            "datasets.run_aadr(params)\n",
        ),
        (
            "src/consumer.py",
            "import wgsextract_cli.commands.ref.library_commands\n"
            "wgsextract_cli.commands.ref.library_commands.run_aadr(params)\n",
        ),
        (
            "src/wgsextract_cli/commands/ref/consumer.py",
            "from .library_commands import run_aadr\n",
        ),
        (
            "src/unrelated/consumer.py",
            "from .library_commands import run_get\n",
        ),
    ],
)
def test_2836_reference_genome_guard_allows_nonretired_consumers(
    relative: str, contents: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)
    monkeypatch.setattr(
        f"{__name__}.git_bytes", lambda *args, **kwargs: relative.encode() + b"\0"
    )

    test_2836_reference_genome_consumers_use_task_module()


def _test_genome_former_imports(text: bytes, relative: str) -> list[int]:
    import ast
    import importlib.util

    tree = ast.parse(text, filename=relative)
    former_package = "wgsextract_cli.commands.ref"
    package = ".".join(Path(relative).parent.parts[1:])
    aliases = set()
    failures = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                try:
                    module = importlib.util.resolve_name(
                        "." * node.level + module, package
                    )
                except (ImportError, ValueError):
                    continue
            if module == former_package:
                if any(alias.name == "mini_genome" for alias in node.names):
                    failures.append(node.lineno)
            elif module == "wgsextract_cli.commands":
                aliases.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "ref"
                )
            elif module == former_package + ".mini_genome":
                failures.append(node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == former_package:
                    aliases.add(alias.asname or alias.name)
                elif alias.name == former_package + ".mini_genome":
                    failures.append(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "mini_genome":
            if ast.unparse(node.value) in aliases:
                failures.append(node.lineno)
    return failures


def test_2836_test_genome_consumers_use_library_module() -> None:
    retired_references = (
        b"wgsextract_cli.commands.ref.mini_genome",
        b"wgsextract_cli/commands/ref/mini_genome.py",
    )
    for name in git_bytes("ls-files", "-z", cwd=ROOT).split(b"\0"):
        if not name:
            continue
        relative = os.fsdecode(name)
        path = ROOT / relative
        if not path.is_file() or path.suffix.lower() in _BINARY_SUFFIXES - {".lock"}:
            continue
        text = path.read_bytes()
        if b"mini_genome" not in text:
            continue
        if path.suffix == ".py":
            assert not _test_genome_former_imports(text, relative), relative
            if relative == "tests/test_command_renames.py":
                continue
        elif _is_allowed(relative) or b"\0" in text:
            continue
        assert all(reference not in text for reference in retired_references), relative


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "src/wgsextract_cli/commands/ref/consumer.py",
            "from .mini_genome import run_test_genome",
        ),
        (
            "src/wgsextract_cli/commands/ref/consumer.py",
            "from . import mini_genome as runner",
        ),
        (
            "scripts/consumer.py",
            "from wgsextract_cli.commands.ref import mini_genome as runner",
        ),
        (
            "tests/consumer.py",
            "import wgsextract_cli.commands.ref.mini_genome as runner",
        ),
        (
            "src/wgsextract_cli/commands/consumer.py",
            "from . import ref as former\nformer.mini_genome.run_test_genome",
        ),
        (
            "scripts/consumer.py",
            "import wgsextract_cli.commands.ref as former\nformer.mini_genome.run_test_genome",
        ),
    ],
)
def test_2836_test_genome_import_guard_rejects_former_consumers(
    relative: str, text: str
) -> None:
    assert _test_genome_former_imports(text.encode(), relative)


def test_2836_test_genome_import_guard_accepts_library_and_core_modules() -> None:
    text = b"from wgsextract_cli.commands.library import mini_genome\nfrom wgsextract_cli.core import mini_genome as dataset"
    assert not _test_genome_former_imports(text, "scripts/consumer.py")


def test_2836_test_genome_guard_rejects_dotted_monkeypatch_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = ROOT / "tests/test_genome_consumer.py"
    monkeypatch.setattr(
        path.__class__,
        "is_file",
        lambda self: True if self == path else False,
    )
    monkeypatch.setattr(
        path.__class__,
        "read_bytes",
        lambda self: (
            b'monkeypatch.setattr("wgsextract_cli.commands.ref.mini_genome.human_output", output)'
        ),
    )
    with pytest.raises(AssertionError, match="tests/test_genome_consumer.py"):
        with monkeypatch.context() as patch:
            patch.setattr(
                __name__ + ".git_bytes",
                lambda *args, **kwargs: b"tests/test_genome_consumer.py\0",
            )
            test_2836_test_genome_consumers_use_library_module()


def test_2836_bigwig_scores_former_module_is_import_only() -> None:
    import ast

    relative = "src/wgsextract_cli/commands/vcf/bigwig_scores.py"
    tree = ast.parse((ROOT / relative).read_bytes())
    assert isinstance(tree.body[0], ast.Expr)
    assert len(tree.body) == 5
    assert all(
        isinstance(node, ast.ImportFrom)
        and node.level == 0
        and node.module == "wgsextract_cli.commands.annotate.bigwig_scores"
        for node in tree.body[1:]
    )
    assert {
        (alias.name, alias.asname) for node in tree.body[1:] for alias in node.names
    } == {
        ("_WINDOW_SIZE", "_WINDOW_SIZE"),
        ("_ScoreWindow", "_ScoreWindow"),
        ("_score_rows", "_score_rows"),
        ("annotate_from_bigwig", "annotate_from_bigwig"),
    }


def _bigwig_scores_former_imports(text: bytes, relative: str) -> list[int]:
    import ast
    import importlib.util

    tree = ast.parse(text, filename=relative)
    former_package = "wgsextract_cli.commands.vcf"
    package = ".".join(Path(relative).parent.parts[1:])
    aliases = set()
    failures = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                try:
                    module = importlib.util.resolve_name(
                        "." * node.level + module, package
                    )
                except (ImportError, ValueError):
                    continue
            if module == former_package:
                if any(alias.name == "bigwig_scores" for alias in node.names):
                    failures.append(node.lineno)
            elif module == "wgsextract_cli.commands":
                aliases.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "vcf"
                )
            elif module == former_package + ".bigwig_scores":
                failures.append(node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == former_package:
                    aliases.add(alias.asname or alias.name)
                elif alias.name == former_package + ".bigwig_scores":
                    failures.append(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "bigwig_scores":
            if ast.unparse(node.value) in aliases:
                failures.append(node.lineno)
    return failures


def test_2836_bigwig_scores_consumers_use_annotation_module() -> None:
    compatibility_paths = {
        "src/wgsextract_cli/commands/vcf/bigwig_scores.py",
        "tests/test_task_parameter_pickle_compatibility.py",
    }
    retired_references = (
        b"wgsextract_cli.commands.vcf.bigwig_scores",
        b"wgsextract_cli/commands/vcf/bigwig_scores.py",
    )
    for name in git_bytes("ls-files", "-z", cwd=ROOT).split(b"\0"):
        if not name:
            continue
        relative = os.fsdecode(name)
        path = ROOT / relative
        if (
            not path.is_file()
            or relative in compatibility_paths
            or path.suffix.lower() in _BINARY_SUFFIXES - {".lock"}
        ):
            continue
        text = path.read_bytes()
        if b"bigwig_scores" not in text:
            continue
        if path.suffix == ".py":
            assert not _bigwig_scores_former_imports(text, relative), relative
            if relative == "tests/test_command_renames.py":
                continue
        elif _is_allowed(relative) or b"\0" in text:
            continue
        assert all(reference not in text for reference in retired_references), relative


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "src/wgsextract_cli/commands/vcf/consumer.py",
            "from .bigwig_scores import annotate_from_bigwig",
        ),
        (
            "src/wgsextract_cli/commands/vcf/consumer.py",
            "from . import bigwig_scores as runner",
        ),
        (
            "scripts/consumer.py",
            "from wgsextract_cli.commands.vcf import bigwig_scores as runner",
        ),
        (
            "tests/consumer.py",
            "import wgsextract_cli.commands.vcf.bigwig_scores as runner",
        ),
        (
            "src/wgsextract_cli/commands/consumer.py",
            "from . import vcf as former\nformer.bigwig_scores.annotate_from_bigwig",
        ),
        (
            "scripts/consumer.py",
            "import wgsextract_cli.commands.vcf as former\nformer.bigwig_scores.annotate_from_bigwig",
        ),
    ],
)
def test_2836_bigwig_scores_import_guard_rejects_former_consumers(
    relative: str, text: str
) -> None:
    assert _bigwig_scores_former_imports(text.encode(), relative)


def test_2836_bigwig_scores_import_guard_accepts_annotation_and_format_modules() -> (
    None
):
    text = b"from wgsextract_cli.commands.annotate import bigwig_scores\nfrom wgsextract_cli.commands.vcf import inputs as helpers"
    assert not _bigwig_scores_former_imports(text, "scripts/consumer.py")


def test_2836_bigwig_scores_guard_rejects_dotted_monkeypatch_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = ROOT / "tests/bigwig_scores_consumer.py"
    monkeypatch.setattr(
        path.__class__,
        "is_file",
        lambda self: True if self == path else False,
    )
    monkeypatch.setattr(
        path.__class__,
        "read_bytes",
        lambda self: (
            b'monkeypatch.setattr("wgsextract_cli.commands.vcf.bigwig_scores.run_command", command)'
        ),
    )
    with pytest.raises(AssertionError, match="tests/bigwig_scores_consumer.py"):
        with monkeypatch.context() as patch:
            patch.setattr(
                __name__ + ".git_bytes",
                lambda *args, **kwargs: b"tests/bigwig_scores_consumer.py\0",
            )
            test_2836_bigwig_scores_consumers_use_annotation_module()


def test_2836_library_commands_former_module_is_import_only() -> None:
    import ast

    tree = ast.parse(
        (ROOT / "src/wgsextract_cli/commands/ref/library_commands.py").read_bytes()
    )
    assert isinstance(tree.body[0], ast.Expr)
    imports = tree.body[1:]
    assert all(isinstance(node, ast.ImportFrom) for node in imports)
    assert all(alias.name == alias.asname for node in imports for alias in node.names)
    assert {(node.level, node.module) for node in imports} == {
        (0, "wgsextract_cli.commands.data_resources.datasets"),
        (1, "genomes"),
    }
    assert {
        alias.name for node in imports if node.level == 0 for alias in node.names
    } == {
        "_DataOp",
        "run_aadr",
        "run_somalier",
        "run_ancestry_reference",
        "run_yleaf_reference",
        "run_haplogrep_reference",
        "run_gnomad_sv",
        "_delete",
        "run_imputation",
        "run_ybrowse",
        "_record_ybrowse_snapshot",
        "run_gene_map",
        "_download_gene_maps",
        "_delete_gene_maps",
        "_run_downloader",
        "run_clinvar",
        "run_dbsnp",
        "run_revel",
        "run_phylop",
        "run_gnomad",
        "_delete_resource",
        "run_spliceai",
        "run_alphamissense",
        "run_pharmgkb",
        "run_cadd",
        "run_gerp",
        "run_bootstrap",
        "run_microarray_targets",
        "check_gnomad",
        "remove_library_dataset",
    }


def _library_commands_former_imports(text: bytes, relative: str) -> list[int]:
    import ast
    import importlib.util

    tree = ast.parse(text, filename=relative)
    former_package = "wgsextract_cli.commands.ref"
    package = ".".join(Path(relative).parent.parts[1:])
    aliases = set()
    failures = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                try:
                    module = importlib.util.resolve_name(
                        "." * node.level + module, package
                    )
                except (ImportError, ValueError):
                    continue
            if module == former_package:
                if any(alias.name == "library_commands" for alias in node.names):
                    failures.append(node.lineno)
            elif module == "wgsextract_cli.commands":
                aliases.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "ref"
                )
            elif module == former_package + ".library_commands":
                failures.append(node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == former_package:
                    aliases.add(alias.asname or alias.name)
                elif alias.name == former_package + ".library_commands":
                    failures.append(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "library_commands":
            if ast.unparse(node.value) in aliases:
                failures.append(node.lineno)
    return failures


def test_2836_library_commands_consumers_use_data_module() -> None:
    compatibility_paths = {
        "docs/internal-command-modules.md",
        "src/wgsextract_cli/commands/ref/library_commands.py",
        "tests/test_task_parameter_pickle_compatibility.py",
    }
    retired_references = (
        b"wgsextract_cli.commands.ref.library_commands",
        b"wgsextract_cli/commands/ref/library_commands.py",
    )
    for name in git_bytes("ls-files", "-z", cwd=ROOT).split(b"\0"):
        if not name:
            continue
        relative = os.fsdecode(name)
        path = ROOT / relative
        if (
            not path.is_file()
            or relative in compatibility_paths
            or path.suffix.lower() in _BINARY_SUFFIXES - {".lock"}
        ):
            continue
        text = path.read_bytes()
        if b"library_commands" not in text:
            continue
        if path.suffix == ".py":
            assert not _library_commands_former_imports(text, relative), relative
            if relative in {
                "tests/test_command_renames.py",
                "tests/test_import_layers.py",
            }:
                continue
        elif _is_allowed(relative) or b"\0" in text:
            continue
        assert all(reference not in text for reference in retired_references), relative


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "src/wgsextract_cli/commands/ref/consumer.py",
            "from .library_commands import run_aadr",
        ),
        (
            "src/wgsextract_cli/commands/ref/consumer.py",
            "from . import library_commands as runner",
        ),
        (
            "scripts/consumer.py",
            "from wgsextract_cli.commands.ref import library_commands as runner",
        ),
        (
            "tests/consumer.py",
            "import wgsextract_cli.commands.ref.library_commands as runner",
        ),
        (
            "src/wgsextract_cli/commands/consumer.py",
            "from . import ref as former\nformer.library_commands.run_aadr",
        ),
        (
            "scripts/consumer.py",
            "import wgsextract_cli.commands.ref as former\nformer.library_commands.run_aadr",
        ),
    ],
)
def test_2836_library_commands_import_guard_rejects_former_consumers(
    relative: str, text: str
) -> None:
    assert _library_commands_former_imports(text.encode(), relative)


def test_2836_library_commands_import_guard_accepts_data_and_reference_modules() -> (
    None
):
    text = b"from wgsextract_cli.commands.data_resources import datasets\nfrom wgsextract_cli.commands.ref import genomes as helpers"
    assert not _library_commands_former_imports(text, "scripts/consumer.py")


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "tests/library_commands_consumer.py",
            b'monkeypatch.setattr("wgsextract_cli.commands.ref.library_commands.download_gnomad", downloader)',
        ),
        (
            "paths.lock",
            b"wgsextract_cli.commands.ref.library_commands:run_aadr",
        ),
        (
            "paths.lock",
            b"src/wgsextract_cli/commands/ref/library_commands.py",
        ),
    ],
)
def test_2836_library_commands_guard_rejects_former_text_references(
    monkeypatch: pytest.MonkeyPatch, relative: str, text: bytes
) -> None:
    path = ROOT / relative
    monkeypatch.setattr(
        path.__class__,
        "is_file",
        lambda self: True if self == path else False,
    )
    monkeypatch.setattr(
        path.__class__,
        "read_bytes",
        lambda self: text,
    )
    with pytest.raises(AssertionError, match=re.escape(relative)):
        with monkeypatch.context() as patch:
            patch.setattr(
                __name__ + ".git_bytes",
                lambda *args, **kwargs: relative.encode() + b"\0",
            )
            test_2836_library_commands_consumers_use_data_module()


def test_2836_status_former_module_is_import_only() -> None:
    import ast

    tree = ast.parse((ROOT / "src/wgsextract_cli/commands/ref/status.py").read_bytes())
    assert isinstance(tree.body[0], ast.Expr)
    imports = tree.body[1:]
    assert all(isinstance(node, ast.ImportFrom) for node in imports)
    assert all(node.level == 0 for node in imports)
    assert all(alias.name == alias.asname for node in imports for alias in node.names)
    exports = {}
    for node in imports:
        exports.setdefault(node.module, set()).update(
            alias.name for alias in node.names
        )
    assert exports == {
        "wgsextract_cli.commands.ref.library_status": {
            "_mitoleaf_status",
            "_annotation_label",
            "build_ref_status",
            "_genome_status",
            "_ancestry_status",
            "_acmg_status",
            "_index_build_active",
            "_bootstrap_status",
            "_pharmcat_status",
            "_ploidy_status",
            "_ybrowse_status",
            "resolve_status_library",
            "ANNOTATION_DATA",
            "_haplogrep_status",
            "_build_ref_status",
            "_vep_cache_status",
            "_mappability_map_status",
            "_json_bool",
            "_cached_files",
            "_yleaf_status",
            "ref_status_values",
            "_annotation_status",
            "_local_index_file",
            "_chromosome_span",
            "print_ref_status",
            "_status_label",
            "_gnomad_release_status",
            "_annotation_build_status",
            "_path_status",
        },
        "wgsextract_cli.commands.ref.status_runner": {
            "_cli_status",
            "run_status",
            "cmd_ref_status",
        },
        "wgsextract_cli.commands.data_resources.status": {"build_data_status"},
    }


def _status_former_imports(text: bytes, relative: str) -> list[int]:
    import ast
    import importlib.util

    tree = ast.parse(text, filename=relative)
    former_package = "wgsextract_cli.commands.ref"
    package = ".".join(Path(relative).parent.parts[1:])
    aliases = set()
    failures = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                try:
                    module = importlib.util.resolve_name(
                        "." * node.level + module, package
                    )
                except (ImportError, ValueError):
                    continue
            if module == former_package:
                if any(alias.name == "status" for alias in node.names):
                    failures.append(node.lineno)
            elif module == "wgsextract_cli.commands":
                aliases.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "ref"
                )
            elif module == former_package + ".status":
                failures.append(node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == former_package:
                    aliases.add(alias.asname or alias.name)
                elif alias.name == former_package + ".status":
                    failures.append(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "status":
            if ast.unparse(node.value) in aliases:
                failures.append(node.lineno)
    return failures


def test_2836_status_consumers_use_task_modules() -> None:
    compatibility_paths = {
        "docs/internal-command-modules.md",
        "src/wgsextract_cli/commands/ref/status.py",
        "tests/test_task_parameter_pickle_compatibility.py",
    }
    retired_references = (
        b"wgsextract_cli.commands.ref.status",
        b"wgsextract_cli/commands/ref/status.py",
    )
    for name in git_bytes("ls-files", "-z", cwd=ROOT).split(b"\0"):
        if not name:
            continue
        relative = os.fsdecode(name)
        path = ROOT / relative
        if (
            not path.is_file()
            or relative in compatibility_paths
            or path.suffix.lower() in _BINARY_SUFFIXES - {".lock"}
        ):
            continue
        text = path.read_bytes()
        if b"status" not in text:
            continue
        if path.suffix == ".py":
            assert not _status_former_imports(text, relative), relative
            if relative in {
                "tests/test_command_renames.py",
                "tests/test_import_layers.py",
            }:
                continue
        elif _is_allowed(relative) or b"\0" in text:
            continue
        assert all(
            re.search(re.escape(reference) + rb"(?![A-Za-z0-9_])", text) is None
            for reference in retired_references
        ), relative


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "src/wgsextract_cli/commands/ref/consumer.py",
            "from .status import build_data_status",
        ),
        (
            "src/wgsextract_cli/commands/ref/consumer.py",
            "from . import status as runner",
        ),
        (
            "scripts/consumer.py",
            "from wgsextract_cli.commands.ref import status as runner",
        ),
        (
            "tests/consumer.py",
            "import wgsextract_cli.commands.ref.status as runner",
        ),
        (
            "src/wgsextract_cli/commands/consumer.py",
            "from . import ref as former\nformer.status.build_data_status",
        ),
        (
            "scripts/consumer.py",
            "import wgsextract_cli.commands.ref as former\nformer.status.build_data_status",
        ),
    ],
)
def test_2836_status_import_guard_rejects_former_consumers(
    relative: str, text: str
) -> None:
    assert _status_former_imports(text.encode(), relative)


def test_2836_status_import_guard_accepts_task_and_shared_modules() -> None:
    text = b"from wgsextract_cli.commands.data_resources import status\nfrom wgsextract_cli.commands.ref import library_status as helpers\nfrom wgsextract_cli.commands.ref.status_runner import run_status"
    assert not _status_former_imports(text, "scripts/consumer.py")


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "tests/status_consumer.py",
            b'monkeypatch.setattr("wgsextract_cli.commands.ref.status._vep_cache_status", downloader)',
        ),
        (
            "paths.lock",
            b"wgsextract_cli.commands.ref.status:build_data_status",
        ),
        (
            "paths.lock",
            b"src/wgsextract_cli/commands/ref/status.py",
        ),
    ],
)
def test_2836_status_guard_rejects_former_text_references(
    monkeypatch: pytest.MonkeyPatch, relative: str, text: bytes
) -> None:
    path = ROOT / relative
    monkeypatch.setattr(
        path.__class__,
        "is_file",
        lambda self: True if self == path else False,
    )
    monkeypatch.setattr(
        path.__class__,
        "read_bytes",
        lambda self: text,
    )
    with pytest.raises(AssertionError, match=re.escape(relative)):
        with monkeypatch.context() as patch:
            patch.setattr(
                __name__ + ".git_bytes",
                lambda *args, **kwargs: relative.encode() + b"\0",
            )
            test_2836_status_consumers_use_task_modules()


def test_2836_resource_ref_check_former_module_is_import_only() -> None:
    import ast

    tree = ast.parse(
        (ROOT / "src/wgsextract_cli/commands/vcf/resource_ref_check.py").read_bytes()
    )
    assert isinstance(tree.body[0], ast.Expr)
    assert isinstance(tree.body[0].value, ast.Constant)
    assert isinstance(tree.body[0].value.value, str)
    imports = tree.body[1:]
    assert all(isinstance(node, ast.ImportFrom) for node in imports)
    assert all(node.level == 0 for node in imports)
    assert all(alias.name == alias.asname for node in imports for alias in node.names)
    assert {node.module for node in imports} == {
        "wgsextract_cli.commands.annotate.resource_ref_check"
    }
    assert {alias.name for node in imports for alias in node.names} == {
        "_BUILD_SAMPLE_BLOCKS",
        "record_count",
        "check_table_build",
        "_filename_major_build",
        "check_contig_lengths",
        "_WRONG_BUILD_MIN_RECORDS",
        "check_bigwig_build_concordance",
        "_combine_compatible_builds",
        "_resolve_vcf_header_build",
        "check_annotation_build_concordance",
        "_builds_verified_match",
        "_probe_indexed_out_of_bounds",
        "_spread_lines",
        "_TBI_MAX_COORD",
        "_sample_table_lines",
        "_builds_conflict",
        "_FASTA_SUFFIX_RE",
        "_table_build",
        "_GNOMAD_V4_RE",
        "_vcf_header_metadata_build",
        "_warn_build_unverified",
        "_is_bgzf_file",
        "_known_primary_lengths",
        "_BGZF_HEADER",
        "_GNOMAD_V2_RE",
        "_exact_assembly_build",
        "_check_table_coordinate_bounds",
        "_CSI_MAX_COORD",
        "_collapse_build_set",
        "_BUILD_SAMPLE_ROWS",
        "warn_skipped_contigs",
        "_PRIMARY_CONTIG_ORDER",
        "_primary_build_from_lengths",
        "_BARE_T2T_RE",
        "_extract_major_builds",
        "_BUILD_COLUMN_NAMES",
        "reference_lengths",
        "ref_mismatch_warning",
        "_refuse_wrong_build",
        "_MAJOR_BUILD_PATTERNS",
    }


def _resource_ref_check_former_imports(text: bytes, relative: str) -> list[int]:
    import ast
    import importlib.util

    tree = ast.parse(text, filename=relative)
    former_package = "wgsextract_cli.commands.vcf"
    package = ".".join(Path(relative).parent.parts[1:])
    aliases = set()
    failures = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                try:
                    module = importlib.util.resolve_name(
                        "." * node.level + module, package
                    )
                except (ImportError, ValueError):
                    continue
            if module == former_package:
                if any(alias.name == "resource_ref_check" for alias in node.names):
                    failures.append(node.lineno)
            elif module == "wgsextract_cli.commands":
                aliases.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "vcf"
                )
            elif module == former_package + ".resource_ref_check":
                failures.append(node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == former_package:
                    aliases.add(alias.asname or alias.name)
                elif alias.name == former_package + ".resource_ref_check":
                    failures.append(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "resource_ref_check":
            if ast.unparse(node.value) in aliases:
                failures.append(node.lineno)
    return failures


def test_2836_resource_ref_check_consumers_use_task_modules() -> None:
    compatibility_paths = {
        "docs/internal-command-modules.md",
        "src/wgsextract_cli/commands/vcf/resource_ref_check.py",
        "tests/test_task_parameter_pickle_compatibility.py",
    }
    retired_references = (
        b"wgsextract_cli.commands.vcf.resource_ref_check",
        b"commands/vcf/resource_ref_check.py",
    )
    for name in git_bytes("ls-files", "-z", cwd=ROOT).split(b"\0"):
        if not name:
            continue
        relative = os.fsdecode(name)
        path = ROOT / relative
        if (
            not path.is_file()
            or relative in compatibility_paths
            or path.suffix.lower() in _BINARY_SUFFIXES - {".lock"}
        ):
            continue
        text = path.read_bytes()
        if b"resource_ref_check" not in text:
            continue
        if path.suffix == ".py":
            assert not _resource_ref_check_former_imports(text, relative), relative
            if relative in {
                "tests/test_command_renames.py",
                "tests/test_import_layers.py",
            }:
                continue
        elif b"\0" in text:
            continue
        assert all(
            re.search(re.escape(reference) + rb"(?![A-Za-z0-9_])", text) is None
            for reference in retired_references
        ), relative


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "src/wgsextract_cli/commands/vcf/consumer.py",
            "from .resource_ref_check import check_annotation_build_concordance",
        ),
        (
            "src/wgsextract_cli/commands/vcf/consumer.py",
            "from . import resource_ref_check as runner",
        ),
        (
            "scripts/consumer.py",
            "from wgsextract_cli.commands.vcf import resource_ref_check as runner",
        ),
        (
            "tests/consumer.py",
            "import wgsextract_cli.commands.vcf.resource_ref_check as runner",
        ),
        (
            "src/wgsextract_cli/commands/consumer.py",
            "from . import vcf as former\nformer.resource_ref_check.check_annotation_build_concordance",
        ),
        (
            "scripts/consumer.py",
            "import wgsextract_cli.commands.vcf as former\nformer.resource_ref_check.check_annotation_build_concordance",
        ),
    ],
)
def test_2836_resource_ref_check_import_guard_rejects_former_consumers(
    relative: str, text: str
) -> None:
    assert _resource_ref_check_former_imports(text.encode(), relative)


def test_2836_resource_ref_check_import_guard_accepts_task_and_shared_modules() -> None:
    text = b"from wgsextract_cli.commands.annotate import resource_ref_check\nfrom wgsextract_cli.commands.vcf import inputs as helpers"
    assert not _resource_ref_check_former_imports(text, "scripts/consumer.py")


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "tests/resource_ref_check_consumer.py",
            b'monkeypatch.setattr("wgsextract_cli.commands.vcf.resource_ref_check.popen", downloader)',
        ),
        (
            "paths.lock",
            b"wgsextract_cli.commands.vcf.resource_ref_check:check_annotation_build_concordance",
        ),
        (
            "paths.lock",
            b"src/wgsextract_cli/commands/vcf/resource_ref_check.py",
        ),
        (
            "docs/improvement-audit-2026-12.md",
            b"commands/vcf/resource_ref_check.py:110",
        ),
    ],
)
def test_2836_resource_ref_check_guard_rejects_former_text_references(
    monkeypatch: pytest.MonkeyPatch, relative: str, text: bytes
) -> None:
    path = ROOT / relative
    monkeypatch.setattr(
        path.__class__,
        "is_file",
        lambda self: True if self == path else False,
    )
    monkeypatch.setattr(
        path.__class__,
        "read_bytes",
        lambda self: text,
    )
    with pytest.raises(AssertionError, match=re.escape(relative)):
        with monkeypatch.context() as patch:
            patch.setattr(
                __name__ + ".git_bytes",
                lambda *args, **kwargs: relative.encode() + b"\0",
            )
            test_2836_resource_ref_check_consumers_use_task_modules()


def test_2836_annotation_helpers_former_module_is_import_only() -> None:
    import ast

    tree = ast.parse(
        (ROOT / "src/wgsextract_cli/commands/vcf/annotation_helpers.py").read_bytes()
    )
    assert isinstance(tree.body[0], ast.Expr)
    assert isinstance(tree.body[0].value, ast.Constant)
    assert isinstance(tree.body[0].value.value, str)
    imports = tree.body[1:]
    assert all(isinstance(node, ast.ImportFrom) for node in imports)
    assert all(node.level == 0 for node in imports)
    assert all(alias.name == alias.asname for node in imports for alias in node.names)
    assert {node.module for node in imports} == {
        "wgsextract_cli.commands.annotate.annotation_helpers"
    }
    assert {alias.name for node in imports for alias in node.names} == {
        "prepare_tabix_annotation",
        "annotation_context",
        "_with_original_ad",
        "record_annotated",
        "_prepare_plain_annotation",
        "run_filter",
        "annotate_vcf",
        "resource",
        "_move_into_place",
        "require_annotation_file",
        "_staged_output",
        "run_min_score_filter",
        "_split_and_count_non_snvs",
        "_index_tabix_annotation",
        "annotation_chromosomes",
        "_contigs_by_size",
        "_run_annotate",
        "_GVCF_REF_ALTS",
        "_is_unnormalized_non_snv",
        "_clear_annotations",
    }


def test_2836_matching_former_module_is_import_only() -> None:
    import ast

    tree = ast.parse(
        (ROOT / "src/wgsextract_cli/commands/vcf/matching.py").read_bytes()
    )
    assert isinstance(tree.body[0], ast.Expr)
    assert isinstance(tree.body[0].value, ast.Constant)
    assert isinstance(tree.body[0].value.value, str)
    imports = tree.body[1:]
    assert all(isinstance(node, ast.ImportFrom) for node in imports)
    assert all(node.level == 0 for node in imports)
    assert all(alias.name == alias.asname for node in imports for alias in node.names)
    assert {node.module for node in imports} == {
        "wgsextract_cli.commands.annotate.matching"
    }
    assert {alias.name for node in imports for alias in node.names} == {
        "normalized_inputs",
        "_CLINICAL_TAGS",
        "_normalized_query_file_identity",
        "mark_query_normalized",
        "_bcftools_at_least",
        "_NORMALIZED_QUERY_CACHE_LIMIT",
        "_compose",
        "_sort_command",
        "_write_vcf",
        "_normalized_query_marker",
        "_combined",
        "_REF_BLOCK_ALTS",
        "_stream_resource",
        "_normalize_query",
        "_normalize_resource",
        "is_query_normalized",
        "normalized_clinvar_resource",
        "_NORMALIZED_QUERY_SCHEMA",
        "_reuse_normalized_query",
    }


def test_2836_matching_tables_former_module_is_import_only() -> None:
    import ast

    tree = ast.parse(
        (ROOT / "src/wgsextract_cli/commands/vcf/matching_tables.py").read_bytes()
    )
    assert isinstance(tree.body[0], ast.Expr)
    assert isinstance(tree.body[0].value, ast.Constant)
    assert isinstance(tree.body[0].value.value, str)
    imports = tree.body[1:]
    assert all(isinstance(node, ast.ImportFrom) for node in imports)
    assert all(node.level == 0 for node in imports)
    assert all(alias.name == alias.asname for node in imports for alias in node.names)
    assert {node.module for node in imports} == {
        "wgsextract_cli.commands.annotate.matching_tables"
    }
    assert {alias.name for node in imports for alias in node.names} == {
        "write_table",
        "select_snv_rows",
    }


def test_2836_resource_cache_former_module_is_import_only() -> None:
    import ast

    tree = ast.parse(
        (ROOT / "src/wgsextract_cli/commands/vcf/resource_cache.py").read_bytes()
    )
    assert isinstance(tree.body[0], ast.Expr)
    assert isinstance(tree.body[0].value, ast.Constant)
    assert isinstance(tree.body[0].value.value, str)
    imports = tree.body[1:]
    assert all(isinstance(node, ast.ImportFrom) for node in imports)
    assert all(node.level == 0 for node in imports)
    assert all(alias.name == alias.asname for node in imports for alias in node.names)
    assert {node.module for node in imports} == {
        "wgsextract_cli.commands.annotate.resource_cache"
    }
    assert {alias.name for node in imports for alias in node.names} == {
        "normalized_resource"
    }


_ANNOTATION_MATCHING_MODULES = {
    "annotation_helpers",
    "matching",
    "matching_tables",
    "resource_cache",
}


def _annotation_matching_former_imports(text: bytes, relative: str) -> list[int]:
    import ast
    import importlib.util

    tree = ast.parse(text, filename=relative)
    former_package = "wgsextract_cli.commands.vcf"
    package = ".".join(Path(relative).parent.parts[1:])
    aliases = set()
    failures = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                try:
                    module = importlib.util.resolve_name(
                        "." * node.level + module, package
                    )
                except (ImportError, ValueError):
                    continue
            if module == former_package:
                if any(
                    alias.name in _ANNOTATION_MATCHING_MODULES for alias in node.names
                ):
                    failures.append(node.lineno)
            elif module == "wgsextract_cli.commands":
                aliases.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "vcf"
                )
            elif (
                module.removeprefix(former_package + ".")
                in _ANNOTATION_MATCHING_MODULES
            ):
                failures.append(node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == former_package:
                    aliases.add(alias.asname or alias.name)
                elif (
                    alias.name.removeprefix(former_package + ".")
                    in _ANNOTATION_MATCHING_MODULES
                ):
                    failures.append(node.lineno)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr in _ANNOTATION_MATCHING_MODULES
        ):
            if ast.unparse(node.value) in aliases:
                failures.append(node.lineno)
    return failures


def test_2836_annotation_matching_consumers_use_task_modules() -> None:
    compatibility_paths = {
        "src/wgsextract_cli/commands/vcf/annotation_helpers.py",
        "src/wgsextract_cli/commands/vcf/matching.py",
        "src/wgsextract_cli/commands/vcf/matching_tables.py",
        "src/wgsextract_cli/commands/vcf/resource_cache.py",
        "tests/test_task_parameter_pickle_compatibility.py",
    }
    retired_references = (
        b"wgsextract_cli.commands.vcf.annotation_helpers",
        b"wgsextract_cli.commands.vcf.matching",
        b"wgsextract_cli.commands.vcf.matching_tables",
        b"wgsextract_cli.commands.vcf.resource_cache",
        b"commands/vcf/annotation_helpers.py",
        b"commands/vcf/matching.py",
        b"commands/vcf/matching_tables.py",
        b"commands/vcf/resource_cache.py",
    )
    for name in git_bytes("ls-files", "-z", cwd=ROOT).split(b"\0"):
        if not name:
            continue
        relative = os.fsdecode(name)
        path = ROOT / relative
        if (
            not path.is_file()
            or relative in compatibility_paths
            or path.suffix.lower() in _BINARY_SUFFIXES - {".lock"}
        ):
            continue
        text = path.read_bytes()
        if not any(name.encode() in text for name in _ANNOTATION_MATCHING_MODULES):
            continue
        if path.suffix == ".py":
            assert not _annotation_matching_former_imports(text, relative), relative
            if relative in {
                "tests/test_command_renames.py",
                "tests/test_import_layers.py",
            }:
                continue
        elif b"\0" in text:
            continue
        if relative == "docs/improvement-audit-2026-12.md":
            # Only these original, base-qualified evidence citations are historical.
            for citation in (
                b"`75aa5c97b:commands/vcf/annotation_helpers.py:367-386`",
                b"`75aa5c97b:commands/vcf/annotation_helpers.py:387-395`",
                b"`75aa5c97b:commands/vcf/matching.py:734-737`",
                b"`75aa5c97b:commands/vcf/matching.py:219-239`",
                b"`75aa5c97b:commands/vcf/matching.py:169-186`",
            ):
                text = text.replace(citation, b"")
        assert all(
            re.search(re.escape(reference) + rb"(?![A-Za-z0-9_])", text) is None
            for reference in retired_references
        ), relative


@pytest.mark.parametrize("module", sorted(_ANNOTATION_MATCHING_MODULES))
@pytest.mark.parametrize(
    ("relative", "text"),
    [
        ("src/wgsextract_cli/commands/vcf/consumer.py", "from .MODULE import function"),
        (
            "src/wgsextract_cli/commands/vcf/consumer.py",
            "from . import MODULE as runner",
        ),
        (
            "scripts/consumer.py",
            "from wgsextract_cli.commands.vcf import MODULE as runner",
        ),
        ("tests/consumer.py", "import wgsextract_cli.commands.vcf.MODULE as runner"),
        (
            "src/wgsextract_cli/commands/consumer.py",
            "from . import vcf as former\nformer.MODULE.function",
        ),
        (
            "scripts/consumer.py",
            "import wgsextract_cli.commands.vcf as former\nformer.MODULE.function",
        ),
    ],
)
def test_2836_annotation_matching_import_guard_rejects_former_consumers(
    module: str, relative: str, text: str
) -> None:
    assert _annotation_matching_former_imports(
        text.replace("MODULE", module).encode(), relative
    )


def test_2836_annotation_matching_import_guard_accepts_task_and_format_modules() -> (
    None
):
    text = b"from wgsextract_cli.commands.annotate import annotation_helpers, matching, matching_tables, resource_cache\nfrom wgsextract_cli.commands.vcf import inputs"
    assert not _annotation_matching_former_imports(text, "scripts/consumer.py")


@pytest.mark.parametrize("module", sorted(_ANNOTATION_MATCHING_MODULES))
@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "tests/annotation_consumer.py",
            b'monkeypatch.setattr("wgsextract_cli.commands.vcf.MODULE.run_command", runner)',
        ),
        ("paths.lock", b"wgsextract_cli.commands.vcf.MODULE:function"),
        ("paths.lock", b"src/wgsextract_cli/commands/vcf/MODULE.py"),
        ("docs/improvement-audit-2026-12.md", b"commands/vcf/MODULE.py:110"),
    ],
)
def test_2836_annotation_matching_guard_rejects_former_text_references(
    monkeypatch: pytest.MonkeyPatch, module: str, relative: str, text: bytes
) -> None:
    path = ROOT / relative
    monkeypatch.setattr(path.__class__, "is_file", lambda self: self == path)
    monkeypatch.setattr(
        path.__class__,
        "read_bytes",
        lambda self: text.replace(b"MODULE", module.encode()),
    )
    with pytest.raises(AssertionError, match=re.escape(relative)):
        with monkeypatch.context() as patch:
            patch.setattr(
                __name__ + ".git_bytes",
                lambda *args, **kwargs: relative.encode() + b"\0",
            )
            test_2836_annotation_matching_consumers_use_task_modules()


@pytest.mark.parametrize(
    "text",
    [
        b"wgsextract_cli.commands.annotate.annotation_helpers:annotate_vcf",
        b"src/wgsextract_cli/commands/annotate/matching.py",
        b"wgsextract_cli.commands.annotate.matching_tables:write_table",
        b"src/wgsextract_cli/commands/annotate/resource_cache.py",
        b"`75aa5c97b:commands/vcf/matching.py:169-186`",
    ],
)
def test_2836_annotation_matching_guard_accepts_current_and_historical_references(
    monkeypatch: pytest.MonkeyPatch, text: bytes
) -> None:
    relative = "docs/improvement-audit-2026-12.md"
    path = ROOT / relative
    monkeypatch.setattr(path.__class__, "is_file", lambda self: self == path)
    monkeypatch.setattr(path.__class__, "read_bytes", lambda self: text)
    with monkeypatch.context() as patch:
        patch.setattr(
            __name__ + ".git_bytes", lambda *args, **kwargs: relative.encode() + b"\0"
        )
        test_2836_annotation_matching_consumers_use_task_modules()


def test_2836_fake_data_cmd_former_module_is_import_only() -> None:
    import ast

    tree = ast.parse(
        (ROOT / "src/wgsextract_cli/commands/qc/fake_data_cmd.py").read_bytes()
    )
    assert isinstance(tree.body[0], ast.Expr)
    assert isinstance(tree.body[0].value, ast.Constant)
    assert isinstance(tree.body[0].value.value, str)
    imports = tree.body[1:]
    assert all(isinstance(node, ast.ImportFrom) for node in imports)
    assert all(node.level == 0 for node in imports)
    assert all(alias.name == alias.asname for node in imports for alias in node.names)
    assert {node.module for node in imports} == {
        "wgsextract_cli.commands.dev.fake_data_cmd"
    }
    assert {alias.name for node in imports for alias in node.names} == {
        "run_fake_data",
        "cmd_fake_data",
    }


def test_2836_fake_data_former_module_is_import_only() -> None:
    import ast

    tree = ast.parse(
        (ROOT / "src/wgsextract_cli/commands/qc/fake_data.py").read_bytes()
    )
    assert isinstance(tree.body[0], ast.Expr)
    assert isinstance(tree.body[0].value, ast.Constant)
    assert isinstance(tree.body[0].value.value, str)
    imports = tree.body[1:]
    assert all(isinstance(node, ast.ImportFrom) for node in imports)
    assert all(node.level == 0 for node in imports)
    assert all(alias.name == alias.asname for node in imports for alias in node.names)
    assert {node.module for node in imports} == {
        "wgsextract_cli.commands.dev.fake_data"
    }
    assert {alias.name for node in imports for alias in node.names} == {
        "fake_contig_name",
        "_apply_legacy_variants",
        "_random_calls",
        "generate_fake_genomics_data",
    }


def test_2836_bam_writer_former_module_is_import_only() -> None:
    import ast

    tree = ast.parse(
        (ROOT / "src/wgsextract_cli/commands/qc/bam_writer.py").read_bytes()
    )
    assert isinstance(tree.body[0], ast.Expr)
    assert isinstance(tree.body[0].value, ast.Constant)
    assert isinstance(tree.body[0].value.value, str)
    imports = tree.body[1:]
    assert all(isinstance(node, ast.ImportFrom) for node in imports)
    assert all(node.level == 0 for node in imports)
    assert all(alias.name == alias.asname for node in imports for alias in node.names)
    assert {node.module for node in imports} == {
        "wgsextract_cli.commands.dev.bam_writer"
    }
    assert {alias.name for node in imports for alias in node.names} == {
        "_reference_backed_sequence_provider",
        "_samtools_view_bam_writer_cmd",
        "_write_sam_header",
        "_fast_sam_record",
        "_first_fast_bam_variant_pos",
        "fast_bam_snps",
        "_fast_bam_alt_base",
        "_apply_fast_bam_variants",
        "_stream_fast_bam_sam",
        "_create_fast_fake_bam",
        "_write_fake_reference",
        "SamWriter",
        "SequenceProvider",
        "_FAST_BAM_VARIANT_SPACING",
    }


_SYNTHETIC_DATA_LOOKUPS = {
    "fake_data_cmd",
    "fake_data",
    "bam_writer",
    "cmd_fake_data",
    "run_fake_data",
    "generate_fake_genomics_data",
}


def _synthetic_data_former_imports(text: bytes, relative: str) -> list[int]:
    import ast
    import importlib.util

    tree = ast.parse(text, filename=relative)
    former_package = "wgsextract_cli.commands.qc"
    package = ".".join(Path(relative).parent.parts[1:])
    aliases = set()
    failures = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                try:
                    module = importlib.util.resolve_name(
                        "." * node.level + module, package
                    )
                except (ImportError, ValueError):
                    continue
            if module == former_package:
                if any(alias.name in _SYNTHETIC_DATA_LOOKUPS for alias in node.names):
                    failures.append(node.lineno)
            elif module == "wgsextract_cli.commands":
                aliases.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "qc"
                )
            elif module.removeprefix(former_package + ".") in _SYNTHETIC_DATA_LOOKUPS:
                failures.append(node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == former_package:
                    aliases.add(alias.asname or alias.name)
                elif (
                    alias.name.removeprefix(former_package + ".")
                    in _SYNTHETIC_DATA_LOOKUPS
                ):
                    failures.append(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in _SYNTHETIC_DATA_LOOKUPS:
            if ast.unparse(node.value) in aliases:
                failures.append(node.lineno)
    return failures


def test_2836_synthetic_data_consumers_use_task_modules() -> None:
    compatibility_paths = {
        "src/wgsextract_cli/commands/qc/fake_data_cmd.py",
        "src/wgsextract_cli/commands/qc/fake_data.py",
        "src/wgsextract_cli/commands/qc/bam_writer.py",
        "tests/test_task_parameter_pickle_compatibility.py",
    }
    retired_references = (
        b"wgsextract_cli.commands.qc.cmd_fake_data",
        b"wgsextract_cli.commands.qc.run_fake_data",
        b"wgsextract_cli.commands.qc.generate_fake_genomics_data",
        b"wgsextract_cli.commands.qc.fake_data_cmd",
        b"wgsextract_cli.commands.qc.fake_data",
        b"wgsextract_cli.commands.qc.bam_writer",
        b"commands/qc/fake_data_cmd.py",
        b"commands/qc/fake_data.py",
        b"commands/qc/bam_writer.py",
    )
    for name in git_bytes("ls-files", "-z", cwd=ROOT).split(b"\0"):
        if not name:
            continue
        relative = os.fsdecode(name)
        path = ROOT / relative
        if (
            not path.is_file()
            or relative in compatibility_paths
            or path.suffix.lower() in _BINARY_SUFFIXES - {".lock"}
        ):
            continue
        text = path.read_bytes()
        if not any(name.encode() in text for name in _SYNTHETIC_DATA_LOOKUPS):
            continue
        if path.suffix == ".py":
            assert not _synthetic_data_former_imports(text, relative), relative
            if relative in {
                "tests/test_command_renames.py",
                "tests/test_import_layers.py",
            }:
                continue
        elif b"\0" in text:
            continue
        assert all(
            re.search(re.escape(reference) + rb"(?![A-Za-z0-9_])", text) is None
            for reference in retired_references
        ), relative
        assert (
            re.search(
                rb"wgsextract_cli\.commands\.qc[\"']\s*,\s*[\"']"
                rb"(?:cmd_fake_data|run_fake_data|generate_fake_genomics_data)[\"']",
                text,
            )
            is None
        ), relative


@pytest.mark.parametrize("module", sorted(_SYNTHETIC_DATA_LOOKUPS))
@pytest.mark.parametrize(
    ("relative", "text"),
    [
        ("src/wgsextract_cli/commands/qc/consumer.py", "from .MODULE import function"),
        (
            "src/wgsextract_cli/commands/qc/consumer.py",
            "from . import MODULE as runner",
        ),
        (
            "scripts/consumer.py",
            "from wgsextract_cli.commands.qc import MODULE as runner",
        ),
        ("tests/consumer.py", "import wgsextract_cli.commands.qc.MODULE as runner"),
        (
            "src/wgsextract_cli/commands/consumer.py",
            "from . import qc as former\nformer.MODULE.function",
        ),
        (
            "scripts/consumer.py",
            "import wgsextract_cli.commands.qc as former\nformer.MODULE.function",
        ),
    ],
)
def test_2836_synthetic_data_import_guard_rejects_former_consumers(
    module: str, relative: str, text: str
) -> None:
    assert _synthetic_data_former_imports(
        text.replace("MODULE", module).encode(), relative
    )


def test_2836_synthetic_data_import_guard_accepts_task_and_format_modules() -> None:
    text = b"from wgsextract_cli.commands.dev import fake_data_cmd, fake_data, bam_writer\nfrom wgsextract_cli.commands.qc import coverage"
    assert not _synthetic_data_former_imports(text, "scripts/consumer.py")


@pytest.mark.parametrize("module", ["fake_data_cmd", "fake_data", "bam_writer"])
@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "tests/synthetic_consumer.py",
            b'monkeypatch.setattr("wgsextract_cli.commands.qc.MODULE.run_command", runner)',
        ),
        ("paths.lock", b"wgsextract_cli.commands.qc.MODULE:function"),
        ("paths.lock", b"src/wgsextract_cli/commands/qc/MODULE.py"),
        ("docs/improvement-audit-2026-12.md", b"commands/qc/MODULE.py:110"),
    ],
)
def test_2836_synthetic_data_guard_rejects_former_text_references(
    monkeypatch: pytest.MonkeyPatch, module: str, relative: str, text: bytes
) -> None:
    path = ROOT / relative
    monkeypatch.setattr(path.__class__, "is_file", lambda self: self == path)
    monkeypatch.setattr(
        path.__class__,
        "read_bytes",
        lambda self: text.replace(b"MODULE", module.encode()),
    )
    with pytest.raises(AssertionError, match=re.escape(relative)):
        with monkeypatch.context() as patch:
            patch.setattr(
                __name__ + ".git_bytes",
                lambda *args, **kwargs: relative.encode() + b"\0",
            )
            test_2836_synthetic_data_consumers_use_task_modules()


@pytest.mark.parametrize(
    "text",
    [
        b'command_handler("wgsextract_cli.commands.qc", "cmd_fake_data")',
        b'("wgsextract_cli.commands.qc", "run_fake_data")',
        b'("wgsextract_cli.commands.qc", "generate_fake_genomics_data")',
    ],
)
def test_2836_synthetic_data_guard_rejects_former_lazy_targets(
    monkeypatch: pytest.MonkeyPatch, text: bytes
) -> None:
    relative = "paths.lock"
    path = ROOT / relative
    monkeypatch.setattr(path.__class__, "is_file", lambda self: self == path)
    monkeypatch.setattr(path.__class__, "read_bytes", lambda self: text)
    with monkeypatch.context() as patch:
        patch.setattr(
            __name__ + ".git_bytes", lambda *args, **kwargs: relative.encode() + b"\0"
        )
        with pytest.raises(AssertionError, match=re.escape(relative)):
            test_2836_synthetic_data_consumers_use_task_modules()


@pytest.mark.parametrize(
    "text",
    [
        b"wgsextract_cli.commands.dev.fake_data_cmd:run_fake_data",
        b"src/wgsextract_cli/commands/dev/fake_data.py",
        b"wgsextract_cli.commands.dev.bam_writer:fast_bam_snps",
        b'command_handler("wgsextract_cli.commands.dev", "cmd_fake_data")',
        b'command_handler("wgsextract_cli.commands.qc.coverage", "cmd_coverage")',
    ],
)
def test_2836_synthetic_data_guard_accepts_current_references(
    monkeypatch: pytest.MonkeyPatch, text: bytes
) -> None:
    relative = "paths.lock"
    path = ROOT / relative
    monkeypatch.setattr(path.__class__, "is_file", lambda self: self == path)
    monkeypatch.setattr(path.__class__, "read_bytes", lambda self: text)
    with monkeypatch.context() as patch:
        patch.setattr(
            __name__ + ".git_bytes", lambda *args, **kwargs: relative.encode() + b"\0"
        )
        test_2836_synthetic_data_consumers_use_task_modules()


def test_2836_vcf_info_former_module_is_import_only() -> None:
    import ast

    tree = ast.parse((ROOT / "src/wgsextract_cli/commands/vcf/info.py").read_bytes())
    assert isinstance(tree.body[0], ast.Expr)
    assert isinstance(tree.body[0].value, ast.Constant)
    assert isinstance(tree.body[0].value.value, str)
    imports = tree.body[1:]
    assert all(isinstance(node, ast.ImportFrom) for node in imports)
    assert all(node.level == 0 for node in imports)
    assert all(alias.name == alias.asname for node in imports for alias in node.names)
    assert {node.module for node in imports} == {"wgsextract_cli.commands.inspect.vcf"}
    assert {alias.name for node in imports for alias in node.names} == {
        "_MAX_UNINDEXED_SCAN_BYTES",
        "_VCF_FORMAT_RE",
        "_SOURCE_RE",
        "_GATK_RE",
        "_BCFTOOLS_RE",
        "_index_kind",
        "_parse_header_metadata",
        "_indexed_counts",
        "_unindexed_counts",
        "_content_summary",
        "_render_vcf_info",
        "run_vcf_info",
    }


def _vcf_info_former_imports(text: bytes, relative: str) -> list[int]:
    import ast
    import importlib.util

    tree = ast.parse(text, filename=relative)
    former_package = "wgsextract_cli.commands.vcf"
    package = ".".join(Path(relative).parent.parts[1:])
    aliases = set()
    failures = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                try:
                    module = importlib.util.resolve_name(
                        "." * node.level + module, package
                    )
                except (ImportError, ValueError):
                    continue
            if module == former_package:
                if any(alias.name == "info" for alias in node.names):
                    failures.append(node.lineno)
            elif module == "wgsextract_cli.commands":
                aliases.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "vcf"
                )
            elif module == former_package + ".info":
                failures.append(node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == former_package:
                    aliases.add(alias.asname or alias.name)
                elif alias.name == former_package + ".info":
                    failures.append(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "info":
            if ast.unparse(node.value) in aliases:
                failures.append(node.lineno)
    return failures


def test_2836_vcf_info_consumers_use_task_modules() -> None:
    compatibility_paths = {
        "src/wgsextract_cli/commands/vcf/info.py",
        "tests/test_task_parameter_pickle_compatibility.py",
    }
    retired_references = (
        b"wgsextract_cli.commands.vcf.info",
        b"commands/vcf/info.py",
    )
    for name in git_bytes("ls-files", "-z", cwd=ROOT).split(b"\0"):
        if not name:
            continue
        relative = os.fsdecode(name)
        path = ROOT / relative
        if (
            not path.is_file()
            or relative in compatibility_paths
            or path.suffix.lower() in _BINARY_SUFFIXES - {".lock"}
        ):
            continue
        text = path.read_bytes()
        if b"info" not in text:
            continue
        if path.suffix == ".py":
            assert not _vcf_info_former_imports(text, relative), relative
            if relative in {
                "tests/test_command_renames.py",
                "tests/test_import_layers.py",
            }:
                continue
        elif b"\0" in text:
            continue
        assert all(
            re.search(re.escape(reference) + rb"(?![A-Za-z0-9_])", text) is None
            for reference in retired_references
        ), relative


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "src/wgsextract_cli/commands/vcf/consumer.py",
            "from .info import run_vcf_info",
        ),
        (
            "src/wgsextract_cli/commands/vcf/consumer.py",
            "from . import info as runner",
        ),
        (
            "scripts/consumer.py",
            "from wgsextract_cli.commands.vcf import info as runner",
        ),
        (
            "tests/consumer.py",
            "import wgsextract_cli.commands.vcf.info as runner",
        ),
        (
            "src/wgsextract_cli/commands/consumer.py",
            "from . import vcf as former\nformer.info.run_vcf_info",
        ),
        (
            "scripts/consumer.py",
            "import wgsextract_cli.commands.vcf as former\nformer.info.run_vcf_info",
        ),
    ],
)
def test_2836_vcf_info_import_guard_rejects_former_consumers(
    relative: str, text: str
) -> None:
    assert _vcf_info_former_imports(text.encode(), relative)


def test_2836_vcf_info_import_guard_accepts_task_and_shared_modules() -> None:
    text = b"from wgsextract_cli.commands.inspect import vcf\nfrom wgsextract_cli.commands.vcf import inputs as helpers"
    assert not _vcf_info_former_imports(text, "scripts/consumer.py")


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "tests/vcf_info_consumer.py",
            b'monkeypatch.setattr("wgsextract_cli.commands.vcf.info.run_command", downloader)',
        ),
        (
            "paths.lock",
            b"wgsextract_cli.commands.vcf.info:run_vcf_info",
        ),
        (
            "paths.lock",
            b"src/wgsextract_cli/commands/vcf/info.py",
        ),
        (
            "docs/improvement-audit-2026-12.md",
            b"commands/vcf/info.py:110",
        ),
        (
            "docs/internal-command-modules.md",
            b"commands/vcf/info.py",
        ),
    ],
)
def test_2836_vcf_info_guard_rejects_former_text_references(
    monkeypatch: pytest.MonkeyPatch, relative: str, text: bytes
) -> None:
    path = ROOT / relative
    monkeypatch.setattr(
        path.__class__,
        "is_file",
        lambda self: True if self == path else False,
    )
    monkeypatch.setattr(
        path.__class__,
        "read_bytes",
        lambda self: text,
    )
    with pytest.raises(AssertionError, match=re.escape(relative)):
        with monkeypatch.context() as patch:
            patch.setattr(
                __name__ + ".git_bytes",
                lambda *args, **kwargs: relative.encode() + b"\0",
            )
            test_2836_vcf_info_consumers_use_task_modules()


def test_2836_vcf_qc_former_module_is_import_only() -> None:
    import ast

    tree = ast.parse(
        (ROOT / "src/wgsextract_cli/commands/vcf/qc_tools.py").read_bytes()
    )
    assert isinstance(tree.body[0], ast.Expr)
    assert isinstance(tree.body[0].value, ast.Constant)
    assert isinstance(tree.body[0].value.value, str)
    imports = tree.body[1:]
    assert all(isinstance(node, ast.ImportFrom) for node in imports)
    assert all(node.level == 0 for node in imports)
    assert all(alias.name == alias.asname for node in imports for alias in node.names)
    assert {node.module for node in imports} == {"wgsextract_cli.commands.qc.vcf_tools"}
    assert {alias.name for node in imports for alias in node.names} == {
        "_vcf_stem",
        "_discvrseq_argv",
        "_granite_argv",
        "_variantqc_label",
        "_fresh_tbi",
        "_variantqc_input",
        "run_variantqc",
        "_pedigree_gender",
        "_pedigree_has_parents",
        "_summarize_granite_json",
        "_run_granite_with_diploid_fallback",
        "run_granite_qc",
    }


def _vcf_qc_former_imports(text: bytes, relative: str) -> list[int]:
    import ast
    import importlib.util

    tree = ast.parse(text, filename=relative)
    former_package = "wgsextract_cli.commands.vcf"
    package = ".".join(Path(relative).parent.parts[1:])
    aliases = set()
    failures = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                try:
                    module = importlib.util.resolve_name(
                        "." * node.level + module, package
                    )
                except (ImportError, ValueError):
                    continue
            if module == former_package:
                if any(alias.name == "qc_tools" for alias in node.names):
                    failures.append(node.lineno)
            elif module == "wgsextract_cli.commands":
                aliases.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "vcf"
                )
            elif module == former_package + ".qc_tools":
                failures.append(node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == former_package:
                    aliases.add(alias.asname or alias.name)
                elif alias.name == former_package + ".qc_tools":
                    failures.append(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "qc_tools":
            if ast.unparse(node.value) in aliases:
                failures.append(node.lineno)
    return failures


def test_2836_vcf_qc_consumers_use_task_modules() -> None:
    compatibility_paths = {
        "src/wgsextract_cli/commands/vcf/qc_tools.py",
        "tests/test_task_parameter_pickle_compatibility.py",
    }
    retired_references = (
        b"wgsextract_cli.commands.vcf.qc_tools",
        b"commands/vcf/qc_tools.py",
    )
    for name in git_bytes("ls-files", "-z", cwd=ROOT).split(b"\0"):
        if not name:
            continue
        relative = os.fsdecode(name)
        path = ROOT / relative
        if (
            not path.is_file()
            or relative in compatibility_paths
            or path.suffix.lower() in _BINARY_SUFFIXES - {".lock"}
        ):
            continue
        text = path.read_bytes()
        if b"qc_tools" not in text:
            continue
        if path.suffix == ".py":
            assert not _vcf_qc_former_imports(text, relative), relative
            if relative in {
                "tests/test_command_renames.py",
                "tests/test_import_layers.py",
            }:
                continue
        elif b"\0" in text:
            continue
        assert all(
            re.search(re.escape(reference) + rb"(?![A-Za-z0-9_])", text) is None
            for reference in retired_references
        ), relative


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "src/wgsextract_cli/commands/vcf/consumer.py",
            "from .qc_tools import run_variantqc",
        ),
        (
            "src/wgsextract_cli/commands/vcf/consumer.py",
            "from . import qc_tools as runner",
        ),
        (
            "scripts/consumer.py",
            "from wgsextract_cli.commands.vcf import qc_tools as runner",
        ),
        (
            "tests/consumer.py",
            "import wgsextract_cli.commands.vcf.qc_tools as runner",
        ),
        (
            "src/wgsextract_cli/commands/consumer.py",
            "from . import vcf as former\nformer.qc_tools.run_variantqc",
        ),
        (
            "scripts/consumer.py",
            "import wgsextract_cli.commands.vcf as former\nformer.qc_tools.run_variantqc",
        ),
    ],
)
def test_2836_vcf_qc_import_guard_rejects_former_consumers(
    relative: str, text: str
) -> None:
    assert _vcf_qc_former_imports(text.encode(), relative)


def test_2836_vcf_qc_import_guard_accepts_task_and_shared_modules() -> None:
    text = b"from wgsextract_cli.commands.qc import vcf_tools\nfrom wgsextract_cli.commands.vcf import inputs as helpers"
    assert not _vcf_qc_former_imports(text, "scripts/consumer.py")


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        (
            "tests/vcf_qc_consumer.py",
            b'monkeypatch.setattr("wgsextract_cli.commands.vcf.qc_tools.get_tool_path", finder)',
        ),
        (
            "paths.lock",
            b"wgsextract_cli.commands.vcf.qc_tools:run_variantqc",
        ),
        (
            "paths.lock",
            b"src/wgsextract_cli/commands/vcf/qc_tools.py",
        ),
        (
            "docs/improvement-audit-2026-12.md",
            b"commands/vcf/qc_tools.py:110",
        ),
    ],
)
def test_2836_vcf_qc_guard_rejects_former_text_references(
    monkeypatch: pytest.MonkeyPatch, relative: str, text: bytes
) -> None:
    path = ROOT / relative
    monkeypatch.setattr(
        path.__class__,
        "is_file",
        lambda self: True if self == path else False,
    )
    monkeypatch.setattr(
        path.__class__,
        "read_bytes",
        lambda self: text,
    )
    with pytest.raises(AssertionError, match=re.escape(relative)):
        with monkeypatch.context() as patch:
            patch.setattr(
                __name__ + ".git_bytes",
                lambda *args, **kwargs: relative.encode() + b"\0",
            )
            test_2836_vcf_qc_consumers_use_task_modules()
