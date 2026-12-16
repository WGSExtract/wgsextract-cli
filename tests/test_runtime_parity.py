"""Issue #2650: CLI and API/Server share one runtime execution lifecycle."""

from __future__ import annotations

import builtins
import io
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli import api
from wgsextract_cli.api._runtime import execute
from wgsextract_cli.core.config import scoped_config
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.mygenomes.catalog import Entry
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.sample_workspace import SampleWorkspace, current_workspace
from wgsextract_cli.core.workspace_activity import workspace_use
from wgsextract_cli.main import main


def test_2650_api_rejects_unsupported_platform_before_creating_outdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """API/Server execution enforces platform refusals with the same exit codes
    as CLI before creating the output directory."""
    outdir = tmp_path / "must-not-exist"
    called = False

    def impl(_params: Any) -> None:
        nonlocal called
        called = True

    monkeypatch.setattr(sys, "platform", "win32")
    cnv_result = execute(
        api.CallCnvParams(input=tmp_path / "sample.bam", outdir=outdir),
        impl,
        check=False,
    )
    assert cnv_result.exit_code == 1
    assert cnv_result.error is not None
    assert "delly is not supported on Windows" in cnv_result.error.message
    assert not outdir.exists()
    assert not called

    gpu_result = execute(
        api.ReadsAlignParams(
            r1=tmp_path / "r1.fq",
            gpu=True,
            outdir=outdir,
        ),
        impl,
        check=False,
    )
    assert gpu_result.exit_code == 2
    assert gpu_result.error is not None
    assert "--gpu is not supported on this platform" in gpu_result.error.message
    assert not outdir.exists()
    assert not called


def test_2650_cli_runs_params_preflight_before_creating_outdir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI dispatch executes Params.preflight() before making the output folder."""
    outdir = tmp_path / "preflight-out"
    fake_bam = tmp_path / "sample.bam"
    fake_bam.write_bytes(b"placeholder")

    with pytest.raises(SystemExit) as exited:
        main(
            [
                "call",
                "small",
                "--input",
                str(fake_bam),
                "--caller",
                "bcftools",
                "--scatter",
                "--outdir",
                str(outdir),
                "--json",
            ]
        )
    assert exited.value.code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "failed"
    assert (
        "--scatter does not apply to --caller bcftools" in payload["error"]["message"]
    )
    assert not outdir.exists()


def test_2650_api_records_outputs_and_stats_in_mygenomes_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """API/Server execution catalogues finished runs in My Genomes like CLI."""
    from wgsextract_cli.core.mygenomes.catalog import load_entry

    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.input.validate_alignment_input",
        lambda path, *, allow_remote=False: None,
    )
    library = tmp_path / "mygenomes"
    entry_dir = library / "alice"
    entry_dir.mkdir(parents=True)
    bam = entry_dir / "alice.bam"
    bam.write_bytes(b"bam")
    Entry(id="alice", folder=entry_dir, name="Alice", kind="genome").save()

    cfg = tmp_path / "config.toml"
    cfg.write_text(f'mygenomes_library = "{library.as_posix()}"\n', encoding="utf-8")
    outdir = tmp_path / "out"
    artifact = outdir / "alice_summary.tsv"

    def fake_info(params: api.InspectParams) -> None:
        result = current_result()
        assert result is not None
        assert params.outdir is not None
        artifact.write_text("metric\tvalue\n", encoding="utf-8")
        result.add_output(artifact, role="summary")
        result.add_metrics(ard_mapped=24.6, sequencer="Illumina", sex="Female")

    with scoped_config(cfg):
        result = execute(
            api.InspectParams(input=bam, outdir=outdir),
            fake_info,
            write_manifest=False,
        )
    assert result.status == "ok"

    loaded = load_entry(entry_dir, "alice")
    assert loaded.find(artifact) is not None
    bam_record = loaded.find(bam)
    assert bam_record is not None
    assert bam_record.stats == {
        "depth": 24.6,
        "sequencer": "Illumina",
        "sex": "Female",
    }


def test_2650_api_activates_sample_workspace_for_genome_entry_inputs(
    tmp_path: Path,
) -> None:
    """API/Server execution enters active_workspace() for My Genomes entries so
    folder-wide overrides apply to nested files just like CLI."""
    library = tmp_path / "mygenomes"
    entry_dir = library / "bob"
    calls_dir = entry_dir / "calls"
    calls_dir.mkdir(parents=True)
    vcf = calls_dir / "bob.vcf.gz"
    vcf.write_bytes(b"vcf")
    Entry(id="bob", folder=entry_dir, name="Bob", kind="genome").save()
    SampleWorkspace(entry_dir).set_overrides({"sex": "male"}, vcf)

    cfg = tmp_path / "config.toml"
    cfg.write_text(f'mygenomes_library = "{library.as_posix()}"\n', encoding="utf-8")
    seen_workspace: list[SampleWorkspace | None] = []
    seen_sex: list[str | None] = []

    def fake_vcf_index(params: api.VcfIndexParams) -> None:
        from wgsextract_cli.core.sample_workspace import known

        seen_workspace.append(current_workspace())
        fact = known("sex", params.vcf_input)
        seen_sex.append(fact.value if fact else None)

    with scoped_config(cfg):
        result = execute(
            api.VcfIndexParams(vcf_input=vcf),
            fake_vcf_index,
            write_manifest=False,
        )
    assert result.status == "ok"
    assert len(seen_workspace) == 1 and seen_workspace[0] is not None
    assert seen_workspace[0].folder == SampleWorkspace(entry_dir).folder
    assert seen_sex == ["Male"]


def test_2650_api_runs_remote_url_alignment_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """API/Server runs validate_alignment_input(..., allow_remote=True) for
    remote URL alignment inputs (and skips it during dry_run), matching CLI."""
    url = "https://example.org/sample.cram"
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\nACGT\n", encoding="utf-8")
    validated: list[tuple[object, bool]] = []

    def fake_validate(path: object, *, allow_remote: bool = False) -> None:
        validated.append((path, allow_remote))

    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.input.validate_alignment_input",
        fake_validate,
    )
    monkeypatch.setattr(
        "wgsextract_cli.api._runtime.check_public",
        lambda _url: None,
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.results.CommandResult.add_input",
        lambda self, *args, **kwargs: None,
    )

    execute(
        api.ReadsRealignParams(
            input=url, ref=ref, outdir=tmp_path / "out", dry_run=False
        ),
        lambda _params: None,
        write_manifest=False,
    )
    assert validated == [(url, True)]

    validated.clear()
    execute(
        api.ReadsRealignParams(
            input=url, ref=ref, outdir=tmp_path / "out-dry", dry_run=True
        ),
        lambda _params: None,
        write_manifest=False,
    )
    assert validated == []


def test_2650_worker_never_opens_out_of_scope_symlinked_catalog_or_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Server worker enforces read_scope before traversing My Genomes folders
    or opening symlinked catalogs and workspace files whose targets lie outside
    allowed roots (for both workspace discovery and post-run recording)."""
    from wgsextract_cli.server import operations, worker

    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    library = allowed / "mygenomes"
    entry_dir = library / "alice"
    entry_dir.mkdir(parents=True)
    outside.mkdir()

    secret_catalog = outside / "secret-catalog.toml"
    secret_catalog.write_text(
        '[entry]\nname = "Secret"\nkind = "genome"\n', encoding="utf-8"
    )
    secret_workspace = outside / "secret-workspace.toml"
    secret_workspace.write_text(
        'schema = "wgsextract.sample/1"\n\n[override]\nsex = "female"\n',
        encoding="utf-8",
    )
    secret_sibling = outside / "secret-sibling"
    secret_sibling.mkdir()
    (secret_sibling / "genome-config.toml").write_text(
        '[entry]\nname = "Sibling"\nkind = "genome"\n', encoding="utf-8"
    )

    try:
        (entry_dir / "genome-config.toml").symlink_to(secret_catalog)
        (entry_dir / "wgsextract.sample.toml").symlink_to(secret_workspace)
        (library / "linked-outside").symlink_to(
            secret_sibling, target_is_directory=True
        )
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    bam = entry_dir / "alice.bam"
    bam.write_bytes(b"bam")
    outdir = allowed / "out"
    outdir.mkdir()

    cfg = tmp_path / "config.toml"
    cfg.write_text(f'mygenomes_library = "{library.as_posix()}"\n', encoding="utf-8")

    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.input.validate_alignment_input",
        lambda path, *, allow_remote=False: None,
    )
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "no-gui-data"))
    monkeypatch.delenv("WGSEXTRACT_GUI_APP_DATA", raising=False)
    monkeypatch.setattr(
        "platformdirs.user_data_dir",
        lambda app, **kwargs: str(tmp_path / "no-gui-data" / app),
    )

    ran = False

    def fake_info_run(
        params: api.InspectParams,
        *,
        progress: Any = None,
        cancel: Any = None,
        check: bool = True,
    ) -> Any:
        def _impl(_filled: api.InspectParams) -> None:
            nonlocal ran
            from wgsextract_cli.core.sample_workspace import known

            ran = True
            assert known("sex", bam) is None
            res = current_result()
            assert res is not None
            res.add_metrics(ard_mapped=30.2, sex="Male")

        return execute(
            params,
            _impl,
            progress=progress,
            cancel=cancel,
            check=check,
            write_manifest=False,
        )

    real_info_op = operations.find("inspect")
    fake_op = operations.Operation(
        real_info_op.name, real_info_op.params, fake_info_run, real_info_op.kind
    )
    monkeypatch.setattr(operations, "find", lambda name: fake_op)

    outside_resolved = outside.resolve()
    real_builtin_open = builtins.open
    real_io_open = io.open
    real_path_open = Path.open

    def _guard_path(file: Any) -> None:
        if isinstance(file, (str, os.PathLike)):
            resolved = Path(os.fspath(file)).resolve()
            if resolved == outside_resolved or resolved.is_relative_to(
                outside_resolved
            ):
                raise AssertionError(
                    f"Worker opened out-of-scope target: {file} -> {resolved}"
                )

    def guarded_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        _guard_path(file)
        return real_builtin_open(file, *args, **kwargs)

    def guarded_io_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        _guard_path(file)
        return real_io_open(file, *args, **kwargs)

    def guarded_path_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        _guard_path(self)
        return real_path_open(self, *args, **kwargs)

    import threading

    done = threading.Event()

    class _OpenControlIn(io.StringIO):
        def __iter__(self) -> Any:
            done.wait(timeout=15)
            return iter(())

    control_out = io.StringIO()
    with monkeypatch.context() as mp:
        mp.setattr(builtins, "open", guarded_open)
        mp.setattr(io, "open", guarded_io_open)
        mp.setattr(Path, "open", guarded_path_open)
        try:
            exit_code = worker._run(
                {
                    "op": "inspect",
                    "params": {
                        "input": str(bam),
                        "outdir": str(outdir),
                        "cache": False,
                    },
                    "config": str(cfg),
                    "allowed": [str(allowed)],
                    "card": False,
                },
                _OpenControlIn(),
                control_out,
            )
        finally:
            done.set()
    assert exit_code == 0
    assert ran is True
    events = [json.loads(line) for line in control_out.getvalue().splitlines()]
    result_event = next(ev for ev in events if ev["event"] == "result")
    assert result_event["result"]["status"] == "ok"
    assert secret_catalog.read_text(encoding="utf-8") == (
        '[entry]\nname = "Secret"\nkind = "genome"\n'
    )

    # Also verify a configured mygenomes_library outside allowed roots is never traversed/opened.
    outside_cfg = tmp_path / "outside-config.toml"
    outside_cfg.write_text(
        f'mygenomes_library = "{outside.as_posix()}"\n', encoding="utf-8"
    )
    ran = False
    done_outside = threading.Event()

    class _OpenControlInOutside(io.StringIO):
        def __iter__(self) -> Any:
            done_outside.wait(timeout=15)
            return iter(())

    control_out_outside = io.StringIO()
    with monkeypatch.context() as mp:
        mp.setattr(builtins, "open", guarded_open)
        mp.setattr(io, "open", guarded_io_open)
        mp.setattr(Path, "open", guarded_path_open)
        try:
            exit_code = worker._run(
                {
                    "op": "inspect",
                    "params": {
                        "input": str(bam),
                        "outdir": str(outdir),
                        "cache": False,
                    },
                    "config": str(outside_cfg),
                    "allowed": [str(allowed)],
                    "card": False,
                },
                _OpenControlInOutside(),
                control_out_outside,
            )
        finally:
            done_outside.set()
    assert exit_code == 0
    assert ran is True
    events_outside = [
        json.loads(line) for line in control_out_outside.getvalue().splitlines()
    ]
    result_outside = next(ev for ev in events_outside if ev["event"] == "result")
    assert result_outside["result"]["status"] == "ok"


def test_2650_direct_api_execute_acquires_workspace_move_lease_and_reuses_outer_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct Python API execute() acquires the workspace-move lease through
    publication and catalog recording, refuses when a move is active, and
    reuses an outer lease (as worker.py establishes) without double-acquiring."""
    from wgsextract_cli.api import _runtime
    from wgsextract_cli.core import result_card

    appdata = tmp_path / "appdata"
    gui_data = appdata / "WGSExtract-gui"
    gui_data.mkdir(parents=True)
    activity_dir = gui_data / "workspace-activity"
    monkeypatch.setenv("LOCALAPPDATA", str(appdata))
    monkeypatch.delenv("WGSEXTRACT_GUI_APP_DATA", raising=False)
    monkeypatch.setattr(
        "platformdirs.user_data_dir",
        lambda app, **kwargs: str(appdata / app),
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.input.validate_alignment_input",
        lambda path, *, allow_remote=False: None,
    )

    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"bam")
    outdir = tmp_path / "out"

    leases_seen: dict[str, list[str]] = {}

    def _current_use_markers() -> list[str]:
        if not activity_dir.is_dir():
            return []
        return sorted(
            p.name for p in activity_dir.iterdir() if p.name.startswith("use-")
        )

    real_publish = result_card.publish
    real_record = _runtime.record_in_library

    def _spy_publish(*args: Any, **kwargs: Any) -> Any:
        leases_seen["publish"] = _current_use_markers()
        return real_publish(*args, **kwargs)

    def _spy_record(*args: Any, **kwargs: Any) -> Any:
        leases_seen["record"] = _current_use_markers()
        return real_record(*args, **kwargs)

    monkeypatch.setattr(result_card, "publish", _spy_publish)
    monkeypatch.setattr(_runtime, "record_in_library", _spy_record)

    def _impl(_params: api.InspectParams) -> None:
        leases_seen["impl"] = _current_use_markers()

    result = execute(
        api.InspectParams(input=bam, outdir=outdir, cache=False),
        _impl,
        write_manifest=True,
    )
    assert result.status == "ok"
    assert len(leases_seen["impl"]) == 1
    assert leases_seen["publish"] == leases_seen["impl"]
    assert leases_seen["record"] == leases_seen["impl"]
    assert _current_use_markers() == []

    # Active move marker must refuse standalone execute() before running impl.
    called = False

    def _must_not_run(_params: api.InspectParams) -> None:
        nonlocal called
        called = True

    move_marker = activity_dir / f"move-{os.getpid()}-deadbeef"
    move_marker.touch()
    try:
        with pytest.raises(WGSExtractError):
            execute(
                api.InspectParams(input=bam, outdir=outdir, cache=False),
                _must_not_run,
                write_manifest=False,
            )
        assert not called
    finally:
        move_marker.unlink(missing_ok=True)

    # Outer workspace_use() (as in server/worker.py) must be reused without double-acquiring.
    outer_seen: list[list[str]] = []
    with workspace_use():
        outer_markers = _current_use_markers()
        assert len(outer_markers) == 1

        def _inner_impl(_params: api.InspectParams) -> None:
            outer_seen.append(_current_use_markers())

        execute(
            api.InspectParams(input=bam, outdir=outdir, cache=False),
            _inner_impl,
            write_manifest=False,
        )
        assert outer_seen == [outer_markers]
        assert _current_use_markers() == outer_markers
    assert _current_use_markers() == []
