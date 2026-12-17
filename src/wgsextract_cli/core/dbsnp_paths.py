"""dbSNP common rsID file-path lookup without download or annotation-resource coupling."""

from __future__ import annotations

from pathlib import Path

from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.ref_library.layout import download_dirs, download_path
from wgsextract_cli.core.utils import WGSExtractError

# Archived NCBI dbSNP build 151 common human SNPs (MAF >= 1% in >= 1 1000G
# population, ~37M variants per assembly). Static since April 2018; published
# with adjacent .tbi and .md5 files.
DBSNP_SOURCES: dict[str, tuple[str, str]] = {
    "hg38": (
        "https://ftp.ncbi.nih.gov/snp/organisms/human_9606_b151_GRCh38p7/VCF/common_all_20180418.vcf.gz",
        "a274dcecff9cfe6084eaef848080ad8d",
    ),
    "hg19": (
        "https://ftp.ncbi.nih.gov/snp/organisms/human_9606_b151_GRCh37p13/VCF/common_all_20180423.vcf.gz",
        "29b5ddb6f4da121de8fcfd061dc9000c",
    ),
}
DBSNP_SIZES: dict[str, int] = {
    DBSNP_SOURCES["hg38"][0]: 1_592_589_437,
    f"{DBSNP_SOURCES['hg38'][0]}.tbi": 2_253_549,
    DBSNP_SOURCES["hg19"][0]: 1_609_584_294,
    f"{DBSNP_SOURCES['hg19'][0]}.tbi": 2_251_071,
}


def _require_build(build: str) -> str:
    resolved = canonical_build(build) if build else None
    if resolved not in DBSNP_SOURCES:
        raise WGSExtractError(
            f"dbSNP common rsIDs are available for GRCh38 and GRCh37 only, not {build!r}."
        )
    return resolved


def _search_dirs(reflib: str | Path) -> tuple[Path, ...]:
    return (*download_dirs(reflib), Path(reflib))


def dbsnp_vcf_path(reflib: str | Path, build: str) -> Path:
    build = _require_build(build)
    return download_path(reflib, f"dbsnp_common_{build}.vcf.gz")


def dbsnp_sqlite_path(reflib: str | Path, build: str) -> Path:
    build = _require_build(build)
    return download_path(reflib, f"dbsnp_common_{build}.rsid.sqlite")


def find_dbsnp_vcf(reflib: str | Path, build: str) -> Path | None:
    build = _require_build(build)
    name = f"dbsnp_common_{build}.vcf.gz"
    for directory in _search_dirs(reflib):
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def find_dbsnp_sqlite(reflib: str | Path, build: str) -> Path | None:
    build = _require_build(build)
    name = f"dbsnp_common_{build}.rsid.sqlite"
    for directory in _search_dirs(reflib):
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None
