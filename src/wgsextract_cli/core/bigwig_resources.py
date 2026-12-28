"""Per-base conservation scores (GERP++, PhyloP) as bigWig files."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.download_progress import CancelEvent, ProgressCallback
from wgsextract_cli.core.online_only import reference_read, reference_sha256
from wgsextract_cli.core.ref_library.download_manifest import (
    manifest_path,
    verify_if_recorded,
)
from wgsextract_cli.core.ref_library.layout import download_path, downloads_dir
from wgsextract_cli.core.resource_mirrors import mirror_for
from wgsextract_cli.core.utils import WGSExtractError

from .ref_library import download_file

# UCSC's PhyloP 100-way vertebrate scores, one per base (~10 GB bigWigs). The
# Annovar PhyloP tables we used to fetch are gone (404).
PHYLOP_URLS = {
    "hg38": "https://hgdownload.soe.ucsc.edu/goldenPath/hg38/phyloP100way/"
    "hg38.phyloP100way.bw",
    "hg19": "https://hgdownload.soe.ucsc.edu/goldenPath/hg19/phyloP100way/"
    "hg19.100way.phyloP100way.bw",
}


# GERP++ rejected-substitution scores, one per base. Ensembl publishes the
# GRCh38 file (contigs 1, 2, ...); UCSC still serves the original hg19 one.
GERP_URLS = {
    "hg38": "https://ftp.ensembl.org/pub/release-114/compara/conservation_scores/"
    "91_mammals.gerp_conservation_score/"
    "gerp_conservation_scores.homo_sapiens.GRCh38.bw",
    "hg19": "https://hgdownload.soe.ucsc.edu/gbdb/hg19/bbi/All_hg19_RS.bw",
}


def _pybigwig() -> Any:
    try:
        import pyBigWig
    except ImportError as e:
        raise WGSExtractError(
            "Reading GERP and PhyloP scores needs the pyBigWig Python package, which the "
            "default Pixi environment provides on macOS and Linux."
        ) from e
    return pyBigWig


def open_bigwig(path: str) -> Any:
    """Open a bigWig with pyBigWig, raising WGSExtractError if it can't be read."""
    pyBigWig = _pybigwig()
    try:
        with reference_read(path):
            bw = pyBigWig.open(path)
    except RuntimeError:
        bw = None
    if bw is None or not bw.isBigWig() or not bw.chroms():
        if bw is not None:
            bw.close()
        raise WGSExtractError(f"{path} is not a readable bigWig file.")
    return bw


def verify_catalog_bigwig(path: Path, url: str) -> bool:
    pinned = mirror_for(url)
    if not pinned or pinned.get("upstream_mutable"):
        return False
    actual = reference_sha256(path)
    if actual != pinned["sha256"]:
        raise WGSExtractError(
            f"{path} does not match the catalog SHA-256. "
            "Move it aside and reinstall the official track, or supply your own explicitly."
        )
    return True


def verify_library_bigwig(path: str, kind: str) -> None:
    """Check the official build for a track discovered in the library."""
    file = Path(path)
    urls = PHYLOP_URLS if kind == "phylop" else GERP_URLS
    for build, url in urls.items():
        if file.name == f"{kind}_{build}.bw" and not manifest_path(file).exists():
            verify_catalog_bigwig(file, url)
            break


def _download_bigwig(
    reflib_dir: str,
    url: str,
    name: str,
    label: str,
    cancel_event: CancelEvent | None,
    progress_callback: ProgressCallback | None,
) -> bool:
    """Downloads a bigWig into <library>/downloads/<name> and checks it opens."""
    target_dir = str(downloads_dir(reflib_dir))
    Path(target_dir).mkdir(parents=True, exist_ok=True)
    dest = str(download_path(reflib_dir, name))
    target = Path(dest)
    if target.is_file():
        try:
            verified = verify_if_recorded(target, url=url) or verify_catalog_bigwig(
                target, url
            )
            if not verified:
                try:
                    _pybigwig()
                except WGSExtractError as exc:
                    logging.error("%s", exc)
                    return False
                open_bigwig(dest).close()
        except OnlineOnlyError:
            raise
        except WGSExtractError as exc:
            logging.error("%s Move %s aside and rerun to reinstall it.", exc, dest)
            return False
        if not verified:
            logging.info(
                "%s has no local download manifest; its checksum was not checked.", name
            )
        logging.info("%s is already installed.", name)
        return True
    # Without pyBigWig the ~10 GB download couldn't be checked or used.
    _pybigwig()
    logging.info(f"Downloading {label} scores...")
    if not download_file(url, dest, progress_callback, cancel_event):
        return False
    try:
        open_bigwig(dest).close()
    except OnlineOnlyError:
        raise
    except WGSExtractError as e:
        target.unlink()
        manifest_path(target).unlink(missing_ok=True)
        logging.error(f"{e} It was removed; rerun to download it again.")
        return False
    return True


def download_gerp(
    reflib_dir: str,
    build: str = "hg38",
    cancel_event: CancelEvent | None = None,
    progress_callback: ProgressCallback | None = None,
) -> bool:
    """Downloads the GERP++ RS bigWig for one build into <library>/ref."""
    return _download_bigwig(
        reflib_dir,
        GERP_URLS[build],
        f"gerp_{build}.bw",
        f"GERP {build}",
        cancel_event,
        progress_callback,
    )


def download_phylop(
    reflib_dir: str,
    build: str = "hg38",
    cancel_event: CancelEvent | None = None,
    progress_callback: ProgressCallback | None = None,
) -> bool:
    """Downloads the PhyloP 100-way bigWig for one build into <library>/ref."""
    return _download_bigwig(
        reflib_dir,
        PHYLOP_URLS[build],
        f"phylop_{build}.bw",
        f"PhyloP {build}",
        cancel_event,
        progress_callback,
    )
