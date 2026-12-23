"""Shared Python/daemon cases for uncreated workspace library folders."""

import json
from pathlib import Path

import pytest

from wgsextract_cli.commands.serve import _uncreated_workspace_root

CASES = json.loads(
    (Path(__file__).parent / "fixtures/uncreated_workspace_roots.json").read_text()
)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_uncreated_workspace_roots(tmp_path: Path, case: dict) -> None:
    workspace = tmp_path / "workspace"
    root = tmp_path / case["root"]
    if case["workspace_exists"]:
        workspace.mkdir()
    if case["root_exists"]:
        root.mkdir(parents=True, exist_ok=True)
    assert _uncreated_workspace_root(root, workspace) is case["uncreated"]
