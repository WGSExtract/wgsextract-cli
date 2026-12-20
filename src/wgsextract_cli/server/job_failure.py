"""Plain-language guidance for saved job diagnostics and log endings."""

from __future__ import annotations

import re
import signal
from typing import TYPE_CHECKING

from wgsextract_cli.policy import online_only_policy, y_dna_sex_gate_policy

from .job_origin import log_line

_ONLINE_ONLY_POLICY = online_only_policy()
_Y_SEX_GATE = y_dna_sex_gate_policy()

if TYPE_CHECKING:
    from .transport import FailureAdvice, JobError, Status

_TOOLS = re.compile(
    r"Missing required (?:optional )?(?:tool|command)\(s\):\s*([^\r\n.]+)", re.I
)
_TOOL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_+-]{0,40}")


def advice_for(
    status: Status, error: JobError | None, exit_code: int | None, op: str
) -> FailureAdvice | None:
    if status == "interrupted":
        return {"reason": "interrupted"}
    if status != "failed":
        return None
    error = error or {}
    code = error.get("code")
    message = error.get("message") or ""
    lower = message.lower()
    if found := _TOOLS.search(message):
        tools = [
            name
            for name in re.split(r"[\s,]+", found[1].strip())
            if _TOOL_NAME.fullmatch(name)
        ]
        if tools:
            return {"reason": "missing_tool", "tools": list(dict.fromkeys(tools))[:8]}
    if code in {
        "reference_missing",
        _ONLINE_ONLY_POLICY.reference_unconfirmed_code,
        "reference_metadata_unavailable",
        "vep_cache_missing",
    }:
        return {"reason": "reference_missing"}
    if code == "public_data_missing":
        return {"reason": "public_data"}
    if (
        code in {"missing_dependency", "tool_missing"}
        or error.get("kind") == "missing_dependency"
    ):
        return {"reason": "missing_tool"}
    if code in {"reference_mismatch", "assembly_mismatch"}:
        return {"reason": "reference_mismatch"}
    if code in {
        "input_unavailable",
        "fastq_input_missing",
        "missing_input",
        "alignment_quickcheck_failed",
        "roh_input_unreadable",
    } or any(
        phrase in lower
        for phrase in (
            "input file not found",
            "input file does not exist",
            "could not read input",
            "could not open input",
        )
    ):
        return {"reason": "input_unreadable"}
    if code == _Y_SEX_GATE.block_code or (
        op == "lineage/y" and "no y-chromosome markers" in lower
    ):
        return {"reason": "no_y_markers"}
    if code in {"disk_full", "output_disk_full"} or any(
        phrase in lower
        for phrase in (
            "no space left on device",
            "disk is full",
            "errno 28",
            "not enough space on the disk",
        )
    ):
        return {"reason": "disk_full"}
    if (
        exit_code == -getattr(signal, "SIGKILL", 9)
        or "worker exited (-9)" in lower
        or "sigkill" in lower
    ):
        return {"reason": "killed"}
    if any(
        phrase in lower
        for phrase in ("out of memory", "cannot allocate memory", "memoryerror")
    ):
        return {"reason": "memory"}
    if (
        "worker exited (-15)" in lower
        or "sigterm" in lower
        or "server stopped" in lower
        or "shut down or restarted" in lower
    ):
        return {"reason": "interrupted"}
    if code in {
        "network_off",
        "network_disabled",
        "job_network_disabled",
        "download_network_blocked",
    } or any(
        phrase in lower
        for phrase in ("network access is off", "network mode is off", "network=off")
    ):
        return {"reason": "offline"}
    return None


def advice_line(advice: FailureAdvice) -> str:
    if advice["reason"] == "missing_tool":
        tools = ", ".join(advice.get("tools", []))
        cause = (
            f"Missing programs: {tools}." if tools else "A required program is missing."
        )
        return f"{cause} Install the missing programs in Installed programs, then run again."
    return {
        "reference_missing": "Reference data is missing. In Reference data, choose what this input needs.",
        "reference_mismatch": "The input and reference do not match. Choose a compatible reference before running again.",
        "input_unreadable": "An input could not be read. Check the file in Library before running again.",
        "no_y_markers": "No Y markers passed checks. Check Y coverage and the reference; this can be expected for an XX sample.",
        "disk_full": "The output or temporary disk is full. Free space or choose another folder before running again.",
        "memory": "The job ran out of memory. Close other jobs or lower the tool's resource settings before running again.",
        "killed": "The worker was killed. Check available memory and other jobs before running again.",
        "interrupted": "The job stopped before finishing. Resume it if available, or run it again.",
        "public_data": "Required public data is missing. Review what needs to be downloaded before running again.",
        "offline": "Network access was off. Review the required download and opt in before running again.",
    }[advice["reason"]]


def closing_notes(
    status: Status, error: JobError | None, exit_code: int | None, op: str
) -> tuple[str, ...]:
    if not error or status == "succeeded":
        return ()
    detail = log_line(error.get("message") or "")
    if advice := advice_for(status, error, exit_code, op):
        headline = advice_line(advice)
        return (f"Technical details: {detail}", headline) if detail else (headline,)
    return (detail,) if detail else ()
