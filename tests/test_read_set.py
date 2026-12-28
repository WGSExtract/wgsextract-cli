"""Contract cases shared with the future native read-set resolver."""

import json
from dataclasses import replace
from pathlib import Path, PurePosixPath

import pytest

from wgsextract_cli.core.read_set import (
    ReadCandidate,
    ReadChoice,
    ReadSetRequest,
    resolve_read_set,
)

FIXTURES = Path(__file__).parent / "fixtures/read_set/resolution.json"
CASES = json.loads(FIXTURES.read_text())


def candidate(path: str, role: str = "r1", key: str = "s") -> ReadCandidate:
    return ReadCandidate(
        path=path,
        role=role,
        family=key,
        folder=str(Path(path).parent),
        extension="".join(Path(path).suffixes),
    )


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_read_set_contract(case):
    files = tuple(
        ReadCandidate(
            **{
                "folder": str(PurePosixPath(file["path"]).parent),
                "extension": "".join(PurePosixPath(file["path"]).suffixes),
                **file,
            }
        )
        for file in case["files"]
    )
    by_path = {f.path: f for f in files}

    def choice(paths, origin):
        if paths is None:
            return None
        r1, r2 = paths
        return ReadChoice(
            by_path[r1] if r1 is not None else None,
            by_path[r2] if r2 is not None else None,
            origin,
        )

    result = resolve_read_set(
        ReadSetRequest(
            files,
            saved=choice(case.get("saved"), "saved_legacy"),
            explicit=choice(case.get("explicit"), "explicit_run"),
            excluded=frozenset(case.get("excluded", [])),
        )
    )
    expected = case["expected"]
    origin = (
        "explicit_run"
        if "explicit" in case
        else "saved_legacy"
        if "saved" in case
        else "inferred"
    )
    origin = expected.get("origin", origin)
    assert result.status == expected["status"]
    assert result.reason == expected["reason"]
    assert result.selected == choice(expected["selected"], origin)
    assert result.candidates == tuple(
        choice(paths, origin) for paths in expected["candidates"]
    )
    assert result.suggestions == tuple(
        choice(paths, origin) for paths in expected["suggestions"]
    )


def test_explicit_single_stream_is_not_opened(tmp_path):
    stream = candidate(str(tmp_path / "unopened-pipe"), "unlabelled")
    result = resolve_read_set(ReadSetRequest((), explicit=ReadChoice(stream)))
    assert result.status == "single_end"
    assert result.selected.r1 == stream
    assert not Path(stream.path).exists()


def test_orphan_arrival_and_drive_restore_do_not_change_saved_choice():
    r1 = candidate("s_R1.fq")
    r2 = candidate("s_R2.fq", "r2")
    saved = ReadChoice(None, r2)
    assert resolve_read_set(ReadSetRequest((r2,), saved=saved)).status == "missing_mate"
    complete = resolve_read_set(ReadSetRequest((r1, r2), saved=saved))
    assert complete.status == "complete_pair"
    assert saved.r1 is None
    offline = replace(saved, r2=replace(r2, availability="missing"))
    assert (
        resolve_read_set(ReadSetRequest((r1,), saved=offline)).status == "unavailable"
    )
    assert (
        resolve_read_set(ReadSetRequest((r1,), saved=saved)).selected
        == complete.selected
    )
