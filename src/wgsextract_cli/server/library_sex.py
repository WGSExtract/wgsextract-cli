"""Bounded background screening for the library; source folders stay untouched."""

from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from threading import Lock
from time import monotonic

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.artifact_facts import index_paths
from wgsextract_cli.core.quick_sex import (
    MULTISAMPLE_REASON,
    SexEvidence,
    combine_sex,
    detect_sex,
    verified_single_sample_variant,
)
from wgsextract_cli.core.sample_types import is_observed_sex
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.y_lineage_gate import workspace_y_evidence

from .library import MAX_FILES, _workspace, file_stamp
from .operations import PathGuard
from .transport import LibraryFile, LibraryPerson, LibrarySex

_KINDS = {"BAM": "bam", "CRAM": "cram", "VCF": "vcf", "gVCF": "vcf", "RAW": "raw"}
_PENDING_LIMIT = 8
_CACHE_LIMIT = MAX_FILES * 2
_RECHECK_AFTER = 300
_Key = tuple[Path, tuple[int, ...], tuple[int, ...]]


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
        self._pending: dict[_Key, Future[SexEvidence]] = {}
        self._cache: OrderedDict[_Key, tuple[float, SexEvidence]] = OrderedDict()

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
    ) -> None:
        kind = _KINDS.get(file["kind"])
        if not kind:
            return

        def allowed(candidate: str) -> bool:
            return any(scope.allows(candidate) for scope in scopes)

        if not allowed(str(path)):
            return
        # A registered file can bypass the directory scan. Apply the same
        # bounded workspace read, and pass that document to every fact lookup.
        bounded = next(
            (
                found
                for scope in scopes
                if (found := _workspace(path.parent, scope, read_facts=True))
            ),
            None,
        )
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

        def publish(evidence: SexEvidence) -> None:
            if declaration:
                file["sex_evidence"] = _wire(declaration)
            prior = file.get("observed_sex")
            if (
                evidence.supported
                or declaration
                or not (prior and SexEvidence(**prior).supported)
            ):
                self._attach(file, evidence)
            with read_scope.limited_to(allowed):
                file["y_sex_evidence"] = _wire(
                    workspace_y_evidence(
                        path, declaration or evidence, workspace, doc=doc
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
            with read_scope.limited_to(allowed):
                indexes = index_paths(path, kind) if kind != "raw" else []
            if kind != "raw" and not indexes:
                publish(SexEvidence(method="no local index; sex was not checked"))
                return
            index_stamp = file_stamp(Path(indexes[0]).stat()) if indexes else ()
        except OSError:
            publish(SexEvidence(method="the local index could not be read"))
            return
        key = (path, stamp, index_stamp)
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
            if (
                not current
                and key not in self._pending
                and len(self._pending) < _PENDING_LIMIT
            ):
                self._pending[key] = self._pool.submit(
                    copy_context().run, self._inspect, file["id"], key, kind, allowed
                )
        if cached or observed or declaration:
            publish(cached[1] if cached else observed or SexEvidence())
        else:
            file["y_sex_evidence"] = _wire(SexEvidence())
        if not current:
            if not cached and not declaration:
                file["sex_pending"] = True
            else:
                file["sex_refreshing"] = True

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
        while len(self._cache) > _CACHE_LIMIT:
            self._cache.popitem(last=False)

    def _inspect(
        self, file_id: str, key: _Key, kind: str, allowed: Callable[[str], bool]
    ) -> SexEvidence:
        path, stamp, _ = key
        if not allowed(str(path)) or file_stamp(path.lstat()) != stamp:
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
