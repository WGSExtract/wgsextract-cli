"""fastq merge and reads split on vendor-style FASTQ sets: per-lane pairs (as
Nucleus Genomics delivers), several runs, and interleaved or mixed files."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_tools
from wgsextract_cli import api
from wgsextract_cli.api import FastqMergeParams, ReadsSplitParams

pytestmark = needs_tools("bgzip")

SEQ, QUAL = "ACGTACGTAC", "IIIIIIIIII"


def _read(flowcell: str, lane: int, n: int, mate: int) -> str:
    return (
        f"@A00123:8:{flowcell}:{lane}:1101:{1000 + n}:2000 {mate}:N:0:ACGT\n"
        f"{SEQ}\n+\n{QUAL}\n"
    )


def _fastq(path: Path, reads: list[str]) -> Path:
    path.write_bytes(gzip.compress("".join(reads).encode()))
    return path


def _lane_pair(folder: Path, flowcell: str, lane: int, reads: int, sample="s_S16"):
    for mate in (1, 2):
        _fastq(
            folder / f"{sample}_L{lane:03d}_R{mate}_001.fastq.gz",
            [_read(flowcell, lane, n, mate) for n in range(reads)],
        )


def _names(path: Path) -> list[str]:
    lines = gzip.decompress(path.read_bytes()).decode().splitlines()
    return [line.split()[0] + " " + line.split()[1][0] for line in lines[::4]]


def test_merge_lanes_joins_a_nucleus_style_set_from_one_file(tmp_path):
    for lane in (1, 2):
        _lane_pair(tmp_path, "HABCDEFXX", lane, 3)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    result = api.fastq.merge(
        FastqMergeParams(
            input=tmp_path / "s_S16_L002_R2_001.fastq.gz",
            merge_lanes=True,
            outdir=tmp_path / "o",
        )
    )
    r1, r2 = tmp_path / "o" / "s_S16_R1.fastq.gz", tmp_path / "o" / "s_S16_R2.fastq.gz"
    assert [(o.role, o.metrics["reads"]) for o in result.outputs] == [
        ("fastq_r1", 6),
        ("fastq_r2", 6),
    ]
    # Lane 1 before lane 2 in both, so the mates stay in step.
    assert [n.split(":")[3] for n in _names(r1)] == ["1"] * 3 + ["2"] * 3
    assert [n[:-2] for n in _names(r1)] == [n[:-2] for n in _names(r2)]
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before


def test_merge_keeps_runs_apart_unless_told(tmp_path):
    _lane_pair(tmp_path, "HAAAAAAXX", 1, 2)
    _lane_pair(tmp_path, "HBBBBBBXX", 1, 3)  # same lane token, another run
    first = tmp_path / "s_S16_L001_R1_001.fastq.gz"
    # Both runs' files have the same names here, so give the second its own chunk.
    for mate in (1, 2):
        (tmp_path / f"s_S16_L001_R{mate}_001.fastq.gz").rename(
            tmp_path / f"s_S16_L001_R{mate}_002.fastq.gz"
        )
    _lane_pair(tmp_path, "HAAAAAAXX", 1, 2)
    _lane_pair(tmp_path, "HAAAAAAXX", 2, 1)
    kept = api.fastq.merge(
        FastqMergeParams(input=first, merge_lanes=True, outdir=tmp_path / "a")
    )
    assert sorted(Path(o.path).name for o in kept.outputs) == [
        "s_S16_HAAAAAAXX_R1.fastq.gz",
        "s_S16_HAAAAAAXX_R2.fastq.gz",
        "s_S16_HBBBBBBXX_R1.fastq.gz",
        "s_S16_HBBBBBBXX_R2.fastq.gz",
    ]
    joined = api.fastq.merge(
        FastqMergeParams(input=first, merge_runs=True, outdir=tmp_path / "b")
    )
    # Lanes kept apart: lane 1 joins both runs, lane 2 is run A's alone.
    assert {Path(o.path).name: o.metrics["reads"] for o in joined.outputs} == {
        "s_S16_L001_R1.fastq.gz": 5,
        "s_S16_L001_R2.fastq.gz": 5,
        "s_S16_L002_R1.fastq.gz": 1,
        "s_S16_L002_R2.fastq.gz": 1,
    }


def test_merge_interleave_alternates_mates(tmp_path):
    _lane_pair(tmp_path, "HABCDEFXX", 1, 2)
    result = api.fastq.merge(
        FastqMergeParams(
            input=tmp_path / "s_S16_L001_R1_001.fastq.gz",
            interleave=True,
            outdir=tmp_path / "o",
        )
    )
    out = Path(result.outputs[0].path)
    assert out.name == "s_S16_interleaved.fastq.gz"
    assert [n[-1] for n in _names(out)] == ["1", "2", "1", "2"]


def test_merge_refuses_read_files_that_do_not_pair_up(tmp_path):
    _lane_pair(tmp_path, "HABCDEFXX", 1, 2)
    _fastq(
        tmp_path / "s_S16_L002_R1_001.fastq.gz",
        [_read("HABCDEFXX", 2, 0, 1)],
    )  # its R2 is missing
    result = api.fastq.merge(
        FastqMergeParams(
            input=tmp_path / "s_S16_L001_R1_001.fastq.gz",
            merge_lanes=True,
            outdir=tmp_path / "o",
        ),
        check=False,
    )
    assert result.error is not None and "don't match up" in result.error.message
    assert not (tmp_path / "o").exists() or not list((tmp_path / "o").glob("*.gz"))


def test_split_disentangles_runs_and_mates_of_a_mixed_file(tmp_path):
    # A vendor's single file: two runs (say WGS and an exome), pairs interleaved.
    reads = []
    for flowcell, count in (("HWGSWGSXX", 3), ("HWESWESXX", 2)):
        for n in range(count):
            reads += [_read(flowcell, 1, n, 1), _read(flowcell, 1, n, 2)]
    mixed = _fastq(tmp_path / "dante_interleaved.fastq.gz", reads)
    result = api.reads.split(
        ReadsSplitParams(
            input=mixed, split_runs=True, split_pairs=True, outdir=tmp_path / "o"
        )
    )
    parts = {Path(o.path).name: o.metrics["reads"] for o in result.outputs}
    assert parts == {
        "dante_HWESWESXX_R1.fastq.gz": 2,
        "dante_HWESWESXX_R2.fastq.gz": 2,
        "dante_HWGSWGSXX_R1.fastq.gz": 3,
        "dante_HWGSWGSXX_R2.fastq.gz": 3,
    }
    assert {n[-1] for n in _names(tmp_path / "o" / "dante_HWGSWGSXX_R2.fastq.gz")} == {
        "2"
    }


def test_split_with_nothing_to_split_is_refused(tmp_path):
    one_run = _fastq(
        tmp_path / "s_R1.fastq.gz", [_read("HABCDEFXX", 1, n, 1) for n in range(3)]
    )
    result = api.reads.split(
        ReadsSplitParams(input=one_run, split_runs=True, outdir=tmp_path / "o"),
        check=False,
    )
    assert result.error is not None and "Nothing to split" in result.error.message


def test_merge_and_split_need_something_to_do(tmp_path):
    with pytest.raises(Exception, match="Choose what to merge"):
        FastqMergeParams(input=tmp_path / "x.fastq.gz")
    with pytest.raises(Exception, match="Choose how to split"):
        ReadsSplitParams(input=tmp_path / "x.fastq.gz")


def test_merge_declares_every_sibling_it_will_read(tmp_path):
    # PR #1740 review: a server checks only declared paths; merge reads all.
    _lane_pair(tmp_path, "HABCDEFXX", 1, 1)
    params = FastqMergeParams(
        input=tmp_path / "s_S16_L001_R1_001.fastq.gz", merge_lanes=True
    )
    declared = {path.name for _, path in params.implied_paths()}
    assert declared == {"s_S16_L001_R1_001.fastq.gz", "s_S16_L001_R2_001.fastq.gz"}


def test_split_never_publishes_over_its_input(tmp_path):
    # PR #1740 review: an interleaved file named like its own R1 part.
    reads = [_read("HABCDEFXX", 1, n, mate) for n in range(2) for mate in (1, 2)]
    source = _fastq(tmp_path / "s_R1.fastq.gz", reads)
    before = source.read_bytes()
    result = api.reads.split(
        ReadsSplitParams(input=source, split_pairs=True, outdir=tmp_path)
    )
    assert source.read_bytes() == before
    assert sorted(Path(o.path).name for o in result.outputs) == [
        "s_R1_split.fastq.gz",
        "s_R2.fastq.gz",
    ]


def test_merge_lanes_of_a_single_end_casava_sample(tmp_path):
    # PR #1740 review: Casava says 1:N: on single-end reads too.
    for lane in (1, 2):
        _fastq(
            tmp_path / f"s_L00{lane}.fastq.gz",
            [_read("HABCDEFXX", lane, n, 1) for n in range(2)],
        )
    result = api.fastq.merge(
        FastqMergeParams(
            input=tmp_path / "s_L001.fastq.gz", merge_lanes=True, outdir=tmp_path / "o"
        )
    )
    assert [(Path(o.path).name, o.metrics["reads"]) for o in result.outputs] == [
        ("s.fastq.gz", 4)
    ]


def test_merge_names_the_missing_mate(tmp_path):
    for lane in (1, 2):
        _fastq(
            tmp_path / f"s_L00{lane}_R1_001.fastq.gz", [_read("HABCDEFXX", lane, 0, 1)]
        )
    result = api.fastq.merge(
        FastqMergeParams(
            input=tmp_path / "s_L001_R1_001.fastq.gz",
            merge_lanes=True,
            outdir=tmp_path / "o",
        ),
        check=False,
    )
    assert result.error is not None and "no read 2 files" in result.error.message


def test_interleave_keeps_records_apart_when_a_file_lacks_its_last_newline(tmp_path):
    # PR #1740 review: the last quality line ran into the next mate's header.
    _lane_pair(tmp_path, "HABCDEFXX", 1, 2)
    r1 = tmp_path / "s_S16_L001_R1_001.fastq.gz"
    r1.write_bytes(gzip.compress(gzip.decompress(r1.read_bytes()).rstrip(b"\n")))
    result = api.fastq.merge(
        FastqMergeParams(input=r1, interleave=True, outdir=tmp_path / "o")
    )
    lines = gzip.decompress(Path(result.outputs[0].path).read_bytes()).splitlines()
    assert len(lines) == 16 and all(line.startswith(b"@") for line in lines[::4])
    assert result.outputs[0].metrics["reads"] == 4
