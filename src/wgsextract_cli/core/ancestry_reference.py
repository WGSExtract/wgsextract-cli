"""The ancestry reference: LD-pruned common SNPs with HGDP+1KG allele
frequencies, shared by `ancestry admixture` and (later) polygenic scores (#617).

One file, ``wgsextract-ancestry-hgdp1kg-v1.npz``, built by
scripts/ancestry_reference/ from gnomAD v3.1's HGDP+1KG release (CC0 1.0) and
published as a GitHub release asset. It is downloaded into
``<library>/ancestry/`` on first use (or ``ref ancestry --install``) and
checked against a pinned SHA-256 before every load. It holds:

- 187,417 autosomal biallelic SNPs on GRCh38, with their positions on GRCh37
  and T2T-CHM13 where they lift over one-to-one onto the same reference base;
- ADMIXTURE allele frequencies (P) of the alt allele in each component, at
  K=7 (continental) and K=12 (sub-continental), and each component's name and
  the reference populations that carry it most;
- a PCA of the 3,129 training samples: allele frequencies, SNP loadings, and
  the samples' scores with their population and region.

A second, optional file, ``wgsextract-ancestry-regions-hgdp1kg-v1.npz``, holds
the regional view: the allele frequencies of 37 named regions, each a group of
reference populations (supervised, unlike K=7 and K=12), aligned row for row
with the first file's sites and pinned to its SHA-256. ``ref ancestry
--install`` installs both; ``ancestry admixture`` adds the regional view when
it is installed (or downloads it with ``--download``).

A third, optional file, ``wgsextract-ancestry-painting-hgdp1kg-v1.npz``, is
chromosome painting's chip reference (#2353): the same regions' allele
frequencies at about 1.4M sites that consumer chips test (the base sites are
LD-pruned, and a chip tests only 20k-37k of them), from gnomAD's phased
HGDP+1KG genotypes and pinned to the regional view's SHA-256. ``--paint``
uses it for chip-density inputs.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np

from wgsextract_cli.core.download_progress import CancelEvent, ProgressCallback
from wgsextract_cli.core.ref_library.assets import resolve_reference_library
from wgsextract_cli.core.ref_library.downloads import download_file
from wgsextract_cli.core.utils import WGSExtractError

FOLDER = "ancestry"
NAME = "wgsextract-ancestry-hgdp1kg-v1.npz"
URL = (
    "https://github.com/WGSExtract/wgsextract-cli/releases/download/"
    f"ancestry-ref-1/{NAME}"
)
SHA256 = "c7fab2fac52e75900de0e5c239c1a480b239bf3a49ee3ecafe032aae437a5688"
KS = (7, 12)
REGIONS_NAME = "wgsextract-ancestry-regions-hgdp1kg-v1.npz"
REGIONS_URL = (
    "https://github.com/WGSExtract/wgsextract-cli/releases/download/"
    f"ancestry-regions-1/{REGIONS_NAME}"
)
REGIONS_SHA256 = "221ea8b78c8edfdbf93284cb393ec8721cd234f3e65c4808602fb148e1bad443"
PAINTING_NAME = "wgsextract-ancestry-painting-hgdp1kg-v1.npz"
PAINTING_URL = (
    "https://github.com/WGSExtract/wgsextract-cli/releases/download/"
    f"ancestry-painting-1/{PAINTING_NAME}"
)
PAINTING_SHA256 = "ba3e6e23f37c21cec0428804d31f495af92a1cbd9abc72962aecf07c6ec5a96a"
# Rounded release-asset sizes advertised by docs/ancestry.md.
APPROX_DOWNLOAD_SIZES = {
    URL: 16_000_000,
    REGIONS_URL: 10_000_000,
    PAINTING_URL: 83_000_000,
}
# The reference's coordinate sets, by the CLI's canonical build names.
BUILDS = {"hg38": "GRCh38", "hg19": "GRCh37", "t2t": "CHM13"}
SOURCE = (
    "gnomAD v3.1 HGDP+1KG (Koenig et al. 2024, Genome Research; CC0 1.0), "
    "ADMIXTURE-model frequencies trained with ADAMIXTURE"
)


@dataclass(frozen=True)
class Component:
    name: str
    region: str
    top_populations: dict[str, float]


@dataclass(frozen=True)
class Sites:
    """The reference's sites on one build, in genome order."""

    index: np.ndarray  # rows of the reference's arrays
    chrom: np.ndarray  # 1..22
    pos: np.ndarray  # 1-based
    ref: list[str]
    alt: list[str]


class SiteReference:
    """A reference file of sites on GRCh38, GRCh37 and T2T-CHM13 with alleles:
    what the genotype readers need."""

    def __init__(self, path: Path) -> None:
        import numpy as np

        with np.load(path, allow_pickle=False) as data:
            self._arrays = {name: data[name] for name in data.files}
        self.info: dict[str, Any] = json.loads(str(self._arrays.pop("info")))
        self.path = path

    @property
    def version(self) -> int:
        return int(self.info["version"])

    def sites(self, build: str) -> Sites:
        """The sites with coordinates on ``build`` (hg38, hg19 or t2t)."""
        import numpy as np

        name = BUILDS.get(build)
        if name is None:
            raise WGSExtractError(
                f"The ancestry reference has no coordinates for {build or 'an unknown build'}; "
                "it covers GRCh37/hg19, GRCh38 and T2T-CHM13."
            )
        pos = self._arrays[f"pos_{name}"]
        chrom = self._arrays[f"chrom_{name}"]
        index = np.flatnonzero(pos > 0)
        order = index[np.lexsort((pos[index], chrom[index]))]
        return Sites(
            order,
            chrom[order].astype(np.int64),
            pos[order].astype(np.int64),
            [b.decode().upper() for b in self._arrays["ref"][order]],
            [b.decode().upper() for b in self._arrays["alt"][order]],
        )

    def allele_frequency(self) -> np.ndarray:
        """Each site's alt-allele frequency over the training samples."""
        raise NotImplementedError


class AncestryReference(SiteReference):
    def allele_frequency(self) -> np.ndarray:
        frequency: np.ndarray = self._arrays["pca_frequency"]
        return frequency

    def frequencies(self, k: int) -> np.ndarray:
        """(sites, K) alt-allele frequency of each component."""
        import numpy as np

        p: np.ndarray = self._arrays[f"P{k}"].astype(np.float64) / 65535.0
        return p

    def components(self, k: int) -> list[Component]:
        return [Component(**c) for c in self.info["components"][str(k)]]

    def pca(self) -> dict[str, np.ndarray]:
        """``frequency`` and ``loadings`` per site; ``scores``, ``population``
        and ``region`` per training sample."""
        return {
            key.removeprefix("pca_"): value
            for key, value in self._arrays.items()
            if key.startswith("pca_")
        }


class PaintingReference(SiteReference):
    """Chromosome painting's chip reference: the regional view's frequencies
    at the chip sites, columns as the regional view's."""

    def frequencies(self) -> np.ndarray:
        """(sites, regions) alt-allele frequency."""
        import numpy as np

        p: np.ndarray = self._arrays["P"].astype(np.float64) / 65535.0
        return p

    def allele_frequency(self) -> np.ndarray:
        """The regions' frequencies weighted by their training samples."""
        import numpy as np

        weights = np.array(list(self.info["region_samples"].values()), dtype=np.float64)
        frequency: np.ndarray = self.frequencies() @ (weights / weights.sum())
        return frequency

    @property
    def temper(self) -> float:
        """The exponent painting puts on each site's emission: nearby chip
        sites are in linkage disequilibrium, so each counts for less."""
        return float(self.info["temper"])


class RegionalReference:
    """The regional view: one supervised component per named region."""

    def __init__(self, path: Path) -> None:
        import numpy as np

        with np.load(path, allow_pickle=False) as data:
            self._p = data["P"]
            self.info: dict[str, Any] = json.loads(str(data["info"]))
        self.path = path

    @property
    def version(self) -> int:
        return int(self.info["version"])

    def frequencies(self) -> np.ndarray:
        """(sites, regions) alt-allele frequency, rows as the base reference's."""
        import numpy as np

        p: np.ndarray = self._p.astype(np.float64) / 65535.0
        return p

    def components(self) -> list[Component]:
        """Each region, with its source populations (and their training
        sample counts) as ``top_populations``."""
        return [
            Component(
                r["name"],
                r["region"],
                {p: float(n) for p, n in r["populations"].items()},
            )
            for r in self.info["regions"]
        ]


def library_for(ref: str | None) -> str:
    """The library whose reference ``ancestry admixture --ref ref`` uses: an external
    FASTA chooses only the sequence; the reference is in the configured
    library (or the library the FASTA is in)."""
    from wgsextract_cli.core.ref_library.resolver import library_roots

    return resolve_reference_library(library_roots(ref).resource_root(FOLDER))


def folder(reflib: str | None = None) -> Path:
    return Path(resolve_reference_library(reflib), FOLDER)


def path(reflib: str | None = None) -> Path:
    return folder(reflib) / NAME


def _sha256(file: Path) -> str:
    digest = hashlib.sha256()
    with file.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def installed(reflib: str | None = None) -> bool:
    return path(reflib).is_file()


def regions_path(reflib: str | None = None) -> Path:
    return folder(reflib) / REGIONS_NAME


def regions_installed(reflib: str | None = None) -> bool:
    return regions_path(reflib).is_file()


def painting_path(reflib: str | None = None) -> Path:
    return folder(reflib) / PAINTING_NAME


def painting_installed(reflib: str | None = None) -> bool:
    return painting_path(reflib).is_file()


def install(
    reflib: str | None = None,
    progress: ProgressCallback | None = None,
    cancel: CancelEvent | None = None,
) -> Path:
    """Download the reference if it isn't there; returns its path."""
    dest = path(reflib)
    if dest.is_file() and _sha256(dest) == SHA256:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not download_file(
        URL,
        str(dest),
        progress,
        cancel,
        expected_sha256=SHA256,
        resolve_release_digest=False,
    ):
        raise WGSExtractError(f"Could not download the ancestry reference {NAME}.")
    return dest


def install_regions(
    reflib: str | None = None,
    progress: ProgressCallback | None = None,
    cancel: CancelEvent | None = None,
) -> Path:
    """Download the regional view if it isn't there; returns its path."""
    dest = regions_path(reflib)
    if dest.is_file() and _sha256(dest) == REGIONS_SHA256:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not download_file(
        REGIONS_URL,
        str(dest),
        progress,
        cancel,
        expected_sha256=REGIONS_SHA256,
        resolve_release_digest=False,
    ):
        raise WGSExtractError(
            f"Could not download the regional ancestry reference {REGIONS_NAME}."
        )
    return dest


def install_painting(
    reflib: str | None = None,
    progress: ProgressCallback | None = None,
    cancel: CancelEvent | None = None,
) -> Path:
    """Download the painting reference if it isn't there; returns its path."""
    dest = painting_path(reflib)
    if dest.is_file() and _sha256(dest) == PAINTING_SHA256:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not download_file(
        PAINTING_URL,
        str(dest),
        progress,
        cancel,
        expected_sha256=PAINTING_SHA256,
        resolve_release_digest=False,
    ):
        raise WGSExtractError(
            f"Could not download the chromosome painting reference {PAINTING_NAME}."
        )
    return dest


@functools.lru_cache(maxsize=2)
def _load(file: str, mtime: float) -> AncestryReference:
    return AncestryReference(Path(file))


def load(
    reflib: str | None = None,
    *,
    fetch: bool = True,
    progress: ProgressCallback | None = None,
    cancel: CancelEvent | None = None,
) -> AncestryReference:
    """The verified reference, downloaded first if ``fetch`` and missing."""
    file = path(reflib)
    if not file.is_file():
        from wgsextract_cli.core.network_policy import require_download

        require_download(
            "HGDP+1KG ancestry reference", "wgsextract ref ancestry --install"
        )
        if not fetch:
            raise WGSExtractError(
                f"The ancestry reference is not installed ({file}). Run "
                "'wgsextract ref ancestry --install'."
            )
        install(reflib, progress, cancel)
    if _sha256(file) != SHA256:
        raise WGSExtractError(
            f"The ancestry reference {file} doesn't match its pinned SHA-256; "
            "delete it ('wgsextract ref ancestry --delete') and run again."
        )
    return _load(str(file), file.stat().st_mtime)


@functools.lru_cache(maxsize=2)
def _load_regions(file: str, mtime: float) -> RegionalReference:
    return RegionalReference(Path(file))


def load_regions(
    reflib: str | None = None,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelEvent | None = None,
) -> RegionalReference | None:
    """The verified regional view, downloaded first when missing if this run
    may download; None when it is missing and can't be downloaded (the view
    is optional, so a failed download doesn't fail the run). An installed
    file that fails its pin is an error, as for the base reference."""
    from wgsextract_cli.core.network_policy import (
        DownloadRequired,
        NetworkRestricted,
        require_download,
    )

    file = regions_path(reflib)
    if not file.is_file():
        try:
            require_download(
                "HGDP+1KG regional ancestry reference",
                "wgsextract ref ancestry --install",
            )
            install_regions(reflib, progress, cancel)
        except (DownloadRequired, NetworkRestricted):
            return None
        except WGSExtractError as error:
            # A cancelled download also fails install_regions; the run must
            # stop, not carry on without the view.
            from wgsextract_cli.core.operation_signals import checkpoint

            checkpoint()
            if cancel is not None and cancel.is_set():
                raise
            logging.warning(f"{error} Continuing without the regional view.")
            return None
    if _sha256(file) != REGIONS_SHA256:
        raise WGSExtractError(
            f"The regional ancestry reference {file} doesn't match its pinned "
            "SHA-256; delete it ('wgsextract ref ancestry --delete') and run again."
        )
    regions = _load_regions(str(file), file.stat().st_mtime)
    if regions.info.get("base_sha256") != SHA256:
        # Its rows wouldn't line up with the base reference's sites. The view
        # is optional, so a release that moves one pin without the other
        # leaves the run without it rather than failing every run.
        logging.warning(
            f"The regional ancestry reference {file.name} was built for another "
            f"version of {NAME}; continuing without the regional view."
        )
        return None
    return regions


@functools.lru_cache(maxsize=1)
def _load_painting(file: str, mtime: float) -> PaintingReference:
    return PaintingReference(Path(file))


def load_painting(
    reflib: str | None = None,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelEvent | None = None,
) -> PaintingReference | None:
    """The verified painting reference, downloaded first when missing if this
    run may download; None when it is missing and can't be downloaded
    (painting then uses the base sites). An installed file that fails its pin
    is an error, as for the other files."""
    from wgsextract_cli.core.network_policy import (
        DownloadRequired,
        NetworkRestricted,
        require_download,
    )

    file = painting_path(reflib)
    if not file.is_file():
        try:
            require_download(
                "HGDP+1KG chromosome painting reference",
                "wgsextract ref ancestry --install",
            )
            install_painting(reflib, progress, cancel)
        except (DownloadRequired, NetworkRestricted):
            return None
        except WGSExtractError as error:
            # A cancelled download also fails install_painting; stop the run.
            from wgsextract_cli.core.operation_signals import checkpoint

            checkpoint()
            if cancel is not None and cancel.is_set():
                raise
            logging.warning(f"{error} Painting from the base sites instead.")
            return None
    if _sha256(file) != PAINTING_SHA256:
        raise WGSExtractError(
            f"The chromosome painting reference {file} doesn't match its pinned "
            "SHA-256; delete it ('wgsextract ref ancestry --delete') and run again."
        )
    painting = _load_painting(str(file), file.stat().st_mtime)
    if painting.info.get("regions_sha256") != REGIONS_SHA256:
        # Its columns wouldn't be the regional view's: paint the base sites.
        logging.warning(
            f"The chromosome painting reference {file.name} was built for another "
            f"version of {REGIONS_NAME}; painting from the base sites instead."
        )
        return None
    return painting
