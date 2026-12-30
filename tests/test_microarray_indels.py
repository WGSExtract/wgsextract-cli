import csv
import gzip
import os
import shutil
import zipfile
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from tests.microarray_helpers import microarray_params
from tests.session_probe_cache import install_session_probe_cache
from tests.test_vcf_basic import sample
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip_index_text
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.core import process_registry, utils
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.microarray.indel_probes import (
    IndelProbe,
    IndelSite,
    match_indel_reference,
    read_indel_manifest,
)
from wgsextract_cli.core.microarray.indels import (
    _calls_from_vcf,
    _normalize_sites,
    call_manifest_indels,
)
from wgsextract_cli.core.utils import WGSExtractError, run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

LEFT = "AGCTTGAGTACGATCGCTAGTCAGTACGTC"
RIGHT = "CTGATCGTACGTAGCTAGTCGATCGTAGCT"
CONTEXT = LEFT + "[GT/-]" + RIGHT


@pytest.fixture(autouse=True)
def _fast_indel_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    del reuse_tool_versions
    real_terminate = process_registry.terminate_trees

    def _safe_terminate_trees(processes: Sequence[Any]) -> None:
        real = [proc for proc in processes if getattr(proc, "pid", 0) > 0]
        if real:
            real_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate_trees)
    monkeypatch.setattr(utils, "terminate_trees", _safe_terminate_trees)
    install_fast_htslib_queries(monkeypatch)
    install_session_probe_cache(monkeypatch, tmp_path_factory)


def _manifest(path, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["[Header]"])
        writer.writerow(["Name", "SNP", "GenomeBuild", "Chr", "MapInfo", "SourceSeq"])
        writer.writerows(rows)
        writer.writerow(["[Controls]"])
    return str(path)


@pytest.mark.parametrize("suffix", [".csv", ".csv.gz", ".zip"])
def test_read_real_manifest_schema_and_supported_compression(tmp_path, suffix):
    path = tmp_path / "manifest.csv"
    _manifest(path, [["rsProbe", "[I/D]", "37", "1", "700", CONTEXT]])
    selected = tmp_path / ("input" + suffix)
    if suffix == ".zip":
        with zipfile.ZipFile(selected, "w") as archive:
            archive.write(path, "manifest.csv")
    elif suffix == ".csv.gz":
        with gzip.open(selected, "wb") as stream:
            stream.write(path.read_bytes())
    else:
        selected.write_bytes(path.read_bytes())
    assert read_indel_manifest(str(selected)) == {
        ("rsProbe", "1", 700): IndelProbe("rsProbe", "1", 700, CONTEXT)
    }


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "alternate_context",
    [
        LEFT + "[A/-]" + RIGHT,
        LEFT + "[AC/GTT]" + RIGHT,
        LEFT + "[I/D]" + RIGHT,
        "N" + LEFT[1:] + "[GT/-]" + RIGHT,
    ],
)
def test_conflicting_probe_revisions_are_quarantined_regardless_of_order(
    tmp_path, reverse, alternate_context
):
    rows = [
        ["rsProbe", "[I/D]", "37", "1", "700", CONTEXT],
        ["rsProbe", "[I/D]", "37", "1", "700", alternate_context],
        ["rsOther", "[D/I]", "37", "1", "800", CONTEXT],
    ]
    path = _manifest(tmp_path / "manifest.csv", rows[::-1] if reverse else rows)
    assert set(read_indel_manifest(path)) == {("rsOther", "1", 800)}


def test_unknown_reference_build_and_sequence_free_probes_are_rejected(tmp_path):
    path = _manifest(
        tmp_path / "manifest.csv",
        [["rsProbe", "[I/D]", "38", "1", "700", CONTEXT]],
    )
    with pytest.raises(WGSExtractError, match="GRCh37"):
        read_indel_manifest(path)
    _manifest(
        Path(path), [["rsProbe", "[I/D]", "37", "1", "700", LEFT + "[I/D]" + RIGHT]]
    )
    with pytest.raises(WGSExtractError, match="sequence-defined"):
        read_indel_manifest(path)


@pytest.mark.parametrize(
    "reference_allele,expected_ref,expected_alt,code",
    [
        ("GT", "CGT", "C", "I"),
        ("", "C", "CGT", "D"),
    ],
)
def test_reference_sequence_defines_insertion_versus_deletion(
    reference_allele, expected_ref, expected_alt, code
):
    left = LEFT[:-1] + "C"
    probe = IndelProbe("rsProbe", "1", 700, left + "[GT/-]" + RIGHT)
    site = match_indel_reference(probe, "chr1", 671, left + reference_allele + RIGHT)
    assert site is not None
    assert (site.position, site.ref, site.alt, site.ref_code) == (
        700,
        expected_ref,
        expected_alt,
        code,
    )


def test_complete_reverse_complement_flanks_are_required_not_strand_guessing():
    probe = IndelProbe("rsProbe", "1", 700, CONTEXT)
    sequence = (LEFT + "GT" + RIGHT).translate(str.maketrans("ACGT", "TGCA"))[::-1]
    site = match_indel_reference(probe, "chr1", 100, sequence)
    assert site is not None and site.ref_code == "I"
    assert match_indel_reference(probe, "chr1", 100, "A" * len(sequence)) is None
    assert match_indel_reference(probe, "chr1", 100, sequence + sequence) is None


@pytest.fixture(scope="module")
def alignment(tmp_path_factory):
    return sample.__wrapped__(tmp_path_factory)


@pytest.fixture
def probe_inputs(tmp_path, alignment):
    ref = Path(alignment["ref"])
    sequence = "".join(ref.read_text(encoding="utf-8").splitlines()[1:])
    context = sequence[640:700] + "[GT/-]" + sequence[702:762]
    manifest = _manifest(
        tmp_path / "manifest.csv",
        [["rsProbe", "[I/D]", "37", "1", "700", context]],
    )
    root = tmp_path / "raw_file_templates"
    (root / "body").mkdir(parents=True)
    (root / "body/23andMe_V4.txt").write_text("rsProbe\t1\t700\n", encoding="utf-8")
    return manifest, SimpleNamespace(
        fasta=str(ref),
        build="hg19",
        confirmed_build="hg19",
        root=None,
        ref_vcf_tab=None,
        ploidy_file=None,
        liftover_chain=None,
    )


def _cached_filtered_bam(
    tmp_path_factory: pytest.TempPathFactory,
    alignment_bam: str,
    kind: str,
    dst: Path,
) -> str:
    if kind == "het":
        shutil.copy2(alignment_bam, dst)
        shutil.copy2(f"{alignment_bam}.bai", f"{dst}.bai")
        return str(dst)
    cache_dir = shared_basetemp_cache(tmp_path_factory, "microarray-indels-r41")
    seed = cache_dir / f"bam-{kind}"
    complete = seed / "complete"
    if not complete.is_file():
        cache_dir.mkdir(parents=True, exist_ok=True)
        with build_lock(str(seed) + ".lock"):
            if not complete.is_file():
                staging = cache_dir / f"bam-{kind}.{os.getpid()}.staging"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                try:
                    source = run_command(
                        ["samtools", "view", "-h", alignment_bam], capture_output=True
                    ).stdout.splitlines()
                    lines = [
                        line
                        for line in source
                        if line.startswith("@")
                        or ("D" in line.split("\t")[5]) == (kind == "homalt")
                    ]
                    sam_to_bam(lines, staging / "sample.bam")
                    (staging / "complete").touch()
                    if seed.exists():
                        shutil.rmtree(seed)
                    staging.rename(seed)
                except BaseException:
                    shutil.rmtree(staging, ignore_errors=True)
                    raise
    shutil.copy2(seed / "sample.bam", dst)
    shutil.copy2(seed / "sample.bam.bai", f"{dst}.bai")
    return str(dst)


@needs_tools("bcftools", "samtools", "bgzip", "tabix")
@pytest.mark.parametrize(
    "kind,policy,expected",
    [
        ("homref", {}, "II"),
        ("het", {}, "DI"),
        ("homalt", {}, "DD"),
        ("het", {"min_dp": 30}, "--"),
    ],
)
def test_force_genotype_known_indel_alleles_with_real_native_caller(
    tmp_path, tmp_path_factory, alignment, probe_inputs, kind, policy, expected
):
    manifest, lib = probe_inputs
    bam = _cached_filtered_bam(
        tmp_path_factory, alignment["bam"], kind, tmp_path / "sample.bam"
    )
    args = microarray_params(input=bam, region="chr1:650-780", **policy)
    calls = call_manifest_indels(
        {"23andMe_V4": manifest},
        [str(tmp_path)],
        params=args,
        lib=lib,
        outdir=str(tmp_path),
        ploidy_args=["--ploidy", "2"],
        threads="1",
    )
    assert calls == {"23andMe_V4": {("rsProbe", "1", "700"): expected}}
    assert list(tmp_path.glob("Indels_*/normalized-probe-sites.vcf"))


@needs_tools("bcftools", "samtools", "bgzip", "tabix")
@pytest.mark.parametrize(
    ("input_kind", "chrom", "region", "genotype", "expected"),
    [
        ("indexed_vcf", "1", "chr1:650-780", "0/1", "DI"),
        ("indexed_vcf", "1", "chr1:1-100", "0/1", "--"),
        ("indexed_vcf", "chr2", "chr1:650-780", "0/1", "--"),
        ("indexed_vcf", "1", "chr1:650-780", "1", "DD"),
        ("plain_vcf", "1", "chr1:650-780", "0/1", "DI"),
        ("unindexed_bcf", "1", "chr1:650-780", "0/1", "DI"),
    ],
)
def test_vcf_aliases_and_region_limits_never_call_absent_contigs(
    tmp_path, probe_inputs, chrom, region, genotype, expected, input_kind
):
    manifest, lib = probe_inputs
    vcf_text = (
        f"##fileformat=VCFv4.2\n##contig=<ID={chrom},length=1000>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tsample\n"
        f"{chrom}\t700\t.\tCGT\tC\t.\tPASS\t.\tGT:DP:GQ\t{genotype}:30:60\n"
    )
    if input_kind == "indexed_vcf":
        prepared = fast_bgzip_index_text(tmp_path / "input.vcf.gz", vcf_text)
    elif input_kind == "unindexed_bcf":
        source = tmp_path / "input.vcf"
        source.write_text(vcf_text, encoding="utf-8")
        prepared = str(source.with_suffix(".bcf"))
        run_command(["bcftools", "view", "-Ob", "-o", prepared, str(source)])
    else:
        source = tmp_path / "input.vcf"
        source.write_text(vcf_text, encoding="utf-8")
        prepared = str(source)
    calls = call_manifest_indels(
        {"23andMe_V4": manifest},
        [str(tmp_path)],
        params=microarray_params(input=prepared, region=region),
        lib=lib,
        outdir=str(tmp_path),
        ploidy_args=["--ploidy", "2"],
        threads="1",
    )
    assert calls == {"23andMe_V4": {("rsProbe", "1", "700"): expected}}


@needs_tools("bcftools", "samtools")
def test_1630_soft_masked_left_alignment_collapses_equivalent_probes(
    tmp_path,
):
    fasta = write_fasta(tmp_path / "ref.fa", {"chr1": "CGTc" + "a" * 20 + "TGCA"})
    sites = {
        "P0": IndelSite("chr1", 15, "AA", "A", "I"),
        "P1": IndelSite("chr1", 16, "AA", "A", "I"),
    }
    normalized = _normalize_sites(sites, str(fasta), str(tmp_path))
    assert set(normalized.values()) == {IndelSite("chr1", 4, "CA", "C", "I")}
    sites["P2"] = IndelSite("chr1", 15, "AAA", "A", "I")
    assert _normalize_sites(sites, str(fasta), str(tmp_path)) == {}


@needs_tools("bcftools", "samtools", "bgzip", "tabix")
def test_sequence_free_known_indel_ids_are_explicitly_missing(
    tmp_path, alignment, probe_inputs
):
    manifest, lib = probe_inputs
    valid = read_indel_manifest(manifest)[("rsProbe", "1", 700)]
    _manifest(
        Path(manifest),
        [
            ["rsProbe", "[I/D]", "37", "1", "700", valid.context],
            ["rsUnknown", "[I/D]", "37", "1", "701", LEFT + "[I/D]" + RIGHT],
        ],
    )
    with (tmp_path / "raw_file_templates/body/23andMe_V4.txt").open(
        "a", encoding="utf-8"
    ) as stream:
        stream.write("rsUnknown\t1\t701\n")
    calls = call_manifest_indels(
        {"23andMe_V4": manifest},
        [str(tmp_path)],
        params=microarray_params(input=alignment["bam"], region="chr1:650-780"),
        lib=lib,
        outdir=str(tmp_path),
        ploidy_args=["--ploidy", "2"],
        threads="1",
    )
    assert calls["23andMe_V4"] == {
        ("rsProbe", "1", "700"): "DI",
        ("rsUnknown", "1", "701"): "--",
    }


@needs_tools("bcftools")
@pytest.mark.parametrize(
    ("records", "policy", "expected"),
    [
        (["CGT\tC\tPASS\t0/0:12:99"], {}, "II"),
        (["CGT\tC\tPASS\t0/1:12:99"], {}, "DI"),
        (["CGT\tC\tPASS\t1/1:12:99"], {}, "DD"),
        (["CGT\tC\tPASS\t0/1:2:99"], {"min_dp": 10}, "--"),
        (["CGT\tC\tPASS\t0/1:12:5"], {"min_gq": 20}, "--"),
        (["CGT\tC\tLowQual\t0/1:12:99"], {"exclude_filtered": True}, "--"),
        (["CGT\tC\tPASS\t0/1:0:99"], {}, "--"),
        (["CGT\t<DEL>\tPASS\t0/0:12:99"], {}, "--"),
        (["CGT\tC\tPASS\t./.:12:99", "CGT\tC\tPASS\t0/1:12:99"], {}, "--"),
        (["CGT\tC\tPASS\t0/0:12:99", "CGT\tC\tPASS\t1/1:12:99"], {}, "--"),
    ],
)
def test_vcf_quality_unsupported_alleles_and_conflicts_cannot_restore_calls(
    tmp_path, records, policy, expected
):
    source = tmp_path / "input.vcf"
    header = (
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
        '##FILTER=<ID=LowQual,Description="Low quality">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tsample\n"
    )
    rows = []
    for record in records:
        ref, alt, filtered, call = record.split("\t")
        rows.append(f"chr1\t700\t.\t{ref}\t{alt}\t.\t{filtered}\t.\tGT:DP:GQ\t{call}\n")
    source.write_text(header + "".join(rows), encoding="utf-8")
    result = _calls_from_vcf(
        str(source),
        {"P0": IndelSite("chr1", 700, "CGT", "C", "I")},
        microarray_params(**policy),
        str(tmp_path),
    )
    assert result == {"P0": expected}


@needs_tools("bcftools")
@pytest.mark.parametrize("retired_source", [False, True])
def test_identity_rejection_of_probe_or_source_cannot_be_restored(
    tmp_path, monkeypatch, retired_source
):
    from wgsextract_cli.core.microarray import identity

    monkeypatch.setattr(
        identity,
        "load_rsid_map",
        lambda: {"rs20": identity.RsidIdentity(None, "withdrawn")},
    )
    source = tmp_path / "input.vcf"
    identifier = "rs20" if retired_source else "."
    source.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tsample\n"
        f"chr1\t700\t{identifier}\tCGT\tC\t.\tPASS\t.\tGT\t0/1\n"
        "chr1\t700\t.\tCGT\tC\t.\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    calls = _calls_from_vcf(
        str(source),
        {"P0": IndelSite("chr1", 700, "CGT", "C", "I")},
        microarray_params(resolve_rsids=True),
        str(tmp_path),
        {"P0": "rs1" if retired_source else "rs20"},
    )
    assert calls == {"P0": "--"}


@needs_tools("bcftools", "samtools", "bgzip", "tabix")
@pytest.mark.parametrize(("gt", "code"), [("0", "I"), ("1", "D")])
@pytest.mark.parametrize(
    ("chrom", "build", "ancestry_chrom"),
    [
        ("Y", "hg19", "24"),
        ("MT", "hg38", "26"),
    ],
)
def test_haploid_indels_follow_each_verified_vendor_ploidy_style(
    tmp_path, alignment, monkeypatch, gt, code, chrom, build, ancestry_chrom
):
    if chrom == "MT":
        from wgsextract_cli.core.microarray import indels as microarray_indels

        monkeypatch.setattr(
            microarray_indels,
            "aadr_lifter",
            lambda *_a: pytest.fail("MT must not require a chain"),
        )
    sequence = "".join(
        Path(alignment["ref"]).read_text(encoding="utf-8").splitlines()[1:]
    )
    reference_chrom = "chrM" if chrom == "MT" else "chrY"
    ref = write_fasta(tmp_path / "ref.fa", {reference_chrom: sequence})
    manifest = _manifest(
        tmp_path / "manifest.csv",
        [
            [
                "rsProbe",
                "[I/D]",
                "37",
                chrom,
                "700",
                sequence[640:700] + "[GT/-]" + sequence[702:762],
            ]
        ],
    )
    bodies = tmp_path / "raw_file_templates/body"
    bodies.mkdir(parents=True)
    (bodies / "23andMe_V4.txt").write_text(f"rsProbe\t{chrom}\t700\n", encoding="utf-8")
    (bodies / "Ancestry_V2cd.txt").write_text(
        f"rsProbe\t{ancestry_chrom}\t700\n", encoding="utf-8"
    )
    (bodies / "MyHeritage_V3.csv").write_text(
        f'"rsProbe","{chrom}","700",\n', encoding="utf-8"
    )
    vcf_gz = fast_bgzip_index_text(
        tmp_path / "input.vcf.gz",
        f"##fileformat=VCFv4.2\n##contig=<ID={reference_chrom},length=1000>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tsample\n"
        f"{reference_chrom}\t700\t.\tCGT\tC\t.\tPASS\t.\tGT:DP:GQ\t{gt}:30:60\n",
    )
    calls = call_manifest_indels(
        dict.fromkeys(("23andMe_V4", "Ancestry_V2cd", "MyHeritage_V3"), manifest),
        [str(tmp_path)],
        params=microarray_params(input=vcf_gz, region=reference_chrom),
        lib=SimpleNamespace(fasta=str(ref), build=build, root=None),
        outdir=str(tmp_path),
        ploidy_args=["--ploidy", "GRCh37"],
        threads="1",
    )
    assert calls == {
        "23andMe_V4": {("rsProbe", chrom, "700"): code},
        "Ancestry_V2cd": {("rsProbe", ancestry_chrom, "700"): code * 2},
        "MyHeritage_V3": {("rsProbe", chrom, "700"): code * 2},
    }


@needs_tools("bcftools", "samtools", "bgzip", "tabix")
@pytest.mark.parametrize(
    ("record_specs", "policy", "expected"),
    [
        ([(700, "CGT", ".", ".", "GT:DP:GQ", "0/0:30:60")], {}, "II"),
        ([(700, "CGT", "<NON_REF>", ".", "GT:DP:GQ", "0/0:30:60")], {}, "II"),
        ([(700, "CGT", "<*>", ".", "GT:DP:GQ", "0/0:30:60")], {}, "II"),
        (
            [(700, "C", ".", ".", "GT:DP:GQ", "0/0:30:60")],
            {},
            "--",
        ),
        (
            [
                (
                    690,
                    "{b690}",
                    "<NON_REF>",
                    "END=750",
                    "GT:DP:MIN_DP:GQ",
                    "0/0:30:30:60",
                )
            ],
            {"min_dp": 10},
            "II",
        ),
        (
            [(690, "{b690}", "<NON_REF>", "END=750", "GT:MIN_DP:GQ", "0/0:30:60")],
            {"min_dp": 10},
            "II",
        ),
        (
            [(690, "{b690}", "<NON_REF>", "END=750;MIN_DP=30", "GT:GQ", "0/0:60")],
            {"min_dp": 10},
            "II",
        ),
        (
            [(690, "{b690}", "<NON_REF>", "END=750", "GT:DP:GQ", "0/0:30:60")],
            {"min_dp": 10},
            "--",
        ),
        (
            [(690, "{b690}", "<NON_REF>", "END=750", "GT:DP:MIN_DP:GQ", "0/0:30:0:60")],
            {"min_dp": 10},
            "--",
        ),
        (
            [
                (
                    690,
                    "{b690}",
                    "<NON_REF>",
                    "END=750;MIN_DP=5",
                    "GT:DP:MIN_DP:GQ",
                    "0/0:30:30:60",
                )
            ],
            {"min_dp": 10},
            "--",
        ),
        (
            [(700, "C", "<NON_REF>", "END=701", "GT:DP:MIN_DP:GQ", "0/0:30:30:60")],
            {},
            "--",
        ),
        ([(700, "CGT", "<NON_REF>", ".", "GT:DP:GQ", "0/1:30:60")], {}, "--"),
        (
            [(700, "CGT", "<NON_REF>", ".", "GT:DP:GQ", "0/0:5:60")],
            {"min_dp": 20},
            "--",
        ),
        (
            [
                (700, "CGT", ".", ".", "GT:DP:GQ", "0/0:30:60"),
                (701, "G", "T", ".", "GT:DP:GQ", "0/1:30:60"),
            ],
            {},
            "--",
        ),
        (
            [
                (
                    690,
                    "{b690}",
                    "<NON_REF>",
                    "END=750",
                    "GT:DP:MIN_DP:GQ",
                    "0/0:30:30:60",
                ),
                (700, "CGT", "C", ".", "GT:DP:GQ", "0/1:30:60"),
            ],
            {},
            "DI",
        ),
        (
            [
                (
                    690,
                    "{b690}",
                    "<NON_REF>",
                    "END=750",
                    "GT:DP:MIN_DP:GQ",
                    "0/0:30:30:60",
                ),
                (700, "CGT", "C", ".", "GT:DP:GQ", "0/1:2:60"),
            ],
            {"min_dp": 10},
            "--",
        ),
        (
            [
                (
                    690,
                    "{b690}",
                    "<NON_REF>",
                    "END=750",
                    "GT:DP:MIN_DP:GQ",
                    "0/0:30:30:60",
                ),
                (701, "G", "T", ".", "GT:DP:GQ", "./.:30:60"),
            ],
            {},
            "--",
        ),
        (
            [
                (700, "CGT", "C", ".", "GT:DP:GQ", "1/1:30:60"),
                (701, "G", "T,*", ".", "GT:DP:GQ", "2/2:30:60"),
            ],
            {},
            "DD",
        ),
        (
            [
                (700, "CGT", "C", ".", "GT:DP:GQ", "0/1:30:60"),
                (701, "G", "T,*", ".", "GT:DP:GQ", "0/2:30:60"),
            ],
            {},
            "DI",
        ),
        (
            [
                (700, "CGT", "C", ".", "GT:DP:GQ", "1/1:30:60"),
                (701, "G", "T,*", ".", "GT:DP:GQ", "1/2:30:60"),
            ],
            {},
            "--",
        ),
        (
            [
                (700, "CGT", "C", ".", "GT:DP:GQ", "0/1:30:60"),
                (701, "G", "T,*", ".", "GT:DP:GQ", "2/2:30:60"),
            ],
            {},
            "--",
        ),
        (
            [
                (
                    690,
                    "{b690}",
                    "<NON_REF>",
                    "END=750",
                    "GT:DP:MIN_DP:GQ",
                    "0/0:30:30:60",
                ),
                (701, "G", "T,*", ".", "GT:DP:GQ", "2/2:30:60"),
            ],
            {},
            "--",
        ),
        (
            [
                (700, "CGT", "C", ".", "GT:DP:GQ", "1/1:30:60"),
                (700, "C", "A,*", ".", "GT:DP:GQ", "2/2:30:60"),
            ],
            {},
            "--",
        ),
    ],
    ids=[
        "dot-alt-homref",
        "nonref-alt-homref",
        "star-alt-homref",
        "anchor-only-homref-rejected",
        "gvcf-block-covering-indel",
        "gvcf-block-format-min-dp-without-dp",
        "gvcf-block-info-min-dp-without-dp",
        "gvcf-block-dp-only-rejected",
        "gvcf-block-zero-min-dp-rejected",
        "gvcf-block-info-min-dp-floor-rejected",
        "gvcf-block-truncated-inside-del",
        "carried-nonref-rejected",
        "low-dp-homref-rejected",
        "overlapping-snp-rejects-homref",
        "exact-indel-wins-over-overlapping-block",
        "failing-indel-not-rescued-by-block",
        "overlapping-nocall-blocks-gvcf-fallback",
        "explained-homozygous-spanning-star-keeps-dd",
        "explained-heterozygous-spanning-star-keeps-di",
        "competing-allele-with-spanning-star-rejected",
        "incompatible-spanning-star-genotype-rejected",
        "unexplained-spanning-star-rejected",
        "anchor-spanning-star-rejected",
    ],
)
def test_2638_vcf_hom_ref_records_and_gvcf_blocks_emit_reference_indel_call(
    tmp_path, probe_inputs, record_specs, policy, expected
):
    manifest, lib = probe_inputs
    sequence = "".join(Path(lib.fasta).read_text(encoding="utf-8").splitlines()[1:])
    rows = [
        f"1\t{pos}\t.\t{ref.format(b690=sequence[689])}\t{alt}\t.\tPASS\t{info}\t{fmt}\t{call}\n"
        for pos, ref, alt, info, fmt, call in record_specs
    ]
    vcf_gz = fast_bgzip_index_text(
        tmp_path / "homref.vcf.gz",
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=1,length=1000>\n"
        '##ALT=<ID=NON_REF,Description="Any other allele">\n'
        '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">\n'
        '##INFO=<ID=MIN_DP,Number=1,Type=Integer,Description="Block minimum depth">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tsample\n"
        + "".join(rows),
    )
    calls = call_manifest_indels(
        {"23andMe_V4": manifest},
        [str(tmp_path)],
        params=microarray_params(input=vcf_gz, region="chr1:650-780", **policy),
        lib=lib,
        outdir=str(tmp_path),
        ploidy_args=["--ploidy", "2"],
        threads="1",
    )
    assert calls == {"23andMe_V4": {("rsProbe", "1", "700"): expected}}


@needs_tools("bcftools", "samtools", "bgzip", "tabix")
@pytest.mark.parametrize(
    ("extra_alt", "gt", "with_block", "expected"),
    [
        ("", "0/0", False, "II"),
        ("", "0/1", False, "DI"),
        ("", "1/1", False, "DD"),
        ("", "0/2", False, "--"),
        ("", "1/2", False, "--"),
        ("", "2/2", False, "--"),
        (",<NON_REF>", "0/1", False, "DI"),
        (",<NON_REF>", "0/1", True, "DI"),
        (",<NON_REF>", "1/1", True, "DD"),
        (",<NON_REF>", "0/0", False, "II"),
        (",<NON_REF>", "./.", True, "--"),
    ],
)
def test_2638_padded_multiallelic_indels_normalize_and_reject_other_alts(
    tmp_path, probe_inputs, extra_alt, gt, with_block, expected
):
    manifest, lib = probe_inputs
    sequence = "".join(Path(lib.fasta).read_text(encoding="utf-8").splitlines()[1:])
    pad = sequence[702]
    block_row = (
        f"1\t690\t.\t{sequence[689]}\t<NON_REF>\t.\tPASS\tEND=750\tGT:DP:MIN_DP:GQ\t0/0:30:30:60\n"
        if with_block
        else ""
    )
    # Padded multiallelic: REF=CGT+pad, ALT1=C+pad (manifest CGT->C), ALT2=C.
    vcf_gz = fast_bgzip_index_text(
        tmp_path / "multiallelic.vcf.gz",
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=1,length=1000>\n"
        '##ALT=<ID=NON_REF,Description="Any other allele">\n'
        '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tsample\n"
        + block_row
        + f"1\t700\t.\tCGT{pad}\tC{pad},C{extra_alt}\t.\tPASS\t.\tGT:DP:GQ\t{gt}:30:60\n",
    )
    calls = call_manifest_indels(
        {"23andMe_V4": manifest},
        [str(tmp_path)],
        params=microarray_params(input=vcf_gz, region="chr1:650-780"),
        lib=lib,
        outdir=str(tmp_path),
        ploidy_args=["--ploidy", "2"],
        threads="1",
    )
    assert calls == {"23andMe_V4": {("rsProbe", "1", "700"): expected}}


def test_m28_manifest_whitespace_shared_with_exclusions(tmp_path):
    from wgsextract_cli.core.microarray.chm13_markers import manifest_exclusions

    path = tmp_path / "manifest.csv"
    path.write_text(
        " Name , SNP , GenomeBuild , Chr , MapInfo , SourceSeq \n rsProbe , [I/D] , 37 , 1 , 700 , "
        + CONTEXT
        + " \n [Controls] \n"
    )
    ids, _ = manifest_exclusions({"chip": str(path)})
    assert ids == {"rsProbe"}
    assert ("rsProbe", "1", 700) in read_indel_manifest(str(path))
