"""Regression for unequal mates silently losing reads during alignment."""

import builtins
import gzip
import os
import random
import subprocess
import sys
import threading
import zlib
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_tools, write_fasta, write_read_pairs
from wgsextract_cli import api
from wgsextract_cli.commands.align import run_streamed_alignment
from wgsextract_cli.core.alignment.fastq import (
    check_primary_reads,
    validate_fastq,
)
from wgsextract_cli.core.atomic_output import atomic_output_mode
from wgsextract_cli.core.utils import WGSExtractError, run_command

pytestmark = needs_tools("bwa", "samtools")


@pytest.fixture
def reads(tmp_path):
    rng = random.Random(848)
    seq = "".join(rng.choice("ACGT") for _ in range(8000))
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": seq})
    r1, r2 = tmp_path / "reads_R1.fq", tmp_path / "reads_R2.fq"
    write_read_pairs(seq, r1, r2, [100, 500, 1000])
    return ref, r1, r2, seq


def _align(tmp_path, ref, r1, r2=None):
    return api.reads.align(
        api.ReadsAlignParams(
            r1=r1, r2=r2, ref=ref, outdir=tmp_path / "aligned",
            aligner="bwa", native_aligners="off", threads=1, memory="16M",
        )
    )  # fmt: skip


@pytest.mark.parametrize(
    "damage",
    [
        "short_r1",
        "short_r2",
        "short_r1_past_prefix",
        "short_r2_past_prefix",
        "names",
        "fastq",
        "gzip",
        "unequal_bgz",
    ],
)
def test_unequal_mates_and_truncated_reads_preserve_previous_alignment(
    tmp_path, reads, damage
):
    ref, r1, r2, seq = reads
    result = _align(tmp_path, ref, r1, r2)
    bam = tmp_path / "aligned/reads_aligned.bam"
    original = bam.read_bytes()
    index = bam.with_suffix(".bam.bai")
    original_index = index.read_bytes()
    if damage in {"short_r1_past_prefix", "short_r2_past_prefix"}:
        from wgsextract_cli.core.alignment.fastq import DEFAULT_VALIDATION_RECORDS

        # Both mates exceed the 4,096-record prefix so validation samples;
        # BWA's unequal-mate diagnostic must still fail before publication.
        count = DEFAULT_VALIDATION_RECORDS + 2
        write_read_pairs(seq, r1, r2, [100] * count)
        shorter = r1 if damage == "short_r1_past_prefix" else r2
        shorter.write_text(
            "\n".join(shorter.read_text(encoding="utf-8").splitlines()[:-4]) + "\n",
            encoding="utf-8",
        )
        message = (
            "1st file has fewer sequences"
            if damage == "short_r1_past_prefix"
            else "2nd file has fewer sequences"
        )
    elif damage.startswith("short") or damage == "unequal_bgz":
        mate = r1 if damage == "short_r1" else r2
        mate.write_text(
            "\n".join(mate.read_text(encoding="utf-8").splitlines()[:-4]) + "\n",
            encoding="utf-8",
        )
        if damage == "unequal_bgz":
            compressed = r1.with_suffix(".data")
            compressed.write_bytes(gzip.compress(r1.read_bytes()))
            r1 = compressed
            compressed = r2.with_suffix(".fastq.bgz")
            compressed.write_bytes(gzip.compress(r2.read_bytes()))
            r2 = compressed
        message = "read count mismatch"
    elif damage == "names":
        r2.write_text(
            r2.read_text(encoding="utf-8").replace("@p2", "@other"), encoding="utf-8"
        )
        message = "read name mismatch"
    elif damage == "fastq":
        r2.write_text(r2.read_text(encoding="utf-8")[:-20], encoding="utf-8")
        message = "truncated FASTQ"
    else:
        compressed = r2.with_suffix(".fq.gz")
        compressed.write_bytes(gzip.compress(r2.read_bytes())[:-6])
        r2 = compressed
        message = "complete FASTQ"
    with pytest.raises(api.CommandFailed, match=message):
        _align(tmp_path, ref, r1, r2)
    assert bam.read_bytes() == original
    assert index.read_bytes() == original_index
    assert result.metrics["input_reads"] == result.metrics["primary_records"] == 6


@pytest.mark.parametrize("paired", [True, False])
@pytest.mark.parametrize("wrapped", [False, True])
def test_matched_and_single_end_reads_have_exact_primary_accounting(
    tmp_path, reads, paired, wrapped
):
    ref, r1, r2, seq = reads
    # A chimeric read produces supplementary records; they are not extra reads.
    chimera = seq[2000:2400] + seq[6000:6400]
    with r1.open("a", encoding="utf-8") as out:
        out.write(f"@chimera/1\n{chimera}\n+\n{'I' * len(chimera)}\n")
    if paired:
        with r2.open("a", encoding="utf-8") as out:
            out.write(f"@chimera/2\n{seq[2500:2600]}\n+\n{'I' * 100}\n")
    if wrapped:
        for path in (r1, r2):
            lines = path.read_text(encoding="utf-8").splitlines()
            path.write_text(
                "\n".join(
                    "\n".join((line[:40], line[40:])) if index % 4 in (1, 3) else line
                    for index, line in enumerate(lines)
                )
                + "\n",
                encoding="utf-8",
            )
    result = _align(tmp_path, ref, r1, r2 if paired else None)
    bam = next(output.path for output in result.outputs if output.role == "alignment")
    primary = int(
        run_command(
            ["samtools", "view", "-c", "-F", "0x900", bam], capture_output=True
        ).stdout
    )
    supplementary = int(
        run_command(
            ["samtools", "view", "-c", "-f", "0x800", bam], capture_output=True
        ).stdout
    )
    assert primary == (8 if paired else 4)
    assert supplementary > 0
    assert result.metrics["input_reads"] == result.metrics["primary_records"] == primary


def test_primary_count_gate_ignores_secondary_records_and_preserves_output(
    tmp_path, reads
):
    """A successful process is not enough: validate its exact primary count."""
    ref, _, _, seq = reads
    sam = tmp_path / "mapper.sam"
    sam.write_text(
        "@HD\tVN:1.6\tSO:unsorted\n@SQ\tSN:chr1\tLN:8000\n"
        + "".join(
            f"p0\t{flag}\tchr1\t101\t60\t100M\t*\t0\t0\t{seq[100:200]}\t{'I' * 100}\n"
            for flag in (0, 256, 2048)
        ),
        encoding="utf-8",
    )
    bam = tmp_path / "mapped.bam"
    with atomic_output_mode(True):
        run_streamed_alignment(
            ["samtools", "view", "-h", str(sam)], str(bam),
            threads="1", memory="16M", fmt="BAM", ref=str(ref),
            duplicates=None, expected_reads=999, exact_reads=1,
        )  # fmt: skip
    previous = bam.read_bytes()
    assert (
        int(
            run_command(
                ["samtools", "view", "-c", str(bam)], capture_output=True
            ).stdout
        )
        == 3
    )
    with (
        atomic_output_mode(True),
        pytest.raises(WGSExtractError, match="2 input reads"),
    ):
        run_streamed_alignment(
            ["samtools", "view", "-h", str(sam)], str(bam),
            threads="1", memory="16M", fmt="BAM", ref=str(ref),
            duplicates=None, expected_reads=2, exact_reads=2,
        )  # fmt: skip
    assert bam.read_bytes() == previous


@pytest.mark.parametrize("tilde_mate", ["r1", "r2", "both"])
def test_home_directory_read_paths_survive_validation(
    tmp_path, reads, monkeypatch, tilde_mate
):
    ref, r1, r2, _ = reads
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    if tilde_mate in {"r1", "both"}:
        r1 = Path("~/reads_R1.fq")
    if tilde_mate in {"r2", "both"}:
        r2 = Path("~/reads_R2.fq")
    result = _align(tmp_path, ref, r1, r2)
    assert result.metrics["input_reads"] == result.metrics["primary_records"] == 6


def test_missing_reference_is_reported_before_malformed_fastq(tmp_path, reads):
    _, r1, r2, _ = reads
    r1.write_text("invalid FASTQ", encoding="utf-8")
    with pytest.raises(api.CommandFailed) as error:
        _align(tmp_path, tmp_path / "missing.fa", r1, r2)
    assert "FASTQ" not in str(error.value)
    assert not list((tmp_path / "aligned").glob("*aligned.bam"))


def test_cancelling_read_validation_preserves_previous_alignment(tmp_path, reads):
    ref, r1, r2, seq = reads
    _align(tmp_path, ref, r1, r2)
    bam = tmp_path / "aligned/reads_aligned.bam"
    previous = bam.read_bytes()
    write_read_pairs(seq, r1, r2, [100] * 4096)
    token = api.CancelToken()

    def cancel_in_validation(event):
        if event.stage == "reads_validation":
            token.cancel()

    result = api.reads.align(
        api.ReadsAlignParams(
            r1=r1, r2=r2, ref=ref, outdir=tmp_path / "aligned",
            aligner="bwa", native_aligners="off", threads=1, memory="16M",
        ),
        cancel=token, progress=cancel_in_validation, check=False,
    )  # fmt: skip
    assert result.status == "cancelled"
    assert result.exit_code == 130
    assert bam.read_bytes() == previous


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX read streams")
def test_named_fifo_reads_are_staged_without_losing_input(tmp_path, reads):
    ref, r1, r2, _ = reads
    fifo1, fifo2 = tmp_path / "pipe_R1.fq", tmp_path / "pipe_R2.fq"
    os.mkfifo(fifo1)
    os.mkfifo(fifo2)
    writer = subprocess.Popen(
        [
            sys.executable, "-c",
            "import sys; from pathlib import Path\n"
            "for source, target in zip(sys.argv[1:3], sys.argv[3:]):\n"
            " with open(target, 'wb') as out: out.write(Path(source).read_bytes())\n",
            str(r1), str(r2), str(fifo1), str(fifo2),
        ]
    )  # fmt: skip
    try:
        result = _align(tmp_path, ref, fifo1, fifo2)
        assert result.metrics["input_reads"] == result.metrics["primary_records"] == 6
        assert (tmp_path / "aligned/pipe_aligned.bam").is_file()
        assert not list((tmp_path / "aligned").glob(".wgse_reads_*"))
    finally:
        if writer.poll() is None:
            writer.terminate()
        writer.wait(timeout=10)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX standard input")
def test_piped_standard_input_is_validated_and_mapped_once(tmp_path, reads):
    ref, r1, _, _ = reads
    out = tmp_path / "piped"
    done = subprocess.run(
        [
            sys.executable, "-m", "wgsextract_cli.main", "reads", "align",
            "--r1", "/dev/stdin", "--platform", "illumina", "--ref", str(ref),
            "--aligner", "bwa", "--native-aligners", "off", "--threads", "1",
            "--memory", "16M", "--outdir", str(out),
        ],
        input=r1.read_bytes(), capture_output=True, timeout=60,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr.decode()
    count = run_command(
        ["samtools", "view", "-c", "-F", "0x900", str(out / "stdin_aligned.bam")],
        capture_output=True,
    )
    assert int(count.stdout) == 3
    assert not list(out.glob(".wgse_reads_*"))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX named pipes")
def test_cancellation_interrupts_waiting_for_a_fifo_producer(tmp_path, reads):
    ref, _, _, _ = reads
    fifo = tmp_path / "waiting.fq"
    os.mkfifo(fifo)
    token = api.CancelToken()
    timer = threading.Timer(0.1, token.cancel)

    def cancel_when_staging(event):
        if event.stage == "reads_staging":
            timer.start()

    try:
        result = api.reads.align(
            api.ReadsAlignParams(
                r1=fifo, ref=ref, outdir=tmp_path / "aligned", platform="illumina",
                aligner="bwa", native_aligners="off", threads=1, memory="16M",
            ),
            cancel=token, progress=cancel_when_staging, check=False,
        )  # fmt: skip
    finally:
        timer.cancel()
        if timer.ident is not None:
            timer.join(timeout=5)
    assert result.status == "cancelled"
    assert not list((tmp_path / "aligned").glob("*aligned.bam"))
    assert not list((tmp_path / "aligned").glob(".wgse_reads_*"))


def test_bounded_prefix_validation_extrapolates_and_respects_exhaustive_opt_in(
    tmp_path,
):
    seq = "ACGT" * 25
    qual = "I" * 100
    r1_lines = [f"@r{i}/1\n{seq}\n+\n{qual}\n" for i in range(200)]
    r2_lines = [
        f"@{'bad' if i == 150 else f'r{i}'}/2\n{seq}\n+\n{qual}\n" for i in range(200)
    ]
    r1 = tmp_path / "big_R1.fq.gz"
    r2 = tmp_path / "big_R2.fq.gz"
    r1.write_bytes(gzip.compress("".join(r1_lines).encode("ascii")))
    r2.write_bytes(gzip.compress("".join(r2_lines).encode("ascii")))

    bounded = validate_fastq(str(r1), str(r2), max_records=50)
    assert bounded.exact is False
    assert bounded.read_length == 100.0
    assert bounded.reads == pytest.approx(400, rel=0.1)

    with pytest.raises(WGSExtractError, match="read name mismatch at pair 151"):
        validate_fastq(str(r1), str(r2), exhaustive=True)

    # Exact fit at max_records reports exact=True; a mate extending past max_records fails.
    exact_r1 = tmp_path / "exact_R1.fq.gz"
    exact_r2 = tmp_path / "exact_R2.fq.gz"
    exact_r1.write_bytes(gzip.compress("".join(r1_lines[:50]).encode("ascii")))
    exact_r2.write_bytes(
        gzip.compress("".join(r1_lines[:50]).encode("ascii").replace(b"/1\n", b"/2\n"))
    )
    exact = validate_fastq(str(exact_r1), str(exact_r2), max_records=50)
    assert exact.exact is True and exact.reads == 100

    longer_r2 = tmp_path / "longer_R2.fq.gz"
    longer_r2.write_bytes(
        gzip.compress("".join(r1_lines[:51]).encode("ascii").replace(b"/1\n", b"/2\n"))
    )
    with pytest.raises(WGSExtractError, match="read count mismatch at pair 51"):
        validate_fastq(str(exact_r1), str(longer_r2), max_records=50)

    # Single read longer than max_bytes stops strictly within the byte cap.
    long_fq = tmp_path / "long.fq"
    long_fq.write_text(
        f"@long0\n{'A' * 50000}\n+\n{'I' * 50000}\n" * 3, encoding="utf-8"
    )
    capped = validate_fastq(str(long_fq), max_bytes=200)
    assert capped.exact is False
    assert capped.reads == 1
    assert capped.read_length is None


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("kind", ["long_record", "missing_plus"])
def test_validate_fastq_strictly_bounds_decoded_bytes(
    tmp_path, monkeypatch, compressed, kind
):
    cap = 200
    if kind == "long_record":
        payload = f"@long0\n{'A' * 50000}\n+\n{'I' * 50000}\n".encode("ascii")
    else:
        payload = b"@noplus\n" + b"ACGT\n" * 10000
    path = tmp_path / (f"{kind}.fq.gz" if compressed else f"{kind}.fq")
    path.write_bytes(gzip.compress(payload) if compressed else payload)

    bytes_read = 0
    if not compressed:
        real_open = builtins.open

        class _CountingStream:
            def __init__(self, inner):
                self._inner = inner

            def read(self, size=-1):
                nonlocal bytes_read
                data = self._inner.read(size)
                bytes_read += len(data)
                return data

            def __getattr__(self, name):
                return getattr(self._inner, name)

        def counting_open(file, mode="r", *args, **kwargs):
            handle = real_open(file, mode, *args, **kwargs)
            if str(file) == str(path) and "b" in mode:
                return _CountingStream(handle)
            return handle

        monkeypatch.setattr(builtins, "open", counting_open)
    else:
        real_decompressobj = zlib.decompressobj

        class _CountingDecompressor:
            def __init__(self, inner):
                self._inner = inner

            def decompress(self, data, max_length=0):
                nonlocal bytes_read
                out = self._inner.decompress(data, max_length)
                bytes_read += len(out)
                return out

            def copy(self):
                return _CountingDecompressor(self._inner.copy())

            def __getattr__(self, name):
                return getattr(self._inner, name)

        monkeypatch.setattr(
            zlib,
            "decompressobj",
            lambda *args, **kwargs: _CountingDecompressor(
                real_decompressobj(*args, **kwargs)
            ),
        )

    stats = validate_fastq(str(path), max_bytes=cap)
    assert stats.exact is False
    # Plain includes the 2-byte gzip-magic sniff; gzip includes at most 1 EOF-probe byte.
    assert bytes_read <= cap + 2

    # Non-FASTQ data with no newline still fails within the cap.
    garbage = tmp_path / (
        f"garbage_{kind}.fq.gz" if compressed else f"garbage_{kind}.fq"
    )
    raw_garbage = b"X" * 50000
    garbage.write_bytes(gzip.compress(raw_garbage) if compressed else raw_garbage)
    with pytest.raises(WGSExtractError, match="Invalid or truncated FASTQ"):
        validate_fastq(str(garbage), max_bytes=cap)


@pytest.mark.parametrize("compressed", [False, True])
def test_fastq_reader_has_more_data_and_exact_byte_boundary(tmp_path, compressed):
    # Exact EOF at max_bytes (with and without trailing newline) returns exact=True.
    record = b"@r1\nACGT\n+\nIIII\n"
    for suffix, content in [("nl", record * 4), ("nonl", (record * 4)[:-1])]:
        exact_path = tmp_path / f"exact_{suffix}.fq{'.gz' if compressed else ''}"
        exact_path.write_bytes(gzip.compress(content) if compressed else content)
        stats = validate_fastq(str(exact_path), max_bytes=len(content))
        assert stats.exact is True and stats.reads == 4

    # has_more_data() after a full chunk must not decode a huge following line.
    first_chunk = record * 4096  # exactly 64 KiB
    huge_next = b"@r4096\n" + b"A" * 200_000 + b"\n+\n" + b"I" * 200_000 + b"\n"
    probe_path = tmp_path / f"probe.fq{'.gz' if compressed else ''}"
    probe_path.write_bytes(
        gzip.compress(first_chunk + huge_next)
        if compressed
        else (first_chunk + huge_next)
    )
    from wgsextract_cli.core.alignment.fastq import _FastqReader

    with _FastqReader(str(probe_path)) as reader:
        for _ in range(4096):
            assert reader.next_record() is not None
        decoded_before = reader.decoded_total
        assert reader.has_more_data() is True
        assert reader.decoded_total == decoded_before


def test_validate_fastq_counts_gzip_zero_padding_in_estimate(tmp_path):
    seq = "ACGT" * 25
    qual = "I" * 100
    member_payload = "".join(f"@r{i}\n{seq}\n+\n{qual}\n" for i in range(5)).encode(
        "ascii"
    )
    member = gzip.compress(member_payload)
    # Pad every member heavily with legal NUL padding bytes.
    padded_stream = (member + b"\x00" * 4096) * 40
    path = tmp_path / "padded.fq.gz"
    path.write_bytes(padded_stream)

    bounded = validate_fastq(str(path), max_records=50)
    assert bounded.exact is False
    assert bounded.read_length == 100.0
    assert bounded.reads == pytest.approx(200, rel=0.05)

    exact = validate_fastq(str(path), exhaustive=True)
    assert exact.exact is True
    assert exact.reads == 200


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        (b"not_at_header\nACGT\n+\nIIII\n", "Invalid or truncated FASTQ"),
        (b"@\nACGT\n+\nIIII\n", "Invalid or truncated FASTQ"),
        (b"@r1\n\n+\n\n", "Invalid or truncated FASTQ"),
        (b"@r1\nACGT\n+\nII\n", "Invalid or truncated FASTQ"),
        (b"@r1\nACGT\n", "Invalid or truncated FASTQ"),
        (b"\x1f\x8bcorrupt_gzip_stream", "Cannot read complete FASTQ"),
    ],
)
def test_validate_fastq_rejects_malformed_headers_and_streams(tmp_path, payload, match):
    bad = tmp_path / "bad.fq"
    bad.write_bytes(payload)
    with pytest.raises(WGSExtractError, match=match):
        validate_fastq(str(bad))


@pytest.mark.parametrize("compressed", [False, True])
def test_validate_fastq_preserves_empty_input_handling(tmp_path, compressed):
    empty = tmp_path / ("empty.fq.gz" if compressed else "empty.fq")
    empty.write_bytes(gzip.compress(b"") if compressed else b"")
    stats = validate_fastq(str(empty))
    assert stats.reads == 0 and stats.read_length is None and stats.exact is True

    non_empty = tmp_path / "one.fq"
    non_empty.write_text("@r1/2\nACGT\n+\nIIII\n", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="read count mismatch at pair 1"):
        validate_fastq(str(empty), str(non_empty))


def test_check_primary_reads_threads_samtools_and_bounded_align_skips_recount(
    tmp_path, reads, monkeypatch
):
    ref, r1, r2, seq = reads
    sam = tmp_path / "single.sam"
    sam.write_text(
        "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:8000\n"
        f"p0\t0\tchr1\t101\t60\t100M\t*\t0\t0\t{seq[100:200]}\t{'I' * 100}\n"
        f"p0\t256\tchr1\t101\t0\t100M\t*\t0\t0\t{seq[100:200]}\t{'I' * 100}\n"
        f"p0\t2048\tchr1\t201\t0\t100M\t*\t0\t0\t{seq[200:300]}\t{'I' * 100}\n",
        encoding="utf-8",
    )
    bam = tmp_path / "single.bam"
    run_command(["samtools", "view", "-b", "-o", str(bam), str(sam)])

    seen_cmds: list[list[str]] = []
    real_run = run_command

    def spy_run(cmd, *args, **kwargs):
        seen_cmds.append([str(part) for part in cmd])
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr("wgsextract_cli.core.utils.run_command", spy_run)
    check_primary_reads(str(bam), 1, str(ref), threads=4)
    assert len(seen_cmds) == 1
    cmd = seen_cmds[0]
    assert cmd[0] == "samtools" and cmd[1] == "view"
    assert cmd[cmd.index("-@") + 1] == "4"
    assert "-c" in cmd and "0x900" in cmd

    # When prefix validation stops before EOF (exact=False), alignment skips recount.
    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.fastq.DEFAULT_VALIDATION_RECORDS", 2
    )
    seen_cmds.clear()
    result = _align(tmp_path, ref, r1, r2)
    assert "input_reads" not in result.metrics
    assert "primary_records" not in result.metrics
    assert not any("-c" in cmd and "0x900" in cmd for cmd in seen_cmds)
