"""Tests for Stage 3 of #2324: direct ``wgsextract microarray make`` export from ``.cfa``."""

from __future__ import annotations

import gzip
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fast_htslib_queries import (
    _PYSAM_LOCK,
    _pysam,
    install_fast_htslib_queries,
)
from tests.htslib_helpers import needs_htslib, write_fasta
from tests.microarray_helpers import kit_text
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip_index_text, fast_tabix_tsv
from wgsextract_cli import api
from wgsextract_cli.api._specs.consensus import ConsensusCfastaParams
from wgsextract_cli.api._specs.microarray import MicroarrayMakeParams
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.microarray import aadr
from wgsextract_cli.core.raw.cfasta_targets import _format_site_record

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


def test_target_before_deleted_insertion_anchor_is_a_spanning_indel() -> None:
    record = _format_site_record("chr1", 1, "A", "A", "=")
    assert record is not None
    assert record.split("\t")[3:5] == ["AN", "A,<NON_REF>"]


def _install_safe_terminate_trees(monkeypatch: pytest.MonkeyPatch) -> None:
    real_registry_terminate = process_registry.terminate_trees
    real_utils_terminate = core_utils.terminate_trees

    def _real_processes(processes: Sequence[Any]) -> list[Any]:
        return [
            proc
            for proc in processes
            if isinstance(pid := getattr(proc, "pid", None), int) and pid > 0
        ]

    def _safe_registry_terminate(processes: Sequence[Any]) -> None:
        if real := _real_processes(processes):
            real_registry_terminate(real)

    def _safe_utils_terminate(processes: Sequence[Any]) -> None:
        if real := _real_processes(processes):
            real_utils_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_registry_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_utils_terminate)


@pytest.fixture(autouse=True)
def _fast_cfasta_microarray_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_safe_terminate_trees(monkeypatch)
    install_fast_htslib_queries(monkeypatch)


def _fast_write_fasta(path: Path, contigs: dict[str, str]) -> Path:
    if _pysam is None:
        return write_fasta(path, contigs)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for name, seq in contigs.items():
        lines.append(f">{name}\n")
        for start in range(0, len(seq), 80):
            lines.append(seq[start : start + 80] + "\n")
    path.write_bytes("".join(lines).encode("utf-8"))
    with _PYSAM_LOCK:
        _pysam.faidx(str(path))
    return path


def _write_gvcf(path: Path, body: str, contigs: dict[str, int]) -> Path:
    header = (
        "##fileformat=VCFv4.2\n"
        "##GVCFBlock0-99=minGQ=0(inclusive),maxGQ=99(exclusive)\n"
        + "".join(f"##contig=<ID={c},length={n}>\n" for c, n in contigs.items())
        + '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">\n'
        '##ALT=<ID=NON_REF,Description="Any non-reference allele">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Min block depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSample1\n"
    )
    return Path(fast_bgzip_index_text(path, header + body))


def _data_rows(kit_path: Path) -> list[str]:
    return [
        line
        for line in kit_text(kit_path).splitlines()
        if line and not line.startswith("#")
    ]


@needs_htslib
def test_cfasta_combined_kit_and_vendor_match_gvcf_exactly(tmp_path: Path) -> None:
    # Build a synthetic GRCh37-named reference with SNVs, hom-ref, deletion, insertion, and unread sites.
    library = tmp_path / "library"
    body_dir = library / "raw_file_templates" / "body"
    head_dir = library / "raw_file_templates" / "head"
    body_dir.mkdir(parents=True)
    head_dir.mkdir(parents=True)

    chr1_seq = "ACGTACGTACGTACGTACGT" * 5  # 100 bp
    chrm_seq = "GATCACAGGTCTATCACCCT"  # 20 bp
    ref = _fast_write_fasta(library / "hg19.fa", {"chr1": chr1_seq, "chrM": chrm_seq})

    # Target SNP tab (bgzipped + tabix-indexed as required by bcftools) + minimal 23andMe_V5 template.
    target_tab = Path(
        fast_tabix_tsv(
            tmp_path / "targets.tab.gz",
            "chr1\t1\trs1\n"
            "chr1\t2\trs2\n"
            "chr1\t5\trs3\n"
            "chr1\t10\trs4\n"
            "chr1\t15\trs5\n"
            "chr1\t50\trs6\n"
            "chrM\t5\trsM5\n",
        )
    )
    (head_dir / "23andMe_V4.txt").write_text(
        "# rsid\tchromosome\tposition\tgenotype\n", encoding="utf-8", newline="\n"
    )
    (body_dir / "23andMe_V4.txt").write_text(
        "rs1\t1\t1\n"
        "rs2\t1\t2\n"
        "rs3\t1\t5\n"
        "rs4\t1\t10\n"
        "rs5\t1\t15\n"
        "rs6\t1\t50\n"
        "rsM5\tMT\t5\n",
        encoding="utf-8",
        newline="\n",
    )

    # Proper non-overlapping gVCF blocks (as produced by DeepVariant/GATK/bcftools):
    # chr1:1 = hom-ref (A -> AA)
    # chr1:2 = het SNV (C/T -> CT)
    # chr1:5 = hom-alt SNV (A->G -> GG)
    # chr1:9-11 = het deletion covering pos 10 -> non-SNV (--)
    # chr1:15 = insertion anchor with hom-ref base -> non-SNV (--) per #1249
    # chr1:50 = unread (outside reference blocks -> N -> --)
    # chrM:5 = hom-alt SNV (A->G -> GG in CombinedKit, G in 23andMe MT)
    gvcf_body = (
        "chr1\t1\t.\tA\t<NON_REF>\t50\tPASS\tEND=1\tGT:MIN_DP:GQ\t0/0:30:50\n"
        "chr1\t2\t.\tC\tT\t50\tPASS\t.\tGT:DP:GQ\t0/1:30:50\n"
        "chr1\t3\t.\tG\t<NON_REF>\t50\tPASS\tEND=4\tGT:MIN_DP:GQ\t0/0:30:50\n"
        "chr1\t5\t.\tA\tG\t50\tPASS\t.\tGT:DP:GQ\t1/1:30:50\n"
        "chr1\t6\t.\tC\t<NON_REF>\t50\tPASS\tEND=8\tGT:MIN_DP:GQ\t0/0:30:50\n"
        "chr1\t9\t.\tACG\tA\t50\tPASS\t.\tGT:DP:GQ\t0/1:30:50\n"
        "chr1\t12\t.\tT\t<NON_REF>\t50\tPASS\tEND=14\tGT:MIN_DP:GQ\t0/0:30:50\n"
        "chr1\t15\t.\tG\tGTT\t50\tPASS\t.\tGT:DP:GQ\t0/1:30:50\n"
        "chr1\t16\t.\tT\t<NON_REF>\t50\tPASS\tEND=20\tGT:MIN_DP:GQ\t0/0:30:50\n"
        "chrM\t1\t.\tG\t<NON_REF>\t50\tPASS\tEND=4\tGT:MIN_DP:GQ\t0/0:40:60\n"
        "chrM\t5\t.\tA\tG\t50\tPASS\t.\tGT:DP:GQ\t1/1:40:60\n"
        "chrM\t6\t.\tC\t<NON_REF>\t50\tPASS\tEND=20\tGT:MIN_DP:GQ\t0/0:40:60\n"
    )
    gvcf = _write_gvcf(
        tmp_path / "sample.vcf.gz",
        gvcf_body,
        {"chr1": len(chr1_seq), "chrM": len(chrm_seq)},
    )

    # 1. Baseline: gVCF -> microarray (CombinedKit + 23andMe_V4)
    gvcf_out = tmp_path / "from_gvcf"
    api.microarray.make(
        MicroarrayMakeParams(
            input=gvcf,
            ref=ref,
            ref_vcf_tab=target_tab,
            outdir=gvcf_out,
            formats="all,23andme_v4",
            min_dp=0,
            min_gq=0,
        )
    )
    gvcf_combined = _data_rows(gvcf_out / "sample_CombinedKit.txt")
    gvcf_23 = _data_rows(gvcf_out / "sample_23andMe_V4.zip")

    # 2. Convert gVCF -> indexed .cfa.gz -> microarray
    cfa_dir = tmp_path / "cfa"
    api.consensus.cfasta(ConsensusCfastaParams(input=gvcf, ref=ref, outdir=cfa_dir))
    cfa_gz = cfa_dir / "sample.cfa.gz"

    cfa_out = tmp_path / "from_cfa_gz"
    res = api.microarray.make(
        MicroarrayMakeParams(
            input=cfa_gz,
            ref=ref,
            ref_vcf_tab=target_tab,
            outdir=cfa_out,
            formats="all,23andme_v4",
        )
    )
    assert res.exit_code == 0
    cfa_combined = _data_rows(cfa_out / "sample_CombinedKit.txt")
    cfa_23 = _data_rows(cfa_out / "sample_23andMe_V4.zip")
    assert cfa_combined == gvcf_combined
    assert cfa_23 == gvcf_23

    # Verify expected genotypes explicitly (hom-ref, het, hom-alt, deletion->--, unread->--).
    calls = {line.split("\t")[0]: line.split("\t")[3] for line in cfa_combined}
    assert calls["rs1"] == "AA"
    assert calls["rs2"] == "CT"
    assert calls["rs3"] == "GG"
    assert calls["rs4"] == "--"
    assert calls["rs5"] == "--"
    assert calls["rs6"] == "--"
    assert calls["rsM5"] == "GG"

    # 3. Reuse check: running again with unchanged .cfa.gz reuses outputs.
    res_reuse = api.microarray.make(
        MicroarrayMakeParams(
            input=cfa_gz,
            ref=ref,
            ref_vcf_tab=target_tab,
            outdir=cfa_out,
            formats="all,23andme_v4",
        )
    )
    assert res_reuse.exit_code == 0
    assert any(out.metrics.get("reused") for out in res_reuse.outputs)

    # 4. Unindexed plain .cfa streaming fallback matches identically.
    plain_cfa = tmp_path / "plain" / "sample.cfa"
    plain_cfa.parent.mkdir()
    plain_cfa.write_bytes(gzip.decompress(cfa_gz.read_bytes()))
    plain_out = tmp_path / "from_plain_cfa"
    api.microarray.make(
        MicroarrayMakeParams(
            input=plain_cfa,
            ref=ref,
            ref_vcf_tab=target_tab,
            outdir=plain_out,
            formats="all,23andme_v4",
        )
    )
    assert _data_rows(plain_out / "sample_CombinedKit.txt") == gvcf_combined
    assert _data_rows(plain_out / "sample_23andMe_V4.zip") == gvcf_23


@needs_htslib
def test_cfasta_aadr_export_matches_gvcf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pin a small synthetic AADR panel on GRCh37 so the test runs offline in <1s.
    markers = (
        aadr.AADRMarker("rsA1", "1", "0.001", 10, "A", "G", True),
        aadr.AADRMarker("rsA2", "1", "0.002", 20, "C", "T", True),
        aadr.AADRMarker("rsA3", "1", "0.003", 30, "G", "A", True),
        aadr.AADRMarker("rsA4", "1", "0.004", 40, "T", "C", True),
    )
    monkeypatch.setattr(
        aadr, "aadr_markers", lambda _panel, _reflib=None: iter(markers)
    )
    import hashlib

    from wgsextract_cli.core import aadr_resources

    aadr_file = aadr_resources.aadr_ho_1240k_path(str(tmp_path))
    aadr_file.parent.mkdir(parents=True, exist_ok=True)
    aadr_file.write_bytes(b"synthetic")
    monkeypatch.setattr(
        aadr_resources,
        "AADR_HO_1240K_SHA256",
        hashlib.sha256(aadr_file.read_bytes()).hexdigest(),
    )

    seq = ["A"] * 100
    seq[9] = "A"
    seq[19] = "C"
    seq[29] = "G"
    seq[39] = "T"
    ref = _fast_write_fasta(tmp_path / "hg19.fa", {"chr1": "".join(seq)})

    gvcf_body = (
        "chr1\t1\t.\tA\t<NON_REF>\t50\tPASS\tEND=35\tGT:MIN_DP:GQ\t0/0:30:50\n"
        "chr1\t10\t.\tA\tG\t50\tPASS\t.\tGT:DP:GQ\t0/0:30:50\n"
        "chr1\t20\t.\tC\tT\t50\tPASS\t.\tGT:DP:GQ\t0/1:30:50\n"
        "chr1\t30\t.\tG\tA\t50\tPASS\t.\tGT:DP:GQ\t1/1:30:50\n"
    )
    gvcf = _write_gvcf(tmp_path / "sample.vcf.gz", gvcf_body, {"chr1": 100})

    gvcf_out = tmp_path / "aadr_gvcf"
    api.microarray.make(
        MicroarrayMakeParams(
            input=gvcf,
            ref=ref,
            outdir=gvcf_out,
            formats="aadr_ho",
            min_dp=0,
            min_gq=0,
        )
    )

    cfa_dir = tmp_path / "cfa"
    api.consensus.cfasta(ConsensusCfastaParams(input=gvcf, ref=ref, outdir=cfa_dir))
    cfa = cfa_dir / "sample.cfa.gz"

    cfa_out = tmp_path / "aadr_cfa"
    res = api.microarray.make(
        MicroarrayMakeParams(input=cfa, ref=ref, outdir=cfa_out, formats="aadr_ho")
    )
    assert res.exit_code == 0

    import zipfile

    g_zip = gvcf_out / "sample_AADR_ho.zip"
    d_zip = cfa_out / "sample_AADR_ho.zip"
    assert g_zip.is_file(), f"Missing {g_zip.name}"
    assert d_zip.is_file(), f"Missing {d_zip.name}"
    with zipfile.ZipFile(g_zip) as gz, zipfile.ZipFile(d_zip) as dz:
        for suffix in (".geno", ".snp", ".ind", ".bed", ".bim", ".fam"):
            member = f"sample_AADR_ho{suffix}"
            assert dz.read(member) == gz.read(member)
        # Explicit EIGENSTRAT dosage check: 0/0->2, 0/1->1, 1/1->0, unread(40)->9.
        assert dz.read("sample_AADR_ho.geno").decode("utf-8").splitlines() == [
            "2",
            "1",
            "0",
            "9",
        ]


def test_cfasta_microarray_rejects_sample_and_dp_gq_flags(tmp_path: Path) -> None:
    cfa = tmp_path / "sample.cfa"
    cfa.write_text(
        ">chr1 [LN=4] [format=wgse-consensus-fasta/1]\nACGT\n", encoding="utf-8"
    )
    r_sample = api.microarray.make(
        MicroarrayMakeParams(input=cfa, sample="S1", formats="all"), check=False
    )
    assert r_sample.exit_code == 2
    assert r_sample.error is not None
    assert "single sample" in r_sample.error.message

    r_dp = api.microarray.make(
        MicroarrayMakeParams(input=cfa, min_dp=10, formats="all"), check=False
    )
    assert r_dp.exit_code == 2
    assert r_dp.error is not None
    assert "per-site DP/GQ" in r_dp.error.message


@needs_htslib
def test_cfasta_microarray_review_regressions(tmp_path: Path) -> None:
    library = tmp_path / "library"
    head_dir = library / "raw_file_templates" / "head"
    body_dir = library / "raw_file_templates" / "body"
    head_dir.mkdir(parents=True)
    body_dir.mkdir(parents=True)

    chr1_seq = "ACGTACGTACGTACGTACGT" + ("A" * 40)
    chry_seq = "GATCACAGGTCTATCACCCT"
    ref = _fast_write_fasta(library / "hg19.fa", {"chr1": chr1_seq, "chrY": chry_seq})
    # Test targets:
    # - rsDelAnchor at chr1:9 (immediately left of chr1:10 'D' het-del -> -- per #1249)
    # - rs1 at chr1:1 ('A' -> AA)
    # - rsY at chrY:5 (chrY is all-N in female cfa -> retained as '--' with absent_contig)
    tab = Path(
        fast_tabix_tsv(
            tmp_path / "targets.tab.gz",
            "chr1\t1\trs1\nchr1\t9\trsDelAnchor\nchrY\t5\trsY\n",
        )
    )
    (head_dir / "23andMe_V4.txt").write_text(
        "# rsid\tchromosome\tposition\tgenotype\n", encoding="utf-8", newline="\n"
    )
    (body_dir / "23andMe_V4.txt").write_text(
        "rs1\t1\t1\nrsDelAnchor\t1\t9\nrsY\tY\t5\n", encoding="utf-8", newline="\n"
    )
    # Female .cfa with whitespace in sample name, het-del at chr1:10 ('D'), all-N chrY.
    seq_chars = list(chr1_seq)
    seq_chars[9] = "D"  # pos10 = 1-based 10 -> pos9 (left anchor) must become '--'
    cfa = tmp_path / "My Sample.cfa.gz"
    cfa.write_bytes(
        gzip.compress(
            (
                f">chr1 [LN={len(chr1_seq)}] [name=Alice Smith] [format=wgse-consensus-fasta/1]\n"
                + "".join(seq_chars)
                + "\n"
                + f">chrY [LN={len(chry_seq)}]\n"
                + ("N" * len(chry_seq))
                + "\n"
            ).encode()
        )
    )

    out1 = tmp_path / "out1"
    res1 = api.microarray.make(
        MicroarrayMakeParams(
            input=cfa,
            ref=ref,
            ref_vcf_tab=tab,
            outdir=out1,
            formats="all",
            call_reasons=True,
        )
    )
    assert res1.exit_code == 0
    # Input filenames strip to My Sample / My_Sample depending on template_prefix; read actual kit.
    kits = list(out1.glob("*_CombinedKit.txt"))
    assert len(kits) == 1
    rows = _data_rows(kits[0])
    calls = {line.split("\t")[0]: line.split("\t")[3] for line in rows}
    assert calls["rs1"] == "AA"
    assert calls["rsDelAnchor"] == "--"
    assert calls["rsY"] == "--"
    reasons_files = list(out1.glob("*_reasons.tsv"))
    assert len(reasons_files) == 1
    assert "absent_contig" in reasons_files[0].read_text(encoding="utf-8")

    # Re-run into the exact same outdir with comma-separated --region (exercises tabix -f + multi-region).
    res2 = api.microarray.make(
        MicroarrayMakeParams(
            input=cfa,
            ref=ref,
            ref_vcf_tab=tab,
            outdir=out1,
            formats="all",
            region="chr1:1-5,chrY:1-10",
        )
    )
    assert res2.exit_code == 0
    calls2 = {
        line.split("\t")[0]: line.split("\t")[3]
        for line in _data_rows(list(out1.glob("*_CombinedKit.txt"))[0])
    }
    assert calls2["rs1"] == "AA"
    assert calls2.get("rsDelAnchor", "--") == "--"

    # Build / length mismatch between .cfa and --ref must raise cleanly.
    wrong_ref = _fast_write_fasta(
        tmp_path / "wrong_ref.fa", {"chr1": "ACGT" * 25, "chrY": chry_seq}
    )
    bad = api.microarray.make(
        MicroarrayMakeParams(
            input=cfa, ref=wrong_ref, ref_vcf_tab=tab, outdir=tmp_path / "bad"
        ),
        check=False,
    )
    assert bad.exit_code != 0 and bad.error is not None
    assert "length mismatch" in bad.error.message

    # Region-sliced .cfa (>chr1:1-60) must map coordinates properly instead of all '--'.
    sliced = tmp_path / "sliced.cfa"
    sliced.write_text(
        f">chr1:1-{len(chr1_seq)} [LN={len(chr1_seq)}] [name=Alice]\n"
        + "".join(seq_chars)
        + "\n",
        encoding="utf-8",
    )
    out_slice = tmp_path / "out_slice"
    res_slice = api.microarray.make(
        MicroarrayMakeParams(
            input=sliced, ref=ref, ref_vcf_tab=tab, outdir=out_slice, formats="all"
        )
    )
    assert res_slice.exit_code == 0
    slice_calls = {
        line.split("\t")[0]: line.split("\t")[3]
        for line in _data_rows(list(out_slice.glob("*_CombinedKit.txt"))[0])
    }
    assert slice_calls["rs1"] == "AA"
    assert slice_calls["rsDelAnchor"] == "--"
