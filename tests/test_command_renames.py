"""Tests for one-time on-disk command migration, no-alias refusal and stale-name guard."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from wgsextract_cli import api
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.core import (
    command_migration,
    multiqc,
    personal_report,
    release_recheck,
    run_delta,
)
from wgsextract_cli.core.command_migration import (
    MARKER_FILENAME,
    MARKER_SCHEMA,
    MIGRATION_VERSION,
    RENAMED_COMMANDS,
    RENAMED_OPS,
    ensure_migrated,
    migrate_paths,
)
from wgsextract_cli.core.last_run import SCHEMA_ID as LAST_RUN_SCHEMA
from wgsextract_cli.core.personal_report import SCHEMA_ID as REPORT_SCHEMA
from wgsextract_cli.core.results import SCHEMA_ID as RESULT_SCHEMA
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
# Files allowed to mention retired command paths (the one-time migration module,
# its tests, immutable historical changelogs, and the #2181 rename-table notes).
_ALLOWED_EXACT = frozenset(
    {
        "src/wgsextract_cli/core/command_migration.py",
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


def _job_doc(job_id: str, op: str, command: str) -> dict[str, object]:
    return {
        "schema": job_record.RECORD_SCHEMA,
        "id": job_id,
        "op": op,
        "kind": "job",
        "params": {"input": "/tmp/sample.cram"},
        "status": "succeeded",
        "created": "2026-12-01T00:00:00+00:00",
        "result": _manifest(command),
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

    guard = operations.PathGuard([tmp_path])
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
        json.dumps(_job_doc("job-legacy", "qc/ancestry", "qc ancestry")),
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

    result = api.mygenomes.migrate(
        api.mygenomes.MyGenomesMigrateParams(mygenomes_library=lib, paths=(extra,))
    )
    assert result.status == "ok"
    assert result.details is not None
    assert result.details["rewritten"] == 1
    assert (
        json.loads(manifest.read_text(encoding="utf-8"))["command"]
        == "health panel audit"
    )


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
        r"(?<![A-Za-z0-9_-])("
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
            pair_rxs.append(
                (
                    old,
                    re.compile(
                        rf'(["\']){re.escape(a)}\1\s*,\s*(["\']){re.escape(b)}\2'
                    ),
                )
            )
    return cmd_rx, op_rx, phrase_rx, pair_rxs


def test_no_retired_command_paths_remain_in_repository() -> None:
    """Guard driven by core.command_migration.RENAMED_COMMANDS: fails if any
    retired command path, op name or argv pair remains in src/, gui/, docs/,
    site_src/, scripts/ or tests/."""
    assert command_migration.RENAMED_COMMANDS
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
                for m in rx.finditer(text):
                    if label.startswith("panel "):
                        before = text[max(0, m.start() - 40) : m.start()]
                        if _HEALTH_PREFIX_RX.search(before):
                            continue
                    hits.add(f"argv:{label}")
                    break
            if hits:
                findings.append(f"{rel}: {', '.join(sorted(hits))}")

    assert not findings, (
        "Retired command paths or op names found (update to new names in "
        "wgsextract_cli.core.command_migration.RENAMED_COMMANDS):\n  "
        + "\n  ".join(findings[:60])
        + (f"\n  ... and {len(findings) - 60} more files" if len(findings) > 60 else "")
    )
