"""Parameter types for FASTAs, catalog genomes and library status."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core.utils import UsageError

from ._network import DownloadParams
from ._params import Params, param
from ._ref_library import _ConfiguredLibrary, _InLibrary, _library_named
from ._shared import optional_input_param, ref_param, threads_param

ALIGNER_INDEXES = ("bwa", "bwa-mem2")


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
    ``--dense-sa`` build, list or delete wgse-bwa's optional dense suffix-array
    files beside its BWA index."""

    COMMAND = "ref index"
    WRITES_BESIDE = "ref"

    ref: Path | None = _fasta_param()
    aligner: str = param(
        "bwa",
        help="Aligner index to make (bwa or bwa-mem2; --download fetches hs38DH's bwa-mem2).",
        choices=ALIGNER_INDEXES,
    )
    dense_sa: bool = param(
        False,
        help="Build, --list or --delete wgse-bwa's dense suffix-array file.",
        flags=("--dense-sa",),
        action="store_true",
    )
    interval: int | None = param(
        None,
        help="Dense-SA row stride (with --dense-sa; default 16).",
        choices=(2, 4, 8, 16),
        metavar="N",
    )
    list_files: bool = param(
        False,
        help="With --dense-sa, list dense suffix-array files.",
        flags=("--list",),
        dest="list",
        action="store_true",
        exclusive="dense-sa-mode",
    )
    delete: bool = param(
        False,
        help="With --dense-sa, delete dense suffix-array files.",
        action="store_true",
        deletes=True,
        exclusive="dense-sa-mode",
    )
    threads: int | None = threads_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.dense_sa:
            if self.list_files:
                raise UsageError("--list requires --dense-sa.")
            if self.delete:
                raise UsageError("--delete requires --dense-sa.")
            if self.interval is not None:
                raise UsageError("--interval requires --dense-sa.")
            return
        if self.aligner != "bwa":
            raise UsageError("--dense-sa only applies with --aligner bwa.")
        if self.list_files and self.delete:
            raise UsageError("--list and --delete can't be used together.")
        if self.interval is not None and (self.list_files or self.delete):
            raise UsageError(
                "--interval only applies when building a dense suffix-array file."
            )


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
        doc="Reference library folder, or a FASTA in it (default: config "
        "reference_fasta's library, else reference_library, else the default "
        "library).",
        flags=("--ref",),
        path="file_or_directory",
        shared=True,
        config_key="reference_fasta",
    )


@dataclass(frozen=True, kw_only=True)
class RefListParams(_ConfiguredLibrary):
    """List the catalog's genomes with their status in the library (installed,
    unindexed, incomplete or missing), size, N counts and VEP cache, then the
    gene maps and annotation data it holds."""

    COMMAND = "ref list"

    ref: Path | None = _library_ref_param()
    remote_sizes: bool = param(
        False,
        help="Look up download sizes online (cached 30 days).",
        flags=("--remote-sizes",),
        action="store_true",
        doc="Look up the download size of each genome whose size isn't cached "
        "(HTTP HEAD or FTP SIZE, ~8 s at most) and save it in the library's "
        "cache for 30 days.",
        writes=True,
    )
    catalog_only: bool = param(
        False,
        action="store_true",
        help="List the shipped catalog, not local inventory.",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.catalog_only and self.remote_sizes:
            raise UsageError("Catalog-only listing does not look up remote sizes.")

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        if not self.catalog_only:
            yield from super().implied_paths()

    def write_folders(self) -> Iterator[Path]:
        # --remote-sizes caches the sizes it finds in the library.
        return iter([self.library()] if self.remote_sizes else [])


@dataclass(frozen=True, kw_only=True)
class RefRemoveParams(_ConfiguredLibrary):
    """Delete a catalog genome from the library's genomes folder: its FASTA,
    a partial download, its indexes and sequence dictionary. Its N counts,
    which never change, stay."""

    COMMAND = "ref remove"
    DELETES = True

    genome: str = param(
        help="Catalog genome code (e.g. hs38) or file name (e.g. hs38.fa.gz).",
        doc="The genome's catalog code (e.g. hs38) or file name (e.g. "
        "hs38.fa.gz) (required).",
        positional=True,
        dest="ref_genome",
        metavar="GENOME",
    )
    ref: Path | None = _library_ref_param()
    expected: str | None = param(
        None,
        help="Require a matching catalog removal token.",
        doc="Removal token from this genome's ref/list entry. Required with "
        "server.allow_reference_removal; invalidated if the entry or active library changes.",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.genome:
            raise UsageError(
                "Set genome to a catalog genome's code or file name; "
                "`wgsextract ref list` lists them."
            )


def _status_ref_param(doc: str | None = None) -> Any:
    return param(
        None,
        doc=doc
        or "Reference library folder or its FASTA. Defaults: reference_library, "
        "then reference_fasta's library, then the default library.",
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
    verify_resource: str | None = param(
        None,
        help="Verify one resource offline.",
        metavar="RESOURCE",
        choices=(
            "gene-map",
            "dbsnp",
            "microarray-targets",
            "aadr",
            "ybrowse",
            "ancestry",
            "bootstrap",
            "clinvar",
            "revel",
            "gnomad",
            "cadd",
            "gerp",
            "phylop",
            "spliceai",
            "alphamissense",
            "pharmgkb",
        ),
    )
    resource_build: str = param(
        "hg38",
        help="Build to verify (default: hg38).",
        metavar="BUILD",
        choices=("hg19", "hg38"),
    )
    resource_release: str | None = param(
        None,
        help="gnomAD release to verify.",
        choices=("2.1.1", "4.1"),
    )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        if self.ref is None:
            return
        yield "ref", _library_named(self.ref)


@dataclass(frozen=True, kw_only=True)
class RefTestGenomeParams(Params):
    """The test genome: the small hg19 benchmark dataset (1000 Genomes
    HG00096) in the My Genomes library. Reports whether it is installed;
    ``install`` downloads it (SHA-256 pinned) and ``delete`` deletes it."""

    COMMAND = "ref test-genome"

    ref: Path | None = _status_ref_param()
    mygenomes_library: Path | None = _mygenomes_library_param(
        "My Genomes library to install into (default: config "
        "mygenomes_library, else mygenomes/ in the users workspace)."
    )
    install: bool = param(
        False,
        help="Download the test genome (84 MB, SHA-256 checked) and unpack it.",
        action="store_true",
        writes=True,
        exclusive="test-genome-mode",
    )
    delete: bool = param(
        False,
        help="Delete the test genome and its download.",
        action="store_true",
        deletes=True,
        exclusive="test-genome-mode",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.install and self.delete:
            raise UsageError("--install and --delete can't be used together.")

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        if self.ref is not None:
            yield "ref", _library_named(self.ref)
        if (self.install or self.delete) and self.mygenomes_library is None:
            # The folder written is then config's mygenomes_library or the
            # default one, which must be allowed too.
            yield "mygenomes_library", self._datasets()

    def _datasets(self) -> Path:
        return mygenomes_library_for(self.mygenomes_library)

    def write_folders(self) -> Iterator[Path]:
        if self.install or self.delete:
            yield self._datasets()
