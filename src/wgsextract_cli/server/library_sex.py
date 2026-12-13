"""Bounded background screening for the library; source folders stay untouched."""

from collections import OrderedDict
from collections.abc import Callable, Collection
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from time import monotonic

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.artifact_facts import candidate_index_paths, index_paths
from wgsextract_cli.core.dataless_io import without_dataless_materialization
from wgsextract_cli.core.paths import is_cloud_offline, is_cloud_offline_path
from wgsextract_cli.core.quick_sex import (
    MULTISAMPLE_REASON,
    SexEvidence,
    combine_sex,
    detect_sex,
    verified_single_sample_variant,
)
from wgsextract_cli.core.sample_state import WorkspaceState
from wgsextract_cli.core.sample_types import is_observed_sex
from wgsextract_cli.core.sample_workspace import SampleWorkspace, workspace_for
from wgsextract_cli.core.sample_workspace_format import WORKSPACE_FILE
from wgsextract_cli.core.y_lineage_gate import (
    inherited_lineage_workspace,
    recorded_y_evidence,
    workspace_y_evidence,
)

from .library import MAX_FILES, WatchedFiles, _workspace, file_stamp, watch_file
from .operations import PathGuard
from .transport import LibraryFile, LibraryPerson, LibrarySex

_KINDS = {"BAM": "bam", "CRAM": "cram", "VCF": "vcf", "gVCF": "vcf", "RAW": "raw"}
_PENDING_LIMIT = 8
_CACHE_LIMIT = MAX_FILES * 2
_RECHECK_AFTER = 300
SexCacheKey = tuple[Path, tuple[int, ...], tuple[int, ...]]
_Key = SexCacheKey
_Workspace = tuple[SampleWorkspace, WorkspaceState]
_Task = tuple[str, _Key, str, Callable[[str], bool]]


@dataclass
class LibrarySexSnapshot:
    workspaces: dict[Path, _Workspace | None] = field(default_factory=dict)
    peers: dict[Path, dict[str, SexEvidence]] = field(default_factory=dict)
    refreshes: list[_Task] = field(default_factory=list)
    watched_files: WatchedFiles = field(default_factory=dict)
    used_keys: set[SexCacheKey] = field(default_factory=set)


def _wire(evidence: SexEvidence) -> LibrarySex:
    return {
        "value": evidence.value,
        "method": evidence.method,
        "confidence": evidence.confidence,
        "declared": evidence.declared,
    }


def summarize_person_sex(person: LibraryPerson) -> None:
    facts = [
        SexEvidence(**fact)
        for file in person["files"]
        if (fact := file.get("sex_evidence")) is not None
    ]
    evidence = combine_sex(facts)
    if (
        not evidence.declared
        and not any(item.supported for item in facts)
        and any(file.get("sex_pending") for file in person["files"])
    ):
        evidence = SexEvidence(method="file evidence is still being checked")
    person["sex_evidence"] = _wire(evidence)


class LibrarySexScreen:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = Lock()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="library-sex")
        self._closed = False
        self._revision = 0
        self._pending: dict[_Key, Future[SexEvidence]] = {}
        self._cache: OrderedDict[_Key, tuple[float, SexEvidence]] = OrderedDict()

    def state_token(
        self, keys: Collection[SexCacheKey] | None = None
    ) -> tuple[int, bool, bool]:
        now = monotonic()
        with self._lock:
            has_expired = (
                any(
                    (entry := self._cache.get(key)) is not None
                    and not entry[1].supported
                    and now - entry[0] >= _RECHECK_AFTER
                    for key in keys
                )
                if keys is not None
                else False
            )
            return (
                self._revision,
                any(f.done() for f in self._pending.values()),
                has_expired,
            )

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._pool.shutdown(wait=False, cancel_futures=True)

    def add(
        self,
        file: LibraryFile,
        path: Path,
        stamp: tuple[int, ...],
        *scopes: PathGuard,
        snapshot: LibrarySexSnapshot,
        scanned_workspace: _Workspace | None,
    ) -> None:
        if file.get("status") == "online_only":
            return
        kind = _KINDS.get(file["kind"])
        if not kind:
            return

        def in_scope(candidate: str) -> bool:
            return any(scope.allows(candidate) for scope in scopes)

        if not in_scope(str(path)):
            return
        try:
            if is_cloud_offline(path.lstat()):
                file["status"] = "online_only"
                return
        except OSError:
            return

        def allowed(candidate: str) -> bool:
            return in_scope(candidate) and not is_cloud_offline_path(candidate)

        # A registered file can bypass the directory scan. Apply the same
        # bounded workspace read, and pass that document to every fact lookup.
        bounded: _Workspace | None
        if path.parent not in snapshot.workspaces:
            local_ws_path = path.parent / WORKSPACE_FILE
            if any(scope.allows(local_ws_path) for scope in scopes):
                watch_file(snapshot.watched_files, local_ws_path)
            with read_scope.limited_to(allowed):
                if scanned_workspace and scanned_workspace[0].folder == path.parent:
                    bounded = scanned_workspace
                else:
                    bounded = next(
                        (
                            found
                            for scope in scopes
                            if (
                                found := _workspace(path.parent, scope, read_facts=True)
                            )
                        ),
                        None,
                    )
                    if not bounded and not workspace_for(path):
                        bounded = scanned_workspace or inherited_lineage_workspace(path)
                snapshot.workspaces[path.parent] = bounded
            if bounded is not None and in_scope(str(bounded[0].path)):
                watch_file(snapshot.watched_files, bounded[0].path)
        bounded = snapshot.workspaces[path.parent]
        workspace, doc = bounded if bounded else (None, None)
        with read_scope.limited_to(allowed):
            cohort = (
                kind == "vcf"
                and bool(bounded or file.get("sex_evidence"))
                and not verified_single_sample_variant(path)
            )
            declaration = None
            observed = None
            if workspace and doc:
                overrides = (
                    workspace.file_overrides(path, doc)
                    if cohort
                    else workspace.overrides(path, doc)
                )
                if value := overrides.get("sex"):
                    declaration = SexEvidence(value, "declared", "high", True)
                if not cohort and (fact := workspace.detected("sex", path, doc=doc)):
                    observed = SexEvidence.from_fact(fact)
                if (
                    not cohort
                    and workspace.is_genome_folder
                    and workspace.folder not in snapshot.peers
                ):
                    snapshot.peers[workspace.folder] = recorded_y_evidence(
                        workspace, doc
                    )

        def publish(evidence: SexEvidence) -> None:
            if declaration:
                file["sex_evidence"] = _wire(declaration)
                file["sex"] = declaration.value
            prior = file.get("observed_sex")
            retained = SexEvidence(**prior) if prior else None
            if evidence.supported or not (retained and retained.supported):
                self._attach(file, evidence)
                retained = evidence
            with read_scope.limited_to(allowed):
                file["y_sex_evidence"] = _wire(
                    workspace_y_evidence(
                        path,
                        declaration or retained or evidence,
                        workspace,
                        doc=doc,
                        peers=snapshot.peers.get(workspace.folder)
                        if workspace
                        else None,
                    )
                )

        if cohort:
            file.pop("sex", None)
            file.pop("sex_evidence", None)
            file.pop("observed_sex", None)
            publish(SexEvidence(method=MULTISAMPLE_REASON))
            return
        if observed and observed.supported:
            publish(observed)
            return
        try:
            if kind != "raw":
                for candidate in candidate_index_paths(path, kind):
                    if in_scope(str(candidate)):
                        watch_file(snapshot.watched_files, candidate)
            with read_scope.limited_to(in_scope):
                indexes = index_paths(path, kind) if kind != "raw" else []
            if kind != "raw" and not indexes:
                publish(SexEvidence(method="no local index; sex was not checked"))
                return
            if indexes:
                index_info = Path(indexes[0]).stat()
                if is_cloud_offline(index_info):
                    publish(
                        SexEvidence(
                            method="the local index is online only; sex was not checked"
                        )
                    )
                    return
                index_stamp = file_stamp(index_info)
            else:
                index_stamp = ()
        except OSError:
            publish(SexEvidence(method="the local index could not be read"))
            return
        key = (path, stamp, index_stamp)
        snapshot.used_keys.add(key)
        with self._lock:
            if self._closed:
                return
            self._collect()
            cached = self._cache.get(key)
            current = cached and (
                cached[1].supported or monotonic() - cached[0] < _RECHECK_AFTER
            )
            if cached:
                self._cache.move_to_end(key)
            if not current:
                task = (file["id"], key, kind, allowed)
                if cached:
                    snapshot.refreshes.append(task)
                else:
                    self._submit(task)
        if cached or observed or declaration:
            publish(cached[1] if cached else observed or SexEvidence())
        else:
            file["y_sex_evidence"] = _wire(SexEvidence())
        if not current:
            if not cached and not declaration:
                file["sex_pending"] = True
            else:
                file["sex_refreshing"] = True

    def finish(self, snapshot: LibrarySexSnapshot) -> None:
        """Collect completed work and only spend spare capacity refreshing files already seen."""
        with self._lock:
            if self._closed:
                return
            self._collect()
            for task in snapshot.refreshes:
                if len(self._pending) >= _PENDING_LIMIT:
                    break
                self._submit(task)

    def _submit(self, task: _Task) -> None:
        file_id, key, kind, allowed = task
        if key not in self._pending and len(self._pending) < _PENDING_LIMIT:
            self._pending[key] = self._pool.submit(
                copy_context().run, self._inspect, file_id, key, kind, allowed
            )

    @staticmethod
    def _attach(file: LibraryFile, evidence: SexEvidence) -> None:
        file["observed_sex"] = _wire(evidence)
        if not file.get("sex_evidence", {}).get("declared"):
            file["sex_evidence"] = _wire(evidence)
        if file["sex_evidence"]["value"] != "Unknown":
            file["sex"] = file["sex_evidence"]["value"]

    def _collect(self) -> None:
        for key, future in list(self._pending.items()):
            if not future.done():
                continue
            del self._pending[key]
            try:
                evidence = future.result()
            except (OSError, ValueError):
                evidence = SexEvidence(
                    method="local sex-chromosome evidence could not be read"
                )
            self._cache[key] = (monotonic(), evidence)
            self._cache.move_to_end(key)
            self._revision += 1
        while len(self._cache) > _CACHE_LIMIT:
            self._cache.popitem(last=False)

    @without_dataless_materialization()
    def _inspect(
        self, file_id: str, key: _Key, kind: str, allowed: Callable[[str], bool]
    ) -> SexEvidence:
        path, stamp, _ = key
        info = path.lstat()
        if is_cloud_offline(info):
            return SexEvidence(method="the file is online only; sex was not checked")
        if not allowed(str(path)) or file_stamp(info) != stamp:
            return SexEvidence(method="the file changed before it could be checked")
        store = SampleWorkspace(self.root / file_id)
        if fact := store.detected("sex", path):
            return SexEvidence.from_fact(fact)
        with read_scope.limited_to(allowed):
            evidence = detect_sex(path, raw=kind == "raw")
        if (
            evidence.supported
            and is_observed_sex(evidence.value)
            and allowed(str(path))
            and file_stamp(path.lstat()) == stamp
        ):
            store.folder.mkdir(parents=True, exist_ok=True)
            store.record(
                "sex",
                path,
                evidence.value,
                method=evidence.method,
                confidence=evidence.confidence,
            )
        return evidence
