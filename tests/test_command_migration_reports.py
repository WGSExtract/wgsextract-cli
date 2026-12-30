"""Regressions for migrating command names and recommendations in saved reports."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli.core.command_migration import (
    MARKER_FILENAME,
    MARKER_SCHEMA,
    MIGRATION_VERSION,
    RENAMED_COMMANDS,
    ensure_migrated,
    migrate_paths,
)
from wgsextract_cli.core.last_run import SCHEMA_ID as LAST_RUN_SCHEMA
from wgsextract_cli.core.personal_report import SCHEMA_ID as REPORT_SCHEMA
from wgsextract_cli.core.results import SCHEMA_ID as RESULT_SCHEMA
from wgsextract_cli.server import job_record


def _retired_for(current: str) -> str:
    return next(old for old, new in RENAMED_COMMANDS.items() if new == current)


def _attempt(
    command: str,
    *,
    status: str = "failed",
    finished: str | None = "2026-12-02T00:00:00+00:00",
    manifest: str | None = "failed.manifest.json",
) -> dict[str, Any]:
    return {
        "command": command,
        "status": status,
        "finished": finished,
        "manifest": manifest,
    }


def _source(
    command: str,
    *,
    latest_attempt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "command": command,
        "status": "ok",
        "finished": "2026-12-01T00:00:00+00:00",
        "manifest": "ok.manifest.json",
        "latest_attempt": latest_attempt,
    }


def _report_doc(sections: dict[str, Any]) -> dict[str, Any]:
    return {"schema": REPORT_SCHEMA, "sections": sections}


def _report_result_manifest(sections: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": RESULT_SCHEMA,
        "command": "report make",
        "status": "ok",
        "exit_code": 0,
        "inputs": [{"path": "/tmp/sample", "kind": "dir", "role": "workspace"}],
        "outputs": [],
        "metrics": {},
        "warnings": [],
        "resources": [],
        "provenance": {"version": "0.14.0", "finished": "2026-12-02T00:00:00+00:00"},
        "details": _report_doc(sections),
    }


def _report_job_doc(job_id: str, sections: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": job_record.RECORD_SCHEMA,
        "id": job_id,
        "op": "report/make",
        "kind": "job",
        "params": {"workspace": "/tmp/sample"},
        "status": "succeeded",
        "created": "2026-12-02T00:00:00+00:00",
        "invocation": {
            "argv": ["wgsextract", "report", "make", "--workspace", "/tmp/sample"],
            "shell": "posix",
            "command": "wgsextract report make --workspace /tmp/sample",
        },
        "result": _report_result_manifest(sections),
    }


def test_migrate_paths_rewrites_report_latest_attempt_standalone_embedded_and_idempotent(
    tmp_path: Path,
) -> None:
    retired_pgx = _retired_for("health pgx")
    retired_admixture = _retired_for("ancestry admixture")
    retired_acmg = _retired_for("health acmg")
    retired_mt = _retired_for("lineage mt")
    retired_hla = _retired_for("health hla")

    standalone = tmp_path / "sample" / "personal.report.json"
    standalone.parent.mkdir(parents=True)
    standalone.write_text(
        json.dumps(
            _report_doc(
                {
                    "pgx": {
                        "sources": [
                            _source(
                                retired_pgx,
                                latest_attempt=_attempt(retired_pgx),
                            ),
                            _source("health cyp2d6", latest_attempt=None),
                        ]
                    },
                    "ancestry": {
                        "sources": [
                            # Simulates a store already visited by v2 where source.command
                            # was rewritten but latest_attempt.command was missed.
                            _source(
                                "ancestry admixture",
                                latest_attempt=_attempt(retired_admixture),
                            )
                        ]
                    },
                }
            )
        ),
        encoding="utf-8",
    )

    embedded_result = tmp_path / "sample" / "report.manifest.json"
    embedded_result.write_text(
        json.dumps(
            _report_result_manifest(
                {
                    "acmg_research": {
                        "sources": [
                            _source(
                                "health acmg",
                                latest_attempt=_attempt(
                                    retired_acmg, status="cancelled"
                                ),
                            )
                        ]
                    }
                }
            )
        ),
        encoding="utf-8",
    )

    embedded_job = tmp_path / "jobs" / "job-report.json"
    embedded_job.parent.mkdir(parents=True)
    embedded_job.write_text(
        json.dumps(
            _report_job_doc(
                "job-report",
                {
                    "lineage": {
                        "sources": [
                            _source(
                                retired_mt,
                                latest_attempt=_attempt(retired_mt),
                            )
                        ]
                    }
                },
            )
        ),
        encoding="utf-8",
    )

    last_run = tmp_path / "state" / "last-run.json"
    last_run.parent.mkdir(parents=True)
    last_run.write_text(
        json.dumps(
            {
                "schema": LAST_RUN_SCHEMA,
                "result": _report_result_manifest(
                    {
                        "hla": {
                            "sources": [
                                _source(
                                    "health hla",
                                    latest_attempt=_attempt(retired_hla),
                                )
                            ]
                        }
                    }
                ),
                "log_file": None,
                "log_tail": [],
            }
        ),
        encoding="utf-8",
    )

    first = migrate_paths([tmp_path])
    assert first.version == MIGRATION_VERSION
    assert first.scanned == 4
    assert first.rewritten == 4
    assert first.unchanged == 0
    assert first.skipped == 0

    standalone_doc = json.loads(standalone.read_text(encoding="utf-8"))
    pgx_sources = standalone_doc["sections"]["pgx"]["sources"]
    assert pgx_sources[0]["command"] == "health pgx"
    assert pgx_sources[0]["latest_attempt"]["command"] == "health pgx"
    assert pgx_sources[0]["latest_attempt"]["status"] == "failed"
    assert pgx_sources[0]["latest_attempt"]["manifest"] == "failed.manifest.json"
    assert pgx_sources[1]["command"] == "health cyp2d6"
    assert pgx_sources[1]["latest_attempt"] is None
    ancestry_source = standalone_doc["sections"]["ancestry"]["sources"][0]
    assert ancestry_source["command"] == "ancestry admixture"
    assert ancestry_source["latest_attempt"]["command"] == "ancestry admixture"

    result_doc = json.loads(embedded_result.read_text(encoding="utf-8"))
    acmg_source = result_doc["details"]["sections"]["acmg_research"]["sources"][0]
    assert acmg_source["command"] == "health acmg"
    assert acmg_source["latest_attempt"]["command"] == "health acmg"
    assert acmg_source["latest_attempt"]["status"] == "cancelled"

    job_doc = json.loads(embedded_job.read_text(encoding="utf-8"))
    assert job_doc["op"] == "report/make"
    assert job_doc["invocation"] is not None
    lineage_source = job_doc["result"]["details"]["sections"]["lineage"]["sources"][0]
    assert lineage_source["command"] == "lineage mt"
    assert lineage_source["latest_attempt"]["command"] == "lineage mt"

    last_run_doc = json.loads(last_run.read_text(encoding="utf-8"))
    hla_source = last_run_doc["result"]["details"]["sections"]["hla"]["sources"][0]
    assert hla_source["command"] == "health hla"
    assert hla_source["latest_attempt"]["command"] == "health hla"

    # Idempotence: a second pass rewrites nothing and leaves mtimes intact.
    all_files = (standalone, embedded_result, embedded_job, last_run)
    mtimes_before = {p: p.stat().st_mtime_ns for p in all_files}
    second = migrate_paths([tmp_path])
    assert second.scanned == 4
    assert second.rewritten == 0
    assert second.unchanged == 4
    assert second.skipped == 0
    for path, before_ns in mtimes_before.items():
        assert path.stat().st_mtime_ns == before_ns


def test_migrate_paths_rewrites_both_report_recommendation_shapes_idempotently(
    tmp_path: Path,
) -> None:
    retired_clinvar = _retired_for("annotate clinvar")
    retired_sv = _retired_for("call sv")
    retired_sv_freq = _retired_for("annotate gnomad-sv")
    # The first alignment path also contains a literal copy of the separator
    # and retired command; only the real recommendation after it should change.
    clinvar_first = f'wgsextract call small -i "samples/a, then wgsextract {retired_clinvar} sample.cram"'
    sv_alignment = "-i O'Brien.cram"
    recommendations = {
        "clinvar": (
            f"{clinvar_first}, then wgsextract {retired_clinvar} --vcf-input YOUR.vcf.gz"
        ),
        "structural_variants": (
            f"wgsextract {retired_sv} {sv_alignment}, "
            f"then wgsextract {retired_sv_freq} --vcf-input sv.vcf.gz"
        ),
    }
    report = tmp_path / "personal.report.json"
    report.write_text(
        json.dumps(
            _report_doc(
                {
                    section: {"missing": [{"command": command}]}
                    for section, command in recommendations.items()
                }
            )
        ),
        encoding="utf-8",
    )

    assert migrate_paths([tmp_path]).rewritten == 1
    migrated = report.read_bytes()
    sections = json.loads(migrated)["sections"]
    assert sections["clinvar"]["missing"][0]["command"] == (
        f"{clinvar_first}, then wgsextract annotate clinvar --vcf-input YOUR.vcf.gz"
    )
    assert sections["structural_variants"]["missing"][0]["command"] == (
        f"wgsextract call sv {sv_alignment}, then wgsextract annotate gnomad-sv --vcf-input sv.vcf.gz"
    )

    second = migrate_paths([tmp_path])
    assert (second.rewritten, second.unchanged) == (0, 1)
    assert report.read_bytes() == migrated


def test_ensure_migrated_upgrades_previous_version_marker_for_latest_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store already migrated under MIGRATION_VERSION - 1 is revisited so
    nested ``latest_attempt.command`` fields in reports and jobs are rewritten."""
    retired_pgx = _retired_for("health pgx")
    retired_acmg = _retired_for("health acmg")
    retired_y = _retired_for("lineage y")

    lib = tmp_path / "mygenomes"
    state_dir = tmp_path / "state"
    jobs_dir = state_dir / "server" / "jobs"
    lib.mkdir()
    jobs_dir.mkdir(parents=True)

    previous_version = MIGRATION_VERSION - 1
    assert previous_version >= 2
    marker = state_dir / MARKER_FILENAME
    marker.write_text(
        json.dumps(
            {
                "schema": MARKER_SCHEMA,
                "version": previous_version,
                "migrated_roots": [str(lib.resolve()), str(jobs_dir.resolve())],
            }
        ),
        encoding="utf-8",
    )

    standalone = lib / "personal.report.json"
    standalone.write_text(
        json.dumps(
            _report_doc(
                {
                    "pgx": {
                        "sources": [
                            _source(
                                "health pgx",
                                latest_attempt=_attempt(retired_pgx),
                            )
                        ]
                    }
                }
            )
        ),
        encoding="utf-8",
    )

    embedded_result = lib / "report.manifest.json"
    embedded_result.write_text(
        json.dumps(
            _report_result_manifest(
                {
                    "acmg_research": {
                        "sources": [
                            _source(
                                "health acmg",
                                latest_attempt=_attempt(retired_acmg),
                            )
                        ]
                    }
                }
            )
        ),
        encoding="utf-8",
    )

    embedded_job = jobs_dir / "job-report.json"
    embedded_job.write_text(
        json.dumps(
            _report_job_doc(
                "job-report",
                {
                    "lineage": {
                        "sources": [
                            _source(
                                "lineage y",
                                latest_attempt=_attempt(retired_y),
                            )
                        ]
                    }
                },
            )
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

    summary = ensure_migrated(state_dir=state_dir)
    assert summary is not None
    assert summary.version == MIGRATION_VERSION
    assert summary.rewritten == 3

    assert (
        json.loads(standalone.read_text(encoding="utf-8"))["sections"]["pgx"][
            "sources"
        ][0]["latest_attempt"]["command"]
        == "health pgx"
    )
    assert (
        json.loads(embedded_result.read_text(encoding="utf-8"))["details"]["sections"][
            "acmg_research"
        ]["sources"][0]["latest_attempt"]["command"]
        == "health acmg"
    )
    assert (
        json.loads(embedded_job.read_text(encoding="utf-8"))["result"]["details"][
            "sections"
        ]["lineage"]["sources"][0]["latest_attempt"]["command"]
        == "lineage y"
    )

    marker_doc = json.loads(marker.read_text(encoding="utf-8"))
    assert marker_doc["version"] == MIGRATION_VERSION

    # A follow-up automatic pass short-circuits now that the marker is current.
    assert ensure_migrated(state_dir=state_dir) is None


def test_3157_vcf_info_migration_preserves_input_before_option_terminator():
    from wgsextract_cli.core import _command_migration_rewrite as rewrite

    args = ["--input", "old.vcf", "--", "--vcf-input"]
    assert rewrite._vcf_info_argv(args) == args


@pytest.mark.parametrize(
    ("verb", "target", "threads"),
    [
        ("--list", "list", ["--threads", "4"]),
        ("--list", "list", ["--threads=4"]),
        ("--list", "list", ["-t", "4"]),
        ("--list", "list", ["-t4"]),
        ("--delete", "remove", ["--threads", "4"]),
    ],
)
def test_3157_dense_sa_list_remove_migration_drops_build_threads(verb, target, threads):
    from wgsextract_cli.core import _command_migration_rewrite as rewrite

    argv = ["ref", "index", "--dense-sa", verb, "--ref", "r.fa", *threads]
    assert rewrite._rewrite_step_argv(argv, RENAMED_COMMANDS) == [
        "ref",
        target,
        "--dense-sa",
        "--ref",
        "r.fa",
    ]
