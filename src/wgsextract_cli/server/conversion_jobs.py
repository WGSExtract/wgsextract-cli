"""Accept conversion evidence only from this server's completed workers."""

import contextlib
import hmac
import json
import secrets
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from wgsextract_cli.api._specs._server_bam import REMOVE, VERIFY
from wgsextract_cli.core.conversion_evidence import CONVERSION_OPS
from wgsextract_cli.core.file_lock import exclusive_lock

from .job_record import Job
from .operations import REFERENCE_REMOVAL, PathGuard, RequestError


@contextlib.contextmanager
def library_provenance_lock(
    registry_path: Path,
    *,
    timeout: float = 30,
    checkpoint: Callable[[], None] | None = None,
) -> Iterator[None]:
    """Serialize library provenance edits and guarded conversion source moves."""
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(registry_path, timeout=timeout, checkpoint=checkpoint):
        yield


def _lab_protected(path: Path) -> RequestError:
    return RequestError(
        403,
        "lab_file_protected",
        f"Cannot move {path.name}: lab and original files are protected.",
    )


def require_conversion_source_unprotected(
    evidence: dict[str, Any],
    *,
    registry_path: Path,
    allowed: Sequence[str] | None,
    catalog_root: Path | None,
) -> None:
    """Refuse ``bam/remove-source`` when the verified source is a protected lab original."""
    sources = evidence.get("source")
    if not isinstance(sources, list) or len(sources) != 1:
        return
    raw_path = sources[0].get("path") if isinstance(sources[0], dict) else None
    if not isinstance(raw_path, str) or not raw_path:
        return
    source_path = Path(raw_path)

    from wgsextract_cli.core.mygenomes.files import generated_origin

    from .library import _id
    from .library_browse import canonical_library_scope
    from .library_catalog_sync import (
        _enclosing_overlay,
        _scan_mygenomes_overlays,
        discover_source_overlays,
        explicit_catalog_origin,
        is_protected_catalog_file,
    )
    from .library_mygenomes import canonical_dir, canonical_file
    from .library_outputs import destructive_removal_blocker
    from .library_registry import LibraryRegistry

    resolved = canonical_file(source_path)
    if resolved is not None:
        canonical = resolved[0]
    else:
        try:
            canonical = source_path.resolve()
        except OSError:
            canonical = source_path.absolute()
    candidate_ids = {_id(source_path), _id(canonical)}

    registry_generated = False
    if registry_path.is_file():
        try:
            registry = LibraryRegistry._decode(
                json.loads(registry_path.read_text(encoding="utf-8"))
            )
        except (OSError, ValueError, KeyError, RecursionError) as error:
            raise RequestError(
                409,
                "provenance_incomplete",
                f"Could not read library provenance before moving {source_path.name}: {error}",
            ) from error
        for fid in candidate_ids:
            origin = registry.origins.get(fid)
            if origin == "lab":
                raise _lab_protected(source_path)
            if origin == "generated":
                registry_generated = True
            saved = registry.visibility.get(fid)
            saved_cat = saved.get("mygenomes") if saved is not None else None
            if isinstance(saved_cat, dict) and saved_cat.get("origin") == "lab":
                raise _lab_protected(source_path)

    roots: list[Path] = (
        [Path(root) for root in allowed] if allowed is not None else [canonical.parent]
    )
    if catalog_root is not None:
        roots.append(catalog_root)
    scope = PathGuard(roots)
    discovery = discover_source_overlays(
        [canonical], (), scope, scope, include_mygenomes=True
    )
    discovered = dict(discovery.overlays)
    incomplete = discovery.incomplete
    online_only = discovery.online_only
    canon_catalog_root: Path | None = None
    if catalog_root is not None and catalog_root.exists():
        canon_scope = canonical_library_scope(scope)
        canon_catalog_root = canonical_dir(catalog_root)
        if canon_scope.allows(canon_catalog_root):
            checked = set(discovered.keys())
            scan_incomplete, scan_online_only = _scan_mygenomes_overlays(
                canon_catalog_root, canon_scope, checked, discovered, set(), set()
            )
            incomplete = incomplete or scan_incomplete
            online_only = online_only or scan_online_only
    if incomplete:
        blocker = destructive_removal_blocker(
            truncated=False,
            provenance_incomplete=True,
            provenance_online_only=online_only,
        )
        if blocker is not None:
            raise blocker
    overlays = tuple(discovered.values())
    if is_protected_catalog_file(canonical, overlays):
        raise _lab_protected(source_path)
    explicit = explicit_catalog_origin(canonical, overlays)
    if explicit is None and not registry_generated:
        enclosing = _enclosing_overlay(canonical, overlays)
        if (
            enclosing is not None
            and not enclosing.created
            and not generated_origin(canonical)
        ):
            raise _lab_protected(source_path)
        if (
            canon_catalog_root is not None
            and canonical.is_relative_to(canon_catalog_root)
            and not generated_origin(canonical)
        ):
            raise _lab_protected(source_path)


class ConversionJobs:
    def __init__(self) -> None:
        self._key = secrets.token_bytes(32)
        self._removal: str | None = None

    def reserve(self, job: Job, *, busy: bool) -> None:
        """Called under the job manager lock, including for queries."""
        removal = job.op in (REMOVE, REFERENCE_REMOVAL)
        if self._removal or (removal and busy):
            raise RequestError(
                409, "in_use", "Guarded removal requires an idle job server."
            )
        if removal:
            self._removal = job.id

    def release(self, job_id: str) -> None:
        if self._removal == job_id:
            self._removal = None

    def _signature(self, job: Job, evidence: dict[str, Any]) -> str:
        message = json.dumps([job.id, job.op, evidence], sort_keys=True).encode()
        return hmac.digest(self._key, message, "sha256").hex()

    @staticmethod
    def _evidence(job: Job, name: str) -> dict[str, Any] | None:
        details = (job.result or {}).get("details")
        evidence = details.get(name) if isinstance(details, dict) else None
        return evidence if isinstance(evidence, dict) else None

    def seal(self, job: Job) -> None:
        if job.op in CONVERSION_OPS:
            evidence = self._evidence(job, "conversion")
        elif job.op == VERIFY:
            evidence = self._evidence(job, "verification")
        else:
            return
        if evidence:
            job.conversion_signature = self._signature(job, evidence)

    def prepare(self, job: Job, get: Callable[[str], Job | None]) -> None:
        if job.op == VERIFY:
            previous = get(job.params["conversion_job_id"])
            name, operations = "conversion", CONVERSION_OPS
        elif job.op == REMOVE:
            if job.params.get("confirmed") is not True:
                raise RequestError(
                    400, "confirmation_required", "Confirm source removal explicitly."
                )
            previous = get(job.params["verification_job_id"])
            name, operations = "verification", frozenset({VERIFY})
        else:
            return
        evidence = (
            self._evidence(previous, name)
            if previous is not None
            and previous.op in operations
            and previous.status == "succeeded"
            else None
        )
        if (
            previous is None
            or evidence is None
            or not isinstance(previous.conversion_signature, str)
            or not hmac.compare_digest(
                self._signature(previous, evidence), previous.conversion_signature
            )
            or (
                job.op == REMOVE
                and (
                    evidence.get("status") != "equivalent"
                    or evidence.get("removable") is not True
                )
            )
        ):
            raise RequestError(
                409,
                f"{name}_required",
                f"Use a successful, eligible {name} job from this server session.",
            )
        job.conversion_evidence = evidence
