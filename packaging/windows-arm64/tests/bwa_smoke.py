"""Generated paired-read alignment truth and threaded output parity gate."""

import argparse
import ctypes
import hashlib
import random
import re
import struct
import subprocess
import sys
from collections import Counter
from pathlib import Path

from wgsextract_cli.core.windows_arm64 import (
    IMAGE_FILE_MACHINE_ARM64,
    assert_arm64_pe,
    windows_native_machine,
)


def limit_child_memory(megabytes: int) -> None:
    """Cap this process and those it starts, each, as a Windows job object does."""
    if sys.platform != "win32":
        return
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION with only ProcessMemoryLimit set.
    limits = bytearray(144)
    struct.pack_into("<I", limits, 16, 0x100)
    struct.pack_into("<Q", limits, 112, megabytes << 20)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    job = ctypes.c_void_p(kernel32.CreateJobObjectW(None, None))
    process = ctypes.c_void_p(kernel32.GetCurrentProcess())
    data = (ctypes.c_char * len(limits)).from_buffer(limits)
    if not (
        job
        and kernel32.SetInformationJobObject(job, 9, data, len(limits))
        and kernel32.AssignProcessToJobObject(job, process)
    ):
        raise ctypes.WinError(ctypes.get_last_error())


def read_buffer_log(path: Path) -> tuple[float, int, int]:
    """MB of read buffers reserved at start, times they grew, and batches."""
    log = path.read_text(encoding="utf-8", errors="replace")
    reserved = re.search(r"for Chaining: ([\d.]+) MB", log)
    if not reserved:
        raise RuntimeError(f"BWA-MEM2 did not report its read buffers in {path}")
    grown = log.count("Reallocating initial memory allocations")
    return float(reserved[1]), grown, log.count("Calling mem_process_seqs")


def write_reads(path: Path, reference: str, lengths: list[int]) -> None:
    with path.open("w", encoding="ascii", newline="\n") as stream:
        for index, length in enumerate(lengths):
            # Stay off the first bases: BWA-MEM2 2.3 (x64 too, unlike BWA) places
            # some 100-base reads from positions 6 and 7 at position 1.
            start = 20 + index * 7 % (len(reference) - length - 20)
            read = reference[start : start + length]
            stream.write(f"@{start + 1}:{index}\n{read}\n+\n{'I' * length}\n")


def check_batch_growth(bwa: Path, fasta: Path, reference: str, output: Path) -> None:
    """Batches that outgrow the buffers, then growth that memory does not allow."""
    # The later, shorter reads put more reads in a batch, so the buffers grow twice.
    lengths = [150] * 8000 + [100] * 16000
    reads = output / "growth.fq"
    write_reads(reads, reference, lengths)
    bodies = []
    for threads in ("1", "4"):
        log = output / f"growth-{threads}.log"
        with log.open("wb") as stream:
            sam = subprocess.run(
                [
                    str(bwa),
                    "mem",
                    "-K",
                    "600000",
                    "-t",
                    threads,
                    str(fasta),
                    str(reads),
                ],
                stdout=subprocess.PIPE,
                stderr=stream,
                check=True,
            ).stdout
        _, grown, batches = read_buffer_log(log)
        if grown < 2 or batches < 4:
            raise RuntimeError(f"Expected growing batches, got {grown} in {batches}")
        body = [line for line in sam.splitlines() if not line.startswith(b"@")]
        if len(body) != len(lengths):
            raise RuntimeError(f"Expected {len(lengths)} records, got {len(body)}")
        for record in body:
            fields = record.split(b"\t")
            if fields[0].split(b":")[0] != fields[3]:
                raise RuntimeError(f"Alignment differs from truth: {record!r}")
        bodies.append(body)
    if bodies[0] != bodies[1]:
        raise RuntimeError("Growing batches differ between one and four threads")
    if sys.platform != "win32":
        return
    # One thread fits, but not another 250 MB of read buffers.
    write_reads(reads, reference, [100] * 120_000)
    limit_child_memory(500)
    command = [str(bwa), "mem", "-K", "100000000", "-t", "1", str(fasta), str(reads)]
    result = subprocess.run(command, capture_output=True, check=False)
    (output / "growth-refused.log").write_bytes(result.stderr)
    message = b"out of memory growing read buffers to 120000 reads; lower -K or threads"
    if result.returncode != 1 or message not in result.stderr:
        raise RuntimeError(f"Exit {result.returncode} without the out-of-memory error")


def run(bwa: Path, output: Path, expected_sha256: str | None = None) -> None:
    if sys.platform == "win32":
        if windows_native_machine() != IMAGE_FILE_MACHINE_ARM64:
            raise RuntimeError("The Windows qualification gate requires native ARM64")
        assert_arm64_pe(bwa)
    output.mkdir(parents=True, exist_ok=True)
    mem2 = bwa.stem.startswith("bwa-mem2")
    if mem2:
        # Four threads need 1.3 GB; reserving for all of -K would add 1.4 GB.
        limit_child_memory(1500)
    rng = random.Random(236)
    reference = "".join(rng.choice("ACGT") for _ in range(4000))
    fasta = output / "reference.fa"
    fasta.write_text(">chr1\n" + reference + "\n", encoding="ascii", newline="\n")
    fastqs = [output / "reads.1.fq", output / "reads.2.fq"]
    truth: dict[str, tuple[int, int]] = {}
    complement = str.maketrans("ACGT", "TGCA")
    with (
        fastqs[0].open("w", newline="\n") as first,
        fastqs[1].open("w", newline="\n") as second,
    ):
        for index in range(300):
            start = index * 11
            mate = start + 200
            name = f"read{index}"
            truth[name] = (start + 1, mate + 1)
            forward = reference[start : start + 150]
            reverse = reference[mate : mate + 150].translate(complement)[::-1]
            for stream, read in ((first, forward), (second, reverse)):
                stream.write(f"@{name}\n{read}\n+\n{'I' * 150}\n")
    with (output / "index.log").open("w") as index_log:
        subprocess.run([str(bwa), "index", str(fasta)], stderr=index_log, check=True)
    bodies = []
    for threads in (1, 4):
        sam = output / f"threads-{threads}.sam"
        with (
            sam.open("wb") as sam_stream,
            (output / f"threads-{threads}.log").open("wb") as alignment_log,
        ):
            subprocess.run(
                [
                    str(bwa),
                    "mem",
                    "-K",
                    "100000000",
                    "-t",
                    str(threads),
                    str(fasta),
                    *(str(path) for path in fastqs),
                ],
                stdout=sam_stream,
                stderr=alignment_log,
                check=True,
            )
        if mem2:
            reserved = read_buffer_log(output / f"threads-{threads}.log")[0]
            # The buffers must follow the reads, not -K's largest batch.
            if reserved > 100:
                raise RuntimeError(f"BWA-MEM2 reserved {reserved} MB for few reads")
        body = b"".join(
            line
            for line in sam.read_bytes().splitlines(keepends=True)
            if not line.startswith(b"@")
        )
        records = body.decode("ascii").splitlines()
        if len(records) != len(truth) * 2:
            raise RuntimeError(f"Expected {len(truth) * 2} records, got {len(records)}")
        observed = Counter(
            (fields[0], int(fields[1]) & (64 | 128))
            for record in records
            if (fields := record.split("\t"))
        )
        expected = Counter((name, mate) for name in truth for mate in (64, 128))
        if observed != expected:
            raise RuntimeError("Read/mate identities differ from generated truth")
        for record in records:
            fields = record.split("\t")
            flag = int(fields[1])
            expected_position = truth[fields[0]][0 if flag & 64 else 1]
            if (
                fields[2] != "chr1"
                or int(fields[3]) != expected_position
                or fields[5] != "150M"
                or "NM:i:0" not in fields[11:]
            ):
                raise RuntimeError(f"Alignment differs from generated truth: {record}")
        bodies.append(body)
    if bodies[0] != bodies[1]:
        raise RuntimeError("Single-thread and four-thread SAM bodies differ")
    digest = hashlib.sha256(bodies[0]).hexdigest()
    if expected_sha256 and digest != expected_sha256:
        raise RuntimeError(f"SAM body differs from the Linux oracle: {digest}")
    (output / "body.sha256").write_text(digest + "\n", encoding="ascii")
    if mem2:
        check_batch_growth(bwa, fasta, reference, output)
    print(f"PASS: 600 truth-checked records; t1/t4 exact; SAM body SHA256 {digest}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bwa", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--expected-sha256")
    args = parser.parse_args()
    run(args.bwa.resolve(), args.output.resolve(), args.expected_sha256)


if __name__ == "__main__":
    main()
