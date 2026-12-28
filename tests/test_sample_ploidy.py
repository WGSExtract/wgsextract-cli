"""bcftools call applies a ploidy's M lines only to samples listed as male."""

import json
import random
import shutil
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib, sam_to_bam, vcf_calls, write_fasta
from tests.microarray_helpers import kit_text
from tests.test_microarray_vendor_formats import _templates
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import install_cached_build_parser
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli.api._specs.lineage import YPrivateParams
from wgsextract_cli.commands import lineage
from wgsextract_cli.commands._lineage.yprivate import run_y_private
from wgsextract_cli.commands.health import target_cnv
from wgsextract_cli.commands.health.common import Alignment
from wgsextract_cli.commands.qc import contamination
from wgsextract_cli.core import sample_ploidy
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.artifact_facts import header_samples
from wgsextract_cli.core.reference_evidence import ReferenceEvidence
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command

pytestmark = needs_htslib

_THIS_FILE = Path(__file__).resolve()
_SNP_BAM_CACHE_DIR: Path | None = None

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None


@pytest.fixture(scope="session", autouse=True)
def _init_snp_bam_cache(tmp_path_factory: pytest.TempPathFactory) -> None:
    global _SNP_BAM_CACHE_DIR
    _SNP_BAM_CACHE_DIR = shared_basetemp_cache(tmp_path_factory, "sample-ploidy")


@pytest.fixture(autouse=True)
def _fast_sample_ploidy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    install_tool_version_cache(monkeypatch)
    install_fast_htslib_queries(monkeypatch)
    install_cached_build_parser(monkeypatch)


def _vcf_calls(vcf: str | Path) -> list[tuple[str, ...]]:
    if _pysam is not None:
        rows: list[tuple[str, ...]] = []
        with _pysam.VariantFile(str(vcf)) as vf:
            assert len(vf.header.samples) == 1
            for rec in vf:
                alt = ",".join(rec.alts) if rec.alts else "."
                gts = tuple(
                    ("|" if sample.phased else "/").join(
                        "." if a is None else str(a) for a in sample.allele_indices
                    )
                    for sample in rec.samples.values()
                )
                rows.append((rec.chrom, str(rec.pos), rec.ref, alt, *gts))
        return rows
    return vcf_calls(vcf)


@pytest.mark.parametrize("second_sample", ["sample:A", "sample:B"])
def test_1925_sample_consumers_agree_on_the_same_bam_header(tmp_path, second_sample):
    rows = [
        "@HD\tVN:1.6\tSO:coordinate",
        "@SQ\tSN:chrY\tLN:1000",
        "@RG\tID:one\tPL:ILLUMINA\tDS:SM:decoy\tSM:sample:A",
        f"@RG\tID:two\tSM:{second_sample}\tPL:ILLUMINA",
        "@CO\tSM:decoy",
    ]
    bam = sam_to_bam(rows, tmp_path / "reads.bam")
    header = get_bam_header(bam)
    samples = sorted({"sample:A", second_sample})
    assert sample_ploidy.alignment_samples(bam) == samples
    assert header_samples(header, "bam") == samples
    aln = Alignment(
        bam, {"chrY": 1000}, "hg38", True, None, "reads", str(tmp_path), "1"
    )
    if len(samples) == 1:
        lineage._require_one_sample(header)
        contamination._require_one_sample(bam, None)
        assert target_cnv._check_reads(aln) == samples[0]
    else:
        for check in (
            lambda: lineage._require_one_sample(header),
            lambda: contamination._require_one_sample(bam, None),
            lambda: run_y_private(YPrivateParams(input=Path(bam), outdir=tmp_path)),
        ):
            with pytest.raises(WGSExtractError, match="sample:A, sample:B"):
                check()
        assert target_cnv._check_reads(aln) is None


def test_1925_terminal_crlf_sample_tag_is_not_a_second_sample():
    lineage._require_one_sample(
        "@RG\tID:one\tSM:sample:A\r\n@RG\tID:two\tSM:sample:A\tPL:ILLUMINA\r\n"
    )


def _build_snp_bam_dir(
    folder: Path,
    contigs: tuple[str, ...],
    *,
    sex: str | None = None,
    sample: str = "man",
) -> tuple[str, str]:
    folder.mkdir(parents=True, exist_ok=True)
    rng = random.Random(1)
    seq = "".join(rng.choice("ACGT") for _ in range(3000))
    alt = "A" if seq[999] != "A" else "C"
    ref = write_fasta(folder / "ref.fa", dict.fromkeys(contigs, seq))
    rows = ["@HD\tVN:1.6\tSO:coordinate"]
    rows += [f"@SQ\tSN:{contig}\tLN:3000" for contig in contigs]
    rows.append(f"@RG\tID:r\tSM:{sample}")
    for contig in contigs:
        for i in range(30):
            start = 900 + i * 3
            read = seq[start - 1 : start + 149]
            read = read[: 1000 - start] + alt + read[1001 - start :]
            rows.append(f"{contig}r{i}\t0\t{contig}\t{start}\t60\t150M\t*\t0\t0"
                        f"\t{read}\t{'I' * 150}\tRG:Z:r")  # fmt: skip
    bam = sam_to_bam(rows, folder / "man.bam")
    facts = ["--input", bam, "--platform", "illumina"]
    if sex is not None:
        facts += ["--sex", sex]
    run_wgsextract("library", "facts", "set", *facts)
    return str(ref), bam


def _cached_snp_bam(
    folder: Path, contigs: tuple[str, ...], *, sex: str | None = None
) -> tuple[str, str]:
    if _SNP_BAM_CACHE_DIR is None:
        return _build_snp_bam_dir(folder, contigs, sex=sex)
    key = json.dumps([list(contigs), sex], separators=(",", ":")).encode("utf-8")
    names = (
        "ref.fa",
        "ref.fa.fai",
        "man.bam",
        "man.bam.bai",
        "wgsextract.sample.toml",
    )

    def build(staging: Path) -> None:
        _build_snp_bam_dir(staging, contigs, sex=sex)

    cached = atomic_fixture_cache(
        _SNP_BAM_CACHE_DIR,
        b"snp-bam-v1:" + key,
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=names,
        build=build,
    )
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        shutil.copy2(cached / name, folder / name)
    return str(folder / "ref.fa"), str(folder / "man.bam")


def _snp_bam(folder: Path, *contigs: str) -> tuple[str, str]:
    """30 reads over a SNP at 1000 of each contig, from sample 'man', and
    nothing else: its idxstats read as a man's (chrY reads, no chrX) when one
    contig is chrY, else as unknown. The BAM's folder is a sample workspace,
    so a sex scan is recorded there."""
    return _cached_snp_bam(folder, contigs)


def _scanned_sex(bam: str) -> str | None:
    """The sex a scan of the reads recorded in the BAM's sample workspace."""
    fact = SampleWorkspace(Path(bam).parent).detected("sex", bam)
    return fact.value if fact else None


def _snp(ref: str, bam: str, out: Path, *options: str) -> list[tuple[str, ...]]:
    run_wgsextract("call", "small", "--input", bam, "--ref", ref,
                   "--outdir", str(out), "--threads", "1", *options)  # fmt: skip
    assert not list(out.glob("*.samples.txt"))
    return _vcf_calls(out / f"{Path(bam).stem}_snp.vcf.gz")


@pytest.mark.parametrize(("sex", "calls"), [(None, 1), ("Female", 0)])
@pytest.mark.parametrize("region", [None, "chrY"])
def test_snp_calls_chry_for_a_man_only(tmp_path, sex, calls, region):
    ref, bam = _cached_snp_bam(tmp_path / "sample", ("chrY",), sex=sex or "Male")
    region_args = ["--region", region] if region else []
    out = tmp_path / "out"
    assert len(_snp(ref, bam, out, "--ploidy", "GRCh38", *region_args)) == calls
    assert _scanned_sex(bam) == "Unknown"


@pytest.mark.parametrize(
    "region", ["chr1", "20:10-100", "chr20,chr22:1-100", "chrM", "MT:1-100"]
)
@pytest.mark.parametrize("preset", ["GRCh37", "GRCh38"])
def test_autosomal_regions_do_not_scan_the_whole_alignment(tmp_path, region, preset):
    _ref, bam = _snp_bam(tmp_path / "sample", "chrY")
    with sample_ploidy.sex_samples_args(
        bam, str(tmp_path), ["--ploidy", preset], region=region
    ) as args:
        assert args == []
    assert _scanned_sex(bam) is None


@pytest.mark.parametrize(
    "region",
    [None, "X", "chrY:1-100", "chr1,chrX", "{chr20:extra}:1-100", "chrUn_KI270442v1"],
)
def test_sex_chromosomes_and_unknown_region_syntax_keep_sex_detection(tmp_path, region):
    _ref, bam = _cached_snp_bam(tmp_path / "sample", ("chrY",), sex="Male")
    with sample_ploidy.sex_samples_args(
        bam, str(tmp_path), ["--ploidy", "GRCh38"], region=region
    ) as args:
        assert args[0] == "--samples-file"
        assert Path(args[1]).read_text(encoding="utf-8") == "man\tM\n"
    assert _scanned_sex(bam) == "Unknown"
    assert not list(tmp_path.glob("*.samples.txt"))


def _male_samples_file(tmp_path: Path, ploidy: str, region: str | None) -> bool:
    """Whether a man's chrY BAM is listed as male for this ploidy file."""
    _ref, bam = _cached_snp_bam(tmp_path / "sample", ("chrY",), sex="Male")
    path = tmp_path / "custom.ploidy"
    path.write_text(ploidy, encoding="utf-8")
    with sample_ploidy.sex_samples_args(
        bam, str(tmp_path), ["--ploidy-file", str(path)], region=region
    ) as args:
        return bool(args)


@pytest.mark.parametrize(
    "male_contig,needed", [("chrX", False), ("chr20", True), ("*", True)]
)
def test_custom_ploidy_rules_for_the_requested_contigs_are_respected(
    tmp_path, male_contig, needed
):
    ploidy = f"# CHROM FROM TO SEX PLOIDY\n{male_contig} 1 100 M 1\n* * * * 2\n"
    assert _male_samples_file(tmp_path / "region", ploidy, "chr20:1-100") is needed
    assert _male_samples_file(tmp_path / "whole", ploidy, None) is (male_contig == "*")


@pytest.mark.parametrize(
    "extra,needed",
    [
        ("", False),
        ("chr20 1 100 F 1\n", True),
        ("chr20 1 100 M 2\n", True),
        ("chr20 1 100 M 1\nchr20 1 100 F 1\n", True),
    ],
)
def test_paired_diploid_fallback_can_skip_only_unambiguous_regions(
    tmp_path, extra, needed
):
    ploidy = "chrX 1 100 M 1\n* * * M 2\n* * * F 2\n" + extra
    assert _male_samples_file(tmp_path / "region", ploidy, "chr20:1-100") is needed
    assert _male_samples_file(tmp_path / "chrx", ploidy, "chrX")


def test_real_autosomal_snp_call_stays_diploid_without_a_sex_scan(tmp_path):
    ref, bam = _snp_bam(tmp_path / "sample", "chr20")
    out = tmp_path / "out"
    calls = _snp(ref, bam, out, "--region", "chr20:900-1100", "--ploidy", "GRCh38")
    assert calls[0][-1] == "1/1"
    assert _scanned_sex(bam) is None


@pytest.mark.parametrize(
    "contig,region", [("20", "chr20:900-1100"), ("chr20", "20:900-1100")]
)
def test_microarray_normalizes_region_before_custom_sex_ploidy(
    tmp_path, contig, region
):
    ref, bam = _cached_snp_bam(tmp_path / "sample", (contig, "chrY"), sex="Male")
    _templates(tmp_path / "sample", "23andMe_V4.txt", "", "rs1000\t20\t1000\n")
    targets = tmp_path / "targets.tab"
    targets.write_text(f"{contig}\t1000\trs1000\tA\n", encoding="utf-8")
    target_gz = str(targets) + ".gz"
    if _pysam is not None:
        _pysam.tabix_compress(str(targets), target_gz, force=True)
        targets.unlink(missing_ok=True)
        _pysam.tabix_index(target_gz, seq_col=0, start_col=1, end_col=1, force=True)
    else:
        run_command(["bgzip", "-f", str(targets)])
        run_command(["tabix", "-s", "1", "-b", "2", "-e", "2", target_gz])
    ploidy = tmp_path / "custom.ploidy"
    ploidy.write_text(f"{contig} 1 3000 M 1\n* * * * 2\n", encoding="utf-8")
    out = tmp_path / "out"
    run_wgsextract("microarray", "make", "--input", bam, "--ref", ref,
                   "--ref-vcf-tab", target_gz, "--ploidy-file", str(ploidy),
                   "--region", region, "--formats", "23andme_v4",
                   "--threads", "1", "--outdir", str(out))  # fmt: skip
    assert _scanned_sex(bam) == "Unknown"
    assert _vcf_calls(out / "man_combined.vcf.gz")[0][-1] == "1"
    assert not list(out.glob("*.samples.txt"))
    export = kit_text(next(out.glob("*23andMe_V4.zip")))
    assert export == "rs1000\t20\t1000\tAA\n"


def test_samples_are_named_as_mpileup_names_them(tmp_path):
    _ref, bam = _snp_bam(tmp_path / "sample", "chrY")
    assert sample_ploidy.alignment_samples(bam) == ["man"]
    rows = ["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chrY\tLN:3000"]
    no_rg = sam_to_bam(rows, tmp_path / "plain.bam")
    assert sample_ploidy.alignment_samples(no_rg) == [no_rg]


@pytest.mark.parametrize("contig", ["NC_000023.11", "CM000686.2"])
def test_accession_named_sex_chromosomes_are_haploid_for_a_man(tmp_path, contig):
    ref, bam = _cached_snp_bam(tmp_path / "sample", (contig,), sex="Male")
    out = tmp_path / "out"
    calls = _snp(ref, bam, out, "--ploidy", "GRCh38")
    assert [call[-1] for call in calls] == ["1"]
    assert not list(out.glob("*.ploidy.txt"))


def test_accession_named_chry_is_not_called_for_a_woman(tmp_path):
    ref, bam = _cached_snp_bam(tmp_path / "sample", ("NC_000024.10",), sex="Female")
    assert _snp(ref, bam, tmp_path / "out", "--ploidy", "GRCh38") == []


def test_accession_rules_keep_the_tables_default_sex(tmp_path):
    """bcftools calls an unassigned sample as the last sex a table introduces."""
    ref, bam = _cached_snp_bam(tmp_path / "sample", ("NC_000024.10",), sex="Female")
    table = tmp_path / "custom.ploidy"
    table.write_text(
        "* * * M 2\nchrY 1 9999 F 0\n* * * F 2\n", encoding="utf-8", newline="\n"
    )
    assert _snp(ref, bam, tmp_path / "out", "--ploidy-file", str(table)) == []


@pytest.mark.parametrize("region", [None, "NC_000023.11:1-100"])
def test_accession_named_chrx_refuses_unknown_sex(tmp_path, region):
    _ref, bam = _snp_bam(tmp_path / "sample", "NC_000023.11")
    library = tmp_path / "ploidy_hg38.txt"
    library.write_text(
        "chrX 1 9999 M 1\n* * * M 2\n* * * F 2\n", encoding="utf-8", newline="\n"
    )
    with pytest.raises(WGSExtractError, match="refusing sex-dependent ploidy"):
        with sample_ploidy.sex_samples_args(
            bam, str(tmp_path), ["--ploidy-file", str(library)], region=region
        ):
            pass


@pytest.mark.parametrize("sample", ["sample", "sample one"])
def test_female_chry_exclusion_is_independent_of_table_order(tmp_path, sample):
    ref, bam = _build_snp_bam_dir(
        tmp_path / "sample", ("chrY",), sex="Female", sample=sample
    )
    table = tmp_path / "custom.ploidy"
    table.write_text("chrY 1 3000 F 0\nchrY 1 3000 M 1\n", encoding="utf-8")
    assert _snp(ref, bam, tmp_path / "out", "--ploidy-file", str(table)) == []


@pytest.mark.parametrize(
    "sample,default,expected",
    [("sample", 2, "1/1"), ("sample one", 2, "1/1"), ("sample", 1, "1")],
)
def test_male_uses_default_with_female_only_chry_rule(
    tmp_path, sample, default, expected
):
    ref, bam = _build_snp_bam_dir(
        tmp_path / "sample", ("chrY",), sex="Male", sample=sample
    )
    table = tmp_path / "custom.ploidy"
    table.write_text(f"chrY 1 3000 F 0\n* * * * {default}\n", encoding="utf-8")
    out = tmp_path / "out"
    calls = _snp(
        ref, bam, out, "--ploidy-file", str(table), "--reference-evidence", "gvcf"
    )
    assert [(row[0], row[1], row[-1]) for row in calls] == [("chrY", "1000", expected)]
    evidence = ReferenceEvidence(str(out / "man_snp.indel.g.vcf.gz"))
    assert evidence.provenance is not None
    assert evidence.provenance.sex == "M"
    assert not evidence.provenance.ploidy_zero


def test_female_only_chry_rule_requires_known_sex(tmp_path):
    _ref, bam = _snp_bam(tmp_path / "sample", "chrY")
    table = tmp_path / "custom.ploidy"
    table.write_text("chrY 1 100 F 0\n* * * * 2\n", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="refusing sex-dependent ploidy"):
        with sample_ploidy.sex_samples_args(
            bam, str(tmp_path), ["--ploidy-file", str(table)], region="chrY"
        ):
            pass


def test_only_the_male_assignment_is_recorded_as_male(tmp_path):
    for sex, male in (("Male", True), ("Female", False)):
        _ref, bam = _cached_snp_bam(tmp_path / sex, ("NC_000024.10",), sex=sex)
        with sample_ploidy.sex_samples_args(
            bam, str(tmp_path), ["--ploidy", "GRCh38"]
        ) as args:
            assert args[0] == "--ploidy-file"
            assert sample_ploidy.assigns_male(args) is male


def _kit_target(tmp_path: Path) -> str:
    _templates(tmp_path / "sample", "23andMe_V4.txt", "", "rs1000\t20\t1000\n")
    targets = tmp_path / "targets.tab"
    targets.write_text("chr20\t1000\trs1000\tA\n", encoding="utf-8")
    run_command(["bgzip", "-f", str(targets)])
    run_command(["tabix", "-s", "1", "-b", "2", "-e", "2", f"{targets}.gz"])
    return f"{targets}.gz"


def _make_kit(tmp_path: Path, contig: str) -> Path:
    ref, bam = _cached_snp_bam(tmp_path / "sample", (contig,), sex="Male")
    target = _kit_target(tmp_path)
    ploidy = tmp_path / "custom.ploidy"
    ploidy.write_text("* * * * 2\n", encoding="utf-8")
    out = tmp_path / "out"
    run_wgsextract("microarray", "make", "--input", bam, "--ref", ref,
                   "--ref-vcf-tab", target, "--ploidy-file", str(ploidy),
                   "--formats", "23andme_v4", "--threads", "1",
                   "--outdir", str(out))  # fmt: skip
    return out


def test_microarray_reads_an_accession_named_alignment(tmp_path):
    out = _make_kit(tmp_path, "NC_000020.10")
    export = kit_text(next(out.glob("*23andMe_V4.zip")))
    assert export == "rs1000\t20\t1000\tAA\n"


def test_microarray_converts_an_alignment_whose_accession_is_grch38(tmp_path):
    """The accession is the only sign of the build when chr1 is absent."""
    with pytest.raises(UsageError, match="GRCh38 input needs the .* liftOver chain"):
        _make_kit(tmp_path, "NC_000020.11")


def test_microarray_refuses_an_alignment_without_kit_chromosomes(tmp_path):
    with pytest.raises(WGSExtractError, match="None of the contigs in"):
        _make_kit(tmp_path, "NC_000020.99")
    assert not list((tmp_path / "out").glob("*23andMe_V4.zip"))
