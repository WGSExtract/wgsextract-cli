"""Regression tests for #2755 (CLI-4 & CLI-5): unified build resolution and header checks."""

from __future__ import annotations

import gzip
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import bgzip_index, needs_htslib, sam_to_bam, write_fasta
from wgsextract_cli import api
from wgsextract_cli.commands.ancestry import admixture
from wgsextract_cli.commands.reads import _poz as _extract_poz
from wgsextract_cli.core import builds
from wgsextract_cli.core.mygenomes import facts as mygenomes_facts
from wgsextract_cli.core.raw.dfasta_ancestry import extract_dfasta_admixture_dosages
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.variant_files import calculate_bam_md5
from wgsextract_cli.ydna.yleaf_native import analysis as yleaf_analysis
from wgsextract_cli.ydna.ystr import analysis as ystr_analysis


def _write_hg38_only_library(root: Path) -> Path:
    """Create a reference library containing only an indexed hg38 FASTA."""
    genomes = root / "genomes"
    genomes.mkdir(parents=True, exist_ok=True)
    fasta = genomes / "hs38.fa.gz"
    fasta.write_text(">chr1\nACGT\n>chrY\nACGT\n", encoding="utf-8")
    Path(f"{fasta}.fai").write_text(
        "chr1\t248956422\t6\t4\t5\nchrY\t57227415\t17\t4\t5\n",
        encoding="utf-8",
    )
    return root


def _write_vcf(
    path: Path, contigs: dict[str, int], *, extra_header: str = "", body: str = ""
) -> str:
    raw = path.with_suffix("") if path.name.endswith(".gz") else path
    lines = [
        "##fileformat=VCFv4.2",
        *(f"##contig=<ID={name},length={length}>" for name, length in contigs.items()),
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
    ]
    if extra_header:
        lines.append(extra_header.rstrip("\n"))
    lines.append("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSAMPLE")
    if body:
        lines.append(body.rstrip("\n"))
    raw.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return bgzip_index(raw) if path.name.endswith(".gz") else str(raw)


def _y_only_hg19_bam(path: Path) -> str:
    seq = "A" * 50
    qual = "I" * 50
    return sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chrY\tLN:59373566",
            f"r1\t0\tchrY\t1000\t60\t50M\t*\t0\t0\t{seq}\t{qual}",
        ],
        path,
    )


def _unknown_build_bam(path: Path) -> str:
    seq = "A" * 50
    qual = "I" * 50
    return sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chrY\tLN:123456",
            f"r1\t0\tchrY\t1000\t60\t50M\t*\t0\t0\t{seq}\t{qual}",
        ],
        path,
    )


def _hg19_bam(path: Path) -> str:
    seq = "A" * 50
    qual = "I" * 50
    return sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:249250621",
            "@SQ\tSN:chrY\tLN:59373566",
            f"r1\t0\tchrY\t1000\t60\t50M\t*\t0\t0\t{seq}\t{qual}",
        ],
        path,
    )


class _SentinelStop(WGSExtractError):
    """Stop command execution once the resolved build has been captured."""


class _UnexpectedSiteReference:
    """Fails the test if a command reaches site loading with a contradictory build."""

    def sites(self, build: str) -> Any:
        pytest.fail(f"Unexpectedly loaded sites for build={build!r}")


@needs_htslib
def test_y_only_hg19_bam_against_hg38_only_library_resolves_to_hg19(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib_dir = _write_hg38_only_library(tmp_path / "lib")
    bam = _y_only_hg19_bam(tmp_path / "sample.bam")

    lib = ReferenceLibrary(
        lib_dir, calculate_bam_md5(bam), skip_full_search=True, input_path=bam
    )
    assert lib.confirmed_build == "hg19"
    assert lib.build == "hg19"
    assert lib.fasta is None

    seen_y: list[str] = []

    def capture_yleaf(*_args: Any, build: str, **_kwargs: Any) -> Path:
        seen_y.append(build)
        raise _SentinelStop("captured")

    monkeypatch.setattr(yleaf_analysis, "analyze", capture_yleaf)
    with pytest.raises(_SentinelStop):
        run_wgsextract("lineage", "y", "--input", bam, "--ref", str(lib_dir), "--force")
    assert seen_y == ["hg19"]

    seen_ystr: list[str] = []

    def capture_ystr(*_args: Any, build: str, **_kwargs: Any) -> tuple[list[Any], Path]:
        seen_ystr.append(build)
        raise _SentinelStop("captured")

    monkeypatch.setattr(ystr_analysis, "analyze", capture_ystr)
    with pytest.raises(_SentinelStop):
        run_wgsextract(
            "lineage", "y-str", "--input", bam, "--ref", str(lib_dir), "--force"
        )
    assert seen_ystr == ["hg19"]


@needs_htslib
def test_unrecognised_build_bam_against_hg38_only_library_refuses_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib_dir = _write_hg38_only_library(tmp_path / "lib")
    bam = _unknown_build_bam(tmp_path / "unknown.bam")

    lib = ReferenceLibrary(
        lib_dir, calculate_bam_md5(bam), skip_full_search=True, input_path=bam
    )
    assert lib.confirmed_build is None
    assert lib.build is None

    def fail_if_called(*_args: Any, build: str, **_kwargs: Any) -> Any:
        pytest.fail(
            f"Must refuse unknown build instead of running with build={build!r}"
        )

    monkeypatch.setattr(yleaf_analysis, "analyze", fail_if_called)
    with pytest.raises(UsageError, match="--build"):
        run_wgsextract("lineage", "y", "--input", bam, "--ref", str(lib_dir), "--force")

    monkeypatch.setattr(ystr_analysis, "analyze", fail_if_called)
    with pytest.raises(UsageError, match="--build"):
        run_wgsextract(
            "lineage", "y-str", "--input", bam, "--ref", str(lib_dir), "--force"
        )


@needs_htslib
def test_unrecognised_build_vcf_against_hg38_only_library_refuses_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib_dir = _write_hg38_only_library(tmp_path / "lib")
    vcf = _write_vcf(
        tmp_path / "unknown.vcf.gz",
        {"chrY": 123456},
        body="chrY\t100\t.\tG\tA\t50\tPASS\t.\tGT\t1\n",
    )

    lib = ReferenceLibrary(lib_dir, None, skip_full_search=True, input_path=vcf)
    assert lib.confirmed_build is None
    assert lib.build is None

    def fail_if_called(*_args: Any, build: str, **_kwargs: Any) -> Any:
        pytest.fail(
            f"Must refuse unknown build instead of running with build={build!r}"
        )

    monkeypatch.setattr(yleaf_analysis, "analyze", fail_if_called)
    with pytest.raises(UsageError, match="--build"):
        run_wgsextract(
            "lineage",
            "y",
            "--input",
            vcf,
            "--ref",
            str(lib_dir),
            "--no-ref-inference",
            "--force",
        )


@needs_htslib
def test_contradictory_build_override_raises_usage_error_in_lineage_y(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bam = _hg19_bam(tmp_path / "hg19.bam")
    vcf = _write_vcf(
        tmp_path / "hg19.vcf.gz",
        {"chr1": 249250621, "chrY": 59373566},
        body="chrY\t7000000\t.\tG\tA\t50\tPASS\t.\tGT\t1\n",
    )

    def fail_if_called(*_args: Any, build: str, **_kwargs: Any) -> Any:
        pytest.fail(
            f"Must refuse contradictory --build instead of running build={build!r}"
        )

    monkeypatch.setattr(yleaf_analysis, "analyze", fail_if_called)

    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        run_wgsextract("lineage", "y", "--input", bam, "--build", "hg38", "--force")

    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        run_wgsextract(
            "lineage",
            "y",
            "--input",
            vcf,
            "--build",
            "hg38",
            "--no-ref-inference",
            "--force",
        )


@needs_htslib
def test_contradictory_build_override_raises_usage_error_in_lineage_ystr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bam = _y_only_hg19_bam(tmp_path / "hg19_y.bam")

    def fail_if_called(*_args: Any, build: str, **_kwargs: Any) -> Any:
        pytest.fail(
            f"Must refuse contradictory --build instead of running build={build!r}"
        )

    monkeypatch.setattr(ystr_analysis, "analyze", fail_if_called)

    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        run_wgsextract("lineage", "y-str", "--input", bam, "--build", "hg38", "--force")


@needs_htslib
def test_contradictory_build_override_raises_usage_error_in_ancestry_admixture(
    tmp_path: Path,
) -> None:
    vcf = _write_vcf(
        tmp_path / "hg19.vcf.gz",
        {"chr1": 249250621},
        body="chr1\t1000\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n",
    )
    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        admixture.vcf_genotypes(
            vcf,
            _UnexpectedSiteReference(),  # type: ignore[arg-type]
            tmp_path,
            build="hg38",
        )

    bam = _hg19_bam(tmp_path / "hg19.bam")
    fasta = write_fasta(tmp_path / "hg19.fa", {"chr1": "A" * 100, "chrY": "A" * 100})
    params = api.AncestryAdmixtureParams(
        input=Path(bam),
        ref=Path(fasta),
        outdir=tmp_path / "out",
        build="hg38",
    )
    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        admixture._alignment_genotypes(
            params,
            _UnexpectedSiteReference(),  # type: ignore[arg-type]
            tmp_path,
        )


def test_centralized_chry_length_table_and_resolve_build_contracts(
    tmp_path: Path,
) -> None:
    # Authoritative chrY table covers GRCh37/hg19, GRCh38/hg38, T2T-CHM13v2.0, and hg18.
    assert builds.CHRY_LENGTH_BUILDS == {
        59_373_566: "hg19",
        57_227_415: "hg38",
        62_460_029: "t2t",
        57_772_954: "hg18",
    }
    assert ystr_analysis.Y_LENGTH_BUILDS is builds.CHRY_LENGTH_BUILDS

    # Unified conflict rules across _extract_poz, ystr.analysis, and mygenomes.facts.
    inconsistent = {"chr1": 248_956_422, "chrY": 59_373_566}
    assert _extract_poz.y_build(inconsistent, "chrY") is None
    assert ystr_analysis.header_build(inconsistent) is None

    conflict_vcf = tmp_path / "conflict.vcf"
    conflict_vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=248956422>\n"
        "##contig=<ID=chrY,length=59373566>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )
    assert mygenomes_facts.file_facts(conflict_vcf, "vcf").get("build") is None

    # Explicit evidence order: MD5 signature -> contig lengths -> header metadata -> unknown.
    # 1. Sequence dictionary MD5 beats misleading metadata.
    assert (
        builds.resolve_build(
            None,
            {"chr1": 1000},
            signature="c9ef5f042a951d511567dd4ea9bd126e",  # hs38
            header="##reference=hg19.fa\n",
        )
        == "hg38"
    )
    # 2. Contig length (chr1 or chrY) beats misleading header reference metadata.
    assert (
        builds.resolve_build(
            None,
            {"chrY": 59_373_566},
            header="##reference=hg38.fa\n",
        )
        == "hg19"
    )
    assert builds.resolve_build(None, {"chrY": 57_772_954}) == "hg18"
    # 3. Header assembly/reference metadata resolves when lengths are absent/unknown.
    assert (
        builds.resolve_build(
            None,
            {"chrY": 1000},
            header="##reference=file:///refs/GRCh37.fa.gz\n",
        )
        == "hg19"
    )
    # 4. Unknown stays None (or raises UsageError when require=True).
    assert builds.resolve_build(None, {"chrY": 1000}) is None
    with pytest.raises(UsageError, match="--build"):
        builds.resolve_build(None, {"chrY": 1000}, require=True)

    # Contradictory override raises UsageError naming both builds.
    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        builds.resolve_build("hg38", {"chrY": 59_373_566})
    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg18|hg18.*hg38)"):
        builds.resolve_build("hg38", {"chrY": 57_772_954})
    # Inconsistent chr1 vs chrY raises UsageError.
    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        builds.resolve_build(None, inconsistent)


@needs_htslib
def test_admixture_alignment_checks_header_assembly_tag(tmp_path: Path) -> None:
    """A chr2-only BAM declaring AS:GRCh37 must reject contradictory --build hg38."""
    seq = "A" * 50
    qual = "I" * 50
    bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr2\tLN:243199373\tAS:GRCh37",
            f"r1\t0\tchr2\t100\t60\t50M\t*\t0\t0\t{seq}\t{qual}",
        ],
        tmp_path / "chr2_only.bam",
    )
    fasta = write_fasta(tmp_path / "ref.fa", {"chr2": "A" * 200})
    params = api.AncestryAdmixtureParams(
        input=Path(bam),
        ref=Path(fasta),
        outdir=tmp_path / "out",
        build="hg38",
    )
    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        admixture._alignment_genotypes(
            params,
            _UnexpectedSiteReference(),  # type: ignore[arg-type]
            tmp_path,
        )


@needs_htslib
def test_roh_checks_lengthless_vcf_reference_and_rejects_mixed_autosomes(
    tmp_path: Path,
) -> None:
    """ancestry roh rejects contradictory ##reference on lengthless VCFs and mixed-build autosomes."""
    lengthless = _write_vcf(
        tmp_path / "lengthless.vcf.gz",
        {},
        extra_header="##reference=file:///refs/GRCh37.fa",
        body="chr1\t1000\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n",
    )
    af = tmp_path / "af.tsv"
    af.write_text("chr1\t1000\tA,G\t0.25\n", encoding="utf-8")

    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        run_wgsextract(
            "ancestry",
            "roh",
            "--input",
            lengthless,
            "--af-file",
            str(af),
            "--build",
            "hg38",
        )

    mixed = _write_vcf(
        tmp_path / "mixed.vcf.gz",
        {"chr1": 249_250_621, "chr2": 242_193_529},
        body="chr1\t1000\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n",
    )
    with pytest.raises(UsageError, match=r"(?s)(hg19.*hg38|hg38.*hg19)"):
        run_wgsextract("ancestry", "roh", "--input", mixed, "--af-file", str(af))
    with pytest.raises(UsageError, match=r"(?s)(hg19.*hg38|hg38.*hg19)"):
        run_wgsextract(
            "ancestry",
            "roh",
            "--input",
            mixed,
            "--af-file",
            str(af),
            "--build",
            "hg19",
        )

    # Alias collision under the same normalized autosome (chr1=hg19 followed by 1=hg38).
    alias_conflict = _write_vcf(
        tmp_path / "alias_conflict.vcf.gz",
        {"chr1": 249_250_621, "1": 248_956_422},
        body="chr1\t1000\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n",
    )
    with pytest.raises(UsageError, match=r"(?s)(hg19.*hg38|hg38.*hg19)"):
        run_wgsextract(
            "ancestry", "roh", "--input", alias_conflict, "--af-file", str(af)
        )
    with pytest.raises(UsageError, match=r"(?s)(hg19.*hg38|hg38.*hg19)"):
        run_wgsextract(
            "ancestry",
            "roh",
            "--input",
            alias_conflict,
            "--af-file",
            str(af),
            "--build",
            "hg38",
        )


@needs_htslib
def test_yprivate_rejects_contradictory_build_from_chr1_when_y_length_absent(
    tmp_path: Path,
) -> None:
    """A VCF with hg19 chr1 length and Y records (no declared chrY length) rejects --build hg38."""
    vcf = _write_vcf(
        tmp_path / "no_y_len.vcf.gz",
        {"chr1": 249_250_621},
        extra_header='##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allelic depths">',
        body="chrY\t1000\t.\tG\tA\t50\tPASS\t.\tGT:AD\t1:0,20\n",
    )
    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        run_wgsextract(
            "lineage", "y-private", "--input", vcf, "--build", "hg38", "--force"
        )


@needs_htslib
def test_single_fasta_library_body_match_does_not_guess_or_veto_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A headerless VCF matching shared sites in an hg38-only library must stay unknown and allow --build hg19."""
    lib_dir = tmp_path / "lib"
    genomes = lib_dir / "genomes"
    genomes.mkdir(parents=True)
    # Real indexed FASTA so samtools faidx succeeds for all shared SNV sites.
    hg38_fa = write_fasta(genomes / "hs38.fa", {"chr1": "A" * 500, "chrY": "A" * 500})
    Path(f"{hg38_fa}.fai").write_text(
        "chr1\t248956422\t6\t500\t501\nchrY\t57227415\t513\t500\t501\n",
        encoding="utf-8",
    )
    records = "\n".join(
        f"chrY\t{100 + i}\t.\tA\tG\t50\tPASS\t.\tGT\t1" for i in range(12)
    )
    vcf = _write_vcf(tmp_path / "shared_sites.vcf.gz", {}, body=records)

    lib = ReferenceLibrary(lib_dir, None, skip_full_search=True, input_path=vcf)
    assert lib.confirmed_build is None
    assert lib.build is None

    def fail_if_called(*_args: Any, build: str, **_kwargs: Any) -> Any:
        pytest.fail(
            f"Single-FASTA body guess must not supply build={build!r} without --build"
        )

    monkeypatch.setattr(yleaf_analysis, "analyze", fail_if_called)
    with pytest.raises(UsageError, match="--build"):
        run_wgsextract(
            "lineage",
            "y",
            "--input",
            vcf,
            "--ref",
            str(lib_dir),
            "--no-ref-inference",
            "--force",
        )

    seen: list[str] = []

    def capture(*_args: Any, build: str, **_kwargs: Any) -> Path:
        seen.append(build)
        raise _SentinelStop("captured")

    monkeypatch.setattr(yleaf_analysis, "analyze", capture)
    with pytest.raises(_SentinelStop):
        run_wgsextract(
            "lineage",
            "y",
            "--input",
            vcf,
            "--ref",
            str(lib_dir),
            "--build",
            "hg19",
            "--no-ref-inference",
            "--force",
        )
    assert seen == ["hg19"]


@needs_htslib
def test_dfasta_uses_fai_without_gzi_and_header_ln_for_build_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compressed dFASTA with .fai (no .gzi) and unindexed dFASTA with LN tag veto contradictory --build."""

    def fail_if_called(*_args: Any, build: str, **_kwargs: Any) -> Any:
        pytest.fail(f"Must reject contradictory --build instead of running {build!r}")

    monkeypatch.setattr(yleaf_analysis, "analyze", fail_if_called)

    # 1. Compressed .dfna.gz with .fai (hg19 chrY / hg19 chr1) and no .gzi -> reader.indexed is False.
    dfna_gz = tmp_path / "y_hg19.dfna.gz"
    dfna_gz.write_bytes(
        gzip.compress(b">chrY [format=wgse-diploid-fasta/1]\n" + b"A" * 100 + b"\n")
    )
    Path(f"{dfna_gz}.fai").write_text(
        "chrY\t59373566\t35\t100\t101\n", encoding="utf-8"
    )
    roh_dfna_gz = tmp_path / "chr1_hg19.dfna.gz"
    roh_dfna_gz.write_bytes(
        gzip.compress(b">chr1 [format=wgse-diploid-fasta/1]\n" + b"A" * 100 + b"\n")
    )
    Path(f"{roh_dfna_gz}.fai").write_text(
        "chr1\t249250621\t35\t100\t101\n", encoding="utf-8"
    )
    af = tmp_path / "af.tsv"
    af.write_text("chr1\t100\tA,G\t0.25\n", encoding="utf-8")

    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        run_wgsextract(
            "lineage", "y", "--input", str(dfna_gz), "--build", "hg38", "--force"
        )
    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        run_wgsextract(
            "lineage",
            "y-private",
            "--input",
            str(dfna_gz),
            "--build",
            "hg38",
            "--force",
        )
    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        run_wgsextract(
            "ancestry",
            "roh",
            "--input",
            str(roh_dfna_gz),
            "--af-file",
            str(af),
            "--build",
            "hg38",
        )
    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        extract_dfasta_admixture_dosages(
            dfna_gz,
            _UnexpectedSiteReference(),  # type: ignore[arg-type]
            build_override="hg38",
        )

    # 2. Unindexed .dfna with no .fai, carrying hg19 length in first-header LN tag.
    dfna_ln = tmp_path / "y_hg19_ln.dfna"
    dfna_ln.write_text(
        ">chrY [format=wgse-diploid-fasta/1] [LN=59373566]\n" + "A" * 100 + "\n",
        encoding="utf-8",
    )
    roh_dfna_ln = tmp_path / "chr1_hg19_ln.dfna"
    roh_dfna_ln.write_text(
        ">chr1 [format=wgse-diploid-fasta/1] [LN=249250621]\n" + "A" * 100 + "\n",
        encoding="utf-8",
    )

    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        run_wgsextract(
            "lineage", "y", "--input", str(dfna_ln), "--build", "hg38", "--force"
        )
    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        run_wgsextract(
            "lineage",
            "y-private",
            "--input",
            str(dfna_ln),
            "--build",
            "hg38",
            "--force",
        )
    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        run_wgsextract(
            "ancestry",
            "roh",
            "--input",
            str(roh_dfna_ln),
            "--af-file",
            str(af),
            "--build",
            "hg38",
        )
    with pytest.raises(UsageError, match=r"(?s)(hg38.*hg19|hg19.*hg38)"):
        extract_dfasta_admixture_dosages(
            dfna_ln,
            _UnexpectedSiteReference(),  # type: ignore[arg-type]
            build_override="hg38",
        )


@needs_htslib
def test_single_build_dbsnp_sqlite_does_not_guess_or_veto_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single-build hg38 dbSNP SQLite index must not supply required build or veto --build hg19."""
    from wgsextract_cli.core.vcf_reference import identify_vcf_reference

    lib_dir = tmp_path / "lib"
    downloads = lib_dir / "downloads"
    downloads.mkdir(parents=True)
    db = downloads / "dbsnp_common_hg38.rsid.sqlite"
    conn = sqlite3.connect(db)
    try:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE chroms (cid INTEGER PRIMARY KEY, name TEXT)")
        conn.execute(
            "CREATE TABLE rsids (rsid INTEGER PRIMARY KEY, cid INTEGER, pos INTEGER)"
        )
        conn.execute("INSERT INTO chroms VALUES (1, 'Y')")
        for offset in range(1, 5):
            conn.execute(
                "INSERT INTO rsids VALUES (?, 1, ?)", (9_990_000 + offset, 100 + offset)
            )
        conn.commit()
    finally:
        conn.close()

    records = "\n".join(
        f"chrY\t{100 + i}\trs{9_990_000 + i}\tA\tG\t50\tPASS\t.\tGT\t1"
        for i in range(1, 5)
    )
    vcf = _write_vcf(tmp_path / "dbsnp_only.vcf.gz", {}, body=records)

    # Permissive informational detection still works.
    assert identify_vcf_reference(vcf, ref_lib_dir=str(lib_dir)).build == "hg38"

    def fail_if_called(*_args: Any, build: str, **_kwargs: Any) -> Any:
        pytest.fail(
            f"Single-build dbSNP guess must not supply build={build!r} without --build"
        )

    monkeypatch.setattr(yleaf_analysis, "analyze", fail_if_called)
    with pytest.raises(UsageError, match="--build"):
        run_wgsextract(
            "lineage",
            "y",
            "--input",
            vcf,
            "--ref",
            str(lib_dir),
            "--no-ref-inference",
            "--force",
        )

    seen: list[str] = []

    def capture(*_args: Any, build: str, **_kwargs: Any) -> Path:
        seen.append(build)
        raise _SentinelStop("captured")

    monkeypatch.setattr(yleaf_analysis, "analyze", capture)
    with pytest.raises(_SentinelStop):
        run_wgsextract(
            "lineage",
            "y",
            "--input",
            vcf,
            "--ref",
            str(lib_dir),
            "--build",
            "hg19",
            "--no-ref-inference",
            "--force",
        )
    assert seen == ["hg19"]

    # Asymmetric coverage across both dbSNP indexes: both builds match all 3
    # shared rsIDs, while hg19 misses 1 extra site absent from hg38 (3/3 vs 3/4).
    # Shared-site margin is 0.0 -> strict mode must return None.
    asym_lib = tmp_path / "asym_lib"
    asym_downloads = asym_lib / "downloads"
    asym_downloads.mkdir(parents=True)
    for build_name, rows in (
        ("hg38", [(9_990_001, 101), (9_990_002, 102), (9_990_003, 103)]),
        (
            "hg19",
            [
                (9_990_001, 101),
                (9_990_002, 102),
                (9_990_003, 103),
                (9_990_004, 999),  # mismatch on site absent from hg38
            ],
        ),
    ):
        db_conn = sqlite3.connect(
            asym_downloads / f"dbsnp_common_{build_name}.rsid.sqlite"
        )
        try:
            db_conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            db_conn.execute("CREATE TABLE chroms (cid INTEGER PRIMARY KEY, name TEXT)")
            db_conn.execute(
                "CREATE TABLE rsids (rsid INTEGER PRIMARY KEY, cid INTEGER, pos INTEGER)"
            )
            db_conn.execute("INSERT INTO chroms VALUES (1, 'Y')")
            for rsid_num, pos in rows:
                db_conn.execute("INSERT INTO rsids VALUES (?, 1, ?)", (rsid_num, pos))
            db_conn.commit()
        finally:
            db_conn.close()

    assert (
        identify_vcf_reference(
            vcf, ref_lib_dir=str(asym_lib), require_ref_competitor=True
        ).build
        is None
    )
    assert identify_vcf_reference(vcf, ref_lib_dir=str(asym_lib)).build == "hg38"

    # (a) 3 VCF records repeating the SAME single rsID count as 1 distinct rsID -> strict returns None.
    dup_lib = tmp_path / "dup_lib"
    dup_downloads = dup_lib / "downloads"
    dup_downloads.mkdir(parents=True)
    for build_name, pos in (("hg38", 101), ("hg19", 999)):
        db_conn = sqlite3.connect(
            dup_downloads / f"dbsnp_common_{build_name}.rsid.sqlite"
        )
        try:
            db_conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            db_conn.execute("CREATE TABLE chroms (cid INTEGER PRIMARY KEY, name TEXT)")
            db_conn.execute(
                "CREATE TABLE rsids (rsid INTEGER PRIMARY KEY, cid INTEGER, pos INTEGER)"
            )
            db_conn.execute("INSERT INTO chroms VALUES (1, 'Y')")
            db_conn.execute("INSERT INTO rsids VALUES (9990001, 1, ?)", (pos,))
            db_conn.commit()
        finally:
            db_conn.close()
    dup_vcf = _write_vcf(
        tmp_path / "dup_rsid.vcf.gz",
        {},
        body="\n".join(
            "chrY\t101\trs9990001\tA\tG\t50\tPASS\t.\tGT\t1" for _ in range(3)
        ),
    )
    assert (
        identify_vcf_reference(
            dup_vcf, ref_lib_dir=str(dup_lib), require_ref_competitor=True
        ).build
        is None
    )

    # (b) 4/4 vs 3/4 shared rsIDs + 1 extra unshared hg19 hit (overall 4/4 vs 4/5 = 0.20 gap,
    # but shared-site gap is 1.00 - 0.75 = 0.25) -> strict returns "hg38".
    shared_win_lib = tmp_path / "shared_win_lib"
    shared_win_downloads = shared_win_lib / "downloads"
    shared_win_downloads.mkdir(parents=True)
    for build_name, rows in (
        (
            "hg38",
            [
                (9_990_001, 101),
                (9_990_002, 102),
                (9_990_003, 103),
                (9_990_004, 104),
            ],
        ),
        (
            "hg19",
            [
                (9_990_001, 101),
                (9_990_002, 102),
                (9_990_003, 103),
                (9_990_004, 999),  # shared miss -> 3/4 on shared sites
                (9_990_005, 105),  # unshared extra hg19 hit
            ],
        ),
    ):
        db_conn = sqlite3.connect(
            shared_win_downloads / f"dbsnp_common_{build_name}.rsid.sqlite"
        )
        try:
            db_conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            db_conn.execute("CREATE TABLE chroms (cid INTEGER PRIMARY KEY, name TEXT)")
            db_conn.execute(
                "CREATE TABLE rsids (rsid INTEGER PRIMARY KEY, cid INTEGER, pos INTEGER)"
            )
            db_conn.execute("INSERT INTO chroms VALUES (1, 'Y')")
            for rsid_num, pos in rows:
                db_conn.execute("INSERT INTO rsids VALUES (?, 1, ?)", (rsid_num, pos))
            db_conn.commit()
        finally:
            db_conn.close()
    shared_win_vcf = _write_vcf(
        tmp_path / "shared_win.vcf.gz",
        {},
        body="\n".join(
            f"chrY\t{100 + i}\trs{9_990_000 + i}\tA\tG\t50\tPASS\t.\tGT\t1"
            for i in range(1, 6)
        ),
    )
    assert (
        identify_vcf_reference(
            shared_win_vcf, ref_lib_dir=str(shared_win_lib), require_ref_competitor=True
        ).build
        == "hg38"
    )


def test_unsupported_recognized_signature_is_preserved_not_treated_as_unknown() -> None:
    """Recognized-but-unsupported dictionary signatures (e.g. THGv27) must trigger contradiction/unsupported errors."""
    thgv27_sig = "8219a5fb530e4ec7963d240fc97876a5"

    assert builds.resolve_build(None, signature=thgv27_sig) == "THGv27"
    with pytest.raises(UsageError, match=r"(?s)(hg38.*THGv27|THGv27.*hg38)"):
        builds.resolve_build("hg38", signature=thgv27_sig)
    with pytest.raises(UsageError, match=r"(?s)(hg38.*THGv27|THGv27.*hg38)"):
        builds.resolve_build(
            "hg38",
            signature=thgv27_sig,
            detected="hg38",
            allowed=("hg38",),
        )
    with pytest.raises(UsageError, match=r"THGv27.*not supported"):
        builds.resolve_build(
            None,
            signature=thgv27_sig,
            detected="hg38",
            allowed=("hg38",),
        )
    with pytest.raises(UsageError, match=r"THGv27.*not supported"):
        builds.resolve_build(
            None,
            signature=thgv27_sig,
            allowed=("hg19", "hg38", "t2t"),
            require=True,
        )


@needs_htslib
def test_conflicting_reference_fasta_lengths_rejected_before_filename_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reference FASTA whose .fai mixes hg19 chr1 and T2T chrY is rejected cleanly."""
    chimeric = tmp_path / "hg38.fa"
    chimeric.write_text(">chr1\nACGT\n>chrY\nACGT\n", encoding="utf-8")
    Path(f"{chimeric}.fai").write_text(
        "chr1\t249250621\t6\t4\t5\nchrY\t62460029\t17\t4\t5\n",
        encoding="utf-8",
    )

    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("Must reject chimeric reference FASTA before running analysis")

    monkeypatch.setattr(yleaf_analysis, "analyze", fail_if_called)
    monkeypatch.setattr(ystr_analysis, "analyze", fail_if_called)

    hg38_vcf = _write_vcf(
        tmp_path / "hg38.vcf.gz",
        {"chrY": 57_227_415},
        body="chrY\t7000000\t.\tG\tA\t50\tPASS\t.\tGT\t1\n",
    )
    with pytest.raises(UsageError, match=r"(?s)(hg19.*t2t|t2t.*hg19)"):
        run_wgsextract(
            "lineage",
            "y",
            "--input",
            hg38_vcf,
            "--ref",
            str(chimeric),
            "--force",
        )

    seq = "A" * 50
    qual = "I" * 50
    hg38_bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chrY\tLN:57227415",
            f"r1\t0\tchrY\t1000\t60\t50M\t*\t0\t0\t{seq}\t{qual}",
        ],
        tmp_path / "hg38.bam",
    )
    with pytest.raises(UsageError, match=r"(?s)(hg19.*t2t|t2t.*hg19)"):
        run_wgsextract(
            "lineage",
            "y-str",
            "--input",
            hg38_bam,
            "--ref",
            str(chimeric),
            "--force",
        )
