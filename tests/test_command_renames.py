"""Tests for one-way manifest rename translation, no-alias refusal and stale-name guard."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.core import (
    command_renames,
    multiqc,
    personal_report,
    release_recheck,
    run_delta,
)
from wgsextract_cli.core.command_renames import (
    RENAMED_COMMANDS,
    RENAMED_OPS,
    canonical_command,
    canonical_op,
    normalize_manifest,
)
from wgsextract_cli.core.results import SCHEMA_ID
from wgsextract_cli.server import job_record, operations, queries

ROOT = Path(__file__).resolve().parents[1]

# Directories scanned by the guard test (excluding generated/vendor trees).
_SCAN_ROOTS = ("src", "gui", "docs", "site_src", "scripts", "tests")
_SKIP_DIRS = frozenset(
    {
        ".git",
        ".pixi",
        "node_modules",
        "vendor",
        "dist",
        "build",
        "target",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        "out",
        "tmp",
    }
)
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
# Files allowed to mention retired command paths (table itself, its tests,
# immutable historical changelogs, and the #2181 rename-table release notes).
_ALLOWED_EXACT = frozenset(
    {
        "src/wgsextract_cli/core/command_renames.py",
        "tests/test_command_renames.py",
        "gui/docs/CHANGELOG.md",
        "docs/release-notes/unreleased/2181-cli-reorganisation.md",
        "gui/docs/changelog/unreleased/2181-cli-reorganisation.md",
    }
)
_ALLOWED_PREFIXES = ("docs/release-notes/v",)

# Command paths that are also ordinary English noun phrases; only match them in
# command/code/identifier contexts (quotes, backticks, or after `wgsextract `).
_ENGLISH_PHRASE_COMMANDS = frozenset({"panel audit"})


def _is_allowed(rel: str) -> bool:
    return rel in _ALLOWED_EXACT or rel.startswith(_ALLOWED_PREFIXES)


def _manifest(command: str, **extra: object) -> dict[str, object]:
    return {
        "schema": SCHEMA_ID,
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


def test_rename_table_targets_exist_and_sources_are_retired() -> None:
    root, _ = cli_parser.build_parser()
    from wgsextract_cli.cli.help import command_index

    current = {entry.path for entry in command_index(root)}
    assert RENAMED_COMMANDS, "RENAMED_COMMANDS must list renamed commands"
    for old, new in RENAMED_COMMANDS.items():
        assert old not in current, f"Retired command still registered: {old!r}"
        assert new in current, f"Target command missing from CLI: {new!r}"
        assert RENAMED_OPS[old.replace(" ", "/")] == new.replace(" ", "/")


def test_canonical_helpers_translate_retired_and_preserve_current() -> None:
    assert canonical_command("qc ancestry") == "ancestry admixture"
    assert canonical_command("panel audit") == "health panel audit"
    assert canonical_command("ancestry admixture") == "ancestry admixture"
    assert canonical_command("info") == "info"

    assert canonical_op("qc/ancestry") == "ancestry/admixture"
    assert canonical_op("panel/audit") == "health/panel/audit"
    assert canonical_op("ancestry/admixture") == "ancestry/admixture"

    original = _manifest("vcf pharmcat")
    normalized = normalize_manifest(original)
    assert normalized["command"] == "health pgx"
    assert original["command"] == "vcf pharmcat"  # does not mutate input

    current = _manifest("health pgx")
    assert normalize_manifest(current) is current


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
    ],
)
def test_retired_cli_commands_are_rejected_without_aliases(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    root, base = cli_parser.build_parser()
    with pytest.raises(SystemExit) as exc:
        cli_parser.parse_args(root, base, argv)
    assert exc.value.code == 2
    assert capsys.readouterr().err


@pytest.mark.parametrize("old_op", sorted(RENAMED_OPS))
def test_retired_server_ops_are_not_registered(old_op: str) -> None:
    with pytest.raises(operations.RequestError) as exc:
        operations.find(old_op)
    assert exc.value.status == 404
    assert exc.value.code == "unknown_op"


def test_manifest_readers_translate_retired_commands_on_disk(tmp_path: Path) -> None:
    # 1. MultiQC + Personal Report Source translation
    mt_path = tmp_path / "sample.mt.manifest.json"
    mt_path.write_text(
        json.dumps(
            _manifest(
                "lineage mt-haplogroup",
                metrics={"haplogroup": "H1a", "haplogroup_quality": 0.99},
            )
        ),
        encoding="utf-8",
    )
    docs = multiqc.find_documents(tmp_path)
    assert len(docs) == 1
    assert docs[0][1]["command"] == "lineage mt"
    sections = multiqc.build_sections(
        [_manifest("lineage y-haplogroup", metrics={"haplogroup": "R1b"})]
    )
    assert any(s.id == "lineage" for s in sections)

    sources = personal_report.collect_sources(tmp_path)
    assert [s.command for s in sources] == ["lineage mt"]

    # 2. release_recheck + run_delta translate retired commands
    old_cyp = tmp_path / "old.cyp.manifest.json"
    new_cyp = tmp_path / "new.cyp.manifest.json"
    old_cyp.write_text(json.dumps(_manifest("typing cyp2d6")), encoding="utf-8")
    new_cyp.write_text(json.dumps(_manifest("health cyp2d6")), encoding="utf-8")
    assert release_recheck.load_manifest(old_cyp)["command"] == "health cyp2d6"
    delta = run_delta.compare(old_cyp, new_cyp)
    assert delta["before"]["command"] == "health cyp2d6"
    assert delta["after"]["command"] == "health cyp2d6"

    # 3. Server /v1/manifest reader translates retired command
    guard = operations.PathGuard([tmp_path])
    served = queries.read_manifest(
        guard, queries.ManifestInputs(path=str(old_cyp), full=False)
    )
    assert served["command"] == "health cyp2d6"

    # 4. Server job_record reader translates retired op and result.command
    saved_job = tmp_path / "job-legacy.json"
    saved_job.write_text(
        json.dumps(
            {
                "schema": job_record.RECORD_SCHEMA,
                "id": "job-legacy",
                "op": "qc/ancestry",
                "kind": "job",
                "params": {"input": "/tmp/sample.cram"},
                "status": "succeeded",
                "created": "2026-12-01T00:00:00+00:00",
                "result": _manifest("qc ancestry"),
            }
        ),
        encoding="utf-8",
    )
    loaded = job_record.read_record(saved_job)
    assert loaded is not None
    assert loaded.op == "ancestry/admixture"
    assert loaded.result is not None
    assert loaded.result["command"] == "ancestry admixture"


def _retired_patterns() -> tuple[
    re.Pattern[str], re.Pattern[str], re.Pattern[str], list[tuple[str, re.Pattern[str]]]
]:
    unambiguous = [k for k in RENAMED_COMMANDS if k not in _ENGLISH_PHRASE_COMMANDS]

    def _guard_new_prefix(token: str, sep: str) -> str:
        # e.g. "health panel bed" contains "panel bed" — don't flag the new command.
        if token.startswith(f"panel{sep}"):
            return rf"(?<!health{re.escape(sep)}){re.escape(token)}"
        return re.escape(token)

    cmd_rx = re.compile(
        r"(?<![A-Za-z0-9_/-])("
        + "|".join(
            _guard_new_prefix(k, " ")
            for k in sorted(unambiguous, key=len, reverse=True)
        )
        + r")(?![A-Za-z0-9_/-])"
    )
    op_rx = re.compile(
        r"(?<![A-Za-z0-9_-])("
        + "|".join(
            _guard_new_prefix(k, "/")
            for k in sorted(RENAMED_OPS, key=len, reverse=True)
        )
        + r")(?![A-Za-z0-9_/-])"
    )
    phrase_parts = []
    for phrase in sorted(_ENGLISH_PHRASE_COMMANDS, key=len, reverse=True):
        guarded = _guard_new_prefix(phrase, " ")
        phrase_parts.append(rf'(?<=["\'`]){guarded}(?=["\'`])')
        phrase_parts.append(rf"(?<=wgsextract ){guarded}(?![A-Za-z0-9_/-])")
    phrase_rx = re.compile("|".join(phrase_parts))

    pair_rxs: list[tuple[str, re.Pattern[str]]] = []
    for old in sorted(RENAMED_COMMANDS):
        parts = old.split()
        if len(parts) == 2:
            a, b = parts
            prefix = r'(?<!"health",\s)(?<!\'health\',\s)' if a == "panel" else ""
            pair_rxs.append(
                (
                    old,
                    re.compile(
                        prefix
                        + rf'(["\']){re.escape(a)}\1\s*,\s*(["\']){re.escape(b)}\2'
                    ),
                )
            )
    return cmd_rx, op_rx, phrase_rx, pair_rxs


def test_no_retired_command_paths_remain_in_repository() -> None:
    """Guard driven by core.command_renames.RENAMED_COMMANDS: fails if any
    retired command path, op name or argv pair remains in src/, gui/, docs/,
    site_src/, scripts/ or tests/."""
    assert command_renames.RENAMED_COMMANDS
    cmd_rx, op_rx, phrase_rx, pair_rxs = _retired_patterns()
    findings: list[str] = []

    for folder in _SCAN_ROOTS:
        base = ROOT / folder
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix.lower() in _BINARY_SUFFIXES:
                continue
            if any(part in _SKIP_DIRS for part in path.parts):
                continue
            rel = path.relative_to(ROOT).as_posix()
            if _is_allowed(rel):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            hits: set[str] = set()
            for m in cmd_rx.finditer(text):
                hits.add(m.group(1))
            for m in op_rx.finditer(text):
                hits.add(m.group(1))
            for m in phrase_rx.finditer(text):
                hits.add(m.group(0))
            for label, rx in pair_rxs:
                if rx.search(text):
                    hits.add(f"argv:{label}")
            if hits:
                findings.append(f"{rel}: {', '.join(sorted(hits))}")

    assert not findings, (
        "Retired command paths or op names found (update to new names in "
        "wgsextract_cli.core.command_renames.RENAMED_COMMANDS):\n  "
        + "\n  ".join(findings[:60])
        + (f"\n  ... and {len(findings) - 60} more files" if len(findings) > 60 else "")
    )
