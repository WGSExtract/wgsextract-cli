"""Legacy native tool refusals must retain optional probes' recovery paths."""

import argparse
import gzip
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from wgsextract_cli.core import runtime, windows_native_paths
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.results import CommandResult, fail_from_exception
from wgsextract_cli.core.utils import popen, run_command


@pytest.fixture
def legacy(tmp_path, monkeypatch):
    # Run real samtools on accepted inputs; simulate the same managed executable
    # and Windows path spelling at the launch boundary on other platforms.
    folder = tmp_path / "Library/bin"
    folder.mkdir(parents=True)
    meta = tmp_path / "conda-meta"
    meta.mkdir()
    if sys.platform == "win32":
        monkeypatch.chdir(folder)
    for name in ("samtools", "bcftools"):
        tool = folder / f"{name}.exe"
        if sys.platform == "win32":
            shutil.copyfile(Path(sys.prefix, "Library/bin", tool.name), tool)
        else:
            tool.touch(mode=0o755)
        (meta / f"{name}-1-wgse_0.json").write_text(
            json.dumps(
                {
                    "name": name,
                    "url": f"https://github.com/WGSExtract/wgsextract-cli/releases/download/windows-tools-15/{name}-1-wgse_0.conda",
                    "files": [f"Library/bin/{tool.name}"],
                }
            ),
            encoding="utf-8",
        )
    monkeypatch.setenv("PIXI_PREFIX", str(tmp_path))
    monkeypatch.setattr(windows_native_paths, "read_manifests", lambda _: {})
    monkeypatch.setattr(windows_native_paths, "needs_utf8", lambda path: "日本" in path)
    validate = windows_native_paths.validate_native_paths
    refused = []

    def guard(command, *, env=None):
        name = Path(command[0]).stem
        if name not in {"samtools", "bcftools"}:
            return
        args = ["D:" + arg if arg.startswith("/") else arg for arg in command[1:]]
        with monkeypatch.context() as platform:
            platform.setattr(runtime, "is_windows_host", lambda: True)
            try:
                validate([str(folder / f"{name}.exe"), *args], env=env)
            except WGSExtractError:
                refused.append(command)
                raise

    monkeypatch.setattr(windows_native_paths, "validate_native_paths", guard)
    yield tmp_path / "日本"
    assert refused, "test did not exercise a native path refusal"


@pytest.fixture
def cram(tmp_path, legacy):
    legacy.mkdir()
    ref = tmp_path / "ref.fa"
    ref.write_text(">1\nACGTACGT\n", encoding="ascii")
    source = tmp_path / "sample.cram"
    subprocess.run(
        ["samtools", "view", "-C", "-T", ref, "-o", source, "-"],
        input=b"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:1\tLN:8\nread\t0\t1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII\n",
        check=True,
    )
    for path in tmp_path.glob("ref.fa*"):
        path.rename(legacy / path.name)
    return source, legacy / ref.name


def test_cram_header_retries_without_reference(cram):
    from wgsextract_cli.core.alignment.metadata import get_bam_header

    assert "@SQ\tSN:1" in get_bam_header(*cram)


def test_body_sample_retains_failure_reason(cram):
    from wgsextract_cli.core.alignment.metrics import run_body_sample

    source, ref = cram
    sample = run_body_sample(str(source), ["-T", str(ref)])
    assert sample.reads == 0 and not sample.complete
    assert sample.error and "日本" in sample.error


def test_inspect_ascii_cram_with_unrepresentable_reference(cram, capsys):
    from wgsextract_cli.main import main

    source, ref = cram
    main(["--json", "inspect", "--input", str(source), "--ref", str(ref)])
    result = json.loads(capsys.readouterr().out)
    assert result["exit_code"] == 0
    assert result["metrics"]["inspect_kind"] == "alignment"
    assert not result["metrics"].get("avg_read_len")


def test_readiness_reports_unreadable_header(legacy):
    from wgsextract_cli.core.readiness.data import INCOMPATIBLE, input_items

    source = legacy.with_suffix(".bam")
    source.touch()
    (item,) = input_items("reads sort", argparse.Namespace(input=str(source)))
    assert item.status == INCOMPATIBLE and "header" in item.detail


def test_gtex_normalizes_without_left_alignment(legacy):
    from wgsextract_cli.core.gtex_matches import (
        _FaiEntry,
        _ReferenceSequence,
        normalize_allele,
    )

    ref = legacy.with_suffix(".fa.gz")
    ref.touch()
    with _ReferenceSequence(
        ref,
        {"1": _FaiEntry("1", 10, 3, 10, 11)},
        compressed=True,
        handle=None,
        samtools="samtools",
    ) as sequence:
        assert normalize_allele(
            3, "AA", "A", lambda pos: sequence.base_at("1", pos)
        ) == (3, "AA", "A")


def test_plain_reference_uses_temporary_fasta(legacy, tmp_path):
    from wgsextract_cli.commands.call.setup import plain_reference

    legacy.mkdir()
    ref = legacy / "ref.fa"
    ref.write_bytes(b">1\nACGT\n")
    compressed = ref.with_suffix(".fa.gz")
    compressed.write_bytes(gzip.compress(ref.read_bytes()))
    with plain_reference(str(compressed), str(tmp_path)) as actual:
        assert Path(actual) != ref and Path(actual).read_bytes() == ref.read_bytes()
        assert Path(actual + ".fai").is_file()
    assert not Path(actual).exists()


@pytest.mark.parametrize("launch", [run_command, popen])
def test_required_tool_keeps_error_and_exit_one(legacy, launch):
    with pytest.raises(OSError) as caught:
        launch(["samtools", "view", legacy])
    result = CommandResult("reads convert")
    fail_from_exception(result, caught.value)
    assert result.exit_code == 1
    assert (
        result.error
        and "日本" in result.error.message
        and "ASCII" in result.error.message
    )


def test_unchecked_refusal_is_an_empty_failed_capture(legacy):
    result = run_command(["samtools", "view", legacy], capture_output=True, check=False)
    assert result.returncode == 1 and result.stdout == ""
    assert "日本" in result.stderr and "ASCII" in result.stderr


def test_unchecked_uncaptured_refusal_logs_without_writing_output(
    legacy, tmp_path, caplog
):
    destination = tmp_path / "output"
    with destination.open("wb") as output:
        result = run_command(["samtools", "view", legacy], stdout=output, check=False)
        assert not output.closed
    assert result.returncode == 1 and result.stdout is None and result.stderr is None
    assert not destination.read_bytes() and "日本" in caplog.text


def test_quickcheck_does_not_blame_data_for_a_refused_path(legacy):
    from wgsextract_cli.core.alignment.input import validate_alignment_input

    cram = legacy.with_suffix(".cram")
    cram.write_bytes(b"CRAM" + bytes(40))
    with pytest.raises(WGSExtractError, match="ASCII") as error:
        validate_alignment_input(cram)
    assert "Invalid alignment" not in str(error.value)


def test_inspect_required_header_keeps_reason(legacy, capsys):
    from wgsextract_cli.main import main

    source = legacy.with_suffix(".cram")
    source.write_bytes(b"CRAM" + bytes(40))
    with pytest.raises(SystemExit) as exit_status:
        main(["--json", "inspect", "--input", str(source)])
    result = json.loads(capsys.readouterr().out)
    assert exit_status.value.code == 1
    assert "ASCII" in result["error"]["message"]


def test_unchecked_private_refusal_omits_path(legacy):
    result = run_command(
        ["samtools", "view", legacy], private_arguments=True, check=False
    )
    assert result.returncode == 1 and "ASCII" in result.stderr
    assert "日本" not in str(result)


def test_unchecked_binary_pipe_returns_empty_bytes(legacy):
    result = run_command(
        ["samtools", "view", legacy], stdout=subprocess.PIPE, check=False
    )
    assert result.returncode == 1 and result.stdout == b"" and result.stderr is None


def test_inspect_refused_vcf_header_does_not_invent_sites_only(legacy, capsys):
    from wgsextract_cli.main import main

    source = legacy.with_suffix(".vcf")
    source.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tsample\n1\t10\t.\tA\tC\t.\tPASS\t.\tGT\t0/1\n",
        encoding="ascii",
    )
    main(["--json", "inspect", "--input", str(source)])
    result = json.loads(capsys.readouterr().out)
    assert result["metrics"]["samples"] == 1


def test_refused_index_count_is_not_an_invalid_index(legacy):
    from wgsextract_cli.commands.vcf.repair import input_index_status

    source = legacy.with_suffix(".vcf.gz")
    source.touch()
    Path(f"{source}.tbi").touch()
    with pytest.raises(WGSExtractError, match="ASCII"):
        input_index_status(str(source), "bgzf", 1)


def test_refused_ultima_probe_does_not_report_absent_tags(legacy):
    from wgsextract_cli.core.ultima import flow_data

    result = flow_data(legacy, "@RG\tID:rg\tPL:ULTIMA\tFO:TGCA\n")
    assert not result.flow_aware and result.flow_tags is None
