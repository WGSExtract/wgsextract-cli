"""Regression tests for the bwa-mem3 qualification driver."""

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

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


INDEX = [f"index.{part}" for part in "amb ann bwt bwt.2bit.64 pac sa".split()]


@pytest.mark.parametrize("regions", [[], ["chrX:2-7"]])
def test_truth_assessment_uses_only_called_intervals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, regions: list[str]
) -> None:
    from scripts import bwa_mem3_qualification as driver

    chroms = [*(f"chr{i}" for i in range(1, 23)), "chrX", "chrY"]
    (tmp_path / "ref.fai").write_text(
        "".join(f"{chrom}\t9\n" for chrom in chroms), encoding="ascii"
    )
    bed = tmp_path / "truth.bed"
    bed.write_text("chr1\t0\t9\nchrX\t0\t9\nchrY\t0\t9\n", encoding="ascii")
    plan = {
        "fasta": str(tmp_path / "ref"),
        "regions": regions,
        "truth_bed": str(bed),
        "truth_vcf": "truth.vcf.gz",
        "truth_index": "truth.vcf.gz.tbi",
        "modes": [],
    }
    (tmp_path / "compare").mkdir()
    (tmp_path / "compare/result.json").write_text("[]", encoding="ascii")
    monkeypatch.setattr(driver, "normalized", lambda *_: 0)
    driver.calls(plan, tmp_path, tmp_path)
    assessed = (tmp_path / "assessed.bed").read_text(encoding="ascii")
    assert assessed == ("chrX\t1\t7\n" if regions else "chr1\t0\t9\n")
    chunks = driver.call_chunks(plan)
    assert chunks == (regions or [f"chr{i}:1-9" for i in range(1, 23)])


def digest_of(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def replace_input(root: Path, name: str, text: str) -> None:
    """Write an input and pin its new contents."""
    (root / name).write_text(text, encoding="utf-8")
    pins = root / "pins"
    old = pins.read_text(encoding="utf-8") if pins.is_file() else ""
    kept = [line for line in old.splitlines() if line.split()[1] != name]
    lines = [*kept, f"{digest_of(text)}  {name}"]
    pins.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture
def full_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A full run's command, up to its slices, over pinned inputs; maps nothing."""
    from scripts import bwa_mem3_qualification as driver

    monkeypatch.setattr(driver.LongRun, "_alert", lambda *_: None)
    monkeypatch.setattr(driver.LongRun, "stage", lambda *_: None)
    for name in (
        *INDEX,
        "r1",
        "r2",
        "fasta",
        "fasta.fai",
        "truth-vcf",
        "truth-vcf.tbi",
        "truth-bed",
    ):
        replace_input(tmp_path, name, name)
    tool = tmp_path / "mapper"
    tool.write_text("", encoding="utf-8")
    command = ["full", "--output", str(tmp_path / "full"), "--notify", "test"]
    for name in ("bwa", "bwa-mem3"):
        command += [f"--{name}", str(tool)]
    for name in ("index", "r1", "r2", "pins", "fasta", "truth-vcf", "truth-bed"):
        command += [f"--{name}", str(tmp_path / name)]
    return [*command, "--pairs", "9"]


def passed_slice(root: Path, *, reads: str = "", **changes: Any) -> list[str]:
    """The arguments that name a passing slice of ``full_run``'s modes."""
    from scripts import bwa_mem3_qualification as driver

    (root / "slice").mkdir(parents=True)
    (root / "slice/PASS").touch()
    tool = {"sha256": driver.sha256(root.parent / "mapper")}
    reads = reads or root.name
    inputs = {name: digest_of(name) for name in (*INDEX, "fasta", "fasta.fai")}
    inputs["truth_vcf"] = digest_of("truth-vcf")
    inputs["truth_vcf.index"] = digest_of("truth-vcf.tbi")
    inputs |= {name: digest_of(reads + name) for name in ("r1", "r2")}
    plan = {
        "index": str(root.parent / "index"),
        "threads": 16,
        "batch_bases": 100_000_000,
        "r1": f"{reads}_R1.fastq.gz",
        "r2": f"{reads}_R2.fastq.gz",
        "truth_vcf": None,
        "regions": [],
        "modes": ["mem3", "mem3-as-mem2", "mem3-as-bwa", "bwa"],
        "tools": {"bwa": tool, "bwa-mem3": tool},
        **changes,
        "inputs": inputs | changes.get("inputs", {}),
    }
    (root / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    return ["--slice-from", str(root)]


CALLING = {"truth_vcf": "truth", "regions": ["chr20:1-9"]}


def refusal(command: list[str], capsys: pytest.CaptureFixture[str]) -> str:
    from scripts import bwa_mem3_qualification as driver

    with pytest.raises(SystemExit) as refused:
        driver.main(command)
    assert refused.value.code == 1
    return capsys.readouterr().err


def test_full_run_needs_a_slice_of_every_mode(
    tmp_path: Path, full_run: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts import bwa_mem3_qualification as driver

    command = full_run + passed_slice(tmp_path / "sizing", modes=["mem3", "bwa"])
    assert "did not test mem3-as-mem2" in refusal(command, capsys)
    (tmp_path / "sizing/slice/PASS").unlink()
    with pytest.raises(SystemExit) as refused:
        driver.main(command)
    assert refused.value.code == 65


def test_3052_full_run_needs_a_sizing_and_a_calling_slice(
    tmp_path: Path, full_run: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts import bwa_mem3_qualification as driver

    sizing = passed_slice(tmp_path / "sizing")
    calling = passed_slice(tmp_path / "calling", **CALLING)
    region = passed_slice(tmp_path / "region", regions=["chr20:1-9"])
    whole = passed_slice(tmp_path / "whole", truth_vcf="truth")

    no_sizing = "No slice of whole-genome read pairs"
    no_calling = "No slice of one region with variant calling"
    assert no_sizing in refusal(full_run + calling, capsys)
    assert no_sizing in refusal(full_run + calling + calling, capsys)
    assert no_sizing in refusal(full_run + calling + region, capsys)
    assert no_calling in refusal(full_run + sizing, capsys)
    assert no_calling in refusal(full_run + sizing + region + whole, capsys)
    assert driver.main(full_run + sizing + calling) == 0


def test_3052_one_regions_reads_are_not_a_sizing_slice(
    tmp_path: Path, full_run: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    command = full_run + passed_slice(tmp_path / "sizing", reads="chr20")
    command += passed_slice(tmp_path / "calling", reads="chr20", **CALLING)
    assert "map the same reads" in refusal(command, capsys)


def test_3052_a_missing_mapper_is_reported_to_the_notified_agent(
    tmp_path: Path,
    full_run: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from scripts import bwa_mem3_qualification as driver

    alerts: list[tuple[str, int]] = []
    monkeypatch.setattr(
        driver.LongRun, "_alert", lambda _, *alert: alerts.append(alert)
    )
    (tmp_path / "mapper").unlink()
    assert "mapper" in refusal(full_run, capsys)
    assert alerts == [("FAIL", 1)]
    assert "mapper" in (tmp_path / "full/driver.log").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("modes", "alone"),
    [
        (["mem3", "mem3-as-mem2"], "mem3, mem3-as-mem2"),
        # The other two are compared with each other only.
        (["mem3-as-mem2", "mem3-as-bwa", "mem3"], "mem3-as-mem2"),
        (["mem3", "bwa"], None),
        ([], None),
    ],
)
def test_3052_every_selected_mode_is_compared(
    full_run: list[str],
    capsys: pytest.CaptureFixture[str],
    modes: list[str],
    alone: str | None,
) -> None:
    from scripts import bwa_mem3_qualification as driver

    command = ["slice", *full_run[1:]]
    for mode in modes:
        command += ["--mode", mode]
    if alone is None:
        assert driver.main(command) == 0
    else:
        error = refusal(command, capsys)
        assert f"Nothing to compare with {alone}:" in error


@pytest.mark.parametrize(
    "name", ["index.pac", "r2", "fasta", "truth-bed", "fasta.fai", "truth-vcf.tbi"]
)
def test_3052_results_are_not_reused_for_replaced_inputs(
    tmp_path: Path, full_run: list[str], capsys: pytest.CaptureFixture[str], name: str
) -> None:
    from scripts import bwa_mem3_qualification as driver

    command = ["slice", *full_run[1:]]
    assert driver.main(command) == 0
    assert driver.main(command) == 0
    (tmp_path / name).write_text("changed", encoding="utf-8")
    with pytest.raises(SystemExit) as refused:
        driver.main(command)
    assert refused.value.code == 65
    replace_input(tmp_path, name, "replaced")
    assert "different plan" in refusal(command, capsys)


def test_qualification_pins_csi_in_preference_to_tbi(
    tmp_path: Path, full_run: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "truth-vcf.csi").write_bytes(b"csi")
    assert "truth-vcf.csi" in refusal(["slice", *full_run[1:]], capsys)


@pytest.mark.parametrize(
    ("slice_name", "name"),
    [
        ("sizing", "index.pac"),
        ("calling", "fasta"),
        ("calling", "fasta.fai"),
        ("calling", "truth_vcf.index"),
    ],
)
def test_3052_slices_must_have_read_the_same_reference_files(
    tmp_path: Path,
    full_run: list[str],
    capsys: pytest.CaptureFixture[str],
    slice_name: str,
    name: str,
) -> None:
    changed = {slice_name: {"inputs": {name: digest_of("replaced")}}}
    command = full_run + passed_slice(tmp_path / "sizing", **changed.get("sizing", {}))
    command += passed_slice(
        tmp_path / "calling", **CALLING, **changed.get("calling", {})
    )
    assert f"{slice_name} has a different {name}" in refusal(command, capsys)


def test_supplementary_tag_only_change_is_not_a_core_change() -> None:
    from scripts.bwa_mem3_qualification import compare_streams

    left = [sam("a", 65, 5), sam("a", 2113, 70)]
    right = [sam("a", 65, 5), sam("a", 2113, 70, "NM:i:0")]
    found = compare_streams(iter(left), iter(right))
    assert found.core == 0
    assert found.counts["supplementary or secondary records"] == 2


def test_comparison_cache_distinguishes_ignored_tags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    from scripts import bwa_mem3_qualification as qualification

    modes = ["mem3-as-mem2", "mem3", "mem2"]
    for mode in modes:
        folder = tmp_path / f"map-{mode}"
        folder.mkdir()
        (folder / "result.json").write_text(
            json.dumps(
                {
                    "records_sha256": "mem2" if mode == "mem2" else "mem3",
                    "header_sha256": "same",
                }
            )
        )

    class View:
        def __init__(self, argv, **kwargs):
            tags = (
                ["MQ:i:40"]
                if argv[-1].endswith("map-mem2/records.bam") and "-xMQ" not in argv
                else []
            )
            self.stdout = io.BytesIO(sam("a", 65, 5, *tags))

        def wait(self):
            return 0

    monkeypatch.setattr(qualification.subprocess, "Popen", View)
    out = tmp_path / "comparison"
    out.mkdir()
    qualification.compare({"modes": modes}, tmp_path, out)
    rows = json.loads((out / "result.json").read_text())
    assert rows[0]["differing_pairs"] == 1
    assert rows[1]["differing_pairs"] == 0
    assert rows[1]["ignored_tags"] == ["HN", "MQ"]


@pytest.mark.parametrize("option", ["--truth-bed", "--fasta"])
def test_partial_calling_options(full_run, monkeypatch, option):
    from scripts import bwa_mem3_qualification as driver

    command = full_run.copy()
    command[0] = "slice"
    for flag in ("--fasta", "--truth-bed", "--truth-vcf"):
        if flag != option:
            index = command.index(flag)
            del command[index : index + 2]
    with pytest.raises(SystemExit) as error:
        driver.main(command)
    assert error.value.code == 1


@pytest.mark.parametrize("flag", ["--pairs", "--full-pairs"])
@pytest.mark.parametrize("value", ["0", "-1"])
def test_positive_pair_counts(full_run, monkeypatch, flag, value):
    from scripts import bwa_mem3_qualification as driver

    monkeypatch.setattr(driver, "qualify", lambda args: None)
    with pytest.raises(SystemExit) as error:
        driver.main([*full_run, flag, value])
    assert error.value.code == 2
