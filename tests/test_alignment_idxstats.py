"""Regression tests for CLI-14: shared samtools idxstats helper and chunk cache."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from wgsextract_cli.commands.call import contig_calling
from wgsextract_cli.core import chunked_alignment, output_checks
from wgsextract_cli.core.alignment import idxstats


def _thread_option(cmd: list[str]) -> str | None:
    if "-@" not in cmd:
        return None
    return cmd[cmd.index("-@") + 1]


def test_idxstats_command_preserves_minimal_form_and_caps_threads(
    tmp_path: Path,
) -> None:
    bam = tmp_path / "sample.bam"

    minimal = idxstats.idxstats_command(bam)
    assert _thread_option(minimal) is None
    assert minimal[-1] == str(bam)
    assert len(minimal) == 3

    two_threads = idxstats.idxstats_command(bam, threads=2)
    assert _thread_option(two_threads) == "2"

    capped = idxstats.idxstats_command(bam, threads=16)
    assert _thread_option(capped) == str(idxstats.MAX_IDXSTATS_THREADS)

    uncapped = idxstats.idxstats_command(bam, threads=16, cap_threads=False)
    assert _thread_option(uncapped) == "16"

    floored = idxstats.idxstats_command(bam, threads=0)
    assert _thread_option(floored) == "1"


def test_parse_idxstats_text_rejects_malformed_rows() -> None:
    text = "chr1\t248956422\t100\t5\n\n*\t0\t0\t12\n"
    rows = idxstats.parse_idxstats_text(text)
    assert rows == [
        idxstats.IdxStatsRow("chr1", 248956422, 100, 5),
        idxstats.IdxStatsRow("*", 0, 0, 12),
    ]
    assert rows[0].total == 105
    assert rows[1].total == 12

    # Short (< 4 columns) non-empty rows must raise ValueError, never be skipped.
    with pytest.raises(ValueError, match="Malformed samtools idxstats row"):
        idxstats.parse_idxstats_text("chr1\t248956422\t100\n")
    with pytest.raises(ValueError, match="Malformed samtools idxstats row"):
        idxstats.parse_idxstats_text("chr1\t248956422\t100\n", strict=True)

    # Extra columns raise under strict=True and parse first 4 under strict=False.
    extra = "chr1\t248956422\t100\t5\textra\n"
    assert idxstats.parse_idxstats_text(extra) == [
        idxstats.IdxStatsRow("chr1", 248956422, 100, 5)
    ]
    with pytest.raises(ValueError, match="Malformed samtools idxstats row"):
        idxstats.parse_idxstats_text(extra, strict=True)

    # Non-integer counts raise ValueError in both modes.
    with pytest.raises(ValueError):
        idxstats.parse_idxstats_text("chr1\tbad\t1\t0\n")
    with pytest.raises(ValueError):
        idxstats.parse_idxstats_text("chr1\t1000\tnotanint\t0\n", strict=True)


def test_try_idxstats_returns_none_on_errors_or_malformed_rows(tmp_path: Path) -> None:
    bam = tmp_path / "sample.bam"

    def nonzero(_cmd: list[str], **_kw: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=1, stdout="")

    def missing(_cmd: list[str], **_kw: Any) -> SimpleNamespace:
        raise FileNotFoundError("samtools")

    def short_row(_cmd: list[str], **_kw: Any) -> SimpleNamespace:
        return SimpleNamespace(
            returncode=0,
            stdout="chr1\t1000\t7\nchr2\t1000\t0\t0\n",
        )

    def non_integer(_cmd: list[str], **_kw: Any) -> SimpleNamespace:
        return SimpleNamespace(
            returncode=0,
            stdout="chr1\t1000\tNaN\t2\nchr2\t1000\t5\t0\n",
        )

    def ok(_cmd: list[str], **_kw: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="chr1\t1000\t7\t2\n*\t0\t0\t3\n")

    assert idxstats.try_idxstats(bam, runner=nonzero) is None
    assert idxstats.try_idxstats(bam, runner=missing) is None
    assert idxstats.try_idxstats(bam, runner=short_row) is None
    assert idxstats.try_idxstats(bam, runner=non_integer) is None
    assert idxstats.try_idxstats(bam, runner=ok) == [
        idxstats.IdxStatsRow("chr1", 1000, 7, 2),
        idxstats.IdxStatsRow("*", 0, 0, 3),
    ]


@pytest.mark.parametrize(
    "bad_stdout",
    [
        "chr1\t1000\t42\nchr2\t1000\t0\t0\n",
        "chr1\t1000\tnotanint\t0\nchr2\t1000\t0\t0\n",
    ],
)
def test_contig_calling_falls_back_to_all_contigs_on_malformed_idxstats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_stdout: str
) -> None:
    bam = tmp_path / "sample.bam"

    def fake_run_command(_cmd: list[str], **_kw: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout=bad_stdout)

    monkeypatch.setattr(idxstats, "run_command", fake_run_command)
    names = ["chr1", "chr2", "chr3"]
    assert contig_calling._bam_contigs(str(bam), names) == set(names)


def test_bam_has_reads_uses_cram_container_shortcut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cram = tmp_path / "reads.cram"
    cram.write_bytes(b"CRAM")
    (tmp_path / "reads.cram.crai").write_bytes(b"")

    def forbid_idxstats(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("samtools idxstats must not run when CRAM headers work")

    monkeypatch.setattr(output_checks, "try_idxstats", forbid_idxstats)
    monkeypatch.setattr(
        output_checks, "cram_container_totals", lambda _p: {0: (4, 400)}
    )
    assert output_checks.bam_has_reads(cram) is True

    monkeypatch.setattr(output_checks, "cram_container_totals", lambda _p: {})
    assert output_checks.bam_has_reads(cram) is False


def test_chunked_alignment_caches_unplaced_idxstats_in_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cram = tmp_path / "input.cram"
    cram.write_bytes(b"CRAM")
    (tmp_path / "input.cram.crai").write_bytes(b"")
    output = tmp_path / "out.bam"

    realign = chunked_alignment.ChunkedAlignment(
        input=str(cram),
        output=str(output),
        reference=str(tmp_path / "ref.fa"),
        mapper=["minimap2", "-ax", "map-ont"],
        indexer=["minimap2", "-x", "map-ont"],
        reads=["samtools", "fastq", "-"],
        chunks=[],
        format="bam",
        threads="8",
        memory="1G",
        decode=[],
    )
    realign.workdir.mkdir(parents=True)

    idx_calls: list[tuple[str, str | int | None]] = []

    def fake_run_idxstats(
        path: Any, *, threads: str | int | None = None, **_kw: Any
    ) -> list[idxstats.IdxStatsRow]:
        idx_calls.append((str(path), threads))
        return [idxstats.IdxStatsRow("*", 0, 0, 6)]

    def fake_view(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        assert "view" in cmd and "-c" in cmd
        return SimpleNamespace(returncode=0, stdout="6\n")

    monkeypatch.setattr(chunked_alignment, "run_idxstats", fake_run_idxstats)
    monkeypatch.setattr(chunked_alignment, "run_command", fake_view)

    staged = tmp_path / "staged.unplaced.cram"
    staged.write_bytes(b"CRAM")
    state: dict[str, Any] = {"chunks": {}, "merged": [], "assembled": 0, "bytes": 0}

    realign._check_unplaced(staged, state)
    assert idx_calls == [(str(cram), "8")]
    assert state["unplaced_expected"] == 6

    # Second check (e.g. unplaced chunk or resume) reuses cached count with 0 idxstats calls.
    realign._check_unplaced(staged, state)
    assert idx_calls == [(str(cram), "8")]
