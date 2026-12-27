"""Regression tests for the bwa-mem3 qualification driver."""

import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="LongRun uses POSIX locking"
)


def sam(name: str, flag: int, position: int, *tags: str, mapq: int = 60) -> bytes:
    fields = [name, flag, "chr1", position, mapq, "4M", "=", 9, 0, "ACGT", "FFFF"]
    return ("\t".join(map(str, [*fields, *tags])) + "\n").encode()


def test_differences_are_classed_and_extra_supplementary_keeps_reads_in_step() -> None:
    from scripts.bwa_mem3_qualification import compare_streams

    left = [
        sam("a", 65, 5),
        sam("a", 129, 9),
        sam("a", 2113, 70),
        sam("b", 65, 5, "NM:i:0"),
        sam("b", 129, 9),
        sam("c", 65, 5, mapq=30),
        sam("c", 129, 9),
    ]
    right = [
        sam("a", 65, 5),
        sam("a", 129, 9),
        sam("b", 65, 5, "NM:i:1"),
        sam("b", 129, 9),
        sam("c", 65, 6, mapq=0),
        sam("c", 129, 9),
    ]
    found = compare_streams(iter(left), iter(right))

    assert found.counts == {
        "supplementary or secondary records": 1,
        "primary records": 2,
        "tag NM": 1,
        "position": 1,
        "mapq": 1,
    }
    assert (found.pairs, found.core, found.confident_moves) == (3, 2, 1)


@pytest.mark.parametrize("right", [[], ["b", "a"]])
def test_missing_or_reordered_reads_are_an_error(right: list[str]) -> None:
    from scripts.bwa_mem3_qualification import compare_streams

    with pytest.raises(ValueError, match="different order"):
        compare_streams(
            iter([sam("a", 65, 5), sam("b", 65, 5)]),
            iter([sam(name, 65, 5) for name in right]),
        )


def test_full_run_needs_a_slice_of_every_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts import bwa_mem3_qualification as driver

    monkeypatch.setattr(driver.LongRun, "_alert", lambda *_: None)
    tool = tmp_path / "mapper"
    tool.write_text("", encoding="utf-8")
    sizing = tmp_path / "sizing"
    (sizing / "slice").mkdir(parents=True)
    command = ["full", "--output", str(tmp_path / "full"), "--notify", "test"]
    for name in ("bwa", "bwa-mem3"):
        command += [f"--{name}", str(tool)]
    for name in ("index", "r1", "r2", "pins", "fasta", "truth-vcf", "truth-bed"):
        command += [f"--{name}", str(tmp_path / name)]
    command += ["--pairs", "9", "--slice-from", str(sizing)]

    with pytest.raises(SystemExit) as refused:
        driver.main(command)
    assert refused.value.code == 65

    (sizing / "slice/PASS").touch()
    plan = {
        "index": str(tmp_path / "index"),
        "threads": 16,
        "batch_bases": 100_000_000,
        "truth_vcf": "truth",
        "modes": ["mem3", "bwa"],
        "tools": {
            name: {"sha256": driver.sha256(tool)} for name in ("bwa", "bwa-mem3")
        },
    }
    (sizing / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    with pytest.raises(SystemExit) as refused:
        driver.main(command)
    assert refused.value.code == 1
    assert "did not test mem3-as-mem2" in capsys.readouterr().err
