"""Focused deepvariant gvcf regressions."""

import os
from pathlib import Path

import pytest

from tests.cli_helpers import run_wgsextract
from tests.disk_volumes import GIB
from tests.htslib_helpers import soft_mask_reference, vcf_body, vcf_calls
from tests.test_caller_ploidy import sex_par as sex_par
from tests.test_deepvariant import (
    STAGES,
    call,
    call_with_evidence,
    evidence_state,
    rerun,
    visible,
    woman_sample,
)
from tests.test_deepvariant import (
    apple as apple,
)
from tests.test_deepvariant import (
    arm64 as arm64,
)
from tests.test_deepvariant import (
    big_cram as big_cram,
)
from tests.test_deepvariant import (
    dv as dv,
)
from tests.test_deepvariant import (
    genome_fai as genome_fai,
)
from tests.test_deepvariant import (
    linux_native as linux_native,
)
from tests.test_deepvariant import (
    linux_x86 as linux_x86,
)
from tests.test_deepvariant import (
    mac_native as mac_native,
)
from tests.test_deepvariant import (
    rosetta as rosetta,
)
from tests.test_deepvariant import (
    ultima_gpu as ultima_gpu,
)
from wgsextract_cli.commands.vcf import deepvariant
from wgsextract_cli.core.alignment import memory as alignment_memory
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.reference_evidence import (
    INDEX_ROLE,
    ROLE,
    State,
    parse_provenance,
)
from wgsextract_cli.core.utils import (
    WGSExtractError,
    run_command,
)


@pytest.mark.parametrize("engine", ["image", "wgse-deepvariant"])
def test_gvcf_tells_confident_reference_from_bases_without_reads_863(
    dv, request, engine
):
    """Issue #863: DeepVariant writes bases without reads as 0/0 blocks with
    GQ 0 and MIN_DP 0. --reference-evidence gvcf publishes its gVCF beside
    the unchanged VCF, and those bases read as uncovered, not reference."""
    if engine == "wgse-deepvariant":
        dv = request.getfixturevalue("linux_native")
    outputs = call_with_evidence(dv)

    assert vcf_calls(dv.out / "s_snp.indel.deepvariant.vcf.gz") == dv.sample.calls
    gvcf = outputs[ROLE]
    assert Path(gvcf.path).name == "s_snp.indel.deepvariant.g.vcf.gz"
    assert outputs[INDEX_ROLE].path == gvcf.path + ".tbi"
    assert gvcf.metrics["engine"] == "deepvariant"
    assert gvcf.metrics["quality_model"] == "gq"
    # snp_sample's reads cover 500-2499 at 20x.
    assert evidence_state(gvcf.path, "chr1", 100) is State.UNCOVERED
    assert evidence_state(gvcf.path, "chr1", 1500) is State.CALLABLE_REFERENCE
    assert evidence_state(gvcf.path, "chr1", 1000) is State.VARIANT
    assert not (dv.out / deepvariant.WORK_DIRECTORY).exists()


def test_1654_deepvariant_keeps_soft_masked_reference_blocks(dv):
    plain = call_with_evidence(dv, "chr1:900-1100")
    dv.sample.ref = soft_mask_reference(dv.sample.ref, dv.tmp / "masked.fa", 900, 1100)
    dv.out = dv.tmp / "masked"
    masked = call_with_evidence(dv, "chr1:900-1100")

    for role in ("variants", ROLE):
        assert vcf_body(masked[role].path) == vcf_body(plain[role].path)
    assert vcf_calls(masked["variants"].path, "chr1:900-1100") == dv.sample.calls[:1]
    assert evidence_state(masked[ROLE].path, "chr1", 950) is State.CALLABLE_REFERENCE


def test_a_missing_gvcf_is_written_again_by_a_rerun_863(dv):
    """Issue #863: the gVCF and its index are outputs of the final stage. An
    interrupted postprocess_variants reruns alone; a deleted gVCF reruns
    DeepVariant, whose stages' work is gone; nothing missing reruns nothing."""
    dv.deepvariant.fail("postprocess_variants", write=False)
    with pytest.raises(WGSExtractError, match="resume"):
        call(dv, "--reference-evidence", "gvcf")
    assert visible(dv.out) == []
    rerun(dv, "--reference-evidence", "gvcf")
    assert dv.deepvariant.stages() == ["postprocess_variants"]
    gvcf = dv.out / "s_snp.indel.deepvariant.g.vcf.gz"
    assert evidence_state(gvcf, "chr1", 1500) is State.CALLABLE_REFERENCE

    gvcf.unlink()
    rerun(dv, "--reference-evidence", "gvcf")
    assert dv.deepvariant.stages() == STAGES
    assert evidence_state(gvcf, "chr1", 1500) is State.CALLABLE_REFERENCE

    dv.deepvariant.clear()
    assert ROLE in call_with_evidence(dv)
    assert dv.deepvariant.stages() == []


@pytest.mark.parametrize("engine", ["image", "native-0.4.0"])
def test_1103_a_womans_chry_has_no_raw_records_and_is_excluded(dv, request, engine):
    """Issues #1103/#863: ploidy-0 intervals (a woman's chrY) are left out of
    calling, so the gVCF has no records there; its provenance must say they
    were excluded, or they would read as bases nobody could read."""
    if engine == "native-0.4.0":
        dv = request.getfixturevalue("linux_native")
        dv.deepvariant.set_native_version("0.4.0")
    dv.sample = woman_sample(dv)
    gvcf = call_with_evidence(dv)[ROLE]

    assert gvcf.metrics["sex"] == "F"
    assert gvcf.metrics["ploidy_zero"] == "chrY:1-3000"
    records = run_command(
        ["bcftools", "view", "-H", gvcf.path], capture_output=True
    ).stdout
    assert not any(line.startswith("chrY\t") for line in records.splitlines())
    assert evidence_state(gvcf.path, "chrY", 1500) is State.EXCLUDED_BY_POLICY
    assert evidence_state(gvcf.path, "chr1", 1500) is State.CALLABLE_REFERENCE


@pytest.mark.parametrize("engine", ["image", "local"])
def test_1491_ploidy_exclusions_do_not_exceed_parallel_command_limit(
    dv, engine, monkeypatch
):
    """A decoy-heavy reference cannot fit its ploidy selection in one argument."""
    decoys = tuple(f"decoy_{i:04d}_" + "alt_" * 20 for i in range(3300))
    dv.sample = woman_sample(dv, extra_contigs=decoys)
    dv.out = dv.tmp / "calls with spaces"
    if engine == "local":
        monkeypatch.chdir(dv.tmp)
        monkeypatch.setenv("PATH", f"deepvariant/bin{os.pathsep}{os.environ['PATH']}")
        clear_tool_caches()

    gvcf = call_with_evidence(dv)[ROLE]

    assert evidence_state(gvcf.path, "chr1", 1500) is State.CALLABLE_REFERENCE
    assert evidence_state(gvcf.path, decoys[-1], 1500) is State.CALLABLE_REFERENCE
    assert evidence_state(gvcf.path, "chrY", 1500) is State.EXCLUDED_BY_POLICY


@pytest.mark.parametrize("with_gvcf", [False, True])
def test_1103_bounded_native_call_publishes_full_par_and_ploidy_policy(
    linux_native,
    sex_par,
    with_gvcf,
):
    """#1103: a deletion can reach PAR beyond the requested calling slice."""
    dv = linux_native
    dv.deepvariant.set_native_version("0.4.0")
    dv.sample = sex_par
    dv.sample.ref = str(sex_par.ref)
    run_wgsextract("sample", "set", "--input", str(sex_par.bam), "--sex", "Male")
    boundary = sex_par.boundary
    call(
        dv,
        "--model-type",
        "WGS",
        "--region",
        f"chrX:{boundary - 50}-{boundary}",
        *(["--reference-evidence", "gvcf"] if with_gvcf else []),
    )
    (bed,) = (dv.out / ".deepvariant.policy").glob("par-*.bed")
    # contract: PAR membership tests the full simplified deletion, beyond selection.
    assert bed.read_text(encoding="utf-8") == f"chrX\t{boundary}\t{boundary + 2000}\n"
    names = ["sample_snp.indel.deepvariant.vcf.gz"]
    if with_gvcf:
        names.append("sample_snp.indel.deepvariant.g.vcf.gz")
    for name in names:
        header = run_command(
            ["bcftools", "view", "-h", str(dv.out / name)], capture_output=True
        ).stdout
        policy = next(p for row in header.splitlines() if (p := parse_provenance(row)))
        assert policy.record_ploidy("chrX", boundary, boundary) == 1
        assert policy.record_ploidy("chrX", boundary, boundary + 1) == 2
        assert policy.record_ploidy("chrX", boundary + 1, boundary + 1) == 2


def test_a_rerun_over_more_excluded_bases_rewrites_the_gvcf_provenance_863(dv):
    """#863 review: widening a woman's chrY selection leaves every stage
    command alike (chrY isn't called), but the gVCF's provenance must grow
    with it, or the new chrY bases read as not assessed."""
    dv.sample = woman_sample(dv)
    call_with_evidence(dv, "chr1:1-3000 chrY:1-100")
    gvcf = call_with_evidence(dv, "chr1:1-3000 chrY:1-200")[ROLE]

    assert gvcf.metrics["region"] == "chr1:1-3000,chrY:1-200"
    assert gvcf.metrics["ploidy_zero"] == "chrY:1-200"
    assert evidence_state(gvcf.path, "chrY", 150) is State.EXCLUDED_BY_POLICY


@pytest.mark.parametrize("selection", ["bed", "thousands"])
def test_the_gvcf_records_the_bases_it_assessed_not_the_selection_863(dv, selection):
    """#863 review: a BED --region was recorded by name, so moving or
    editing it changed what a published gVCF assessed, and "1,001" split
    the recorded region apart; either read callable bases as not assessed."""
    if selection == "bed":
        bed = dv.tmp / "target.bed"
        bed.write_text("chr1\t1000\t2000\n", encoding="utf-8")
        region = str(bed)
    else:
        region = "chr1:1,001-2,000"
    gvcf = call_with_evidence(dv, region)[ROLE]
    if selection == "bed":
        bed.unlink()

    assert gvcf.metrics["region"] == "chr1:1001-2000"
    assert evidence_state(gvcf.path, "chr1", 1500) is State.CALLABLE_REFERENCE
    assert evidence_state(gvcf.path, "chr1", 2500) is State.NOT_ASSESSED


def test_turning_on_the_gvcf_in_a_finished_outdir_keeps_the_ram_check_863(
    dv, monkeypatch, ram
):
    """#863 review: --reference-evidence gvcf reruns every stage of a
    finished VCF-only run, but its journal records made the RAM shortfall a
    warning; with nothing kept, the run is refused as a fresh one is."""
    call(dv)
    ram(4 * GIB)
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 4 * GIB)
    dv.deepvariant.clear()
    with pytest.raises(WGSExtractError, match=r"this computer has 4\.0 GiB"):
        call(dv, "--reference-evidence", "gvcf")
    assert dv.deepvariant.stages() == []
