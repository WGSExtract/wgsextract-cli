"""Tests for one-time on-disk command migration, no-alias refusal and stale-name guard."""

from __future__ import annotations

import glob
import hashlib
import json
import logging
import os
import re
from pathlib import Path

import pytest

from wgsextract_cli import api
from wgsextract_cli import main as cli_main
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.commands import serve as serve_cmd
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
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.last_run import SCHEMA_ID as LAST_RUN_SCHEMA
from wgsextract_cli.core.personal_report import SCHEMA_ID as REPORT_SCHEMA
from wgsextract_cli.core.results import SCHEMA_ID as RESULT_SCHEMA
from wgsextract_cli.server import job_record, operations, queries

ROOT = Path(__file__).resolve().parents[1]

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
        ".venv",
        "venv",
        "htmlcov",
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


def test_ensure_migrated_records_skipped_missing_and_warns_on_marker_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    lib = tmp_path / "mygenomes"
    lib.mkdir()
    readonly = lib / "ro.manifest.json"
    readonly.write_text(json.dumps(_manifest("vcf pharmcat")), encoding="utf-8")
    os.chmod(readonly, 0o444)

    missing_out = tmp_path / "unmounted_drive" / "out"
    state_dir = tmp_path / "state"
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings",
        {"mygenomes_library": str(lib), "output_directory": str(missing_out)},
    )

    try:
        with caplog.at_level(logging.WARNING):
            first = ensure_migrated(state_dir=state_dir)
        assert first is not None
        assert first.skipped == 1
        assert str(readonly) in first.skipped_files
        assert str(missing_out) in first.missing_roots

        marker_doc = json.loads(
            (state_dir / MARKER_FILENAME).read_text(encoding="utf-8")
        )
        assert str(readonly) in marker_doc["skipped_files"]
        assert str(missing_out) in marker_doc["missing_roots"]
        warnings = "\n".join(r.message for r in caplog.records)
        assert "wgsextract mygenomes migrate" in warnings
        assert str(missing_out) in warnings

        # Once the previously missing drive is mounted, automatic migration picks it up.
        missing_out.mkdir(parents=True)
        mounted_file = missing_out / "mounted.manifest.json"
        mounted_file.write_text(json.dumps(_manifest("qc roh")), encoding="utf-8")
        second = ensure_migrated(state_dir=state_dir)
        assert second is not None
        assert second.rewritten == 1
        assert (
            json.loads(mounted_file.read_text(encoding="utf-8"))["command"]
            == "ancestry roh"
        )
    finally:
        os.chmod(readonly, 0o644)

    # Unwritable marker path (a directory named command-migration.json) exercises
    # _write_marker's real warning after acquiring the sibling .guard lock.
    unwritable_marker_state = tmp_path / "unwritable_marker_state"
    (unwritable_marker_state / MARKER_FILENAME).mkdir(parents=True)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        result_unwritable = ensure_migrated(state_dir=unwritable_marker_state)
    assert result_unwritable is not None
    assert any(
        "Could not write command migration marker" in r.message for r in caplog.records
    )

    # Uncreatable state_dir fails at lock acquisition with a lock-specific warning.
    blocked_state = tmp_path / "state_is_a_file"
    blocked_state.write_text("not a dir", encoding="utf-8")
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert ensure_migrated(state_dir=blocked_state) is None
    assert any(
        "Could not acquire command-name migration lock" in r.message
        for r in caplog.records
    )
    assert not any(
        "Could not write command migration marker" in r.message for r in caplog.records
    )


def test_ensure_migrated_covers_server_allowed_paths_and_later_serve_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "mygenomes"
    allowed_cfg = tmp_path / "allowed_from_config"
    serve_allow = tmp_path / "serve_only_allow"
    for folder in (lib, allowed_cfg, serve_allow):
        folder.mkdir()

    cfg_manifest = allowed_cfg / "cfg.manifest.json"
    cfg_manifest.write_text(json.dumps(_manifest("typing hla")), encoding="utf-8")
    serve_manifest = serve_allow / "serve.manifest.json"
    serve_manifest.write_text(json.dumps(_manifest("score pgs")), encoding="utf-8")

    state_dir = tmp_path / "state"
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings",
        {
            "mygenomes_library": str(lib),
            "server_allowed_paths": [str(allowed_cfg)],
        },
    )

    # Plain CLI run migrates server_allowed_paths without running serve.
    first = ensure_migrated(state_dir=state_dir)
    assert first is not None
    assert first.rewritten == 1
    assert (
        json.loads(cfg_manifest.read_text(encoding="utf-8"))["command"] == "health hla"
    )
    assert (
        json.loads(serve_manifest.read_text(encoding="utf-8"))["command"] == "score pgs"
    )

    # Later serve --allow DIR (and newly present jobs folder) migrates only new roots.
    jobs_dir = state_dir / "server" / "jobs"
    jobs_dir.mkdir(parents=True)
    job_file = jobs_dir / "job-1.json"
    job_file.write_text(
        json.dumps(_job_doc("job-1", "vcf/acmg", "vcf acmg")), encoding="utf-8"
    )
    second = ensure_migrated(extra_roots=[serve_allow], state_dir=state_dir)
    assert second is not None
    assert second.rewritten == 2
    assert (
        json.loads(serve_manifest.read_text(encoding="utf-8"))["command"]
        == "health pgs"
    )
    loaded = job_record.read_record(job_file)
    assert loaded is not None and loaded.op == "health/acmg"

    # Subsequent serve startup with the same roots short-circuits.
    assert ensure_migrated(extra_roots=[serve_allow], state_dir=state_dir) is None


def test_serve_read_only_mcp_skips_migration_while_allow_jobs_migrates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    manifest = allowed / "sample.manifest.json"
    manifest.write_text(json.dumps(_manifest("qc ancestry")), encoding="utf-8")
    state_dir = tmp_path / "state"

    monkeypatch.setattr(
        "wgsextract_cli.core.last_run.state_directory", lambda: state_dir
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr("wgsextract_cli.core.config.settings", {})

    def _run_mcp(*, allow_jobs: bool) -> None:
        parser, base = cli_parser.build_parser()
        argv = ["serve", "--mcp", "--allow", str(allowed)]
        if allow_jobs:
            argv.append("--allow-jobs")
        args, _ = cli_parser.parse_args(parser, base, argv)
        with open(os.devnull, "rb") as devnull:
            monkeypatch.setattr("sys.stdin", devnull)
            serve_cmd.run(args)

    # Read-only MCP must not write manifests or a migration marker.
    _run_mcp(allow_jobs=False)
    assert json.loads(manifest.read_text(encoding="utf-8"))["command"] == "qc ancestry"
    assert not (state_dir / MARKER_FILENAME).exists()

    # Job-enabled MCP migrates allowed roots normally.
    _run_mcp(allow_jobs=True)
    assert (
        json.loads(manifest.read_text(encoding="utf-8"))["command"]
        == "ancestry admixture"
    )
    assert (state_dir / MARKER_FILENAME).is_file()


def test_main_and_serve_survive_migration_exception_and_unreadable_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class _DeniedPath(Path):
        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            raise PermissionError("access denied")

    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: _DeniedPath(tmp_path / "denied"),
    )
    monkeypatch.setattr("wgsextract_cli.core.config.settings", {})
    with caplog.at_level(logging.WARNING):
        configured, optional, _, _ = command_migration._default_targets(
            state_dir=tmp_path / "state"
        )
    assert isinstance(configured, list) and isinstance(optional, list)
    assert any("inaccessible users workspace" in r.message for r in caplog.records)

    # main() logs a warning and still dispatches if ensure_migrated raises.
    dispatched: list[str] = []

    def _boom(*_a: object, **_kw: object) -> None:
        raise RuntimeError("migration exploded")

    monkeypatch.setattr(command_migration, "ensure_migrated", _boom)
    monkeypatch.setattr(
        "wgsextract_cli.cli.dispatch.dispatch_command",
        lambda args, _explicit: dispatched.append(args.command),
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.last_run.state_directory", lambda: tmp_path / "state"
    )
    cli_main.main(["deps", "list"])
    assert dispatched == ["deps"]
    assert "Command-name migration failed" in capsys.readouterr().err


def test_ensure_migrated_skips_jobs_dir_while_server_lock_held(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    state_dir = tmp_path / "state"
    jobs_dir = state_dir / "server" / "jobs"
    jobs_dir.mkdir(parents=True)
    job_file = jobs_dir / "job-live.json"
    job_file.write_text(
        json.dumps(_job_doc("job-live", "typing/hla", "typing hla")), encoding="utf-8"
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.last_run.state_directory", lambda: state_dir
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr("wgsextract_cli.core.config.settings", {})

    with exclusive_lock(jobs_dir / "owner", timeout=0):
        with caplog.at_level(logging.INFO):
            first = ensure_migrated(state_dir=state_dir)
        assert first is not None
        assert first.rewritten == 0
        assert first.skipped_roots == (str(jobs_dir.resolve()),)
        assert json.loads(job_file.read_text(encoding="utf-8"))["op"] == "typing/hla"
        assert any(
            r.levelno == logging.INFO and "holds its lock" in r.message
            for r in caplog.records
        )

        # Explicit migrate reports the skipped jobs folder in both details and human output.
        explicit = api.mygenomes.migrate(api.mygenomes.MyGenomesMigrateParams())
        assert explicit.status == "ok"
        assert explicit.details is not None
        assert explicit.details["skipped_roots"] == [str(jobs_dir.resolve())]
        assert "Skipped 1 locked folder(s)" in explicit.text
        assert str(jobs_dir.resolve()) in explicit.text

    # Once the server releases its lock, jobs_dir is migrated cleanly.
    second = ensure_migrated(state_dir=state_dir)
    assert second is not None
    assert second.rewritten == 1
    assert second.skipped_roots == ()
    assert json.loads(job_file.read_text(encoding="utf-8"))["op"] == "health/hla"
    marker_doc = json.loads((state_dir / MARKER_FILENAME).read_text(encoding="utf-8"))
    assert str(jobs_dir.resolve()) in marker_doc["migrated_roots"]
    assert "skipped_roots" not in marker_doc


def test_cohort_migration_two_phase_and_tampered_hash_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "mygenomes"
    cohort_dir = tmp_path / "cohorts"
    lib.mkdir()
    cohort_dir.mkdir()
    state_dir = tmp_path / "state"

    ancestry = lib / "alice.ancestry.manifest.json"
    ancestry.write_text(json.dumps(_manifest("qc ancestry")), encoding="utf-8")
    orig_sha = hashlib.sha256(ancestry.read_bytes()).hexdigest()

    valid_cohort = cohort_dir / "valid.cohort.json"
    valid_cohort.write_text(
        json.dumps(
            {
                "schema": "wgsextract.cohort/1",
                "participants": [
                    {
                        "id": "p1",
                        "ancestry": {"path": str(ancestry), "sha256": orig_sha},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    tampered_cohort = cohort_dir / "tampered.cohort.json"
    tampered_cohort.write_text(
        json.dumps(
            {
                "schema": "wgsextract.cohort/1",
                "participants": [
                    {
                        "id": "p1",
                        "ancestry": {"path": str(ancestry), "sha256": "0" * 64},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"mygenomes_library": str(lib)}
    )

    # Pass 1 migrates the library manifest and records its digest transition.
    first = ensure_migrated(state_dir=state_dir)
    assert first is not None and first.rewritten == 1
    new_sha = hashlib.sha256(ancestry.read_bytes()).hexdigest()
    assert new_sha != orig_sha

    # Pass 2 migrates cohort_dir: valid hash updates; tampered hash stays untouched.
    second = ensure_migrated(extra_roots=[cohort_dir], state_dir=state_dir)
    assert second is not None and second.rewritten == 1
    valid_doc = json.loads(valid_cohort.read_text(encoding="utf-8"))
    assert valid_doc["participants"][0]["ancestry"]["sha256"] == new_sha
    tampered_doc = json.loads(tampered_cohort.read_text(encoding="utf-8"))
    assert tampered_doc["participants"][0]["ancestry"]["sha256"] == "0" * 64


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


def _retired_patterns() -> tuple[
    re.Pattern[str], re.Pattern[str], re.Pattern[str], list[tuple[str, re.Pattern[str]]]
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
            for k in sorted(unambiguous_ops, key=len, reverse=True)
        )
        + r")(?![A-Za-z0-9_/-])"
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
    retired command path, op name or argv pair remains anywhere in the repo."""
    assert command_migration.RENAMED_COMMANDS
    cmd_rx, op_rx, phrase_rx, pair_rxs = _retired_patterns()
    findings: list[str] = []

    for dirpath, dirnames, filenames in os.walk(ROOT, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        current = Path(dirpath)
        for name in sorted(filenames):
            path = current / name
            if path.suffix.lower() in _BINARY_SUFFIXES or path.is_symlink():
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
