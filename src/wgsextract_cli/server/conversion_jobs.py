"""Accept conversion evidence only from this server's completed workers."""

import hmac
import json
import secrets
from collections.abc import Callable
from typing import Any

from wgsextract_cli.api._specs._server_bam import REMOVE, VERIFY
from wgsextract_cli.core.conversion_evidence import CONVERSION_OPS
from wgsextract_cli.policy import destructive_policy

from .job_record import Job
from .operations import REFERENCE_REMOVAL, RequestError

_DESTRUCTIVE_POLICY = destructive_policy()


class ConversionJobs:
    def __init__(self) -> None:
        self._key = secrets.token_bytes(32)
        self._removal: str | None = None

    def reserve(self, job: Job, *, busy: bool) -> None:
        """Called under the job manager lock, including for queries."""
        removal = job.op in (REMOVE, REFERENCE_REMOVAL)
        if self._removal or (
            removal and busy and _DESTRUCTIVE_POLICY.conversion_requires_idle_server
        ):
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
            required_code = _DESTRUCTIVE_POLICY.conversion_required_code
        elif job.op == REMOVE:
            if (
                _DESTRUCTIVE_POLICY.conversion_requires_confirmed
                and job.params.get("confirmed") is not True
            ):
                raise RequestError(
                    400, "confirmation_required", "Confirm source removal explicitly."
                )
            previous = get(job.params["verification_job_id"])
            name, operations = "verification", frozenset({VERIFY})
            required_code = "verification_required"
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
                    evidence.get("status")
                    != _DESTRUCTIVE_POLICY.conversion_required_status
                    or evidence.get("removable") is not True
                )
            )
        ):
            raise RequestError(
                409,
                required_code,
                f"Use a successful, eligible {name} job from this server session.",
            )
        job.conversion_evidence = evidence
