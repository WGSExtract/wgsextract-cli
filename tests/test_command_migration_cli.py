"""Tests for automatic command-name migration triggers across CLI, serve and MCP."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.in_process_cli import run_cli_in_process
from tests.home_isolation import state_directory_setting
from tests.server_preflight_helpers import ensure_wgsextractd_binary
from wgsextract_cli import api
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.commands import serve as serve_cmd
from wgsextract_cli.core import command_migration, stop
from wgsextract_cli.core.command_migration import (
    MARKER_FILENAME,
    RENAMED_COMMANDS,
    ensure_migrated,
)
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.results import SCHEMA_ID as RESULT_SCHEMA
from wgsextract_cli.server import job_record


def _legacy_cmd(spec: str) -> str:
    return spec.replace(":", " ")


def _legacy_op(spec: str) -> str:
    return spec.replace(":", "/")


def _retired_for(current: str) -> str:
    return next(old for old, new in RENAMED_COMMANDS.items() if new == current)


def _manifest(command: str, **extra: Any) -> dict[str, Any]:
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


def _job_doc(job_id: str, op: str, command: str) -> dict[str, Any]:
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


def test_ensure_migrated_records_skipped_missing_and_warns_on_marker_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    retired_pgx = _retired_for("health pgx")
    retired_roh = _retired_for("ancestry roh")
    lib = tmp_path / "mygenomes"
    lib.mkdir()
    readonly = lib / "ro.manifest.json"
    readonly.write_text(json.dumps(_manifest(retired_pgx)), encoding="utf-8")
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
        assert "wgsextract library migrate" in warnings
        assert str(missing_out) in warnings

        # Once the previously missing drive is mounted, automatic migration picks it up.
        missing_out.mkdir(parents=True)
        mounted_file = missing_out / "mounted.manifest.json"
        mounted_file.write_text(json.dumps(_manifest(retired_roh)), encoding="utf-8")
        second = ensure_migrated(state_dir=state_dir)
        assert second is not None
        assert second.rewritten == 1
        assert (
            json.loads(mounted_file.read_text(encoding="utf-8"))["command"]
            == "ancestry roh"
        )
    finally:
        os.chmod(readonly, 0o644)

    # Without an interruption marker, automatic migration waits for another start.
    def _full_disk(path: Path, _content: bytes) -> None:
        raise OSError(f"No space left on device: {path}")

    caplog.clear()
    with monkeypatch.context() as mp, caplog.at_level(logging.WARNING):
        mp.setattr("wgsextract_cli.core.atomic_output.atomic_write", _full_disk)
        result_unwritable = ensure_migrated(state_dir=tmp_path / "unwritable_state")
    assert result_unwritable is None
    assert any(
        "Could not write command migration in-progress marker" in r.message
        for r in caplog.records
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
    retired_hla = _retired_for("health hla")
    retired_pgs = _retired_for("health pgs")
    retired_acmg = _retired_for("health acmg")
    lib = tmp_path / "mygenomes"
    allowed_cfg = tmp_path / "allowed_from_config"
    serve_allow = tmp_path / "serve_only_allow"
    for folder in (lib, allowed_cfg, serve_allow):
        folder.mkdir()

    cfg_manifest = allowed_cfg / "cfg.manifest.json"
    cfg_manifest.write_text(json.dumps(_manifest(retired_hla)), encoding="utf-8")
    serve_manifest = serve_allow / "serve.manifest.json"
    serve_manifest.write_text(json.dumps(_manifest(retired_pgs)), encoding="utf-8")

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
        json.loads(serve_manifest.read_text(encoding="utf-8"))["command"] == retired_pgs
    )

    # Later serve --allow DIR (and newly present jobs folder) migrates only new roots.
    jobs_dir = state_dir / "server" / "jobs"
    jobs_dir.mkdir(parents=True)
    job_file = jobs_dir / "job-1.json"
    job_file.write_text(
        json.dumps(_job_doc("job-1", retired_acmg.replace(" ", "/"), retired_acmg)),
        encoding="utf-8",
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
    retired_admixture = _retired_for("ancestry admixture")
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    manifest = allowed / "sample.manifest.json"
    manifest.write_text(json.dumps(_manifest(retired_admixture)), encoding="utf-8")
    state_dir = tmp_path / "state"

    monkeypatch.setattr(
        "wgsextract_cli.core.last_run.state_directory", lambda: state_dir
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr("wgsextract_cli.core.config.settings", {})

    daemon_bin = ensure_wgsextractd_binary()
    monkeypatch.setenv(
        "PATH",
        os.pathsep.join(filter(None, (str(daemon_bin.parent), os.environ.get("PATH")))),
    )

    def _run_mcp(*, allow_jobs: bool) -> None:
        parser, base = cli_parser.build_parser(lazy=True)
        argv = ["serve", "--mcp", "--port", "0", "--allow", str(allowed)]
        if allow_jobs:
            argv.append("--allow-jobs")
        args, _ = cli_parser.parse_args(parser, base, argv)
        discovery = state_dir / "server" / "mcp.json"

        def _stop_when_ready() -> None:
            deadline = time.monotonic() + 15.0
            while not discovery.is_file() and time.monotonic() < deadline:
                time.sleep(0.005)
            stop.signum = signal.SIGTERM

        stop.reset()
        stopper = threading.Thread(target=_stop_when_ready, daemon=True)
        try:
            with stop.signal_handlers():
                stopper.start()
                serve_cmd.run(args)
                stopper.join(timeout=10)
        finally:
            stop.reset()

    # Read-only MCP must not write manifests or a migration marker.
    _run_mcp(allow_jobs=False)
    assert (
        json.loads(manifest.read_text(encoding="utf-8"))["command"] == retired_admixture
    )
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
    code, _, err = run_cli_in_process(["tools", "list"])
    assert code == 0
    assert dispatched == ["tools"]
    assert "Command-name migration failed" in err


def test_ensure_migrated_skips_jobs_dir_while_server_lock_held(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    retired_hla = _retired_for("health hla")
    retired_hla_op = retired_hla.replace(" ", "/")
    state_dir = tmp_path / "state"
    jobs_dir = state_dir / "server" / "jobs"
    jobs_dir.mkdir(parents=True)
    job_file = jobs_dir / "job-live.json"
    job_file.write_text(
        json.dumps(_job_doc("job-live", retired_hla_op, retired_hla)), encoding="utf-8"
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
        assert json.loads(job_file.read_text(encoding="utf-8"))["op"] == retired_hla_op
        assert any(
            r.levelno == logging.INFO and "holds its lock" in r.message
            for r in caplog.records
        )

        # Explicit migrate reports the skipped jobs folder in both details and human output.
        explicit = api.library.migrate(api.library.LibraryMigrateParams())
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
    retired_admixture = _retired_for("ancestry admixture")
    lib = tmp_path / "mygenomes"
    cohort_dir = tmp_path / "cohorts"
    lib.mkdir()
    cohort_dir.mkdir()
    state_dir = tmp_path / "state"

    ancestry = lib / "alice.ancestry.manifest.json"
    ancestry.write_text(json.dumps(_manifest(retired_admixture)), encoding="utf-8")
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


@pytest.mark.parametrize("platform", ["darwin", sys.platform])
def test_cli_startup_migration_writes_only_in_the_configured_state_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    """Every command (even `config`) runs the startup migration; with
    state_directory set, its marker and lock stay there on macOS too, never in
    the default state folder (a source checkout's own state/)."""
    configured = tmp_path / "configured"
    own = tmp_path / "own.toml"
    own.write_text(state_directory_setting(configured), encoding="utf-8")
    monkeypatch.setattr(sys, "platform", platform)

    code, _, _ = run_cli_in_process(["--config", str(own), "config"])
    assert code == 0

    assert (configured / "state" / MARKER_FILENAME).is_file()
    # The suite's stand-in for the default state folder, the per-test home.
    assert not (Path.home() / "state").exists()


def test_library_migrate_skips_startup_auto_migration_of_configured_library(
    tmp_path: Path,
) -> None:
    """#2181: `library migrate --mygenomes-library B` must NOT trigger startup
    auto-migration against configured library A."""
    lib_a = tmp_path / "lib_a"
    lib_b = tmp_path / "lib_b"
    state_dir = tmp_path / "state_root"
    lib_a.mkdir()
    lib_b.mkdir()

    from wgsextract_cli.core.command_migration import RENAMED_COMMANDS

    legacy_cmd = next(
        k for k, v in RENAMED_COMMANDS.items() if v == "library facts show"
    )
    manifest_a = lib_a / "a.manifest.json"
    manifest_b = lib_b / "b.manifest.json"
    manifest_a.write_text(json.dumps(_manifest(legacy_cmd)), encoding="utf-8")
    manifest_b.write_text(json.dumps(_manifest(legacy_cmd)), encoding="utf-8")

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'mygenomes_library = "{lib_a.as_posix()}"\n'
        + state_directory_setting(state_dir),
        encoding="utf-8",
    )

    code, out, err = run_cli_in_process(
        [
            "--config",
            str(cfg),
            "--json",
            "library",
            "migrate",
            "--mygenomes-library",
            str(lib_b),
        ]
    )
    assert code == 0, err
    assert json.loads(manifest_b.read_text(encoding="utf-8"))["command"] == (
        "library facts show"
    )
    assert json.loads(manifest_a.read_text(encoding="utf-8"))["command"] == legacy_cmd


def test_go_daemon_expected_migration_version_matches_python() -> None:
    """Go daemon's fast-path migration version and marker schema must stay in lockstep with Python."""
    repo_root = Path(__file__).resolve().parent.parent
    go_file = repo_root / "daemon" / "internal" / "jobs" / "migration.go"
    source = go_file.read_text(encoding="utf-8")

    version_match = re.search(r"ExpectedMigrationVersion\s*=\s*(\d+)", source)
    assert version_match is not None, f"ExpectedMigrationVersion not found in {go_file}"
    assert int(version_match.group(1)) == command_migration.MIGRATION_VERSION

    schema_match = re.search(r'MigrationMarkerSchema\s*=\s*"([^"]+)"', source)
    assert schema_match is not None, f"MigrationMarkerSchema not found in {go_file}"
    assert schema_match.group(1) == command_migration.MARKER_SCHEMA

    filename_match = re.search(r'MigrationMarkerFilename\s*=\s*"([^"]+)"', source)
    assert filename_match is not None, f"MigrationMarkerFilename not found in {go_file}"
    assert filename_match.group(1) == command_migration.MARKER_FILENAME


def test_ensure_migrated_custom_jobs_dir_rewrites_v015_records_and_respects_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2767: ensure_migrated with explicit jobs_dir locks owner.guard, rewrites
    pre-v0.16.0 saved job records, and isolates command-migration.json in state_dir."""
    ws = tmp_path / "workspace"
    state_dir = ws / "server"
    jobs_dir = state_dir / "jobs"
    jobs_dir.mkdir(parents=True)

    unrelated_ws = tmp_path / "unrelated_workspace"
    unrelated_ws.mkdir()
    unrelated_manifest = unrelated_ws / "untouched.manifest.json"
    unrelated_manifest.write_text(
        json.dumps(_manifest(_legacy_cmd("info:coverage-sample"))), encoding="utf-8"
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace", lambda: unrelated_ws
    )
    monkeypatch.setattr("wgsextract_cli.core.config.settings", {})

    legacy_records = {
        "cov-sample.json": {
            **_job_doc(
                "cov-sample",
                _legacy_op("info:coverage-sample"),
                _legacy_cmd("info:coverage-sample"),
            ),
            "params": {"input": "/tmp/sample.bam", "outdir": "/tmp/out"},
        },
        "cov-full.json": {
            **_job_doc(
                "cov-full",
                _legacy_op("info:calculate-coverage"),
                _legacy_cmd("info:calculate-coverage"),
            ),
            "params": {"input": "/tmp/sample.bam", "outdir": "/tmp/out"},
        },
        "detect-sex.json": _job_doc(
            "detect-sex",
            _legacy_op("sample:detect-sex"),
            _legacy_cmd("sample:detect-sex"),
        ),
        "vcf-info.json": {
            **_job_doc("vcf-info", _legacy_op("vcf:info"), _legacy_cmd("vcf:info")),
            "params": {"vcf_input": "/tmp/sample.vcf.gz", "outdir": "/tmp/out"},
        },
        "fastq-info.json": _job_doc(
            "fastq-info", _legacy_op("fastq:info"), _legacy_cmd("fastq:info")
        ),
        "raw-info.json": _job_doc(
            "raw-info", _legacy_op("raw:info"), _legacy_cmd("raw:info")
        ),
        "info-bam.json": _job_doc("info-bam", "info", "info"),
    }
    for name, doc in legacy_records.items():
        (jobs_dir / name).write_text(json.dumps(doc), encoding="utf-8")

    # While owner.guard is held, custom jobs_dir must be skipped safely.
    with exclusive_lock(jobs_dir / "owner", timeout=0):
        locked_summary = ensure_migrated(
            state_dir=state_dir,
            jobs_dir=jobs_dir,
            workspace_dir=ws,
            include_ambient_roots=False,
        )
        assert locked_summary is not None
        assert locked_summary.skipped_roots == (str(jobs_dir.resolve()),)
        assert json.loads((jobs_dir / "cov-sample.json").read_text(encoding="utf-8"))[
            "op"
        ] == _legacy_op("info:coverage-sample")

    # Once unlocked, custom jobs_dir is rewritten and recorded in state_dir/command-migration.json.
    summary = ensure_migrated(
        state_dir=state_dir,
        jobs_dir=jobs_dir,
        workspace_dir=ws,
        include_ambient_roots=False,
    )
    assert summary is not None
    assert summary.rewritten == len(legacy_records)
    assert summary.skipped_roots == ()

    cov_sample = json.loads((jobs_dir / "cov-sample.json").read_text(encoding="utf-8"))
    assert cov_sample["op"] == "qc/coverage"
    assert cov_sample["params"]["quick"] is True
    assert cov_sample["result"]["command"] == "qc coverage"

    cov_full = json.loads((jobs_dir / "cov-full.json").read_text(encoding="utf-8"))
    assert cov_full["op"] == "qc/coverage"
    assert "quick" not in cov_full["params"]
    assert cov_full["result"]["command"] == "qc coverage"

    detect_sex = json.loads((jobs_dir / "detect-sex.json").read_text(encoding="utf-8"))
    assert detect_sex["op"] == "library/facts/detect-sex"
    assert detect_sex["result"]["command"] == "library facts detect-sex"

    vcf_info = json.loads((jobs_dir / "vcf-info.json").read_text(encoding="utf-8"))
    assert vcf_info["op"] == "inspect"
    assert vcf_info["params"]["input"] == "/tmp/sample.vcf.gz"
    assert "outdir" not in vcf_info["params"]
    assert vcf_info["result"]["command"] == "inspect"

    for inspect_file in ("fastq-info.json", "raw-info.json", "info-bam.json"):
        doc = json.loads((jobs_dir / inspect_file).read_text(encoding="utf-8"))
        assert doc["op"] == "inspect"
        assert doc["result"]["command"] == "inspect"

    marker_doc = json.loads((state_dir / MARKER_FILENAME).read_text(encoding="utf-8"))
    assert str(jobs_dir.resolve()) in marker_doc["migrated_roots"]

    # Ambient unrelated workspace was NOT touched because include_ambient_roots=False.
    assert json.loads(unrelated_manifest.read_text(encoding="utf-8"))[
        "command"
    ] == _legacy_cmd("info:coverage-sample")

    # Subsequent call hits the lock-free fast path.
    assert (
        ensure_migrated(
            state_dir=state_dir,
            jobs_dir=jobs_dir,
            workspace_dir=ws,
            include_ambient_roots=False,
        )
        is None
    )


def test_command_migration_module_cli_respects_explicit_config_and_custom_jobs_dir(
    tmp_path: Path,
) -> None:
    """#2767: `python -m wgsextract_cli.core.command_migration` migrates custom jobs_dir
    and explicit --config roots without clobbering unrelated config or workspaces."""
    ws = tmp_path / "ws"
    state_dir = ws / "server"
    jobs_dir = state_dir / "jobs"
    jobs_dir.mkdir(parents=True)
    configured_out = tmp_path / "configured_out"
    configured_out.mkdir()
    extra_dir = tmp_path / "extra_dir"
    extra_dir.mkdir()
    unrelated_out = tmp_path / "unrelated_out"
    unrelated_out.mkdir()

    job_file = jobs_dir / "20260301-000001-cov001.json"
    job_file.write_text(
        json.dumps(
            {
                **_job_doc(
                    "20260301-000001-cov001",
                    _legacy_op("info:coverage-sample"),
                    _legacy_cmd("info:coverage-sample"),
                ),
                "params": {"input": "/tmp/sample.bam", "outdir": str(configured_out)},
            }
        ),
        encoding="utf-8",
    )
    cfg_manifest = configured_out / "cfg.manifest.json"
    cfg_manifest.write_text(
        json.dumps(_manifest(_legacy_cmd("info:calculate-coverage"))), encoding="utf-8"
    )
    extra_manifest = extra_dir / "extra.manifest.json"
    extra_manifest.write_text(
        json.dumps(_manifest(_legacy_cmd("sample:detect-sex"))), encoding="utf-8"
    )
    unrelated_manifest = unrelated_out / "unrelated.manifest.json"
    unrelated_manifest.write_text(
        json.dumps(_manifest(_legacy_cmd("info:coverage-sample"))), encoding="utf-8"
    )

    explicit_cfg = ws / "config.toml"
    explicit_cfg.write_text(
        f'output_directory = "{configured_out.as_posix()}"\n', encoding="utf-8"
    )
    ambient_cfg_dir = tmp_path / "xdg_config" / "wgsextract"
    ambient_cfg_dir.mkdir(parents=True)
    (ambient_cfg_dir / "config.toml").write_text(
        f'output_directory = "{unrelated_out.as_posix()}"\n', encoding="utf-8"
    )

    env = {
        **os.environ,
        "XDG_CONFIG_HOME": str(tmp_path / "xdg_config"),
        "HOME": str(tmp_path / "fake_home"),
    }
    cmd = [
        sys.executable,
        "-m",
        "wgsextract_cli.core.command_migration",
        "--state-dir",
        str(state_dir),
        "--jobs-dir",
        str(jobs_dir),
        "--workspace-dir",
        str(ws),
        "--config",
        str(explicit_cfg),
        "--extra-root",
        str(extra_dir),
        "--isolated",
    ]
    first = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    assert first.returncode == 0, first.stderr

    migrated_job = json.loads(job_file.read_text(encoding="utf-8"))
    assert migrated_job["op"] == "qc/coverage"
    assert migrated_job["params"]["quick"] is True
    assert migrated_job["result"]["command"] == "qc coverage"
    assert (
        json.loads(cfg_manifest.read_text(encoding="utf-8"))["command"] == "qc coverage"
    )
    assert (
        json.loads(extra_manifest.read_text(encoding="utf-8"))["command"]
        == "library facts detect-sex"
    )
    # Explicit --config must not fall back to or merge ambient user config.
    assert json.loads(unrelated_manifest.read_text(encoding="utf-8"))[
        "command"
    ] == _legacy_cmd("info:coverage-sample")
    assert (state_dir / MARKER_FILENAME).is_file()

    # Second run is idempotent and exits 0 cleanly.
    second = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    assert second.returncode == 0, second.stderr


def test_acquire_jobs_dir_lock_fails_closed_on_symlinks_and_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0 (#2767): Never rewrite a live/symlinked jobs store without genuinely
    acquiring owner.guard via try_local_lock."""
    monkeypatch.setattr("wgsextract_cli.core.config.settings", {})

    # 1. Non-existent jobs_dir (not a symlink) yields True.
    missing_dir = tmp_path / "does-not-exist"
    with command_migration._acquire_jobs_dir_lock(missing_dir) as ok:
        assert ok is True

    # 2. Symlinked jobs_dir fails closed (yields False) and is never rewritten,
    # even when its target lives inside workspace_dir or extra_roots!
    ws = tmp_path / "ws_sym"
    real_jobs = ws / "real_jobs"
    real_jobs.mkdir(parents=True)
    sym_jobs = ws / "server" / "jobs"
    sym_jobs.parent.mkdir(parents=True)
    try:
        sym_jobs.symlink_to(real_jobs, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform")

    real_job_file = real_jobs / "job-sym.json"
    real_job_file.write_text(
        json.dumps(
            _job_doc(
                "job-sym",
                _legacy_op("info:coverage-sample"),
                _legacy_cmd("info:coverage-sample"),
            )
        ),
        encoding="utf-8",
    )
    orig_sym_bytes = real_job_file.read_bytes()

    with command_migration._acquire_jobs_dir_lock(sym_jobs) as ok:
        assert ok is False

    summary_sym = ensure_migrated(
        state_dir=ws,
        jobs_dir=sym_jobs,
        workspace_dir=ws,
        extra_roots=[real_jobs],
        include_ambient_roots=False,
    )
    assert summary_sym is not None
    assert str(real_jobs.resolve()) in summary_sym.skipped_roots
    assert real_job_file.read_bytes() == orig_sym_bytes

    # 3. Symlinked owner.guard fails closed (yields False) and never rewrites files.
    ws_guard = tmp_path / "ws_guard"
    guard_jobs = ws_guard / "server" / "jobs"
    guard_jobs.mkdir(parents=True)
    guard_target = tmp_path / "decoy.guard"
    guard_target.write_text("decoy", encoding="utf-8")
    (guard_jobs / "owner.guard").symlink_to(guard_target)

    guard_job_file = guard_jobs / "job-guard.json"
    guard_job_file.write_text(
        json.dumps(
            _job_doc(
                "job-guard",
                _legacy_op("info:coverage-sample"),
                _legacy_cmd("info:coverage-sample"),
            )
        ),
        encoding="utf-8",
    )
    orig_guard_bytes = guard_job_file.read_bytes()

    with command_migration._acquire_jobs_dir_lock(guard_jobs) as ok:
        assert ok is False

    summary_guard = ensure_migrated(
        state_dir=ws_guard,
        jobs_dir=guard_jobs,
        workspace_dir=ws_guard,
        include_ambient_roots=False,
    )
    assert summary_guard is not None
    assert str(guard_jobs.resolve()) in summary_guard.skipped_roots
    assert guard_job_file.read_bytes() == orig_guard_bytes

    # 4. OSError during try_local_lock fails closed (yields False) and never rewrites files.
    ws_err = tmp_path / "ws_err"
    err_jobs = ws_err / "server" / "jobs"
    err_jobs.mkdir(parents=True)
    err_job_file = err_jobs / "job-err.json"
    err_job_file.write_text(
        json.dumps(
            _job_doc(
                "job-err",
                _legacy_op("info:coverage-sample"),
                _legacy_cmd("info:coverage-sample"),
            )
        ),
        encoding="utf-8",
    )
    orig_err_bytes = err_job_file.read_bytes()

    def _boom(_path: Path) -> Any:
        raise OSError("simulated lock error")

    monkeypatch.setattr("wgsextract_cli.core.file_lock.try_local_lock", _boom)
    with command_migration._acquire_jobs_dir_lock(err_jobs) as ok:
        assert ok is False

    summary_err = ensure_migrated(
        state_dir=ws_err,
        jobs_dir=err_jobs,
        workspace_dir=ws_err,
        include_ambient_roots=False,
    )
    assert summary_err is not None
    assert str(err_jobs.resolve()) in summary_err.skipped_roots
    assert err_job_file.read_bytes() == orig_err_bytes


def test_custom_jobs_dir_excludes_workspace_and_state_jobs_stores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0 (#2767): Selecting a custom --jobs-dir must exclude <workspace>/server/jobs
    and <state>/server/jobs from the unlocked Pass 2 walk."""
    monkeypatch.setattr("wgsextract_cli.core.config.settings", {})

    ws = tmp_path / "ws"
    state_dir = tmp_path / "state"
    custom_jobs = tmp_path / "custom_jobs"
    ws_jobs = ws / "server" / "jobs"
    state_jobs = state_dir / "server" / "jobs"
    for d in (custom_jobs, ws_jobs, state_jobs):
        d.mkdir(parents=True)

    custom_job = custom_jobs / "custom.json"
    ws_job = ws_jobs / "ws-job.json"
    state_job = state_jobs / "state-job.json"
    ws_manifest = ws / "ws.manifest.json"

    for p, jid in (
        (custom_job, "custom"),
        (ws_job, "ws-job"),
        (state_job, "state-job"),
    ):
        p.write_text(
            json.dumps(
                _job_doc(
                    jid,
                    _legacy_op("info:coverage-sample"),
                    _legacy_cmd("info:coverage-sample"),
                )
            ),
            encoding="utf-8",
        )
    ws_manifest.write_text(
        json.dumps(_manifest(_legacy_cmd("info:calculate-coverage"))), encoding="utf-8"
    )
    orig_ws_job = ws_job.read_bytes()
    orig_state_job = state_job.read_bytes()

    summary = ensure_migrated(
        state_dir=state_dir,
        jobs_dir=custom_jobs,
        workspace_dir=ws,
        include_ambient_roots=False,
    )
    assert summary is not None
    # Custom jobs store and non-jobs workspace manifest ARE migrated.
    assert json.loads(custom_job.read_text(encoding="utf-8"))["op"] == "qc/coverage"
    assert (
        json.loads(ws_manifest.read_text(encoding="utf-8"))["command"] == "qc coverage"
    )
    # Distinct <workspace>/server/jobs and <state>/server/jobs MUST remain untouched!
    assert ws_job.read_bytes() == orig_ws_job
    assert state_job.read_bytes() == orig_state_job


def test_cli_isolated_requires_explicit_dir_and_derives_authoritative_state_dir(
    tmp_path: Path,
) -> None:
    """P1 (#2767): --isolated must NEVER fall back to ambient state_directory();
    it requires --state-dir, --jobs-dir, or --workspace-dir and derives the same
    authoritative state dir as Go's ResolveMigrationStateDir."""
    ambient_state = tmp_path / "ambient_state" / "wgsextract"
    env = {
        **os.environ,
        "XDG_STATE_HOME": str(tmp_path / "ambient_state"),
        "XDG_CONFIG_HOME": str(tmp_path / "ambient_config"),
        "HOME": str(tmp_path / "fake_home"),
    }

    # 1. --isolated with none of --state-dir/--jobs-dir/--workspace-dir fails cleanly.
    res_missing = subprocess.run(
        [sys.executable, "-m", "wgsextract_cli.core.command_migration", "--isolated"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_missing.returncode != 0
    assert "--isolated requires" in res_missing.stderr
    assert not (ambient_state / MARKER_FILENAME).exists()

    # 2. Invalid --lock-timeout fails cleanly.
    res_bad_timeout = subprocess.run(
        [
            sys.executable,
            "-m",
            "wgsextract_cli.core.command_migration",
            "--isolated",
            "--workspace-dir",
            str(tmp_path),
            "--lock-timeout",
            "-1",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_bad_timeout.returncode != 0
    assert "--lock-timeout" in res_bad_timeout.stderr

    # 3. --isolated with --jobs-dir <state>/server/jobs derives <state> (matching Go).
    ws = tmp_path / "derived_ws"
    jobs_dir = ws / "server" / "jobs"
    jobs_dir.mkdir(parents=True)
    job_file = jobs_dir / "j1.json"
    job_file.write_text(
        json.dumps(
            _job_doc(
                "j1",
                _legacy_op("info:coverage-sample"),
                _legacy_cmd("info:coverage-sample"),
            )
        ),
        encoding="utf-8",
    )
    res_derived = subprocess.run(
        [
            sys.executable,
            "-m",
            "wgsextract_cli.core.command_migration",
            "--isolated",
            "--jobs-dir",
            str(jobs_dir),
            "--lock-timeout",
            "5.0",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_derived.returncode == 0, res_derived.stderr
    assert json.loads(job_file.read_text(encoding="utf-8"))["op"] == "qc/coverage"
    assert (ws / MARKER_FILENAME).is_file()
    assert not (ws / "server" / MARKER_FILENAME).exists()
    assert not (ambient_state / MARKER_FILENAME).exists()


def test_isolated_cohort_repair_does_not_rescan_previous_config_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 (#2767): In isolated mode, Pass 3 cohort repair must intersect prior
    marker roots with the currently requested scope so switching config A -> B
    never rescans or rewrites cohort documents belonging to A."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    dir_a = tmp_path / "config_a"
    dir_b = tmp_path / "config_b"
    dir_a.mkdir()
    dir_b.mkdir()

    # Manifest in B with a retired command whose SHA-256 will change during Run 2.
    manifest_b = dir_b / "sample_b.manifest.json"
    manifest_b.write_text(
        json.dumps(_manifest(_legacy_cmd("info:calculate-coverage"))), encoding="utf-8"
    )
    old_b_sha = hashlib.sha256(manifest_b.read_bytes()).hexdigest()

    # Cohort document in A referencing manifest_b's pre-migration digest, AND a
    # cohort document in ws (shared scope) referencing manifest_b's pre-migration digest.
    def _cohort_doc(ref_path: Path, ref_sha: str) -> dict[str, Any]:
        return {
            "schema": "wgsextract.cohort/1",
            "cohort": "test",
            "participants": [
                {
                    "id": "S1",
                    "ancestry": {
                        "path": str(ref_path),
                        "sha256": ref_sha,
                    },
                }
            ],
        }

    cohort_a = dir_a / "cohort_a.json"
    cohort_ws = ws / "cohort_ws.json"
    cohort_a.write_text(
        json.dumps(_cohort_doc(manifest_b, old_b_sha)), encoding="utf-8"
    )
    cohort_ws.write_text(
        json.dumps(_cohort_doc(manifest_b, old_b_sha)), encoding="utf-8"
    )
    orig_cohort_a = cohort_a.read_bytes()

    # Run 1: isolated migration with config A (dir_a + ws). Marker records dir_a & ws.
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"output_directory": str(dir_a)}
    )
    run1 = ensure_migrated(
        state_dir=state_dir,
        workspace_dir=ws,
        include_ambient_roots=False,
    )
    assert run1 is not None
    marker_after_1 = json.loads((state_dir / MARKER_FILENAME).read_text("utf-8"))
    assert str(dir_a.resolve()) in marker_after_1["migrated_roots"]
    assert str(ws.resolve()) in marker_after_1["migrated_roots"]

    # Run 2: switch to config B (dir_b + ws, WITHOUT dir_a) in isolated mode.
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"output_directory": str(dir_b)}
    )
    run2 = ensure_migrated(
        state_dir=state_dir,
        workspace_dir=ws,
        include_ambient_roots=False,
    )
    assert run2 is not None
    assert (
        json.loads(manifest_b.read_text(encoding="utf-8"))["command"] == "qc coverage"
    )
    new_b_sha = hashlib.sha256(manifest_b.read_bytes()).hexdigest()
    assert new_b_sha != old_b_sha

    # Cohort in ws (inside current scope) IS repaired; cohort in dir_a (outside
    # current scope) MUST NOT be rescanned or rewritten!
    repaired_ws = json.loads(cohort_ws.read_text(encoding="utf-8"))
    assert repaired_ws["participants"][0]["ancestry"]["sha256"] == new_b_sha
    assert cohort_a.read_bytes() == orig_cohort_a

    # Marker must record dir_a as having a pending cohort repair for old_b_sha -> new_b_sha.
    marker_after_2 = json.loads((state_dir / MARKER_FILENAME).read_text("utf-8"))
    pending = marker_after_2.get("pending_cohort_repairs", {})
    assert str(dir_a.resolve()) in pending
    assert pending[str(dir_a.resolve())][old_b_sha] == new_b_sha
    assert str(ws.resolve()) not in pending

    # Repeating config B still hits the lock-free fast path even while dir_a has pending repairs.
    assert (
        ensure_migrated(
            state_dir=state_dir,
            workspace_dir=ws,
            include_ambient_roots=False,
        )
        is None
    )

    # Run 3 (A -> B -> A): returning to config A sees the pending cohort repair
    # for dir_a, repairs cohort_a's SHA-256 binding, and clears dir_a's pending entry!
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"output_directory": str(dir_a)}
    )
    run3 = ensure_migrated(
        state_dir=state_dir,
        workspace_dir=ws,
        include_ambient_roots=False,
    )
    assert run3 is not None
    assert run3.rewritten == 1
    repaired_a = json.loads(cohort_a.read_text(encoding="utf-8"))
    assert repaired_a["participants"][0]["ancestry"]["sha256"] == new_b_sha

    marker_after_3 = json.loads((state_dir / MARKER_FILENAME).read_text("utf-8"))
    assert "pending_cohort_repairs" not in marker_after_3

    # Run 4: subsequent run of config A hits the lock-free fast path cleanly.
    assert (
        ensure_migrated(
            state_dir=state_dir,
            workspace_dir=ws,
            include_ambient_roots=False,
        )
        is None
    )

    # Run 5 (A -> B temporarily excluding A via temp_directory -> A):
    # A new legacy manifest in B2 rewrites under config B2 which also sets
    # temp_directory = dir_a. dir_a must NOT be walked during B2's run, yet
    # its pending_cohort_repairs entry MUST be kept so returning to A repairs it!
    dir_b2 = tmp_path / "config_b2"
    dir_b2.mkdir()
    manifest_b2 = dir_b2 / "sample_b2.manifest.json"
    manifest_b2.write_text(
        json.dumps(_manifest(_legacy_cmd("info:calculate-coverage"))), encoding="utf-8"
    )
    old_b2_sha = hashlib.sha256(manifest_b2.read_bytes()).hexdigest()
    cohort_a2 = dir_a / "cohort_a2.json"
    cohort_a2.write_text(
        json.dumps(_cohort_doc(manifest_b2, old_b2_sha)), encoding="utf-8"
    )
    orig_cohort_a2 = cohort_a2.read_bytes()

    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings",
        {"output_directory": str(dir_b2), "temp_directory": str(dir_a)},
    )
    run5 = ensure_migrated(
        state_dir=state_dir,
        workspace_dir=ws,
        include_ambient_roots=False,
    )
    assert run5 is not None
    assert (
        json.loads(manifest_b2.read_text(encoding="utf-8"))["command"] == "qc coverage"
    )
    new_b2_sha = hashlib.sha256(manifest_b2.read_bytes()).hexdigest()
    assert new_b2_sha != old_b2_sha

    # Excluded dir_a was NOT walked or modified during config B2's run.
    assert cohort_a2.read_bytes() == orig_cohort_a2

    # Pending cohort repair entry for dir_a MUST be retained despite B2's temp_directory exclusion!
    marker_after_5 = json.loads((state_dir / MARKER_FILENAME).read_text("utf-8"))
    pending_5 = marker_after_5.get("pending_cohort_repairs", {})
    assert str(dir_a.resolve()) in pending_5
    assert pending_5[str(dir_a.resolve())][old_b2_sha] == new_b2_sha

    # Repeating config B2 still hits the lock-free fast path cleanly.
    assert (
        ensure_migrated(
            state_dir=state_dir,
            workspace_dir=ws,
            include_ambient_roots=False,
        )
        is None
    )

    # Run 6: returning to config A (dir_a no longer excluded) repairs cohort_a2 and clears pending.
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"output_directory": str(dir_a)}
    )
    run6 = ensure_migrated(
        state_dir=state_dir,
        workspace_dir=ws,
        include_ambient_roots=False,
    )
    assert run6 is not None
    assert run6.rewritten == 1
    repaired_a2 = json.loads(cohort_a2.read_text(encoding="utf-8"))
    assert repaired_a2["participants"][0]["ancestry"]["sha256"] == new_b2_sha
    marker_after_6 = json.loads((state_dir / MARKER_FILENAME).read_text("utf-8"))
    pending_6 = marker_after_6.get("pending_cohort_repairs", {})
    assert str(dir_a.resolve()) not in pending_6
    # dir_b (still out of scope) keeps its pending entry for manifest_b2.
    assert str(dir_b.resolve()) in pending_6
    # Repeating config A hits the lock-free fast path cleanly.
    assert (
        ensure_migrated(
            state_dir=state_dir,
            workspace_dir=ws,
            include_ambient_roots=False,
        )
        is None
    )


def test_jobs_dir_ancestor_excludes_nested_locked_and_guarded_jobs_stores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0 (#2767): Passing --jobs-dir <workspace>/server must never rewrite a
    locked <workspace>/server/jobs store or any nested subdir holding owner.guard."""
    monkeypatch.setattr("wgsextract_cli.core.config.settings", {})

    ws = tmp_path / "ws"
    server_dir = ws / "server"
    canonical_jobs = server_dir / "jobs"
    nested_guarded = server_dir / "nested_jobs"
    for d in (canonical_jobs, nested_guarded):
        d.mkdir(parents=True)

    canonical_job_file = canonical_jobs / "job-canonical.json"
    nested_job_file = nested_guarded / "job-nested.json"
    top_manifest = server_dir / "top.manifest.json"

    canonical_job_file.write_text(
        json.dumps(
            _job_doc(
                "job-canonical",
                _legacy_op("info:coverage-sample"),
                _legacy_cmd("info:coverage-sample"),
            )
        ),
        encoding="utf-8",
    )
    nested_job_file.write_text(
        json.dumps(
            _job_doc(
                "job-nested",
                _legacy_op("info:coverage-sample"),
                _legacy_cmd("info:coverage-sample"),
            )
        ),
        encoding="utf-8",
    )
    top_manifest.write_text(
        json.dumps(_manifest(_legacy_cmd("info:calculate-coverage"))), encoding="utf-8"
    )
    (nested_guarded / "owner.guard").write_text("", encoding="utf-8")

    orig_canonical = canonical_job_file.read_bytes()
    orig_nested = nested_job_file.read_bytes()

    # Hold owner.guard on <workspace>/server/jobs while running migration with
    # --jobs-dir=<workspace>/server (its ancestor!).
    with exclusive_lock(canonical_jobs / "owner", timeout=0):
        summary = ensure_migrated(
            state_dir=ws,
            jobs_dir=server_dir,
            workspace_dir=ws,
            include_ambient_roots=False,
        )
        assert summary is not None
        # Both <workspace>/server/jobs and the nested guarded store MUST stay untouched.
        assert canonical_job_file.read_bytes() == orig_canonical
        assert nested_job_file.read_bytes() == orig_nested
        # Non-jobs manifest directly in server_dir is migrated safely.
        assert (
            json.loads(top_manifest.read_text(encoding="utf-8"))["command"]
            == "qc coverage"
        )


def test_absent_reserved_jobs_store_retained_in_excludes_if_created_during_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0 (#2767): Absent reserved jobs-store paths (<workspace>/server/jobs)
    must be resolved with strict=False and retained in exclusions even if created
    after snapshot / during the Pass 2 walk."""
    from wgsextract_cli.core._command_migration_rewrite import (
        _is_excluded,
        _resolved_excludes,
    )

    monkeypatch.setattr("wgsextract_cli.core.config.settings", {})

    ws = tmp_path / "ws"
    ws.mkdir()
    absent_ws_jobs = ws / "server" / "jobs"
    assert not absent_ws_jobs.exists()

    # 1. Unit check: _resolved_excludes retains absent reserved paths via strict=False.
    excluded = _resolved_excludes((), reserved_exclude_dirs=(absent_ws_jobs,))
    assert len(excluded) == 1
    assert _is_excluded(ws.resolve() / "server" / "jobs" / "late.json", excluded)

    # 2. End-to-end check: <workspace>/server/jobs is absent when ensure_migrated
    # starts with a custom jobs_dir, then appears mid-walk during Pass 2!
    custom_jobs = tmp_path / "custom_jobs"
    custom_jobs.mkdir()
    state_dir = tmp_path / "state"
    ws_manifest = ws / "ws.manifest.json"
    ws_manifest.write_text(
        json.dumps(_manifest(_legacy_cmd("info:calculate-coverage"))), encoding="utf-8"
    )

    late_job_file = absent_ws_jobs / "late-job.json"
    orig_late_bytes: bytes | None = None
    real_walk = os.walk

    def _racy_walk(top: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal orig_late_bytes
        if Path(top).resolve() == ws.resolve() and not absent_ws_jobs.exists():
            absent_ws_jobs.mkdir(parents=True, exist_ok=True)
            late_job_file.write_text(
                json.dumps(
                    _job_doc(
                        "late-job",
                        _legacy_op("info:coverage-sample"),
                        _legacy_cmd("info:coverage-sample"),
                    )
                ),
                encoding="utf-8",
            )
            orig_late_bytes = late_job_file.read_bytes()
        return real_walk(top, *args, **kwargs)

    monkeypatch.setattr(os, "walk", _racy_walk)

    summary = ensure_migrated(
        state_dir=state_dir,
        jobs_dir=custom_jobs,
        workspace_dir=ws,
        include_ambient_roots=False,
    )
    assert summary is not None
    assert orig_late_bytes is not None
    assert late_job_file.read_bytes() == orig_late_bytes
    assert (
        json.loads(ws_manifest.read_text(encoding="utf-8"))["command"] == "qc coverage"
    )


def test_isolated_config_ignores_ambient_user_and_machine_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 (#2767): --isolated --config must read ONLY the named TOML file's
    root/exclude settings without layering ambient user or machine-wide defaults."""
    ws = tmp_path / "ws"
    jobs_dir = ws / "server" / "jobs"
    jobs_dir.mkdir(parents=True)

    ambient_machine_out = tmp_path / "ambient_machine_out"
    ambient_user_out = tmp_path / "ambient_user_out"
    ambient_machine_out.mkdir()
    ambient_user_out.mkdir()

    machine_manifest = ambient_machine_out / "machine.manifest.json"
    user_manifest = ambient_user_out / "user.manifest.json"
    machine_manifest.write_text(
        json.dumps(_manifest(_legacy_cmd("info:calculate-coverage"))), encoding="utf-8"
    )
    user_manifest.write_text(
        json.dumps(_manifest(_legacy_cmd("info:calculate-coverage"))), encoding="utf-8"
    )
    orig_machine = machine_manifest.read_bytes()
    orig_user = user_manifest.read_bytes()

    machine_cfg = tmp_path / "etc_wgsextract" / "config.toml"
    machine_cfg.parent.mkdir(parents=True)
    machine_cfg.write_text(
        f'output_directory = "{ambient_machine_out.as_posix()}"\n', encoding="utf-8"
    )

    user_cfg = tmp_path / "xdg_config" / "wgsextract" / "config.toml"
    user_cfg.parent.mkdir(parents=True)
    user_cfg.write_text(
        f'output_directory = "{ambient_user_out.as_posix()}"\n', encoding="utf-8"
    )

    # Explicit isolated config omits output_directory entirely.
    explicit_cfg = ws / "isolated.toml"
    explicit_cfg.write_text("# omits output_directory\n", encoding="utf-8")

    # 1. In-process test with mocked machine_install() returning machine_cfg.
    class _FakeMachineInstall:
        config_path = machine_cfg

    monkeypatch.setattr(
        "wgsextract_cli.core.install_record.machine_install",
        lambda: _FakeMachineInstall(),
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))

    rc = command_migration._cli_main(
        [
            "--isolated",
            "--state-dir",
            str(ws),
            "--jobs-dir",
            str(jobs_dir),
            "--workspace-dir",
            str(ws),
            "--config",
            str(explicit_cfg),
        ]
    )
    assert rc == 0
    assert machine_manifest.read_bytes() == orig_machine
    assert user_manifest.read_bytes() == orig_user

    # 2. Subprocess test verifying ambient XDG user config is not layered.
    env = {
        **os.environ,
        "XDG_CONFIG_HOME": str(tmp_path / "xdg_config"),
        "HOME": str(tmp_path / "fake_home"),
    }
    res = subprocess.run(
        [
            sys.executable,
            "-m",
            "wgsextract_cli.core.command_migration",
            "--isolated",
            "--state-dir",
            str(tmp_path / "state2"),
            "--jobs-dir",
            str(jobs_dir),
            "--workspace-dir",
            str(ws),
            "--config",
            str(explicit_cfg),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert user_manifest.read_bytes() == orig_user


def test_is_excluded_preserves_case_for_sibling_directories(
    tmp_path: Path,
) -> None:
    """P1 (#2767): Exclusion matching must compare path components case-sensitively
    so excluding Ref never suppresses sibling ref (even with WindowsPath objects)."""
    from pathlib import PureWindowsPath

    from wgsextract_cli.core._command_migration_rewrite import _is_excluded

    win_excluded = (PureWindowsPath(r"C:\data\Ref"),)
    assert _is_excluded(PureWindowsPath(r"C:\data\Ref"), win_excluded)
    assert _is_excluded(PureWindowsPath(r"C:\data\Ref\sub\a.json"), win_excluded)
    assert not _is_excluded(PureWindowsPath(r"C:\data\ref"), win_excluded)
    assert not _is_excluded(PureWindowsPath(r"C:\data\ref\sub\a.json"), win_excluded)

    # On case-sensitive filesystems, also verify end-to-end migrate_paths behavior.
    upper_dir = tmp_path / "Ref"
    lower_dir = tmp_path / "ref"
    upper_dir.mkdir()
    lower_dir.mkdir(exist_ok=True)
    if upper_dir.stat().st_ino != lower_dir.stat().st_ino:
        upper_manifest = upper_dir / "upper.manifest.json"
        lower_manifest = lower_dir / "lower.manifest.json"
        upper_manifest.write_text(
            json.dumps(_manifest(_legacy_cmd("info:calculate-coverage"))),
            encoding="utf-8",
        )
        lower_manifest.write_text(
            json.dumps(_manifest(_legacy_cmd("info:calculate-coverage"))),
            encoding="utf-8",
        )
        orig_upper = upper_manifest.read_bytes()

        summary = command_migration.migrate_paths([tmp_path], exclude_dirs=[upper_dir])
        assert summary.rewritten == 1
        assert upper_manifest.read_bytes() == orig_upper
        assert (
            json.loads(lower_manifest.read_text(encoding="utf-8"))["command"]
            == "qc coverage"
        )


def test_rewritten_by_path_preserves_case_for_cohort_bindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 (#2767): rewritten_by_path must key by exact case-preserving path
    components so a cohort referencing untouched Ref/manifest.json NEVER
    receives rewritten ref/manifest.json's digest (even with WindowsPath folding)."""
    from pathlib import PureWindowsPath

    from wgsextract_cli.core import _command_migration_rewrite as rewrite_mod

    class _CaseFoldingWindowsPath(PureWindowsPath):
        def expanduser(self) -> _CaseFoldingWindowsPath:
            return self

        def resolve(self, strict: bool = False) -> _CaseFoldingWindowsPath:
            return self

    upper_win = _CaseFoldingWindowsPath(r"C:\data\Ref\manifest.json")
    lower_win = _CaseFoldingWindowsPath(r"C:\data\ref\manifest.json")
    # Confirm PureWindowsPath itself folds case (proving Path keys would collide!).
    assert upper_win == lower_win
    assert hash(upper_win) == hash(lower_win)

    old_sha = "a" * 64
    new_sha = "b" * 64
    rewritten_by_path = {rewrite_mod._path_parts(lower_win): (old_sha, new_sha)}

    monkeypatch.setattr(rewrite_mod, "Path", _CaseFoldingWindowsPath)
    cohort_path = _CaseFoldingWindowsPath(r"C:\data\cohort.json")

    untouched_doc: dict[str, Any] = {
        "schema": "wgsextract.cohort/1",
        "cohort": "case-test",
        "participants": [
            {
                "id": "S_UPPER",
                "ancestry": {"path": r"Ref\manifest.json", "sha256": old_sha},
            }
        ],
    }
    assert rewrite_mod._rewrite_cohort_bindings(
        cohort_path,  # type: ignore[arg-type]
        untouched_doc,
        rewritten_by_path,
        prior_digests={},
    ) == (False, False)
    assert untouched_doc["participants"][0]["ancestry"]["sha256"] == old_sha

    rewritten_doc: dict[str, Any] = {
        "schema": "wgsextract.cohort/1",
        "cohort": "case-test",
        "participants": [
            {
                "id": "S_LOWER",
                "ancestry": {"path": r"ref\manifest.json", "sha256": old_sha},
            }
        ],
    }
    assert rewrite_mod._rewrite_cohort_bindings(
        cohort_path,  # type: ignore[arg-type]
        rewritten_doc,
        rewritten_by_path,
        prior_digests={},
    ) == (True, False)
    assert rewritten_doc["participants"][0]["ancestry"]["sha256"] == new_sha

    # End-to-end check on case-sensitive volumes: Ref excluded, ref rewritten,
    # both starting with identical content/SHA.
    monkeypatch.undo()
    upper_dir = tmp_path / "Ref"
    lower_dir = tmp_path / "ref"
    upper_dir.mkdir()
    lower_dir.mkdir(exist_ok=True)
    if upper_dir.stat().st_ino != lower_dir.stat().st_ino:
        raw_manifest = json.dumps(_manifest(_legacy_cmd("info:calculate-coverage")))
        upper_manifest = upper_dir / "manifest.json"
        lower_manifest = lower_dir / "manifest.json"
        upper_manifest.write_text(raw_manifest, encoding="utf-8")
        lower_manifest.write_text(raw_manifest, encoding="utf-8")
        orig_sha = hashlib.sha256(upper_manifest.read_bytes()).hexdigest()

        cohort_file = tmp_path / "cohort.json"
        cohort_file.write_text(
            json.dumps(
                {
                    "schema": "wgsextract.cohort/1",
                    "cohort": "e2e-case",
                    "participants": [
                        {
                            "id": "S_UPPER",
                            "ancestry": {
                                "path": str(upper_manifest),
                                "sha256": orig_sha,
                            },
                        },
                        {
                            "id": "S_LOWER",
                            "ancestry": {
                                "path": str(lower_manifest),
                                "sha256": orig_sha,
                            },
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

        command_migration.migrate_paths([tmp_path], exclude_dirs=[upper_dir])
        updated_lower_sha = hashlib.sha256(lower_manifest.read_bytes()).hexdigest()
        assert updated_lower_sha != orig_sha
        updated_cohort = json.loads(cohort_file.read_text(encoding="utf-8"))
        assert updated_cohort["participants"][0]["ancestry"]["sha256"] == orig_sha
        assert (
            updated_cohort["participants"][1]["ancestry"]["sha256"] == updated_lower_sha
        )


def test_read_isolated_config_and_marker_reject_symlinks_and_fifos(
    tmp_path: Path,
) -> None:
    """P1 (#2767): _read_isolated_config_values and _read_marker must reject
    symlinks and non-regular files (including FIFOs on Unix) without blocking."""
    linked_outdir = tmp_path / "linked_outdir"
    linked_outdir.mkdir()
    linked_manifest = linked_outdir / "legacy.manifest.json"
    linked_manifest.write_text(
        json.dumps(_manifest(_legacy_cmd("info:calculate-coverage"))), encoding="utf-8"
    )

    real_cfg = tmp_path / "real-config.toml"
    real_cfg.write_text(
        f'output_directory = "{linked_outdir.as_posix()}"\n', encoding="utf-8"
    )
    real_marker = tmp_path / MARKER_FILENAME
    marker_payload = {
        "schema": command_migration.MARKER_SCHEMA,
        "version": command_migration.MIGRATION_VERSION,
        "migrated_roots": [str(tmp_path)],
    }
    real_marker.write_text(json.dumps(marker_payload), encoding="utf-8")

    # Sanity check: regular files are read normally.
    assert command_migration._read_isolated_config_values(real_cfg) == {
        "output_directory": linked_outdir.as_posix()
    }
    assert command_migration._read_marker(real_marker) == marker_payload

    # Non-regular directory paths are rejected.
    assert command_migration._read_isolated_config_values(tmp_path) == {}
    with pytest.raises(command_migration.UnreadableMarkerError):
        command_migration._read_marker(tmp_path)

    # Symlinks to regular config/marker files must be rejected without following.
    cfg_symlink = tmp_path / "symlink-config.toml"
    marker_symlink = tmp_path / "symlink-marker.json"
    try:
        cfg_symlink.symlink_to(real_cfg)
        marker_symlink.symlink_to(real_marker)
    except (OSError, NotImplementedError):
        symlinks_supported = False
    else:
        symlinks_supported = True

    if symlinks_supported:
        assert command_migration._read_isolated_config_values(cfg_symlink) == {}
        with pytest.raises(command_migration.UnreadableMarkerError):
            command_migration._read_marker(marker_symlink)

        # Isolated CLI invocation with a symlinked config must not read linked_outdir.
        iso_state = tmp_path / "iso_state"
        iso_jobs = iso_state / "server" / "jobs"
        iso_jobs.mkdir(parents=True)
        rc = command_migration._cli_main(
            [
                "--isolated",
                "--state-dir",
                str(iso_state),
                "--jobs-dir",
                str(iso_jobs),
                "--config",
                str(cfg_symlink),
            ]
        )
        assert rc == 0
        assert json.loads(linked_manifest.read_text(encoding="utf-8"))[
            "command"
        ] == _legacy_cmd("info:calculate-coverage")

    # On Unix, FIFOs (named pipes with no writer) must be rejected without blocking.
    if hasattr(os, "mkfifo"):
        fifo_cfg = tmp_path / "fifo-config.toml"
        fifo_marker = tmp_path / "fifo-marker.json"
        os.mkfifo(fifo_cfg, 0o600)
        os.mkfifo(fifo_marker, 0o600)
        fifo_cfg_link = tmp_path / "fifo-config-link.toml"
        fifo_cfg_link.symlink_to(fifo_cfg)

        started = time.monotonic()
        assert command_migration._read_isolated_config_values(fifo_cfg) == {}
        assert command_migration._read_isolated_config_values(fifo_cfg_link) == {}
        with pytest.raises(command_migration.UnreadableMarkerError):
            command_migration._read_marker(fifo_marker)

        # Also verify _cli_main --isolated with a FIFO config does not block.
        fifo_state = tmp_path / "fifo_state"
        fifo_jobs = fifo_state / "server" / "jobs"
        fifo_jobs.mkdir(parents=True)
        rc = command_migration._cli_main(
            [
                "--isolated",
                "--state-dir",
                str(fifo_state),
                "--jobs-dir",
                str(fifo_jobs),
                "--config",
                str(fifo_cfg),
            ]
        )
        elapsed = time.monotonic() - started
        assert rc == 0
        assert elapsed < 2.0, f"FIFO rejection took too long ({elapsed:.2f}s)"


def test_guarded_top_level_extra_root_skipped_without_rewriting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#2767: Passing another daemon's custom jobs store (with top-level owner.guard)
    as an extra_root must skip it cleanly without rewriting it unlocked."""
    monkeypatch.setattr("wgsextract_cli.core.config.settings", {})

    state_dir = tmp_path / "state"
    own_jobs = state_dir / "server" / "jobs"
    own_jobs.mkdir(parents=True)
    own_job = own_jobs / "job-own.json"
    own_job.write_text(
        json.dumps(
            _job_doc(
                "job-own",
                _legacy_op("info:coverage-sample"),
                _legacy_cmd("info:coverage-sample"),
            )
        ),
        encoding="utf-8",
    )

    other_jobs = tmp_path / "other_daemon_jobs"
    other_jobs.mkdir()
    (other_jobs / "owner.guard").write_text("", encoding="utf-8")
    other_job = other_jobs / "job-other.json"
    other_job.write_text(
        json.dumps(
            _job_doc(
                "job-other",
                _legacy_op("info:coverage-sample"),
                _legacy_cmd("info:coverage-sample"),
            )
        ),
        encoding="utf-8",
    )
    orig_other = other_job.read_bytes()

    normal_extra = tmp_path / "normal_extra"
    normal_extra.mkdir()
    normal_manifest = normal_extra / "sample.manifest.json"
    normal_manifest.write_text(
        json.dumps(_manifest(_legacy_cmd("info:calculate-coverage"))), encoding="utf-8"
    )

    summary = ensure_migrated(
        state_dir=state_dir,
        jobs_dir=own_jobs,
        extra_roots=(other_jobs, normal_extra),
        include_ambient_roots=False,
    )
    assert summary is not None
    # Active jobs store and normal extra root are migrated.
    assert json.loads(own_job.read_text(encoding="utf-8"))["op"] == "qc/coverage"
    assert (
        json.loads(normal_manifest.read_text(encoding="utf-8"))["command"]
        == "qc coverage"
    )
    # Other daemon's guarded store is untouched, recorded in skipped_roots, and NOT marked migrated.
    assert other_job.read_bytes() == orig_other
    assert str(other_jobs.resolve()) in summary.skipped_roots
    marker_doc = json.loads((state_dir / MARKER_FILENAME).read_text(encoding="utf-8"))
    assert str(other_jobs.resolve()) not in marker_doc["migrated_roots"]

    # CLI --isolated --extra-root pointing to a guarded store also skips safely and warns.
    cli_state = tmp_path / "cli_state"
    cli_jobs = cli_state / "server" / "jobs"
    cli_jobs.mkdir(parents=True)
    rc = command_migration._cli_main(
        [
            "--isolated",
            "--state-dir",
            str(cli_state),
            "--jobs-dir",
            str(cli_jobs),
            "--extra-root",
            str(other_jobs),
        ]
    )
    assert rc == 0
    assert other_job.read_bytes() == orig_other
    assert str(other_jobs.resolve()) in capsys.readouterr().err


def test_pending_cohort_repairs_retained_on_write_failure_until_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2767: If cohort repair skips/fails for an in-scope root (e.g. read-only
    cohort file/dir), pending_cohort_repairs must stay in the marker so the next
    startup after permissions are restored completes the repair and clears it."""
    monkeypatch.setattr("wgsextract_cli.core.config.settings", {})

    state_dir = tmp_path / "state"
    jobs_dir = state_dir / "server" / "jobs"
    jobs_dir.mkdir(parents=True)

    root_a = tmp_path / "root_a"
    cohort_dir = root_a / "cohorts"
    cohort_dir.mkdir(parents=True)

    root_b = tmp_path / "root_b"
    root_b.mkdir()
    manifest_b = root_b / "ancestry.manifest.json"
    manifest_b.write_text(
        json.dumps(_manifest(_legacy_cmd("info:calculate-coverage"))), encoding="utf-8"
    )
    old_sha = hashlib.sha256(manifest_b.read_bytes()).hexdigest()

    cohort_file = cohort_dir / "study.cohort.json"
    cohort_file.write_text(
        json.dumps(
            {
                "schema": "wgsextract.cohort/1",
                "cohort": "retry-test",
                "participants": [
                    {
                        "id": "S1",
                        "ancestry": {"path": str(manifest_b), "sha256": old_sha},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # 1. Isolated run on A records A as migrated.
    run1 = ensure_migrated(
        state_dir=state_dir,
        jobs_dir=jobs_dir,
        extra_roots=(root_a,),
        include_ambient_roots=False,
    )
    assert run1 is not None

    # 2. Isolated run on B rewrites manifest_b and queues pending cohort repair for A.
    run2 = ensure_migrated(
        state_dir=state_dir,
        jobs_dir=jobs_dir,
        extra_roots=(root_b,),
        include_ambient_roots=False,
    )
    assert run2 is not None
    assert run2.rewritten == 1
    new_sha = hashlib.sha256(manifest_b.read_bytes()).hexdigest()
    assert new_sha != old_sha

    resolved_a = str(root_a.resolve())
    marker_after_b = json.loads(
        (state_dir / MARKER_FILENAME).read_text(encoding="utf-8")
    )
    assert marker_after_b["pending_cohort_repairs"][resolved_a][old_sha] == new_sha

    # 3. Make cohort read-only and return to A: repair skips and MUST retain pending entry.
    os.chmod(cohort_file, 0o444)
    made_dir_ro = False
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
        os.chmod(cohort_dir, 0o555)
        made_dir_ro = True
    try:
        run3 = ensure_migrated(
            state_dir=state_dir,
            jobs_dir=jobs_dir,
            extra_roots=(root_a,),
            include_ambient_roots=False,
        )
        assert run3 is not None
        assert run3.skipped >= 1
        assert (
            json.loads(cohort_file.read_text(encoding="utf-8"))["participants"][0][
                "ancestry"
            ]["sha256"]
            == old_sha
        )
        marker_after_fail = json.loads(
            (state_dir / MARKER_FILENAME).read_text(encoding="utf-8")
        )
        assert (
            marker_after_fail["pending_cohort_repairs"][resolved_a][old_sha] == new_sha
        )
    finally:
        if made_dir_ro:
            os.chmod(cohort_dir, 0o755)
        os.chmod(cohort_file, 0o644)

    # 4. Once permissions are restored, next startup repairs cohort SHA and clears pending entry.
    run4 = ensure_migrated(
        state_dir=state_dir,
        jobs_dir=jobs_dir,
        extra_roots=(root_a,),
        include_ambient_roots=False,
    )
    assert run4 is not None
    assert run4.rewritten == 1
    assert run4.skipped == 0
    assert (
        json.loads(cohort_file.read_text(encoding="utf-8"))["participants"][0][
            "ancestry"
        ]["sha256"]
        == new_sha
    )
    marker_after_fix = json.loads(
        (state_dir / MARKER_FILENAME).read_text(encoding="utf-8")
    )
    assert resolved_a not in marker_after_fix.get("pending_cohort_repairs", {})

    # 5. Subsequent startup takes the lock-free fast path.
    assert (
        ensure_migrated(
            state_dir=state_dir,
            jobs_dir=jobs_dir,
            extra_roots=(root_a,),
            include_ambient_roots=False,
        )
        is None
    )


def test_cli_exclude_dir_flag_honored_in_isolated_mode(tmp_path: Path) -> None:
    """#2767: --exclude-dir excludes inherited reference/temp dirs inside the
    workspace while --extra-root migrates inherited external roots."""
    ws = tmp_path / "ws"
    jobs_dir = ws / "server" / "jobs"
    ws_refs = ws / "refs"
    ws_tmp = ws / "tmp"
    ws_data = ws / "data"
    ext_mg = tmp_path / "ext_mygenomes"
    ext_out = tmp_path / "ext_out"
    for d in (jobs_dir, ws_refs, ws_tmp, ws_data, ext_mg, ext_out):
        d.mkdir(parents=True)

    ref_manifest = ws_refs / "ref.manifest.json"
    tmp_manifest = ws_tmp / "tmp.manifest.json"
    ws_manifest = ws_data / "ok.manifest.json"
    mg_manifest = ext_mg / "mg.manifest.json"
    out_manifest = ext_out / "out.manifest.json"
    payload = json.dumps(_manifest(_legacy_cmd("info:calculate-coverage")))
    for path in (ref_manifest, tmp_manifest, ws_manifest, mg_manifest, out_manifest):
        path.write_text(payload, encoding="utf-8")

    orig_ref = ref_manifest.read_bytes()
    orig_tmp = tmp_manifest.read_bytes()

    rc = command_migration._cli_main(
        [
            "--isolated",
            "--state-dir",
            str(ws),
            "--jobs-dir",
            str(jobs_dir),
            "--workspace-dir",
            str(ws),
            "--extra-root",
            str(ext_mg),
            "--extra-root",
            str(ext_out),
            "--exclude-dir",
            str(ws_refs),
            "--exclude-dir",
            str(ws_tmp),
        ]
    )
    assert rc == 0
    assert ref_manifest.read_bytes() == orig_ref
    assert tmp_manifest.read_bytes() == orig_tmp
    for migrated in (ws_manifest, mg_manifest, out_manifest):
        assert (
            json.loads(migrated.read_text(encoding="utf-8"))["command"] == "qc coverage"
        )


def test_nested_custom_jobs_dir_inside_canonical_jobs_store_migrates_in_pass1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2767: --workspace-dir /ws --jobs-dir /ws/server/jobs/profile-a must migrate
    profile-a in Pass 1 under its own owner.guard without letting the reserved
    ancestor /ws/server/jobs exclude it, while keeping sibling jobs directly in
    /ws/server/jobs untouched."""
    monkeypatch.setattr("wgsextract_cli.core.config.settings", {})

    ws = tmp_path / "ws"
    canonical_jobs = ws / "server" / "jobs"
    nested_profile_jobs = canonical_jobs / "profile-a"
    nested_profile_jobs.mkdir(parents=True)

    sibling_job = canonical_jobs / "job-sibling.json"
    profile_job = nested_profile_jobs / "job-profile-a.json"
    ws_manifest = ws / "sample.manifest.json"

    sibling_job.write_text(
        json.dumps(
            _job_doc(
                "job-sibling",
                _legacy_op("info:coverage-sample"),
                _legacy_cmd("info:coverage-sample"),
            )
        ),
        encoding="utf-8",
    )
    profile_job.write_text(
        json.dumps(
            _job_doc(
                "job-profile-a",
                _legacy_op("info:coverage-sample"),
                _legacy_cmd("info:coverage-sample"),
            )
        ),
        encoding="utf-8",
    )
    ws_manifest.write_text(
        json.dumps(_manifest(_legacy_cmd("info:calculate-coverage"))), encoding="utf-8"
    )
    orig_sibling = sibling_job.read_bytes()

    # Hold owner.guard on the parent canonical /ws/server/jobs store to prove it
    # is never touched in either Pass 1 or Pass 2.
    with exclusive_lock(canonical_jobs / "owner", timeout=0):
        summary = ensure_migrated(
            state_dir=ws,
            jobs_dir=nested_profile_jobs,
            workspace_dir=ws,
            include_ambient_roots=False,
        )
    assert summary is not None
    migrated_profile = json.loads(profile_job.read_text(encoding="utf-8"))
    assert migrated_profile["op"] == "qc/coverage"
    assert migrated_profile["result"]["command"] == "qc coverage"
    assert sibling_job.read_bytes() == orig_sibling
    assert (
        json.loads(ws_manifest.read_text(encoding="utf-8"))["command"] == "qc coverage"
    )
    marker_doc = json.loads((ws / MARKER_FILENAME).read_text(encoding="utf-8"))
    assert str(nested_profile_jobs.resolve()) in marker_doc["migrated_roots"]


def test_pending_cohort_repair_retained_on_corrupt_cohort_and_unreadable_target(
    tmp_path: Path,
) -> None:
    """#2767: pending_cohort_repairs must NOT be discarded when a cohort JSON
    fails to parse or a referenced result file cannot be read during repair."""
    state_dir = tmp_path / "state"
    jobs_dir = state_dir / "server" / "jobs"
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    for d in (jobs_dir, root_a, root_b):
        d.mkdir(parents=True)

    target_manifest = root_b / "sample.result.json"
    target_manifest.write_text(
        json.dumps(_manifest(_legacy_cmd("info:calculate-coverage"))), encoding="utf-8"
    )
    old_sha = hashlib.sha256(target_manifest.read_bytes()).hexdigest()

    cohort_file = root_a / "family.cohort.json"
    valid_cohort_text = json.dumps(
        {
            "schema": "wgsextract.cohort/1",
            "participants": [
                {
                    "id": "p1",
                    "ancestry": {
                        "path": str(target_manifest),
                        "sha256": old_sha,
                    },
                }
            ],
        },
        indent=2,
    )
    cohort_file.write_text(valid_cohort_text, encoding="utf-8")

    # 1. Migrate root_a first so root_a is recorded as migrated.
    assert (
        ensure_migrated(
            state_dir=state_dir,
            jobs_dir=jobs_dir,
            extra_roots=(root_a,),
            include_ambient_roots=False,
        )
        is not None
    )

    # 2. Migrate root_b (isolated) -> rewrites target_manifest & records pending repair for root_a.
    assert (
        ensure_migrated(
            state_dir=state_dir,
            jobs_dir=jobs_dir,
            extra_roots=(root_b,),
            include_ambient_roots=False,
        )
        is not None
    )
    new_sha = hashlib.sha256(target_manifest.read_bytes()).hexdigest()
    assert new_sha != old_sha
    resolved_a = str(root_a.resolve())
    marker_after_b = json.loads(
        (state_dir / MARKER_FILENAME).read_text(encoding="utf-8")
    )
    assert marker_after_b["pending_cohort_repairs"][resolved_a][old_sha] == new_sha

    # 3a. Temporarily corrupt cohort JSON (still contains cohort schema marker) -> pending must remain.
    cohort_file.write_text(
        '{"schema": "wgsextract.cohort/1", "participants": [', encoding="utf-8"
    )
    run_corrupt = ensure_migrated(
        state_dir=state_dir,
        jobs_dir=jobs_dir,
        extra_roots=(root_a,),
        include_ambient_roots=False,
    )
    assert run_corrupt is not None
    assert run_corrupt.skipped >= 1
    marker_after_corrupt = json.loads(
        (state_dir / MARKER_FILENAME).read_text(encoding="utf-8")
    )
    assert (
        marker_after_corrupt["pending_cohort_repairs"][resolved_a][old_sha] == new_sha
    )

    # 3b. Restore valid cohort JSON, but make referenced target_manifest temporarily unavailable -> pending must remain.
    cohort_file.write_text(valid_cohort_text, encoding="utf-8")
    stashed_manifest = root_b / "sample.result.json.stashed"
    target_manifest.rename(stashed_manifest)
    try:
        run_unreadable = ensure_migrated(
            state_dir=state_dir,
            jobs_dir=jobs_dir,
            extra_roots=(root_a,),
            include_ambient_roots=False,
        )
    finally:
        stashed_manifest.rename(target_manifest)
    assert run_unreadable is not None
    assert run_unreadable.skipped >= 1
    marker_after_unreadable = json.loads(
        (state_dir / MARKER_FILENAME).read_text(encoding="utf-8")
    )
    assert (
        marker_after_unreadable["pending_cohort_repairs"][resolved_a][old_sha]
        == new_sha
    )

    # 4. Once both cohort JSON and target_manifest are readable, retry succeeds and clears pending entry.
    run_ok = ensure_migrated(
        state_dir=state_dir,
        jobs_dir=jobs_dir,
        extra_roots=(root_a,),
        include_ambient_roots=False,
    )
    assert run_ok is not None
    assert run_ok.rewritten == 1
    assert run_ok.skipped == 0
    assert (
        json.loads(cohort_file.read_text(encoding="utf-8"))["participants"][0][
            "ancestry"
        ]["sha256"]
        == new_sha
    )
    marker_after_ok = json.loads(
        (state_dir / MARKER_FILENAME).read_text(encoding="utf-8")
    )
    assert resolved_a not in marker_after_ok.get("pending_cohort_repairs", {})


def test_2181_migrated_data_and_ref_status_jobs_pass_server_path_guard(
    tmp_path: Path,
) -> None:
    """#2181 P1: migrated job records with serialized default fields pass server validation."""
    from wgsextract_cli.server.operation_specs import find_spec as find
    from wgsextract_cli.server.path_guard import params_from_json

    assert command_migration.MIGRATION_VERSION == 16

    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    lib = tmp_path / "reflib"
    lib.mkdir()

    legacy_jobs = {
        "gnomad_check.json": (
            _legacy_op("ref:gnomad"),
            {
                "release": "4.1",
                "threads": 4,
                "download": False,
                "delete": False,
                "ref": str(lib),
                "network": "off",
                "allow_large_download": False,
            },
            "data/check",
        ),
        "acmg_check.json": (
            _legacy_op("ref:acmg-data"),
            {
                "download": False,
                "chromosomes": "chr22",
                "sa_dir": None,
                "spliceai_file": None,
                "ensembl_release": "116",
                "site_data": None,
                "dry_run": False,
                "threads": 4,
                "ref": str(lib),
            },
            "data/check",
        ),
        "ybrowse_remove.json": (
            _legacy_op("ref:ybrowse"),
            {
                "delete": True,
                "snapshot": None,
                "grch37": False,
                "chain": None,
                "ref": str(lib),
            },
            "data/remove",
        ),
        "regulatory_check.json": (
            _legacy_op("ref:regulatory"),
            {
                "source": "screen",
                "build": "hg38",
                "download": False,
                "bed": None,
                "ref": str(lib),
            },
            "data/check",
        ),
        "imputation_remove.json": (
            _legacy_op("ref:imputation"),
            {
                "delete": True,
                "chromosomes": "chr20",
                "threads": 4,
                "ref": str(lib),
            },
            "data/remove",
        ),
        "bootstrap_get.json": (
            _legacy_op("ref:bootstrap"),
            {
                "ref": str(lib),
                "save_config": False,
            },
            "data/get",
        ),
        "status_verify_clinvar.json": (
            "ref/status",
            {
                "ref": str(lib),
                "input": None,
                "mygenomes_library": None,
                "annotation_vcf": None,
                "inventory_only": False,
                "verify_resource": "clinvar",
                "resource_build": "hg38",
                "resource_release": None,
            },
            "data/check",
        ),
        "status_verify_aadr.json": (
            "ref/status",
            {
                "ref": str(lib),
                "input": None,
                "mygenomes_library": None,
                "annotation_vcf": None,
                "inventory_only": True,
                "verify_resource": "aadr",
                "resource_build": "hg38",
                "resource_release": None,
            },
            "data/check",
        ),
        "status_ordinary.json": (
            "ref/status",
            {
                "ref": str(lib),
                "input": None,
                "mygenomes_library": None,
                "annotation_vcf": None,
                "inventory_only": True,
                "verify_resource": None,
                "resource_build": "hg38",
                "resource_release": None,
            },
            "ref/status",
        ),
    }

    for filename, (old_op, params, _) in legacy_jobs.items():
        (jobs_dir / filename).write_text(
            json.dumps(
                {
                    "schema": "wgsextract.job/1",
                    "id": filename.removesuffix(".json"),
                    "op": old_op,
                    "params": params,
                    "status": "succeeded",
                }
            ),
            encoding="utf-8",
        )

    summary = command_migration.migrate_paths([jobs_dir])
    assert summary.rewritten == len(legacy_jobs)

    for filename, (_, _, expected_op) in legacy_jobs.items():
        doc = json.loads((jobs_dir / filename).read_text(encoding="utf-8"))
        assert doc["op"] == expected_op, (filename, doc)
        # Every migrated job record must be accepted by server path_guard validation.
        params_from_json(find(doc["op"]), doc["params"])

    # Spot-check retired fields were stripped cleanly.
    ordinary = json.loads(
        (jobs_dir / "status_ordinary.json").read_text(encoding="utf-8")
    )
    assert not (
        {"verify_resource", "resource_build", "resource_release"}
        & set(ordinary["params"])
    )
    aadr = json.loads(
        (jobs_dir / "status_verify_aadr.json").read_text(encoding="utf-8")
    )
    assert aadr["params"] == {"dataset": "aadr", "ref": str(lib)}


def test_2181_migration_data_field_allowlists_match_api_specs() -> None:
    """Keep core migration field allowlists in lockstep with api._specs.data."""
    from wgsextract_cli.api._params import param_fields
    from wgsextract_cli.api._specs.data import (
        _BUILD_DATASETS_CHECK,
        _BUILD_DATASETS_GET,
        _BUILD_DATASETS_REMOVE,
        DataCheckParams,
        DataGetParams,
        DataRemoveParams,
    )
    from wgsextract_cli.api._specs.ref import RefStatusParams
    from wgsextract_cli.core import _command_migration_rewrite as rewrite

    assert rewrite._DATA_VERB_FIELDS["get"] == {
        f.name for f in param_fields(DataGetParams)
    }
    assert rewrite._DATA_VERB_FIELDS["check"] == {
        f.name for f in param_fields(DataCheckParams)
    }
    assert rewrite._DATA_VERB_FIELDS["remove"] == {
        f.name for f in param_fields(DataRemoveParams)
    }
    assert rewrite._DATA_JOB_LOCAL_ONLY_FIELDS == {
        f.name for f in param_fields(DataGetParams) if f.spec.local_only
    }
    assert rewrite._DATA_BUILD_DATASETS == {
        "get": _BUILD_DATASETS_GET,
        "check": _BUILD_DATASETS_CHECK,
        "remove": _BUILD_DATASETS_REMOVE,
    }
    assert not (
        rewrite._RETIRED_REF_STATUS_FIELDS
        & {f.name for f in param_fields(RefStatusParams)}
    )


def test_2181_workflow_step_journal_migrates_ref_status_verify_resource(
    tmp_path: Path,
) -> None:
    """#2181 P1: workflow argv steps with ref status --verify-resource migrate to data check."""
    from wgsextract_cli.core import _command_migration_rewrite as rewrite
    from wgsextract_cli.core.step_documents import SCHEMA as STEPS_SCHEMA
    from wgsextract_cli.core.step_documents import step_key

    clinvar_params = {
        "command": [
            "ref",
            "status",
            "--verify-resource",
            "clinvar",
            "--resource-build",
            "hg38",
            "--ref",
            "/lib",
            "--inventory-only",
        ]
    }
    gnomad_params = {
        "command": [
            "ref",
            "status",
            "--verify-resource=gnomad",
            "--resource-release=4.1",
            "--resource-build=hg38",
        ]
    }
    aadr_params = {
        "command": [
            "ref",
            "status",
            "--verify-resource",
            "aadr",
            "--resource-build",
            "hg38",
        ]
    }
    ordinary_params = {
        "command": ["ref", "status", "--ref", "/lib", "--inventory-only"]
    }
    tools: dict[str, str] = {}
    journal = tmp_path / "workflow.steps.json"
    journal.write_text(
        json.dumps(
            {
                "schema": STEPS_SCHEMA,
                "workflow": "workflow run",
                "steps": {
                    "verify_clinvar": {
                        "status": "complete",
                        "version": 1,
                        "tools": tools,
                        "params": clinvar_params,
                        "key": step_key(
                            "workflow run", "verify_clinvar", 1, clinvar_params, tools
                        ),
                    },
                    "verify_gnomad": {
                        "status": "complete",
                        "version": 1,
                        "tools": tools,
                        "params": gnomad_params,
                        "key": step_key(
                            "workflow run", "verify_gnomad", 1, gnomad_params, tools
                        ),
                    },
                    "verify_aadr": {
                        "status": "complete",
                        "version": 1,
                        "tools": tools,
                        "params": aadr_params,
                        "key": step_key(
                            "workflow run", "verify_aadr", 1, aadr_params, tools
                        ),
                    },
                    "plain_status": {
                        "status": "complete",
                        "version": 1,
                        "tools": tools,
                        "params": ordinary_params,
                        "key": step_key(
                            "workflow run", "plain_status", 1, ordinary_params, tools
                        ),
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    summary = command_migration.migrate_paths([tmp_path])
    assert summary.rewritten == 1

    migrated = json.loads(journal.read_text(encoding="utf-8"))
    steps = migrated["steps"]
    assert steps["verify_clinvar"]["params"]["command"] == [
        "data",
        "check",
        "clinvar",
        "--build",
        "hg38",
        "--ref",
        "/lib",
    ]
    assert steps["verify_clinvar"]["key"] == step_key(
        "workflow run", "verify_clinvar", 1, steps["verify_clinvar"]["params"], tools
    )
    assert steps["verify_gnomad"]["params"]["command"] == [
        "data",
        "check",
        "gnomad",
        "--build",
        "hg38",
        "--release",
        "4.1",
    ]
    assert steps["verify_aadr"]["params"]["command"] == ["data", "check", "aadr"]
    assert steps["plain_status"]["params"]["command"] == [
        "ref",
        "status",
        "--ref",
        "/lib",
        "--inventory-only",
    ]

    # Command-string rewriting matches argv rewriting and preserves ordinary ref status.
    assert (
        rewrite._rewrite_command_prefix(
            "wgsextract ref status --verify-resource clinvar --resource-build hg38",
            command_migration.RENAMED_COMMANDS,
        )
        == "wgsextract data check clinvar --build hg38"
    )
    assert (
        rewrite._rewrite_command_prefix(
            "wgsextract ref status --inventory-only",
            command_migration.RENAMED_COMMANDS,
        )
        is None
    )


@pytest.mark.parametrize(
    "retired",
    [
        ["--resource-build", "hg19"],
        ["--resource-build=hg19"],
        ["--resource-release", "4.1"],
        ["--resource-release=4.1"],
    ],
)
@pytest.mark.parametrize("status", ["running", "interrupted"])
def test_2181_workflow_ref_status_strips_retired_resource_options(
    tmp_path: Path, retired: list[str], status: str
) -> None:
    """Ordinary saved status argv resumes with only the inert resource flags removed."""
    from wgsextract_cli.core import _command_migration_rewrite as rewrite
    from wgsextract_cli.core.step_documents import SCHEMA as STEPS_SCHEMA

    retained = [
        "--ref",
        "library with spaces",
        "--input",
        "sample with 'quotes'.vcf",
        "--inventory-only",
        "--annotation-vcf=unrelated --resource-release=4.1.vcf",
        "--mygenomes-library=--resource-build",
        "--config",
        "config with spaces.toml",
        "--threads",
        "3",
        "--json",
    ]
    expected = ["ref", "status", *retained]
    journal = tmp_path / "workflow.steps.json"
    journal.write_text(
        json.dumps(
            {
                "schema": STEPS_SCHEMA,
                "workflow": "workflow run",
                "steps": {
                    "status": {
                        "status": status,
                        "token": "keep-retry-token",
                        "params": {"command": ["ref", "status", *retained, *retired]},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    assert command_migration.migrate_paths([tmp_path]).rewritten == 1
    saved = json.loads(journal.read_text(encoding="utf-8"))["steps"]["status"]
    # contract: saved argv must preserve every unaffected option and value, in order.
    assert saved["params"]["command"] == expected
    assert saved["status"] == status
    assert saved["token"] == "keep-retry-token"
    parser, base = cli_parser.build_parser(lazy=True)
    parsed, _ = cli_parser.parse_args(parser, base, saved["params"]["command"])
    assert parsed._command == "ref status"
    assert str(parsed.input) == "sample with 'quotes'.vcf"
    assert parsed.inventory_only is True
    assert parsed.threads == 3
    assert parsed.json is True
    assert str(parsed.ref) == "library with spaces"
    assert str(parsed.mygenomes_library) == "--resource-build"
    assert str(parsed.config_path) == "config with spaces.toml"
    assert str(parsed.annotation_vcf) == "unrelated --resource-release=4.1.vcf"

    # The string path must preserve shell-quoted values as the argv path does.
    text = "wgsextract " + shlex.join([*expected, *retired])
    migrated = rewrite._rewrite_command_prefix(text, command_migration.RENAMED_COMMANDS)
    assert migrated is not None
    assert shlex.split(migrated) == ["wgsextract", *expected]
    assert (
        rewrite._rewrite_command_prefix(migrated, command_migration.RENAMED_COMMANDS)
        is None
    )
    assert command_migration.migrate_paths([tmp_path]).rewritten == 0


@pytest.mark.parametrize(
    "tail", [[], ["--resource-build", "hg19", "--resource-release=4.1"]]
)
def test_2181_workflow_ref_status_preserves_option_delimiter(
    tmp_path: Path, tail: list[str]
) -> None:
    """Retired-looking arguments after -- are not options to migrate."""
    from wgsextract_cli.core.step_documents import SCHEMA as STEPS_SCHEMA

    expected = ["ref", "status", "--inventory-only", "--", *tail]
    journal = tmp_path / "workflow.steps.json"
    journal.write_text(
        json.dumps(
            {
                "schema": STEPS_SCHEMA,
                "workflow": "workflow run",
                "steps": {
                    "status": {
                        "status": "running",
                        "params": {
                            "command": [
                                "ref",
                                "status",
                                "--resource-build=hg19",
                                *expected[2:],
                            ]
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    assert command_migration.migrate_paths([tmp_path]).rewritten == 1
    saved = json.loads(journal.read_text(encoding="utf-8"))["steps"]["status"]
    # contract: preserve the delimiter and all literal arguments following it.
    assert saved["params"]["command"] == expected
    assert command_migration.migrate_paths([tmp_path]).rewritten == 0


def test_2181_acmg_delete_migration_preserves_chromosomes_for_rejection(
    tmp_path: Path,
) -> None:
    """#2181 P0 round-2: migrating chromosome-scoped ACMG delete must NOT drop chromosomes."""
    from wgsextract_cli.core import _command_migration_rewrite as rewrite
    from wgsextract_cli.core.step_documents import SCHEMA as STEPS_SCHEMA
    from wgsextract_cli.core.step_documents import step_key
    from wgsextract_cli.core.utils import UsageError
    from wgsextract_cli.server.operation_specs import find_spec as find
    from wgsextract_cli.server.path_guard import RequestError, params_from_json

    lib = tmp_path / "reflib"
    lib.mkdir()
    job_file = tmp_path / "acmg_delete_chr22.json"
    job_file.write_text(
        json.dumps(
            {
                "schema": "wgsextract.job/1",
                "id": "acmg_delete_chr22",
                "op": _legacy_op("ref:acmg-data"),
                "params": {
                    "delete": True,
                    "chromosomes": "chr22",
                    "ref": str(lib),
                },
                "status": "succeeded",
            }
        ),
        encoding="utf-8",
    )

    legacy_acmg = _legacy_cmd("ref:acmg-data")
    step_params = {
        "command": [
            *legacy_acmg.split(),
            "--delete",
            "--chromosomes",
            "chr22",
            "--ref",
            str(lib),
        ]
    }
    tools: dict[str, str] = {}
    journal = tmp_path / "acmg_delete.steps.json"
    journal.write_text(
        json.dumps(
            {
                "schema": STEPS_SCHEMA,
                "workflow": "workflow run",
                "steps": {
                    "remove_chr22": {
                        "status": "complete",
                        "version": 1,
                        "tools": tools,
                        "params": step_params,
                        "key": step_key(
                            "workflow run", "remove_chr22", 1, step_params, tools
                        ),
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    summary = command_migration.migrate_paths([tmp_path])
    assert summary.rewritten == 2

    migrated_job = json.loads(job_file.read_text(encoding="utf-8"))
    assert migrated_job["op"] == "data/remove"
    assert migrated_job["params"] == {
        "dataset": "acmg-data",
        "chromosomes": "chr22",
        "ref": str(lib),
    }
    with pytest.raises(RequestError, match="--chromosomes"):
        params_from_json(find("data/remove"), migrated_job["params"])
    with pytest.raises(UsageError, match="--chromosomes"):
        api.DataRemoveParams(dataset="acmg-data", chromosomes="chr22", ref=lib)

    migrated_journal = json.loads(journal.read_text(encoding="utf-8"))
    assert migrated_journal["steps"]["remove_chr22"]["params"]["command"] == [
        "data",
        "remove",
        "acmg-data",
        "--chromosomes",
        "chr22",
        "--ref",
        str(lib),
    ]
    assert (
        rewrite._rewrite_command_prefix(
            f"wgsextract {legacy_acmg} --delete --chromosomes chr22",
            command_migration.RENAMED_COMMANDS,
        )
        == "wgsextract data remove acmg-data --chromosomes chr22"
    )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_cohort(root: Path, result: Path, sha256: str) -> Path:
    path = root / "study.cohort.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    ancestry = {"path": str(result), "sha256": sha256}
    path.write_text(
        json.dumps(
            {
                "schema": "wgsextract.cohort/1",
                "cohort": "upgrade",
                "participants": [{"id": "S1", "ancestry": ancestry}],
            }
        ),
        encoding="utf-8",
    )
    return path


def _cohort_sha(path: Path) -> str:
    document = json.loads(path.read_text(encoding="utf-8"))
    return str(document["participants"][0]["ancestry"]["sha256"])


@pytest.mark.parametrize("together", [True, False])
def test_3074_upgrade_keeps_older_digests_and_pending_cohort_repairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, together: bool
) -> None:
    """The last version rewrote a result (A to B) and still owed two cohorts the
    repair; this one rewrites the result again (B to C)."""
    monkeypatch.setattr("wgsextract_cli.core.config.settings", {})
    state_dir = tmp_path / "state"
    jobs_dir = state_dir / "server" / "jobs"
    jobs_dir.mkdir(parents=True)
    results = tmp_path / "results"
    results.mkdir()
    rewritten = results / "again.manifest.json"
    rewritten.write_text(
        json.dumps(_manifest(_legacy_cmd("tools:install"))), encoding="utf-8"
    )
    settled = results / "settled.manifest.json"
    settled.write_text(json.dumps(_manifest("qc coverage")), encoding="utf-8")
    first, second = "a" * 64, "b" * 64
    middle, settled_sha = _sha256(rewritten), _sha256(settled)
    near = _write_cohort(tmp_path / "near", rewritten, first)
    far = _write_cohort(tmp_path / "far", settled, second)
    owed = {str(near.parent.resolve()): {first: middle}}
    owed[str(far.parent.resolve())] = {second: settled_sha}
    marker = state_dir / MARKER_FILENAME
    marker.write_text(
        json.dumps(
            {
                "schema": command_migration.MARKER_SCHEMA,
                "version": command_migration.MIGRATION_VERSION - 1,
                "migrated_roots": [*owed, str(results.resolve())],
                "migrated_digests": {first: middle, second: settled_sha},
                "pending_cohort_repairs": owed,
            }
        ),
        encoding="utf-8",
    )

    def migrate(*roots: Path) -> dict[str, Any]:
        ensure_migrated(
            state_dir=state_dir,
            jobs_dir=jobs_dir,
            extra_roots=roots,
            include_ambient_roots=False,
        )
        return dict(json.loads(marker.read_text(encoding="utf-8")))

    if together:
        saved = migrate(results, near.parent)
    else:
        saved = migrate(results)
        assert saved["pending_cohort_repairs"][str(near.parent.resolve())] == {
            first: middle,
            middle: _sha256(rewritten),
        }
        # A folder this version hasn't walked isn't recorded as done.
        assert str(near.parent.resolve()) not in saved["migrated_roots"]
        saved = migrate(near.parent)
    assert saved["version"] == command_migration.MIGRATION_VERSION
    assert _cohort_sha(near) == _sha256(rewritten) != middle
    # Out of scope so far: untouched, and still owed.
    assert _cohort_sha(far) == second
    assert list(saved["pending_cohort_repairs"]) == [str(far.parent.resolve())]
    assert saved["migrated_digests"][second] == settled_sha

    saved = migrate(far.parent)
    assert _cohort_sha(far) == settled_sha
    assert "pending_cohort_repairs" not in saved


def _tree(root: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


def _marker_json(version: object, **extra: object) -> bytes:
    document = {"schema": command_migration.MARKER_SCHEMA, "version": version}
    return json.dumps(document | {"migrated_roots": [], "roots": []} | extra).encode()


_CURRENT = command_migration.MIGRATION_VERSION
_UNUSABLE_MARKERS = {
    "newer": _marker_json(_CURRENT + 1),
    "newer, over 10 MiB": _marker_json(_CURRENT + 1, pad="x" * (10 << 20)),
    "empty": b"",
    "truncated": _marker_json(_CURRENT)[:20],
    "no version": _marker_json(None),
    "other schema": _marker_json(_CURRENT, schema="x"),
}


@pytest.fixture
def _state_with_a_retired_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state_dir = tmp_path / "state"
    jobs_dir = state_dir / "server" / "jobs"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "job.json").write_text(
        json.dumps(
            _job_doc("job", _legacy_op("tools:install"), _legacy_cmd("tools:install"))
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.last_run.state_directory", lambda: state_dir
    )
    return state_dir


@pytest.mark.parametrize(
    "filename", [MARKER_FILENAME, command_migration.IN_PROGRESS_FILENAME]
)
@pytest.mark.parametrize("problem", _UNUSABLE_MARKERS)
def test_3074_newer_or_unreadable_data_is_refused_before_any_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    _state_with_a_retired_job: Path,
    problem: str,
    filename: str,
) -> None:
    from wgsextract_cli.core import data_catalog
    from wgsextract_cli.main import main

    state_dir = _state_with_a_retired_job
    jobs_dir = state_dir / "server" / "jobs"
    (state_dir / filename).write_bytes(_UNUSABLE_MARKERS[problem])
    newer = problem.startswith("newer")
    message = "written by a newer WGS Extract" if newer else "Cannot tell which"

    def _started(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the server started")

    monkeypatch.setattr(serve_cmd, "find_wgsextractd", lambda: tmp_path / "daemon")
    monkeypatch.setattr(serve_cmd, "build_go_daemon_command", _started)
    before = _tree(tmp_path)

    with pytest.raises(command_migration.SavedDataError, match=message):
        ensure_migrated(state_dir=state_dir, jobs_dir=jobs_dir)
    with pytest.raises(command_migration.SavedDataError, match=message):
        api.tools.list(api.tools.ToolsListParams())
    log = str(tmp_path / "run.log")
    for argv in (
        ["--log-file", log, "tools", "list"],
        ["--log-file", log, "sign", "verify", str(tmp_path / "x.json")],
        ["library", "migrate", str(jobs_dir)],
        ["serve", "--port", "0"],
        ["serve", "--mcp"],
    ):
        capsys.readouterr()
        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 1
        assert message in capsys.readouterr().err
    assert command_migration._cli_main(["--state-dir", str(state_dir)]) == 1
    assert data_catalog._cli_main(["--ref", str(tmp_path)]) == 1
    assert _tree(tmp_path) == before


def test_3074_commands_that_run_beside_newer_data_write_nothing(
    tmp_path: Path, _state_with_a_retired_job: Path
) -> None:
    (_state_with_a_retired_job / MARKER_FILENAME).write_bytes(
        _UNUSABLE_MARKERS["newer"]
    )
    before = _tree(tmp_path)
    for argv in (["--version"], ["help"], ["help", "tools"], ["tools", "--help"]):
        assert run_cli_in_process(argv)[0] == 0
    assert _tree(tmp_path) == before


def test_3074_marker_that_cannot_be_opened_or_is_too_large_is_refused(
    tmp_path: Path,
) -> None:
    marker = tmp_path / MARKER_FILENAME
    command_migration.refuse_newer_data(tmp_path)  # absent

    marker.mkdir()
    with pytest.raises(command_migration.UnreadableMarkerError):
        command_migration.refuse_newer_data(tmp_path)
    marker.rmdir()

    with marker.open("wb") as stream:
        stream.write(_marker_json(_CURRENT))
        stream.truncate((64 << 20) + 1)
    # Only the size check says this; reading the padded file would say "damaged".
    with pytest.raises(command_migration.UnreadableMarkerError, match="too large"):
        command_migration.refuse_newer_data(tmp_path)


def test_3074_marker_hidden_by_an_access_error_is_refused_without_dir_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core import folder_scope

    marker = tmp_path / MARKER_FILENAME
    marker.write_bytes(_marker_json(_CURRENT + 1))
    monkeypatch.setattr(folder_scope, "supports_safe_dir_fd_links", lambda: False)
    real_lstat = os.lstat

    def denied(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if Path(path).name == MARKER_FILENAME:
            raise PermissionError(13, "Access is denied", str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", denied)
    with pytest.raises(command_migration.SavedDataError):
        command_migration.refuse_newer_data(tmp_path)


def test_3074_marker_replaced_while_it_is_read_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / MARKER_FILENAME
    marker.mkdir()

    def finish_replacing(_seconds: float) -> None:
        marker.rmdir()
        marker.write_bytes(_marker_json(_CURRENT))

    # The pause between reads is when another process finishes the replacement.
    monkeypatch.setattr(time, "sleep", finish_replacing)
    command_migration.refuse_newer_data(tmp_path)
    assert marker.is_file()


def _digest(number: int) -> str:
    return f"{number:064x}"


@pytest.mark.parametrize("long_paths", [False, True])
def test_3074_marker_history_stays_below_the_size_every_release_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, long_paths: bool
) -> None:
    """Every limit is a hundredth of the real one, so the oversized history that
    must be cut down stays small. An older writer, without limits, exceeds it."""
    limit, digest_limit = (8 << 20) // 100, 20_000 // 100
    for name, value in (
        ("_MAX_MARKER_WRITE_BYTES", limit),
        ("_MAX_MARKER_DIGESTS", digest_limit),
        ("_MAX_MARKER_SKIPPED_FILES", 1_000 // 100),
    ):
        real = getattr(command_migration, name, None)
        assert real is None or real // 100 == value
        monkeypatch.setattr(command_migration, name, value, raising=False)
    digests = {_digest(n): _digest(n + 1_000) for n in range(250, 0, -1)}
    folder = "/" + "/".join(["d" * 200] * 15) if long_paths else ""
    roots = [f"{folder}/genomes/{n}" for n in range(30 if long_paths else 10)]
    marker = tmp_path / MARKER_FILENAME
    assert command_migration._write_marker(
        marker,
        command_migration.MigrationSummary(
            version=_CURRENT, scanned=0, rewritten=0, unchanged=0, skipped=0, roots=()
        ),
        migrated_roots=roots,
        skipped_files=[f"{folder}/skipped/{n}" for n in range(20)],
        missing_roots=[],
        migrated_digests=digests,
        pending_cohort_repairs=dict.fromkeys(roots, digests),
    )

    assert marker.stat().st_size <= limit
    command_migration.refuse_newer_data(tmp_path)
    saved = command_migration._read_marker(marker)
    assert saved is not None
    if not long_paths:
        # The newest history survives, and every folder is still owed its repair.
        kept = saved["migrated_digests"]
        assert list(kept.items()) == list(digests.items())[-len(kept) :]
        assert len(kept) == digest_limit
        assert list(saved["pending_cohort_repairs"]) == sorted(roots)
        assert all(saved["pending_cohort_repairs"].values())
        assert saved["migrated_roots"] == sorted(roots)


def _link_folder(target: Path, link: Path) -> None:
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_3074_marker_read_does_not_follow_a_parent_link_swapped_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent, elsewhere = tmp_path / "parent", tmp_path / "elsewhere"
    for folder in (parent, elsewhere):
        (folder / "state").mkdir(parents=True)
        (folder / "state" / MARKER_FILENAME).write_bytes(_marker_json(_CURRENT))
    # A folder reached through a link that was there all along still works.
    _link_folder(parent, tmp_path / "linked")
    command_migration.refuse_newer_data(tmp_path / "linked" / "state")

    if sys.platform == "win32":
        from wgsextract_cli.core import windows_no_reparse as module

        name = "open_windows_viewer"
    else:
        from wgsextract_cli.core import folder_scope as module

        name = "open_anchored_root_fd"
    opener = getattr(module, name)

    def _swap_then_open(*args: Any, **kwargs: Any) -> Any:
        if not (tmp_path / "moved").exists():
            parent.rename(tmp_path / "moved")
            _link_folder(elsewhere, parent)
        return opener(*args, **kwargs)

    monkeypatch.setattr(module, name, _swap_then_open)
    with pytest.raises(OSError):
        command_migration._read_anchored_marker(parent / "state" / MARKER_FILENAME)
