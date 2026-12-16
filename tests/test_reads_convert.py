"""Tool-independent tests for ``reads convert`` validation, config defaults,
format-aware input roles, workspace scoping, and CRAM-to-uBAM reference lookup."""

from __future__ import annotations

import contextlib
import hashlib
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli import api
from wgsextract_cli.api._params import with_config_defaults
from wgsextract_cli.cli import dispatch
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.commands import _readiness
from wgsextract_cli.core.config import settings
from wgsextract_cli.server import (
    job_identity,
    job_paths,
    operation_specs,
    path_guard,
    preflight,
    reference_probe,
)


def test_reads_convert_rejects_format_incompatible_options_and_ignores_inapplicable_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bam = tmp_path / "a.bam"
    fq = tmp_path / "r1.fq"
    ref = tmp_path / "ref.fa"
    for kwargs, pattern in (
        ({"to": "bam", "input": bam, "cram_version": "3.1"}, "--cram-version"),
        ({"to": "bam", "input": bam, "mimalloc": "off"}, "--mimalloc"),
        ({"to": "cram", "input": bam, "memory": "2G"}, "--memory"),
        ({"to": "bam", "input": bam, "memory": "2G"}, "--memory"),
        ({"to": "cram", "input": bam, "r1": "r1.fq"}, "--r1"),
        ({"to": "bam", "input": bam, "r2": "r2.fq"}, "--r2"),
        ({"to": "cram", "input": bam, "se": "se.fq"}, "--se"),
        ({"to": "ubam", "input": bam, "se": "se.fq"}, "--se"),
        ({"to": "ubam", "input": bam, "region": "chr1"}, "--region"),
        ({"to": "ubam", "input": bam, "gene": "BRCA1"}, "--gene"),
        ({"to": "fastq", "input": bam, "sample": "S1"}, "--sample"),
        ({"to": "cram", "input": bam, "library": "L1"}, "--library"),
        ({"to": "bam", "input": bam, "platform": "ILLUMINA"}, "--platform"),
        ({"to": "ubam", "r1": fq, "ref": ref}, "--ref does not apply"),
    ):
        with pytest.raises(api.UsageError, match=pattern):
            api.ReadsConvertParams(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setitem(settings, "reference_fasta", str(ref))
    monkeypatch.setitem(settings, "memory_limit", "4G")
    monkeypatch.setitem(settings, "mimalloc", "off")

    ubam = with_config_defaults(api.ReadsConvertParams(to="ubam", r1=fq))
    assert ubam.ref is None
    assert ubam.mimalloc is None
    assert ubam.memory == "4G"

    to_bam = with_config_defaults(api.ReadsConvertParams(to="bam", input=bam))
    assert to_bam.memory is None
    assert to_bam.mimalloc is None
    assert to_bam.ref == ref

    to_cram = with_config_defaults(api.ReadsConvertParams(to="cram", input=bam))
    assert to_cram.memory is None
    assert to_cram.mimalloc == "off"
    assert to_cram.ref == ref


def test_display_inputs_and_analysis_key_distinguish_ubam_inputs_from_fastq_outputs(
    tmp_path: Path,
) -> None:
    r1 = str(tmp_path / "reads_R1.fastq.gz")
    r2 = str(tmp_path / "reads_R2.fastq.gz")
    bam = str(tmp_path / "sample.bam")
    out_r1 = str(tmp_path / "exported_R1.fastq.gz")
    out_r2 = str(tmp_path / "exported_R2.fastq.gz")

    ubam_params: dict[str, Any] = {"to": "ubam", "r1": r1, "r2": r2}
    ubam_inputs = job_paths.display_inputs("reads/convert", ubam_params)
    assert ubam_inputs == {"paths": [r1, r2], "sample_selected": False}
    assert job_identity.analysis_key("reads/convert", ubam_params) is not None

    fastq_params: dict[str, Any] = {
        "to": "fastq",
        "input": bam,
        "r1": out_r1,
        "r2": out_r2,
    }
    fastq_inputs = job_paths.display_inputs("reads/convert", fastq_params)
    assert fastq_inputs == {"paths": [bam], "sample_selected": False}


def test_preflight_checks_missing_ubam_fastqs_but_not_future_fastq_outputs(
    tmp_path: Path,
) -> None:
    op = operation_specs.find_spec("reads/convert")
    guard = path_guard.PathGuard([tmp_path])
    existing_r1 = tmp_path / "existing_R1.fastq.gz"
    existing_r1.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    missing_r1 = tmp_path / "missing_R1.fastq.gz"
    missing_r2 = tmp_path / "missing_R2.fastq.gz"

    sub_missing_r1 = job_paths.prepare_submission(
        op,
        {"to": "ubam", "r1": str(missing_r1), "outdir": str(tmp_path / "out")},
        guard,
        allowed=[str(tmp_path)],
        network=None,
        allow_large_download=False,
        rerun=False,
        default_outdir=None,
    )
    inspected_r1 = preflight.inspect_submission("reads/convert", sub_missing_r1, guard)
    assert any(
        d["code"] == "input_unavailable" and d["field"] == "r1"
        for d in inspected_r1.diagnostics
    )

    sub_missing_r2 = job_paths.prepare_submission(
        op,
        {
            "to": "ubam",
            "r1": str(existing_r1),
            "r2": str(missing_r2),
            "outdir": str(tmp_path / "out"),
        },
        guard,
        allowed=[str(tmp_path)],
        network=None,
        allow_large_download=False,
        rerun=False,
        default_outdir=None,
    )
    inspected_r2 = preflight.inspect_submission("reads/convert", sub_missing_r2, guard)
    assert any(
        d["code"] == "input_unavailable" and d["field"] == "r2"
        for d in inspected_r2.diagnostics
    )

    # FASTQ export: r1/r2 are not-yet-created output destinations, NOT missing inputs.
    existing_bam = tmp_path / "sample.bam"
    existing_bam.write_bytes(b"placeholder")
    future_r1 = tmp_path / "out" / "future_R1.fastq.gz"
    future_r2 = tmp_path / "out" / "future_R2.fastq.gz"
    sub_fastq = job_paths.prepare_submission(
        op,
        {
            "to": "fastq",
            "input": str(existing_bam),
            "r1": str(future_r1),
            "r2": str(future_r2),
            "outdir": str(tmp_path / "out"),
        },
        guard,
        allowed=[str(tmp_path)],
        network=None,
        allow_large_download=False,
        rerun=False,
        default_outdir=None,
    )
    inspected_fastq = preflight.inspect_submission("reads/convert", sub_fastq, guard)
    assert not any(
        d["code"] == "input_unavailable" and d["field"] in {"r1", "r2"}
        for d in inspected_fastq.diagnostics
    )


def test_readiness_file_options_distinguish_ubam_inputs_from_fastq_outputs(
    tmp_path: Path,
) -> None:
    root, base = cli_parser.build_parser()
    missing_r1 = tmp_path / "missing_R1.fastq.gz"
    ubam_args, _ = cli_parser.parse_args(
        root, base, ["reads", "convert", "--to", "ubam", "--r1", str(missing_r1)]
    )
    ubam_fields = {
        name: value
        for name, _, value in _readiness._file_options("reads convert", ubam_args)
    }
    assert ubam_fields["r1"] == str(missing_r1)

    existing_bam = tmp_path / "sample.bam"
    future_r1 = tmp_path / "future_R1.fastq.gz"
    fastq_args, _ = cli_parser.parse_args(
        root,
        base,
        [
            "reads",
            "convert",
            "--to",
            "fastq",
            "--input",
            str(existing_bam),
            "--r1",
            str(future_r1),
        ],
    )
    fastq_fields = {
        name: value
        for name, _, value in _readiness._file_options("reads convert", fastq_args)
    }
    assert "r1" not in fastq_fields and "r2" not in fastq_fields
    assert fastq_fields["input"] == str(existing_bam)


def test_dispatch_clears_inherited_input_before_workspace_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    configured_bam = ws_a / "sample.bam"
    configured_bam.write_bytes(b"")
    explicit_fq = ws_b / "reads_R1.fastq.gz"
    explicit_fq.write_bytes(b"")

    monkeypatch.setitem(settings, "input_path", str(configured_bam))
    monkeypatch.setitem(settings, "reference_fasta", str(ws_a / "ref.fa"))

    root, base = cli_parser.build_parser()
    args, explicit = cli_parser.parse_args(
        root,
        base,
        [
            "reads",
            "convert",
            "--to",
            "ubam",
            "--r1",
            str(explicit_fq),
            "--outdir",
            str(tmp_path / "out"),
        ],
    )
    seen_workspace_inputs: list[tuple[Any, Any, Any]] = []

    @contextlib.contextmanager
    def fake_workspace_scope(
        target: object, *, private: bool = False, command: str = ""
    ):
        del private, command
        seen_workspace_inputs.append(
            (
                getattr(target, "input", None),
                getattr(target, "ref", None),
                getattr(target, "r1", None),
            )
        )
        yield

    monkeypatch.setattr(dispatch, "workspace_scope", fake_workspace_scope)
    monkeypatch.setattr(dispatch, "_run_command", lambda *_a, **_k: None)
    args.func = lambda _a: None

    dispatch.dispatch_command(args, explicit)
    assert seen_workspace_inputs == [(None, None, str(explicit_fq))]


def test_cram_to_ubam_local_reference_searches_beside_input_cram(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seq = "ACGT" * 25
    md5 = hashlib.md5(seq.encode()).hexdigest()
    beside = tmp_path / "beside.fa"
    beside.write_text(f">chr1\n{seq}\n", encoding="utf-8")
    (tmp_path / "beside.fa.fai").write_text(
        f"chr1\t{len(seq)}\t6\t{len(seq)}\t{len(seq) + 1}\n", encoding="utf-8"
    )
    cram = tmp_path / "sample.cram"
    cram.write_bytes(b"")
    header = f"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:{len(seq)}\tM5:{md5}\n"
    empty_lib = tmp_path / "empty_lib"
    empty_lib.mkdir()
    monkeypatch.setitem(settings, "reference_library", str(empty_lib))
    guard = path_guard.PathGuard([tmp_path])

    # CRAM-to-uBAM passes input_path to resolve_reference, so preflight finds beside.fa.
    ubam_probe = reference_probe.local_reference(
        None,
        cram,
        header,
        guard,
        operation="reads/convert",
        search_beside_input=True,
    )
    assert ubam_probe.fasta == beside

    # base_args() conversions (cram/bam/fastq) do not search beside the input.
    base_args_probe = reference_probe.local_reference(
        None,
        cram,
        header,
        guard,
        operation="reads/convert",
    )
    assert base_args_probe.fasta is None


def test_write_folders_excludes_ubam_fastq_inputs_but_includes_fastq_output_dirs(
    tmp_path: Path,
) -> None:
    op = operation_specs.find_spec("reads/convert")
    ro_fastqs = tmp_path / "readonly_fastqs"
    out_dir = tmp_path / "writable_out"
    custom_out = tmp_path / "custom_fastq_out"
    ro_fastqs.mkdir()
    out_dir.mkdir()
    custom_out.mkdir()

    ubam_folders = job_paths.write_folders(
        op,
        {
            "to": "ubam",
            "r1": str(ro_fastqs / "reads_R1.fastq.gz"),
            "r2": str(ro_fastqs / "reads_R2.fastq.gz"),
            "outdir": str(out_dir),
        },
        None,
    )
    assert ubam_folders == {job_paths.folder_key(str(out_dir))}
    assert job_paths.folder_key(str(ro_fastqs)) not in ubam_folders

    fastq_folders = job_paths.write_folders(
        op,
        {
            "to": "fastq",
            "input": str(ro_fastqs / "sample.bam"),
            "r1": str(custom_out / "mate1.fq.gz"),
            "r2": "mate2.fq.gz",
            "outdir": str(out_dir),
        },
        None,
    )
    assert job_paths.folder_key(str(out_dir)) in fastq_folders
    assert job_paths.folder_key(str(custom_out)) in fastq_folders
    assert job_paths.folder_key(str(ro_fastqs)) not in fastq_folders
