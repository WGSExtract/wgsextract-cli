"""Contract cases shared with the future native read-set resolver."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from wgsextract_cli.core.read_set import (
    ReadCandidate,
    ReadChoice,
    ReadSetRequest,
    resolve_read_set,
)

FIXTURES = Path(__file__).parent / "fixtures/read_set/resolution.json"
CASES = json.loads(FIXTURES.read_text())


def candidate(
    path: str, role: str = "r1", key: str = "s", origin: str = "lab"
) -> ReadCandidate:
    return ReadCandidate(
        path=path,
        role=role,
        family=key,
        folder=str(Path(path).parent),
        extension="".join(Path(path).suffixes),
        origin=origin,
    )


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_read_set_contract(case):
    files = tuple(candidate(*f) for f in case["files"])
    by_path = {f.path: f for f in files}

    def choice(key):
        if key not in case:
            return None
        a, b = case[key]
        return ReadChoice(
            by_path.get(a),
            by_path.get(b),
            "explicit_run" if key == "explicit" else "saved_legacy",
        )

    result = resolve_read_set(
        ReadSetRequest(files, saved=choice("saved"), explicit=choice("explicit"))
    )
    assert result.status == case["status"]
    if "selected" in case:
        assert result.selected is not None
        assert [
            result.selected.r1.path if result.selected.r1 else None,
            result.selected.r2.path if result.selected.r2 else None,
        ] == case["selected"]
    assert len(result.suggestions) == case.get("suggestions", 0)


@pytest.mark.parametrize("source", ["saved", "explicit"])
@pytest.mark.parametrize("role", ["r1", "r2"])
def test_duplicate_mates_never_become_single_end(source, role):
    anchor = candidate("s.fq", role)
    other = "r2" if role == "r1" else "r1"
    files = (anchor, candidate("a.fastq", other), candidate("b.fastq", other))
    choice = ReadChoice(
        anchor if role == "r1" else None, anchor if role == "r2" else None
    )
    result = resolve_read_set(ReadSetRequest(files, **{source: choice}))
    assert result.status == "ambiguous"
    assert result.selected is None


def test_aliases_pair_before_identity_merge_and_preserve_spelling():
    r1 = candidate("sub/s_R1.fq")
    r2 = replace(candidate("sub/s_R2.fq", "r2"), identity="file2")
    alias = replace(candidate("s_R2.fq", "r2"), identity="file2")
    for files in [(alias, r1, r2), (r2, alias, r1)]:
        result = resolve_read_set(ReadSetRequest(files))
        assert result.status == "complete_pair"
        assert result.selected.r1.path == "sub/s_R1.fq"
        assert result.selected.r2.path == "sub/s_R2.fq"


@pytest.mark.parametrize("availability", ["missing", "online_only", "unknown"])
def test_unavailable_saved_choice_is_not_replaced(availability):
    r1 = replace(candidate("old_R1.fq"), availability=availability)
    r2 = candidate("old_R2.fq", "r2")
    saved = ReadChoice(r1, r2)
    result = resolve_read_set(
        ReadSetRequest((candidate("new.fq", "unlabelled"),), saved=saved)
    )
    assert result.status == "unavailable"
    assert result.selected == saved


def test_same_file_invalid_only_selected_pair():
    a = replace(candidate("a.fq"), identity="same-inode")
    b = replace(candidate("b.fq", "r2"), identity="same-inode")
    result = resolve_read_set(ReadSetRequest((), explicit=ReadChoice(a, b)))
    assert result.status == "invalid"
    assert result.reason == "same_file"


def test_excluded_r1_does_not_complete_saved_r2_or_mix_lanes():
    r2 = candidate("L1_R2.fq", "r2", "L1")
    files = (candidate("L1_R1.fq", key="L1"), candidate("L2_R1.fq", key="L2"))
    result = resolve_read_set(
        ReadSetRequest(
            files, saved=ReadChoice(None, r2), excluded=frozenset({"L1_R1.fq"})
        )
    )
    assert result.status == "missing_mate"
    assert result.selected.r1 is None
    assert result.selected.r2 == r2


def test_explicit_single_stream_is_not_opened(tmp_path):
    stream = candidate(str(tmp_path / "unopened-pipe"), "unlabelled")
    result = resolve_read_set(ReadSetRequest((), explicit=ReadChoice(stream)))
    assert result.status == "single_end"
    assert result.selected.r1 == stream
    assert not Path(stream.path).exists()


def test_r2_named_file_explicitly_used_as_single_end():
    r2 = candidate("s_R2.fq", "r2")
    result = resolve_read_set(ReadSetRequest((r2,), explicit=ReadChoice(r2)))
    assert result.status == "single_end"
    assert result.selected.r1 == r2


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
