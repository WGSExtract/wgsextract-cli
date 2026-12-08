"""Wire documents built by the server, shared by schema and client generation.

Loaded result/report documents remain opaque at this boundary: reading their
schema identifier is not validation of all their fields.
"""

from typing import Annotated, Literal, TypedDict

from wgsextract_cli.core.certification import CertificationLabel
from wgsextract_cli.core.output_schema import Constraints

Kind = Literal["query", "job"]
Status = Literal["queued", "running", "succeeded", "failed", "cancelled", "interrupted"]
Timestamp = Annotated[str, Constraints(format="date-time")]
LIBRARY_VERSION_PATTERN = "^[a-f0-9]{64}$"
LibraryVersion = Annotated[str, Constraints(pattern=LIBRARY_VERSION_PATTERN)]


class ErrorDetail(TypedDict):
    code: str
    message: str


class ErrorRequired(TypedDict):
    error: ErrorDetail


class OnlineOnlyDisclosure(TypedDict):
    """The online-only files a 409 ``file_online_only`` or
    ``reference_unconfirmed`` names, the folders or manifests that left a
    reference FASTA unconfirmed, and the digest to send back as
    ``online_only_digest`` to approve exactly them."""

    files: list[str]
    references: list[str]
    digest: Annotated[str, Constraints(pattern="^[a-f0-9]{64}$")]


class Error(ErrorRequired, total=False):
    online_only: OnlineOnlyDisclosure


class OfflineRerun(TypedDict):
    kind: Literal["offline"]


class DownloadRerun(TypedDict):
    kind: Literal["public-download"]
    plan: str
    origins: list[str]
    files: list[str]
    folders: list[str]
    download_bytes: int | None


class Capabilities(TypedDict):
    architecture: str | None
    logical_cpus: int | None
    memory_bytes: int | None
    gpu: str | None


class DiagnosticRequired(TypedDict):
    code: str
    field: str
    severity: Literal["error", "warning"]
    message: str


ReadinessRepair = Literal[
    "reads/index",
    "reads/sort",
    "vcf/index",
    "vcf/bgzf",
    "vcf/sort",
    "ref/index",
    "ref/library-list",
    "ref/library",
]


class RepairTarget(TypedDict):
    op: ReadinessRepair
    path: str
    params: dict[str, str | bool]


class RepairHint(RepairTarget, total=False):
    requires_consent: Literal[True]


class Diagnostic(DiagnosticRequired, total=False):
    repair_op: ReadinessRepair
    repair: RepairHint
    path: str
    tool: str
    environment: str


class DiskEstimate(TypedDict):
    paths: list[str]
    estimated_bytes: int | None
    available_bytes: int | None
    components: dict[str, int]


class EstimateRequired(TypedDict):
    ready: bool
    params: dict[str, object]
    working_copy_mode: str
    diagnostics: list[Diagnostic]
    steps: list[str]
    memory_bytes: int | None
    output_bytes: int | None
    temp_bytes: int | None
    download_bytes: int | None
    uncertainty: list[str]
    disk: list[DiskEstimate] | None
    threads: int | None
    wall_time_class: (
        Literal["under_hour", "one_to_four_hours", "over_four_hours"] | None
    )
    unknown: list[
        Literal[
            "disk",
            "memory_bytes",
            "output_bytes",
            "temp_bytes",
            "download_bytes",
            "threads",
            "wall_time_class",
        ]
    ]


class Estimate(EstimateRequired, total=False):
    removal_targets: list[str]
    # Approves exactly the online-only files this check named (#2375) and
    # the unconfirmed references in online_only_references (#2411).
    online_only_digest: Annotated[str, Constraints(pattern="^[a-f0-9]{64}$")]
    online_only_references: list[str]


class Health(TypedDict):
    ok: bool
    version: str


GenomeKind = Literal["BAM", "CRAM", "VCF", "gVCF", "FASTQ", "RAW", "unknown"]


class LibraryFileRequired(TypedDict):
    id: str
    name: str
    kind: GenomeKind
    size_bytes: int
    status: Literal["ready", "needs_fix", "online_only"]


class LibraryReadiness(TypedDict, total=False):
    repairs: list[RepairHint]
    index: Literal["present", "missing", "stale"]
    index_blocker: str
    variant_problem: str
    variant_check_pending: bool
    plain_vcf: bool
    fastq_uncompressed: bool
    quick_compress: bool
    quick_sort: bool
    possible_source_names: list[str]
    coordinate_sorted: bool
    catalog_reference: Literal["installed", "unindexed", "incomplete", "missing"]
    reference_download_bytes: int


class LibrarySelection(TypedDict):
    root: str
    path: str
    file_version: str


class LibrarySex(TypedDict):
    value: str
    method: str
    confidence: Literal["high", "medium", "low"]
    declared: bool


class CoverageChromosomeRequired(TypedDict):
    name: str


class CoverageChromosome(CoverageChromosomeRequired, total=False):
    depth: float
    breadth_pct: float


class CoverageSummaryRequired(TypedDict):
    job_id: str
    scope: Literal["whole_file", "region", "targets"]
    sampled: bool
    chromosomes: list[CoverageChromosome]


class CoverageSummary(CoverageSummaryRequired, total=False):
    region: str
    depth_method: Literal["read_counts", "sampled_windows"]
    breadth_method: Literal["exact", "sampled_windows"]
    n_gaps_excluded: bool
    mean_depth: float
    mapped_pct: float
    read_length: float
    paired: bool


class CoverageBandRow(TypedDict):
    name: str
    fractions: list[float]


class CoverageBands(TypedDict):
    n_gaps_excluded: bool
    rows: list[CoverageBandRow]


class CoverageOutcomeRequired(TypedDict):
    summary: CoverageSummary


class CoverageOutcome(CoverageOutcomeRequired, total=False):
    bands: CoverageBands
    bands_unavailable: bool


class LibraryFile(LibraryFileRequired, total=False):
    generation: str
    build: str
    ref: str
    depth: float
    depth_estimated: bool
    coverage: CoverageSummary
    sex: str
    sex_evidence: LibrarySex
    y_sex_evidence: LibrarySex
    observed_sex: LibrarySex
    sex_pending: bool
    sex_refreshing: bool
    caller: str
    kit: str
    location: str
    folder: str
    readiness: LibraryReadiness
    source_ids: list[str]
    sources_complete: bool
    person_sources_complete: bool
    result_ids: list[str]
    selection: LibrarySelection
    job: str
    active_job: str
    compressed_copy_id: str
    origin: Literal["lab", "generated"]
    primary: bool


AvatarMediaType = Literal[
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
    "image/avif",
    "image/heic",
    "image/heif",
]


class LibraryAvatar(TypedDict):
    path: str
    mtime: int
    media_type: AvatarMediaType
    etag: str
    removable: bool


class LibraryAvatarUpdate(TypedDict):
    avatar: LibraryAvatar


class LibraryAvatarRemoval(TypedDict):
    removed: bool
    avatar: LibraryAvatar | None


class LibraryPersonRequired(TypedDict):
    id: str
    name: str
    files: list[LibraryFile]


class LibraryPerson(LibraryPersonRequired, total=False):
    note: str
    relationship: str
    first_tested: str
    folder: str
    location: str
    sex_evidence: LibrarySex
    avatar: LibraryAvatar
    catalog_unreadable: bool


class Library(TypedDict):
    people: list[LibraryPerson]
    unassigned: list[LibraryFile]
    unlisted: list[LibraryFile]
    truncated: bool
    version: LibraryVersion


class LibraryDisk(TypedDict):
    id: str
    name: str
    free_bytes: int
    total_bytes: int
    reserved_bytes: int | None
    known_reserved_bytes: int
    unestimated_jobs: int


class LibraryDisks(TypedDict):
    disks: list[LibraryDisk]


class BrowseEntryRequired(TypedDict):
    root: str
    path: str
    name: str
    kind: GenomeKind | Literal["directory"]


class BrowseEntry(BrowseEntryRequired, total=False):
    file_version: LibraryVersion
    online_only: bool


class LibraryBrowse(TypedDict):
    entries: list[BrowseEntry]
    truncated: bool


class LibraryRegistrationIds(TypedDict):
    person_id: str
    file_id: str


class LibraryRegistration(LibraryRegistrationIds, total=False):
    version: LibraryVersion


class LibrarySuggestionEvidence(TypedDict):
    person_id: str
    confidence: Literal["strong_similarity"]
    shared_sites: int
    chromosomes: int
    relatedness: float
    opposing_genotypes: int


class LibrarySuggestion(TypedDict):
    status: Literal["match", "ambiguous", "no_match", "insufficient_data"]
    reason: (
        Literal[
            "unsupported_format",
            "panel_unavailable",
            "size_limit",
            "time_limit",
            "cancelled",
        ]
        | None
    )
    compared: int
    matches: list[LibrarySuggestionEvidence]
    incomplete: bool


class LibraryRevision(TypedDict):
    version: LibraryVersion


class LibraryPersonCreateRequired(LibraryRevision):
    name: Annotated[str, Constraints(pattern="^.{1,120}$")]


class LibraryPersonCreate(LibraryPersonCreateRequired, total=False):
    note: Annotated[str, Constraints(pattern="^.{0,500}$")]
    relationship: Annotated[str, Constraints(pattern="^.{0,60}$")]


class LibraryPersonCreated(LibraryRevision):
    person_id: str


class LibraryPersonUpdateRequired(LibraryRevision):
    name: Annotated[str, Constraints(pattern="^.{1,120}$")]
    note: Annotated[str, Constraints(pattern="^.{0,500}$")]


class LibraryPersonUpdate(LibraryPersonUpdateRequired, total=False):
    relationship: Annotated[str, Constraints(pattern="^.{0,60}$")]
    first_tested: Annotated[str, Constraints(pattern="^.{0,60}$")]


class LibraryConfirmation(LibraryRevision):
    confirmed: Literal[True]


class LibraryPersonRemove(LibraryConfirmation, total=False):
    delete_outputs: bool
    delete_file_ids: Annotated[
        list[LibraryVersion], Constraints(minItems=1, uniqueItems=True)
    ]


class LibraryPersonRemoved(LibraryRevision, total=False):
    deleted: list[str]


class LibraryRemovableFile(TypedDict):
    id: LibraryVersion
    name: str
    path: str
    size_bytes: int
    indexes: list[str]


class LibraryRemovableOutputs(TypedDict):
    version: LibraryVersion
    destructive_allowed: bool
    files: list[LibraryRemovableFile]


class LibraryPrimaryUpdateRequired(LibraryRevision):
    file_id: LibraryVersion


class LibraryPrimaryUpdate(LibraryPrimaryUpdateRequired, total=False):
    mate_file_id: LibraryVersion


class LibraryFileOriginUpdate(LibraryRevision):
    file_ids: Annotated[list[LibraryVersion], Constraints(minItems=1, uniqueItems=True)]
    origin: Literal["lab", "generated"]


class LibraryVisibility(LibraryConfirmation):
    listed: bool


class LibraryBatchVisibility(LibraryConfirmation):
    listed: bool
    file_ids: Annotated[list[LibraryVersion], Constraints(minItems=1, uniqueItems=True)]


class LibraryOriginUpdate(LibraryRevision):
    origin: Literal["lab", "generated"]


class LibraryFileMoveRequired(LibraryRevision):
    pass


class LibraryFileMove(LibraryFileMoveRequired, total=False):
    person_id: str
    name: Annotated[str, Constraints(pattern="^.{1,120}$")]


class LibraryFileMoved(LibraryRevision):
    person_id: str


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
    error: ErrorDetail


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


class LibraryImportRequest(LibraryRevision, total=False):
    """A quick scan's reviewed ``plan``, or a deep scan's ``scan_id`` with
    the user's ``decisions`` about the plan the server kept."""

    plan: dict[str, object]
    scan_id: Annotated[str, Constraints(pattern="^[a-f0-9]{32}$")]
    decisions: list[LibraryImportDecision]


class LibraryImportResult(LibraryRevision):
    imported: list[LibraryImportItem]


class Index(TypedDict):
    name: str
    version: str
    ops: str
    jobs: str
    openapi: str
    lookups: list[str]
    allowed_paths: list[str]


class OperationRequired(TypedDict):
    op: str
    kind: Kind
    summary: str
    certification: CertificationLabel


class OperationSummary(OperationRequired, total=False):
    destructive: bool


class _OperationDescriptionRequired(OperationSummary):
    command: str
    params: dict[str, object]


class OperationDescription(_OperationDescriptionRequired, total=False):
    destructive_allowed: bool


class Operations(TypedDict):
    ops: list[OperationSummary]


class JobSummaryRequired(TypedDict):
    id: str
    op: str
    status: Status
    created: Timestamp


class JobSummary(JobSummaryRequired, total=False):
    finished: Timestamp
    lane: Literal["download"]


class Jobs(TypedDict):
    jobs: list[JobSummary]


class JobHistoryUsage(TypedDict):
    jobs: int
    bytes: int
    min_jobs: int
    max_bytes: int


class JobHistoryRemoved(TypedDict):
    removed: list[str]


class WorkingCopyView(TypedDict):
    id: str
    source: str
    bytes: int
    last_used: float
    in_use: bool


class WorkingCopies(TypedDict):
    mode: str
    idle_hours: float
    max_size_gib: float
    copies: list[WorkingCopyView]


class WorkingCopyRemoved(TypedDict):
    removed: bool


class WorkingCopyUsage(TypedDict):
    bytes: int
    idle_hours: float


class JobRequired(JobSummaryRequired):
    kind: Kind


class JobProgress(TypedDict, total=False):
    stage: str
    message: str
    fraction: float
    fraction_scope: Literal["job", "step"]
    step: str
    step_status: Literal["planned", "running", "skipped", "succeeded", "failed"]
    bytes_done: int
    bytes_total: int
    eta_s: float
    working_copy: WorkingCopyUsage


class JobEventRequired(TypedDict):
    seq: int
    type: Literal["status", "progress"]
    time: Timestamp


class JobEvent(JobProgress, JobEventRequired, total=False):
    status: Status | Literal["cancelling"]


class JobError(TypedDict, total=False):
    kind: str
    message: str
    code: str | None
    repair_op: ReadinessRepair
    repair: RepairHint


class JobDetailRequired(JobRequired):
    supports_step_resume: bool
    output_count: int
    warning_count: int


class ReferenceDownload(TypedDict):
    code: str
    library: str


class JobInputs(TypedDict):
    paths: list[str]
    sample_selected: bool


class JobQueueRequired(TypedDict):
    position: int
    reason: Literal[
        "analysis_slot", "download_slot", "output_folder", "batch_pending", "stopping"
    ]


class JobQueue(JobQueueRequired, total=False):
    blocking_job: str


class JobOriginRequired(TypedDict):
    surface: Literal[
        "tools",
        "person",
        "library",
        "guided",
        "references",
        "batch",
        "api",
        "automatic",
    ]


class JobOrigin(JobOriginRequired, total=False):
    people: list[str]
    position: int
    total: int


class FailureAdviceRequired(TypedDict):
    reason: Literal[
        "missing_tool",
        "reference_missing",
        "reference_mismatch",
        "input_unreadable",
        "no_y_markers",
        "disk_full",
        "memory",
        "killed",
        "interrupted",
        "public_data",
        "offline",
    ]


class FailureAdvice(FailureAdviceRequired, total=False):
    tools: list[str]


class JobDetail(JobDetailRequired, total=False):
    lane: Literal["download"]
    started: Timestamp
    finished: Timestamp
    cancel_requested: Timestamp
    progress: JobProgress
    error: JobError
    rerun_of: str
    reference_download: ReferenceDownload
    inputs: JobInputs
    batch_member: Literal[True]
    queue: JobQueue
    origin: JobOrigin
    failure: FailureAdvice
    review_download: Literal[True]
    destructive: Literal[True]
    analysis_key: str


class DetailedJobs(TypedDict):
    jobs: list[JobDetail]


class JobInvocation(TypedDict):
    argv: list[str]
    shell: Literal["posix", "powershell"]
    command: str


class Job(JobRequired, total=False):
    lane: Literal["download"]
    started: Timestamp
    finished: Timestamp
    exit_code: int
    error: JobError
    progress: JobProgress
    working_copy: WorkingCopyUsage
    result: dict[str, object]
    cancel_requested: Timestamp
    params: dict[str, object]
    y_sex_override: Literal[True]
    rerun_of: str
    invocation: JobInvocation
    inputs: JobInputs
    batch_member: Literal[True]
    queue: JobQueue
    origin: JobOrigin
    failure: FailureAdvice
    review_download: Literal[True]
    destructive: Literal[True]


class VariantPageRequired(TypedDict):
    path: str
    rows: list[dict[str, object]]
    next_cursor: str | None


class VariantPage(VariantPageRequired, total=False):
    # acmg.DISCLAIMER, when a row has an acmg_* column: research use only.
    disclaimer: str
