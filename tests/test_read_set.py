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


def read_file_extension(path: str) -> str:
    # Longest recognised compound suffix wins; sample/mate dots are not suffixes.
    suffixes = (
        ".subreads.bam",
        ".fastq.bgzf",
        ".fastq.bz2",
        ".fastq.ora",
        ".fq.bgzf",
        ".fq.bz2",
        ".fastq.bgz",
        ".fastq.gz",
        ".ccs.bam",
        ".fq.bgz",
        ".fq.gz",
        ".fastq",
        ".cram",
        ".bam",
        ".sam",
        ".fq",
    )
    return next((suffix for suffix in suffixes if path.lower().endswith(suffix)), "")


def candidate(path: str, role: str = "r1", key: str = "s") -> ReadCandidate:
    return ReadCandidate(
        path=path,
        role=role,
        family=key,
        folder=str(Path(path).parent),
        extension=read_file_extension(path),
    )


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_read_set_contract(case):
    files = tuple(
        ReadCandidate(
            **{
                "folder": str(PurePosixPath(file["path"]).parent),
                "extension": read_file_extension(file["path"]),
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
    assert result.warnings == tuple(expected["warnings"])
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


def test_removed_r1_replacement_is_stable_after_save():
    removed = candidate("s_R1.fq")
    replacement = candidate("s_R1.fq.gz")
    r2 = candidate("s_R2.fq", "r2")
    request = ReadSetRequest(
        (removed, replacement, r2),
        saved=ReadChoice(removed, r2),
        excluded=frozenset({removed.path}),
    )
    result = resolve_read_set(request)
    assert result.status == "complete_pair"
    assert result.selected == ReadChoice(replacement, r2)
    reloaded = resolve_read_set(replace(request, saved=result.selected))
    assert reloaded == result


@pytest.mark.parametrize(
    ("path", "extension"),
    [
        ("sample.R1.fq", ".fq"),
        ("sample.R2.fq.gz", ".fq.gz"),
        ("sample.001.fastq", ".fastq"),
        ("sample.001.FASTQ.GZ", ".fastq.gz"),
        ("sample.fastq.bgz", ".fastq.bgz"),
        ("sample.fq.bgz", ".fq.bgz"),
        ("sample.ccs.bam", ".ccs.bam"),
        ("sample.subreads.bam", ".subreads.bam"),
        ("sample.bam", ".bam"),
        ("sample.cram", ".cram"),
        ("sample.sam", ".sam"),
        ("unopened.pipe", ""),
    ],
)
def test_read_file_extension(path, extension):
    assert read_file_extension(path) == extension
