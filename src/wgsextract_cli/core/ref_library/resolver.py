import functools
import logging
import os
import subprocess
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import NamedTuple

from wgsextract_cli.core import execution_context, read_scope, sample_workspace
from wgsextract_cli.core.alignment.metadata import (
    get_bam_header,
    get_vcf_build,
    vcf_metadata_build_hint,
)
from wgsextract_cli.core.builds import (
    HG37_BUILD_ALIASES,
    HG38_BUILD_ALIASES,
    build_from_chr1_length,
    build_from_path,
    canonical_build,
    is_hg37_build,
    is_hg38_build,
)
from wgsextract_cli.core.constants import REF_GENOME_FILENAMES
from wgsextract_cli.core.paths import PathInput, expand_path
from wgsextract_cli.core.ref_library.assets import (
    ReferenceProbe,
    ReferenceProbeLimit,
    build_hint,
    fasta_build,
    fasta_index_build,
    find_fasta_by_signature,
    find_reference_fasta,
    find_reference_target_tab,
    is_fasta_path,
    library_of_genomes_dir,
    read_fai_lengths,
    reference_dict_path,
    reference_fasta_candidates,
    reference_genomes_dir,
    resolve_input_reference_fasta,
    resolve_input_target_tab,
    sequence_signature,
)
from wgsextract_cli.core.ref_library.layout import DOWNLOAD_DIRS
from wgsextract_cli.core.ref_library.models import identify_reference, sequence_lengths
from wgsextract_cli.core.sample_context import WorkspaceBeyondBounds, known_within

_UNKNOWN_SIGNATURE = "0" * 32
_PREFLIGHT_PROBE = ReferenceProbe()

# Annotation track -> (config_key, filename prefix, preferred extensions).
ANNOTATION_TRACK_SPECS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "clinvar": ("clinvar_vcf_path", "clinvar", (".vcf.gz",)),
    "revel": ("revel_tsv_path", "revel", (".tsv.gz", ".vcf.gz")),
    "phylop": ("phylop_tsv_path", "phylop", (".bw", ".tsv.gz", ".vcf.gz")),
    "cadd": ("cadd_tsv_path", "cadd", (".tsv.gz",)),
    "cadd_indel": ("cadd_indel_tsv_path", "cadd_indel", (".tsv.gz",)),
    "gerp": ("gerp_bigwig_path", "gerp", (".bw", ".bigWig")),
    # The v4.1 allele-frequency table (`ref gnomad --release 4.1`) wins over
    # the v2.1.1 exome VCF when both are installed.
    "gnomad": ("gnomad_vcf_path", "gnomad", (".tsv.gz", ".vcf.bgz", ".vcf.gz")),
    "spliceai": ("spliceai_vcf_path", "spliceai", (".vcf.gz", ".vcf.bgz")),
    "alphamissense": (
        "alphamissense_vcf_path",
        "alphamissense",
        (".tsv.gz", ".vcf.gz", ".vcf.bgz"),
    ),
    "pharmgkb": ("pharmgkb_vcf_path", "pharmgkb", (".vcf.gz", ".vcf.bgz", ".tsv.gz")),
}


def annotation_search_groups(resource_roots: Sequence[str]) -> list[list[str]]:
    """Per resource root: the root, then downloads/ and ref/ as one place,
    so a better-ranked name (gnomAD v4.1 over v2.1.1) wins across both."""
    return [
        [str(Path(root, d)) for d in group]
        for root in resource_roots
        for group in ([""], DOWNLOAD_DIRS)
    ]


def _first_existing(
    search_dirs: Sequence[str],
    names: Sequence[str],
    *,
    exists: Callable[[Path], bool] = Path.exists,
) -> str | None:
    for search_dir in search_dirs:
        if not read_scope.may_follow(search_dir) or not Path(search_dir).is_dir():
            continue
        for name in names:
            potential = Path(search_dir, name)
            if exists(potential):
                return str(potential)
    return None


def resolve_annotation_file(
    configured_path: object,
    prefix: str,
    extensions: Sequence[str],
    search_groups: Sequence[Sequence[str]],
    build: str | None,
    *,
    exists: Callable[[Path], bool] = Path.exists,
) -> str | None:
    """Resolve an annotation file across folder groups and build aliases:
    group by group, the best-ranked name in any folder of a group."""
    if isinstance(configured_path, str) and configured_path:
        expanded = expand_path(configured_path)
        if exists(Path(expanded)):
            return expanded

    if not build:
        return None

    aliases = [build]
    if is_hg38_build(build):
        aliases.extend([*sorted(HG38_BUILD_ALIASES), "GRCh38"])
    elif is_hg37_build(build):
        aliases.extend([*sorted(HG37_BUILD_ALIASES), "GRCh37"])
    names = [f"{prefix}_{alias}{ext}" for alias in aliases for ext in extensions]
    names.extend(f"{prefix}{ext}" for ext in extensions)

    for group in search_groups:
        for name in names:
            found = _first_existing(group, [name], exists=exists)
            if found:
                return found
    return None


def resolve_annotation_track(
    track: str,
    resource_roots: Sequence[str],
    build: str | None,
    *,
    exists: Callable[[Path], bool] = Path.exists,
) -> str | None:
    """Resolve a named annotation track via config overrides, resource roots, and build aliases."""
    spec = ANNOTATION_TRACK_SPECS.get(track)
    if spec is None:
        return None
    from wgsextract_cli.core.config import settings

    config_key, prefix, extensions = spec
    groups = annotation_search_groups(resource_roots)
    return resolve_annotation_file(
        settings.get(config_key), prefix, extensions, groups, build, exists=exists
    )


def find_liftover_chain(
    resource_roots: Sequence[str],
    build: str | None,
    *,
    exists: Callable[[Path], bool] = Path.exists,
) -> str | None:
    """Find the hg38->hg19 liftOver chain across resource roots in runtime order."""
    if not (build and is_hg38_build(build)):
        return None
    dirs = [
        str(Path(root, sub))
        for root in resource_roots
        for sub in ("", *DOWNLOAD_DIRS, "microarray")
    ]
    return _first_existing(dirs, ["hg38ToHg19.over.chain.gz"], exists=exists)


@functools.cache
def _warn_missing_configured_library(path: str) -> None:
    """Once per run: a configured library that isn't there finds no data."""
    from wgsextract_cli.core.config import get_config_path

    logging.warning(
        f"reference_library in {get_config_path()} is {path}, which doesn't "
        "exist. Point it at your reference library, or pass --ref."
    )


class LibraryRoots(NamedTuple):
    """Where a ``--ref`` points: the library root, an explicit FASTA, and the
    FASTA's own folder when it is kept outside any library."""

    root: str | None
    fasta: str | None = None
    beside_fasta: str | None = None

    def resource_root(self, *relpaths: str) -> str | None:
        """The first of ``beside_fasta`` and ``root`` holding one of
        ``relpaths``, else ``root``, where missing resources are downloaded or
        built."""
        roots = [d for d in (self.beside_fasta, self.root) if d]
        return next(
            (r for r in roots if any(Path(r, p).exists() for p in relpaths)),
            self.root,
        )


def library_roots(root_path: PathInput | None) -> LibraryRoots:
    """The library folders ``root_path`` (a library, or a FASTA) names, else
    the configured reference_library's, without searching the library."""
    from wgsextract_cli.core.config import settings

    root = expand_path(root_path) if root_path is not None else None
    if not root:
        configured = settings.get("reference_library")
        root = expand_path(configured) if configured else None
    if not root or not (Path(root).is_file() and is_fasta_path(root)):
        return LibraryRoots(root)
    fasta_dir = Path(root).parent
    # A FASTA in a library's genomes folder belongs to that library, whose root
    # holds the ploidy files, liftover chains and annotation data.
    owner = library_of_genomes_dir(fasta_dir)
    if owner:
        return LibraryRoots(owner, root)
    # A FASTA kept outside any library chooses only the sequence.
    configured = settings.get("reference_library")
    if isinstance(configured, str) and configured:
        library = expand_path(configured)
        if Path(library).is_dir() and library != str(fasta_dir):
            return LibraryRoots(library, root, str(fasta_dir))
    return LibraryRoots(str(fasta_dir), root)


def reference_search_dirs(
    root: PathInput, input_path: PathInput | None = None
) -> list[str]:
    """Reference search folders in worker precedence: library first, then beside the input."""
    candidates = [str(root), reference_genomes_dir(root)]
    if input_path:
        candidates.append(str(Path(input_path).parent))
    return list(
        dict.fromkeys(path for path in candidates if read_scope.may_follow(path))
    )


def default_reference_fasta(
    root: PathInput,
    root_path: PathInput | None = None,
    input_path: PathInput | None = None,
    *,
    probe: ReferenceProbe | None = None,
) -> str | None:
    """Default reference FASTA using worker precedence: known library names, then library scan, then beside the input."""
    for search_dir in reference_search_dirs(root):
        if not Path(search_dir).is_dir():
            continue
        for file_name in REF_GENOME_FILENAMES.values():
            potential = str(Path(search_dir, file_name))
            if read_scope.may_follow(potential) and Path(potential).exists():
                return potential
    return (
        find_reference_fasta(root, input_path, root_path, probe=probe)
        or resolve_input_reference_fasta(input_path, probe=probe)
        or None
    )


def build_from_signature(md5_sig: str | None) -> str | None:
    """Identify the canonical build for a known reference sequence-dictionary MD5."""
    if not md5_sig:
        return None
    from wgsextract_cli.core.constants import REFERENCE_MODELS

    model = REFERENCE_MODELS.get(md5_sig)
    if not model:
        return None
    build = canonical_build(model[0]) or model[0]
    logging.debug(f"ReferenceLibrary: Identified build as {build} from MD5")
    return build


def _own_build(fasta: str, probe: ReferenceProbe | None) -> str | None:
    """The build a FASTA is re-resolved by: its own chr1 length, else its
    name (human_g1k_v37 names no build)."""
    return fasta_index_build(fasta, probe=probe) or build_from_path(Path(fasta).name)


def reresolve_reference_for_build(
    root: PathInput,
    guessed: str | None,
    build: str | None,
    *,
    explicit: bool = False,
    warn: bool = True,
    probe: ReferenceProbe | None = None,
) -> str | None:
    """Swap a guessed FASTA for one of the detected build when they disagree.

    A FASTA the user named is kept (with a warning); a guessed one with no
    replacement is dropped, so commands ask for --ref instead of calling
    variants against the wrong build."""
    target = canonical_build(build)
    if not guessed or not target:
        return guessed
    path_build = _own_build(guessed, probe)
    if not path_build or path_build == target:
        return guessed

    if explicit:
        if warn:
            logging.warning(
                f"{guessed} looks like {path_build}, but the input is {build}; "
                "using it as given."
            )
        return guessed
    logging.debug(
        f"Build mismatch detected (Build={build}, Path={guessed}). Re-resolving FASTA..."
    )
    for search_dir in reference_search_dirs(root):
        if not Path(search_dir).is_dir():
            continue
        for key, file_name in REF_GENOME_FILENAMES.items():
            if build_from_path(f"{key} {file_name}") != target:
                continue
            potential = str(Path(search_dir, file_name))
            if read_scope.may_follow(potential) and Path(potential).exists():
                return potential
    if warn:
        logging.warning(
            f"The input is {build}, but the reference library has no {build} "
            f"genome (it has {Path(guessed).name}); pass --ref <FASTA>."
        )
    return None


class ReferenceSelection(NamedTuple):
    """Preflight's view of ``ReferenceLibrary``'s FASTA: the same FASTA, or
    ``unconfirmed``, the index, manifest or folder beyond the probe's bounds.
    ``needs_records`` is an input VCF whose header names no build: execution
    reads its records for one, which may swap or drop ``fasta``, a guess."""

    fasta: Path | None
    unconfirmed: Path | None = None
    needs_records: Path | None = None


def resolve_metadata_reference(
    root_path: PathInput | None,
    *,
    md5_sig: str | None,
    header: str = "",
    input_path: PathInput | None = None,
    probe: ReferenceProbe = _PREFLIGHT_PROBE,
) -> ReferenceSelection:
    """``ReferenceLibrary``'s FASTA, selected by the same code in probe mode:
    from the input's ``header`` instead of samtools, recording no sample facts
    and never opening online-only files or anything beyond ``probe``'s
    bounds."""
    with (
        execution_context.bound(approved_online_only=frozenset()),
        sample_workspace.recording_paused(),
    ):
        try:
            library = ReferenceLibrary(
                root_path,
                md5_sig,
                skip_full_search=True,
                input_path=input_path,
                verify_download=False,
                header=header,
                probe=probe,
            )
        except ReferenceProbeLimit as limit:
            return ReferenceSelection(None, limit.path)
        except OSError as error:  # an unlistable folder stops execution too
            # Without a filename, the library root stands in: still unconfirmed.
            filename = error.filename or library_roots(root_path).root or root_path
            return ReferenceSelection(None, Path(filename or "."))
    fasta, needs_records = library.fasta, library.needs_records
    return ReferenceSelection(
        Path(fasta) if fasta else None,
        needs_records=Path(needs_records) if needs_records else None,
    )


class ReferenceLibrary:
    """Helper to manage and resolve reference genome paths."""

    # The folder of an explicit FASTA kept outside any library: its resources
    # are searched before the configured library's (#429).
    beside_fasta: str | None = None

    def __init__(
        self,
        root_path: PathInput | None,
        md5_sig: str | None = None,
        skip_full_search: bool = False,
        input_path: PathInput | None = None,
        *,
        verify_download: bool = True,
        header: str | None = None,
        probe: ReferenceProbe | None = None,
    ) -> None:
        """``header`` is the input's, when the caller has read it; ``probe``
        bounds every read, for preflight."""
        from wgsextract_cli.core.config import settings

        root_path = expand_path(root_path) if root_path is not None else None
        input_path = expand_path(input_path) if input_path is not None else None
        if not root_path:
            configured = settings.get("reference_library")
            if (
                isinstance(configured, str)
                and not Path(expand_path(configured)).is_dir()
            ):
                _warn_missing_configured_library(expand_path(configured))
        library = library_roots(root_path)
        self.root: str | None = library.root
        self.md5: str | None = md5_sig
        self.input_path: str | None = input_path
        if isinstance(self.input_path, str):
            self.input_path = expand_path(self.input_path)
        self.fasta: str | None = None
        self.dict_file: str | None = None
        self.fai: str | None = None
        self.liftover_chain: str | None = None
        self.ref_vcf_tab: str | None = None
        self.clinvar_vcf: str | None = None
        self.revel_file: str | None = None
        self.phylop_file: str | None = None
        self.cadd_file: str | None = None
        self.cadd_indel_file: str | None = None
        self.gerp_file: str | None = None
        self.gnomad_vcf: str | None = None
        self.spliceai_vcf: str | None = None
        self.alphamissense_vcf: str | None = None
        self.pharmgkb_vcf: str | None = None
        self.vep_cache: str | None = None
        self.build: str | None = None
        self._confirmed_input_build: str | None = None
        self._validated_fasta_build: str | None = None
        self._assembly_build: str | None = None
        self._probe = probe
        # A probe's input VCF whose header names no build: execution reads
        # its records for one, which may swap a guessed FASTA of a known build.
        self._vcf_needing_records: str | None = None
        self.needs_records: str | None = None

        if not self.root:
            return

        self.fasta = library.fasta
        if self.fasta and not read_scope.may_follow(self.fasta):
            self.fasta = None
        self.beside_fasta = library.beside_fasta

        explicit_fasta = bool(self.fasta)
        signature_match = False
        if not self.fasta:
            self.fasta = self._fasta_matching_signature()
            signature_match = bool(self.fasta)
        if not self.fasta:
            self.fasta = self._default_fasta(root_path)

        header_target = input_path or (
            root_path if root_path and Path(root_path).is_file() else None
        )
        if header_target != input_path or (header is None and probe is not None):
            # ``header`` is the input's; a probe never runs samtools.
            header = None if probe is None else ""
        self.build = self._detect_build(header_target, root_path, header)
        if not signature_match:
            if (
                self._vcf_needing_records
                and self.fasta
                and not explicit_fasta
                and _own_build(self.fasta, probe)
            ):
                self.needs_records = self._vcf_needing_records
            self._reresolve_fasta_for_build(explicit_fasta)

        if probe is not None:
            return
        self._resolve_vep_cache(settings.get("vep_cache_directory"))

        if not self.fasta:
            # Annotating a VCF needs only the build and the library's data files.
            if not skip_full_search:
                self._resolve_annotation_files()
            return

        if verify_download:
            self.verify_fasta()
        self.fai = self.fasta + ".fai" if Path(self.fasta + ".fai").exists() else None
        dict_file = reference_dict_path(self.fasta)
        self.dict_file = dict_file if Path(dict_file).exists() else None

        if skip_full_search:
            return

        self._resolve_ref_vcf_tab()
        self._resolve_annotation_files()

    # --- FASTA resolution -------------------------------------------------

    def verify_fasta(self) -> None:
        """Check a resolved managed FASTA before analysis, not during preflight.
        A server job skips verification when the FASTA or its download manifest
        is online-only and undisclosed by admission: reading either would
        download it. Nothing records the FASTA as checked, so a tool that then
        reads an online-only FASTA must still refuse it
        (``refuse_unapproved_online_only_reference``)."""
        from .download_manifest import manifest_path, verify_if_recorded

        if not self.fasta:
            return
        fasta = Path(self.fasta)
        if execution_context.current().server_job and (
            execution_context.is_unapproved_online_only(fasta)
            or execution_context.is_unapproved_online_only(manifest_path(fasta))
        ):
            return
        verify_if_recorded(fasta)

    def _genome_dirs(self) -> list[str]:
        assert self.root is not None
        return reference_search_dirs(self.root)

    def matching_alignment_fastas(self, lengths: dict[str, int]) -> list[str]:
        """Find indexed library FASTAs with exactly the alignment's names and lengths."""
        if not self.root or not lengths:
            return []
        candidates = [
            path
            for directory in self._genome_dirs()
            for path in reference_fasta_candidates(directory)
        ]
        if self.beside_fasta and self.fasta:
            candidates.append(self.fasta)
        matches: dict[Path, str] = {}
        for path in candidates:
            if (
                path.lower().endswith((".gz", ".bgz"))
                and not Path(path + ".gzi").is_file()
            ):
                continue
            if read_fai_lengths(path) == lengths:
                matches.setdefault(Path(path).resolve(), path)
        return list(matches.values())

    def _fasta_matching_signature(self) -> str | None:
        """Pick the FASTA whose sequence dictionary matches the input's: from the
        library, else beside the input (a dataset that ships its reference)."""
        if not self.md5 or self.md5 == _UNKNOWN_SIGNATURE:
            return None
        assert self.root is not None
        search_dirs = reference_search_dirs(self.root, self.input_path)
        fasta = find_fasta_by_signature(search_dirs, self.md5, probe=self._probe)
        if fasta:
            logging.debug(f"ReferenceLibrary: {fasta} matches signature {self.md5}")
        return fasta

    def _default_fasta(self, root_path: str | None) -> str | None:
        assert self.root is not None
        return default_reference_fasta(
            self.root, root_path, self.input_path, probe=self._probe
        )

    def _reresolve_fasta_for_build(self, explicit: bool) -> None:
        """Swap a guessed FASTA for one of the detected build when they disagree.

        A FASTA the user named is kept (with a warning); a guessed one with no
        replacement is dropped, so commands ask for --ref instead of calling
        variants against the wrong build."""
        assert self.root is not None
        self.fasta = reresolve_reference_for_build(
            self.root,
            self.fasta,
            self.build,
            explicit=explicit,
            warn=self._probe is None,
            probe=self._probe,
        )

    # --- Build detection --------------------------------------------------

    def _detect_build(
        self, header_target: str | None, root_path: str | None, header: str | None
    ) -> str | None:
        from wgsextract_cli.core.variant_files import is_vcf_path

        sample = header_target if header_target == self.input_path else None
        fact = self._known_build(sample) if sample else None
        build = None
        is_vcf = bool(header_target and is_vcf_path(header_target))
        if fact is not None:
            build = canonical_build(str(fact.value))
            if fact.confidence == "high":
                self._confirmed_input_build = build
        elif header_target:
            build, method, confidence = self._build_from_header(
                header_target, is_vcf, header, probe=self._probe is not None
            )
            if confidence == "high":
                self._confirmed_input_build = build
            if self._probe is not None and is_vcf and not build:
                self._vcf_needing_records = header_target
            if sample and build:
                sample_workspace.record(
                    "build", sample, build, method=method, confidence=confidence
                )
        # An input VCF's reference declaration is useful when selecting an
        # annotation FASTA, but cannot confirm a ploidy preset.
        if is_vcf and build:
            return build
        return (
            self.confirmed_build
            or self._build_from_signature()
            or build
            or (fasta_build(self.fasta, probe=self._probe) if self.fasta else None)
            or build_hint(self.resource_roots[0], self.input_path, root_path)
            or None
        )

    def _known_build(self, sample: str) -> sample_workspace.Fact | None:
        if self._probe is None:
            return sample_workspace.known("build", sample)
        try:
            return known_within("build", sample, max_bytes=self._probe.max_index_bytes)
        except WorkspaceBeyondBounds as beyond:
            raise ReferenceProbeLimit(beyond.path) from None

    def _build_from_signature(self) -> str | None:
        return build_from_signature(self.md5)

    @staticmethod
    def _build_from_header(
        header_target: str, is_vcf: bool, header: str | None, *, probe: bool
    ) -> tuple[str | None, str, sample_workspace.Confidence]:
        try:
            header = get_bam_header(header_target) if header is None else header
        except (
            OSError,
            subprocess.SubprocessError,
            RuntimeError,
            ValueError,
            TypeError,
        ) as e:
            logging.debug(f"ReferenceLibrary: Error reading header: {e}")
            header = ""
        lengths = sequence_lengths(header)
        if is_vcf:
            if build := build_from_chr1_length(lengths):
                return build, "VCF header contig lengths", "high"
            return (
                # A probe never reads the VCF's records or other FASTAs.
                vcf_metadata_build_hint(header)
                if probe
                else get_vcf_build(header_target, header=header),
                "VCF reference hint",
                "low",
            )
        model = (
            identify_reference(header, sequence_signature(lengths)) if lengths else None
        )
        if model:
            confidence: sample_workspace.Confidence = (
                "low" if model.evidence == "contig count" else "high"
            )
            return (
                canonical_build(model.name),
                f"alignment {model.evidence}",
                confidence,
            )
        return None, "alignment header contigs", "low"

    # --- Companion resources ----------------------------------------------

    def set_assembly(self, build: str) -> None:
        """Record an explicit assembly; calling code must validate it first."""
        self._assembly_build = self.build = build

    def set_validated_fasta_build(self, build: str | None) -> None:
        """Retain the calling reference's evidence, even without on-disk indexes."""
        self._validated_fasta_build = build
        if build and not (self._assembly_build or self._confirmed_input_build):
            self.build = build

    @property
    def confirmed_build(self) -> str | None:
        """Build safe for coordinate-dependent defaults, without name or count guesses."""
        return (
            self._assembly_build
            or self._confirmed_input_build
            or self._validated_fasta_build
            or (
                fasta_index_build(self.fasta, probe=self._probe) if self.fasta else None
            )
        )

    @property
    def gtex_file(self) -> str | None:
        """Return the installed pinned GTEx track, if available."""
        from wgsextract_cli.core import gtex_data

        table = gtex_data.path(self.root)
        return str(table) if gtex_data.installed(table) else None

    @property
    def regulatory_file(self) -> str | None:
        """Complete installed SCREEN track, before its content verification."""
        from wgsextract_cli.core import regulatory_data

        table = regulatory_data.path(self.root)
        return str(table) if regulatory_data.provenance(table) else None

    @property
    def ploidy_file(self) -> str | None:
        """Find the confirmed build's ploidy file, or build-agnostic ploidy.txt."""
        build = self.confirmed_build
        names = [f"ploidy_{build}.txt"] if build else []
        return self._first_existing_file(
            self._resource_dirs("", *DOWNLOAD_DIRS, "microarray"),
            [*names, "ploidy.txt"],
        )

    def _resolve_vep_cache(self, configured_vep_cache: object) -> None:
        if (
            isinstance(configured_vep_cache, str)
            and configured_vep_cache
            and Path(configured_vep_cache).is_dir()
        ):
            self.vep_cache = configured_vep_cache
            return
        # `vep download` writes into the library, so only its cache is used.
        assert self.root is not None
        for search_dir in [self.root, str(Path(self.root, "vep"))]:
            if Path(search_dir).is_dir() and any(
                f.endswith(("_GRCh38", "_GRCh37")) for f in os.listdir(search_dir)
            ):
                self.vep_cache = search_dir
                return
            vep_sub = str(Path(search_dir, "vep"))
            if Path(vep_sub).is_dir():
                self.vep_cache = vep_sub
                return

    def _resolve_ref_vcf_tab(self) -> None:
        """Microarray target: All_SNPs_<build>_ref.tab.gz, else a generic SNP VCF.

        Never the bootstrap's snps_<build>.vcf.gz: it holds only Y-chromosome SNPs,
        so every kit made from it was empty. Without a genome-wide target,
        microarray builds one from the chip templates.
        """
        subdirs = ["microarray", "", *DOWNLOAD_DIRS]
        tab_names: list[str] = []
        if self.build:
            build = self.build.lower()
            alt_build = {"hg38": "grch38", "hg19": "grch37"}.get(build)
            spellings = [build, build.upper()]
            if alt_build:
                spellings += [alt_build, alt_build.upper(), f"GRCh{build[-2:]}"]
            tab_names = list(
                dict.fromkeys(f"All_SNPs_{name}_ref.tab.gz" for name in spellings)
            )
            subdirs += [
                str(Path("microarray", self.build)),
                self.build,
                *(str(Path(d, self.build)) for d in DOWNLOAD_DIRS),
            ]
            if alt_build:
                subdirs += [
                    alt_build,
                    *(str(Path(d, alt_build)) for d in DOWNLOAD_DIRS),
                ]
        generic_names = ["All_SNPs.vcf.gz", "common_all.vcf.gz"]
        walk_subdirs = [
            "microarray",
            *DOWNLOAD_DIRS,
            str(Path("genomes", "microarray")),
        ]

        def search(root: str) -> Iterator[str | None]:
            dirs = [str(Path(root, d)) for d in subdirs]
            walk = [str(Path(root, d)) for d in walk_subdirs]
            yield self._first_existing_file(dirs, tab_names)
            yield self._walk_for_file(walk, tab_names)
            if root == self.resource_roots[0]:
                yield resolve_input_target_tab(self.input_path)
            yield self._first_existing_file(dirs, generic_names)
            yield find_reference_target_tab(root, self.build or "")
            yield self._walk_for_file(walk, generic_names)

        # Every candidate in the FASTA's folder comes before the library's.
        self.ref_vcf_tab = next(
            (found for root in self.resource_roots for found in search(root) if found),
            resolve_input_target_tab(self.input_path) or None,
        )

    def _resolve_annotation_files(self) -> None:
        self.clinvar_vcf = resolve_annotation_track(
            "clinvar", self.resource_roots, self.build
        )
        self.revel_file = resolve_annotation_track(
            "revel", self.resource_roots, self.build
        )
        self.phylop_file = resolve_annotation_track(
            "phylop", self.resource_roots, self.build
        )
        self.cadd_file = resolve_annotation_track(
            "cadd", self.resource_roots, self.build
        )
        self.cadd_indel_file = resolve_annotation_track(
            "cadd_indel", self.resource_roots, self.build
        )
        self.gerp_file = resolve_annotation_track(
            "gerp", self.resource_roots, self.build
        )
        self.gnomad_vcf = resolve_annotation_track(
            "gnomad", self.resource_roots, self.build
        )
        self.spliceai_vcf = resolve_annotation_track(
            "spliceai", self.resource_roots, self.build
        )
        self.alphamissense_vcf = resolve_annotation_track(
            "alphamissense", self.resource_roots, self.build
        )
        self.pharmgkb_vcf = resolve_annotation_track(
            "pharmgkb", self.resource_roots, self.build
        )
        self.liftover_chain = find_liftover_chain(self.resource_roots, self.build)

    @property
    def resource_roots(self) -> list[str]:
        """Folders searched for library resources, in order."""
        return [d for d in (self.beside_fasta, self.root) if d]

    def resource_root(self, *relpaths: str) -> str | None:
        """The first resource root holding one of relpaths, else the library
        root, where missing resources are downloaded or built."""
        return next(
            (
                root
                for root in self.resource_roots
                if any(Path(root, p).exists() for p in relpaths)
            ),
            self.root,
        )

    def _resource_dirs(self, *subdirs: str) -> list[str]:
        """Each resource root's subdirectories, root by root."""
        return [str(Path(root, d)) for root in self.resource_roots for d in subdirs]

    def searched_description(self) -> str:
        """The resource roots, for errors about a missing library file."""
        return ", ".join(self.resource_roots) or "no reference library configured"

    @staticmethod
    def _first_existing_file(search_dirs: list[str], names: list[str]) -> str | None:
        for search_dir in search_dirs:
            if not Path(search_dir).is_dir():
                continue
            for name in names:
                potential = str(Path(search_dir, name))
                if Path(potential).exists():
                    return potential
        return None

    @staticmethod
    def _walk_for_file(search_roots: list[str], names: list[str]) -> str | None:
        for search_root in search_roots:
            if not Path(search_root).is_dir():
                continue
            for current_dir, _, files in os.walk(search_root):
                for name in names:
                    if name in files:
                        return str(Path(current_dir, name))
        return None

    def _resolve_annotation_file(
        self,
        configured_path: object,
        prefix: str,
        extensions: list[str],
        search_groups: list[list[str]],
    ) -> str | None:
        """Resolve an annotation file across folder groups and build aliases:
        group by group, the best-ranked name in any folder of a group."""
        return resolve_annotation_file(
            configured_path, prefix, extensions, search_groups, self.build
        )


def header_contig_lengths(header: str) -> dict[str, int]:
    """Contig lengths from BAM @SQ lines, else from VCF ##contig lines."""
    return sequence_lengths(header)
