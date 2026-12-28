"""Parameter declarations for the ``library`` API and command runners."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from wgsextract_cli.api._specs._ref_library import _library_named
from wgsextract_cli.api._specs.ref import _status_ref_param, mygenomes_library_for
from wgsextract_cli.core.mygenomes.catalog import KINDS, SINGLETS_FOLDER
from wgsextract_cli.core.mygenomes.files import LAYOUT_MODES, ORIGIN_MODES, ROLES
from wgsextract_cli.core.sample_workspace import FACTS, PLATFORMS, SEXES
from wgsextract_cli.core.utils import UsageError, WGSExtractError

from .._params import Params, param
from .._shared import input_param, optional_input_param, ref_param, sample_fact_choice
from ._examples_catalog import COLLECTION_DIR, _select_examples, _target_root

METHODS = ("auto", "https", "aspera")

_INPUT = "BAM, CRAM or VCF of the sample (its folder is the workspace unless workspace is given)."


def _library_param() -> Any:
    return param(
        None,
        help="My Genomes library folder (default: config mygenomes_library or workspace mygenomes/).",
        path="directory",
    )


def _examples_library_param() -> Any:
    return param(
        None,
        help="My Genomes library folder (default: config mygenomes_library or workspace mygenomes/).",
        path="directory",
    )


def _entry_param(
    help: str = "Entry ID (folder in library, e.g. 'Joe').",
) -> Any:
    return param(help=help, metavar="ENTRY", positional=True)


def _workspace_param() -> Any:
    return param(
        None,
        help="Sample folder holding wgsextract.sample.toml (default: --genome or --input folder).",
        path="directory",
        metavar="DIR",
    )


@dataclass(frozen=True, kw_only=True)
class _LibraryParams(Params):
    mygenomes_library: Path | None = _library_param()

    @property
    def library(self) -> Path:
        return mygenomes_library_for(self.mygenomes_library)

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        if self.mygenomes_library is None:
            yield "mygenomes_library", self.library


@dataclass(frozen=True, kw_only=True)
class _LibraryWriteParams(_LibraryParams):
    def write_folders(self) -> Iterator[Path]:
        yield self.library


@dataclass(frozen=True, kw_only=True)
class LibraryListParams(_LibraryParams):
    """The library's entries, one row each: name, the lab's sample ID, sex,
    reference build, how many files and how much disk they take, and which
    kinds of results (FASTQ, BAM/CRAM, VCF, microarray, FASTA) it holds.
    Microarray Singlets are summarised in ``singlets``."""

    COMMAND = "library list"


@dataclass(frozen=True, kw_only=True)
class LibraryShowParams(_LibraryParams):
    """One entry and its files: the lab's originals first, then what was made
    from them; reads, alignments, VCFs and microarray raw data before other
    files. The Microarray Singlets folder lists every singlet's files."""

    COMMAND = "library show"

    entry: str = _entry_param()


@dataclass(frozen=True, kw_only=True)
class LibraryScanParams(_LibraryParams):
    """Propose library entries for the lab results under folders, without
    changing anything: files are grouped by the lab's sample ID (in names and
    headers) and by folder, microarray raw data by the tester's name. A file
    stands for its folder, and only its own entry is proposed. The result is
    a plan ``library import`` applies after you edit it."""

    COMMAND = "library scan"

    paths: tuple[Path, ...] = param(
        help="Folders (searched with their subfolders) or files to scan.",
        metavar="PATH",
        path="file_or_directory",
        positional=True,
    )
    layout: str = param(
        "auto",
        help="Folder tester layout (auto, single-tester, multi-tester, subfolders-per-tester).",
        choices=LAYOUT_MODES,
    )
    origin_mode: str = param(
        "auto",
        help="How lab files vs generated outputs are distinguished (auto, top-lab-subfolders-generated, mixed).",
        choices=ORIGIN_MODES,
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.paths:
            raise UsageError("Give at least one folder or file to scan.")


@dataclass(frozen=True, kw_only=True)
class LibraryImportParams(_LibraryWriteParams):
    """Add what a scan plan proposes. Edit the plan first as needed: an
    entry's or singlet's ``name``, ``include: false`` to leave it (or one of
    its files) out, ``existing`` (or ``merge_into``) to add it to an entry
    already in the library. Lab files are referenced where they are."""

    COMMAND = "library import"
    # The paths a plan names can't be checked by the server.
    LOCAL_ONLY = True

    plan: Path = param(
        help="A plan, as 'library scan --json' writes it (its details).",
        metavar="PLAN",
        path="file",
        positional=True,
    )


@dataclass(frozen=True, kw_only=True)
class LibraryAddParams(_LibraryWriteParams):
    """Add results to the library. With ``entry``, exactly the files given
    are added to that entry. Otherwise the folders or files given are scanned
    and everything proposed is added (``library scan`` previews it); with no
    paths, an empty entry called ``name`` is made."""

    COMMAND = "library add"

    paths: tuple[Path, ...] = param(
        (),
        help="Files to add to --entry, or folders and files to scan and add.",
        metavar="PATH",
        path="file_or_directory",
        positional=True,
    )
    entry: str | None = param(None, help="Add the files to this entry.")
    name: str | None = param(
        None, help="Name of the new entry (an empty one with no PATHs)."
    )
    kind: str = param(
        "genome",
        help="For a new empty entry: genome, or microarray for a Microarray Singlet.",
        choices=KINDS,
    )
    role: str | None = param(
        None,
        help="With --entry: what the files are, when their names don't tell.",
        choices=ROLES,
    )
    only: tuple[str, ...] | None = param(
        None,
        help="Add only scan proposals with these keys (repeatable).",
        action="extend",
        metavar="KEY",
    )
    layout: str = param(
        "auto",
        help="Folder tester layout (auto, single-tester, multi-tester, subfolders-per-tester).",
        choices=LAYOUT_MODES,
    )
    origin_mode: str = param(
        "auto",
        help="How lab files vs generated outputs are distinguished (auto, top-lab-subfolders-generated, mixed).",
        choices=ORIGIN_MODES,
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.entry is None and not self.paths and not (self.name or "").strip():
            raise UsageError("Give PATHs to add, or --name for a new empty entry.")
        if self.entry is not None and not self.paths:
            raise UsageError("Give the files to add to --entry.")
        if self.role is not None and self.entry is None:
            raise UsageError("--role applies to files added with --entry.")
        if self.only and (self.entry is not None or not self.paths):
            raise UsageError("--only picks among the proposals of scanned PATHs.")


@dataclass(frozen=True, kw_only=True)
class LibraryRemoveParams(_LibraryWriteParams):
    """Remove an entry, or with ``file`` only those files, from the library.
    Lab files are never deleted: removing one only stops listing it. Removing
    an entry deletes its catalog; the outputs made in its folder are deleted
    only with ``remove_outputs``. With the Microarray Singlets as the entry,
    each ``file`` leaves its own tester's entry."""

    COMMAND = "library remove"

    entry: str = _entry_param()
    file: tuple[Path, ...] | None = param(
        None,
        help="Take only these files out of the entry. May be repeated.",
        action="extend",
        metavar="FILE",
    )
    remove_outputs: bool = param(
        False,
        help="Also delete the files WGS Extract made in the entry's folder.",
        action="store_true",
        deletes=True,
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.file and self.entry.strip("/") == SINGLETS_FOLDER:
            raise UsageError(
                "Give the --file to remove from the Microarray Singlets; remove a tester by their entry."
            )
        if self.file and self.remove_outputs:
            raise UsageError("--remove-outputs removes a whole entry; not with --file.")


@dataclass(frozen=True, kw_only=True)
class LibrarySetParams(_LibraryWriteParams):
    """Change an entry: its name, the lab's sample ID, when it was first
    tested, the tester's sex, the files commands use for it (``primary``:
    an alignment, VCF or FASTQ it holds), and whether each of its files is the
    lab's own (``lab``) or made from them (``generated``). With the
    Microarray Singlets as the entry, only ``lab`` and ``generated``
    apply, each file in its own tester's entry."""

    COMMAND = "library set"

    entry: str = _entry_param()
    name: str | None = param(None, help="The entry's name.")
    sample_id: str | None = param(None, help="The lab's sample or kit ID.")
    first_tested: str | None = param(
        None, help="When the tester was first tested, e.g. 2021 or 2021-06."
    )
    sex: str | None = param(
        None,
        help="The tester's sex (m and f are accepted too).",
        choices=SEXES,
        cli_type=sample_fact_choice("sex"),
        metavar="SEX",
    )
    primary: tuple[Path, ...] | None = param(
        None,
        help="Use this alignment, VCF or FASTQ of the entry by default. May be repeated.",
        action="append",
        metavar="FILE",
    )
    r1: Path | None = param(
        None,
        help="Use this read 1 file with --r2 as the default pair (names may be unlabelled).",
        path="file",
        metavar="PATH",
    )
    r2: Path | None = param(
        None,
        help="Use this read 2 file with --r1 as the default pair.",
        path="file",
        metavar="PATH",
    )
    lab: tuple[Path, ...] | None = param(
        None,
        help="Mark these files of the entry as the lab's own. May be repeated.",
        action="extend",
        metavar="FILE",
    )
    generated: tuple[Path, ...] | None = param(
        None,
        help="Mark these files of the entry as made from the lab's files. May be repeated.",
        action="extend",
        metavar="FILE",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        changes = ("name", "sample_id", "first_tested", "sex", "primary", "r1", "r2")
        if all(getattr(self, name) is None for name in (*changes, "lab", "generated")):
            raise UsageError(
                "Give what to change: --name, --sample-id, --first-tested, --sex, "
                "--primary, --r1 with --r2, --lab or --generated."
            )
        if (self.r1 is None) != (self.r2 is None):
            raise UsageError(
                "Give --r1 and --r2 together; use --primary PATH for a single read file."
            )
        both = {str(p) for p in self.lab or ()} & {str(p) for p in self.generated or ()}
        if both:
            raise UsageError(
                f"Mark a file --lab or --generated, not both: {sorted(both)[0]}"
            )
        if self.entry.strip("/") == SINGLETS_FOLDER and any(
            getattr(self, name) is not None for name in changes
        ):
            raise UsageError(
                "Only --lab and --generated apply to the Microarray Singlets; change a tester by their entry."
            )


@dataclass(frozen=True, kw_only=True)
class LibraryMigrateParams(_LibraryParams):
    """Rewrite retired CLI command names and server op names in existing result
    manifests, personal reports and saved job records on disk. Safe to run
    repeatedly; foreign files and already-migrated manifests are left untouched."""

    COMMAND = "library migrate"
    LOCAL_ONLY = True

    paths: tuple[Path, ...] = param(
        (),
        help="Additional result folders or JSON files to migrate alongside the "
        "configured library, output folder, workspace and server job history.",
        metavar="PATH",
        path="file_or_directory",
        positional=True,
    )


@dataclass(frozen=True, kw_only=True)
class _SampleParams(Params):
    input: Path | None = optional_input_param(_INPUT)
    workspace: Path | None = _workspace_param()

    def __post_init__(self) -> None:
        for name in ("sex", "platform"):
            value = getattr(self, name, None)
            if isinstance(value, str):
                try:
                    object.__setattr__(self, name, FACTS[name].normalize(value))
                except ValueError as e:
                    raise UsageError(f"--{name}: {e}.") from None
        super().__post_init__()
        if self.input is None and self.workspace is None:
            raise UsageError("Give --genome, --workspace or --input.")

    @property
    def folder(self) -> Path:
        """The workspace folder."""
        if self.workspace is not None:
            return self.workspace
        assert self.input is not None
        return self.input.expanduser().absolute().parent


@dataclass(frozen=True, kw_only=True)
class LibraryFactsShowParams(_SampleParams):
    """Show a sample's overrides, the facts recorded for each of its files and
    the result manifests indexed in its workspace."""

    COMMAND = "library facts show"


@dataclass(frozen=True, kw_only=True)
class LibraryFactsSetParams(_SampleParams):
    """Set overrides: facts commands use instead of what they detect. A sex
    override is folder-wide in a genome folder (one person's files); anything
    else, and every platform override, is for the ``input`` file alone and
    lapses when that file changes. Commands still detect an overridden fact
    cheaply and warn when the reads disagree."""

    COMMAND = "library facts set"

    sex: str | None = param(
        None,
        help="The sample's sex (m and f are accepted too); for the whole genome "
        "folder, else for --input only.",
        choices=SEXES,
        cli_type=sample_fact_choice("sex"),
        metavar="SEX",
    )
    platform: str | None = param(
        None,
        help="The sequencing platform of --input (nanopore, hifi, mgi and bgi "
        "are accepted too).",
        choices=PLATFORMS,
        cli_type=sample_fact_choice("platform"),
        metavar="PLATFORM",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.sex is None and self.platform is None:
            raise UsageError("Give --sex and/or --platform to set.")


@dataclass(frozen=True, kw_only=True)
class LibraryFactsUnsetParams(_SampleParams):
    """Remove overrides, so commands detect those facts again: the
    folder-wide one and, with ``input``, that file's own."""

    COMMAND = "library facts unset"
    DELETES = True

    sex: bool = param(False, help="Remove the sex override.", action="store_true")
    platform: bool = param(
        False, help="Remove the platform override.", action="store_true"
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if not (self.sex or self.platform):
            raise UsageError("Give --sex and/or --platform to unset.")


@dataclass(frozen=True, kw_only=True)
class LibraryFactsDetectSexParams(Params):
    """Detect sample sex quickly from an indexed BAM or CRAM, indexed
    single-sample VCF, microarray raw file or consensus FASTA within a bounded
    budget. Never builds indexes, never touches online-only files and never
    overrides manual declarations."""

    COMMAND = "library facts detect-sex"

    input: Path = input_param(
        "Indexed BAM, CRAM, single-sample VCF, microarray raw file or diploid "
        "FASTA to screen for sample sex."
    )
    ref: Path | None = ref_param()
    raw: bool = param(
        False,
        help="Treat --input as a microarray raw file (.txt, .csv, .tsv or .zip).",
        action="store_true",
    )


@dataclass(frozen=True, kw_only=True)
class _ExamplesParams(Params):
    mygenomes_library: Path | None = _examples_library_param()
    ref: Path | None = _status_ref_param()

    def _datasets(self) -> Path:
        return mygenomes_library_for(self.mygenomes_library)

    def _test_genome_paths(self, *, writes: bool) -> Iterator[tuple[str, Path]]:
        if self.ref is not None:
            yield "ref", _library_named(self.ref)
        if writes and self.mygenomes_library is None:
            # The folder written is then config's mygenomes_library or the
            # default one, which must be allowed too.
            yield "mygenomes_library", self._datasets()


@dataclass(frozen=True, kw_only=True)
class LibraryExamplesListParams(_ExamplesParams):
    """List curated 1000 Genomes example datasets, or report the small hg19
    benchmark test genome (1000 Genomes HG00096) in the library."""

    COMMAND = "library examples list"

    tag: tuple[str, ...] | None = param(
        None,
        help="Filter by tag (repeatable, e.g. --tag pacbio).",
        doc="Only examples carrying every one of these tags.",
        action="append",
    )
    test_genome: bool = param(
        False,
        help="Report the small hg19 benchmark test genome instead.",
        action="store_true",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.test_genome and self.tag:
            raise UsageError("--tag can't be used with --test-genome.")

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        if self.test_genome:
            yield from self._test_genome_paths(writes=False)


@dataclass(frozen=True, kw_only=True)
class LibraryExamplesGetParams(_ExamplesParams):
    """Download curated 1000 Genomes example datasets, or the small hg19
    benchmark test genome (1000 Genomes HG00096), into the library."""

    COMMAND = "library examples get"

    example_ids: tuple[str, ...] = param(
        (),
        help="Example IDs to download, as 'library examples list' gives them.",
        doc="Example ids, as library/examples/list gives them; not with tag, all, "
        "starter or test_genome.",
        metavar="EXAMPLE_ID",
        positional=True,
    )
    starter: bool = param(
        False,
        help="Download the small starter set.",
        action="store_true",
    )
    tag: tuple[str, ...] | None = param(
        None,
        help="Download examples with this tag (repeatable, e.g. --tag pacbio).",
        doc="Only examples carrying every one of these tags.",
        action="append",
    )
    all: bool = param(
        False,
        help="Download all curated examples.",
        action="store_true",
    )
    test_genome: bool = param(
        False,
        help="Download and unpack the hg19 benchmark test genome (84 MB).",
        action="store_true",
    )
    method: str = param(
        "auto",
        help="Transfer method (auto uses HTTPS; pass aspera explicitly).",
        choices=METHODS,
    )
    aspera_key: Path | None = param(
        None,
        help="With --method aspera: private key for ascp.",
        doc="Aspera private key (default: Aspera Connect key if installed).",
        path="file",
    )
    force: bool = param(
        False,
        help="Redownload existing/partial files instead of resuming.",
        action="store_true",
    )
    dry_run: bool = param(
        False,
        help="Print planned downloads without writing files.",
        action="store_true",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.test_genome and (
            self.example_ids
            or self.starter
            or self.tag
            or self.all
            or self.method != "auto"
            or self.aspera_key is not None
            or self.force
            or self.dry_run
        ):
            raise UsageError(
                "Example download options can't be used with --test-genome."
            )
        if self.starter and (self.example_ids or self.tag or self.all):
            raise UsageError(
                "--starter can't be used with example IDs, --tag or --all."
            )
        if not (
            self.test_genome or self.example_ids or self.starter or self.tag or self.all
        ):
            raise UsageError(
                "Name what to download: example IDs, --starter, --tag, --all or "
                "--test-genome. `wgsextract library examples list` lists the examples."
            )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        if self.test_genome:
            yield from self._test_genome_paths(writes=True)
            return
        # The library may come from config, and a folder or file in it may be
        # a symlink out of the allowed folders (the guard resolves those).
        from wgsextract_cli.core.config import mygenomes_library

        root = self.mygenomes_library or mygenomes_library()
        collection = Path(root).expanduser() / COLLECTION_DIR
        yield "mygenomes_library", collection
        for folder, files in written_paths(self, collection).items():
            yield "mygenomes_library", folder
            yield from (("mygenomes_library", file) for file in files)

    def write_folders(self) -> Iterator[Path]:
        if self.test_genome:
            yield self._datasets()
            return
        collection = _target_root(self.mygenomes_library) / COLLECTION_DIR
        yield collection
        yield from written_paths(self, collection)


@dataclass(frozen=True, kw_only=True)
class LibraryExamplesRemoveParams(_ExamplesParams):
    """Remove the small hg19 benchmark test genome and its download from the
    library. ``library remove`` removes other entries."""

    COMMAND = "library examples remove"
    DELETES = True

    test_genome: bool = param(
        False,
        help="Remove the hg19 benchmark test genome and its download.",
        action="store_true",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.test_genome:
            raise UsageError(
                "Give --test-genome. To remove a downloaded example, use "
                "`wgsextract library remove ENTRY`."
            )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        yield from self._test_genome_paths(writes=True)

    def write_folders(self) -> Iterator[Path]:
        yield self._datasets()


def _filename(url_path: str) -> str:
    parsed = urlparse(url_path)
    name = Path(parsed.path if parsed.scheme else url_path).name
    if not name:
        from wgsextract_cli.core.download_progress import redact_urls

        raise WGSExtractError(
            f"URL path must end with a filename: {redact_urls(url_path)}"
        )
    return name


def _partial_path(destination: Path) -> Path:
    return destination.with_name(destination.name + ".partial")


def _download_paths(destination: Path) -> list[Path]:
    """A download's file and the sidecars resuming it."""
    from wgsextract_cli.core.ref_library.download_manifest import manifest_path

    partial = _partial_path(destination)
    return [
        destination,
        partial,
        Path(str(partial) + ".segments"),
        Path(str(partial) + ".source"),
        manifest_path(destination),
    ]


def written_paths(
    params: LibraryExamplesGetParams, collection: Path
) -> dict[Path, list[Path]]:
    """Each selected example's folder in ``collection`` and the files a
    download writes in it; empty when the selection is invalid (the download
    fails before writing)."""
    from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME

    try:
        selected = _select_examples(params.example_ids, params.all, params.tag)
    except WGSExtractError:
        return {}
    written = {}
    for example in selected:
        folder = collection / example.example_id
        written[folder] = [
            *(
                path
                for file in example.files
                for path in _download_paths(folder / _filename(file.url_path))
            ),
            folder / GENOME_CONFIG_NAME,
        ]
    return written
