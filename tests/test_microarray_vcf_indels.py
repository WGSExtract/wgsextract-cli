"""`microarray` on a VCF whose only record at some SNP markers is an indel, on
the tiny library of `test_microarray_simulation`."""

import json
import os
import shutil
from pathlib import Path

import pytest

from tests._vcf_cli_helpers import install_cached_build_parser
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib
from tests.old_bcftools import use_bcftools_124
from tests.test_microarray_simulation import (
    FEMALE_VCF,
    _genotypes,
    _library,
    _microarray,
    _rows,
    _vcf,
)
from tests.test_microarray_simulation import (
    _synthetic_templates_only as _synthetic_templates_only,
)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip_index, fast_tabix_tsv
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.core import process_registry, utils
from wgsextract_cli.core.file_lock import build_lock

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]


def _install_safe_terminate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never pass in-process handles (pid <= 0) into OS process-tree cleanup."""
    prev_terminate = process_registry.terminate_trees

    def _safe_terminate(processes) -> None:
        real = []
        for proc in processes:
            pid = getattr(proc, "pid", None)
            if isinstance(pid, int) and pid <= 0:
                proc.terminate()
            else:
                real.append(proc)
        if real:
            prev_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(utils, "terminate_trees", _safe_terminate)


@pytest.fixture(autouse=True)
def _fast_microarray_indels(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_safe_terminate(monkeypatch)
    install_cached_build_parser(monkeypatch)
    install_fast_htslib_queries(monkeypatch)


@pytest.fixture(scope="module")
def _shared_library_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, dict[str, str]]:
    cache_root = shared_basetemp_cache(tmp_path_factory, "microarray-vcf-indels-lib")
    entry = cache_root / "hg19"
    marker = entry / "seqs.json"
    ref_root = entry / "reference"
    if not marker.is_file():
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(cache_root / "hg19.lock")):
            if not marker.is_file():
                staging = cache_root / f"hg19.staging.{os.getpid()}"
                if staging.exists():
                    shutil.rmtree(staging)
                staged_ref = staging / "reference"
                _, seqs = _library(staged_ref)
                (staging / "seqs.json").write_text(json.dumps(seqs), encoding="utf-8")
                if entry.exists():
                    shutil.rmtree(entry)
                staging.replace(entry)
    return ref_root, json.loads(marker.read_text(encoding="utf-8"))


@pytest.fixture
def library(
    tmp_path: Path, _shared_library_template: tuple[Path, dict[str, str]]
) -> tuple[str, dict[str, str]]:
    ref_root, seqs = _shared_library_template
    dest = tmp_path / "reference"
    shutil.copytree(ref_root, dest, copy_function=shutil.copy2)
    return str(dest / "genomes" / "hg19.fa"), dict(seqs)


@pytest.mark.parametrize(("ins_gt", "del_gt"), [("0/1", "0/1"), ("0/0", "1/1")])
def test_issue_1249_indel_only_marker_is_a_no_call_not_assumed_reference(
    tmp_path, library, ins_gt, del_gt
):
    fasta, _ = library
    records = [
        FEMALE_VCF[0],
        "1 1000 . A AT 50 PASS . GT 0/0",  # Must not mask the separate SNP call.
        FEMALE_VCF[1],
        f"1 3000 . A AT 50 PASS . GT {ins_gt}",
        "1 4000 . A G 50 PASS . GT 0/.",
        f"1 4500 . AC A 50 PASS . GT {del_gt}",
        FEMALE_VCF[3],
    ]
    vcf = _vcf(tmp_path / "female.vcf", ("1", "X", "Y", "MT"), records)

    # Every gate off: the only mode that fills absent markers as reference.
    _microarray(
        vcf, fasta, tmp_path / "out", "--assume-hom-ref", "--min-dp", "0",
        "--min-gq", "0", "--no-exclude-filtered", "--call-reasons",
    )  # fmt: skip

    report = _rows(tmp_path / "out/female_CombinedKit_reasons.tsv")
    assert report["rsRef"][-2:] == ["--", "unsupported_allele"]
    assert report["rsNoReads"][-2:] == ["--", "unsupported_allele"]
    assert report["rsLowMapq"][-2:] == ["--", "missing_gt"]
    kit = _genotypes(tmp_path / "out" / "female_23andMe_V3.zip")
    assert (kit["rsRef"], kit["rsNoReads"]) == ("--", "--")
    assert (kit["rsHet"], kit["rsAlt"]) == ("AC", "CC")


def _targets(path: Path, rows: list[tuple[str, int, str]]) -> str:
    text = "#CHROM\tPOS\tID\n" + "".join(f"{c}\t{p}\t{r}\n" for c, p, r in rows)
    return fast_tabix_tsv(f"{path}.gz", text)


@pytest.mark.parametrize("region", [(), ("--region", "chr1:900-4600")])
def test_1903_vcf_n_alleles_and_ambiguous_reference_fill_are_no_calls(
    tmp_path, library, region
):
    fasta, _ = library
    vcf = _vcf(
        tmp_path / "ambiguous.vcf",
        ("1", "X", "Y", "MT"),
        [
            "1 1000 . N C 50 PASS . GT 0/0",
            "1 2000 . A N 50 PASS . GT 0/1",
            "1 4000 . A C 50 PASS . GT 1/1",
        ],
    )
    targets = fast_tabix_tsv(
        tmp_path / "targets.tab.gz",
        "#CHROM\tPOS\tID\tREF\n"
        "chr1\t1000\trsHet\tA\nchr1\t2000\trsAlt\tA\n"
        "chr1\t3000\trsRef\tN\nchr1\t4000\trsLowMapq\tA\n"
        "chr1\t4500\trsNoReads\tA\n",
    )

    _microarray(
        vcf, fasta, tmp_path / "out", "--ref-vcf-tab", targets,
        "--assume-hom-ref", "--min-dp", "0", "--min-gq", "0",
        "--no-exclude-filtered", "--call-reasons",
        *region,
    )  # fmt: skip

    report = _rows(tmp_path / "out/ambiguous_CombinedKit_reasons.tsv")
    assert report["rsHet"][-2:] == ["--", "missing_gt"]
    assert report["rsAlt"][-2:] == ["--", "missing_gt"]
    assert report["rsRef"][-2:] == ["--", "ambiguous_reference"]
    assert report["rsNoReads"][-2:] == ["AA", "assumed_hom_ref"]
    kit = _genotypes(tmp_path / "out/ambiguous_23andMe_V3.zip")
    assert (kit["rsHet"], kit["rsAlt"], kit["rsRef"], kit["rsLowMapq"]) == (
        "--",
        "--",
        "--",
        "CC",
    )


@pytest.mark.parametrize("filter_gate", ["--exclude-filtered", "--no-exclude-filtered"])
def test_issue_1249_indel_alone_does_not_make_chry_reference_filled(
    tmp_path, library, filter_gate
):
    fasta, _ = library
    # A female VCF's one chrY record: a mismapped indel at a marker.
    records = [*FEMALE_VCF[:3], "Y 1000 . A AT 50 PASS . GT 0/0"]
    vcf = _vcf(tmp_path / "female.vcf", ("1", "X", "Y", "MT"), records)
    targets = _targets(
        tmp_path / "targets.tab",
        [
            ("chr1", 1000, "rsHet"),
            ("chr1", 3000, "rsRef"),
            ("chrY", 1000, "rsY"),
            ("chrY", 2000, "rsY2"),
        ],
    )

    _microarray(
        vcf, fasta, tmp_path / "out", "--ref-vcf-tab", targets, "--assume-hom-ref",
        "--min-dp", "0", "--min-gq", "0", filter_gate, "--call-reasons",
    )  # fmt: skip

    report = _rows(tmp_path / "out/female_CombinedKit_reasons.tsv")
    assert report["rsRef"][-2:] == ["AA", "assumed_hom_ref"]
    assert report["rsY2"][-2:] == ["--", "absent_contig"]
    assert report["rsY"][-2:] == ["--", "unsupported_allele"]


@pytest.mark.parametrize(
    "gates",
    [
        ("--call-reasons",),
        ("--min-dp", "0", "--min-gq", "0", "--no-exclude-filtered"),
    ],
    ids=["default-gates", "no-gates"],
)
def test_issue_1249_haploid_indel_is_not_read_as_a_heterozygous_snp(
    tmp_path, library, gates
):
    fasta, _ = library
    # Haploid GTs have no separator: bcftools prints these as "AT" and "AC".
    records = [
        "1 1000 . A C 50 PASS . GT 0/1",
        "Y 1000 . A AT 50 PASS . GT 1",
        "MT 1000 . AC A 50 PASS . GT 0",
    ]
    vcf = _vcf(tmp_path / "male.vcf", ("1", "X", "Y", "MT"), records)

    _microarray(vcf, fasta, tmp_path / "out", *gates)

    kit = _rows(tmp_path / "out/male_CombinedKit.txt")
    assert (kit["rsY"][-1], kit["rsMT"][-1]) == ("--", "--")
    assert kit["rsHet"][-1] == "AC"
    if "--call-reasons" in gates:
        report = _rows(tmp_path / "out/male_CombinedKit_reasons.tsv")
        assert report["rsY"][-1] == report["rsMT"][-1] == "unsupported_allele"


@pytest.mark.parametrize(
    "gates",
    [
        ("--call-reasons",),
        ("--assume-hom-ref", "--min-dp", "0", "--min-gq", "0", "--no-exclude-filtered"),
    ],
    ids=["default-gates", "no-gates"],
)
def test_issue_1249_uncalled_indel_alt_keeps_the_snp_call(tmp_path, library, gates):
    fasta, _ = library
    # GATK/DeepVariant multiallelics: the sample calls only the SNP allele.
    records = [
        "1 1000 . A C,AC 50 PASS . GT 0/1",
        "1 2000 . A C,AT 50 PASS . GT 1/1",
    ]
    vcf = _vcf(tmp_path / "male.vcf", ("1", "X", "Y", "MT"), records)

    _microarray(vcf, fasta, tmp_path / "out", *gates)

    kit = _rows(tmp_path / "out/male_CombinedKit.txt")
    assert (kit["rsHet"][-1], kit["rsAlt"][-1]) == ("AC", "CC")
    if "--assume-hom-ref" in gates:
        # They are SNP calls, so chr1's absent markers are filled as usual.
        assert kit["rsRef"][-1] == "AA"


@pytest.mark.parametrize(
    "layout", ["joint-vcf", "gvcf", "repair-vcf", "repair-region", "repair-gvcf"]
)
def test_issue_1249_sample_exports_keep_indel_sites_distinct_from_reference(
    tmp_path, library, layout
):
    fasta, _ = library
    source = tmp_path / "sample.vcf"
    gvcf = layout.endswith("gvcf")
    repair = layout.startswith("repair")
    joint = layout != "gvcf"
    extra_alt = ",<NON_REF>" if gvcf else ""
    other_column = "\tOther" if joint else ""
    other_gt = "\t0/1" if joint else ""
    block = "1\t2000\t.\tA\t<NON_REF>\t50\tPASS\tEND=2100\tGT\t0/0"
    source.write_text(
        "##fileformat=VCFv4.2\n"
        + ("##contig=<ID=1,length=5000>\n" if not repair else "")
        + '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        + (
            '##ALT=<ID=NON_REF,Description="Any other allele">\n'
            '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">\n'
            if gvcf
            else ""
        )
        + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS{other_column}\n"
        + f"1\t1000\t.\tA\tT,AT{extra_alt}\t50\tPASS\t.\tGT\t0/1{other_gt}\n"
        + (block + ("\t0/0" if joint else "") + "\n" if gvcf else "")
        + f"1\t3000\t.\tA\tAT{extra_alt}\t50\tPASS\t.\tGT\t0/0{other_gt}\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    input_vcf = str(source) if repair else fast_bgzip_index(source)
    options = ("--sample", "S") if joint else ()
    if layout == "repair-region":
        options += ("--region", "chr1:900-3100")

    _microarray(
        input_vcf, fasta, out, "--assume-hom-ref", "--min-dp", "0", "--min-gq", "0",
        "--no-exclude-filtered", "--call-reasons", "--strand-ambiguous", "no-call",
        *options,
    )  # fmt: skip

    stem = "sample_S" if joint else "sample"
    report = _rows(out / f"{stem}_CombinedKit_reasons.tsv")
    assert report["rsRef"][-2:] == ["--", "unsupported_allele"]
    assert report["rsHet"][-2:] == ["--", "strand_ambiguous"]
    if gvcf:
        assert report["rsAlt"][-2:] == ["AA", "called"]


def test_3049_gvcf_kits_are_the_same_without_bcftools_sort_threads(
    tmp_path, library, monkeypatch
):
    fasta, _ = library
    vcf = _vcf(
        tmp_path / "block.g.vcf", ("1",),
        ["1 900 . A <NON_REF> . PASS END=3500 GT:DP 0/0:30"],
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
        '##ALT=<ID=NON_REF,Description="Any other allele">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n',
        evidence=False,
    )  # fmt: skip

    def kit(name: str) -> dict[str, list[str]]:
        status: object = 0
        try:
            # Eight threads leave some for the sort beside the target filter.
            _microarray(vcf, fasta, tmp_path / name, "--call-reasons", "--threads", "8")
        except (SystemExit, utils.WGSExtractError) as error:
            status = str(error)
        assert not status, f"microarray stopped: {status}"
        return _rows(tmp_path / name / "block.g_CombinedKit_reasons.tsv")

    current = kit("current")
    use_bcftools_124(monkeypatch, tmp_path / "bcftools-1.24")
    assert kit("old") == current
