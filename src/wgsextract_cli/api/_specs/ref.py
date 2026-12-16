"""Parameter declarations for the ref API and command runners."""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .._params import Params, param, with_config_defaults
from .._ref_acmg import RefAcmgDataParams as RefAcmgDataParams
from .._ref_genomes import ALIGNER_INDEXES as ALIGNER_INDEXES
from .._ref_genomes import RefCountNsParams as RefCountNsParams
from .._ref_genomes import RefDenseSaParams as RefDenseSaParams
from .._ref_genomes import RefDownloadParams as RefDownloadParams
from .._ref_genomes import RefIndexParams as RefIndexParams
from .._ref_genomes import RefLibraryDeleteParams as RefLibraryDeleteParams
from .._ref_genomes import RefLibraryListParams as RefLibraryListParams
from .._ref_genomes import RefLibraryParams as RefLibraryParams
from .._ref_genomes import RefStatusParams as RefStatusParams
from .._ref_genomes import RefTestGenomeParams as RefTestGenomeParams
from .._ref_genomes import RefVerifyParams as RefVerifyParams
from .._ref_library import _InLibrary, _library_named
from .._ref_recheck import RefRecheckParams as RefRecheckParams
from .._ref_resources import (
    BUILDS as BUILDS,
)
from .._ref_resources import (
    GNOMAD_RELEASES as GNOMAD_RELEASES,
)
from .._ref_resources import (
    RefAlphamissenseParams as RefAlphamissenseParams,
)
from .._ref_resources import (
    RefCaddParams as RefCaddParams,
)
from .._ref_resources import (
    RefClinvarParams as RefClinvarParams,
)
from .._ref_resources import (
    RefDbsnpParams as RefDbsnpParams,
)
from .._ref_resources import (
    RefGerpParams as RefGerpParams,
)
from .._ref_resources import (
    RefGnomadParams as RefGnomadParams,
)
from .._ref_resources import (
    RefGtexParams as RefGtexParams,
)
from .._ref_resources import (
    RefPharmgkbParams as RefPharmgkbParams,
)
from .._ref_resources import (
    RefPhylopParams as RefPhylopParams,
)
from .._ref_resources import (
    RefRevelParams as RefRevelParams,
)
from .._ref_resources import (
    RefSpliceaiParams as RefSpliceaiParams,
)
from .._ref_resources import (
    _build_param,
    _delete_param,
)
from .._ref_resources import (
    _Resource as _Resource,
)
from .._ref_ybrowse import RefYbrowseParams as RefYbrowseParams
from .._shared import ref_param, threads_param


@dataclass(frozen=True, kw_only=True)
class RefAadrParams(_InLibrary, Params):
    """Install the hash-pinned CC0 AADR v66.p1 2M SNP panel into the library,
    or delete it. ``ref bootstrap`` does not install it: the Harvard Dataverse
    server is slow, so the panel is only downloaded on request."""

    COMMAND = "ref aadr"

    delete: bool = _delete_param("AADR 2M SNP panel")
    ref: Path | None = ref_param()


@dataclass(frozen=True, kw_only=True)
class RefSomalierParams(_InLibrary, Params):
    """Install somalier's hash-pinned sites files (MIT) and the labelled
    1000 Genomes sketches (CC BY 4.0, Zenodo 3479773) that ``ancestry relate``
    uses, about 85 MB, or delete them."""

    COMMAND = "ref somalier"

    delete: bool = _delete_param("somalier sites and 1000 Genomes sketches")
    ref: Path | None = ref_param()


@dataclass(frozen=True, kw_only=True)
class RefImputationParams(_InLibrary, Params):
    """Install SHA-256-pinned GRCh38 1000 Genomes 30x panel chromosomes
    and prepare GLIMPSE2 binary references, or delete installed chromosomes."""

    COMMAND = "ref imputation"

    delete: bool = _delete_param("imputation panel chromosomes")
    chromosomes: str | None = param(
        None,
        help="Chromosomes: chr20, chr1-22 or all (autosomes only).",
    )
    ref: Path | None = ref_param()
    threads: int | None = threads_param()

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        from wgsextract_cli.core import imputation_panel

        from .._params import with_config_defaults

        filled = with_config_defaults(self)
        if filled.ref is not None:
            yield "ref", filled.ref.expanduser()
        library = (
            _library_named(filled.ref) if filled.ref is not None else filled.library()
        )
        yield "ref", library
        for path in imputation_panel.guarded_paths(
            os.fspath(library), self.chromosomes
        ):
            yield "ref", path


@dataclass(frozen=True, kw_only=True)
class RefAncestryParams(_InLibrary, Params):
    """Install the hash-pinned ancestry reference of ``ancestry admixture``, or
    delete it."""

    COMMAND = "ref ancestry"

    delete: bool = _delete_param("ancestry reference")
    ref: Path | None = ref_param()

    def write_folders(self) -> Iterator[Path]:
        from wgsextract_cli.core import ancestry_reference

        yield from super().write_folders()
        yield ancestry_reference.folder(os.fspath(self.library()))


@dataclass(frozen=True, kw_only=True)
class RefYleafParams(_InLibrary, Params):
    """Install every built-in Yleaf Y-DNA tree (YFull, FamilyTreeDNA, ISOGG)
    with its prediction and marker tables, or delete them all. One entry, so
    ``lineage y`` can call any or all trees offline."""

    COMMAND = "ref yleaf"

    build: str | None = param(
        None,
        help="Only this build's FamilyTreeDNA/ISOGG marker tables (default: all).",
        choices=("hg19", "hg38", "t2t"),
    )
    delete: bool = _delete_param("Yleaf trees and tables")
    ref: Path | None = ref_param()

    def library(self) -> Path:
        from wgsextract_cli.core.ref_library.assets import resolve_reference_library
        from wgsextract_cli.core.ref_library.resolver import library_roots

        return Path(resolve_reference_library(library_roots(self.ref).root))

    def write_folders(self) -> Iterator[Path]:
        yield from super().write_folders()
        yield self.library() / "yleaf"


@dataclass(frozen=True, kw_only=True)
class RefHaplogrepParams(_InLibrary, Params):
    """Install every pinned Haplogrep 3 mtDNA tree (PhyloTree 17 Forensic
    Update, PhyloTree 17, FamilyTreeDNA Mitotree), or delete them all."""

    COMMAND = "ref haplogrep"

    delete: bool = _delete_param("Haplogrep mtDNA trees")
    ref: Path | None = ref_param()

    def library(self) -> Path:
        from wgsextract_cli.core import haplogrep_trees

        return Path(haplogrep_trees.reference_library_for(self.ref))

    def write_folders(self) -> Iterator[Path]:
        yield from super().write_folders()
        yield self.library() / "haplogrep3"


@dataclass(frozen=True, kw_only=True)
class RefGnomadSvParams(_InLibrary, Params):
    """Install the gnomAD structural-variant sites tables that ``annotate gnomad-sv``
    matches SV calls against, or delete them. Each sites VCF is checked
    against a pinned SHA-256, reduced to a small table and deleted. gnomAD
    data have no use restriction.

    ``sr``: gnomAD-SV v4.1 for GRCh38 (1.7 GB download) and v2.1 for GRCh37
    (141 MB). ``lr``: the gnomAD-LR 0.1 beta long-read SVs, GRCh38 only,
    streamed out of 53 GB of sites VCFs (one chromosome, up to 4.3 GB, at
    a time)."""

    COMMAND = "ref gnomad-sv"

    source: str = param(
        "sr",
        help="sr: gnomAD-SV (GRCh38, GRCh37). lr: gnomAD-LR (GRCh38, 53 GB).",
        choices=("sr", "lr"),
    )
    build: str | None = param(
        None,
        help="Only this build (default: all).",
        choices=("hg38", "hg19"),
    )
    delete: bool = _delete_param("gnomAD SV tables")
    ref: Path | None = ref_param()


@dataclass(frozen=True, kw_only=True)
class RefCytobandsParams(_InLibrary, Params):
    """Validate installed UCSC cytobands; fetch a missing table only with
    ``--download``. Installs primary-chromosome hg19/hg38 ideograms for the
    offline viewer; no sample data is sent."""

    COMMAND = "ref cytobands"

    build: str = _build_param("Cytoband assembly (default: hg38).")
    download: bool = param(
        False,
        help="Download missing UCSC cytoBand data from hgdownload.soe.ucsc.edu; "
        "only the public assembly URL is requested, never sample data.",
        action="store_true",
        writes=True,
        exclusive="cytobands-mode",
    )
    delete: bool = param(
        False,
        help="Delete the local cytoband table for this build.",
        action="store_true",
        deletes=True,
        exclusive="cytobands-mode",
    )
    ref: Path | None = param(
        None,
        doc="Reference library folder (default: config reference_library); an explicit FASTA resolves its library.",
        flags=("--ref",),
        path="file_or_directory",
        shared=True,
    )


@dataclass(frozen=True, kw_only=True)
class RefRegulatoryParams(_InLibrary, Params):
    """Check, download or import the GRCh38 SCREEN cCRE Registry v4 BED."""

    COMMAND = "ref regulatory"

    source: str = param("screen", help="Regulatory data source.", choices=("screen",))
    build: str = param("hg38", help="Assembly of the BED.", choices=("hg38",))
    download: bool = param(
        False,
        help="Fetch the pinned public BED (129 MB) from downloads.wenglab.org.",
        action="store_true",
        writes=True,
    )
    bed: Path | None = param(
        None,
        help="Import a sorted, six-column GRCh38 SCREEN v4 BED (may be gzip-compressed).",
        path="file",
        writes=True,
    )
    ref: Path | None = ref_param()

    def library(self) -> Path:
        from wgsextract_cli.core.ref_library.assets import resolve_reference_library
        from wgsextract_cli.core.ref_library.resolver import library_roots

        return Path(resolve_reference_library(library_roots(self.ref).root))

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        from wgsextract_cli.core import regulatory_data

        filled = with_config_defaults(self, only={"ref"})
        yield from regulatory_data.guarded_paths(
            filled.ref, download=self.download and self.bed is None
        )


@dataclass(frozen=True, kw_only=True)
class RefGeneMapParams(_InLibrary, Params):
    """Download the hg19 and hg38 gene maps into the library, or delete them."""

    COMMAND = "ref gene-map"

    delete: bool = param(
        False,
        help="Delete gene maps instead of downloading",
        action="store_true",
        deletes=True,
    )
    ref: Path | None = ref_param()


@dataclass(frozen=True, kw_only=True)
class RefBootstrapParams(_InLibrary, Params):
    """Download reference bootstrap (liftover chains, chip templates, N counts,
    support files); AADR 2M panel is separate (``ref aadr --install``). Saves
    ``reference_library`` to config.toml only when ``--save-config`` is passed
    (CLI only, not server)."""

    COMMAND = "ref bootstrap"

    ref: Path | None = ref_param()
    save_config: bool = param(
        False,
        help="Save the bootstrapped reference library path to config.toml.",
        action="store_true",
        local_only=True,
    )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        from wgsextract_cli.core.ref_library.bootstrap_scope import (
            bootstrap_guarded_paths,
        )

        filled = with_config_defaults(self, only={"ref"})
        if filled.ref is not None:
            if self.ref is None:
                yield "ref", filled.ref.expanduser()
            library = _library_named(filled.ref)
        else:
            library = self.library()
        yield "ref", library
        for path in bootstrap_guarded_paths(library):
            yield "ref", path


@dataclass(frozen=True, kw_only=True)
class RefMicroarrayTargetsParams(_InLibrary, Params):
    """Check the genome-wide microarray targets reference bootstrap v1 ships
    (``microarray/all_sites/All_SNPs_<build>_<chr|num>.tab.gz``), or delete
    the targets older releases built in the library. Nothing is built or
    downloaded: run ``ref bootstrap`` to install or update the targets."""

    COMMAND = "ref microarray-targets"

    delete: bool = _delete_param("microarray targets")
    ref: Path | None = ref_param()
