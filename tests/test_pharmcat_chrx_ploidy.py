"""Regression tests for #2633: haploid non-PAR chrX reference evidence for PharmCAT."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.fakes.in_process_callers import install_in_process_caller_fakes
from tests.htslib_helpers import needs_htslib
from tests.test_pharmcat import FAKE_PIPELINE, _vcf, _view
from tests.test_pharmcat import pharmcat_env as pharmcat_env
from tests.test_pharmcat_resources import update_positions
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.core.fasta_index import build_fasta_indexes
from wgsextract_cli.core.pharmcat_resources import REFERENCE_FASTA
from wgsextract_cli.core.raw.diploid_codes import DIPLOID_FASTA_FORMAT_VERSION
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.sex_inference import coverage_windows, nonpar_interval
from wgsextract_cli.core.utils import popen, run_command

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_GRCH38_LENGTHS = {
    "chr1": 400,
    "chr7": 159_345_973,
    "chr19": 58_617_616,
    "chrX": 156_040_895,
    "chrY": 57_227_415,
}
_PAR1_REF_POS = 100_001
_PAR1_LOW_POS = 100_010
_PAR1_HET_POS = 100_050
_G6PD_LOW_HALF_POS = 154_531_391
_G6PD_HIGH_POS = 154_531_400
_G6PD_VERY_LOW_POS = 154_531_410
_G6PD_VAR_POS = 154_531_420
_PAR2_REF_POS = 155_800_001


@pytest.fixture(autouse=True)
def _fast_caller_env(monkeypatch: pytest.MonkeyPatch) -> None:
    install_in_process_caller_fakes(monkeypatch)


@pytest.fixture(scope="module")
def grch38_chrx_fasta(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """BGZF-compressed GRCh38-length chrX (+ short chr1) FASTA with .fai/.gzi."""
    folder = tmp_path_factory.mktemp("grch38_chrx_ref")
    fasta = folder / "reference.fna.bgz"
    with fasta.open("wb") as out:
        proc = popen(["bgzip", "-c"], stdin=subprocess.PIPE, stdout=out)
        assert proc.stdin is not None
        try:
            proc.stdin.write(b">chr1\n")
            chr1_seq = ("ACGT" * 100).encode("ascii")
            for off in range(0, len(chr1_seq), 80):
                proc.stdin.write(chr1_seq[off : off + 80] + b"\n")
            proc.stdin.write(b">chrX\n")
            line = b"A" * 80 + b"\n"
            full_lines, rem = divmod(_GRCH38_LENGTHS["chrX"], 80)
            block = line * 10_000
            for _ in range(full_lines // 10_000):
                proc.stdin.write(block)
            for _ in range(full_lines % 10_000):
                proc.stdin.write(line)
            if rem:
                proc.stdin.write(b"A" * rem + b"\n")
        finally:
            proc.stdin.close()
        rc = proc.wait()
        assert rc == 0
    run_command(["samtools", "faidx", str(fasta)])
    return fasta


def _make_chrx_release(directory: Path, ref_bgz: Path) -> Path:
    """Create a stand-in PharmCAT release covering chr1, chrX PAR1, G6PD, and PAR2."""
    directory.mkdir(parents=True, exist_ok=True)
    for suffix in ("", ".fai", ".gzi"):
        shutil.copyfile(f"{ref_bgz}{suffix}", f"{directory / REFERENCE_FASTA}{suffix}")
    (directory / "pharmcat_regions.bed").write_text(
        "chr1\t100\t200\tCYP2C19\n"
        "chrX\t100000\t100200\tPAR1_TEST\n"
        "chrX\t154531390\t154531600\tG6PD\n"
        "chrX\t155800000\t155800200\tPAR2_TEST\n",
        encoding="utf-8",
        newline="\n",
    )
    update_positions(
        directory,
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID=chr1,length={_GRCH38_LENGTHS['chr1']}>\n"
        f"##contig=<ID=chrX,length={_GRCH38_LENGTHS['chrX']}>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t110\t.\tC\tT\t.\t.\t.\n"
        f"chrX\t{_PAR1_REF_POS}\t.\tA\tG\t.\t.\t.\n"
        f"chrX\t{_PAR1_LOW_POS}\t.\tA\tG\t.\t.\t.\n"
        f"chrX\t{_PAR1_HET_POS}\t.\tA\tG\t.\t.\t.\n"
        f"chrX\t{_G6PD_LOW_HALF_POS}\t.\tA\tG\t.\t.\t.\n"
        f"chrX\t{_G6PD_HIGH_POS}\t.\tA\tG\t.\t.\t.\n"
        f"chrX\t{_G6PD_VERY_LOW_POS}\t.\tA\tG\t.\t.\t.\n"
        f"chrX\t{_G6PD_VAR_POS}\t.\tA\tG\t.\t.\t.\n"
        f"chrX\t{_PAR2_REF_POS}\t.\tA\tG\t.\t.\t.\n",
    )
    (directory / "pharmcat.jar").write_bytes(b"")
    (directory / "pharmcat_pipeline").write_text(
        FAKE_PIPELINE, encoding="utf-8", newline="\n"
    )
    return directory


def _sex_reads_for_windows(
    chrom: str,
    depth: int,
    *,
    sample_rg: str = "one",
) -> list[tuple[int, str]]:
    """Distributed reads in the exact 5x10kb windows sampled by sample_sex_evidence."""
    if depth <= 0:
        return []
    length = _GRCH38_LENGTHS[chrom]
    if chrom in {"chrX", "chrY"}:
        interval = nonpar_interval(chrom[3:], length)
        assert interval is not None
    else:
        interval = (1, length)
    seq = "A" * 100
    qual = "I" * 100
    records: list[tuple[int, str]] = []
    for win_idx, (w_start, w_end) in enumerate(coverage_windows(*interval)):
        for offset in range(0, w_end - w_start + 1, 100):
            pos = w_start + offset
            for copy in range(depth):
                records.append(
                    (
                        pos,
                        f"s_{chrom}_{win_idx}_{offset}_{copy}\t0\t{chrom}\t{pos}\t60\t"
                        f"100M\t*\t0\t0\t{seq}\t{qual}\tRG:Z:{sample_rg}\n",
                    )
                )
    return records


def _write_chrx_bam(
    path: Path,
    *,
    sex_profile: str,
    sample: str = "HG002",
    target_depths: dict[tuple[str, int], int] | None = None,
) -> Path:
    """Write a coordinate-sorted, indexed GRCh38 BAM with target + sex-window reads."""
    depths = target_depths or {
        ("chr1", 110): 12,
        ("chrX", _PAR1_REF_POS): 12,
        ("chrX", _PAR1_LOW_POS): 6,
        ("chrX", _G6PD_LOW_HALF_POS): 6,
        ("chrX", _G6PD_HIGH_POS): 12,
        ("chrX", _G6PD_VERY_LOW_POS): 3,
        ("chrX", _PAR2_REF_POS): 12,
    }
    chrom_order = (
        ("chr1", "chr7", "chr19", "chrX", "chrY")
        if sex_profile in {"male", "female"}
        else ("chr1", "chrX")
    )
    sex_depths = {
        "male": {"chr7": 4, "chr19": 4, "chrX": 2, "chrY": 2},
        "female": {"chr7": 4, "chr19": 4, "chrX": 4, "chrY": 0},
        "unknown": {},
    }[sex_profile]

    proc = popen(
        ["samtools", "view", "-b", "-o", str(path), "-"],
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None
    try:
        proc.stdin.write(b"@HD\tVN:1.6\tSO:coordinate\n")
        for chrom in chrom_order:
            proc.stdin.write(f"@SQ\tSN:{chrom}\tLN:{_GRCH38_LENGTHS[chrom]}\n".encode())
        proc.stdin.write(f"@RG\tID:one\tSM:{sample}\n".encode())

        for chrom in chrom_order:
            items: list[tuple[int, str]] = []
            if chrom in sex_depths:
                items.extend(_sex_reads_for_windows(chrom, sex_depths[chrom]))
            for (t_chrom, pos), count in depths.items():
                if t_chrom != chrom:
                    continue
                base = ("ACGT" * 100)[pos - 1] if chrom == "chr1" else "A"
                for idx in range(count):
                    items.append(
                        (
                            pos,
                            f"t_{chrom}_{pos}_{idx}\t0\t{chrom}\t{pos}\t60\t1M\t*\t0\t0\t"
                            f"{base}\tI\tRG:Z:one\n",
                        )
                    )
            items.sort(key=lambda pair: pair[0])
            for _, line in items:
                proc.stdin.write(line.encode("ascii"))
    finally:
        proc.stdin.close()
        stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
        if proc.stderr is not None:
            proc.stderr.close()
    rc = proc.wait()
    assert rc == 0, f"samtools view failed: {stderr}"
    run_command(["samtools", "index", str(path)])
    return path


def _chrx_vcf(path: Path, body: str) -> Path:
    header = f"##contig=<ID=chrX,length={_GRCH38_LENGTHS['chrX']}>\n"
    return Path(_vcf(path, body, contig="chr1", header=header))


def _seen_genotypes(release: Path) -> dict[tuple[str, int], str]:
    rows = (line.split("\t") for line in _view(release / "seen.vcf.gz", "-H"))
    return {(row[0], int(row[1])): row[9] for row in rows}


def _write_indexed_dfna(
    path: Path,
    contigs: dict[str, str],
    *,
    sample: str = "DFNA_SAMPLE",
    reference: str = "GRCh38",
) -> Path:
    plain = path.with_suffix("") if path.name.endswith(".gz") else path
    with plain.open("w", encoding="utf-8", newline="\n") as fh:
        for idx, (name, seq) in enumerate(contigs.items()):
            tags = [f"[LN={len(seq)}]"]
            if idx == 0:
                tags = [
                    f"[format={DIPLOID_FASTA_FORMAT_VERSION}]",
                    "[assembly_type=diploid]",
                    f"[name={sample}]",
                    f"[reference={reference}]",
                    *tags,
                ]
            fh.write(f">{name} {' '.join(tags)}\n")
            for start in range(0, len(seq), 80):
                fh.write(seq[start : start + 80] + "\n")
    with path.open("wb") as dest:
        run_command(["bgzip", "-c", str(plain)], stdout=dest)
    plain.unlink()
    build_fasta_indexes(path)
    return path


def test_2633_alignment_male_chrx_nonpar_haploid_and_par_diploid(
    tmp_path: Path, grch38_chrx_fasta: Path, pharmcat_env: None
) -> None:
    """Male alignment evidence emits haploid 0 on G6PD (including 6x depth) and diploid 0/0 on PAR1/PAR2."""
    release = _make_chrx_release(tmp_path / "pharmcat", grch38_chrx_fasta)
    vcf = _chrx_vcf(
        tmp_path / "male.vcf.gz",
        f"chrX\t{_G6PD_VAR_POS}\t.\tA\tG\t.\tPASS\t.\tGT\t1\n",
    )
    bam = _write_chrx_bam(tmp_path / "male.bam", sex_profile="male")
    out = tmp_path / "out_male"

    result = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=vcf,
            pharmcat_dir=release,
            alignment=bam,
            alignment_reference=grch38_chrx_fasta,
            outdir=out,
            confidence_depth=(10.0, 20.0),
        )
    )
    gts = _seen_genotypes(release)
    # Autosome and PAR1/PAR2 stay diploid (6x in PAR1 fails diploid min_depth=10).
    assert gts[("chr1", 110)] == "0/0"
    assert gts[("chrX", _PAR1_REF_POS)] == "0/0"
    assert gts[("chrX", _PAR1_LOW_POS)] == "./."
    assert gts[("chrX", _PAR2_REF_POS)] == "0/0"
    # Non-PAR chrX (G6PD) uses haploid ploidy=1 (6x >= 10 * 0.5 passes; 3x fails as haploid '.').
    assert gts[("chrX", _G6PD_LOW_HALF_POS)] == "0"
    assert gts[("chrX", _G6PD_HIGH_POS)] == "0"
    assert gts[("chrX", _G6PD_VERY_LOW_POS)] == "."
    assert gts[("chrX", _G6PD_VAR_POS)] == "1"
    assert result.metrics["effective_sex"] == "Male"


def test_2633_alignment_female_chrx_diploid_everywhere(
    tmp_path: Path, grch38_chrx_fasta: Path, pharmcat_env: None
) -> None:
    """Female alignment evidence keeps diploid 0/0 on G6PD and rejects 6x below diploid min_depth."""
    release = _make_chrx_release(tmp_path / "pharmcat", grch38_chrx_fasta)
    vcf = _chrx_vcf(
        tmp_path / "female.vcf.gz",
        f"chrX\t{_G6PD_VAR_POS}\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n",
    )
    bam = _write_chrx_bam(tmp_path / "female.bam", sex_profile="female")
    out = tmp_path / "out_female"

    result = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=vcf,
            pharmcat_dir=release,
            alignment=bam,
            alignment_reference=grch38_chrx_fasta,
            outdir=out,
            confidence_depth=(10.0, 20.0),
        )
    )
    gts = _seen_genotypes(release)
    assert gts[("chr1", 110)] == "0/0"
    assert gts[("chrX", _PAR1_REF_POS)] == "0/0"
    assert gts[("chrX", _PAR1_LOW_POS)] == "./."
    assert gts[("chrX", _G6PD_LOW_HALF_POS)] == "./."
    assert gts[("chrX", _G6PD_HIGH_POS)] == "0/0"
    assert gts[("chrX", _G6PD_VAR_POS)] == "0/1"
    assert gts[("chrX", _PAR2_REF_POS)] == "0/0"
    assert result.metrics["effective_sex"] == "Female"


def test_2633_alignment_unknown_sex_withholds_nonpar_and_supports_fallbacks(
    tmp_path: Path, grch38_chrx_fasta: Path, pharmcat_env: None
) -> None:
    """Unknown-sex BAM never fabricates diploid 0/0 on G6PD; VCF haploid GT and workspace override resolve it."""
    release = _make_chrx_release(tmp_path / "pharmcat", grch38_chrx_fasta)
    bam = _write_chrx_bam(tmp_path / "targeted.bam", sex_profile="unknown")

    # 1. Unknown sex with no chrX variants and no override: withhold non-PAR chrX, keep autosome & PARs.
    vcf_empty = _chrx_vcf(tmp_path / "empty.vcf.gz", "")
    out_unknown = tmp_path / "out_unknown"
    res_unknown = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=vcf_empty,
            pharmcat_dir=release,
            alignment=bam,
            alignment_reference=grch38_chrx_fasta,
            outdir=out_unknown,
            confidence_depth=(10.0, 20.0),
        )
    )
    gts_unknown = _seen_genotypes(release)
    assert any(w.code == "pgx_chrx_sex_unknown" for w in res_unknown.warnings)
    assert gts_unknown[("chr1", 110)] == "0/0"
    assert gts_unknown[("chrX", _PAR1_REF_POS)] == "0/0"
    assert gts_unknown[("chrX", _PAR2_REF_POS)] == "0/0"
    assert gts_unknown[("chrX", _G6PD_HIGH_POS)] == "./."
    assert gts_unknown[("chrX", _G6PD_LOW_HALF_POS)] == "./."
    ev_report = json.loads(
        (out_unknown / "empty.reference-evidence.json").read_text(encoding="utf-8")
    )
    missing_states = {
        (row["chrom"], row["pos"]): row["state"]
        for row in ev_report["missing_positions"]
    }
    assert missing_states[("chrX", _G6PD_HIGH_POS)] == "not_assessed"

    # 2. Fallback to haploid non-PAR chrX GT in the input VCF resolves male ploidy.
    vcf_hap = _chrx_vcf(
        tmp_path / "male_hap.vcf.gz",
        f"chrX\t{_G6PD_VAR_POS}\t.\tA\tG\t.\tPASS\t.\tGT\t1\n",
    )
    api.health.pgx(
        api.HealthPgxParams(
            vcf_input=vcf_hap,
            pharmcat_dir=release,
            alignment=bam,
            alignment_reference=grch38_chrx_fasta,
            outdir=tmp_path / "out_vcf_fallback",
            confidence_depth=(10.0, 20.0),
        )
    )
    gts_vcf_fallback = _seen_genotypes(release)
    assert gts_vcf_fallback[("chrX", _G6PD_LOW_HALF_POS)] == "0"
    assert gts_vcf_fallback[("chrX", _G6PD_HIGH_POS)] == "0"
    assert gts_vcf_fallback[("chrX", _PAR1_REF_POS)] == "0/0"

    # 2b. Fallback also works when the haploid non-PAR chrX variant lies outside G6PD.
    vcf_outside_g6pd = _chrx_vcf(
        tmp_path / "male_outside_g6pd.vcf.gz",
        "chrX\t100000000\t.\tA\tG\t.\tPASS\t.\tGT\t1\n",
    )
    api.health.pgx(
        api.HealthPgxParams(
            vcf_input=vcf_outside_g6pd,
            pharmcat_dir=release,
            alignment=bam,
            alignment_reference=grch38_chrx_fasta,
            outdir=tmp_path / "out_vcf_outside_fallback",
            confidence_depth=(10.0, 20.0),
        )
    )
    gts_outside = _seen_genotypes(release)
    assert gts_outside[("chrX", _G6PD_LOW_HALF_POS)] == "0"
    assert gts_outside[("chrX", _G6PD_HIGH_POS)] == "0"
    assert gts_outside[("chrX", _PAR1_REF_POS)] == "0/0"

    # 3. Workspace sex override on the alignment resolves male ploidy even with no chrX variants.
    ws_dir = tmp_path / "workspace_sample"
    ws_dir.mkdir()
    ws_bam = _write_chrx_bam(ws_dir / "targeted.bam", sex_profile="unknown")
    SampleWorkspace(ws_dir).set_overrides({"sex": "Male"}, file=ws_bam)
    api.health.pgx(
        api.HealthPgxParams(
            vcf_input=vcf_empty,
            pharmcat_dir=release,
            alignment=ws_bam,
            alignment_reference=grch38_chrx_fasta,
            outdir=tmp_path / "out_ws_override",
            confidence_depth=(10.0, 20.0),
        )
    )
    gts_override = _seen_genotypes(release)
    assert gts_override[("chrX", _G6PD_LOW_HALF_POS)] == "0"
    assert gts_override[("chrX", _G6PD_HIGH_POS)] == "0"
    assert gts_override[("chrX", _PAR1_REF_POS)] == "0/0"
    assert gts_override[("chrX", _PAR2_REF_POS)] == "0/0"


def test_2633_dfasta_male_female_and_unknown_chrx_ploidy(
    tmp_path: Path, grch38_chrx_fasta: Path, pharmcat_env: None
) -> None:
    """dFASTA PGx emits haploid 0/1 on male G6PD, diploid on PARs & female, and withholds unknown sex."""
    release = _make_chrx_release(tmp_path / "pharmcat", grch38_chrx_fasta)
    chr1_seq = "ACGT" * 100
    par1_seq = list("A" * 200)
    par1_seq[_PAR1_HET_POS - 100_001] = "R"  # het A/G inside PAR1 (valid in males too)
    par2_seq = "A" * 200

    # 1. Male dFASTA (chrY called, non-PAR G6PD has ref + hom-alt G at _G6PD_VAR_POS)
    male_g6pd = list("A" * 210)
    male_g6pd[_G6PD_VAR_POS - 154_531_391] = "G"
    male_dfna = _write_indexed_dfna(
        tmp_path / "male.dfna.gz",
        {
            "chr1": chr1_seq,
            "chrX:100001-100200": "".join(par1_seq),
            "chrX:154531391-154531600": "".join(male_g6pd),
            "chrX:155800001-155800200": par2_seq,
            "chrY:2781480-2781679": "A" * 200,
        },
        sample="MALE_DFNA",
    )
    api.health.pgx(
        api.HealthPgxParams(
            vcf_input=male_dfna,
            pharmcat_dir=release,
            outdir=tmp_path / "out_dfna_male",
        )
    )
    male_gts = _seen_genotypes(release)
    assert male_gts[("chr1", 110)] == "0/0"
    assert male_gts[("chrX", _PAR1_REF_POS)] == "0/0"
    assert male_gts[("chrX", _PAR1_HET_POS)] == "0/1"
    assert male_gts[("chrX", _G6PD_LOW_HALF_POS)] == "0"
    assert male_gts[("chrX", _G6PD_HIGH_POS)] == "0"
    assert male_gts[("chrX", _G6PD_VAR_POS)] == "1"
    assert male_gts[("chrX", _PAR2_REF_POS)] == "0/0"

    # 2. Female dFASTA (chrY all N, non-PAR G6PD carries het R)
    female_g6pd = list("A" * 210)
    female_g6pd[_G6PD_VAR_POS - 154_531_391] = "R"
    female_dfna = _write_indexed_dfna(
        tmp_path / "female.dfna.gz",
        {
            "chr1": chr1_seq,
            "chrX:100001-100200": "".join(par1_seq),
            "chrX:154531391-154531600": "".join(female_g6pd),
            "chrX:155800001-155800200": par2_seq,
            "chrY:2781480-2781679": "N" * 200,
        },
        sample="FEMALE_DFNA",
    )
    api.health.pgx(
        api.HealthPgxParams(
            vcf_input=female_dfna,
            pharmcat_dir=release,
            outdir=tmp_path / "out_dfna_female",
        )
    )
    female_gts = _seen_genotypes(release)
    assert female_gts[("chr1", 110)] == "0/0"
    assert female_gts[("chrX", _PAR1_REF_POS)] == "0/0"
    assert female_gts[("chrX", _G6PD_LOW_HALF_POS)] == "0/0"
    assert female_gts[("chrX", _G6PD_HIGH_POS)] == "0/0"
    assert female_gts[("chrX", _G6PD_VAR_POS)] == "0/1"
    assert female_gts[("chrX", _PAR2_REF_POS)] == "0/0"

    # 3. Unknown-sex dFASTA (no chrY, no non-PAR het): withhold non-PAR chrX, never emit 0/0.
    unknown_dir = tmp_path / "unknown_dfna_ws"
    unknown_dir.mkdir()
    unknown_dfna = _write_indexed_dfna(
        unknown_dir / "unknown.dfna.gz",
        {
            "chr1": chr1_seq,
            "chrX:100001-100200": "".join(par1_seq),
            "chrX:154531391-154531600": "A" * 210,
            "chrX:155800001-155800200": par2_seq,
        },
        sample="UNKNOWN_DFNA",
    )
    res_unknown = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=unknown_dfna,
            pharmcat_dir=release,
            outdir=tmp_path / "out_dfna_unknown",
        )
    )
    unknown_gts = _seen_genotypes(release)
    assert any(w.code == "pgx_chrx_sex_unknown" for w in res_unknown.warnings)
    assert unknown_gts[("chr1", 110)] == "0/0"
    assert unknown_gts[("chrX", _PAR1_REF_POS)] == "0/0"
    assert unknown_gts[("chrX", _PAR2_REF_POS)] == "0/0"
    assert ("chrX", _G6PD_HIGH_POS) not in unknown_gts
    assert ("chrX", _G6PD_LOW_HALF_POS) not in unknown_gts

    # 4. Workspace sex override resolves male haploid ploidy on the same chrX-only dFASTA.
    SampleWorkspace(unknown_dir).set_overrides({"sex": "Male"}, file=unknown_dfna)
    api.health.pgx(
        api.HealthPgxParams(
            vcf_input=unknown_dfna,
            pharmcat_dir=release,
            outdir=tmp_path / "out_dfna_override",
        )
    )
    override_gts = _seen_genotypes(release)
    assert override_gts[("chrX", _G6PD_LOW_HALF_POS)] == "0"
    assert override_gts[("chrX", _G6PD_HIGH_POS)] == "0"
    assert override_gts[("chrX", _PAR1_REF_POS)] == "0/0"
    assert override_gts[("chrX", _PAR2_REF_POS)] == "0/0"

    # 5. A BED interval straddling PAR1/non-PAR splits into diploid PAR1 and haploid non-PAR.
    from wgsextract_cli.core.raw.dfasta_evidence import extract_dfasta_pgx_gvcf

    straddle_dfna = _write_indexed_dfna(
        tmp_path / "straddle_male.dfna.gz",
        {
            "chrX:2781470-2781490": "A" * 21,
            "chrY:2781480-2781679": "A" * 200,
        },
        sample="STRADDLE_MALE",
    )
    straddle_bed = tmp_path / "straddle.bed"
    straddle_bed.write_text("chrX\t2781469\t2781490\tPAR1_BORDER\n", encoding="utf-8")
    straddle_gvcf, _ = extract_dfasta_pgx_gvcf(
        straddle_dfna,
        grch38_chrx_fasta,
        straddle_bed,
        tmp_path / "straddle.g.vcf.gz",
    )
    straddle_rows = [line.split("\t") for line in _view(straddle_gvcf, "-H")]
    by_start = {int(row[1]): (row[7], row[9]) for row in straddle_rows}
    assert by_start[2_781_470] == ("END=2781479", "0/0")
    assert by_start[2_781_480] == ("END=2781490", "0")


@pytest.mark.parametrize(
    ("x_len", "par1_end", "nonpar_start", "nonpar_end", "par2_start"),
    [
        (155_270_560, 2_699_520, 2_699_521, 154_931_043, 154_931_044),  # GRCh37
        (156_040_895, 2_781_479, 2_781_480, 155_701_382, 155_701_383),  # GRCh38
        (154_259_566, 2_394_410, 2_394_411, 153_925_834, 153_925_835),  # T2T-CHM13v2.0
    ],
)
def test_2633_chrx_par_bounds_across_grch37_grch38_and_t2t(
    x_len: int,
    par1_end: int,
    nonpar_start: int,
    nonpar_end: int,
    par2_start: int,
) -> None:
    """PAR1/PAR2 vs non-PAR ploidy boundaries are exact across GRCh37, GRCh38, and T2T."""
    from wgsextract_cli.core.sample_ploidy import (
        expected_chrx_ploidy,
        split_chrx_interval_by_par,
    )

    for chrom in ("chrX", "X"):
        # PAR1 and PAR2 are diploid for Male, Female, and Unknown.
        for par_pos in (par1_end, par2_start):
            assert expected_chrx_ploidy(chrom, par_pos, x_len, "Male") == 2
            assert expected_chrx_ploidy(chrom, par_pos, x_len, "Female") == 2
            assert expected_chrx_ploidy(chrom, par_pos, x_len, None) == 2
        # Non-PAR is haploid for Male, diploid for Female, None for Unknown.
        for np_pos in (nonpar_start, nonpar_end):
            assert expected_chrx_ploidy(chrom, np_pos, x_len, "Male") == 1
            assert expected_chrx_ploidy(chrom, np_pos, x_len, "Female") == 2
            assert expected_chrx_ploidy(chrom, np_pos, x_len, None) is None

        # Interval straddling PAR1 -> non-PAR -> PAR2 splits cleanly at exact bounds.
        assert split_chrx_interval_by_par(
            chrom, par1_end - 10, par2_start + 10, x_len
        ) == [
            (par1_end - 10, par1_end, False),
            (nonpar_start, nonpar_end, True),
            (par2_start, par2_start + 10, False),
        ]

    # Unknown chrX assembly length: Female stays diploid, Male/Unknown refuse to guess.
    assert expected_chrx_ploidy("chrX", 50_000, 1_000_000, "Female") == 2
    assert expected_chrx_ploidy("chrX", 50_000, 1_000_000, "Male") is None
    assert expected_chrx_ploidy("chrX", 50_000, 1_000_000, None) is None
    assert split_chrx_interval_by_par("chrX", 1, 100, 1_000_000) == [(1, 100, None)]
