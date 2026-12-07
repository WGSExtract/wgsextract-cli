"""Stage 6 tests: lookup, extract, health (callability, pgs, pgx), and report on dFASTA (#2324)."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from tests.htslib_helpers import bgzip_index, needs_htslib, write_fasta
from wgsextract_cli import api
from wgsextract_cli.core.fasta_index import build_fasta_indexes
from wgsextract_cli.core.panel import load_annotations
from wgsextract_cli.core.raw.dfasta_evidence import extract_dfasta_pgx_gvcf
from wgsextract_cli.core.raw.diploid_codes import DIPLOID_FASTA_FORMAT_VERSION
from wgsextract_cli.core.ref_library.mitochondrial import RCRS_MD5, pinned_sequences
from wgsextract_cli.core.utils import run_command

pytestmark = needs_htslib


def _write_indexed_dfna(
    path: Path,
    contigs: dict[str, str],
    *,
    sample: str = "SAMPLE1",
    reference: str | None = "GRCh38",
    md5s: dict[str, str] | None = None,
    insertions: list[tuple[str, int, str]] | None = None,
    compress: bool = True,
) -> Path:
    plain = path.with_suffix("") if compress and path.name.endswith(".gz") else path
    with plain.open("w", encoding="utf-8", newline="\n") as fh:
        for idx, (name, seq) in enumerate(contigs.items()):
            tags = [f"[LN={len(seq)}]"]
            if md5s and name in md5s:
                tags.append(f"[M5={md5s[name]}]")
            if idx == 0:
                tags.insert(0, f"[format={DIPLOID_FASTA_FORMAT_VERSION}]")
                tags.insert(1, "[assembly_type=diploid]")
                tags.insert(2, f"[name={sample}]")
                if reference:
                    tags.insert(3, f"[reference={reference}]")
            fh.write(f">{name} {' '.join(tags)}\n")
            for start in range(0, len(seq), 80):
                fh.write(seq[start : start + 80] + "\n")
        for chrom, pos1, ins_seq in insertions or ():
            fh.write(
                f">{chrom}_{pos1} [anchor={chrom}:{pos1}] [LN={len(ins_seq)}]\n{ins_seq}\n"
            )
    if compress:
        with path.open("wb") as dest:
            run_command(["bgzip", "-c", str(plain)], stdout=dest)
        plain.unlink()
        build_fasta_indexes(path)
        return path
    build_fasta_indexes(plain)
    return plain


def test_lookup_dfasta_site_insertion_and_region(tmp_path: Path):
    """lookup reads indexed .dfna.gz sites, insertions, unread N, and ranges."""
    ref_seq = "A" * 100
    ref_fa = tmp_path / "ref.fa"
    write_fasta(ref_fa, {"chr1": ref_seq})

    cons = list(ref_seq)
    cons[10 - 1] = "A"  # hom-ref
    cons[20 - 1] = "R"  # het A/G
    cons[30 - 1] = "G"  # hom-alt G/G
    cons[40 - 1] = "N"  # unread
    cons[50 - 1] = "a"  # insertion anchor + TT
    dfna = _write_indexed_dfna(
        tmp_path / "sample.dfna.gz",
        {"chr1": "".join(cons)},
        sample="LOOK1",
        reference="GRCh38",
        insertions=[("chr1", 50, "TT")],
    )

    # Hom-ref allele-qualified locus
    r_ref = api.lookup.lookup(
        api.LookupParams(input=dfna, locus="GRCh38:chr1:10:A>G", build="GRCh38")
    )
    assert r_ref.details["input"]["kind"] == "dfasta"
    assert r_ref.details["site"]["status"] == "confident_reference"
    assert r_ref.details["site"]["query_allele_copies"] == 0
    assert not any(w.code == "lookup_no_reference_evidence" for w in r_ref.warnings)

    # Het allele-qualified locus
    r_het = api.lookup.lookup(
        api.LookupParams(input=dfna, locus="GRCh38:chr1:20:A>G", build="GRCh38")
    )
    assert r_het.details["site"]["status"] == "confident_call"
    assert r_het.details["site"]["genotype"] == "0/1"
    assert r_het.details["site"]["query_allele_copies"] == 1

    # Hom-alt
    r_alt = api.lookup.lookup(
        api.LookupParams(input=dfna, locus="GRCh38:chr1:30:A>G", build="GRCh38")
    )
    assert r_alt.details["site"]["genotype"] == "1/1"
    assert r_alt.details["site"]["query_allele_copies"] == 2

    # Unread N -> no_call
    r_nc = api.lookup.lookup(
        api.LookupParams(input=dfna, locus="GRCh38:chr1:40:A>G", build="GRCh38")
    )
    assert r_nc.details["site"]["status"] == "no_call"
    assert r_nc.details["site"]["query_allele_copies"] is None

    # Insertion anchor expanded
    r_ins = api.lookup.lookup(
        api.LookupParams(input=dfna, locus="GRCh38:chr1:50", build="GRCh38", ref=ref_fa)
    )
    assert r_ins.details["site"]["alleles"] == ["ATT", "ATT"]

    # Range lookup with --ref reports SNVs + het + insertion + exact base counts
    r_reg = api.lookup.lookup(
        api.LookupParams(
            input=dfna, locus="GRCh38:chr1:1-60", build="GRCh38", ref=ref_fa
        )
    )
    region = r_reg.details["region"]
    assert region["evidence"]["bases"]["callable_reference"] == 59
    assert region["evidence"]["bases"]["no_call"] == 1
    assert [c["pos"] for c in region["calls"]] == [20, 30, 50]


def test_extract_mito_and_region_from_dfasta(tmp_path: Path):
    """extract mito-fasta, mito-vcf, and extract region work directly on .dfna.gz."""
    rcrs, _ = pinned_sequences()
    mt = list(rcrs)
    mt[73 - 1] = "G"  # SNP
    mt[310 - 1] = mt[310 - 1].lower()  # insertion anchor + C
    mt[500 - 1] = "-"  # 1bp hom deletion

    ref_y = "ACGT" * 250  # 1,000 bp
    y_cons = list(ref_y)
    y_cons[100 - 1] = "G"  # T -> G

    dfna = _write_indexed_dfna(
        tmp_path / "ext.dfna.gz",
        {"chrM": "".join(mt), "chrY": "".join(y_cons)},
        sample="EXT1",
        md5s={"chrM": RCRS_MD5},
        insertions=[("chrM", 310, "C")],
    )
    ref_fa = tmp_path / "ref.fa"
    write_fasta(ref_fa, {"chrM": rcrs, "chrY": ref_y})

    # 1. extract mito-fasta without --ref
    res_mt_fa = api.extract.mito_fasta(
        api.MitoFastaParams(input=dfna, outdir=tmp_path / "mt_fa")
    )
    mt_fa_path = Path(res_mt_fa.outputs[0].path)
    lines = mt_fa_path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == ">chrM"
    mt_seq = "".join(lines[1:])
    # +1 inserted base, -1 deleted base -> exact 16569 length, SNP at 73 preserved
    assert len(mt_seq) == 16569
    assert mt_seq[73 - 1] == "G"

    # 2. extract mito-vcf without --ref (uses pinned rCRS!)
    res_mt_vcf = api.extract.mito_vcf(
        api.MitoVcfParams(input=dfna, outdir=tmp_path / "mt_vcf")
    )
    mt_vcf_path = Path(res_mt_vcf.outputs[0].path)
    assert Path(f"{mt_vcf_path}.tbi").is_file()
    with gzip.open(mt_vcf_path, "rt", encoding="utf-8") as fh:
        mt_positions = [
            int(line.split("\t")[1]) for line in fh if not line.startswith("#")
        ]
    assert 73 in mt_positions

    # 3. extract region --target y --formats fasta,vcf
    res_y = api.extract.region(
        api.ExtractRegionParams(
            input=dfna,
            target="y",
            formats="fasta,vcf",
            ref=ref_fa,
            outdir=tmp_path / "reg_y",
        )
    )
    roles = {o.role for o in res_y.outputs}
    assert roles == {"y_fasta", "y_vcf"}

    # 4. extract region --formats bam cleanly refused on dFASTA
    with pytest.raises(api.CommandFailed, match="consensus sequences"):
        api.extract.region(
            api.ExtractRegionParams(
                input=dfna, target="mt", formats="bam", outdir=tmp_path / "reg_bam"
            )
        )


def test_health_callability_dfasta_base_by_base(tmp_path: Path):
    """health callability classifies callable, partial, and specialist genes directly from .dfna.gz."""
    chr1_len = load_annotations("hg38").contigs["chr1"]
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
    del chr1_len

    seq = list("A" * 2000)
    # Mark exon 2 of GENE_PART (500-600) unread ('N').
    for idx in range(497, 603):
        seq[idx] = "N"
    dfna = _write_indexed_dfna(
        tmp_path / "call.dfna.gz",
        {"chr1": "".join(seq)},
        sample="CALL1",
        reference="GRCh38",
    )

    res = api.health.callability(
        api.HealthCallabilityParams(
            input=dfna,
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
    assert doc["evidence"]["quality_model"] == "dfasta"


def test_health_pgs_dfasta_exact_parity_with_vcf(tmp_path: Path):
    """health pgs on .dfna.gz (no --ref) matches VCF score_sum and match_counts identically."""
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

    chr1_len = load_annotations("hg38").contigs["chr1"]
    vcf = tmp_path / "pgs.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID=chr1,length={chr1_len}>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tPGS1\n"
        "chr1\t10\t.\tA\t.\t.\tPASS\t.\tGT\t0/0\n"
        "chr1\t20\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n"
        "chr1\t30\t.\tA\tG\t.\tPASS\t.\tGT\t1/1\n"
        "chr1\t50\t.\tA\tT\t.\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    vcf_gz = bgzip_index(vcf)

    # Sparse chr1 consensus with exact matching genotypes (BGZF compresses tiny).
    seq = bytearray(b"N" * chr1_len)
    seq[10 - 1] = ord("A")
    seq[20 - 1] = ord("R")
    seq[30 - 1] = ord("G")
    seq[50 - 1] = ord("W")
    dfna = _write_indexed_dfna(
        tmp_path / "pgs.dfna.gz",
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
    res_dfna = api.health.pgs(
        api.HealthPgsParams(
            input=dfna,
            scoring_file=scoring,
            build="GRCh38",
            min_match=0.5,
            outdir=tmp_path / "pgs_dfna",
        )
    )
    assert res_dfna.metrics["score_sum"] == pytest.approx(5.0)
    assert res_dfna.metrics["score_sum"] == res_vcf.metrics["score_sum"]
    assert (
        res_dfna.metrics["variants_matched"] == res_vcf.metrics["variants_matched"] == 3
    )
    assert res_dfna.details["match_counts"] == res_vcf.details["match_counts"]


def test_health_pgx_dfasta_region_gvcf_extraction(tmp_path: Path):
    """extract_dfasta_pgx_gvcf converts only PharmCAT BED regions into an indexed gVCF."""
    ref_fa = tmp_path / "ref.fa"
    write_fasta(ref_fa, {"chr10": "A" * 500, "chr22": "C" * 500})

    c10 = list("A" * 500)
    c10[150 - 1] = "R"  # het A/G inside BED
    c10[400 - 1] = "G"  # outside BED
    c22 = list("C" * 500)
    c22[250 - 1] = "T"  # hom-alt C->T inside BED

    dfna = _write_indexed_dfna(
        tmp_path / "pgx.dfna.gz",
        {"chr10": "".join(c10), "chr22": "".join(c22)},
        sample="PGX1",
    )
    bed = tmp_path / "pharmcat_regions.bed"
    bed.write_text("chr10\t100\t200\nchr22\t200\t300\n", encoding="utf-8")

    out_gvcf, sample = extract_dfasta_pgx_gvcf(
        dfna, ref_fa, bed, tmp_path / "pgx.g.vcf.gz"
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


def test_personal_report_discovers_dfasta_sample_and_runs(tmp_path: Path):
    """report discovers a .dfna.gz sample's manifests (raw info + lineage y) cleanly."""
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
    dfna = _write_indexed_dfna(
        folder / "person.dfna.gz",
        {"chrX": "A" * 500, "chrY": "".join(chry)},
        sample="PERSON1",
        reference="GRCh38",
    )

    api.raw.info(api.RawInfoParams(input=dfna, outdir=folder))
    api.lineage.y(
        api.LineageYParams(
            input=dfna,
            build="hg38",
            tree_file=tree_path,
            pos_file=pos_path,
            outdir=folder,
        )
    )
    rep = api.report.build(
        api.ReportParams(workspace=folder, input=dfna, outdir=folder)
    )
    assert rep.details["sample"]["name"] == "sample_folder"
    assert rep.details["sections"]["lineage"]["status"] == "ok"
    html_outputs = [Path(o.path) for o in rep.outputs if o.role == "report_html"]
    assert html_outputs and html_outputs[0].is_file()
