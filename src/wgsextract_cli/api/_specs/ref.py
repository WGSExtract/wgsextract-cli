"""Parameter types for FASTAs, catalog genomes and library status."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.api._network import DownloadParams
from wgsextract_cli.api._params import Params, param, with_config_defaults
from wgsextract_cli.api._shared import optional_input_param, ref_param, threads_param
from wgsextract_cli.api._specs._ref_library import (
    _ConfiguredLibrary,
    _InLibrary,
    _library_named,
)
from wgsextract_cli.core.constants import MINIMAP2_INDEX_PRESETS
from wgsextract_cli.core.utils import UsageError

ALIGNER_INDEXES = ("bwa", "bwa-mem2", "minimap2")


def resolve_mygenomes_library(library: Path | None) -> str:
    from wgsextract_cli.core.config import mygenomes_library
    from wgsextract_cli.core.paths import absolute_path

    return str(absolute_path(str(library or mygenomes_library())))


def mygenomes_library_for(library: Path | None) -> Path:
    """``library``, else config mygenomes_library, else its default."""
    return Path(resolve_mygenomes_library(library))


def _fasta_param() -> Any:
    return param(
        None,
        doc="The reference FASTA (required; default: config reference_fasta).",
        flags=("--ref",),
        path="file",
        shared=True,
        config_key="reference_fasta",
    )


@dataclass(frozen=True, kw_only=True)
class RefIndexParams(DownloadParams):
    """Index a FASTA (``.fai``, ``.gzi``, ``.dict`` and aligner index), or with
    ``--dense-sa`` build wgse-bwa's optional dense suffix-array file beside its
    BWA index."""

    COMMAND = "ref index"
    WRITES_BESIDE = "ref"

    ref: Path | None = _fasta_param()
    aligner: str = param(
        "bwa",
        help="Aligner index to make. --download fetches only hs38DH's bwa-mem2 index.",
        choices=ALIGNER_INDEXES,
    )
    preset: str | None = param(
        None,
        help="Required for minimap2. Each human index takes about 6–7 GB on disk and about 13 GB of RAM to build.",
        choices=MINIMAP2_INDEX_PRESETS,
    )
    dense_sa: bool = param(
        False,
        help="Build wgse-bwa's optional dense suffix-array file.",
        flags=("--dense-sa",),
        action="store_true",
    )
    interval: int | None = param(
        None,
        help="Dense-SA row stride (with --dense-sa; default 16).",
        choices=(2, 4, 8, 16),
        metavar="N",
    )
    threads: int | None = threads_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.aligner == "minimap2" and not self.preset:
            raise UsageError("--aligner minimap2 requires --preset.")
        if self.preset and self.aligner != "minimap2":
            raise UsageError("--preset only applies with --aligner minimap2.")
        if not self.dense_sa:
            if self.interval is not None:
                raise UsageError("--interval requires --dense-sa.")
            return
        if self.aligner != "bwa":
            raise UsageError("--dense-sa only applies with --aligner bwa.")


@dataclass(frozen=True, kw_only=True)
class RefCheckParams(Params):
    """Check a FASTA's compression, ``.fai``/``.gzi`` and ``.dict`` against
    the file and catalog signature (writing a missing ``.fai``/``.gzi``), or
    with ``--count-ns`` count N runs into ``<ref>_ncnt.csv`` and
    ``<ref>_nbin.csv``."""

    COMMAND = "ref check"
    WRITES_BESIDE = "ref"

    ref: Path | None = param(
        None,
        doc="Reference FASTA, or a folder holding one unless --count-ns is set "
        "(required; default: config reference_fasta).",
        flags=("--ref",),
        path="file_or_directory",
        shared=True,
        config_key="reference_fasta",
    )
    count_ns: bool = param(
        False,
        help="Count N runs into <ref>_ncnt.csv and <ref>_nbin.csv.",
        flags=("--count-ns",),
        action="store_true",
    )
    outdir: Path | None = param(
        None,
        doc="Folder for --count-ns files (default: beside the FASTA; config "
        "output_directory is not used).",
        flags=("--outdir", "-o"),
        path="directory",
        shared=True,
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.outdir is not None and not self.count_ns:
            raise UsageError("--outdir only applies with --count-ns.")


@dataclass(frozen=True, kw_only=True)
class RefGetParams(_InLibrary, Params):
    """Download a catalog reference genome into the library (with mirror
    fallback), or fetch a FASTA from ``--url`` to ``--out`` (CLI only)."""

    COMMAND = "ref get"

    genome: str | None = param(
        None,
        help="Catalog genome code (e.g. hs38) or 1-based index.",
        doc="Catalog code or 1-based index (required unless --url is given).",
        positional=True,
        dest="ref_genome",
        metavar="GENOME",
    )
    ref: Path | None = ref_param()
    url: str | None = param(
        None,
        help="Download a FASTA from a URL (requires --out; CLI only).",
        local_only=True,
    )
    out: Path | None = param(
        None,
        help="Output FASTA file path for --url (CLI only).",
        path="file",
        local_only=True,
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.url:
            if self.genome:
                raise UsageError("Give either GENOME or --url, not both.")
            if not self.out:
                raise UsageError("--out is required with --url.")
            if self.ref is not None:
                object.__setattr__(self, "ref", None)
            return
        if self.out:
            raise UsageError("--out requires --url.")
        if not self.genome:
            raise UsageError(
                "Give a catalog genome code or --url and --out; "
                "`wgsextract ref list` lists them."
            )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        if self.url:
            return iter(())
        return super().implied_paths()

    def write_folders(self) -> Iterator[Path]:
        if self.url:
            return iter([self.out.parent] if self.out else [])
        return super().write_folders()


def _library_ref_param() -> Any:
    return param(
        None,
        doc="Reference library folder or FASTA (default: configured library).",
        flags=("--ref",),
        path="file_or_directory",
        shared=True,
        config_key="reference_fasta",
    )


def _configured_fasta(
    params: RefListParams | RefRemoveParams,
) -> Iterator[tuple[str, Path]]:
    """The configured FASTA ``--dense-sa`` uses when the request names none."""
    if params.ref is None and (ref := with_config_defaults(params).ref) is not None:
        yield "ref", ref.expanduser()


@dataclass(frozen=True, kw_only=True)
class RefListParams(_ConfiguredLibrary):
    """List the catalog's genomes with their status in the library (installed,
    unindexed, incomplete or missing), size, N counts and VEP cache, then the
    gene maps and annotation data it holds; or with ``--dense-sa`` a FASTA's
    dense suffix-array files."""

    COMMAND = "ref list"

    ref: Path | None = _library_ref_param()
    remote_sizes: bool = param(
        False,
        help="Look up download sizes online (cached 30 days).",
        flags=("--remote-sizes",),
        action="store_true",
        doc="Fetch uncached remote genome sizes (HTTP HEAD/FTP SIZE; cached 30 days).",
        writes=True,
    )
    catalog_only: bool = param(
        False,
        action="store_true",
        help="List the shipped catalog, not local inventory.",
    )
    dense_sa: bool = param(
        False,
        help="List the dense suffix-array files of the FASTA --ref names.",
        flags=("--dense-sa",),
        action="store_true",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.catalog_only and self.remote_sizes:
            raise UsageError("Catalog-only listing does not look up remote sizes.")
        if self.dense_sa and (self.catalog_only or self.remote_sizes):
            raise UsageError(
                "--dense-sa can't be used with --catalog-only or --remote-sizes."
            )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        if self.dense_sa:
            yield from _configured_fasta(self)
        elif not self.catalog_only:
            yield from super().implied_paths()

    def write_folders(self) -> Iterator[Path]:
        # --remote-sizes caches the sizes it finds in the library.
        return iter([self.library()] if self.remote_sizes else [])


@dataclass(frozen=True, kw_only=True)
class RefRemoveParams(_ConfiguredLibrary):
    """Delete a catalog genome from the library's genomes folder: its FASTA,
    a partial download, its indexes and sequence dictionary. Its N counts,
    which never change, stay. With ``--dense-sa``, delete only the dense
    suffix-array files beside the FASTA ``--ref`` names."""

    COMMAND = "ref remove"
    DELETES = True

    genome: str | None = param(
        None,
        help="Catalog genome code (e.g. hs38) or file name (e.g. hs38.fa.gz).",
        doc="The genome's catalog code (e.g. hs38) or file name (e.g. "
        "hs38.fa.gz) (required unless --dense-sa is given).",
        positional=True,
        dest="ref_genome",
        metavar="GENOME",
    )
    ref: Path | None = _library_ref_param()
    expected: str | None = param(
        None,
        help="Require a matching catalog removal token.",
        doc="Removal token from ref/list (required with server.allow_reference_removal).",
    )
    dense_sa: bool = param(
        False,
        help="Remove only the dense suffix-array files of the FASTA --ref names.",
        flags=("--dense-sa",),
        action="store_true",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.dense_sa:
            if self.genome or self.expected:
                raise UsageError(
                    "--dense-sa can't be used with GENOME or --expected; "
                    "--ref names the FASTA."
                )
            return
        if not self.genome:
            raise UsageError(
                "Set genome to a catalog genome's code or file name; "
                "`wgsextract ref list` lists them."
            )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        if self.dense_sa:
            return _configured_fasta(self)
        return super().implied_paths()

    def write_folders(self) -> Iterator[Path]:
        if self.dense_sa:
            ref = with_config_defaults(self).ref
            return iter([ref.expanduser().parent] if ref else [])
        return super().write_folders()


def _status_ref_param(doc: str | None = None) -> Any:
    return param(
        None,
        doc=doc or "Reference library folder or FASTA (default: configured library).",
        flags=("--ref",),
        path="file_or_directory",
        shared=True,
    )


def _mygenomes_library_param(
    help: str, *, doc: str | None = None, metavar: str | None = None
) -> Any:
    return param(
        None,
        help=help,
        doc=doc
        or "Test genome library (config: mygenomes_library, else workspace mygenomes/).",
        metavar=metavar,
        path="directory",
        hidden_flags=("--dataset-library", "--genome-library"),
        former_names=("dataset_library",),
    )


@dataclass(frozen=True, kw_only=True)
class RefStatusParams(Params):
    """Report genomes, indexes, annotations and test genome in ``details``.
    See docs/reference-genomes.md."""

    COMMAND = "ref status"

    ref: Path | None = _status_ref_param(
        "Reference library or FASTA (defaults: reference_library, "
        "reference_fasta's, or default)."
    )
    input: Path | None = optional_input_param(
        "BAM/CRAM or VCF selecting annotation build."
    )
    mygenomes_library: Path | None = _mygenomes_library_param(
        "Test genome library folder.",
        doc="Test genome folder (config mygenomes_library, else mygenomes/).",
        metavar="DIR",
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
        help="Read local metadata; skip FASTAs.",
    )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        if self.ref is None:
            return
        yield "ref", _library_named(self.ref)
