"""Stage 6 tests: lookup, extract, health (callability, pgs, pgx), and report on cFASTA (#2324)."""

from __future__ import annotations

import gzip
import json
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
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip_bytes, fast_bgzip_index
from wgsextract_cli import api
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.fasta_index import build_fasta_indexes
from wgsextract_cli.core.raw.cfasta_evidence import extract_cfasta_pgx_gvcf
from wgsextract_cli.core.raw.consensus_codes import CONSENSUS_FASTA_FORMAT_VERSION
from wgsextract_cli.core.ref_library.mitochondrial import RCRS_MD5, pinned_sequences

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_GRCH38_CHR1_LEN = 248_956_422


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
def _fast_cfasta_lookup_health_env(monkeypatch: pytest.MonkeyPatch) -> None:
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


def _write_indexed_cfa(
    path: Path,
    contigs: dict[str, str],
    *,
    sample: str = "SAMPLE1",
    reference: str | None = "GRCh38",
    md5s: dict[str, str] | None = None,
    insertions: list[tuple[str, int, str]] | None = None,
    compress: bool = True,
) -> Path:
    chunks: list[str] = []
    for idx, (name, seq) in enumerate(contigs.items()):
        tags = [f"[LN={len(seq)}]"]
        if md5s and name in md5s:
            tags.append(f"[M5={md5s[name]}]")
        if idx == 0:
            tags.insert(0, f"[format={CONSENSUS_FASTA_FORMAT_VERSION}]")
            tags.insert(1, "[assembly_type=diploid]")
            tags.insert(2, f"[name={sample}]")
            if reference:
                tags.insert(3, f"[reference={reference}]")
        chunks.append(f">{name} {' '.join(tags)}\n")
        for start in range(0, len(seq), 80):
            chunks.append(seq[start : start + 80] + "\n")
    for chrom, pos1, ins_seq in insertions or ():
        chunks.append(
            f">{chrom}_{pos1} [anchor={chrom}:{pos1}] [LN={len(ins_seq)}]\n{ins_seq}\n"
        )
    raw = "".join(chunks).encode("utf-8")
    if compress:
        fast_bgzip_bytes(path, raw)
        if _pysam is not None:
            with _PYSAM_LOCK:
                _pysam.faidx(str(path))
        else:
            build_fasta_indexes(path)
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    if _pysam is not None:
        with _PYSAM_LOCK:
            _pysam.faidx(str(path))
    else:
        build_fasta_indexes(path)
    return path


@pytest.mark.parametrize("locus", ["GRCh38:chr1:2", "GRCh38:chr1:1-3"])
@pytest.mark.parametrize(
    ("build", "sequence", "error"),
    [("GRCh37", "GGG", "GRCh37"), ("GRCh38", "GGGG", "length")],
)
def test_lookup_cfasta_rejects_incompatible_reference(
    tmp_path: Path, locus: str, build: str, sequence: str, error: str
) -> None:
    cfa = _write_indexed_cfa(tmp_path / "sample.cfa.gz", {"chr1": "AAA"})
    ref = _write_indexed_cfa(
        tmp_path / "ref.fa", {"1": sequence}, reference=build, compress=False
    )
    with pytest.raises(api.CommandFailed, match=error):
        api.lookup.variant(api.LookupVariantParams(input=cfa, locus=locus, ref=ref))


def test_lookup_cfasta_site_insertion_and_region(tmp_path: Path):
    """lookup reads indexed .cfa.gz sites, insertions, unread N, and ranges."""
    ref_seq = "A" * 100
    ref_fa = tmp_path / "ref.fa"
    _fast_write_fasta(ref_fa, {"chr1": ref_seq})

    cons = list(ref_seq)
    cons[10 - 1] = "A"  # hom-ref
    cons[20 - 1] = "R"  # het A/G
    cons[30 - 1] = "G"  # hom-alt G/G
    cons[40 - 1] = "N"  # unread
    cons[50 - 1] = "a"  # insertion anchor + TT
    cfa = _write_indexed_cfa(
        tmp_path / "sample.cfa.gz",
        {"chr1": "".join(cons)},
        sample="LOOK1",
        reference="GRCh38",
        insertions=[("chr1", 50, "TT")],
    )

    # Hom-ref allele-qualified locus
    r_ref = api.lookup.variant(
        api.LookupVariantParams(input=cfa, locus="GRCh38:chr1:10:A>G", build="GRCh38")
    )
    assert r_ref.details["input"]["kind"] == "cfasta"
    assert r_ref.details["site"]["status"] == "confident_reference"
    assert r_ref.details["site"]["query_allele_copies"] == 0
    assert not any(w.code == "lookup_no_reference_evidence" for w in r_ref.warnings)

    # Het allele-qualified locus
    r_het = api.lookup.variant(
        api.LookupVariantParams(input=cfa, locus="GRCh38:chr1:20:A>G", build="GRCh38")
    )
    assert r_het.details["site"]["status"] == "confident_call"
    assert r_het.details["site"]["genotype"] == "0/1"
    assert r_het.details["site"]["query_allele_copies"] == 1

    # Hom-alt
    r_alt = api.lookup.variant(
        api.LookupVariantParams(input=cfa, locus="GRCh38:chr1:30:A>G", build="GRCh38")
    )
    assert r_alt.details["site"]["genotype"] == "1/1"
    assert r_alt.details["site"]["query_allele_copies"] == 2

    # Unread N -> no_call
    r_nc = api.lookup.variant(
        api.LookupVariantParams(input=cfa, locus="GRCh38:chr1:40:A>G", build="GRCh38")
    )
    assert r_nc.details["site"]["status"] == "no_call"
    assert r_nc.details["site"]["query_allele_copies"] is None

    # Insertion anchor expanded
    r_ins = api.lookup.variant(
        api.LookupVariantParams(
            input=cfa, locus="GRCh38:chr1:50", build="GRCh38", ref=ref_fa
        )
    )
    assert r_ins.details["site"]["alleles"] == ["ATT", "ATT"]

    # Range lookup with --ref reports SNVs + het + insertion + exact base counts
    r_reg = api.lookup.variant(
        api.LookupVariantParams(
            input=cfa, locus="GRCh38:chr1:1-60", build="GRCh38", ref=ref_fa
        )
    )
    region = r_reg.details["region"]
    assert region["evidence"]["bases"]["callable_reference"] == 59
    assert region["evidence"]["bases"]["no_call"] == 1
    assert [c["pos"] for c in region["calls"]] == [20, 30, 50]


def test_extract_mito_and_region_from_cfasta(tmp_path: Path):
    """consensus mt, mito-vcf, and reads region work directly on .cfa.gz."""
    rcrs, _ = pinned_sequences()
    mt = list(rcrs)
    mt[73 - 1] = "G"  # SNP
    mt[310 - 1] = mt[310 - 1].lower()  # insertion anchor + C
    mt[500 - 1] = "-"  # 1bp hom deletion

    ref_y = "ACGT" * 250  # 1,000 bp
    y_cons = list(ref_y)
    y_cons[100 - 1] = "G"  # T -> G

    cfa = _write_indexed_cfa(
        tmp_path / "ext.cfa.gz",
        {"chrM": "".join(mt), "chrY": "".join(y_cons)},
        sample="EXT1",
        md5s={"chrM": RCRS_MD5},
        insertions=[("chrM", 310, "C")],
    )
    ref_fa = tmp_path / "ref.fa"
    _fast_write_fasta(ref_fa, {"chrM": rcrs, "chrY": ref_y})

    # 1. consensus mt without --ref
    res_mt_fa = api.consensus.mt(
        api.ConsensusMtParams(input=cfa, outdir=tmp_path / "mt_fa")
    )
    mt_fa_path = Path(res_mt_fa.outputs[0].path)
    lines = mt_fa_path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == ">chrM"
    mt_seq = "".join(lines[1:])
    # +1 inserted base, -1 deleted base -> exact 16569 length, SNP at 73 preserved
    assert len(mt_seq) == 16569
    assert mt_seq[73 - 1] == "G"

    # 2. call mt without --ref (uses pinned rCRS!)
    res_mt_vcf = api.call.mt(api.CallMtParams(input=cfa, outdir=tmp_path / "mt_vcf"))
    mt_vcf_path = Path(res_mt_vcf.outputs[0].path)
    assert Path(f"{mt_vcf_path}.tbi").is_file()
    with gzip.open(mt_vcf_path, "rt", encoding="utf-8") as fh:
        mt_positions = [
            int(line.split("\t")[1]) for line in fh if not line.startswith("#")
        ]
    assert 73 in mt_positions

    # 3. reads region --target y --formats fasta,vcf
    res_y = api.reads.region(
        api.ExtractRegionParams(
            input=cfa,
            target="y",
            formats="fasta,vcf",
            ref=ref_fa,
            outdir=tmp_path / "reg_y",
        )
    )
    roles = {o.role for o in res_y.outputs}
    assert roles == {"y_fasta", "y_vcf"}

    # 4. reads region --formats bam cleanly refused on cFASTA
    with pytest.raises(api.CommandFailed, match="consensus sequences"):
        api.reads.region(
            api.ExtractRegionParams(
                input=cfa, target="mt", formats="bam", outdir=tmp_path / "reg_bam"
            )
        )


def test_health_callability_cfasta_base_by_base(tmp_path: Path):
    """health callability classifies callable, partial, and specialist genes directly from .cfa.gz."""
    # Write a compact custom exon model matching our test contig lengths.
    exons_tsv = tmp_path / "exons.tsv"
    exons_tsv.write_text(
        "# build=hg38\n"
        "#contig\tchr1\t2000\n"
        "gene\ttranscript\ttag\tstrand\texon\texons\tchrom\tstart\tend\tcds_start\tcds_end\tlimitations\n"
        "GENE_OK\tNM_0001.1\tMANE Select\t+\t1\t1\tchr1\t100\t200\t100\t200\t\n"
        "GENE_PART\tNM_0002.1\tMANE Select\t+\t1\t2\tchr1\t300\t400\t300\t400\t\n"
        "GENE_PART\tNM_0002.1\tMANE Select\t+\t2\t2\tchr1\t500\t600\t500\t600\t\n"
        "GENE_SPEC\tNM_0003.1\tMANE Select\t+\t1\t1\tchr1\t700\t800\t700\t800\tlow_mappability:720-750\n",
        encoding="utf-8",
    )

    seq = list("A" * 2000)
    # Mark exon 2 of GENE_PART (500-600) unread ('N').
    for idx in range(497, 603):
        seq[idx] = "N"
    cfa = _write_indexed_cfa(
        tmp_path / "call.cfa.gz",
        {"chr1": "".join(seq)},
        sample="CALL1",
        reference="GRCh38",
    )

    res = api.health.callability(
        api.HealthCallabilityParams(
            input=cfa,
            exons=exons_tsv,
            genes=("GENE_OK", "GENE_PART", "GENE_SPEC"),
            outdir=tmp_path / "call_out",
        )
    )
    assert res.metrics["genes_callable"] == 1
    assert res.metrics["genes_partial"] == 1
    assert res.metrics["genes_not_readable"] == 1
    doc = json.loads(
        (tmp_path / "call_out/exon_callability.json").read_text(encoding="utf-8")
    )
    by_gene = {g["gene"]: g for g in doc["genes"]}
    assert by_gene["GENE_OK"]["state"] == "callable"
    assert by_gene["GENE_PART"]["state"] == "partial"
    assert by_gene["GENE_PART"]["not_callable"] == {"not_readable": [2]}
    assert by_gene["GENE_SPEC"]["not_callable"] == {"specialist_required": [1]}
    assert doc["evidence"]["quality_model"] == "cfasta"


def test_health_pgs_cfasta_exact_parity_with_vcf(tmp_path: Path):
    """health pgs on .cfa.gz (no --ref) matches VCF score_sum and match_counts identically."""
    scoring = tmp_path / "score.txt"
    scoring.write_text(
        "#pgs_id=PGS000001\n"
        "#trait_reported=Test trait\n"
        "#genome_build=GRCh38\n"
        "chr_name\tchr_position\teffect_allele\tother_allele\teffect_weight\n"
        "1\t10\tG\tA\t0.5\n"  # hom-other A/A -> 0
        "1\t20\tG\tA\t1.0\n"  # het A/G -> 1
        "1\t30\tG\tA\t2.0\n"  # hom-effect G/G -> 2
        "1\t40\tC\tT\t1.5\n"  # unread N -> missing
        "1\t50\tA\tT\t0.8\n",  # strand ambiguous -> skipped
        encoding="utf-8",
    )

    vcf = tmp_path / "pgs.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID=chr1,length={_GRCH38_CHR1_LEN}>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tPGS1\n"
        "chr1\t10\t.\tA\t.\t.\tPASS\t.\tGT\t0/0\n"
        "chr1\t20\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n"
        "chr1\t30\t.\tA\tG\t.\tPASS\t.\tGT\t1/1\n"
        "chr1\t50\t.\tA\tT\t.\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    vcf_gz = fast_bgzip_index(vcf)

    # Compact chr1 consensus covering all scoring positions (10..50).
    seq = bytearray(b"N" * 100)
    seq[10 - 1] = ord("A")
    seq[20 - 1] = ord("R")
    seq[30 - 1] = ord("G")
    seq[50 - 1] = ord("W")
    cfa = _write_indexed_cfa(
        tmp_path / "pgs.cfa.gz",
        {"chr1": seq.decode("ascii")},
        sample="PGS1",
        reference="GRCh38",
    )

    res_vcf = api.health.pgs(
        api.HealthPgsParams(
            input=vcf_gz,
            scoring_file=scoring,
            build="GRCh38",
            min_match=0.5,
            outdir=tmp_path / "pgs_vcf",
        )
    )
    res_cfa = api.health.pgs(
        api.HealthPgsParams(
            input=cfa,
            scoring_file=scoring,
            build="GRCh38",
            min_match=0.5,
            outdir=tmp_path / "pgs_cfa",
        )
    )
    assert res_cfa.metrics["score_sum"] == pytest.approx(5.0)
    assert res_cfa.metrics["score_sum"] == res_vcf.metrics["score_sum"]
    assert (
        res_cfa.metrics["variants_matched"] == res_vcf.metrics["variants_matched"] == 3
    )
    assert res_cfa.details["match_counts"] == res_vcf.details["match_counts"]


def test_health_pgx_cfasta_region_gvcf_extraction(tmp_path: Path):
    """extract_cfasta_pgx_gvcf converts only PharmCAT BED regions into an indexed gVCF."""
    ref_fa = tmp_path / "ref.fa"
    _fast_write_fasta(ref_fa, {"chr10": "A" * 500, "chr22": "C" * 500})

    c10 = list("A" * 500)
    c10[150 - 1] = "R"  # het A/G inside BED
    c10[400 - 1] = "G"  # outside BED
    c22 = list("C" * 500)
    c22[250 - 1] = "T"  # hom-alt C->T inside BED

    cfa = _write_indexed_cfa(
        tmp_path / "pgx.cfa.gz",
        {"chr10": "".join(c10), "chr22": "".join(c22)},
        sample="PGX1",
    )
    bed = tmp_path / "pharmcat_regions.bed"
    bed.write_text("chr10\t100\t200\nchr22\t200\t300\n", encoding="utf-8")

    out_gvcf, sample = extract_cfasta_pgx_gvcf(
        cfa, ref_fa, bed, tmp_path / "pgx.g.vcf.gz"
    )
    assert sample == "PGX1"
    assert Path(f"{out_gvcf}.tbi").is_file()
    with gzip.open(out_gvcf, "rt", encoding="utf-8") as fh:
        variants = [
            (cols[0], int(cols[1]), cols[3], cols[4], cols[9])
            for line in fh
            if not line.startswith("#")
            for cols in [line.rstrip("\n").split("\t")]
            if cols[4] != "<NON_REF>"
        ]
    assert variants == [
        ("chr10", 150, "A", "G,<NON_REF>", "0/1"),
        ("chr22", 250, "C", "T,<NON_REF>", "1/1"),
    ]


def test_personal_report_discovers_cfasta_sample_and_runs(tmp_path: Path):
    """report discovers a .cfa.gz sample's manifests (inspect + lineage y) cleanly."""
    folder = tmp_path / "sample_folder"
    folder.mkdir()

    tree_path = tmp_path / "mini_tree.json"
    tree_path.write_text(
        json.dumps(
            {
                'ROOT (Y-Chromosome "Adam")': ["A"],
                "A": ["R1b"],
                "R1b": [],
            }
        ),
        encoding="utf-8",
    )
    pos_path = tmp_path / "mini_pos.tsv"
    pos_path.write_text(
        "chrY\tM_A\tA\t100\tA->G\tA\tG\nchrY\tM_R1b\tR1b\t200\tC->T\tC\tT\n",
        encoding="utf-8",
    )

    chry = list("A" * 500)
    chry[100 - 1] = "G"
    chry[200 - 1] = "T"
    cfa = _write_indexed_cfa(
        folder / "person.cfa.gz",
        {"chrX": "A" * 500, "chrY": "".join(chry)},
        sample="PERSON1",
        reference="GRCh38",
    )

    api.inspect.inspect(api.InspectParams(input=cfa, outdir=folder))
    api.lineage.y(
        api.LineageYParams(
            input=cfa,
            build="hg38",
            tree_file=tree_path,
            pos_file=pos_path,
            outdir=folder,
        )
    )
    rep = api.report.make(
        api.ReportMakeParams(workspace=folder, input=cfa, outdir=folder)
    )
    assert rep.details["sample"]["name"] == "sample_folder"
    assert rep.details["sections"]["lineage"]["status"] == "ok"
    html_outputs = [Path(o.path) for o in rep.outputs if o.role == "report_html"]
    assert html_outputs and html_outputs[0].is_file()


def test_stage6_review_regressions(tmp_path: Path) -> None:
    """Regressions for PGx reference expansion, multi-base lookup, overlapping exons, PGS N+BED, and report subject."""
    from wgsextract_cli.commands.health.pharmcat import prepare_input
    from wgsextract_cli.core.personal_report.context import collect_sources
    from wgsextract_cli.core.personal_report.subject import (
        report_vcf_sample,
        source_vcf_matches,
    )
    from wgsextract_cli.core.raw.cfasta_evidence import CfastaReferenceEvidence
    from wgsextract_cli.core.utils import UsageError
    from wgsextract_cli.core.variant_confidence import Thresholds

    # 1. PGx: prepare_input(..., require_depth_gq=False) keeps cFASTA 0/0 reference sites in expanded.vcf.
    ref_pgx = _fast_write_fasta(tmp_path / "pgx_ref.fa", {"chr10": "ACGT" * 25})
    seq_pgx = list("ACGT" * 25)
    seq_pgx[19] = "N"  # explicit unread N at chr10:20
    cfa_pgx = _write_indexed_cfa(
        tmp_path / "pgx_ev.cfa.gz", {"chr10": "".join(seq_pgx)}, sample="PGXEV"
    )
    pgx_dir = tmp_path / "pgx_dir"
    pgx_dir.mkdir()
    (pgx_dir / "pharmcat_regions.bed").write_text(
        "chr10\t0\t50\tCYP2C19\n", encoding="utf-8"
    )
    def_vcf = tmp_path / "pharmcat_positions.vcf"
    def_vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr10,length=100>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr10\t10\t.\tC\tT\t.\t.\t.\n"
        "chr10\t20\t.\tT\tA\t.\t.\t.\n",
        encoding="utf-8",
    )
    fast_bgzip_index(def_vcf, pgx_dir / "pharmcat_positions.vcf.bgz")

    pgx_gvcf, _ = extract_cfasta_pgx_gvcf(
        cfa_pgx,
        ref_pgx,
        pgx_dir / "pharmcat_regions.bed",
        tmp_path / "pgx_in.g.vcf.gz",
    )
    work_pgx = tmp_path / "pgx_work"
    work_pgx.mkdir()
    prepared_vcf = prepare_input(
        str(pgx_gvcf),
        str(pgx_dir),
        str(ref_pgx),
        str(work_pgx),
        require_depth_gq=False,
    )
    expanded_rows = [
        cols
        for ln in (work_pgx / "expanded.vcf").read_text(encoding="utf-8").splitlines()
        if not ln.startswith("#")
        for cols in [ln.split("\t")]
    ]
    by_pos = {int(c[1]): (c[4], c[9].split(":")[0], c[7]) for c in expanded_rows}
    assert by_pos[10][1] == "0/0" and "PGX_STATE=reference" in by_pos[10][2]
    assert 20 not in by_pos  # absent N is omitted from expanded.vcf
    evidence_rows = {
        int(c[1]): c[7]
        for ln in (work_pgx / "evidence.vcf").read_text(encoding="utf-8").splitlines()
        if not ln.startswith("#")
        for c in [ln.split("\t")]
    }
    assert "PGX_STATE=absent" in evidence_rows[20]
    assert Path(prepared_vcf).is_file()

    # 2. lookup: multi-base ATG>A hom-ref vs het-del vs hom-del vs partial-N & spanning deletion schema.
    seq_lu = list("A" * 100)
    seq_lu[9:12] = list("ATG")  # pos 10-12 hom-ref ATG
    seq_lu[19:22] = list("AVH")  # pos 20-22 het-del ATG -> A
    seq_lu[29:32] = list("A--")  # pos 30-32 hom-del A--
    seq_lu[39:42] = list("ATN")  # pos 40-42 partial N
    seq_lu[49] = "-"  # pos 50 single-base spanning deletion
    cfa_lu = _write_indexed_cfa(
        tmp_path / "lu.cfa.gz",
        {"chr1": "".join(seq_lu)},
        sample="LU",
        reference="GRCh38",
    )
    lu_homref = api.lookup.variant(
        api.LookupVariantParams(
            input=cfa_lu, locus="GRCh38:chr1:10:ATG>A", build="GRCh38"
        )
    )
    assert lu_homref.details["site"]["status"] == "confident_reference"
    assert lu_homref.details["site"]["genotype"] == "0/0"
    assert lu_homref.details["site"]["query_allele_copies"] == 0
    doc0 = lu_homref.details["site"]["calls"][0]
    assert "zygosity" in doc0 and "variants" in doc0 and "types" not in doc0

    lu_hetdel = api.lookup.variant(
        api.LookupVariantParams(
            input=cfa_lu, locus="GRCh38:chr1:20:ATG>A", build="GRCh38"
        )
    )
    assert lu_hetdel.details["site"]["genotype"] == "0/1"
    assert lu_hetdel.details["site"]["query_allele_copies"] == 1

    lu_homdel = api.lookup.variant(
        api.LookupVariantParams(
            input=cfa_lu, locus="GRCh38:chr1:30:ATG>A", build="GRCh38"
        )
    )
    assert lu_homdel.details["site"]["genotype"] == "1/1"
    assert lu_homdel.details["site"]["query_allele_copies"] == 2

    lu_n = api.lookup.variant(
        api.LookupVariantParams(
            input=cfa_lu, locus="GRCh38:chr1:40:ATG>A", build="GRCh38"
        )
    )
    assert lu_n.details["site"]["status"] == "no_call"
    assert lu_n.details["site"]["query_allele_copies"] is None

    lu_span = api.lookup.variant(
        api.LookupVariantParams(input=cfa_lu, locus="GRCh38:chr1:50", build="GRCh38")
    )
    span_doc = lu_span.details["site"]["calls"][0]
    assert span_doc["alts"] == ["*"]
    assert span_doc["variants"][0]["type"] == "spanning_deletion"
    assert span_doc["genotype"] != "0/0"

    # 3. CfastaReferenceEvidence.spans merges overlapping intervals.
    ev = CfastaReferenceEvidence(cfa_lu)
    spans = list(
        ev.spans(
            Thresholds(min_depth=10, high_depth=20, min_gq=20, high_gq=30),
            [("chr1", 1, 20), ("chr1", 15, 35)],
        )
    )
    total_bp = sum(s.end - s.start + 1 for s in spans)
    assert total_bp == 35  # never double-counts overlap 15..20

    # 4. health pgs: N inside --confident-bed + --ref stays missing, never fabricated hom-ref.
    scoring = tmp_path / "pgs_n.txt"
    scoring.write_text(
        "#pgs_id=PGS000001\n#genome_build=GRCh38\n"
        "rsID\tchr_name\tchr_position\teffect_allele\tother_allele\teffect_weight\n"
        "rsC\t1\t10\tG\tA\t1.0\n"
        "rsN\t1\t20\tG\tA\t0.5\n",
        encoding="utf-8",
    )
    bed_conf = tmp_path / "conf.bed"
    bed_conf.write_text("chr1\t0\t50\n", encoding="utf-8")
    ref_pgs = _fast_write_fasta(tmp_path / "pgs_ref.fa", {"chr1": "A" * 50})
    seq_pgs = list("A" * 50)
    seq_pgs[9] = "G"
    seq_pgs[19] = "N"
    cfa_pgs = _write_indexed_cfa(
        tmp_path / "pgs_n.cfa.gz",
        {"chr1": "".join(seq_pgs)},
        sample="PGSLU",
        reference="GRCh38",
    )
    res_pgs_n = api.health.pgs(
        api.HealthPgsParams(
            input=cfa_pgs,
            scoring_file=scoring,
            build="GRCh38",
            ref=ref_pgs,
            confident_bed=bed_conf,
            min_match=0.1,
            outdir=tmp_path / "pgs_n_out",
        )
    )
    assert res_pgs_n.details["match_counts"].get("missing") == 1
    assert res_pgs_n.details["match_counts"].get("called") == 1

    # 5. personal_report: report_vcf_sample rejects wrong --sample; source_vcf_matches handles cFASTA.
    with pytest.raises(UsageError):
        report_vcf_sample(cfa_lu, "WRONG_SAMPLE")
    srcs = collect_sources(tmp_path / "pgs_n_out")
    assert srcs and source_vcf_matches(srcs[0], "PGSLU", "PGSLU", shared=True) is True
    assert source_vcf_matches(srcs[0], "OTHER", "PGSLU", shared=True) is False
