"""Regression tests for #2755 (CLI-4 & CLI-5): unified build resolution and header checks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import bgzip_index, needs_htslib, sam_to_bam, write_fasta
from wgsextract_cli import api
from wgsextract_cli.commands import _extract_poz
from wgsextract_cli.commands.ancestry import admixture
from wgsextract_cli.core import builds
from wgsextract_cli.core.mygenomes import facts as mygenomes_facts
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
