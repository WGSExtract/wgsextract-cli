"""Shared Python/native diagnostic-count contract."""

import json
from pathlib import Path

import pytest

from wgsextract_cli.core.read_names import read_name
from wgsextract_cli.core.read_set import ReadCandidate, ReadChoice, other_read_sets


@pytest.mark.parametrize(
    "case",
    json.loads(
        (Path(__file__).parent / "fixtures/read_set/diagnostics.json").read_text()
    ),
    ids=lambda case: case["name"],
)
def test_other_read_sets(case):
    files = []
    for data in case["files"]:
        role, family, extension = read_name(Path(data["path"]))
        files.append(
            ReadCandidate(
                data["path"],
                role,
                family,
                ".",
                extension,
                data.get("origin", "lab"),
                data.get("availability", "available"),
                data.get("identity"),
            )
        )
    selected = [next(f for f in files if f.path == name) for name in case["selected"]]
    choice = ReadChoice(selected[0], selected[1] if len(selected) == 2 else None)
    assert other_read_sets(tuple(files), choice) == case["other"]
