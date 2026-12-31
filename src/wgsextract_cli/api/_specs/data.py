"""Parameter declarations for the ``data`` API and command runners."""

from __future__ import annotations

import os
import re
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from wgsextract_cli.api._specs._ref_library import _InLibrary, _library_named
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.core.vep_engines import ASSEMBLIES

from .._params import Params, param, with_config_defaults
from .._shared import gtex_pairs_param, optional_input_param, ref_param, threads_param
from .._vep_shared import engine_param, vep_cache_root

if TYPE_CHECKING:
    from wgsextract_cli.core.vep_engines import VepEngine

BUILDS = ("hg38", "hg19")
ALL_BUILDS = ("hg38", "hg19", "t2t")
GNOMAD_RELEASES = ("2.1.1", "4.1")

DATASETS: tuple[str, ...] = (
    "aadr",
    "acmg-data",
    "alphamissense",
    "ancestry",
    "bootstrap",
    "cadd",
    "clinvar",
    "cytobands",
    "dbsnp",
    "gene-map",
    "gerp",
    "gnomad",
    "gnomad-sv",
    "gtex",
    "haplogrep",
    "imputation",
    "microarray-targets",
    "mitoleaf",
    "pgs",
    "pharmgkb",
    "phylop",
    "regulatory",
    "revel",
    "somalier",
    "spliceai",
    "vep",
    "ybrowse",
    "yleaf",
)
REMOVABLE_DATASETS: tuple[str, ...] = tuple(d for d in DATASETS if d != "bootstrap")

_BUILD_DATASETS_GET = frozenset(
    {
        "cadd",
        "cytobands",
        "dbsnp",
        "gerp",
        "gnomad-sv",
        "phylop",
        "regulatory",
        "yleaf",
    }
)
_BUILD_DATASETS_CHECK = frozenset(
    {
        "alphamissense",
        "cadd",
        "clinvar",
        "cytobands",
        "dbsnp",
        "gene-map",
        "gerp",
        "gnomad",
        "gnomad-sv",
        "microarray-targets",
        "pharmgkb",
        "phylop",
        "regulatory",
        "revel",
        "spliceai",
        "ybrowse",
        "yleaf",
    }
)
_BUILD_DATASETS_REMOVE = frozenset(
    {"cadd", "cytobands", "dbsnp", "gerp", "gnomad-sv", "phylop"}
)


def _vep_cache_param() -> Any:
    return param(
        None,
        help="VEP cache folder (vep).",
        path="directory",
        config_key="vep_cache_directory",
    )


def _status_ref_param(doc: str) -> Any:
    return param(
        None,
        doc=doc,
        flags=("--ref",),
        path="file_or_directory",
        shared=True,
    )


@dataclass(frozen=True, kw_only=True)
class DataListParams(Params):
    """List all managed annotation and analysis datasets with local status."""

    COMMAND = "data list"

    ref: Path | None = _status_ref_param(
        "Reference library folder or FASTA (default: configured library)."
    )
    vep_cache: Path | None = _vep_cache_param()

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        if self.ref is not None:
            yield "ref", _library_named(self.ref)


@dataclass(frozen=True, kw_only=True)
class DataStatusParams(Params):
    """Report status of installed annotation and analysis datasets."""

    COMMAND = "data status"

    ref: Path | None = _status_ref_param(
        "Reference library or FASTA (default: reference_library or reference_fasta)."
    )
    input: Path | None = optional_input_param(
        "BAM/CRAM or VCF selecting annotation build."
    )
    annotation_vcf: Path | None = param(
        None,
        help="Custom annotation VCF.",
        metavar="VCF",
        path="file",
    )
    inventory_only: bool = param(
        False,
        action="store_true",
        help="Read local metadata; skip FASTA inspection.",
    )
    vep_cache: Path | None = _vep_cache_param()

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        if self.ref is not None:
            yield "ref", _library_named(self.ref)


@dataclass(frozen=True, kw_only=True)
class _DatasetOperation(_InLibrary, Params):
    """Shared path resolution, config filtering and VEP/ACMG helpers for dataset ops."""

    dataset: str = param(
        help="Managed dataset name.",
        positional=True,
        choices=DATASETS,
        metavar="DATASET",
    )
    ref: Path | None = ref_param()
    build: str | None = param(
        None,
        help="Assembly build (e.g. hg38, hg19; dbsnp and yleaf also accept t2t).",
        choices=ALL_BUILDS,
    )
    release: str | None = param(
        None,
        help="gnomAD release (2.1.1 or 4.1).",
        choices=GNOMAD_RELEASES,
    )
    source: str | None = param(
        None,
        help="Source: sr/lr (gnomad-sv) or screen (regulatory).",
        choices=("sr", "lr", "screen"),
    )
    chromosomes: str | None = param(
        None,
        help="Chromosomes: e.g. chr20, chr1-22 or all (acmg-data, imputation).",
    )
    pairs: str | None = gtex_pairs_param()
    sa_dir: Path | None = param(
        None,
        help="fastVEP database folder (acmg-data).",
        path="directory",
        config_key="acmg_sa_dir",
    )
    engine: str | None = engine_param()
    species: str = param("homo_sapiens", help="Species name (vep).")
    assembly: str = param(
        "GRCh38",
        help="VEP assembly (vep).",
        choices=ASSEMBLIES,
    )
    vep_version: str = param("116", help="Ensembl release version (vep).")
    vep_cache: Path | None = _vep_cache_param()

    @classmethod
    def prepare_cli_args(cls, args: Any, explicit_dests: Collection[str]) -> None:
        dataset = getattr(args, "dataset", None)
        if dataset != "vep":
            for field in ("vep_cache", "engine"):
                if field not in explicit_dests:
                    setattr(args, field, None)
        if (
            dataset == "vep"
            and "vep_cache" in explicit_dests
            and "ref" not in explicit_dests
        ):
            args.ref = None
        if dataset != "acmg-data" and "sa_dir" not in explicit_dests:
            args.sa_dir = None
        if dataset in ("cytobands", "mitoleaf") and "ref" not in explicit_dests:
            args.ref = None

    def ignored_config_fields(self) -> frozenset[str]:
        ignored: set[str] = set()
        if self.dataset != "vep":
            ignored.update({"vep_cache", "engine"})
        elif self.vep_cache is not None:
            ignored.add("ref")
        if self.dataset != "acmg-data":
            ignored.add("sa_dir")
        if self.dataset in ("cytobands", "mitoleaf"):
            ignored.add("ref")
        return frozenset(ignored)

    def ignored_config_defaults(self) -> Collection[str]:
        return self.ignored_config_fields()

    def _validate_common(self, *, allowed_build_datasets: frozenset[str]) -> None:
        ds = self.dataset
        if self.build is not None:
            if ds not in allowed_build_datasets:
                raise UsageError(f"--build does not apply to {ds!r}.")
            if ds == "regulatory" and self.build != "hg38":
                raise UsageError("regulatory only supports --build hg38.")
            if ds not in ("dbsnp", "yleaf") and self.build == "t2t":
                raise UsageError(f"--build must be hg38 or hg19 for {ds!r}, not 't2t'.")
        if self.release is not None and ds != "gnomad":
            raise UsageError(f"--release only applies to 'gnomad', not {ds!r}.")
        if self.source is not None:
            if ds == "gnomad-sv" and self.source not in ("sr", "lr"):
                raise UsageError("--source for gnomad-sv must be 'sr' or 'lr'.")
            if ds == "regulatory" and self.source != "screen":
                raise UsageError("--source for regulatory must be 'screen'.")
            if ds not in ("gnomad-sv", "regulatory"):
                raise UsageError(
                    f"--source only applies to 'gnomad-sv' or 'regulatory', not {ds!r}."
                )
        if self.chromosomes is not None and ds not in ("acmg-data", "imputation"):
            raise UsageError(
                f"--chromosomes only applies to 'acmg-data' or 'imputation', not {ds!r}."
            )
        if ds == "acmg-data":
            from wgsextract_cli.core.acmg_data import parse_chromosomes

            parse_chromosomes(self.chromosomes)
        if self.pairs is not None:
            if ds != "gtex":
                raise UsageError(f"--pairs only applies to 'gtex', not {ds!r}.")
            from wgsextract_cli.core.gtex_pairs import validate_tissue

            validate_tissue(self.pairs)
        if ds == "vep":
            if not re.fullmatch(r"[A-Za-z0-9_]+", self.species):
                raise UsageError(f"Invalid --species {self.species!r}.")
            if not re.fullmatch(r"[0-9]+", self.vep_version):
                raise UsageError(f"Invalid --vep-version {self.vep_version!r}.")
        else:
            if self.species != "homo_sapiens":
                raise UsageError(f"--species only applies to 'vep', not {ds!r}.")
            if self.assembly != "GRCh38":
                raise UsageError(f"--assembly only applies to 'vep', not {ds!r}.")
            if self.vep_version != "116":
                raise UsageError(f"--vep-version only applies to 'vep', not {ds!r}.")

    def effective_build(self, default: str = "hg38") -> str:
        return self.build if self.build is not None else default

    def effective_release(self) -> str:
        return self.release if self.release is not None else "2.1.1"

    def effective_source(self) -> str:
        if self.source is not None:
            return self.source
        return "screen" if self.dataset == "regulatory" else "sr"

    def library(self) -> Path:
        if self.dataset in ("gtex", "regulatory", "yleaf"):
            from wgsextract_cli.core.ref_library.assets import resolve_reference_library
            from wgsextract_cli.core.ref_library.resolver import library_roots

            return Path(resolve_reference_library(library_roots(self.ref).root))
        if self.dataset == "mitoleaf":
            from wgsextract_cli.core.ref_library.assets import resolve_status_library

            # Like _InLibrary and data's annotation installers, an explicit
            # standalone FASTA names its parent, not the configured library.
            return Path(resolve_status_library(self.ref))
        if self.dataset == "haplogrep":
            from wgsextract_cli.core import haplogrep_trees

            return Path(haplogrep_trees.reference_library_for(self.ref))
        return super().library()

    def cache_root(self) -> Path:
        """The VEP cache folder (``~`` expanded)."""
        filled = with_config_defaults(self)
        return Path(vep_cache_root(filled.vep_cache, filled.ref))

    def resolved_engine(self) -> VepEngine:
        """The VEP engine whose cache this command uses."""
        from wgsextract_cli.core.vep_engines import resolve_engine, vep_engine

        chosen = with_config_defaults(self).engine
        if self.COMMAND == "data get":
            return vep_engine(chosen)
        return resolve_engine(chosen, [self.cache_root()], to_run=False)[0]

    def engine_cache_root(self) -> Path:
        return self.resolved_engine().cache_root(self.cache_root())

    def version_dir(self) -> Path:
        return (
            self.engine_cache_root()
            / self.species
            / f"{self.vep_version}_{self.assembly}"
        )

    def databases(self) -> Path:
        """The folder fastVEP ACMG databases live in."""
        from wgsextract_cli.core.acmg_data import default_sa_dir

        filled = with_config_defaults(self)
        sa_dir = filled.sa_dir
        return sa_dir.expanduser() if sa_dir else default_sa_dir(filled.library())

    def _acmg_destinations(
        self, ensembl_release: str = "116"
    ) -> tuple[list[Path], list[Path]]:
        from wgsextract_cli.core.acmg_data import default_sa_dir, destinations

        filled = with_config_defaults(self)
        library = (
            _library_named(filled.ref) if filled.ref is not None else self.library()
        )
        sa_dir = filled.sa_dir.expanduser() if filled.sa_dir else None
        return destinations(
            library,
            sa_dir or default_sa_dir(library),
            ensembl_release,
        )

    def _configured_library_implied(self) -> Iterator[tuple[str, Path]]:
        filled = with_config_defaults(self)
        if filled.ref is not None:
            if self.ref is None:
                yield "ref", filled.ref.expanduser()
            yield "ref", _library_named(filled.ref)
        else:
            yield "ref", self.library()


@dataclass(frozen=True, kw_only=True)
class DataGetParams(_DatasetOperation):
    """Download, build or import a managed annotation or analysis dataset."""

    COMMAND = "data get"

    threads: int | None = threads_param()
    bed: Path | None = param(
        None,
        help="Local GRCh38 SCREEN v4 BED to import (regulatory).",
        path="file",
        writes=True,
    )
    snapshot: Path | None = param(
        None,
        help="Local GRCh38 VCF(.gz) instead of downloading (ybrowse).",
        path="file",
        cli_type=Path,
    )
    grch37: bool = param(
        False,
        help="Lift installed GRCh38 yBrowse sites to GRCh37 (ybrowse).",
        action="store_true",
    )
    chain: Path | None = param(
        None,
        help="LiftOver chain with --grch37 (ybrowse).",
        path="file",
        cli_type=Path,
    )
    spliceai_file: Path | None = param(
        None,
        help="Local GRCh38 SpliceAI VCF (acmg-data).",
        path="file",
    )
    ensembl_release: str = param(
        "116",
        help="Ensembl GFF3 release; match your vep-rs cache (acmg-data).",
    )
    site_data: str | None = param(
        None,
        help="gnomAD/SpliceAI mode: library or per-run (acmg-data).",
        choices=("library", "per-run"),
    )
    dry_run: bool = param(
        False,
        help="Show sources and terms without building (acmg-data).",
        action="store_true",
    )
    save_config: bool = param(
        False,
        help="Save bootstrapped reference library path to config.toml (bootstrap).",
        action="store_true",
        local_only=True,
    )
    mirror: str = param(
        "uk",
        help="Ensembl FTP mirror (vep).",
        choices=("ebi", "uk"),
    )
    variations: bool = param(
        True,
        help="Include Ensembl known variants in vep-rs cache (~15 GB; vep).",
        action="boolean_optional",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        self._validate_common(allowed_build_datasets=_BUILD_DATASETS_GET)
        ds = self.dataset
        if self.bed is not None and ds != "regulatory":
            raise UsageError(f"--bed only applies to 'regulatory', not {ds!r}.")
        if (self.snapshot is not None or self.grch37 or self.chain is not None) and (
            ds != "ybrowse"
        ):
            raise UsageError(
                f"--snapshot/--grch37/--chain only apply to 'ybrowse', not {ds!r}."
            )
        if self.chain is not None and not self.grch37:
            raise UsageError("--chain applies only with --grch37.")
        if (
            self.spliceai_file is not None
            or self.site_data is not None
            or self.dry_run
            or self.ensembl_release != "116"
        ) and ds != "acmg-data":
            raise UsageError(
                f"--spliceai-file/--ensembl-release/--site-data/--dry-run only apply to 'acmg-data', not {ds!r}."
            )
        if ds == "acmg-data" and not self.ensembl_release.isdigit():
            raise UsageError("--ensembl-release is a release number, such as 116.")
        if self.save_config and ds != "bootstrap":
            raise UsageError(f"--save-config only applies to 'bootstrap', not {ds!r}.")
        if ds != "vep":
            if self.mirror != "uk":
                raise UsageError(f"--mirror only applies to 'vep', not {ds!r}.")
            if not self.variations:
                raise UsageError(f"--no-variations only applies to 'vep', not {ds!r}.")

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        ds = self.dataset
        if ds == "vep":
            yield "vep_cache", self.cache_root()
            return
        if ds == "bootstrap":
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
            return
        if ds == "acmg-data":
            yield from self._configured_library_implied()
            folders, files = self._acmg_destinations(self.ensembl_release)
            databases = folders[3]
            for path in (*folders, *files):
                yield "sa_dir" if path.is_relative_to(databases) else "ref", path
            return
        if ds == "gtex":
            from wgsextract_cli.core import gtex_data

            filled = with_config_defaults(self, only={"ref"})
            yield from gtex_data.guarded_paths(filled.ref, filled.pairs, download=True)
            return
        if ds == "regulatory":
            from wgsextract_cli.core import regulatory_data

            filled = with_config_defaults(self, only={"ref"})
            yield from regulatory_data.guarded_paths(
                filled.ref, download=self.bed is None
            )
            return
        if ds == "imputation":
            from wgsextract_cli.core import imputation_panel

            filled = with_config_defaults(self)
            if filled.ref is not None:
                yield "ref", filled.ref.expanduser()
            library = (
                _library_named(filled.ref)
                if filled.ref is not None
                else filled.library()
            )
            yield "ref", library
            for path in imputation_panel.guarded_paths(
                os.fspath(library), self.chromosomes
            ):
                yield "ref", path
            return
        if ds == "ybrowse":
            from wgsextract_cli.core import ybrowse_grch37
            from wgsextract_cli.core.ybrowse import guarded_snapshot_paths

            filled = with_config_defaults(self, only={"ref"})
            ref = filled.ref.expanduser() if filled.ref is not None else None
            if ref is not None:
                yield "ref", ref
            library = _library_named(ref) if ref is not None else filled.library()
            yield "ref", library
            root = library / "ybrowse"
            yield "ref", root
            for path in guarded_snapshot_paths(root / "hg38"):
                yield "ref", path
            if not self.grch37:
                return
            for path in guarded_snapshot_paths(root / "hg19"):
                yield "ref", path
            if self.chain is None:
                yield "chain", ybrowse_grch37.library_chain(library)
            for path in ybrowse_grch37.guarded_fasta_paths(
                library, ref if ref is not None and ref.is_file() else None
            ):
                yield "ref", path
            return
        yield from super().implied_paths()
        if ds == "gnomad" and self.effective_release() == "4.1":
            from wgsextract_cli.core.gnomad_af import gnomad_v4_guarded_paths

            filled = with_config_defaults(self, only={"ref"})
            if filled.ref is not None:
                if self.ref is None:
                    yield "ref", filled.ref.expanduser()
                library = _library_named(filled.ref)
            else:
                library = self.library()
            yield "ref", library
            for path in gnomad_v4_guarded_paths(library):
                yield "ref", path

    def write_folders(self) -> Iterator[Path]:
        ds = self.dataset
        if ds == "vep":
            yield self.cache_root()
            return
        yield from super().write_folders()
        if ds == "ancestry":
            from wgsextract_cli.core import ancestry_reference

            yield ancestry_reference.folder(os.fspath(self.library()))
        elif ds == "pgs":
            from wgsextract_cli.core import pgs_reference

            yield pgs_reference.folder(os.fspath(self.library()))
        elif ds == "yleaf":
            yield self.library() / "yleaf"
        elif ds == "haplogrep":
            yield self.library() / "haplogrep3"
        elif ds == "mitoleaf":
            yield self.library() / "mitoleaf"
        elif ds == "acmg-data":
            yield from self._acmg_destinations(self.ensembl_release)[0]


@dataclass(frozen=True, kw_only=True)
class DataCheckParams(_DatasetOperation):
    """Verify an installed annotation or analysis dataset offline."""

    COMMAND = "data check"

    spliceai_file: Path | None = param(
        None,
        help="Local GRCh38 SpliceAI VCF (acmg-data).",
        path="file",
    )
    ensembl_release: str = param(
        "116",
        help="Ensembl GFF3 release (acmg-data).",
    )
    site_data: str | None = param(
        None,
        help="gnomAD/SpliceAI mode: library or per-run (acmg-data).",
        choices=("library", "per-run"),
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        self._validate_common(allowed_build_datasets=_BUILD_DATASETS_CHECK)
        ds = self.dataset
        if ds == "gnomad" and self.release == "4.1" and self.build == "hg19":
            raise UsageError("gnomAD v4.1 is available for GRCh38 only.")
        if ds == "pharmgkb" and self.build == "hg19":
            raise UsageError("PharmGKB is available for GRCh38 only.")
        if (
            self.spliceai_file is not None
            or self.site_data is not None
            or self.ensembl_release != "116"
        ) and ds != "acmg-data":
            raise UsageError(
                f"--spliceai-file/--ensembl-release/--site-data only apply to 'acmg-data', not {ds!r}."
            )
        if ds == "acmg-data" and not self.ensembl_release.isdigit():
            raise UsageError("--ensembl-release is a release number, such as 116.")

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        ds = self.dataset
        if ds == "vep":
            yield "vep_cache", self.cache_root()
            return
        if ds == "acmg-data":
            yield from self._configured_library_implied()
            folders, files = self._acmg_destinations(self.ensembl_release)
            databases = folders[3]
            for path in (*folders, *files):
                yield "sa_dir" if path.is_relative_to(databases) else "ref", path
            return
        if ds == "gtex":
            from wgsextract_cli.core import gtex_data

            filled = with_config_defaults(self, only={"ref"})
            yield from gtex_data.guarded_paths(filled.ref, filled.pairs, download=False)
            return
        if ds == "regulatory":
            from wgsextract_cli.core import regulatory_data

            filled = with_config_defaults(self, only={"ref"})
            yield from regulatory_data.guarded_paths(filled.ref, download=False)
            return
        yield from super().implied_paths()

    def write_folders(self) -> Iterator[Path]:
        if self.dataset == "gnomad" and self.build is None and self.release == "4.1":
            # Offline gnomAD v4.1 check builds a missing .tbi index beside
            # downloads/gnomad_hg38.tsv.gz (see core/gnomad_af.py).
            yield from super().write_folders()


@dataclass(frozen=True, kw_only=True)
class DataRemoveParams(_DatasetOperation):
    """Remove an installed annotation or analysis dataset from the library."""

    COMMAND = "data remove"
    DELETES = True

    dataset: str = param(
        help="Managed dataset to remove.",
        positional=True,
        choices=REMOVABLE_DATASETS,
        metavar="DATASET",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        self._validate_common(allowed_build_datasets=_BUILD_DATASETS_REMOVE)
        if self.dataset == "acmg-data" and self.chromosomes is not None:
            raise UsageError(
                "--chromosomes is not supported when removing 'acmg-data'; "
                "removal deletes the entire ACMG dataset."
            )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        ds = self.dataset
        if ds == "vep":
            yield "vep_cache", self.cache_root()
            return
        if ds == "ybrowse":
            from wgsextract_cli.core.ref_library.removal import ybrowse_paths

            filled = with_config_defaults(self, only={"ref"})
            ref = filled.ref.expanduser() if filled.ref is not None else None
            if ref is not None:
                yield "ref", ref
            library = _library_named(ref) if ref is not None else filled.library()
            yield "ref", library
            yield "ref", library / "ybrowse"
            for path in ybrowse_paths(str(library)):
                yield "ref", path
            return
        if ds == "imputation":
            from wgsextract_cli.core import imputation_panel

            filled = with_config_defaults(self)
            if filled.ref is not None:
                yield "ref", filled.ref.expanduser()
            library = (
                _library_named(filled.ref)
                if filled.ref is not None
                else filled.library()
            )
            yield "ref", library
            for path in imputation_panel.guarded_paths(
                os.fspath(library), self.chromosomes
            ):
                yield "ref", path
            return
        if ds == "acmg-data":
            yield from self._configured_library_implied()
            folders, files = self._acmg_destinations()
            databases = folders[3]
            for path in (*folders, *files):
                yield "sa_dir" if path.is_relative_to(databases) else "ref", path
            return
        if ds == "gtex":
            from wgsextract_cli.core import gtex_data

            filled = with_config_defaults(self, only={"ref"})
            yield from gtex_data.guarded_paths(filled.ref, filled.pairs, download=False)
            return
        if ds == "regulatory":
            from wgsextract_cli.core import regulatory_data

            filled = with_config_defaults(self, only={"ref"})
            yield from regulatory_data.guarded_paths(filled.ref, download=False)
            return
        yield from super().implied_paths()

    def write_folders(self) -> Iterator[Path]:
        ds = self.dataset
        if ds == "vep":
            yield self.cache_root()
            return
        yield from super().write_folders()
        if ds == "ancestry":
            from wgsextract_cli.core import ancestry_reference

            yield ancestry_reference.folder(os.fspath(self.library()))
        elif ds == "pgs":
            from wgsextract_cli.core import pgs_reference

            yield pgs_reference.folder(os.fspath(self.library()))
        elif ds == "yleaf":
            yield self.library() / "yleaf"
        elif ds == "haplogrep":
            yield self.library() / "haplogrep3"
        elif ds == "mitoleaf":
            yield self.library() / "mitoleaf"
        elif ds == "acmg-data":
            yield from self._acmg_destinations()[0]


@dataclass(frozen=True, kw_only=True)
class DataRecheckParams(Params):
    """Compare the resource releases that result manifests recorded (ClinVar,
    gene lists, ...) with the newest ones: from an answers file, or only with
    ``online`` from NCBI's public ClinVar release listing. Nothing is
    downloaded and no analysis is rerun; ``details`` is the
    ``wgsextract.recheck/1`` document."""

    COMMAND = "data recheck"

    manifests: tuple[Path, ...] = param(
        help="Result manifests (.manifest.json) whose recorded releases to check.",
        metavar="MANIFEST",
        path="file",
        positional=True,
    )
    answers: Path | None = param(
        None,
        help="Newest releases as a wgsextract.release_answers/1 JSON file (offline).",
        path="file",
        metavar="FILE",
    )
    online: bool = param(
        False,
        help="Query public release listings (ClinVar: ftp.ncbi.nlm.nih.gov); no sample data is sent.",
        action="store_true",
        writes=True,
        safe_value=False,
    )
    save_answers: Path | None = param(
        None,
        help="With --online, save the answers to FILE for offline --answers reuse.",
        path="file",
        metavar="FILE",
        writes=True,
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.manifests:
            raise UsageError("Name at least one result manifest to recheck.")
        if self.answers is not None and self.online:
            raise UsageError("Give either --answers or --online, not both.")
        if self.save_answers is not None and not self.online:
            raise UsageError("--save-answers needs --online.")

    def write_folders(self) -> Iterator[Path]:
        if self.save_answers is not None:
            yield self.save_answers.expanduser().absolute().parent
