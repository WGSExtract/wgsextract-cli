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
from wgsextract_cli.core.file_probes import optional_probe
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
            assert optional_probe(variant_files.vcf_index_chromosomes, source) is None
    assert [w.code for w in result.warnings] == ["probe_failed"]


def test_failed_ultima_flow_check_cannot_select_short_read_defaults(monkeypatch):
    from wgsextract_cli.core import ultima

    monkeypatch.setattr(ultima, "run_command", fail_tool)
    with pytest.raises(
        WGSExtractError, match="flow tags.*reads.cram.*device unreadable"
    ):
        ultima.flow_data("reads.cram", "@RG\tID:x\tPL:ULTIMA\tFO:TGCA\n")


def test_unreadable_alignment_cannot_supply_a_sample_name(tmp_path):
    from wgsextract_cli.core.sample_ploidy import alignment_samples

    with pytest.raises(WGSExtractError, match="header.*missing.bam"):
        alignment_samples(str(tmp_path / "missing.bam"))


def test_failed_platform_probe_can_recover_without_changing_reads(
    tmp_path, monkeypatch
):
    from wgsextract_cli.core.alignment import sequencing

    reads = tmp_path / "reads.sam"
    reads.write_bytes(b"@SQ\tSN:1\tLN:4\n@RG\tID:x\tPL:ONT\n")
    with collecting(result := CommandResult(command="inspect")):
        with monkeypatch.context() as patch:
            patch.setattr(metadata, "run_command", fail_tool)
            patch.setattr(sequencing, "run_command", fail_tool)
            assert sequencing.input_platform(reads) is None
        assert sequencing.input_platform(reads) == "ont"
    assert any("device unreadable" in w.message for w in result.warnings)


@pytest.mark.parametrize("name", ["reads.bam", "calls.vcf"])
def test_required_header_missing_dependency(name, monkeypatch):
    from wgsextract_cli.core import dependencies
    from wgsextract_cli.core.results import fail_from_exception

    monkeypatch.setattr(dependencies, "get_tool_path", lambda tool: None)
    with pytest.raises(WGSExtractError) as failed:
        metadata.get_bam_header(name)
    result = CommandResult(command="inspect")
    fail_from_exception(result, failed.value)
    assert result.exit_code == 3 and name in result.error.message


def test_probe_does_not_swallow_interruption(monkeypatch):
    def stop(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(metadata, "run_command", stop)
    with pytest.raises(KeyboardInterrupt):
        metadata.get_bam_header("reads.cram", "ref.fa")


def test_unindexed_microarray_target_uses_original_table(tmp_path):
    from wgsextract_cli.commands.microarray.vcf import _prepare_vcf_target_tab_for_input

    targets = tmp_path / "sites.tsv"
    targets.write_bytes(b"1\t1\trs1\n")
    assert _prepare_vcf_target_tab_for_input(
        str(targets), "calls.vcf.gz", str(tmp_path), ["1"]
    ) == str(targets)


def test_failed_tabix_cannot_confirm_resource_bounds(tmp_path, monkeypatch):
    from wgsextract_cli.commands.annotate import resource_ref_check

    resource = tmp_path / "sites.tsv.gz"
    resource.touch()
    (tmp_path / "sites.tsv.gz.tbi").touch()
    monkeypatch.setattr(resource_ref_check, "run_command", fail_tool)
    with pytest.raises(WGSExtractError, match="sites.tsv.gz.*device unreadable"):
        resource_ref_check._probe_indexed_out_of_bounds(
            str(resource), {"1": 100}, resource.name, "scores", is_vcf=False
        )


def test_microarray_missing_reference_bases_are_explained(tmp_path, monkeypatch):
    from wgsextract_cli.core.microarray import ref_bases

    ref = tmp_path / "genome.fa"
    ref.write_bytes(b">1\nACGT\n")
    (tmp_path / "genome.fa.fai").write_bytes(b"1\t4\t3\t4\t5\n")
    monkeypatch.setattr(ref_bases, "run_command", fail_tool)
    with collecting(result := CommandResult(command="microarray")):
        assert ref_bases.fetch_fasta_bases(ref, {"1": [2]}) == {}
    assert any(
        "device unreadable" in w.message and str(ref) in w.message
        for w in result.warnings
    )
