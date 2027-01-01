"""One-shot local preflight receipts, not certification evidence.

An existing claim is never reclaimed: worker loss is not proof that its checks
stopped. Observers may read a receipt without owning or restarting the worker.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any


def attempt_directory(name: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", name):
        raise ValueError(
            "Attempt name needs 1–80 letters, digits, underscores or hyphens"
        )
    return Path("out/preflight/attempts", name).resolve()


def _sync_directory(directory: Path) -> None:
    if os.name == "posix":
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _publish(directory: Path, receipt: dict[str, Any]) -> None:
    pending = directory / "receipt.pending"
    with pending.open("w", encoding="utf-8") as stream:
        json.dump(receipt, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(directory / "receipt.json")
    _sync_directory(directory)


def recover(directory: Path, identity: dict[str, Any]) -> dict[str, Any]:
    """Read only; a partial or missing receipt must never be a successful run."""
    try:
        receipt: dict[str, Any] = json.loads(
            (directory / "receipt.json").read_text(encoding="utf-8")
        )
    except FileNotFoundError:
        return {"state": "incomplete", "exit_code": 2}
    if not isinstance(receipt, dict):
        raise ValueError("Invalid preflight attempt receipt")
    if receipt.get("identity") != identity:
        raise ValueError("Preflight attempt inputs changed; use a new attempt name")
    state = receipt.get("state")
    if not isinstance(state, str) or state not in {
        "running",
        "completed",
        "interrupted",
    }:
        raise ValueError("Invalid preflight attempt state")
    if state == "completed" and (
        type(receipt.get("exit_code")) is not int
        or receipt["exit_code"] not in {0, 1, 2}
    ):
        raise ValueError("Invalid preflight attempt exit code")
    return receipt


def run_attempt(
    directory: Path,
    identity: dict[str, Any],
    execute: Callable[[], int],
    verify: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Claim once, then publish a terminal receipt only after rechecking inputs."""
    directory.parent.mkdir(parents=True, exist_ok=True)
    try:
        directory.mkdir()
    except FileExistsError:
        return recover(directory, identity)
    _sync_directory(directory.parent)
    receipt = {"identity": identity, "state": "running", "exit_code": 2}
    _publish(directory, receipt)
    try:
        if verify() != identity:
            raise ValueError("Preflight attempt inputs changed before execution")
        code = execute()
        if verify() != identity:
            raise ValueError("Preflight attempt inputs changed during execution")
        receipt.update(state="completed", exit_code=code)
    except BaseException as error:
        receipt.update(state="interrupted", exit_code=2, error=str(error))
        _publish(directory, receipt)
        raise
    _publish(directory, receipt)
    return receipt


def report_receipt(directory: Path, receipt: dict[str, Any]) -> int:
    state = receipt["state"]
    print(f"Preflight attempt {state}: {directory / 'receipt.json'}")
    if state != "completed":
        print(
            "No complete result. Recovery does not restart checks; inspect the worker."
        )
        return 2
    print(f"Recorded exit code: {receipt['exit_code']}; not certification evidence")
    return int(receipt["exit_code"])
