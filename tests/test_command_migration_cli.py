"""Tests for automatic command-name migration triggers across CLI, serve and MCP."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import signal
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

    legacy_cmd = next(k for k, v in RENAMED_COMMANDS.items() if v == "library facts")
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
        "library facts"
    )
    assert json.loads(manifest_a.read_text(encoding="utf-8"))["command"] == legacy_cmd
