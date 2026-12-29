"""Exon callability (#1177): `health callability` and the report's not-reported /
not-readable / not-run results, on real samtools and bcftools output."""

import csv
import gzip
import io
import json
import random
import shutil
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import needs_htslib, sam_to_bam, write_fasta
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import bgzip_index_fast
from wgsextract_cli import api
from wgsextract_cli.core import exon_callability as ec
from wgsextract_cli.core import gene_lists, read_scope
from wgsextract_cli.core.utils import UsageError, run_command
from wgsextract_cli.main import main

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


@pytest.fixture(scope="module")
def _callability_xdg_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("callability-xdg-cache")


@pytest.fixture(autouse=True)
def _share_callability_xdg_cache(
    monkeypatch: pytest.MonkeyPatch, _callability_xdg_cache: Path
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(_callability_xdg_cache))


LENGTH = 6000
SNP = 1100
# GENEE: one exon, read throughout. GENEA: four exons, the third without a
# read although over 90% of the gene body has reads. GENEB: a low-depth
# exon, one in a paralog region, one half read and one the caller never
# assessed (it called chr7:1-5500 only). GENED lies wholly outside that
# region; GENEC has no exon model.
EXONS = {
    "GENEE": [(401, 600, 451, 550)],
    "GENEA": [
        (1001, 1200, 1051, 1200),
        (1801, 1950, 1801, 1950),
        (2601, 2700, 2601, 2700),
        (3401, 3800, 3401, 3700),
    ],
    "GENEB": [
        (4201, 4300, 4201, 4300),
        (4601, 4700, 4601, 4700),
        (5101, 5200, 5101, 5200),
        (5801, 5900, 5801, 5900),
    ],
    "GENED": [(5851, 5950, 5851, 5950)],
}
PARALOG = "segmental_duplication:4650-4720"
GENES = ("GENEA", "GENEB", "GENEC", "GENED", "GENEE")


def _model(path: Path, length: int = LENGTH) -> Path:
    lines = [
        "# Test exons.",
        f"#contig\tchr7\t{length}",
        "\t".join(ec.MODEL_COLUMNS),
    ]
    for gene, exons in EXONS.items():
        for number, (start, end, cds_start, cds_end) in enumerate(exons, start=1):
            limits = PARALOG if (gene, number) == ("GENEB", 2) else ""
            lines.append(
                f"{gene}\tNM_{gene}.1\tMANE Select\t+\t{number}\t{len(exons)}\tchr7"
                f"\t{start}\t{end}\t{cds_start}\t{cds_end}\t{limits}"
            )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _starts() -> list[int]:
    covered = [*range(301, 601, 3), *range(901, 2451, 3), *range(2751, 3801, 3)]
    low = list(range(4101, 4301, 34))  # about 3x
    return sorted([*covered, *low, *range(4501, 4701, 3), *range(5001, 5052, 2)])


@pytest.fixture(scope="module")
def sample(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A sample folder: BAM, bcftools SNP calls with their gVCF (chr7:1-5500),
    ClinVar calls (a pathogenic SNP in GENEA), the exon model and gene list."""
    folder = tmp_path_factory.mktemp("callability sample")
    rng = random.Random(1177)
    seq = "".join(rng.choice("ACGT") for _ in range(LENGTH))
    alt = "C" if seq[SNP - 1] != "C" else "G"
    ref = write_fasta(folder / "ref.fa", {"chr7": seq})
    lines = [f"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr7\tLN:{LENGTH}\n@RG\tID:r\tSM:S"]
    for n, start in enumerate(_starts()):
        bases = seq[start - 1 : start + 99]
        if start <= SNP < start + 100:
            bases = bases[: SNP - start] + alt + bases[SNP - start + 1 :]
        lines.append(
            f"r{n}\t0\tchr7\t{start}\t60\t{len(bases)}M\t*\t0\t0\t{bases}"
            f"\t{'I' * len(bases)}\tRG:Z:r"
        )
    bam = Path(sam_to_bam(lines, folder / "S.bam"))
    api.call.small(
        api.CallSmallParams(
            input=bam, ref=ref, outdir=folder, threads=1, region="chr7:1-5500",
            ploidy="GRCh38",
            reference_evidence="gvcf",
        )
    )  # fmt: skip
    clinvar = folder / "clinvar.vcf"
    clinvar.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=7,length=6000>\n"
        '##INFO=<ID=CLNSIG,Number=.,Type=String,Description="CLNSIG">\n'
        '##INFO=<ID=GENEINFO,Number=1,Type=String,Description="GENEINFO">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        f"7\t500\t2\t{seq[499]}\t{'C' if seq[499] != 'C' else 'G'}\t.\t.\t"
        "CLNSIG=Pathogenic;GENEINFO=GENEE:5\n"
        f"7\t{SNP}\t1\t{seq[SNP - 1]}\t{alt}\t.\t.\tCLNSIG=Pathogenic;GENEINFO=GENEA:1\n",
        encoding="utf-8",
        newline="\n",
    )
    api.annotate.clinvar(
        api.AnnotateClinvarParams(
            vcf_input=folder / "S_snp.indel.g.vcf.gz",
            clinvar_file=Path(bgzip_index_fast(clinvar)),
            ref=ref,
            outdir=folder,
            threads=1,
        )
    )
    (folder / "genes.tsv").write_text("gene\n" + "\n".join(GENES) + "\n", encoding="utf-8")  # fmt: skip
    _model(folder / "exons.tsv")
    return folder


@pytest.fixture(scope="module")
def _called_sample(sample: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """``sample`` with default ``health callability`` already run once."""
    result = _callability(sample)
    assert result.exit_code == 0
    folder = tmp_path_factory.mktemp("callability-default") / "S"
    shutil.copytree(sample, folder)
    return folder


def _callability(folder: Path, **params: object) -> api.Result:
    return api.health.callability(
        api.HealthCallabilityParams(
            vcf_input=folder / "S_snp.vcf.gz",
            gene_list=str(folder / "genes.tsv"),
            exons=folder / "exons.tsv",
            outdir=folder,
            **params,  # type: ignore[arg-type]
        ),
        check=False,
    )


def _exons(folder: Path) -> dict[tuple[str, int], dict[str, str]]:
    with open(folder / "exon_callability.tsv", encoding="utf-8") as stream:
        rows = csv.DictReader(
            (line for line in stream if not line.startswith("#")), delimiter="\t"
        )
        return {(r["gene"], int(r["exon"])): r for r in rows}


def _error(result: api.Result) -> str:
    return result.error.message if result.error else ""


def _body_read_fraction(bam: Path, region: str) -> float:
    depths = run_command(
        ["samtools", "depth", "-a", "-r", region, str(bam)], capture_output=True
    ).stdout.splitlines()
    return sum(int(line.split("\t")[2]) > 0 for line in depths) / len(depths)


@needs_htslib
def test_1177_an_unread_exon_keeps_a_gene_with_reads_over_90_percent_of_its_body_from_passing(
    sample: Path,
) -> None:
    """#1177: a gene-body >=90% rule passes GENEA although its third exon has
    no read; exon by exon it is partial, with that exon not readable."""
    assert _body_read_fraction(sample / "S.bam", "chr7:1001-3800") >= 0.9
    result = _callability(sample)
    assert result.exit_code == 0
    genes = {g["gene"]: g for g in json.loads((sample / "exon_callability.json").read_text(encoding="utf-8"))["genes"]}  # fmt: skip
    genea = genes["GENEA"]
    assert genea["state"] == "partial"
    assert genea["not_callable"] == {"not_readable": [3]}
    assert (genea["coding_exons"], genea["exons"]["callable"]) == (4, 3)
    exon = _exons(sample)[("GENEA", 3)]
    assert (exon["status"], exon["reasons"]) == ("not_readable", "uncovered")
    # contract: CDS +/- 2 bp is the assessed region and denominator.
    assert int(exon["bases"]) == int(exon["uncovered_bases"]) == 104
    assert genea["bases"] == sum(e[3] - e[2] + 1 + 4 for e in EXONS["GENEA"])
    assert genea["readable_bases"] == genea["bases"] - 104
    assert any(w.code == "exons_not_callable" for w in result.warnings)


@needs_htslib
def test_1177_each_evidence_state_is_a_distinct_exon_status_with_its_denominators(
    sample: Path,
) -> None:
    result = _callability(sample)
    assert result.exit_code == 0, _error(result)
    exons = _exons(sample)
    expected = {
        ("GENEE", 1): ("callable", ""),
        ("GENEA", 1): ("callable", ""),
        ("GENEB", 1): ("not_readable", "low_quality_reference"),
        ("GENEB", 2): ("specialist_required", "segmental_duplication"),
        ("GENEB", 3): ("partial", "low_quality_reference|uncovered"),
        ("GENEB", 4): ("not_run", "not_assessed"),
    }
    assert {k: (exons[k]["status"], exons[k]["reasons"]) for k in expected} == expected
    snp_exon = exons[("GENEA", 1)]
    assert int(snp_exon["variant_bases"]) == 1  # a call reads its base
    assert int(snp_exon["readable_bases"]) == int(snp_exon["bases"])
    paralog = exons[("GENEB", 2)]
    # The gVCF calls the paralog bases callable; they still aren't read.
    assert int(paralog["callable_reference_bases"]) == int(paralog["bases"])
    assert int(paralog["limited_bases"]) == 4702 - 4650 + 1
    assert int(paralog["readable_bases"]) == 4649 - 4599 + 1
    partial = exons[("GENEB", 3)]
    assert 0 < int(partial["readable_bases"]) < int(partial["bases"])
    document = json.loads((sample / "exon_callability.json").read_text(encoding="utf-8"))  # fmt: skip
    states = {g["gene"]: (g["state"], g["reasons"]) for g in document["genes"]}
    assert states["GENEB"][0] == "partial"
    assert states["GENEC"] == ("not_run", ["no_exon_model"])
    assert states["GENED"] == ("not_run", ["not_assessed"])
    assert states["GENEE"] == ("callable", [])


@needs_htslib
def test_1177_records_model_reference_evidence_and_thresholds(sample: Path) -> None:
    result = _callability(sample, flank=5, confidence_depth=(15.0, 20.0))
    assert result.exit_code == 0, _error(result)
    document = json.loads((sample / "exon_callability.json").read_text(encoding="utf-8"))  # fmt: skip
    assert document["exon_model"]["name"] == "exons.tsv"
    assert len(document["exon_model"]["sha256"]) == 64
    assert document["reference"]["contigs_checked"] == ["chr7"]
    assert document["reference"]["fasta"] == "ref.fa"
    assert document["evidence"]["engine"] == "bcftools"
    assert document["evidence"]["quality_model"] == "depth_only"
    assert document["evidence"]["region"] == "chr7:1-5500"
    # Relative to the document: no private folder names (PR #1357 review).
    assert document["evidence"]["file"] == "S_snp.indel.g.vcf.gz"
    assert (document["thresholds"]["min_depth"], document["thresholds"]["flank"]) == (
        15.0,
        5,
    )
    assert set(document["unassessed_variant_classes"]) >= {
        "copy_number_and_structural",
        "paralog_regions",
    }
    assert int(_exons(sample)[("GENEA", 3)]["bases"]) == 100 + 10
    roles = {o.role for o in result.outputs}
    assert {"exon_callability", "exon_callability_table"} <= roles
    assert any(i.role == "reference_evidence" for i in result.inputs)


@needs_htslib
def test_1177_refuses_an_exon_model_of_another_build(
    sample: Path, tmp_path: Path
) -> None:
    other = _model(tmp_path / "other.tsv", length=LENGTH + 1)
    result = api.health.callability(
        api.HealthCallabilityParams(
            vcf_input=sample / "S_snp.vcf.gz", gene_list=str(sample / "genes.tsv"),
            exons=other, outdir=tmp_path,
        ),
        check=False,
    )  # fmt: skip
    assert result.exit_code != 0
    assert "another build" in _error(result)
    bundled = api.health.callability(
        api.HealthCallabilityParams(vcf_input=sample / "S_snp.vcf.gz", outdir=tmp_path),
        check=False,
    )
    assert bundled.exit_code != 0
    assert "neither the GRCh38 nor the GRCh37" in _error(bundled)
    assert not (tmp_path / "exon_callability.json").exists()


@needs_htslib
def test_1177_a_vcf_without_reference_evidence_says_how_to_get_it(
    tmp_path: Path,
) -> None:
    vcf = tmp_path / "calls.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr7,length=6000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "chr7\t10\t.\tA\tC\t50\t.\t.\tGT\t0/1\n",
        encoding="utf-8",
        newline="\n",
    )
    result = api.health.callability(
        api.HealthCallabilityParams(
            vcf_input=Path(bgzip_index_fast(vcf)), outdir=tmp_path
        ),
        check=False,
    )
    assert result.exit_code != 0
    assert "--reference-evidence gvcf" in _error(result)


@needs_htslib
def test_1177_server_scope_keeps_a_gvcf_outside_it_unread(sample: Path) -> None:
    """PR #1357 review: a VCF a server job may read led, through its
    manifest, to a gVCF outside the allowed folders."""
    with read_scope.limited_to(lambda p: not str(p).endswith(".g.vcf.gz")):
        result = _callability(sample)
    assert result.exit_code != 0
    assert "has no reference evidence" in _error(result)


@needs_htslib
def test_1177_an_exon_model_missing_an_exon_is_refused(
    sample: Path, tmp_path: Path
) -> None:
    """PR #1357 review: a model without GENEA's unread exon 3 would make
    GENEA callable."""
    model = _model(tmp_path / "exons.tsv")
    lines = model.read_text(encoding="utf-8").splitlines()
    model.write_text(
        "\n".join(
            line
            for line in lines
            if not line.startswith("GENEA\tNM_GENEA.1\tMANE Select\t+\t3\t")
        )
        + "\n",
        encoding="utf-8",
    )
    result = api.health.callability(
        api.HealthCallabilityParams(
            vcf_input=sample / "S_snp.vcf.gz", gene_list=str(sample / "genes.tsv"),
            exons=model, outdir=tmp_path,
        ),
        check=False,
    )  # fmt: skip
    assert result.exit_code != 0
    assert "gene GENEA has exons [1, 2, 4]" in _error(result)


@pytest.mark.parametrize("span", ["4670-4650", "0-4601", "4650-6001"])
def test_exon_model_rejects_invalid_limitation_bounds(
    tmp_path: Path, span: str
) -> None:
    model = _model(tmp_path / "invalid.tsv")
    text = model.read_text(encoding="utf-8").replace(PARALOG, f"dup:{span}")
    model.write_text(text, encoding="utf-8")
    with pytest.raises(UsageError, match="limitation"):
        ec.load_model(model)


_GQ_GVCF = """##fileformat=VCFv4.2
##contig=<ID=chr7,length=6000>
##INFO=<ID=END,Number=1,Type=Integer,Description="End">
##FORMAT=<ID=GT,Number=1,Type=String,Description="GT">
##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="GQ">
##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum DP">
##GVCFBlock0-20=minGQ=0(inclusive),maxGQ=20(exclusive)
#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS
chr7\t1\t.\tA\t<NON_REF>\t.\t.\tEND=1000\tGT:GQ:MIN_DP\t0/0:50:30
chr7\t1001\t.\tA\t<NON_REF>\t.\t.\tEND=6000\tGT:GQ:MIN_DP\t0/0:5:30
"""


@needs_htslib
def test_1357_structural_variant_end_is_not_reference_evidence(tmp_path: Path) -> None:
    structural = tmp_path / "structural.vcf"
    text = (
        _GQ_GVCF.replace(
            "##GVCFBlock0-20=minGQ=0(inclusive),maxGQ=20(exclusive)\n", ""
        ).split("chr7\t1\t")[0]
        + "chr7\t1\t.\tA\t<DEL>\t50\tPASS\tEND=6000\tGT\t0/1\n"
    )
    structural.write_text(text, encoding="utf-8", newline="\n")
    result = api.health.callability(
        api.HealthCallabilityParams(
            vcf_input=Path(bgzip_index_fast(structural)),
            exons=_model(tmp_path / "exons.tsv"),
            gene_list=str(_genes(tmp_path)),
            outdir=tmp_path,
        ),
        check=False,
    )
    assert result.exit_code != 0
    assert "has no reference evidence" in _error(result)


@needs_htslib
@pytest.mark.parametrize(
    "bounds,message",
    [
        (("", "2700"), "cds_start and cds_end"),
        (("2601", ""), "cds_start and cds_end"),
        (("2700", "2601"), "exon and CDS bounds"),
        (("2500", "2700"), "exon and CDS bounds"),
    ],
)
def test_1357_invalid_cds_bounds_do_not_hide_unread_exon(
    sample: Path, tmp_path: Path, bounds: tuple[str, str], message: str
) -> None:
    model = _model(tmp_path / "invalid-bounds.tsv")
    lines = model.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if line.startswith("GENEA\t") and "\t3\t4\t" in line:
            row = line.split("\t")
            row[ec.MODEL_COLUMNS.index("cds_start")] = bounds[0]
            row[ec.MODEL_COLUMNS.index("cds_end")] = bounds[1]
            lines[i] = "\t".join(row)
    model.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    result = api.health.callability(
        api.HealthCallabilityParams(
            vcf_input=sample / "S_snp.vcf.gz", exons=model,
            gene_list=str(sample / "genes.tsv"), outdir=tmp_path,
        ),
        check=False,
    )  # fmt: skip
    assert result.exit_code != 0
    assert message in _error(result)


@needs_htslib
@pytest.mark.parametrize(
    "alt,gt,dp,gq,overlap",
    [
        ("T", "0/1", 1, 50, False),
        ("T", "0/1", 30, 1, False),
        ("T", "1/2", 30, 50, False),
        ("N", "0/1", 30, 50, False),
        ("T", "0/1", 30, 1, True),
    ],
)
def test_1357_unresolved_or_low_quality_alt_is_not_readable(
    tmp_path: Path, alt: str, gt: str, dp: int, gq: int, overlap: bool
) -> None:
    gvcf = tmp_path / "low_alt.g.vcf"
    text = _GQ_GVCF.replace(
        "##GVCFBlock",
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="DP">\n##GVCFBlock',
    ).replace(
        "END=1000\tGT:GQ:MIN_DP\t0/0:50:30",
        "END=499\tGT:GQ:MIN_DP\t0/0:50:30\n"
        f"chr7\t500\t.\tA\t{alt},<NON_REF>\t50\tPASS\t.\tGT:GQ:DP\t{gt}:{gq}:{dp}\n"
        "chr7\t501\t.\tA\t<NON_REF>\t.\t.\tEND=1000\tGT:GQ:MIN_DP\t0/0:50:30",
    )
    if overlap:
        text = text.replace(
            "chr7\t501",
            "chr7\t500\t.\tA\tG,<NON_REF>\t50\tPASS\t.\tGT:GQ:DP\t0/1:50:30\nchr7\t501",
        )
    gvcf.write_text(text, encoding="utf-8", newline="\n")
    api.health.callability(
        api.HealthCallabilityParams(
            vcf_input=Path(bgzip_index_fast(gvcf)),
            exons=_model(tmp_path / "exons.tsv"),
            gene_list=str(_genes(tmp_path)),
            outdir=tmp_path,
        )
    )
    exon = _exons(tmp_path)[("GENEE", 1)]
    assert (exon["status"], exon["reasons"], exon["low_quality_variant_bases"]) == (
        "partial",
        "low_quality_variant",
        "1",
    )


@needs_htslib
def test_1357_multisample_gvcf_does_not_silently_assess_first_sample(
    tmp_path: Path,
) -> None:
    gvcf = tmp_path / "multisample.g.vcf"
    text = _GQ_GVCF.replace("\tFORMAT\tS\n", "\tFORMAT\tS\tOTHER\n")
    text = text.replace("\t0/0:50:30\n", "\t0/0:50:30\t./.:.:.\n").replace(
        "\t0/0:5:30\n", "\t0/0:5:30\t./.:.:.\n"
    )
    gvcf.write_text(text, encoding="utf-8", newline="\n")
    result = api.health.callability(
        api.HealthCallabilityParams(
            vcf_input=Path(bgzip_index_fast(gvcf)),
            exons=_model(tmp_path / "exons.tsv"),
            gene_list=str(_genes(tmp_path)),
            outdir=tmp_path,
        ),
        check=False,
    )
    assert result.exit_code != 0
    assert "--sample" in _error(result)


@needs_htslib
@pytest.mark.parametrize(
    "alt,filter_,gt,unread",
    [("T", "Fail", "0/1", "filtered"), ("T", "PASS", "./.", "no_call")],
)
def test_1357_passing_alt_does_not_mask_overlapping_failed_call(
    tmp_path: Path, alt: str, filter_: str, gt: str, unread: str
) -> None:
    gvcf = tmp_path / "overlap.g.vcf"
    text = _GQ_GVCF.replace(
        "##GVCFBlock",
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="DP">\n'
        '##FILTER=<ID=Fail,Description="Failed">\n##GVCFBlock',
    ).replace(
        "END=1000\tGT:GQ:MIN_DP\t0/0:50:30",
        "END=499\tGT:GQ:MIN_DP\t0/0:50:30\n"
        "chr7\t500\t.\tA\tG,<NON_REF>\t50\tPASS\t.\tGT:GQ:DP\t0/1:50:30\n"
        f"chr7\t500\t.\tA\t{alt},<NON_REF>\t50\t{filter_}\t.\tGT:GQ:DP\t{gt}:50:30\n"
        "chr7\t501\t.\tA\t<NON_REF>\t.\t.\tEND=1000\tGT:GQ:MIN_DP\t0/0:50:30",
    )
    gvcf.write_text(text, encoding="utf-8", newline="\n")
    api.health.callability(
        api.HealthCallabilityParams(
            vcf_input=Path(bgzip_index_fast(gvcf)),
            exons=_model(tmp_path / "exons.tsv"),
            gene_list=str(_genes(tmp_path)),
            outdir=tmp_path,
        )
    )
    exon = _exons(tmp_path)[("GENEE", 1)]
    assert (exon["status"], exon[f"{unread}_bases"]) == ("partial", "1")


def test_exon_past_the_contig_end_cannot_be_clipped_to_callable(tmp_path: Path) -> None:
    model = _model(tmp_path / "short.tsv", length=5949)
    with pytest.raises(UsageError, match="GENED"):
        ec.load_model(model)


@needs_htslib
def test_exon_flank_stops_at_the_contig_end(tmp_path: Path) -> None:
    gvcf = tmp_path / "sample.g.vcf"
    gvcf.write_text(_GQ_GVCF.replace("0/0:5:30", "0/0:50:30"), encoding="utf-8")
    model = _model(tmp_path / "exons.tsv")
    text = model.read_text(encoding="utf-8").replace("5950", "6000")
    model.write_text(text, encoding="utf-8")
    api.health.callability(
        api.HealthCallabilityParams(
            vcf_input=Path(bgzip_index_fast(gvcf)),
            exons=model,
            gene_list=str(_genes(tmp_path)),
            flank=2,
            outdir=tmp_path,
        )
    )
    exon = _exons(tmp_path)[("GENED", 1)]
    assert exon["end"] == "6000"
    assert exon["status"] == "callable"
    assert exon["readable_bases"] == exon["bases"] == "152"


@needs_htslib
def test_1177_low_genotype_quality_blocks_are_not_read(tmp_path: Path) -> None:
    """A GQ gVCF (GATK-style blocks): depth 30 everywhere, but GQ 5 from 1001."""
    gvcf = tmp_path / "sample.g.vcf"
    gvcf.write_text(_GQ_GVCF, encoding="utf-8", newline="\n")
    result = api.health.callability(
        api.HealthCallabilityParams(
            vcf_input=Path(bgzip_index_fast(gvcf)),
            exons=_model(tmp_path / "exons.tsv"),
            gene_list=str(_genes(tmp_path)),
            outdir=tmp_path,
        )
    )
    assert result.exit_code == 0
    exons = _exons(tmp_path)
    assert exons[("GENEE", 1)]["status"] == "callable"
    assert (exons[("GENEA", 1)]["status"], exons[("GENEA", 1)]["reasons"]) == (
        "not_readable",
        "low_quality_reference",
    )


def _genes(folder: Path) -> Path:
    path = folder / "genes.tsv"
    path.write_text("gene\n" + "\n".join(GENES) + "\n", encoding="utf-8")
    return path


def _report(
    folder: Path, outdir: Path, *select: str
) -> tuple[int, str, dict[str, Any]]:
    out = io.StringIO()
    code = 0
    # Later options win: ``select`` may give another --gene-list.
    with redirect_stdout(out):
        try:
            main(["report", "make", "--outdir", str(outdir), "--gene-list",
                  str(folder / "genes.tsv"), *(select or ("--workspace", str(folder)))])  # fmt: skip
        except SystemExit as error:
            code = int(error.code or 0)
    report = json.loads((outdir / "S_personal_report.json").read_text(encoding="utf-8"))
    return code, out.getvalue(), report


@needs_htslib
def test_1177_report_separates_not_reported_not_readable_and_not_run(
    sample: Path, tmp_path: Path
) -> None:
    _callability(sample)
    code, _, report = _report(sample, tmp_path)
    assert code == 0
    section = report["sections"]["exon_callability"]
    assert section["status"] == "ok"
    results = {g["gene"]: (g["state"], g["result"]) for g in section["genes"]}
    assert results == {
        "GENEA": ("partial", "reported"),  # the pathogenic SNP
        "GENEE": ("callable", "not_reported"),
        "GENEB": ("partial", "not_readable"),
        "GENEC": ("not_run", "not_run"),
        "GENED": ("not_run", "not_run"),
    }
    exons = {g["gene"]: g["exons_not_callable"] for g in section["genes"]}
    assert exons["GENEA"] == "exon 3 not readable"
    # The most severe first, whatever the exon order (PR #1357 review).
    assert exons["GENEB"] == (
        "exon 1 not readable; exon 3 partial; exon 2 specialist required; "
        "exon 4 not run"
    )
    assert section["counts"]["result_not_reported"] == 1
    assert section["all_exons"] == "exon_callability.tsv"
    assert section["evidence"] == "S_snp.indel.g.vcf.gz"
    assert section["sources"][0]["command"] == "health callability"
    assert "does not rule out disease" in section["note"]
    markdown = (tmp_path / "S_personal_report.md").read_text(encoding="utf-8")
    html = (tmp_path / "S_personal_report.html").read_text(encoding="utf-8")
    for text in ("not reported", "not readable", "not run"):
        assert f"**{text}**" in markdown and f"<b>{text}</b>" in html


def _copy_with_callability(called_sample: Path, tmp_path: Path) -> Path:
    folder = tmp_path / "S"
    shutil.copytree(called_sample, folder)
    return folder


def _results(folder: Path, tmp_path: Path) -> tuple[dict[str, str], set[str]]:
    _, _, report = _report(folder, tmp_path / "report")
    section = report["sections"]["exon_callability"]
    return (
        {g["gene"]: g["result"] for g in section["genes"]},
        {w["code"] for w in section["warnings"]},
    )


@needs_htslib
def test_1177_report_renders_a_callability_document_without_thresholds(
    _called_sample: Path, tmp_path: Path
) -> None:
    """PR #1357 review: a document lacking min_depth/min_gq (edited, or from
    another version) crashed the HTML and Markdown rendering."""
    folder = _copy_with_callability(_called_sample, tmp_path)
    path = folder / "exon_callability.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    del document["thresholds"]["min_depth"], document["thresholds"]["min_gq"]
    path.write_text(json.dumps(document), encoding="utf-8")
    code, _, report = _report(folder, tmp_path / "report")
    assert code == 0
    assert report["sections"]["exon_callability"]["status"] == "ok"
    assert "outside known short-read limitations" in (
        tmp_path / "report" / "S_personal_report.md"
    ).read_text(encoding="utf-8")


@needs_htslib
def test_1177_unplaced_clinvar_calls_leave_no_gene_not_reported(
    _called_sample: Path, tmp_path: Path
) -> None:
    """A P/LP call ClinVar names no gene for can't be placed: no gene may
    then read as not reported, although every exon of GENEE was read."""
    folder = _copy_with_callability(_called_sample, tmp_path)
    clinvar = folder / "clinvar.vcf"
    with gzip.open(folder / "clinvar.vcf.gz", "rt", encoding="utf-8") as source:
        text = source.read()
    clinvar.write_text(
        text.replace(";GENEINFO=GENEA:1", ""), encoding="utf-8", newline="\n"
    )
    api.annotate.clinvar(
        api.AnnotateClinvarParams(
            vcf_input=folder / "S_snp.indel.g.vcf.gz",
            ref=folder / "ref.fa",
            threads=1,
            clinvar_file=Path(bgzip_index_fast(clinvar, folder / "unnamed.vcf.gz")),
            outdir=folder,
        )
    )
    results, warnings = _results(folder, tmp_path)
    assert results["GENEE"] == "not_run"
    assert "not_reported" not in results.values()
    assert "clinvar_not_combined" in warnings


@needs_htslib
def test_1177_clinvar_on_another_call_set_is_not_combined(
    _called_sample: Path, tmp_path: Path
) -> None:
    """ClinVar annotated bcftools' indel calls, which have no gVCF: the
    SNP gVCF's callable exons say nothing about them."""
    folder = _copy_with_callability(_called_sample, tmp_path)
    api.call.small(
        api.CallSmallParams(variants="indel",
            input=folder / "S.bam", ref=folder / "ref.fa", outdir=folder,
            threads=1, region="chr7:1-5500", ploidy="GRCh38",
        )
    )  # fmt: skip
    api.annotate.clinvar(
        api.AnnotateClinvarParams(
            vcf_input=folder / "S_indel.vcf.gz", ref=folder / "ref.fa", threads=1,
            clinvar_file=folder / "clinvar.vcf.gz", outdir=folder,
        )
    )  # fmt: skip
    results, warnings = _results(folder, tmp_path)
    assert results["GENEE"] == "not_run"
    assert "clinvar_not_combined" in warnings


@needs_htslib
def test_1177_clinvar_on_rewritten_calls_is_not_combined_with_a_stale_assessment(
    _called_sample: Path, tmp_path: Path
) -> None:
    """PR #1357 review: the caller rewrote the gVCF and only ClinVar was rerun."""
    folder = _copy_with_callability(_called_sample, tmp_path)
    api.call.small(
        api.CallSmallParams(
            input=folder / "S.bam", ref=folder / "ref.fa", outdir=folder,
            threads=1, region="chr7:1-5000", ploidy="GRCh38", reference_evidence="gvcf",
        )
    )  # fmt: skip
    api.annotate.clinvar(
        api.AnnotateClinvarParams(
            vcf_input=folder / "S_snp.indel.g.vcf.gz", ref=folder / "ref.fa", threads=1,
            clinvar_file=folder / "clinvar.vcf.gz", outdir=folder,
        )
    )  # fmt: skip
    results, warnings = _results(folder, tmp_path)
    assert results["GENEE"] == "not_run"
    assert "clinvar_not_combined" in warnings


@needs_htslib
def test_1357_snp_only_annotation_does_not_exclude_indel_findings(
    _called_sample: Path, tmp_path: Path
) -> None:
    folder = _copy_with_callability(_called_sample, tmp_path)
    api.annotate.clinvar(
        api.AnnotateClinvarParams(
            vcf_input=folder / "S_snp.vcf.gz", ref=folder / "ref.fa", threads=1,
            clinvar_file=folder / "clinvar.vcf.gz", outdir=folder,
        )
    )  # fmt: skip
    results, warnings = _results(folder, tmp_path)
    assert results["GENEA"] == "reported"
    assert results["GENEE"] == "not_run"
    assert "clinvar_not_combined" in warnings


@needs_htslib
def test_1177_genes_outside_the_reports_own_list_are_not_run(
    _called_sample: Path, tmp_path: Path
) -> None:
    """PR #1357 review: another panel also named genes.tsv compared equal by
    name, so GENEE, outside the report's list, read as not reported."""
    folder = _copy_with_callability(_called_sample, tmp_path)
    other = tmp_path / "other" / "genes.tsv"
    other.parent.mkdir()
    other.write_text("gene\nGENEA\nGENEB\n", encoding="utf-8")
    _, _, report = _report(folder, tmp_path / "report", "--workspace", str(folder),
                           "--gene-list", str(other))  # fmt: skip
    section = report["sections"]["exon_callability"]
    results = {g["gene"]: (g["result"], g["result_text"]) for g in section["genes"]}
    assert results["GENEE"] == ("not_run", "not in the ClinVar section's gene list")
    assert results["GENEA"][0] == "reported"


@needs_htslib
def test_1177_report_without_a_callability_run_says_how_to_run_it(
    sample: Path, tmp_path: Path
) -> None:
    folder = tmp_path / "S"
    folder.mkdir()
    for name in ("S.bam", "S.bam.bai", "genes.tsv"):
        (folder / name).write_bytes((sample / name).read_bytes())
    _, _, report = _report(
        folder, tmp_path / "report", "--input", str(folder / "S.bam")
    )
    section = report["sections"]["exon_callability"]
    assert section["status"] == "not_run"
    commands = [m["command"] for m in section["missing"]]
    assert commands[0].endswith("--reference-evidence gvcf")
    assert commands[-1].startswith("wgsextract health callability")


def test_1177_bundled_models_cover_every_built_in_gene_and_flag_pms2_paralog_exons() -> (
    None
):
    """The bundled hg19/hg38 models give each built-in list gene its select
    transcript's coding exons; PMS2's 3' exons, shared with PMS2CL, are
    flagged as short-read limitations in both builds."""
    symbols = {
        s for i in gene_lists.builtin_ids() for s in gene_lists.builtin_symbols(i)
    }
    for build in ec.BUILDS:
        model = ec.bundled_model(build)
        assert {s.upper() for s in symbols} <= set(model.genes)
        limited = {e.number for e in model.genes["PMS2"] if e.limitations}
        assert {11, 12, 13, 14, 15} <= limited


@needs_htslib
def test_1177_a_grch37_gvcf_is_assessed_with_the_hg19_model(tmp_path: Path) -> None:
    """The bundled model is chosen by the gVCF's contig lengths; GRCh37's "1"
    naming matches the model's chr1."""
    model = ec.bundled_model("hg19")
    contigs = "".join(
        f"##contig=<ID={c.removeprefix('chr')},length={n}>\n"
        for c, n in model.contigs.items()
    )
    gvcf = tmp_path / "b37.g.vcf"
    gvcf.write_text(
        _GQ_GVCF.replace("##contig=<ID=chr7,length=6000>\n", contigs).split(
            "chr7\t1\t"
        )[0]
        + "1\t1\t.\tN\t<NON_REF>\t.\t.\tEND=1000\tGT:GQ:MIN_DP\t0/0:50:30\n",
        encoding="utf-8",
        newline="\n",
    )
    result = api.health.callability(
        api.HealthCallabilityParams(
            vcf_input=Path(bgzip_index_fast(gvcf)), outdir=tmp_path
        )
    )
    document = json.loads((tmp_path / "exon_callability.json").read_text(encoding="utf-8"))  # fmt: skip
    assert document["build"] == "hg19"
    assert document["exon_model"]["transcripts"] == "RefSeq Select"
    assert "1" in document["reference"]["contigs_checked"]
    # No record covers an exon: every coding exon was assessed and unread.
    assert result.details is not None
    counts = result.details["counts"]
    assert isinstance(counts, dict)
    assert counts["not_readable"] == 84


@needs_htslib
def test_1285_pms2_names_specialist_but_remains_unreadable(tmp_path: Path) -> None:
    """A high-quality reference block does not make PMS2's paralog exon readable."""
    gvcf = tmp_path / "pms2.g.vcf"
    gvcf.write_text(
        _GQ_GVCF.split("chr7\t1\t")[0].replace(
            "##contig=<ID=chr7,length=6000>\n",
            "##contig=<ID=chr1,length=248956422>\n"
            "##contig=<ID=chr7,length=159345973>\n",
        )
        + "chr7\t5973300\t.\tA\t<NON_REF>\t.\t.\tEND=5973600\tGT:GQ:MIN_DP\t0/0:50:30\n",
        encoding="utf-8",
    )
    genes = tmp_path / "genes.tsv"
    genes.write_text("gene\nPMS2\n", encoding="utf-8")
    api.health.callability(
        api.HealthCallabilityParams(
            vcf_input=Path(bgzip_index_fast(gvcf)),
            gene_list=str(genes),
            outdir=tmp_path,
        )
    )
    rows = _exons(tmp_path)
    exon = rows["PMS2", 15]
    assert exon["status"] == "specialist_required"
    assert int(exon["callable_reference_bases"]) > 0
    assert exon["readable_bases"] == "0"
    assert exon["specialist"] == "health paralogs --genes pms2"
    assert rows["PMS2", 6]["specialist"] == ""
    gene = json.loads((tmp_path / "exon_callability.json").read_text(encoding="utf-8"))["genes"][0]  # fmt: skip
    assert gene["specialist"] == exon["specialist"]
    assert gene["state"] == "not_readable"
    assert 15 in gene["not_callable"]["specialist_required"]


@needs_htslib
@pytest.mark.parametrize(
    "damage",
    ["missing_file", "gene_list", "evidence", "genes", "exon_model", "thresholds"],
)
def test_report_marks_incomplete_callability_unavailable(
    _called_sample, tmp_path, damage
):
    folder = _copy_with_callability(_called_sample, tmp_path)
    path = folder / "exon_callability.json"
    if damage == "missing_file":
        path.unlink()
        for manifest in folder.rglob("*.manifest.json"):
            contents = json.loads(manifest.read_text())
            for output in contents.get("outputs", []):
                if output.get("role") == "exon_callability":
                    output["path"] = str(folder / "missing-callability.json")
            manifest.write_text(json.dumps(contents))
    else:
        document = json.loads(path.read_text(encoding="utf-8"))
        del document[damage]
        path.write_text(json.dumps(document), encoding="utf-8")
    code, _, report = _report(folder, tmp_path / "report")
    assert code == 0
    section = report["sections"]["exon_callability"]
    assert section["status"] == "not_run"
    assert "callability_unreadable" in {w["code"] for w in section["warnings"]}
