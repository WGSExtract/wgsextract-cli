import functools
import logging
import os
import subprocess
import sys
from collections.abc import Collection, Iterator
from contextlib import nullcontext
from pathlib import Path
from typing import NamedTuple

from wgsextract_cli.core import (
    execution_context,
    online_only,
    read_scope,
    sample_workspace,
)
from wgsextract_cli.core.alignment.metadata import (
    get_bam_header,
    get_vcf_build,
    vcf_metadata_build_hint,
)
from wgsextract_cli.core.builds import (
    build_from_contig_lengths,
    build_from_path,
    canonical_build,
    detect_build,
    has_contig_build_conflict,
)
from wgsextract_cli.core.constants import REF_GENOME_FILENAMES
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.paths import PathInput, expand_path
from wgsextract_cli.core.ref_library.annotation_resolver import (
    find_liftover_chain,
    resolve_annotation_track,
)
from wgsextract_cli.core.ref_library.assets import (
    ReferenceProbe,
    ReferenceProbeLimit,
    build_hint,
    default_reference_library,
    fasta_build,
    fasta_index_build,
    find_fasta_by_signature,
    find_reference_fasta,
    find_reference_target_tab,
    first_installed_ploidy_file,
    header_sequences,
    is_fasta_path,
    library_of_genomes_dir,
    online_only_fasta_candidates,
    read_dict_sequences,
    read_fai_lengths,
    reference_dict_path,
    reference_directory_entries,
    reference_fasta_candidates,
    reference_genomes_dir,
    resolve_input_reference_fasta,
    resolve_input_target_tab,
    sequence_signature,
)
from wgsextract_cli.core.ref_library.layout import DOWNLOAD_DIRS
from wgsextract_cli.core.ref_library.models import (
    declared_contig_names,
    identify_reference,
    sequence_lengths,
)
from wgsextract_cli.core.sample_context import WorkspaceBeyondBounds, known_within

_UNKNOWN_SIGNATURE = "0" * 32
_PREFLIGHT_PROBE = ReferenceProbe()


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
    if root and (is_network_path(root) or not read_scope.may_follow(root)):
        return LibraryRoots(None)
    if not root or not (is_fasta_path(root) and Path(root).is_file()):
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
        if (
            not is_network_path(library)
            and read_scope.may_follow(library)
            and Path(library).is_dir()
            and library != str(fasta_dir)
        ):
            return LibraryRoots(library, root, str(fasta_dir))
    return LibraryRoots(str(fasta_dir), root)


# Commands that search the default library, where `ref get` installs and
# which `ref list` shows, when config.toml sets no reference_library (#2859).
# Every other worker searches no library then (#2291). Preflight and job
# admission resolve these commands' references from the same root.
DEFAULT_LIBRARY_OPERATIONS = frozenset({"inspect", "qc/coverage"})


class DefaultLibraryRoot(NamedTuple):
    """The reference root a ``DEFAULT_LIBRARY_OPERATIONS`` command resolves
    from, and whether it is the unconfigured default library, which selects
    a FASTA only on a signature match (``ReferenceLibrary(matching_only=True)``)."""

    root: PathInput | None
    matching_only: bool


def default_library_root(specified: PathInput | None) -> DefaultLibraryRoot:
    """``specified``, else the default library when no reference_library is
    configured (else None, which ``library_roots`` reads as that library)."""
    from wgsextract_cli.core.config import settings

    if specified is not None or settings.get("reference_library"):
        return DefaultLibraryRoot(specified, False)
    return DefaultLibraryRoot(default_reference_library(), True)


def default_library_signature(md5_sig: str | None) -> str | None:
    """The input signature a ``DEFAULT_LIBRARY_OPERATIONS`` command resolves
    with: an MD5 embedded in @CO or @RG keeps its case, but FASTA signatures
    and the catalog's are lowercase."""
    return md5_sig.lower() if md5_sig else md5_sig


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


_CANONICAL_BARE_CONTIGS = frozenset(
    {*(str(n) for n in range(1, 23)), "X", "Y", "M", "MT"}
)
# Ordering key for candidate compatibility: exact/full > prefix-only > unknown > incompatible.
_COMPAT_RANK_ORDER = {2: 3, 1: 2, -1: 1, 0: 0}


def _contig_chr_prefix(contigs: Collection[str]) -> bool | None:
    """Whether contig names use a UCSC ``chr`` prefix (True), Ensembl numeric
    names (False), or neither can be determined (None)."""
    if "chr1" in contigs or "CHR1" in contigs:
        return True
    if "1" in contigs:
        return False
    has_chr = any(
        name.lower().startswith("chr") and name[3:].upper() in _CANONICAL_BARE_CONTIGS
        for name in contigs
    )
    has_bare = any(name.upper() in _CANONICAL_BARE_CONTIGS for name in contigs)
    if has_chr and not has_bare:
        return True
    if has_bare and not has_chr:
        return False
    return None


def _candidate_compatibility(
    candidate: str,
    input_sequences: list[dict[str, str]],
    input_contigs: frozenset[str],
    input_lengths: dict[str, int],
    want_chr: bool | None,
    probe: ReferenceProbe | None,
) -> int:
    """Rate a candidate FASTA against the input header without opening sequence data.

    Returns 2 for full compatibility, 1 for matching contig prefix with minor
    differences, -1 when no local .fai/.dict is readable, and 0 for incompatible
    contig naming or zero overlapping contigs.
    """
    from wgsextract_cli.core.calling_reference import alignment_reference_problems

    cand_lengths = read_fai_lengths(candidate, probe=probe)
    cand_dict: list[dict[str, str]] = []
    if not cand_lengths:
        cand_dict = read_dict_sequences(candidate, probe=probe)
        cand_lengths = {
            row["SN"]: int(row["LN"])
            for row in cand_dict
            if "SN" in row and row.get("LN", "").isdigit()
        }
    if not cand_lengths:
        return -1

    cand_chr = _contig_chr_prefix(cand_lengths)
    if want_chr is not None and cand_chr is not None and cand_chr != want_chr:
        return 0

    if input_sequences:
        if not cand_dict and any(seq.get("M5") for seq in input_sequences):
            cand_dict = read_dict_sequences(candidate, probe=probe)
        try:
            problems = alignment_reference_problems(
                input_sequences, cand_lengths, cand_dict
            )
        except (KeyError, ValueError):
            return -1
        if not problems:
            return 2
        if not (input_lengths.keys() & cand_lengths.keys()):
            return 0
        return 1

    declared = input_contigs | input_lengths.keys()
    if declared:
        overlap = declared & cand_lengths.keys()
        if not overlap:
            return 0
        if all(name in cand_lengths for name in declared) and all(
            cand_lengths[name] == length for name, length in input_lengths.items()
        ):
            return 2
        return 1
    return 2 if want_chr is not None and cand_chr == want_chr else -1


def reresolve_reference_for_build(
    root: PathInput,
    guessed: str | None,
    build: str | None,
    *,
    explicit: bool = False,
    warn: bool = True,
    probe: ReferenceProbe | None = None,
    header: str | None = None,
    chr_prefix: bool | None = None,
) -> str | None:
    """Swap a guessed FASTA for one of the detected build and contig naming
    when they disagree.

    A FASTA the user named is kept (with a warning on build mismatch); a guessed
    one with no same-build replacement is dropped, so commands ask for --ref
    instead of calling variants against the wrong build."""
    target = canonical_build(build)
    if not guessed or not target:
        return guessed
    path_build = _own_build(guessed, probe)
    build_mismatch = bool(path_build and path_build != target)

    if explicit:
        if build_mismatch and warn:
            logging.warning(
                f"{guessed} looks like {path_build}, but the input is {build}; "
                "using it as given."
            )
        return guessed

    input_sequences = header_sequences(header) if header else []
    input_contigs = frozenset(declared_contig_names(header)) if header else frozenset()
    input_lengths = sequence_lengths(header) if header else {}
    all_contigs = input_contigs | input_lengths.keys()
    want_chr = (
        chr_prefix
        if chr_prefix is not None
        else (_contig_chr_prefix(all_contigs) if all_contigs else None)
    )
    check_contigs = want_chr is not None or bool(input_sequences) or bool(all_contigs)

    guessed_rank = -1
    if not build_mismatch:
        if not check_contigs:
            return guessed
        guessed_rank = _candidate_compatibility(
            guessed, input_sequences, input_contigs, input_lengths, want_chr, probe
        )
        if guessed_rank == 2:
            return guessed
        logging.debug(
            f"Contig mismatch or missing index metadata detected "
            f"(Build={build}, Path={guessed}, rank={guessed_rank}). "
            "Re-resolving FASTA..."
        )
    else:
        logging.debug(
            f"Build mismatch detected (Build={build}, Path={guessed}). "
            "Re-resolving FASTA..."
        )

    best_candidate: str | None = None
    best_rank = -1
    for search_dir in reference_search_dirs(root):
        if not Path(search_dir).is_dir():
            continue
        for key, file_name in REF_GENOME_FILENAMES.items():
            if build_from_path(f"{key} {file_name}") != target:
                continue
            potential = str(Path(search_dir, file_name))
            if not (read_scope.may_follow(potential) and Path(potential).exists()):
                continue
            if not check_contigs:
                return potential
            rank = _candidate_compatibility(
                potential,
                input_sequences,
                input_contigs,
                input_lengths,
                want_chr,
                probe,
            )
            if rank == 2:
                return potential
            if best_candidate is None or (
                _COMPAT_RANK_ORDER[rank] > _COMPAT_RANK_ORDER[best_rank]
            ):
                best_candidate = potential
                best_rank = rank

    if not build_mismatch:
        if (
            best_candidate is not None
            and _COMPAT_RANK_ORDER[best_rank] > _COMPAT_RANK_ORDER[guessed_rank]
        ):
            return best_candidate
        return guessed
    if best_candidate is not None:
        return best_candidate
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
    # The worker's dispatch build, not necessarily the FASTA's own build.
    build: str | None = None


def resolve_metadata_reference(
    root_path: PathInput | None,
    *,
    md5_sig: str | None,
    header: str = "",
    input_path: PathInput | None = None,
    probe: ReferenceProbe = _PREFLIGHT_PROBE,
    use_online_approvals: bool = False,
    warn_build_mismatch: bool = False,
    matching_only: bool = False,
) -> ReferenceSelection:
    """``ReferenceLibrary``'s FASTA in probe mode: no samtools, sample-fact
    writes or reads beyond ``probe``'s bounds. Only a worker may use the
    job's existing approvals to read online-only metadata."""
    with (
        nullcontext()
        if use_online_approvals
        else execution_context.bound(approved_online_only=frozenset()),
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
                warn_build_mismatch=warn_build_mismatch,
                matching_only=matching_only,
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
        build=None if library.build_needs_records else library.build,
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
        warn_build_mismatch: bool = False,
        matching_only: bool = False,
    ) -> None:
        """``header`` is the input's, when the caller has read it; ``probe``
        bounds every read, for preflight. With ``matching_only``, the FASTA
        is one whose signature (and CHM13 v2.0 chrY M5) matches the input,
        or none: never a default FASTA or a build guess."""
        from wgsextract_cli.core.config import settings

        root_path = expand_path(root_path) if root_path is not None else None
        input_path = expand_path(input_path) if input_path is not None else None
        if not root_path:
            configured = settings.get("reference_library")
            if (
                isinstance(configured, str)
                and not is_network_path(configured)
                and read_scope.may_follow(expand_path(configured))
                and not Path(expand_path(configured)).is_dir()
            ):
                _warn_missing_configured_library(expand_path(configured))
        library = library_roots(root_path)
        self.root: str | None = library.root
        self.beside_fasta = library.beside_fasta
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
        self._explicit_fasta: bool = False
        self._signature_match: bool = False
        self._probe = probe
        self._warn_build_mismatch = probe is None or warn_build_mismatch
        # A buildless VCF's records may change the dispatch build even when
        # they cannot change the selected FASTA (e.g. an explicit --ref).
        self.build_needs_records: str | None = None
        self.needs_records: str | None = None

        if not self.root:
            return

        self.fasta = library.fasta
        if self.fasta and not read_scope.may_follow(self.fasta):
            self.fasta = None

        explicit_fasta = bool(self.fasta)
        self._explicit_fasta = explicit_fasta
        header_target = input_path or (
            root_path if root_path and Path(root_path).is_file() else None
        )
        if header_target != input_path or (header is None and probe is not None):
            # ``header`` is the input's; a probe never runs samtools.
            header = None if probe is None else ""

        effective_header = header
        if (
            not explicit_fasta
            and (not self.md5 or self.md5 == _UNKNOWN_SIGNATURE)
            and self.input_path
            and self.input_path.lower().endswith((".bam", ".cram"))
        ):
            if (
                effective_header is None
                and probe is None
                and Path(self.input_path).is_file()
            ):
                effective_header = get_bam_header(self.input_path) or ""
            if effective_header:
                from wgsextract_cli.core.variant_files import calculate_bam_md5

                computed = calculate_bam_md5("", header=effective_header)
                if computed and computed != _UNKNOWN_SIGNATURE:
                    self.md5 = computed

        signature_match = False
        unresolved_chm13 = False
        if not self.fasta:
            self.fasta = self._fasta_matching_signature(effective_header)
            signature_match = bool(self.fasta)
            self._signature_match = signature_match
            unresolved_chm13 = (
                not self.fasta and self.md5 == "ed9f80c8e04c461cba35dd1b85a2e2e8"
            )
        if matching_only and not signature_match:
            self.fasta = None
            return
        if not self.fasta and not unresolved_chm13:
            self.fasta = self._default_fasta(root_path)

        self.build, detected_header = self._detect_build_with_header(
            header_target, root_path, effective_header
        )
        if not effective_header and detected_header:
            effective_header = detected_header
        if not signature_match and not unresolved_chm13:
            if (
                self.build_needs_records
                and self.fasta
                and not explicit_fasta
                and _own_build(self.fasta, probe)
            ):
                self.needs_records = self.build_needs_records
            if (
                not explicit_fasta
                and effective_header is None
                and probe is None
                and header_target == self.input_path
                and self.input_path
                and Path(self.input_path).is_file()
            ):
                from wgsextract_cli.core.variant_files import is_vcf_path

                if self.input_path.lower().endswith((".bam", ".cram")) or is_vcf_path(
                    self.input_path
                ):
                    effective_header = get_bam_header(self.input_path) or ""
            self._reresolve_fasta_for_build(explicit_fasta, header=effective_header)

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

        self.ref_vcf_tab = self.resolve_ref_vcf_tab()
        self._resolve_annotation_files()

    # --- FASTA resolution -------------------------------------------------

    def verify_fasta(self) -> None:
        """Check a resolved managed FASTA before analysis, not during preflight."""
        if self.fasta:
            verify_reference_fasta(Path(self.fasta))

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

    def _fasta_matching_signature(self, header: str | None = None) -> str | None:
        """Pick the FASTA whose sequence dictionary matches the input's: from the
        library, else beside the input (a dataset that ships its reference)."""
        if not self.md5 or self.md5 == _UNKNOWN_SIGNATURE:
            return None
        assert self.root is not None
        effective_header = header or ""
        if (
            not effective_header
            and self._probe is None
            and self.md5 == "ed9f80c8e04c461cba35dd1b85a2e2e8"
            and self.input_path
            and Path(self.input_path).is_file()
        ):
            from wgsextract_cli.core.variant_files import is_vcf_path

            if self.input_path.lower().endswith((".bam", ".cram")) or is_vcf_path(
                self.input_path
            ):
                from wgsextract_cli.core.alignment.metadata import get_bam_header

                effective_header = get_bam_header(self.input_path) or ""
        search_dirs = reference_search_dirs(self.root, self.input_path)
        fasta = find_fasta_by_signature(
            search_dirs, self.md5, header=effective_header, probe=self._probe
        )
        if fasta:
            logging.debug(f"ReferenceLibrary: {fasta} matches signature {self.md5}")
        return fasta

    def _default_fasta(self, root_path: str | None) -> str | None:
        assert self.root is not None
        return default_reference_fasta(
            self.root, root_path, self.input_path, probe=self._probe
        )

    def _reresolve_fasta_for_build(
        self, explicit: bool, *, header: str | None = None
    ) -> None:
        """Swap a guessed FASTA for one of the detected build and contig naming
        when they disagree.

        A FASTA the user named is kept (with a warning on build mismatch); a
        guessed one with no replacement is dropped, so commands ask for --ref
        instead of calling variants against the wrong build."""
        assert self.root is not None
        self.fasta = reresolve_reference_for_build(
            self.root,
            self.fasta,
            self.build,
            explicit=explicit,
            warn=self._warn_build_mismatch,
            probe=self._probe,
            header=header,
        )

    # --- Build detection --------------------------------------------------

    def _detect_build(
        self, header_target: str | None, root_path: str | None, header: str | None
    ) -> str | None:
        build, _ = self._detect_build_with_header(header_target, root_path, header)
        return build

    def _detect_build_with_header(
        self, header_target: str | None, root_path: str | None, header: str | None
    ) -> tuple[str | None, str | None]:
        from wgsextract_cli.core.variant_files import is_vcf_path

        sample = header_target if header_target == self.input_path else None
        fact = self._known_build(sample) if sample else None
        build = None
        read_header = header
        is_vcf = bool(header_target and is_vcf_path(header_target))
        if fact is not None:
            build = canonical_build(str(fact.value))
            if fact.confidence == "high":
                self._confirmed_input_build = build
        elif header_target:
            # With no sample input, the header probe opens the explicit reference.
            with (
                online_only.reference_read(header_target)
                if sample is None and header is None
                else nullcontext()
            ):
                build, method, confidence, read_header = self._build_from_header(
                    header_target, is_vcf, header, probe=self._probe is not None
                )
            if confidence == "high":
                self._confirmed_input_build = build
            if self._probe is not None and is_vcf and not build:
                self.build_needs_records = header_target
            if sample and build:
                sample_workspace.record(
                    "build", sample, build, method=method, confidence=confidence
                )
        # An input VCF's reference declaration is useful when selecting an
        # annotation FASTA, but cannot confirm a ploidy preset.
        if is_vcf and build:
            return build, read_header
        fasta_evidence = (
            fasta_build(self.fasta, probe=self._probe)
            if self.fasta and self._fasta_build_is_input_evidence
            else None
        )
        # Never infer an input's build from a library folder name or default
        # FASTA; filename hints still consult the input's own file name only.
        hint = build_hint(
            *(
                (self.input_path,)
                if self.input_path and not self._explicit_fasta
                else (self.resource_roots[0], self.input_path, root_path)
            )
        )
        return (
            self.confirmed_build
            or self._build_from_signature()
            or build
            or fasta_evidence
            or hint
            or None
        ), read_header

    def _known_build(self, sample: str) -> sample_workspace.Fact | None:
        max_bytes = self._probe.max_index_bytes if self._probe is not None else None
        if max_bytes is None:
            return sample_workspace.known("build", sample)
        try:
            return known_within("build", sample, max_bytes=max_bytes)
        except WorkspaceBeyondBounds as beyond:
            raise ReferenceProbeLimit(beyond.path) from None

    def _build_from_signature(self) -> str | None:
        return build_from_signature(self.md5)

    @staticmethod
    def _build_from_header(
        header_target: str, is_vcf: bool, header: str | None, *, probe: bool
    ) -> tuple[str | None, str, sample_workspace.Confidence, str]:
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
            if build := build_from_contig_lengths(
                lengths, allowed=("hg19", "hg38", "t2t")
            ):
                return build, "VCF header contig lengths", "high", header
            if has_contig_build_conflict(lengths):
                return None, "VCF header contig lengths", "low", header
            return (
                # A probe never reads the VCF's records or other FASTAs.
                vcf_metadata_build_hint(header)
                if probe
                else get_vcf_build(header_target, header=header),
                "VCF reference hint",
                "low",
                header,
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
                header,
            )
        if build := detect_build(lengths, header=header, include_hg18=False):
            if build in ("hg19", "hg38", "t2t"):
                conf: sample_workspace.Confidence = (
                    "high"
                    if build_from_contig_lengths(lengths, include_hg18=False)
                    else "low"
                )
                method = (
                    "alignment contig lengths"
                    if conf == "high"
                    else "alignment header metadata"
                )
                return build, method, conf, header
        return None, "alignment header contigs", "low", header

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
    def _fasta_build_is_input_evidence(self) -> bool:
        """Whether ``self.fasta`` is evidence about the input (explicitly named,
        matched by sequence dictionary signature, or opened with no input),
        rather than the library's default fallback FASTA."""
        has_input = bool(
            self.input_path or (self.md5 and self.md5 != _UNKNOWN_SIGNATURE)
        )
        return self._explicit_fasta or self._signature_match or not has_input

    @property
    def confirmed_build(self) -> str | None:
        """Build safe for coordinate-dependent defaults, without name or count guesses."""
        return (
            self._assembly_build
            or self._confirmed_input_build
            or self._validated_fasta_build
            or (
                fasta_index_build(self.fasta, probe=self._probe)
                if self.fasta and self._fasta_build_is_input_evidence
                else None
            )
        )

    @property
    def gtex_file(self) -> str | None:
        """Return the installed pinned GTEx track, if available."""
        core_pkg = (__package__ or "").rpartition(".")[0]
        gtex_mod = sys.modules.get(f"{core_pkg}.gtex_data")
        if gtex_mod is not None:
            gtex_path = getattr(gtex_mod, "path", None)
            gtex_installed = getattr(gtex_mod, "installed", None)
            if gtex_path is not None and gtex_installed is not None:
                table = gtex_path(self.root)
                return str(table) if gtex_installed(table) else None
        from wgsextract_cli.core import _gtex_track

        table = _gtex_track.path(self.root)
        return str(table) if _gtex_track.installed(table) else None

    @property
    def regulatory_file(self) -> str | None:
        """Complete installed SCREEN track, before its content verification."""
        core_pkg = (__package__ or "").rpartition(".")[0]
        reg_mod = sys.modules.get(f"{core_pkg}.regulatory_data")
        if reg_mod is not None:
            reg_path = getattr(reg_mod, "path", None)
            reg_provenance = getattr(reg_mod, "provenance", None)
            if reg_path is not None and reg_provenance is not None:
                table = reg_path(self.root)
                return str(table) if reg_provenance(table) else None
        from wgsextract_cli.core import _regulatory_track

        table = _regulatory_track.path(self.root)
        return str(table) if _regulatory_track.provenance(table) else None

    @property
    def ploidy_file(self) -> str | None:
        """Find the confirmed build's ploidy file, or build-agnostic ploidy.txt."""
        build = self.confirmed_build
        names = [f"ploidy_{build}.txt"] if build else []
        candidates = (
            Path(search_dir, name)
            for search_dir in self._resource_dirs("", *DOWNLOAD_DIRS, "microarray")
            if read_scope.may_follow(search_dir) and Path(search_dir).is_dir()
            for name in (*names, "ploidy.txt")
        )
        return first_installed_ploidy_file(candidates) or None

    def _resolve_vep_cache(self, configured_vep_cache: object) -> None:
        if (
            isinstance(configured_vep_cache, str)
            and configured_vep_cache
            and Path(configured_vep_cache).is_dir()
        ):
            self.vep_cache = configured_vep_cache
            return
        # `data get vep` writes into the library, so only its cache is used.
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

    def resolve_ref_vcf_tab(self, *, probe: ReferenceProbe | None = None) -> str | None:
        """Microarray target: All_SNPs_<build>_ref.tab.gz, else a generic SNP VCF.

        Never the bootstrap's snps_<build>.vcf.gz: it holds only Y-chromosome SNPs,
        so every kit made from it was empty. Without a genome-wide target,
        microarray builds one from the chip templates.
        """
        if not self.fasta:
            return None
        probe = probe if probe is not None else self._probe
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
            yield self._walk_for_file(walk, tab_names, probe)
            if root == self.resource_roots[0]:
                yield resolve_input_target_tab(self.input_path, probe=probe)
            yield self._first_existing_file(dirs, generic_names)
            yield find_reference_target_tab(root, self.build or "", probe=probe)
            yield self._walk_for_file(walk, generic_names, probe)

        # Every candidate in the FASTA's folder comes before the library's.
        return next(
            (found for root in self.resource_roots for found in search(root) if found),
            None,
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
            if not read_scope.may_follow(search_dir) or not Path(search_dir).is_dir():
                continue
            for name in names:
                potential = str(Path(search_dir, name))
                if read_scope.may_follow(potential) and Path(potential).exists():
                    return potential
        return None

    @staticmethod
    def _walk_for_file(
        search_roots: list[str], names: list[str], probe: ReferenceProbe | None
    ) -> str | None:
        if not names:
            return None
        remaining = probe
        pending = list(reversed([Path(root) for root in search_roots]))
        while pending:
            directory = pending.pop()
            try:
                entries = reference_directory_entries(directory, remaining)
            except OSError:
                if probe is not None:
                    raise
                continue  # os.walk's default for an unreadable directory
            if remaining is not None:
                remaining = remaining._replace(
                    max_entries=remaining.max_entries - len(entries)
                )
            by_name = {path.name: path for path in entries}
            for name in names:
                path = by_name.get(name)
                if path is not None and read_scope.may_follow(path) and path.is_file():
                    return str(path)
            pending.extend(
                path
                for path in reversed(entries)
                if not path.is_symlink() and path.is_dir()
            )
        return None


def verify_reference_fasta(fasta: Path) -> None:
    """Verify a managed FASTA without recalling unapproved files."""
    from .download_manifest import manifest_path, verify_if_recorded

    context = execution_context.current()
    if context.cli_run:
        online_only.refuse_cli_reference_reads(online_only_fasta_candidates(fasta))
    elif context.server_job and any(
        map(execution_context.is_unapproved_online_only, (fasta, manifest_path(fasta)))
    ):
        # Admission can leave a library FASTA undisclosed. This check is only
        # verification; a tool that needs it still has its own read guard.
        return
    verify_if_recorded(fasta)


def header_contig_lengths(header: str) -> dict[str, int]:
    """Contig lengths from BAM @SQ lines, else from VCF ##contig lines."""
    return sequence_lengths(header)
