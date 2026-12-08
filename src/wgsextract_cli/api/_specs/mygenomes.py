"""Parameter declarations for the My Genomes library commands."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core.mygenomes.catalog import KINDS, SINGLETS_FOLDER
from wgsextract_cli.core.mygenomes.files import LAYOUT_MODES, ORIGIN_MODES, ROLES
from wgsextract_cli.core.sample_workspace import SEXES
from wgsextract_cli.core.utils import UsageError

from .._params import Params, param
from .._ref_genomes import mygenomes_library_for
from .._shared import sample_fact_choice


def _library_param() -> Any:
    return param(
        None,
        help="The My Genomes library folder (default: config mygenomes_library, "
        "else mygenomes/ in the users workspace).",
        path="directory",
        hidden_flags=("--dataset-library", "--genome-library"),
    )


def _entry_param(
    help: str = "The entry's ID: its folder in the library, e.g. "
    "'Joe' or 'Microarray Singlets/Ann Smith'.",
) -> Any:
    return param(help=help, metavar="ENTRY", positional=True)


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
class MyGenomesListParams(_LibraryParams):
    """The library's entries, one row each: name, the lab's sample ID, sex,
    reference build, how many files and how much disk they take, and which
    kinds of results (FASTQ, BAM/CRAM, VCF, microarray, FASTA) it holds.
    Microarray Singlets are summarised in ``singlets``."""

    COMMAND = "mygenomes list"


@dataclass(frozen=True, kw_only=True)
class MyGenomesShowParams(_LibraryParams):
    """One entry and its files: the lab's originals first, then what was made
    from them; reads, alignments, VCFs and microarray raw data before other
    files. The Microarray Singlets folder lists every singlet's files."""

    COMMAND = "mygenomes show"

    entry: str = _entry_param()


@dataclass(frozen=True, kw_only=True)
class MyGenomesScanParams(_LibraryParams):
    """Propose library entries for the lab results under folders, without
    changing anything: files are grouped by the lab's sample ID (in names and
    headers) and by folder, microarray raw data by the tester's name. A file
    stands for its folder, and only its own entry is proposed. The result is
    a plan ``mygenomes import`` applies after you edit it."""

    COMMAND = "mygenomes scan"

    paths: tuple[Path, ...] = param(
        help="Folders (searched with their subfolders) or files to scan.",
        metavar="PATH",
        path="file_or_directory",
        positional=True,
    )
    layout: str = param(
        "auto",
        help="How testers are organized in the scanned folder: auto, single-tester, "
        "multi-tester, or subfolders-per-tester.",
        choices=LAYOUT_MODES,
    )
    origin_mode: str = param(
        "auto",
        help="How original lab files vs generated outputs are distinguished: auto, "
        "top-lab-subfolders-generated, or mixed.",
        choices=ORIGIN_MODES,
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.paths:
            raise UsageError("Give at least one folder or file to scan.")


@dataclass(frozen=True, kw_only=True)
class MyGenomesImportParams(_LibraryWriteParams):
    """Add what a scan plan proposes. Edit the plan first as needed: an
    entry's or singlet's ``name``, ``include: false`` to leave it (or one of
    its files) out, ``existing`` (or ``merge_into``) to add it to an entry
    already in the library. Lab files are referenced where they are."""

    COMMAND = "mygenomes import"
    # The paths a plan names can't be checked by the server.
    LOCAL_ONLY = True

    plan: Path = param(
        help="A plan, as 'mygenomes scan --json' writes it (its details).",
        metavar="PLAN",
        path="file",
        positional=True,
    )


@dataclass(frozen=True, kw_only=True)
class MyGenomesAddParams(_LibraryWriteParams):
    """Add results to the library. With ``entry``, exactly the files given
    are added to that entry. Otherwise the folders or files given are scanned
    and everything proposed is added (``mygenomes scan`` previews it); with no
    paths, an empty entry called ``name`` is made."""

    COMMAND = "mygenomes add"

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
        help="Add only the proposals with these keys, as 'mygenomes scan' gives "
        "them. May be repeated.",
        action="extend",
        metavar="KEY",
    )
    layout: str = param(
        "auto",
        help="How testers are organized when scanning folders: auto, single-tester, "
        "multi-tester, or subfolders-per-tester.",
        choices=LAYOUT_MODES,
    )
    origin_mode: str = param(
        "auto",
        help="How original lab files vs generated outputs are distinguished when "
        "scanning folders: auto, top-lab-subfolders-generated, or mixed.",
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
class MyGenomesRemoveParams(_LibraryWriteParams):
    """Remove an entry, or with ``file`` only those files, from the library.
    Lab files are never deleted: removing one only stops listing it. Removing
    an entry deletes its catalog; the outputs made in its folder are deleted
    only with ``delete_outputs``. With the Microarray Singlets as the entry,
    each ``file`` leaves its own tester's entry."""

    COMMAND = "mygenomes remove"

    entry: str = _entry_param()
    file: tuple[Path, ...] | None = param(
        None,
        help="Take only these files out of the entry. May be repeated.",
        action="extend",
        metavar="FILE",
    )
    delete_outputs: bool = param(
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
        if self.file and self.delete_outputs:
            raise UsageError("--delete-outputs removes a whole entry; not with --file.")


@dataclass(frozen=True, kw_only=True)
class MyGenomesSetParams(_LibraryWriteParams):
    """Change an entry: its name, the lab's sample ID, when it was first
    tested, the tester's sex, the files commands use for it (``primary``:
    an alignment, VCF or FASTQ it holds), and whether each of its files is the
    lab's own (``lab``) or made from them (``generated``). With the
    Microarray Singlets as the entry, only ``lab`` and ``generated``
    apply, each file in its own tester's entry."""

    COMMAND = "mygenomes set"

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
        changes = ("name", "sample_id", "first_tested", "sex", "primary")
        if all(getattr(self, name) is None for name in (*changes, "lab", "generated")):
            raise UsageError(
                "Give what to change: --name, --sample-id, --first-tested, --sex, "
                "--primary, --lab or --generated."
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
class MyGenomesMigrateParams(_LibraryParams):
    """Rewrite retired CLI command names and server op names in existing result
    manifests, personal reports and saved job records on disk. Safe to run
    repeatedly; foreign files and already-migrated manifests are left untouched."""

    COMMAND = "mygenomes migrate"
    LOCAL_ONLY = True

    paths: tuple[Path, ...] = param(
        (),
        help="Additional result folders or JSON files to migrate alongside the "
        "configured library, output folder, workspace and server job history.",
        metavar="PATH",
        path="file_or_directory",
        positional=True,
    )
