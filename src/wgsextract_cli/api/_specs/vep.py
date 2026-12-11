"""Parameter declarations for the vep API and command runners."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from wgsextract_cli.core.messages import LOG_MESSAGES
from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.vep_engines import ASSEMBLIES

if TYPE_CHECKING:
    from wgsextract_cli.core.vep_engines import VepEngine
from .._params import Params, param
from .._shared import outdir_param, ref_param, threads_param


def vep_cache_root(vep_cache: PathInput | None, ref: PathInput | None) -> str:
    """Use the explicit, configured, reference library, or default cache."""
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.paths import expand_path
    from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary

    cache_root = vep_cache or settings.get("vep_cache_directory")
    if cache_root:
        return expand_path(cache_root)
    lib = ReferenceLibrary(ref, skip_full_search=True)
    if lib.root and Path(lib.root).is_dir():
        return str(Path(lib.root, "vep"))
    return expand_path("~/.vep")


def engine_param() -> Any:
    return param(
        None,
        help="Engine: 'vep-rs' (default; fast Rust VEP, every platform) or "
        "'ensembl' (Linux, macOS); each has its own cache",
        doc="Engine, 'vep-rs' or 'ensembl' (default: config vep_engine, else "
        "'vep-rs'; with only an Ensembl VEP cache, Ensembl VEP, warning "
        "vep_engine_fallback).",
        choices=("ensembl", "vep-rs"),
        config_key="vep_engine",
    )


@dataclass(frozen=True, kw_only=True)
class AnnotateVepParams(Params):
    """Annotate variants with VEP (see the module docstring)."""

    COMMAND = "annotate vep"

    input: Path = param(
        doc="VCF, BCF, BAM or CRAM to annotate, or a folder: every such file "
        "in it except earlier VEP outputs.",
        flags=("--input", "-i"),
        path="file_or_directory",
        shared=True,
        required_message=LOG_MESSAGES["input_required"],
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()
    engine: str | None = engine_param()
    vep_cache: Path | None = param(
        None,
        help="Path to VEP cache directory (e.g., $HOME/.vep)",
        doc="VEP cache folder (default: config vep_cache_directory, else the "
        "reference library's, else ~/.vep). VEP runs offline. If the cache is "
        "missing, vep_cache_missing tells you how to fetch it with vep download.",
        path="directory",
        config_key="vep_cache_directory",
    )
    vep_assembly: str | None = param(
        None,
        help="Reference assembly for VEP (GRCh37, GRCh38 or T2T-CHM13v2.0)",
        doc="Assembly VEP annotates against. For BAM or CRAM input, the "
        "alignment header, FASTA and explicit assembly must agree where known. "
        "T2T-CHM13v2.0 needs vep-rs.",
        flags=("--assembly",),
        hidden_flags=("--vep-assembly",),
        choices=ASSEMBLIES,
    )
    vep_cache_version: str = param("116", help="VEP cache version (default: 116)")
    vcf_type: str = param(
        "auto",
        help="Type of variants (affects VEP args)",
        doc="Variant type: 'sv' and 'cnv' add VEP's structural-variant options; "
        "'auto' detects it from the input.",
        choices=("auto", "snp-indel", "sv", "cnv"),
    )
    add_chr: bool = param(
        False,
        help="Add 'chr' prefix to chromosomes",
        doc="Give VEP the input with a 'chr' prefix on chromosome names.",
        action="store_true",
    )
    force: bool = param(
        False, help="Force re-run even if output exists", action="store_true"
    )
    preset: str = param(
        "everything",
        help="What VEP annotates: 'everything' (default), or 'fast' (about twice as "
        "fast: consequences, genes, MANE transcripts, SIFT and PolyPhen; no "
        "population frequencies, for which use 'annotate gnomad', and no HGVS)",
        choices=("everything", "fast"),
    )
    vep_args: str | None = param(
        None,
        help="Additional raw arguments to pass to VEP (e.g., '--everything --pick')",
        doc="Additional raw arguments to pass to VEP. For BAM or CRAM, choose "
        "the assembly and FASTA with --assembly and --ref instead.",
        local_only=True,
    )
    format: str = param(
        "vcf", help="Output format (default: vcf)", choices=("vcf", "tab", "json")
    )
    ploidy_file: Path | None = param(
        None,
        help="File defining ploidy per chromosome (auto-resolved if possible)",
        doc="Ploidy file for calling a BAM or CRAM (default: the reference "
        "library's); wins over ploidy.",
        path="file",
    )
    ploidy: str | None = param(
        None,
        help="Predefined ploidy name or value (e.g., 'human')",
        doc="bcftools ploidy name or value for calling a BAM or CRAM "
        "(default: the preset for a confirmed GRCh37 or GRCh38 build). "
        "Unknown builds and T2T need this or a ploidy file.",
    )
    region: str | None = param(
        None,
        help="Chromosomal region (e.g. chrM, chrY:10000-20000)",
        flags=("-r", "--region"),
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        from wgsextract_cli.core.utils import UsageError

        if not re.fullmatch(r"[0-9]+", self.vep_cache_version):
            raise UsageError(f"Invalid --vep-cache-version {self.vep_cache_version!r}.")

    def write_folders(self) -> Iterator[Path]:
        # An unindexed .vcf.gz input is indexed beside itself.
        path = self.input.expanduser()
        yield path if path.is_dir() else path.parent


@dataclass(frozen=True, kw_only=True)
class _VepCacheParams(Params):
    engine: str | None = engine_param()
    species: str = param("homo_sapiens", help="Species name (default: homo_sapiens)")
    assembly: str = param(
        "GRCh38",
        help="Assembly (default: GRCh38; T2T-CHM13v2.0 with vep-rs)",
        choices=ASSEMBLIES,
    )
    vep_version: str = param("116", help="Ensembl release version (default: 116)")
    vep_cache: Path | None = param(
        None,
        help="Path to VEP cache directory",
        doc="VEP cache folder (default: config vep_cache_directory, else the "
        "vep folder of the reference library ref names, else ~/.vep).",
        path="directory",
        config_key="vep_cache_directory",
    )
    ref: Path | None = param(
        None,
        doc="Reference library folder, or a FASTA in one, whose vep folder "
        "holds the cache when vep_cache isn't set (default: config "
        "reference_fasta's library, else reference_library).",
        flags=("--ref",),
        path="file_or_directory",
        shared=True,
        config_key="reference_fasta",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        from wgsextract_cli.core.utils import UsageError

        # They name the cache's file and folders, which must stay in it.
        if not re.fullmatch(r"[A-Za-z0-9_]+", self.species):
            raise UsageError(f"Invalid --species {self.species!r}.")
        if not re.fullmatch(r"[0-9]+", self.vep_version):
            raise UsageError(f"Invalid --vep-version {self.vep_version!r}.")

    def cache_root(self) -> Path:
        """The cache folder (see the module docstring), ``~`` expanded."""
        from .._params import with_config_defaults

        # A server request's Params aren't filled from config; this is.
        filled = with_config_defaults(self)
        return Path(vep_cache_root(filled.vep_cache, filled.ref))

    def resolved_engine(self) -> VepEngine:
        """The engine whose cache this command uses. ``download`` builds the
        default's; ``verify`` and ``delete`` follow ``annotate vep``, so a setup
        with only an Ensembl VEP cache works on that one."""
        from wgsextract_cli.core.vep_engines import resolve_engine, vep_engine

        from .._params import with_config_defaults

        chosen = with_config_defaults(self).engine
        if self.COMMAND == "vep download":
            return vep_engine(chosen)
        return resolve_engine(chosen, [self.cache_root()], to_run=False)[0]

    def engine_cache_root(self) -> Path:
        """The folder holding the engine's caches: the cache folder itself for
        Ensembl VEP, its ``vep-rs`` folder for vep-rs."""
        return self.resolved_engine().cache_root(self.cache_root())

    def version_dir(self) -> Path:
        """The folder of this species, release and assembly in the cache."""
        return (
            self.engine_cache_root()
            / self.species
            / f"{self.vep_version}_{self.assembly}"
        )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        yield "vep_cache", self.cache_root()


@dataclass(frozen=True, kw_only=True)
class VepDownloadParams(_VepCacheParams):
    """Download and unpack Ensembl's VEP cache (see the module docstring).

    The download resumes after an interruption or cancellation; a checksum
    mismatch deletes it. A cancelled run removes the tarball and what it
    unpacked; an unpacked cache replaces the same release's old one."""

    COMMAND = "vep download"

    mirror: str = param(
        "uk",
        help="Ensembl FTP mirror to use (default: uk)",
        choices=("ebi", "uk"),
    )
    variations: bool = param(
        True,
        help="vep-rs: include known variants (Existing_variation, 1000 Genomes "
        "frequencies, not gnomAD; ~15 GB; default: on)",
        doc="vep-rs: include Ensembl's known variants (Existing_variation, "
        "1000 Genomes frequencies; ~15 GB). Ensembl publishes no gnomAD "
        "frequencies to build from: use `annotate gnomad` for those.",
        action="boolean_optional",
    )

    def write_folders(self) -> Iterator[Path]:
        yield self.cache_root()


@dataclass(frozen=True, kw_only=True)
class VepVerifyParams(_VepCacheParams):
    """Check an unpacked VEP cache (see the module docstring). Warns about a
    missing ``info.txt`` or chromosome folder (metric ``missing_chromosomes``)
    and fails when the folder, its ``info.txt`` or every chromosome is
    missing."""

    COMMAND = "vep verify"


@dataclass(frozen=True, kw_only=True)
class VepDeleteParams(_VepCacheParams):
    """Delete one release and assembly of an unpacked VEP cache (see the
    module docstring), with any download of it left in the cache folder."""

    COMMAND = "vep delete"
    DELETES = True

    def write_folders(self) -> Iterator[Path]:
        yield self.cache_root()
