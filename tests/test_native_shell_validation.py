"""Execute the native harness and package audit boundaries on small inputs."""

import gzip
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX shell harnesses")


def _run(tmp_path, script):
    return subprocess.run(
        ["bash", "-euc", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_3161_gkl_readelf_failure_is_not_empty_dependencies(tmp_path):
    text = (ROOT / "packaging/arm64/gkl/build-linux-aarch64.sh").read_text()
    audit = text.split("    # Only glibc", 1)[1].split("    # Bit-exactness", 1)[0]
    audit = (
        audit[audit.index("    deps=") :]
        if "    dynamic=" not in audit
        else audit[audit.index("    dynamic=") :]
    )
    result = _run(tmp_path, "so=library.so; lib=gkl\nreadelf() { return 9; }\n" + audit)
    assert result.returncode != 0


def test_3161_gkl_missing_llvm_licenses_stops_packaging(tmp_path):
    text = (ROOT / "packaging/arm64/gkl/build-windows-arm64.sh").read_text()
    audit = text.split("for pkg in libc++", 1)[1].split('find "$BUILD/jar"', 1)[0]
    # A valid mingw notice must not hide the missing LLVM notices.
    (tmp_path / "licenses/mingw-w64").mkdir(parents=True)
    (tmp_path / "licenses/llvm-runtime").mkdir()
    (tmp_path / "licenses/mingw-w64/COPYING").write_text("notice")
    result = _run(
        tmp_path,
        "L=$PWD/licenses; MINGW_PREFIX=$PWD/toolchain\nfor pkg in libc++"
        + audit
        + "\necho PACKAGED\n",
    )
    assert result.returncode != 0
    assert "PACKAGED" not in result.stdout


def test_3161_minimap_capability_failure_cannot_skip_gpu(tmp_path):
    text = (ROOT / "native/minimap2/tests/upstream.sh").read_text()
    audit = text.split("# The GPU option of the build's available GPU, if any.", 1)[
        1
    ].split("# metal_run", 1)[0]
    result = _run(
        tmp_path, "wgse=broken\nbroken() { return 9; }\n" + audit + "\necho CONTINUED\n"
    )
    assert result.returncode != 0
    assert "CONTINUED" not in result.stdout


@pytest.mark.parametrize("corrupt", [False, True], ids=["intact", "corrupt"])
def test_3161_deepvariant_smoke_rejects_corrupt_gzip_trailer(tmp_path, corrupt):
    text = (ROOT / "native/deepvariant/tests/smoke.sh").read_text()
    # The rows are valid in both cases; only the gzip CRC changes.
    check = text.split("# PL is Number=G:", 1)[1].split("gzip -t calls.vcf.gz", 1)[0]
    check = check[check.index("gzip ") :]
    raw = b"chr1\t1\t.\tA\t<*>\t.\tPASS\t.\tGT:PL\t0/0:0,1,2\nchr1\t2\t.\tA\tC\t.\tPASS\t.\tGT:PL\t0/1:0,1,2\n"
    payload = bytearray(gzip.compress(raw, mtime=0))
    if corrupt:
        payload[-8] ^= 1
    (tmp_path / "calls.g.vcf.gz").write_bytes(payload)
    result = _run(tmp_path, check)
    assert (result.returncode != 0) is corrupt, result.stderr
