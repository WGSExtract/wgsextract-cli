"""Wire documents for library folder scans and reviewed imports."""

from typing import Annotated, Literal, TypedDict

from wgsextract_cli.core.output_schema import Constraints

from . import transport


class LibraryScanRequestRequired(TypedDict):
    path: str


class LibraryScanRequest(LibraryScanRequestRequired, total=False):
    layout: Literal["auto", "single-tester", "multi-tester", "subfolders-per-tester"]
    origin_mode: Literal["auto", "top-lab-subfolders-generated", "mixed"]
    depth: Literal["quick", "deep"]


class LibraryScanFileRequired(TypedDict):
    id: Annotated[int, Constraints(minimum=0)]
    path: str
    name: str
    role: str
    origin: Literal["lab", "generated"]
    size: int
    folder: str
    include: bool


class LibraryScanFile(LibraryScanFileRequired, total=False):
    online_only: bool


class LibraryScanProposalRequired(TypedDict):
    key: str
    kind: Literal["genome", "microarray"]
    name: str
    sample_id: str
    folder: str
    include: bool
    lab_count: int
    generated_count: int
    files: list[LibraryScanFile]


class LibraryScanProposal(LibraryScanProposalRequired, total=False):
    existing: str
    existing_person_id: str


class LibraryScanLimited(TypedDict):
    reason: Literal["depth", "entries", "files"]
    limit: int


class LibraryScanResultRequired(TypedDict):
    schema: str
    scanned: list[str]
    layout: Literal["auto", "single-tester", "multi-tester", "subfolders-per-tester"]
    origin_mode: Literal["auto", "top-lab-subfolders-generated", "mixed"]
    depth: Literal["quick", "deep"]
    entries: list[LibraryScanProposal]
    singlets: list[LibraryScanProposal]


class LibraryScanResult(LibraryScanResultRequired, total=False):
    limited: LibraryScanLimited
    skipped_links: Annotated[int, Constraints(minimum=1)]


class LibraryQuickScan(LibraryScanResult):
    scan_id: Annotated[str, Constraints(pattern="^[a-f0-9]{32}$")]


class LibraryScanProgress(TypedDict):
    folders: int
    entries: int
    files: int


class LibraryDeepScanRequired(TypedDict):
    scan_id: Annotated[str, Constraints(pattern="^[a-f0-9]{32}$")]
    state: Literal["running", "done", "cancelled", "failed"]
    progress: LibraryScanProgress


class LibraryDeepScan(LibraryDeepScanRequired, total=False):
    plan: LibraryScanResult
    error: transport.ErrorDetail


class LibraryImportItem(TypedDict):
    id: str
    name: str
    created: bool
    added: list[str]


class LibraryImportDecisionRequired(TypedDict):
    key: str


class LibraryImportDecision(LibraryImportDecisionRequired, total=False):
    person_id: str
    name: str
    lab: list[Annotated[int, Constraints(minimum=0)]]
    generated: list[Annotated[int, Constraints(minimum=0)]]


class LibraryImportRequest(transport.LibraryRevision, total=False):
    """A retained ``scan_id`` with the user's ``decisions``, or a legacy
    inline ``plan``."""

    plan: dict[str, object]
    scan_id: Annotated[str, Constraints(pattern="^[a-f0-9]{32}$")]
    decisions: list[LibraryImportDecision]


class LibraryImportResult(transport.LibraryMutationResult):
    imported: list[LibraryImportItem]
