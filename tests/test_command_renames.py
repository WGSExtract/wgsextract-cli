"""Tests for one-time on-disk command migration, no-alias refusal and stale-name guard."""

from __future__ import annotations

import glob
import json
import logging
import os
import re
import shlex
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

import pytest

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib

from scripts.maintainer_git import git_bytes
from tests.powershell_array import extract_ps_array_tokens
from wgsextract_cli import api
from wgsextract_cli.cli import help as cli_help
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
        "tests/test_command_renames.py",
        "gui/docs/CHANGELOG.md",
        "docs/release-notes/unreleased/2181-cli-reorganisation.md",
        "docs/release-notes/unreleased/2181-phase-3-command-renames.md",
        # The pinned previous-release contract must preserve historical enum values.
        "contracts/baselines/v0.15.0.json",
        "gui/docs/changelog/unreleased/2181-cli-reorganisation.md",
        # Guard test listing retired op names so humanised labels never show them.
        "gui/next/tests/humanised-labels.test.ts",
    }
)
_ALLOWED_PREFIXES = ("docs/release-notes/v",)

# Command paths that are also ordinary English words or noun phrases; only match
# them in command/code/op/identifier contexts rather than bare prose.
_ENGLISH_PHRASE_COMMANDS = frozenset({"panel audit"})
_SINGLE_WORD_COMMANDS = frozenset({"align", "realign", "basecall"})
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
        ["align", "--help"],
        ["realign", "--help"],
        ["basecall", "--help"],
        ["bam", "sort", "--help"],
        ["bam", "unsort", "--help"],
        ["bam", "index", "--help"],
        ["bam", "unindex", "--help"],
        ["bam", "merge", "--help"],
        ["fastq", "split", "--help"],
        ["extract", "bam-subset", "--help"],
        ["repair", "ftdna-bam", "--help"],
        ["fastq", "archive", "--help"],
        ["fastq", "restore", "--help"],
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


class _AnchoredPattern(NamedTuple):
    """A pattern each of whose matches contains one of ``anchors``: text
    without them is skipped instead of scanned."""

    rx: re.Pattern[str]
    anchors: tuple[str, ...]

    def finditer(self, text: str) -> Iterator[re.Match[str]]:
        if any(anchor in text for anchor in self.anchors):
            yield from self.rx.finditer(text)


def _retired_patterns() -> tuple[
    _AnchoredPattern,
    _AnchoredPattern,
    _AnchoredPattern,
    list[tuple[str, re.Pattern[str]]],
]:
    unambiguous = [
        k
        for k in RENAMED_COMMANDS
        if k not in _ENGLISH_PHRASE_COMMANDS and k not in _SINGLE_WORD_COMMANDS
    ]
    unambiguous_ops = [k for k in RENAMED_OPS if k not in _SINGLE_WORD_COMMANDS]

    def _guard_new_prefix(token: str, sep: str) -> str:
        # e.g. "health panel bed" contains "panel bed" — don't flag the new command.
        if token.startswith(f"panel{sep}"):
            return rf"(?<!health{re.escape(sep)}){re.escape(token)}"
        # In `tabix -p vcf gnomad.vcf.gz`, `vcf` is the format preset.
        if token.startswith("vcf "):
            return rf"(?<!tabix -p ){re.escape(token)}"
        return re.escape(token)

    cmd_rx = _AnchoredPattern(
        re.compile(
            r"(?<![A-Za-z0-9_-])("
            + "|".join(
                _guard_new_prefix(k, " ")
                for k in sorted(unambiguous, key=len, reverse=True)
            )
            + r")(?![A-Za-z0-9_/-])"
        ),
        tuple(unambiguous),
    )
    op_spellings = sorted(
        (
            (op.replace("/", sep), sep)
            for op in unambiguous_ops
            for sep in ("/", "%2F", "%2f")
        ),
        key=lambda item: len(item[0]),
        reverse=True,
    )
    op_rx = _AnchoredPattern(
        re.compile(
            r"(?<![A-Za-z0-9_-])("
            + "|".join(_guard_new_prefix(op, sep) for op, sep in op_spellings)
            + r")(?![A-Za-z0-9_/-])"
        ),
        tuple(op for op, _ in op_spellings),
    )
    phrase_parts = []
    for phrase in sorted(_ENGLISH_PHRASE_COMMANDS, key=len, reverse=True):
        guarded = _guard_new_prefix(phrase, " ")
        phrase_parts.append(rf'(?<=["\'`]){guarded}(?=["\'`])')
        phrase_parts.append(rf"(?<=wgsextract ){guarded}(?![A-Za-z0-9_/-])")
    single_alt = "|".join(
        re.escape(w) for w in sorted(_SINGLE_WORD_COMMANDS, key=len, reverse=True)
    )
    phrase_parts.extend(
        [
            rf"(?<=wgsextract )(?:{single_alt})(?![A-Za-z0-9_/-])",
            rf"(?<=/ops/)(?:{single_alt})(?![A-Za-z0-9_/-])",
            r"(?<![A-Za-z0-9_])api\.align(?![A-Za-z0-9_])",
            r"(?<![A-Za-z0-9_])(?:AlignParams|RealignParams|BasecallParams)(?![A-Za-z0-9_])",
        ]
    )
    # A literal that each part above contains.
    phrase_anchors = (
        *_ENGLISH_PHRASE_COMMANDS,
        "wgsextract ",
        "/ops/",
        "api.align",
        "AlignParams",
        "RealignParams",
        "BasecallParams",
    )
    phrase_rx = _AnchoredPattern(re.compile("|".join(phrase_parts)), phrase_anchors)

    pair_rxs: list[tuple[str, re.Pattern[str]]] = []
    for old in sorted(RENAMED_COMMANDS):
        parts = old.split()
        if len(parts) == 2:
            a, b = parts
            pair_rxs.append(
                (
                    old,
                    re.compile(
                        # A Literal type is a set of values, not CLI arguments.
                        rf'(?<!Literal\[)(["\']){re.escape(a)}\1\s*,\s*(["\']){re.escape(b)}\2'
                    ),
                )
            )
    return cmd_rx, op_rx, phrase_rx, pair_rxs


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


def _cli_caller_metadata() -> tuple[frozenset[str], frozenset[str]]:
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
        elif i + 1 < len(tokens) and f"{tok} {tokens[i + 1]}" in RENAMED_COMMANDS:
            hits.add(f"cli:{tok} {tokens[i + 1]}")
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


def _find_retired_command_references(root: Path) -> list[str]:
    cmd_rx, op_rx, phrase_rx, pair_rxs = _retired_patterns()
    retired_top, global_val_opts = _cli_caller_metadata()
    findings: list[str] = []

    # Downloaded reference bundles can contain historical command examples.
    for name in git_bytes("ls-files", "-z", cwd=root).split(b"\0"):
        if not name:
            continue
        rel = os.fsdecode(name)
        path = root / rel
        if (
            _is_allowed(rel)
            or "vendor" in Path(rel).parts[:-1]
            or path.suffix.lower() in _BINARY_SUFFIXES
            or path.is_symlink()
        ):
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
            # Both quoted words must appear for the pattern to match.
            if not all(
                f'"{word}"' in text or f"'{word}'" in text for word in label.split()
            ):
                continue
            for m in rx.finditer(text):
                before = text[max(0, m.start() - 40) : m.start()]
                if label.startswith("panel ") and _HEALTH_PREFIX_RX.search(before):
                    continue
                # JSON Schema enums, like Literal types, are not argv lists.
                if path.name.endswith(".schema.json") and re.search(
                    r'"enum"\s*:\s*\[\s*$', before
                ):
                    continue
                hits.add(f"argv:{label}")
                break
        if _is_cli_caller_file(rel):
            hits.update(_scan_cli_caller_text(rel, text, retired_top, global_val_opts))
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


def test_retired_name_scan_catches_encoded_operation_in_task_route(
    tmp_path: Path,
) -> None:
    route = tmp_path / "route.ts"
    route.write_text(
        'const path = "/next/task/indexes?op=vcf%2Fbgzf";', encoding="utf-8"
    )
    git_bytes("init", "-q", cwd=tmp_path)
    git_bytes("add", "-f", "--", "route.ts", cwd=tmp_path)
    assert _find_retired_command_references(tmp_path) == ["route.ts: vcf%2Fbgzf"]
