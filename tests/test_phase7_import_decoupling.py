"""Phase 7 (#2606): guard server_helpers and command-hub decoupling."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PKG = "wgsextract_cli"
PKG_PREFIX = PKG + "."
PACKAGE = ROOT / "src" / PKG


def _referenced_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            for alias in node.names:
                found.add(f"{node.module}.{alias.name}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.startswith(PKG_PREFIX):
                found.add(node.value)
    return found


def _assert_no_prefix(path: Path, forbidden: tuple[str, ...]) -> None:
    refs = _referenced_modules(path)
    hits = sorted(
        ref
        for ref in refs
        if any(ref == prefix or ref.startswith(prefix + ".") for prefix in forbidden)
    )
    assert not hits, f"{path.relative_to(ROOT)} references forbidden modules: {hits}"


def test_2606_p7_server_helpers_stays_decoupled_from_worker_and_operations() -> None:
    _assert_no_prefix(
        ROOT / "tests" / "server_helpers.py",
        (
            PKG_PREFIX + "server.worker",
            PKG_PREFIX + "server.operations",
        ),
    )
    _assert_no_prefix(
        ROOT / "tests" / "server_contract_validation.py",
        (
            PKG_PREFIX + "server.worker",
            PKG_PREFIX + "server.operations",
            PKG_PREFIX + "commands",
            PKG_PREFIX + "cli",
            PKG_PREFIX + "main",
        ),
    )


def test_2606_p7_command_leaf_helpers_stay_decoupled_from_cli_boundary() -> None:
    _assert_no_prefix(
        PACKAGE / "commands" / "annotate" / "_chain_metadata.py",
        (PKG_PREFIX + "main", PKG_PREFIX + "cli"),
    )
    _assert_no_prefix(
        PACKAGE / "commands" / "_analyze_results.py",
        (
            PKG_PREFIX + "main",
            PKG_PREFIX + "cli",
            PKG_PREFIX + "commands.annotate.chain",
        ),
    )
    _assert_no_prefix(
        PACKAGE / "commands" / "_deps_status.py",
        (
            PKG_PREFIX + "commands._readiness",
            PKG_PREFIX + "commands.ref.needs",
            PKG_PREFIX + "cli",
            PKG_PREFIX + "main",
        ),
    )
    _assert_no_prefix(
        PACKAGE / "commands" / "benchmark" / "_subprocess.py",
        (PKG_PREFIX + "main", PKG_PREFIX + "cli"),
    )


def test_2606_p7_in_process_harness_requires_explicit_worker_command(
    tmp_path: Path,
) -> None:
    from tests.server_helpers import _WorkerHarnessClient

    harness = _WorkerHarnessClient([tmp_path])
    try:
        with pytest.raises(RuntimeError, match="worker_command"):
            harness._admit_and_run(
                "info",
                {"params": {"input": str(tmp_path / "a.bam")}},
                allow_online=False,
                digest=None,
                wait=False,
            )
    finally:
        harness.close()
