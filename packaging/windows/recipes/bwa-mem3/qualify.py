"""Install the two CPU binaries only after they pass the Windows recipe gates."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
sys.path[:0] = [
    str(REPO / folder)
    for folder in (
        "src",
        "packaging/windows",
        "packaging/windows/tests",
        "packaging/windows-arm64/tests",
        "native/tests",
    )
]

from bwa_smoke import limit_child_memory  # noqa: E402
from mem3_records import check, check_index_paths  # noqa: E402
from test_mem2_contig_start import _check, _inputs  # noqa: E402
from windows_manifest import embed, verify_binary_unchanged  # noqa: E402

from wgsextract_cli.core.windows_arm64 import pe_machine  # noqa: E402


def check_parallel_load(stock: Path, root: Path) -> None:
    ref, reads, expected = _inputs(root)
    # A doubled 8 MiB contig takes the checkpoints past the two-worker floor.
    with ref.open("ab") as stream:
        stream.write(b">pad\n" + (b"ACGT" * 1024 + b"\n") * 2048)
    subprocess.run([stock, "index", ref], check=True, timeout=90)
    result = subprocess.run(
        [stock, "mem", "-t", "2", ref, reads],
        env={**os.environ, "BWA3_LOAD_THREADS": "2"},
        capture_output=True,
        check=True,
        timeout=90,
    )
    if b"could not reopen" in result.stderr:
        raise AssertionError("Local index workers failed to reopen the index")
    _check(
        [
            r
            for r in result.stdout.decode("ascii").splitlines()
            if not r.startswith("@")
        ],
        # Native MEM3 also reports the number of alternative hits.
        [f"{record}\tHN:i:0" for record in expected],
    )
    print("Parallel index load passed without shared descriptor fallback")


def qualify(build: Path, destination: Path, root: Path, arch: str) -> None:
    destination.mkdir(exist_ok=True, parents=True)
    stock = destination / "wgse-bwa-mem3.exe"
    compact = destination / "wgse-bwa-mem3-compact.exe"
    for binary, version in (
        (stock, b"wgse-bwa-mem3 0.4.2; bwa-mem3 0.16.0"),
        (compact, b"0.16.0-compact"),
    ):
        original = build / binary.name
        shutil.copyfile(original, binary)
        embed(binary)
        verify_binary_unchanged(original.read_bytes(), binary.read_bytes())
        if pe_machine(binary) != {"arm64": 0xAA64, "x64": 0x8664}[arch]:
            raise AssertionError(f"Wrong architecture: {binary}")
        if subprocess.check_output([binary, "version"], timeout=30).strip() != version:
            raise AssertionError(f"Wrong version: {binary}")
        caps = json.loads(
            subprocess.check_output([binary, "capabilities", "--json"], timeout=30)
        )
        if caps["cpu_available"] is not True or caps["qualified"] is not False:
            raise AssertionError(f"Unexpected CPU qualification: {caps}")
        if arch == "x64":
            # Version and capability probes must run before the engine exists.
            engine = binary.with_suffix(".engine.dll")
            shutil.copyfile(build / engine.name, engine)
    limit_child_memory(900)
    control = check(stock, root / "pairs", compact)
    check_parallel_load(stock, root / "parallel")
    long = root / "référence-日本"
    while len(str(long.absolute())) <= 4200:
        long /= "long-path-" + "x" * 70
    check_index_paths(control, check(stock, long, compact))
    print("All index sidecars match on short and >4,200-character Unicode paths")
    ref, reads, expected = _inputs(long / "contig-start")
    subprocess.run([stock, "index", ref], check=True, timeout=90)
    for binary, mode in ((stock, "--compat=bwa-mem2"), (compact, "--compat=bwa-mem")):
        result = subprocess.check_output([binary, "mem", mode, ref, reads], timeout=90)
        _check(
            [r for r in result.decode("ascii").splitlines() if not r.startswith("@")],
            expected,
        )
    subprocess.run([stock, "re-sa", "-u", "4", ref], check=True, timeout=90)
    resampled = subprocess.check_output(
        [stock, "mem", "--compat=bwa-mem2", ref, reads], timeout=90
    )
    _check(
        [r for r in resampled.decode("ascii").splitlines() if not r.startswith("@")],
        expected,
    )
    print(f"{arch}: stock and compact passed under a 900 MiB process cap")


if __name__ == "__main__":
    qualify(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
