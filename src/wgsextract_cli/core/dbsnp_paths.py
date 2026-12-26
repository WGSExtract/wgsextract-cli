"""dbSNP common rsID file-path lookup without download or annotation-resource coupling."""

from __future__ import annotations

from pathlib import Path

from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.prebuilt_indexes import DbsnpSqlitePin, lookup_dbsnp_sqlite
from wgsextract_cli.core.ref_library.layout import download_dirs, download_path
from wgsextract_cli.core.utils import WGSExtractError

# NCBI's last common-variant file was build 151. These sets hold every build 157
# record that dbSNP flags COMMON plus the build 151 common rsIDs, built by
# scripts/build_dbsnp_common.py. T2T is lifted from GRCh38.
DBSNP_RELEASE = "157"
_RELEASES = "https://github.com/WGSExtract/wgsextract-cli/releases/download/"
_RELEASE_URL = f"{_RELEASES}dbsnp-157-common-1/"
# The corrected T2T file; earlier releases' have misplaced indels.
_T2T_RELEASE_URL = f"{_RELEASES}dbsnp-157-common-3/"
# Build -> (VCF URL, VCF SHA-256). The matching ``.tbi`` sits beside each VCF.
DBSNP_SOURCES: dict[str, tuple[str, str]] = {
    "hg38": (
        f"{_RELEASE_URL}dbsnp157_common_hg38.vcf.gz",
        "f9c878754ae480b8a66ce7a1e6f6cad526d79e2b8db545013a041f9fa936f32f",
    ),
    "hg19": (
        f"{_RELEASE_URL}dbsnp157_common_hg19.vcf.gz",
        "4974d83c7df91e69b1e415fc89adf9d0d9e97822a3b993debe36466eda9604f8",
    ),
    "t2t": (
        f"{_T2T_RELEASE_URL}dbsnp157_common_t2t.vcf.gz",
        "705c485cf4ac9057529f0bdf6c8fc56c3a0fef33336544e2919748717d3636a4",
    ),
}
DBSNP_BUILDS = tuple(DBSNP_SOURCES)
DBSNP_INDEX_SHA256: dict[str, str] = {
    f"{DBSNP_SOURCES['hg38'][0]}.tbi": (
        "bdb15fe967d409d7e7545f462f0ec053f81a406e5554c042186c1bb7988743d1"
    ),
    f"{DBSNP_SOURCES['hg19'][0]}.tbi": (
        "a24a5b3190581df2a6280f59f894523860b6eb5f317fda6bc3d0c5efcafb8a3d"
    ),
    f"{DBSNP_SOURCES['t2t'][0]}.tbi": (
        "550b34c713980361ef7a26e49b01de831535e68c7e4237fdcb80d98e05a89a5b"
    ),
}
DBSNP_SIZES: dict[str, int] = {
    DBSNP_SOURCES["hg38"][0]: 462_620_493,
    f"{DBSNP_SOURCES['hg38'][0]}.tbi": 1_808_820,
    DBSNP_SOURCES["hg19"][0]: 449_025_050,
    f"{DBSNP_SOURCES['hg19'][0]}.tbi": 1_759_376,
    DBSNP_SOURCES["t2t"][0]: 433_592_767,
    f"{DBSNP_SOURCES['t2t'][0]}.tbi": 1_769_554,
}


def _require_build(build: str) -> str:
    resolved = canonical_build(build) if build else None
    if resolved not in DBSNP_SOURCES:
        raise WGSExtractError(
            "dbSNP common rsIDs are available for GRCh38, GRCh37 and T2T-CHM13 only, "
            f"not {build!r}."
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


def dbsnp_sqlite_copies(reflib: str | Path, build: str) -> list[Path]:
    """Every installed rsID index for a build, in the order lookups try them."""
    build = _require_build(build)
    name = f"dbsnp_common_{build}.rsid.sqlite"
    return [d / name for d in _search_dirs(reflib) if (d / name).is_file()]


def find_dbsnp_sqlite(reflib: str | Path, build: str) -> Path | None:
    return next(iter(dbsnp_sqlite_copies(reflib, build)), None)


def dbsnp_sqlite_pin(
    build: str, *, reflib: str | Path | None = None
) -> DbsnpSqlitePin | None:
    """Return the pinned prebuilt SQLite index matching ``build`` and its VCF pin."""
    build = _require_build(build)
    _, vcf_sha256 = DBSNP_SOURCES[build]
    return lookup_dbsnp_sqlite(
        build,
        vcf_sha256=vcf_sha256,
        release=DBSNP_RELEASE,
        reflib_dir=reflib,
    )
