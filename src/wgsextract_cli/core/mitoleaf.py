"""Pinned mitoLEAF Table S4, installed separately from haplogroup trees.

The table is retained unchanged. Its SAM2 phylogenetic indel placement and
pathogenic-variant filtering must be reconciled before ranking sample calls.
"""

import logging
from pathlib import Path

from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.haplogrep_trees import reference_library_for
from wgsextract_cli.core.network_policy import require_download
from wgsextract_cli.core.online_only import reference_sha256
from wgsextract_cli.core.ref_library.downloads import download_file
from wgsextract_cli.core.utils import WGSExtractError

VERSION = "19845072"
FILENAME = "Supplementary_Table_S4_v3_2026-04-28.xlsx"
URL = f"https://zenodo.org/records/{VERSION}/files/{FILENAME}"
SIZE = 3768796
# Independently checked against Zenodo's MD5 0fdc3ce7fbed4bb4a967c5c17eff37bd.
SHA256 = "1dac5a585d3b8acf0fb57d7895a9390b728d10a36de467c59f4a5bbfa2b44b3d"
CREDIT = (
    "Huber, Hurmer, Dür and Parson (2025), mitoLEAF Table S4, corrected "
    "2026-04-28; CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/). "
    "https://doi.org/10.5281/zenodo.19845072; "
    "concept DOI: https://doi.org/10.5281/zenodo.15124030"
)


def table_path(library: Path | None = None) -> Path:
    """The versioned, unmodified upstream spreadsheet in the reference library."""
    return Path(reference_library_for(library)) / "mitoleaf" / VERSION / FILENAME


def verified(path: Path) -> bool:
    """Check the exact published bytes without downloading or repairing them."""
    return (
        not path.is_symlink()
        and path.is_file()
        and path.stat().st_size == SIZE
        and reference_sha256(path) == SHA256
    )


def ensure_table(library: Path | None = None) -> Path:
    """Install the public table only with permission; never send sample data."""
    path = table_path(library)
    if verified(path):
        return path
    require_download("mitoLEAF Table S4", "wgsextract data get mitoleaf")
    path.parent.mkdir(parents=True, exist_ok=True)
    with build_lock(str(path.parent / "install.lock")):
        if verified(path):
            return path
        logging.info("Downloading mitoLEAF Table S4. %s", CREDIT)
        if not download_file(
            URL,
            str(path),
            expected_sha256=SHA256,
            resolve_release_digest=False,
        ):
            raise WGSExtractError("Cannot download the verified mitoLEAF Table S4.")
        if not verified(path):
            raise WGSExtractError("mitoLEAF Table S4 failed verification.")
    return path
