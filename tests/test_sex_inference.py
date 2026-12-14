"""Regression for unnormalized ratios and unknown-sex-ploidy (issue 856)."""

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import (
    bgzip_index,
    needs_htslib,
    reference_for_vcf,
    vcf_calls,
    write_fasta,
)
from tests.prepared_data import cacheable_tool, copy_prepared, prepared_files
from tests.sex_fixtures import distributed_alignment, low_pass_alignment
from tests.test_sample_ploidy import _snp_bam
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.yleaf_helpers import native_tables as native_tables
from wgsextract_cli import api
from wgsextract_cli.api.lineage import (
    LineageYParams,
    YPrivateParams,
    YStrParams,
    y_private,
    y_str,
)
from wgsextract_cli.api.lineage import (
    y as lineage_y,
)
from wgsextract_cli.commands.info.metrics import (
    SEX_INFERENCE_VERSION,
    infer_sex_call,
    parse_idxstats,
    sample_sex,
    sample_sex_evidence,
)
from wgsextract_cli.core import quick_sex, read_scope
from wgsextract_cli.core.alignment.info_cache import info_cache_path
from wgsextract_cli.core.artifact_facts import header_lengths
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.quick_sex import detect_sex, file_sex
from wgsextract_cli.core.results import CommandResult, collecting
from wgsextract_cli.core.sample_workspace import SampleWorkspace, load_schema, tomllib
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.core.y_lineage_gate import y_lineage_diagnostic

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]


@pytest.mark.parametrize(("extension", "sex"), [("bam", "Female"), ("cram", "Male")])
def test_2102_quick_alignment_sex_requires_an_index(
    tmp_path: Path, extension: str, sex: str
) -> None:
    bam = Path(
        distributed_alignment(
            tmp_path / "sample.bam",
            **({"x_depth": 4, "y_depth": 0} if sex == "Female" else {}),
        )
    )
    path = bam
    if extension == "cram":
        path = bam.with_suffix(".cram")
        run_command(
            ["samtools", "view", "-C", "-O", "cram,no_ref", "-o", str(path), str(bam)]
        )
        run_command(["samtools", "index", str(path)])
    workspace = SampleWorkspace(tmp_path)
    evidence, _ = file_sex(path, workspace=workspace)
    assert evidence.value == sex
    assert evidence.method == "chrX/chrY depth"
    detected = workspace.detected("sex", path)
    assert detected is not None and detected.value == sex
    index = Path(f"{path}.{('bai' if extension == 'bam' else 'crai')}")
    index.unlink()
    result = detect_sex(path)
    assert result.value == "Unknown" and "no local index" in result.method
    assert not index.exists()


@pytest.mark.parametrize(
    ("symbolic", "gt_x", "gt_y", "suffix", "expected"),
    [
        ("<NON_REF>", "1", "1", "gvcf.gz", "Male"),
        ("<NON_REF>", "0/1", "./.", "gvcf.bgz", "Female"),
        ("<*>", "0/1", "./.", "g.vcf.gz", "Female"),
        ("<NON_REF>", "0/1", None, "gvcf.gz", "Unknown"),
    ],
)
def test_2105_screen_uses_real_gvcf_alleles_but_not_absence_of_y_records(
    tmp_path: Path,
    symbolic: str,
    gt_x: str,
    gt_y: str | None,
    suffix: str,
    expected: str,
) -> None:
    plain = tmp_path / "sample.g.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chrX,length=156040895>\n"
        "##contig=<ID=chrY,length=57227415>\n"
        f'##ALT=<ID={symbolic[1:-1]},Description="Uncalled alternate alleles">\n'
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End position">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tONE\n"
        + "".join(
            f"chrX\t{start + 1000 * i}\t.\tA\tG,{symbolic}\t60\tPASS\t.\tGT\t{gt_x}\n"
            for start in (22_000_000, 60_000_000)
            for i in range(24)
        )
        + "".join(
            (
                f"chrY\t{start - 400_000}\t.\tA\t{symbolic}\t.\tPASS\tEND={start + 180_000}\tGT\t./.\n"
                if gt_y == "./."
                else "".join(
                    f"chrY\t{start + 1000 * i}\t.\tA\tG,{symbolic}\t60\tPASS\t.\tGT\t{gt_y}\n"
                    for i in range(24)
                )
            )
            for start in (5_900_000, 11_800_000)
            if gt_y is not None
        ),
        encoding="utf-8",
    )
    evidence = detect_sex(Path(bgzip_index(plain, tmp_path / f"sample.{suffix}")))
    assert evidence.value == expected


@pytest.mark.parametrize(
    ("block_width", "expected"),
    [(50, "Male"), (100, "Male"), (50, "Female"), (100, "Female"), (100, "Unknown")],
)
def test_2105_dense_gvcf_blocks_do_not_hide_sex_chromosome_evidence(
    tmp_path: Path,
    block_width: int,
    expected: str,
) -> None:
    male = expected == "Male"
    symbolic = "<NON_REF>" if male else "<*>"
    header = (
        "##fileformat=VCFv4.2\n##contig=<ID=chrX,length=156040895>\n"
        "##contig=<ID=chrY,length=57227415>\n"
        f'##ALT=<ID={symbolic[1:-1]},Description="Uncalled alternate alleles">\n'
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End position">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tONE\n"
    )
    plain = tmp_path / "dense.g.vcf"
    with plain.open("w", encoding="utf-8") as handle:
        handle.write(header)
        for chrom, starts in (
            ("chrX", (22_000_000, 60_000_000)),
            ("chrY", (5_900_000, 11_800_000)),
        ):
            for start in starts:
                # The informative variants follow hundreds of short reference
                # blocks in each sampled window, as in a reference-confidence VCF.
                for i, pos in enumerate(range(start, start + 60_000, block_width)):
                    if 200 <= i < 224 and (male or chrom == "chrX"):
                        gt = "1" if male else "0/1"
                        handle.write(
                            f"{chrom}\t{pos}\t.\tA\tG,{symbolic}\t60\tPASS\t.\tGT\t{gt}\n"
                        )
                    else:
                        gt = "0" if male else "0/0" if chrom == "chrX" else "./."
                        if expected == "Unknown" and chrom == "chrY" and i == 300:
                            gt = "0"
                        handle.write(
                            f"{chrom}\t{pos}\t.\tA\t{symbolic}\t.\tPASS\t"
                            f"END={pos + block_width - 1}\tGT\t{gt}\n"
                        )
    vcf = Path(bgzip_index(plain))
    assert detect_sex(vcf).value == expected
    if expected == "Female":
        result = lineage_y(LineageYParams(input=vcf), check=False)
        assert result.error and result.error.code == "no_y_chromosome"


@pytest.mark.parametrize(
    ("gt_x", "gt_y", "expected"),
    [
        ("A", "A", "Male"),
        ("AG", "--", "Female"),
        ("AG", None, "Unknown"),
        ("AA", "--", "Unknown"),
    ],
)
def test_2102_raw_kit_sex_uses_nonpar_markers(
    tmp_path: Path,
    gt_x: str,
    gt_y: str | None,
    expected: str,
) -> None:
    kit = tmp_path / "kit.txt"
    kit.write_text(
        "# generated by 23andMe using build 37\n# rsid\tchromosome\tposition\tgenotype\n"
        + "".join(f"rs{i}\tX\t{3_000_000 + i}\t{gt_x}\n" for i in range(60))
        + "".join(
            f"rs{i}\tY\t{3_000_000 + i}\t{gt_y}\n"
            for i in range(60, 80)
            if gt_y is not None
        ),
        encoding="utf-8",
    )
    assert detect_sex(kit, raw=True).value == expected


def test_2102_y_haplogroup_refuses_a_female_bam_before_analysis(tmp_path: Path) -> None:
    bam = Path(distributed_alignment(tmp_path / "female.bam", x_depth=4, y_depth=0))
    out = tmp_path / "out"
    result = lineage_y(LineageYParams(input=bam, outdir=out), check=False)
    assert result.exit_code == 1
    assert result.error is not None and result.error.code == "no_y_chromosome"
    assert "female, from chrX/chrY depth" in result.error.message
    assert "use mtDNA instead" in result.error.message
    assert not (out / "yleaf").exists()


def test_2105_all_y_operations_check_low_pass_alignments(tmp_path: Path) -> None:
    bam = Path(low_pass_alignment(tmp_path / "female", x_spacing=4000, y_spacing=0))
    assert detect_sex(bam).value == "Unknown"
    out = tmp_path / "out"
    for result in (
        lineage_y(LineageYParams(input=bam, outdir=out), check=False),
        y_private(YPrivateParams(input=bam, outdir=out), check=False),
        y_str(YStrParams(input=bam, outdir=out), check=False),
    ):
        assert result.exit_code == 1
        assert result.error and result.error.code == "no_y_chromosome"
        assert "low-pass screening" in result.error.message


def test_2105_timed_out_low_pass_measurement_stays_unknown(tmp_path: Path) -> None:
    bam = low_pass_alignment(tmp_path / "female", x_spacing=4000, y_spacing=0)
    stats, *_ = parse_idxstats(bam)

    def clock_limited_output(command: list[str]) -> str:
        if command[1] == "bedcov":
            raise subprocess.TimeoutExpired(command, 0)
        return run_command(command, capture_output=True).stdout

    call = infer_sex_call(stats, alignment=bam, quick_output=clock_limited_output)
    assert call.sex == "Unknown"
    assert call.confidence == "low"


def test_2105_y_screen_reuses_current_info_in_the_command_outdir(
    tmp_path: Path,
) -> None:
    bam = Path(distributed_alignment(tmp_path / "female.bam", x_depth=4, y_depth=0))
    out = tmp_path / "existing-output"
    api.info.info(api.InfoParams(input=bam, detailed=True, outdir=out))
    cache = info_cache_path(bam, out)
    record = json.loads(cache.read_text(encoding="utf-8"))
    record["sex_inference_version"] = SEX_INFERENCE_VERSION
    cache.write_text(json.dumps(record), encoding="utf-8")
    Path(f"{bam}.bai").unlink()
    assert detect_sex(bam).value == "Unknown"
    result = lineage_y(LineageYParams(input=bam, outdir=out), check=False)
    assert result.error and result.error.code == "no_y_chromosome"
    assert not Path(f"{bam}.bai").exists()


def test_2105_reference_dependent_cram_is_screened_with_the_library_fasta(
    tmp_path: Path,
) -> None:
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    bam = Path(distributed_alignment(inputs / "female.bam", x_depth=4, y_depth=0))
    header = run_command(["samtools", "view", "-H", bam], capture_output=True).stdout
    header_vcf_text = (
        "##fileformat=VCFv4.2\n"
        + "".join(
            f"##contig=<ID={name},length={length}>\n"
            for name, length in header_lengths(header).items()
        )
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    )
    # One window per CRAM slice keeps random-access coverage checks fast without
    # changing the reference-dependent (embed_ref=0) encoding or out-of-scope UR.
    cram_fmt = "cram,embed_ref=0,seqs_per_slice=400,slices_per_container=1"
    cram = inputs / "female.cram"
    library = tmp_path / "library"
    library.mkdir()
    samtools = get_tool_path("samtools")
    if samtools and cacheable_tool(samtools):
        key = b"test_2105_ref_dependent_cram_ref_v1\0" + header_vcf_text.encode("utf-8")

        def build(root: Path) -> None:
            vcf = root / "reference.vcf"
            vcf.write_text(header_vcf_text, encoding="utf-8")
            reference_for_vcf(root / "original.fa.gz", vcf)

        cached = prepared_files(
            key,
            samtools,
            (
                "original.fa.gz",
                "original.fa.gz.fai",
                "original.fa.gz.gzi",
            ),
            build,
        )
        original = cached / "original.fa.gz"
        # Encode against the live cached reference path (outside [inputs, library])
        # so the CRAM header's UR points to an existing out-of-scope file.
        run_command(
            [
                samtools,
                "view",
                "-C",
                "-O",
                cram_fmt,
                "-T",
                original,
                "-o",
                cram,
                bam,
            ]
        )
        run_command([samtools, "index", cram])
        for suffix in ("", ".fai", ".gzi"):
            copy_prepared(
                cached / f"original.fa.gz{suffix}",
                library / f"GRCh38.fa.gz{suffix}",
            )
    else:
        header_vcf = tmp_path / "reference.vcf"
        header_vcf.write_text(header_vcf_text, encoding="utf-8")
        original = reference_for_vcf(tmp_path / "original.fa.gz", header_vcf)
        run_command(
            [
                "samtools",
                "view",
                "-C",
                "-O",
                cram_fmt,
                "-T",
                original,
                "-o",
                cram,
                bam,
            ]
        )
        run_command(["samtools", "index", cram])
        for suffix in ("", ".fai", ".gzi"):
            (library / f"GRCh38.fa.gz{suffix}").write_bytes(
                Path(f"{original}{suffix}").read_bytes()
            )
    # Without read_scope, the CRAM's embedded UR resolves to the live external reference.
    assert detect_sex(cram).value == "Female"
    incomplete = write_fasta(library / "incomplete.fa", {"chr1": "A"})
    # The CRAM's historical UR points outside these folders after import.
    with read_scope.limited_to_folders([inputs, library]):
        outside_uri = detect_sex(cram)
        assert outside_uri.value == "Unknown"
        assert outside_uri.method == "the CRAM reference is outside the allowed folders"
        assert detect_sex(cram, ref=incomplete).value == "Unknown"
        diagnostic = y_lineage_diagnostic(cram, ref=library, force=False)
        assert diagnostic and diagnostic.blocked
        result = lineage_y(LineageYParams(input=cram, ref=library), check=False)
        assert (
            result.error and result.error.code == diagnostic.code == "no_y_chromosome"
        )
        resolved = library / "GRCh38.fa.gz"
        index = Path(f"{resolved}.fai")
        index.unlink()
        assert detect_sex(cram, ref=resolved).value == "Unknown"
        assert not index.exists()


@pytest.mark.parametrize("file_declared", [False, True])
def test_2105_trio_y_gate_only_honors_the_files_own_declaration(
    tmp_path: Path,
    native_tables: Path,
    file_declared: bool,
) -> None:
    folder = tmp_path / "mother"
    folder.mkdir()
    plain = folder / "trio.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chrY,length=57227415>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tMOM\tDAD\tCHILD\n"
        + "".join(
            f"chrY\t{pos}\t.\tA\tG\t50\tPASS\t.\tGT:DP\t.:0\t{gt}:20\t.:0\n"
            for pos, gt in ((100, 1), (110, 1), (120, 1), (130, 1), (140, 0), (150, 0))
        ),
        encoding="utf-8",
    )
    vcf = Path(bgzip_index(plain))
    if file_declared:
        run_wgsextract("sample", "set", "--input", str(vcf), "--sex", "Female")
    (folder / "genome-config.toml").write_text("", encoding="utf-8")
    run_wgsextract("sample", "set", "--workspace", str(folder), "--sex", "Female")
    if not file_declared:
        mother_bam = Path(
            distributed_alignment(folder / "mother.bam", x_depth=4, y_depth=0)
        )
        _, mother_evidence = file_sex(mother_bam)
        assert mother_evidence and mother_evidence.value == "Female"
    assert detect_sex(vcf).value == "Unknown"
    expected_code = "no_y_chromosome" if file_declared else "y_sex_unknown"
    index = Path(f"{vcf}.tbi")
    saved_index = index.rename(index.with_suffix(".saved"))
    diagnostic = y_lineage_diagnostic(vcf, ref=None, force=False, sample="DAD")
    assert diagnostic and diagnostic.code == expected_code
    assert not index.exists()
    saved_index.rename(index)

    params = LineageYParams(input=vcf, sample="DAD", no_ref_inference=True)
    if file_declared:
        blocked = lineage_y(params, check=False)
        assert blocked.error and blocked.error.code == expected_code
        params = replace(params, force=True)
    result = lineage_y(params)
    assert result.metrics["haplogroup"] == "R1b1"
    expected_warning = "y_sex_forced" if file_declared else "y_sex_unknown"
    assert expected_warning in {warning.code for warning in result.warnings}


def test_2102_y_haplogroup_unknown_warns_and_force_respects_explicit_opt_in(
    tmp_path: Path,
    native_tables: Path,
) -> None:
    plain = tmp_path / "kit.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chrX,length=156040895>\n"
        "##contig=<ID=chrY,length=57227415>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tONE\n"
        + "".join(
            f"chrY\t{pos}\t.\tA\tG\t50\tPASS\t.\tGT:DP\t{gt}:20\n"
            for pos, gt in ((100, 1), (110, 1), (120, 1), (130, 1), (140, 0), (150, 0))
        ),
        encoding="utf-8",
    )
    vcf = Path(bgzip_index(plain))
    params = LineageYParams(
        input=vcf, no_ref_inference=True, outdir=tmp_path / "unknown"
    )
    unknown = lineage_y(params)
    assert unknown.metrics["haplogroup"] == "R1b1"
    assert "y_sex_unknown" in {warning.code for warning in unknown.warnings}
    run_wgsextract("sample", "set", "--input", str(vcf), "--sex", "Female")
    refused = lineage_y(params, check=False)
    assert refused.error and refused.error.code == "no_y_chromosome"
    assert "female, declared" in refused.error.message
    forced = lineage_y(replace(params, force=True, outdir=tmp_path / "forced"))
    assert forced.metrics["haplogroup"] == "R1b1"
    assert "y_sex_forced" in {warning.code for warning in forced.warnings}


@pytest.mark.parametrize("build", ["GRCh37", "GRCh38"])
@pytest.mark.parametrize(
    ("options", "sex"),
    [
        ({"x_depth": 4, "y_depth": 0}, "Female"),
        ({}, "Male"),
        ({"y_depth": 0}, "Unknown"),  # X0-like: one X does not imply XY
        ({"auto_depth": 0}, "Unknown"),
        ({"auto_depth": 1, "x_depth": 1, "y_depth": 0}, "Unknown"),
        ({"narrow_x": True}, "Unknown"),  # unequal capture breadth
        ({"par_only": True}, "Unknown"),
        ({"extra_flags": 1024}, "Unknown"),  # duplicated reads are not support
    ],
)
def test_issue_856_nonpar_normalization_on_fake_genomes(
    tmp_path: Path, build: str, options: dict[str, int | bool], sex: str
) -> None:
    bam = distributed_alignment(tmp_path / "S.bam", build=build, **options)
    rows, *_ = parse_idxstats(bam)
    call = infer_sex_call(rows, alignment=bam)
    assert call.sex == sex
    assert call.confidence == ("low" if sex == "Unknown" else "medium")
    assert infer_sex_call(rows).sex == "Unknown"


def test_issue_856_unknown_sex_ploidy_refuses_until_explicit_override(
    tmp_path: Path,
) -> None:
    ref, bam = _snp_bam(tmp_path / "sample", "chrX", "chrY", "chr7")
    out = tmp_path / "out"
    with pytest.raises(WGSExtractError, match="Unknown sex"):
        run_wgsextract(
            "call",
            "small",
            "--input",
            bam,
            "--ref",
            ref,
            "--outdir",
            str(out),
            "--ploidy",
            "GRCh38",
            "--threads",
            "1",
        )
    snp_name = f"{Path(bam).stem}_snp.vcf.gz"
    assert not (out / snp_name).exists()
    observed = SampleWorkspace(tmp_path / "sample").detected("sex", bam)
    assert observed is not None
    assert observed.value == "Unknown" and observed.confidence == "low"
    jsonschema.validate(
        tomllib.loads(
            (tmp_path / "sample" / "wgsextract.sample.toml").read_text(encoding="utf-8")
        ),
        load_schema(),
    )
    numeric_out = tmp_path / "numeric"
    run_wgsextract(
        "call",
        "small",
        "--input",
        bam,
        "--ref",
        ref,
        "--outdir",
        str(numeric_out),
        "--ploidy",
        "2",
        "--threads",
        "1",
    )
    assert all(row[-1] == "1/1" for row in vcf_calls(numeric_out / snp_name))
    ploidy_file = tmp_path / "diploid.ploidy"
    ploidy_file.write_text("* * * M 2\n* * * F 2\n", encoding="utf-8")
    custom_out = tmp_path / "custom"
    run_wgsextract(
        "call",
        "small",
        "--input",
        bam,
        "--ref",
        ref,
        "--outdir",
        str(custom_out),
        "--ploidy-file",
        str(ploidy_file),
        "--threads",
        "1",
    )
    assert all(row[-1] == "1/1" for row in vcf_calls(custom_out / snp_name))
    run_wgsextract("sample", "set", "--input", bam, "--sex", "Male")
    result = CommandResult(command="call small")
    with collecting(result):
        run_wgsextract(
            "call",
            "small",
            "--input",
            bam,
            "--ref",
            ref,
            "--outdir",
            str(out),
            "--ploidy",
            "GRCh38",
            "--threads",
            "1",
        )
    assert result.metrics["observed_sex"] == "Unknown"
    assert result.metrics["sex_confidence"] == "low"
    assert result.metrics["declared_sex"] == result.metrics["effective_sex"] == "Male"
    calls = vcf_calls(out / snp_name)
    assert next(row for row in calls if row[0] == "chrY")[-1] == "1"
    observed = SampleWorkspace(tmp_path / "sample").detected("sex", bam)
    assert observed is not None and observed.value == "Unknown"


def test_issue_856_info_preserves_observed_and_declared_sex(tmp_path: Path) -> None:
    bam = distributed_alignment(tmp_path / "S.bam")
    run_wgsextract("sample", "set", "--input", bam, "--sex", "Female")
    result = api.info.info(
        api.InfoParams(input=Path(bam), detailed=True, outdir=tmp_path)
    )
    assert result.metrics["sex"] == "Male"
    assert result.metrics["sex_confidence"] == "medium"
    assert result.metrics["declared_sex"] == "Female"
    assert result.details is not None and result.details["sex_call"][0] == "Male"
    assert SampleWorkspace(tmp_path).overrides(bam)["sex"] == "Female"


def test_issue_856_unknown_measurement_recovers_after_index_restored(
    tmp_path: Path,
) -> None:
    bam = distributed_alignment(tmp_path / "S.bam")
    run_wgsextract("sample", "set", "--input", bam, "--platform", "illumina")
    Path(bam + ".bai").unlink()
    first = api.info.info(
        api.InfoParams(input=Path(bam), detailed=True, outdir=tmp_path)
    )
    assert first.metrics["sex"] == "Unknown"
    assert SampleWorkspace(tmp_path).detected("sex", bam) is None
    run_command(["samtools", "index", bam])
    assert sample_sex(bam) == "Male"
    second = api.info.info(
        api.InfoParams(input=Path(bam), detailed=True, outdir=tmp_path)
    )
    assert second.metrics["sex"] == "Male"
    observed = SampleWorkspace(tmp_path).detected("sex", bam)
    assert observed is not None and observed.confidence == "medium"


def test_issue_856_fast_info_discards_retired_sex_cache(tmp_path: Path) -> None:
    bam = distributed_alignment(tmp_path / "S.bam")
    api.info.info(api.InfoParams(input=Path(bam), detailed=True, outdir=tmp_path))
    cache = Path(bam).parent / "manifests" / f"{Path(bam).name}.wgse_info.json"
    old = json.loads(cache.read_text(encoding="utf-8"))
    old.update(
        sex_inference_version=2,
        gender="Female",
        sex_call=["Female", "raw X/Y reads", "high"],
    )
    cache.write_text(json.dumps(old), encoding="utf-8")
    result = api.info.info(api.InfoParams(input=Path(bam), outdir=tmp_path))
    assert "sex" not in result.metrics
    assert result.details is not None and "sex_call" not in result.details


def test_issue_856_unavailable_sex_keeps_other_cached_info(tmp_path: Path) -> None:
    bam = distributed_alignment(tmp_path / "S.bam")
    Path(bam + ".bai").unlink()
    api.info.info(api.InfoParams(input=Path(bam), detailed=True, outdir=tmp_path))
    cache = Path(bam).parent / "manifests" / f"{Path(bam).name}.wgse_info.json"
    data = json.loads(cache.read_text(encoding="utf-8"))
    data["avg_read_len"] = 123
    cache.write_text(json.dumps(data), encoding="utf-8")
    result = api.info.info(
        api.InfoParams(input=Path(bam), detailed=True, outdir=tmp_path)
    )
    assert result.metrics["avg_read_len"] == 123
    assert result.metrics["sex"] == "Unknown"


def test_issue_856_multisample_detection_does_not_publish_last_sample_sex(
    tmp_path: Path,
) -> None:
    a = distributed_alignment(tmp_path / "a.bam")
    b = distributed_alignment(tmp_path / "b.bam", x_depth=4, y_depth=0)
    result = CommandResult(command="ancestry relate")
    with collecting(result):
        assert sample_sex(a) == "Male"
        assert sample_sex(b) == "Female"
    assert (
        "observed_sex" not in result.metrics and "effective_sex" not in result.metrics
    )


def test_issue_856_header_only_policy_keeps_no_scan_unknown_unrecorded(
    tmp_path: Path,
) -> None:
    bam = distributed_alignment(tmp_path / "S.bam")
    run_wgsextract("sample", "set", "--input", bam, "--platform", "illumina")
    assert sample_sex(bam, allow_scan=False) == "Unknown"
    workspace = SampleWorkspace(tmp_path)
    assert workspace.detected("sex", bam) is None
    assert sample_sex(bam) == "Male"
    Path(bam + ".bai").unlink()
    assert sample_sex(bam, allow_scan=False) == "Male"


@pytest.mark.parametrize(
    ("spacing", "sex"),
    [
        ({"x_spacing": 4_000, "y_spacing": 0}, "Female"),
        ({"x_spacing": 8_000, "y_spacing": 16_000}, "Male"),
        ({"x_spacing": 8_000, "y_spacing": 0}, "Unknown"),  # X0-like
        # One read per 50 kb: too few to compare dosage
        ({"x_spacing": 50_000, "y_spacing": 0, "auto_spacing": 50_000}, "Unknown"),
        # Dense reads in half the genome: targeted, not low-pass WGS
        (
            {
                "x_spacing": 1_000,
                "y_spacing": 0,
                "auto_spacing": 1_000,
                "capture_like": True,
            },
            "Unknown",
        ),
        # Narrow targets every 10 kb fill every window but cover few bases
        (
            {
                "x_spacing": 10_000,
                "y_spacing": 0,
                "auto_spacing": 10_000,
                "stacked": 50,
            },
            "Unknown",
        ),
    ],
)
def test_low_pass_cram_sex_below_3x_regressed_by_891(
    tmp_path: Path, spacing: dict[str, int | bool], sex: str
) -> None:
    """Since #891 (sampled non-PAR depth), every CRAM below 3x was Unknown,
    so sex-dependent ploidy refused low-pass genomes."""
    cram = low_pass_alignment(tmp_path / "S", cram=True, **spacing)
    effective, observed, _ = sample_sex_evidence(cram)
    assert effective == observed.sex == sex
    assert observed.confidence == ("low" if sex == "Unknown" else "medium")


@pytest.mark.parametrize(
    ("platform", "elapsed_after_header", "expected"),
    [
        ("win32", 4.0, "Male"),
        ("win32", 10.5, "Unknown"),
        ("linux", 4.0, "Unknown"),
        ("linux", 2.0, "Male"),
    ],
)
def test_2671_windows_quick_sex_uses_larger_default_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    elapsed_after_header: float,
    expected: str,
) -> None:
    """#2671: Windows spawns 21 samtools processes per BAM screen and needs >3s headroom."""
    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"BAM")
    (tmp_path / "sample.bam.bai").write_bytes(b"BAI")
    now = 0.0
    calls = 0

    def fake_monotonic() -> float:
        return now

    def fake_run_captured(
        command: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        nonlocal calls, now
        calls += 1
        if calls == 1:
            now += elapsed_after_header
        if command[:2] == ["samtools", "view"]:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=(
                    "@HD\tVN:1.6\tSO:coordinate\n"
                    "@SQ\tSN:chr7\tLN:159345973\n"
                    "@SQ\tSN:chr19\tLN:58617616\n"
                    "@SQ\tSN:chrX\tLN:156040895\n"
                    "@SQ\tSN:chrY\tLN:57227415\n"
                    "@RG\tID:r\tSM:S\n"
                ),
                stderr="",
            )
        if command[:2] == ["samtools", "coverage"]:
            region = command[command.index("-r") + 1]
            contig, span = region.split(":")
            start, end = span.split("-")
            depth = "4" if contig in {"chr7", "chr19"} else "2"
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=f"{contig}\t{start}\t{end}\t400\t10000\t100\t{depth}\t40\t60\n",
                stderr="",
            )
        raise AssertionError(f"Unexpected samtools command: {command}")

    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(quick_sex, "monotonic", fake_monotonic)
    monkeypatch.setattr(quick_sex, "get_tool_path", lambda name: name)
    monkeypatch.setattr(quick_sex, "run_captured", fake_run_captured)

    evidence = detect_sex(bam)
    assert evidence.value == expected
