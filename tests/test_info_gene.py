"""`lookup gene` (#1166, the desktop app's offline gene page): one gene's span,
transcripts, variants and exon coverage, from local files only."""

from __future__ import annotations

import csv
import gzip
import json
import shutil
from collections.abc import Iterator
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import needs_htslib, sam_to_bam
from tests.http_server import serving
from tests.smoke_utils import state_directory_setting
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import bgzip_index_fast, run_cli_in_process
from wgsextract_cli.core import gene_map as gm
from wgsextract_cli.core import panel
from wgsextract_cli.core.gene_map import download_gene_maps

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_ANNOTATIONS_CACHE: dict[str, panel.Annotations] = {}


class _FilteredBytesResource:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read_bytes(self) -> bytes:
        return self._payload


class _FilteredFilesRoot:
    def __init__(self, real_root: Any, target: str, payload: bytes) -> None:
        self._real_root = real_root
        self._target = target
        self._payload = payload

    def joinpath(self, *descendants: str) -> Any:
        if len(descendants) == 1 and descendants[0] == self._target:
            return _FilteredBytesResource(self._payload)
        return self._real_root.joinpath(*descendants)


_ORIG_LOAD_ANNOTATIONS = panel.load_annotations.__wrapped__


def _load_brca_annotations(build: str) -> panel.Annotations:
    """Invoke the real production ``panel.load_annotations`` parser on the
    shipped gene table filtered to contigs, headers, and BRCA* rows."""
    cached = _ANNOTATIONS_CACHE.get(build)
    if cached is not None:
        return cached
    target = f"assets/panel/genes_{build}.tsv.gz"
    real_files = resources.files
    real_root = real_files("wgsextract_cli")
    raw = gzip.decompress(real_root.joinpath(target).read_bytes())
    filtered = b"".join(
        line
        for line in raw.splitlines(keepends=True)
        if line.startswith((b"#", b"chrom\t"))
        or b"\tBRCA" in line
        or b"\tSRY\t" in line
        or b"\tMT-CO1\t" in line
        or b"\tSHOX\t" in line
        or b"\tDMD\t" in line
    )
    payload = gzip.compress(filtered, compresslevel=1)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            panel.resources,
            "files",
            lambda pkg: (
                _FilteredFilesRoot(real_root, target, payload)
                if pkg == "wgsextract_cli"
                else real_files(pkg)
            ),
        )
        result = _ORIG_LOAD_ANNOTATIONS(build)
    _ANNOTATIONS_CACHE[build] = result
    return result


@pytest.fixture(scope="module", autouse=True)
def _fast_brca_annotations() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(panel, "load_annotations", _load_brca_annotations)
        yield


# BRCA1 in hg38 (minus strand); the bundled annotation spans 43044295-43170327.
EXONS = ((43044294, 43045802), (43047642, 43047703), (43124016, 43125483))
CHR17, CHR1 = 83257441, 248956422


def _refgene() -> bytes:
    starts = ",".join(str(a) for a, _ in EXONS) + ","
    ends = ",".join(str(b) for _, b in EXONS) + ","
    row = ["0", "NM_007294", "chr17", "-", "43044294", "43125483", "43045677",
           "43124115", "3", starts, ends, "0", "BRCA1", "cmpl", "cmpl", "0,0,0,"]  # fmt: skip
    return gzip.compress(("\t".join(row) + "\n").encode())


@pytest.fixture(scope="module")
def library(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A reference library built from a local refGene-shaped download."""
    reflib = tmp_path_factory.mktemp("gene-library") / "reference"
    with serving(None, {"refGene.txt.gz": _refgene()}) as server:
        with pytest.MonkeyPatch.context() as mp:
            for build in gm.GENE_MAP_URLS:
                mp.setitem(gm.GENE_MAP_URLS, build, server.url_for("refGene.txt.gz"))
            assert download_gene_maps(str(reflib))
    return reflib


@pytest.fixture(scope="module")
def _shared_inputs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("gene-inputs")
    return {
        "bam_chr": Path(_bam(root / "chr", prefix="chr")),
        "bam_nochr": Path(_bam(root / "nochr", prefix="")),
        "vcf_ann": Path(_vcf(root / "ann", annotated=True)),
        "vcf_plain": Path(_vcf(root / "plain", annotated=False)),
        "vcf_multi": Path(_vcf(root / "multi", annotated=True, second="^S2,other")),
    }


def _config(tmp_path: Path, reflib: Path) -> Path:
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + f"reference_library = {json.dumps(str(reflib))}\n",
        encoding="utf-8",
    )
    return config


def _bam(tmp_path: Path, prefix: str = "chr") -> str:
    """Reads at 30x over exon 1 and 5x over exon 2; none over exon 3."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    lines = [
        "@HD\tVN:1.6\tSO:unsorted",
        f"@SQ\tSN:{prefix}1\tLN:{CHR1}",
        f"@SQ\tSN:{prefix}17\tLN:{CHR17}",
    ]
    reads = 0
    for (start, end), depth in zip(EXONS[:2], (30, 5), strict=True):
        # 50 bp reads starting every 50/depth bases cover the exon evenly.
        for first in range(start - 49, end):
            for _ in range(depth if (first - start) % 50 == 0 else 0):
                reads += 1
                lines.append(
                    f"r{reads}\t0\t{prefix}17\t{first + 1}\t60\t50M\t*\t0\t0\t"
                    f"{'A' * 50}\t{'I' * 50}"
                )
    return sam_to_bam(lines, tmp_path / "sample.bam")


CSQ = "Allele|Consequence|IMPACT|SYMBOL|Feature|HGVSc|HGVSp"


def _vcf(tmp_path: Path, *, annotated: bool = True, second: str | None = None) -> str:
    tmp_path.mkdir(parents=True, exist_ok=True)
    info = [
        '##INFO=<ID=DP,Number=1,Type=Integer,Description="Depth">',
    ]
    if annotated:
        info += [
            f'##INFO=<ID=CSQ,Number=.,Type=String,Description="Consequence annotations from Ensembl VEP. Format: {CSQ}">',
            '##INFO=<ID=CLNSIG,Number=.,Type=String,Description="ClinVar significance">',
            '##INFO=<ID=GNOMAD_AF,Number=A,Type=Float,Description="gnomAD Allele Frequency">',
            '##INFO=<ID=ACMG_CLASS,Number=A,Type=String,Description="fastVEP ACMG class">',
            "##bcftools_annotateCommand=annotate -a /data/lib/clinvar_20251101.vcf.gz -c INFO/CLNSIG in.vcf.gz",
        ]  # fmt: skip
    records = [
        ("43045712", "G", "A", "CSQ=A|missense_variant|MODERATE|BRCA1|NM_007294|c.1A>G|p.M1V;GNOMAD_AF=0.00001;ACMG_CLASS=VUS", "0/1"),
        ("43047650", "C", "T", "CSQ=T|stop_gained|HIGH|BRCA1|NM_007294|c.2C>T|p.Q2*;CLNSIG=Pathogenic;ACMG_CLASS=P", "0/1"),
        ("43124096", "A", "G", "CSQ=G|synonymous_variant|LOW|BRCA1|NM_007294|c.3A>G|p.=;CLNSIG=Benign;GNOMAD_AF=0.35;ACMG_CLASS=B", "1/1"),
        ("50000000", "T", "C", "CSQ=C|intergenic_variant|MODIFIER|||;GNOMAD_AF=0.5", "0/1"),
    ]  # fmt: skip
    body = "".join(
        f"chr17\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t"
        f"DP=30{';' + extra if annotated else ''}\tGT:DP\t{gt}:30"
        + (("\t0/1:30" if pos == "43047650" else "\t0/0:30") if second else "")
        + "\n"
        for pos, ref, alt, extra, gt in records
    )
    plain = tmp_path / "sample.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID=chr1,length={CHR1}>\n##contig=<ID=chr17,length={CHR17}>\n"
        + "\n".join(info)
        + '\n##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1"
        + (f"\t{second}" if second else "")
        + "\n"
        + body,
        encoding="utf-8",
    )
    return bgzip_index_fast(plain)


def _gene(config: Path, *args: str) -> dict:
    code, stdout, stderr = run_cli_in_process(
        ["lookup", "gene", "--config", str(config), "--json", *args]
    )
    assert code == 0, stderr
    return json.loads(stdout)


@needs_htslib
@pytest.mark.parametrize(
    ("command", "selection"),
    [
        ("gene", "none"),
        ("gene", "explicit"),
        ("gene", "workspace"),
        ("table", "config"),
        ("table", "none"),
    ],
)
def test_1900_multi_sample_commands_select_the_person_not_the_first_column(
    tmp_path: Path,
    library: Path,
    _shared_inputs: dict[str, Path],
    command: str,
    selection: str,
) -> None:
    config = _config(tmp_path, library)
    sample = "^S2,other"
    vcf_path = _shared_inputs["vcf_multi"]
    if selection == "workspace":
        (tmp_path / "genome-config.toml").write_text(
            f'vcf_sample = "{sample}"\n', encoding="utf-8"
        )
        local_vcf = tmp_path / "sample.vcf.gz"
        shutil.copy2(vcf_path, local_vcf)
        shutil.copy2(f"{vcf_path}.tbi", f"{local_vcf}.tbi")
        vcf_path = local_vcf
    if selection in {"config", "explicit"}:
        default = sample if selection == "config" else "S1"
        with config.open("a", encoding="utf-8") as file:
            file.write(f'vcf_sample = "{default}"\n')
    args = ["--config", str(config), "--vcf-input", str(vcf_path)]
    if selection == "explicit":
        args += ["--sample", sample]
    if command == "gene":
        argv = ["lookup", "gene", "--gene", "BRCA1", "--json"]
    else:
        argv = ["vcf", "export", "--no-sqlite", "--outdir", str(tmp_path / "tables")]
    code, stdout, stderr = run_cli_in_process([*argv, *args])
    if selection == "none":
        assert code != 0
        assert all(text in stderr for text in ("--sample", "S1", sample))
    elif command == "gene":
        assert code == 0, stderr
        rows = json.loads(stdout)["details"]["variants"]["rows"]
        assert [row["pos"] for row in rows] == [43047650]
    else:
        assert code == 0, stderr
        (table,) = (tmp_path / "tables").glob("*.tsv")
        with table.open(encoding="utf-8") as file:
            assert [row["pos"] for row in csv.DictReader(file, delimiter="\t")] == [
                "43047650"
            ]


@needs_htslib
def test_1166_gene_page_reads_transcripts_variants_and_exon_coverage(
    tmp_path: Path, library: Path, _shared_inputs: dict[str, Path]
) -> None:
    result = _gene(
        _config(tmp_path, library),
        "--gene", "brca1", "--input", str(_shared_inputs["bam_chr"]),
        "--vcf-input", str(_shared_inputs["vcf_ann"]), "--min-depth", "20",
    )  # fmt: skip
    page = result["details"]
    assert page["gene"]["symbol"] == "BRCA1"
    assert page["gene"]["locus"] == "chr17:43044295-43170327"
    assert page["notices"] == []
    (transcript,) = page["transcripts"]["items"]
    assert transcript["accession"] == "NM_007294"
    assert transcript["exons"][0] == [43044295, 43045802]
    assert "refGene" in page["transcripts"]["source"]

    variants = page["variants"]
    assert {"vep", "clinvar", "gnomad", "acmg"} <= set(variants["annotations"])
    # Only the gene's variants, each tagged with the page filters it passes.
    assert {row["pos"]: row["filters"] for row in variants["rows"]} == {
        43045712: ["rare_damaging"],
        43047650: ["rare_damaging", "clinvar_plp", "acmg_plp"],
        43124096: [],
    }
    clinvar = next(p for p in variants["provenance"] if p["annotation"] == "clinvar")
    assert any("clinvar_20251101.vcf.gz" in line for line in clinvar["header"])
    assert not any("/data/lib" in line for line in clinvar["header"])
    assert variants["acmg_disclaimer"]

    coverage = page["coverage"]
    assert coverage["threshold"] == 20
    exons = {(e["start"], e["end"]): e for e in coverage["exons"]}
    assert exons[(43044295, 43045802)]["callable_fraction"] == 1
    assert not exons[(43044295, 43045802)]["below"]
    assert exons[(43047643, 43047703)]["mean"] == 5
    assert exons[(43047643, 43047703)]["below"]
    assert exons[(43124017, 43125483)]["min"] == 0
    assert coverage["exons_below"] == 2
    assert result["metrics"]["exons_below"] == 2


@needs_htslib
def test_1166_missing_data_is_named_with_the_command_that_makes_it(
    tmp_path: Path, _shared_inputs: dict[str, Path]
) -> None:
    empty = tmp_path / "empty-library"
    empty.mkdir()
    vcf = str(_shared_inputs["vcf_plain"])
    result = _gene(_config(tmp_path, empty), "--gene", "BRCA1", "--vcf-input", vcf)
    notices = result["details"]["notices"]
    commands = {n.get("annotation") or n["code"]: n["command"] for n in notices}
    assert commands["transcripts_missing"].startswith("wgsextract data get gene-map")
    assert commands["consequence"].startswith("wgsextract annotate vep --vcf-input")
    assert commands["clinvar"].startswith("wgsextract annotate clinvar")
    assert commands["gnomad"].startswith("wgsextract annotate gnomad")
    assert commands["acmg"].startswith("wgsextract health acmg")
    assert "alignment_missing" in commands
    assert result["details"]["coverage"] == {"status": "missing"}
    assert {w["code"] for w in result["warnings"]} >= {
        "gene_transcripts_missing",
        "gene_alignment_missing",
    }


@needs_htslib
def test_gene_filter_counts_include_rows_beyond_the_page(
    tmp_path: Path, library: Path, _shared_inputs: dict[str, Path], monkeypatch
) -> None:
    from wgsextract_cli.core import gene_summary

    monkeypatch.setattr(gene_summary, "MAX_ROWS", 1)
    args = ["--config", str(_config(tmp_path, library)), "--gene", "BRCA1"]
    args.extend(["--vcf-input", str(_shared_inputs["vcf_ann"])])
    code, stdout, stderr = run_cli_in_process(["lookup", "gene", *args])
    assert code == 0, stderr
    assert "3 carried" in stdout
    assert "clinvar plp: 1" in stdout


@needs_htslib
def test_1166_export_writes_one_filter_as_tsv(
    tmp_path: Path, library: Path, _shared_inputs: dict[str, Path]
) -> None:
    out = tmp_path / "out"
    result = _gene(
        _config(tmp_path, library),
        "--gene", "BRCA1", "--vcf-input", str(_shared_inputs["vcf_ann"]),
        "--export", "clinvar-plp", "-o", str(out),
    )  # fmt: skip
    table = out / "sample_BRCA1_clinvar-plp_variants.tsv"
    assert [o["path"] for o in result["outputs"]] == [str(table)]
    with open(table, encoding="utf-8", newline="") as f:
        rows = list(
            csv.DictReader((x for x in f if not x.startswith("#")), delimiter="\t")
        )
    assert [(r["pos"], r["clinvar_significance"]) for r in rows] == [
        ("43047650", "Pathogenic")
    ]


def test_1166_unknown_gene_is_a_usage_error(tmp_path: Path) -> None:
    code, _, stderr = run_cli_in_process(
        [
            "lookup",
            "gene",
            "--config",
            str(_config(tmp_path, tmp_path)),
            "--gene",
            "BRCAX1",
        ]
    )
    assert code == 2
    assert "BRCAX1" in stderr


@needs_htslib
def test_1166_reads_and_variants_named_differently_both_count(
    tmp_path: Path, library: Path, _shared_inputs: dict[str, Path]
) -> None:
    # A GRCh37-style BAM (17) with a UCSC-style VCF (chr17): each is read in
    # its own names, so the variant table isn't silently empty.
    page = _gene(
        _config(tmp_path, library),
        "--gene", "BRCA1", "--input", str(_shared_inputs["bam_nochr"]),
        "--vcf-input", str(_shared_inputs["vcf_ann"]), "--min-depth", "20",
    )["details"]  # fmt: skip
    assert page["gene"]["locus"] == "17:43044295-43170327"
    assert page["variants"]["region"] == "chr17:43044295-43170327"
    assert len(page["variants"]["rows"]) == 3
    assert page["coverage"]["exons_below"] == 2
    assert page["notices"] == []


def test_one_low_depth_base_in_a_long_exon_still_counts_as_below() -> None:
    from wgsextract_cli.core.gene_models import Transcript
    from wgsextract_cli.core.gene_summary import _exon_coverage

    exon = (0, 25_000)
    transcript = Transcript("GENE", "NM_1", "chr1", "+", 0, 25_000, exon, (exon,))
    depths = [10] * 25_000
    depths[-1] = 9
    (coverage,) = _exon_coverage(depths, 0, [transcript], 10)
    assert coverage["callable_fraction"] == 1.0
    assert coverage["below"] is True


def test_2930_coverage_ploidy_classifies_haploid_and_par_loci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core import gene_summary as gs
    from wgsextract_cli.core.sample_context import Fact

    def region_for(chrom: str, start: int, end: int, symbol: str) -> gs.GeneRegion:
        locus = panel.Locus(chrom=chrom, start=start, end=end, symbol=symbol)
        return gs.GeneRegion(locus=locus, names={chrom: chrom})

    bam = str(tmp_path / "sample.bam")
    monkeypatch.setattr(gs, "known", lambda _name, _path: None)

    # Non-PAR chrY (SRY) and chrM (MT-CO1) are haploid; autosomes and PAR1 are diploid.
    assert (
        gs._coverage_ploidy("hg38", region_for("chrY", 2786854, 2787682, "SRY"), bam)
        == "haploid"
    )
    assert (
        gs._coverage_ploidy("hg38", region_for("chrM", 5903, 7445, "MT-CO1"), bam)
        == "haploid"
    )
    assert (
        gs._coverage_ploidy(
            "hg38", region_for("chr17", 43044294, 43170327, "BRCA1"), bam
        )
        == "diploid"
    )
    assert (
        gs._coverage_ploidy("hg38", region_for("chrY", 624343, 659411, "SHOX"), bam)
        == "diploid"
    )
    assert (
        gs._coverage_ploidy("hg38", region_for("chrX", 624343, 659411, "SHOX"), bam)
        == "diploid"
    )

    # Non-PAR chrX (DMD) stays diploid when sex is unknown or Female, haploid when Male.
    dmd = region_for("chrX", 31119221, 33339388, "DMD")
    assert gs._coverage_ploidy("hg38", dmd, bam) == "diploid"
    monkeypatch.setattr(
        gs, "known", lambda _name, _path: Fact("sex", "Female", "detected")
    )
    assert gs._coverage_ploidy("hg38", dmd, bam) == "diploid"
    monkeypatch.setattr(
        gs, "known", lambda _name, _path: Fact("sex", "Male", "detected")
    )
    assert gs._coverage_ploidy("hg38", dmd, bam) == "haploid"
    # Even for Male samples, chrX PAR1 remains diploid.
    assert (
        gs._coverage_ploidy("hg38", region_for("chrX", 624343, 659411, "SHOX"), bam)
        == "diploid"
    )


@needs_htslib
def test_2930_lookup_gene_halves_default_depth_on_haploid_sry(
    tmp_path: Path,
) -> None:
    """Default confidence_min_depth (10x) halves to 5x on chrY SRY, while
    an explicit --min-depth override is honored verbatim."""
    sry_start, sry_end = 2786854, 2787682
    chr_y_len = 57227415
    refgene_row = "\t".join(
        [
            "0",
            "NM_003140",
            "chrY",
            "-",
            str(sry_start),
            str(sry_end),
            str(sry_start + 100),
            str(sry_end - 100),
            "1",
            f"{sry_start},",
            f"{sry_end},",
            "0",
            "SRY",
            "cmpl",
            "cmpl",
            "0,",
        ]
    )
    reflib = tmp_path / "reference"
    with serving(
        None, {"refGene.txt.gz": gzip.compress((refgene_row + "\n").encode())}
    ) as server:
        with pytest.MonkeyPatch.context() as mp:
            for build in gm.GENE_MAP_URLS:
                mp.setitem(gm.GENE_MAP_URLS, build, server.url_for("refGene.txt.gz"))
            assert download_gene_maps(str(reflib))

    # Build a BAM with uniform 6x depth across SRY (callable at 5x, below at 10x or 8x).
    sam_lines = [
        "@HD\tVN:1.6\tSO:unsorted",
        f"@SQ\tSN:chr1\tLN:{CHR1}",
        f"@SQ\tSN:chrY\tLN:{chr_y_len}",
    ]
    reads = 0
    for first in range(sry_start - 49, sry_end):
        if (first - sry_start) % 50 == 0:
            for _ in range(6):
                reads += 1
                sam_lines.append(
                    f"r{reads}\t0\tchrY\t{first + 1}\t60\t50M\t*\t0\t0\t"
                    f"{'A' * 50}\t{'I' * 50}"
                )
    bam = sam_to_bam(sam_lines, tmp_path / "sry.bam")
    cfg = _config(tmp_path, reflib)

    # Default threshold: 10x * 0.5 = 5x -> 6x exon is callable.
    res = _gene(cfg, "--gene", "SRY", "--input", bam)
    cov = res["details"]["coverage"]
    assert cov["ploidy"] == "haploid"
    assert cov["threshold"] == 5.0
    assert cov["gene"]["callable_fraction"] == 1.0
    assert cov["exons_below"] == 0

    # Human output shows "(haploid)".
    code, stdout, stderr = run_cli_in_process(
        ["lookup", "gene", "--config", str(cfg), "--gene", "SRY", "--input", bam]
    )
    assert code == 0, stderr
    assert ">= 5x (haploid)" in stdout

    # Explicit --min-depth 8 is NOT halved -> 6x exon is below.
    explicit = _gene(cfg, "--gene", "SRY", "--input", bam, "--min-depth", "8")
    cov_explicit = explicit["details"]["coverage"]
    assert cov_explicit["ploidy"] == "haploid"
    assert cov_explicit["threshold"] == 8.0
    assert cov_explicit["exons_below"] == 1


@needs_htslib
def test_2930_par_boundary_gene_uses_interval_specific_thresholds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """XG on hg38 crosses the X PAR1 boundary (2,781,479). In a Male sample,
    PAR bases require 10x while non-PAR bases require 5x; explicit overrides
    still apply uniformly."""
    from wgsextract_cli.core import gene_summary as gs
    from wgsextract_cli.core.gene_models import Transcript
    from wgsextract_cli.core.sample_context import Fact

    # XG spans chrX:2,752,039-2,816,500 (0-based); PAR1 ends at 2,781,479 (1-based).
    xg_start, xg_end = 2752039, 2816500
    chr_x_len = 156040895
    exons_spec = (
        (2752039, 2752139),  # 100 bp fully inside PAR1
        (2781429, 2781529),  # 100 bp straddling PAR1 boundary (50 PAR, 50 non-PAR)
        (2816400, 2816500),  # 100 bp fully outside PAR1 (non-PAR)
    )
    sam_lines = [
        "@HD\tVN:1.6\tSO:unsorted",
        f"@SQ\tSN:chr1\tLN:{CHR1}",
        f"@SQ\tSN:chrX\tLN:{chr_x_len}",
    ]
    reads = 0
    for ex_start, ex_end in exons_spec:
        for first in range(ex_start, ex_end, 50):
            for _ in range(6):
                reads += 1
                sam_lines.append(
                    f"r{reads}\t0\tchrX\t{first + 1}\t60\t50M\t*\t0\t0\t"
                    f"{'A' * 50}\t{'I' * 50}"
                )
    bam = sam_to_bam(sam_lines, tmp_path / "xg.bam")
    locus = panel.Locus(chrom="chrX", start=xg_start, end=xg_end, symbol="XG")
    region = gs.GeneRegion(
        locus=locus,
        names={"chrX": "chrX"},
        inputs={bam: {"chrX": "chrX"}},
    )
    tx = Transcript(
        accession="NM_001141919",
        symbol="XG",
        chrom="chrX",
        strand="+",
        start=xg_start,
        end=xg_end,
        cds=(xg_start, xg_end),
        exons=exons_spec,
    )
    monkeypatch.setattr(gs, "known", lambda _n, _p: Fact("sex", "Male", "detected"))

    cov = gs._coverage(
        gs.GeneQuery(symbol="XG", alignment=bam, min_depth=10.0),
        "hg38",
        region,
        None,
        [tx],
        gs.Notices(),
    )
    assert cov["status"] == "ok"
    assert cov["ploidy"] == "mixed"
    assert cov["threshold"] == 10.0
    assert cov["haploid_threshold"] == 5.0
    gene_stats = cov["gene"]
    assert isinstance(gene_stats, dict)
    # Only the 150 non-PAR covered bases (50 in exon 2 + 100 in exon 3) reach 5x;
    # the 150 PAR covered bases (100 in exon 1 + 50 in exon 2) are below 10x.
    assert gene_stats["callable_fraction"] == round(150 / (xg_end - xg_start), 4)

    exons = cov["exons"]
    assert isinstance(exons, list)
    assert exons[0]["callable_fraction"] == 0.0 and exons[0]["below"] is True
    assert exons[1]["callable_fraction"] == 0.5 and exons[1]["below"] is True
    assert exons[2]["callable_fraction"] == 1.0 and exons[2]["below"] is False
    assert cov["exons_below"] == 2

    # Explicit min_depth override (8x) applies uniformly across both PAR and non-PAR.
    cov_explicit = gs._coverage(
        gs.GeneQuery(
            symbol="XG", alignment=bam, min_depth=8.0, min_depth_explicit=True
        ),
        "hg38",
        region,
        None,
        [tx],
        gs.Notices(),
    )
    assert cov_explicit["ploidy"] == "mixed"
    assert cov_explicit["threshold"] == 8.0
    assert "haploid_threshold" not in cov_explicit
    assert cov_explicit["gene"]["callable_fraction"] == 0.0  # type: ignore[index]
    assert cov_explicit["exons_below"] == 3


def test_export_missing_vcf_contig_reports_unavailable(tmp_path):
    from wgsextract_cli.api import LookupGeneParams
    from wgsextract_cli.commands.lookup.gene import _export
    from wgsextract_cli.core.gene_summary import GeneSummary
    from wgsextract_cli.core.results import CommandResult, collecting

    params = LookupGeneParams(
        gene="BRCA1", vcf_input=tmp_path / "chr1.vcf", export="all"
    )
    result = CommandResult(command="lookup gene")
    with collecting(result):
        _export(params, GeneSummary(document={}, warnings=[], variants=None))
    assert not result.outputs
    assert "unavailable" in result.text.lower()
