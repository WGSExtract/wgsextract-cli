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
                Path(data["path"]).parent.as_posix(),
                extension,
                data.get("origin", "lab"),
                data.get("availability", "available"),
                data.get("identity"),
            )
        )
    selected = [next(f for f in files if f.path == name) for name in case["selected"]]
    choice = ReadChoice(selected[0], selected[1] if len(selected) == 2 else None)
    assert other_read_sets(tuple(files), choice) == case["other"]


@pytest.mark.parametrize("name", ["sample.ccs.bam", "sample.SUBREADS.BAM"])
def test_pacbio_warning_points_to_read_config_not_alignment_default(name):
    from wgsextract_cli.core.read_diagnostics import read_messages

    messages = read_messages(
        {
            "status": "single_end",
            "selected": [name],
            "alternative_sets": 1,
            "choice": "default",
            "warnings": [],
        }
    )
    assert len(messages) == 1
    assert "fastq_r1" in messages[0]
    assert "genome-config.toml" in messages[0]
    assert "--primary" not in messages[0]
    assert "--r1" not in messages[0]
