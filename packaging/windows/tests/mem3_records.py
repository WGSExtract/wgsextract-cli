"""Check ordered paired SAM records including seedless mates."""

import hashlib
import random
import subprocess
import sys
from pathlib import Path

# SHA-256 of all 256 ordered SAM records, without headers, from the macOS
# arm64 CPU build of 0.16.0 with the wgse-bwa-mem3 0.4.2 sentinel correction.
# On the same inputs, the two compatibility digests also match the locked
# BWA 0.7.19-r1273 and BWA-MEM2 2.3 macOS builds, respectively.
MACOS_RECORDS: dict[tuple[str, ...], str] = {
    (): "de8f0499b8356e82651a1422d9cdf4489b0996fd475abf073d78beeb1c6847c4",
    (
        "--compat=bwa-mem2",
    ): "b3b5845ae37d2324e044d4e087c607ea430b5abfebf39e85da3e67949d2e06ae",
    (
        "--compat=bwa-mem",
    ): "152f6fea04a8929a2ff05e166c93a761fd8d05d71c8fe61995cd9508aa1ca2a3",
}


def record_lines(sam: bytes, *, keepends: bool = False) -> list[bytes]:
    return [row for row in sam.splitlines(keepends) if not row.startswith(b"@")]


def ascii_records(sam: bytes) -> list[str]:
    # The @PG header can contain Unicode paths even though the records are ASCII.
    return [row.decode("ascii") for row in record_lines(sam)]


def check_index_paths(control: Path, candidate: Path) -> None:
    """Check that the index sidecars stay beside the reference and match exactly."""
    for suffix in (".amb", ".ann", ".pac", ".bwt.2bit.64"):
        short = control.with_name(control.name + suffix)
        long = candidate.with_name(candidate.name + suffix)
        for sidecar in (short, long):
            if not sidecar.is_file():
                raise AssertionError(
                    f"Missing {suffix} sidecar beside {sidecar.parent}"
                )
        if short.read_bytes() != long.read_bytes():
            raise AssertionError(f"Different {suffix} index bytes on the long path")


def inputs(root: Path) -> tuple[Path, Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    rng = random.Random(3073)
    seq = "".join(rng.choice("ACGT") for _ in range(30000))
    ref, r1, r2 = (root / name for name in ("ref.fa", "left.fq", "right.fq"))
    ref.write_bytes(f">chr1\n{seq}\n".encode())
    with r1.open("wb") as left, r2.open("wb") as right:
        for i in range(128):
            start = 250 + i * 200
            end = start + 330 + i % 41
            a = seq[start : start + 100]
            b = seq[end - 100 : end].translate(str.maketrans("ACGT", "TGCA"))[::-1]
            if i % 8 == 0:
                # No 19-base seed survives. Only mate rescue maps this read.
                b = "".join(
                    base if j % 15 != 7 else ("C" if base == "A" else "A")
                    for j, base in enumerate(b)
                )
            for stream, read in ((left, a), (right, b)):
                stream.write(f"@pair{i}\n{read}\n+\n{'I' * len(read)}\n".encode())
    return ref, r1, r2


def records(binary: Path, files: tuple[Path, Path, Path], *options: str) -> bytes:
    result = subprocess.run(
        [binary, "mem", "-t", "2", *options, *files],
        check=True,
        stdout=subprocess.PIPE,
        timeout=90,
    )
    body = record_lines(result.stdout, keepends=True)
    if len(body) != 256:
        raise AssertionError(f"Expected 256 records, found {len(body)}")
    return b"".join(body)


def check(stock: Path, root: Path, *others: Path) -> Path:
    files = inputs(root)
    subprocess.run([stock, "index", files[0]], check=True, timeout=90)
    control = records(stock, files, "-S")
    if not int(control.splitlines()[1].split(b"\t")[1]) & 4:
        raise AssertionError("Seedless mate mapped even with rescue disabled")
    for mode, reference in MACOS_RECORDS.items():
        expected = records(stock, files, *mode)
        digest = hashlib.sha256(expected).hexdigest()
        print(mode, digest, flush=True)
        if digest != reference:
            raise AssertionError(f"Different ordered SAM records in {mode}: {digest}")
        if int(expected.splitlines()[1].split(b"\t")[1]) & 4:
            raise AssertionError("Seedless mate was not rescued")
        # Compact supports only the original BWA compatibility mode.
        if mode == ("--compat=bwa-mem",):
            for binary in others:
                if records(binary, files, *mode) != expected:
                    raise AssertionError(f"{binary}: different records in {mode}")
    return files[0]


if __name__ == "__main__":
    check(Path(sys.argv[1]), Path(sys.argv[2]), *map(Path, sys.argv[3:]))
