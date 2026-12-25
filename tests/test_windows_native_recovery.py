"""The same real tool failures with and without the Windows path diagnostic (#3013)."""

import gzip
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from wgsextract_cli.commands.alignment.common import AlignJob
from wgsextract_cli.commands.alignment.reads import _cram_reference
from wgsextract_cli.commands.inspect import InspectParams, run_inspect
from wgsextract_cli.commands.lineage import _require_rcrs
from wgsextract_cli.commands.qc.segments import _validate_inputs
from wgsextract_cli.core import runtime, windows_native_paths
from wgsextract_cli.core.calling_reference import validate_calling_reference
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.ref_library.mitochondrial import CHM13_CHRM_MD5
from wgsextract_cli.core.results import CommandResult, collecting, fail_from_exception


@pytest.fixture
def legacy(tmp_path, monkeypatch):
    # Only translate the diagnostic's view of argv. The subprocess always gets
    # the real paths, including on non-Windows test hosts.
    meta = tmp_path / "conda-meta"
    meta.mkdir()
    folder = tmp_path / "Library/bin"
    folder.mkdir(parents=True)
    for name in ("samtools", "bcftools", "tabix"):
        tool = folder / f"{name}.exe"
        if sys.platform == "win32":
            shutil.copyfile(Path(sys.prefix, "Library/bin", tool.name), tool)
        else:
            tool.touch(mode=0o755)
        (meta / f"{name}-1-wgse_0.json").write_text(
            json.dumps(
                {
                    "url": f"https://github.com/WGSExtract/wgsextract-cli/releases/download/windows-tools-15/{name}-1-wgse_0.conda",
                    "files": [f"Library/bin/{tool.name}"],
                }
            ),
            encoding="utf-8",
        )
    monkeypatch.chdir(folder)
    monkeypatch.setenv("PIXI_PREFIX", str(tmp_path))
    monkeypatch.setattr(windows_native_paths, "read_manifests", lambda _: {})
    monkeypatch.setattr(windows_native_paths, "needs_utf8", lambda path: "日本" in path)
    validate = windows_native_paths.validate_native_paths

    def check(command, **kwargs):
        args = ["D:" + arg if arg.startswith("/") else arg for arg in command[1:]]
        with monkeypatch.context() as platform:
            platform.setattr(runtime, "is_windows_host", lambda: True)
            validate([str(folder / (Path(command[0]).stem + ".exe")), *args], **kwargs)

    return check


@pytest.mark.parametrize(
    "case",
    [
        "qc segments",
        "lineage mt",
        "reads align",
        "site-evidence",
        "inspect vcf",
        "inspect cram",
    ],
)
def test_tool_diagnostic_preserves_result_and_exit(case, legacy, tmp_path, monkeypatch):
    folder = tmp_path / "日本"
    folder.mkdir()
    ref = folder / "reference.fa"
    source = tmp_path / "sample.cram"
    vcf = folder / "calls.vcf.gz"
    if case in {"reads align", "inspect cram"}:
        plain = tmp_path / "reference.fa"
        plain.write_bytes(b">1\nACGTACGT\n")
        subprocess.run(
            ["samtools", "view", "-C", "-T", plain, "-o", source, "-"],
            input=b"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:1\tLN:8\nread\t0\t1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII\n",
            check=True,
        )
        for path in tmp_path.glob("reference.fa*"):
            path.rename(folder / path.name)
        if case == "reads align":
            ref.write_bytes(b"")  # empty dictionary on POSIX
    if case == "lineage mt":
        source = tmp_path / "sample.sam"
        source.write_text(
            f"@SQ\tSN:chrM\tLN:16569\tM5:{CHM13_CHRM_MD5}\n", encoding="ascii"
        )
    if case == "inspect vcf":
        vcf.write_bytes(
            gzip.compress(
                b"##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n1\t10\t.\tA\tC\t.\tPASS\t.\n"
            )
        )
        Path(f"{vcf}.tbi").touch()  # indexed but counts probe fails on every OS

    def run(check):
        monkeypatch.setattr(windows_native_paths, "validate_native_paths", check)
        with collecting(result := CommandResult(command=case)):
            try:
                if case == "qc segments":
                    _validate_inputs([vcf, vcf, vcf])
                elif case == "lineage mt":
                    _require_rcrs(str(source), "chrM", fasta=str(ref))
                elif case == "reads align":
                    _cram_reference(
                        AlignJob(r1=str(source), ref=str(ref), platform="ont")
                    )
                elif case == "site-evidence":
                    validate_calling_reference(
                        str(folder / "sample.bam"), str(tmp_path / "ref.fa")
                    )
                elif case == "inspect vcf":
                    run_inspect(InspectParams(input=vcf))
                else:
                    run_inspect(InspectParams(input=source, ref=ref, cache=False))
            except WGSExtractError as error:
                fail_from_exception(result, error)
        return result

    baseline = run(lambda *args, **kwargs: None)
    actual = run(legacy)
    assert actual.exit_code == baseline.exit_code
    assert actual.metrics == baseline.metrics
    path_warnings = [w for w in actual.warnings if w.code == "windows_native_paths"]
    assert len(path_warnings) == 1
    assert "日本" in path_warnings[0].message
    if case.startswith("inspect"):
        assert actual.exit_code == 0
        if case == "inspect vcf":
            assert (
                "Unknown" in actual.text
                and "Counts not stored" not in actual.text
                and actual.text == baseline.text
            )
    else:
        assert actual.error and baseline.error
        # samtools dict can succeed with an empty dictionary on the empty FASTA.
        if case != "reads align":
            assert actual.exit_code == 1
            assert "Could not check" in actual.error.message
        assert actual.error.kind == baseline.error.kind
        assert (
            actual.error.message
            == baseline.error.message + "\n" + path_warnings[0].message
        )
