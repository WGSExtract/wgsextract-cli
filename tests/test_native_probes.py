"""A probe that could not run is not a negative result (#3013)."""

import subprocess

import pytest

from wgsextract_cli.commands.alignment.common import AlignJob
from wgsextract_cli.commands.alignment.reads import _cram_reference
from wgsextract_cli.commands.inspect import InspectParams, run_inspect, vcf
from wgsextract_cli.commands.lineage import _require_rcrs
from wgsextract_cli.commands.qc.segments import _validate_inputs
from wgsextract_cli.commands.realignment.preparation import (
    RealignJob,
    _input_cram_reference,
)
from wgsextract_cli.core import utils
from wgsextract_cli.core.alignment import metadata
from wgsextract_cli.core.calling_reference import validate_calling_reference
from wgsextract_cli.core.errors import UsageError, WGSExtractError
from wgsextract_cli.core.ref_library import mitochondrial as mito
from wgsextract_cli.core.results import CommandResult, collecting


def fail_tool(cmd, *, check=True, **kwargs):
    if check:
        raise utils.ToolExecutionError(7, cmd, "", "device unreadable")
    return subprocess.CompletedProcess(cmd, 7, "", "device unreadable")


def test_segments_header(tmp_path, monkeypatch):
    source = tmp_path / "calls.vcf"
    sites = tmp_path / "sites.vcf"
    header = "##fileformat=VCFv4.2\n##contig=<ID=1,length=248956422>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tA\n"
    source.write_text(header)
    sites.write_text(header)
    paths = [source, source, sites]
    assert _validate_inputs(paths)[1] == {"1": 248956422}
    sites.write_text(header.replace("248956422", "249250621"))
    with pytest.raises(UsageError, match="same confirmed reference build"):
        _validate_inputs(paths)
    monkeypatch.setattr(metadata, "run_command", fail_tool)
    with pytest.raises(WGSExtractError, match="calls.vcf.*device unreadable"):
        _validate_inputs(paths)


def test_lineage_mt_reference(tmp_path, monkeypatch):
    source = tmp_path / "reads.sam"
    source.write_text(f"@SQ\tSN:chrM\tLN:16569\tM5:{mito.CHM13_CHRM_MD5}\n")
    ref = tmp_path / "mt.fa"
    rcrs, chm13 = mito.pinned_sequences()
    ref.write_bytes(f">MT\n{rcrs}\n".encode())
    with pytest.raises(WGSExtractError, match="reference.*is rCRS"):
        _require_rcrs(str(source), "chrM", fasta=str(ref))
    ref.write_bytes(f">MT\n{chm13}\n".encode())
    assert _require_rcrs(str(source), "chrM", fasta=str(ref)) == mito.CHM13_CHRM
    monkeypatch.setattr(mito, "run_command", fail_tool)
    with pytest.raises(WGSExtractError, match="mt.fa.*device unreadable"):
        _require_rcrs(str(source), "chrM", fasta=str(ref))


def test_cram_reference(tmp_path, monkeypatch):
    reads = tmp_path / "sample.cram"
    ref = tmp_path / "genome.fa"
    ref.write_bytes(b">1\nACGT\n")
    subprocess.run(
        ["samtools", "view", "-C", "-T", ref, "-o", reads, "-"],
        input=b"@SQ\tSN:1\tLN:4\n",
        check=True,
    )
    job = AlignJob(r1=str(reads), ref=str(ref), platform="ont")
    realign = RealignJob(input=str(reads), ref=str(ref))
    ref.write_bytes(b">1\nAAAA\n")
    with pytest.raises(UsageError, match="doesn't match"):
        _cram_reference(job)
    ref.write_bytes(b">1\nACGT\n")
    with monkeypatch.context() as patch:
        patch.setattr(utils, "run_command", fail_tool)
        with pytest.raises(WGSExtractError, match="genome.fa.*device unreadable"):
            _cram_reference(job)
        with pytest.raises(WGSExtractError, match="genome.fa.*device unreadable"):
            _input_cram_reference(realign)
    _cram_reference(job)
    assert job.input_ref == str(ref)
    assert _input_cram_reference(realign) == ["-T", str(ref)]


def test_calling_reference(tmp_path, monkeypatch):
    reads = tmp_path / "reads.sam"
    ref = tmp_path / "ref.fa"
    ref.write_bytes(b">1\nACGT\n")
    reads.write_text("@SQ\tSN:1\tLN:4\n")
    validate_calling_reference(str(reads), str(ref))
    reads.write_text("@HD\tVN:1.6\n")
    with pytest.raises(WGSExtractError, match="header has no @SQ"):
        validate_calling_reference(str(reads), str(ref))
    monkeypatch.setattr(metadata, "run_command", fail_tool)
    with pytest.raises(WGSExtractError, match="reads.sam.*device unreadable"):
        validate_calling_reference(str(reads), str(ref))


@pytest.mark.parametrize("counts", ["stored", "absent", "failed"])
def test_inspect_counts(counts, tmp_path, monkeypatch):
    source = tmp_path / "calls.vcf.gz"
    header = b"##fileformat=VCFv4.2\n##contig=<ID=1,length=248956422>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n1\t1\t.\tA\tC\t.\tPASS\t.\n"
    source.write_bytes(subprocess.check_output(["bgzip", "-c"], input=header))
    subprocess.run(["tabix", "-p", "vcf", source], check=True)

    def probe(cmd, **kwargs):
        if cmd[1] in ("index", "-l"):
            if counts == "failed":
                return fail_tool(cmd, **kwargs)
            if counts == "absent" and cmd[1] == "index":
                return subprocess.CompletedProcess(cmd, 0, "", "")
        return utils.run_command(cmd, **kwargs)

    monkeypatch.setattr(vcf, "run_command", probe)
    with collecting(result := CommandResult(command="inspect")):
        run_inspect(InspectParams(input=source))
    assert result.exit_code == 0
    assert result.details["records"] == (1 if counts == "stored" else None)
    assert ("Counts not stored" in result.text) == (counts == "absent")
    if counts == "failed":
        assert "Unknown" in result.text and "re-index" not in result.text
        errors = [
            w.message for w in result.warnings if "device unreadable" in w.message
        ]
        assert len(errors) == 1 and str(source) in errors[0]
    else:
        assert result.details["present_contigs"] == ["1"]


def test_cram_header_retry(monkeypatch):
    def view(cmd, **kwargs):
        if "-T" in cmd:
            return fail_tool(cmd, **kwargs)
        return subprocess.CompletedProcess(cmd, 0, "@SQ\tSN:1\tLN:4\n", "")

    monkeypatch.setattr(metadata, "run_command", view)
    with collecting(result := CommandResult(command="inspect")):
        assert metadata.get_bam_header("sample.cram", "genome.fa").startswith("@SQ")
    assert not result.warnings


def test_indexed_contigs_failure_is_not_an_empty_index(tmp_path, monkeypatch):
    from wgsextract_cli.core import variant_files

    source = tmp_path / "calls.vcf.gz"
    source.touch()
    (tmp_path / "calls.vcf.gz.tbi").touch()
    monkeypatch.setattr(variant_files, "run_command", fail_tool)
    with pytest.raises(WGSExtractError, match="calls.vcf.gz.*device unreadable"):
        variant_files.vcf_index_chromosomes(source)
    with collecting(result := CommandResult(command="inspect")):
        for _ in range(2):
            assert (
                utils.optional_probe(variant_files.vcf_index_chromosomes, source)
                is None
            )
    assert [w.code for w in result.warnings] == ["probe_failed"]
