"""Mutation controls: unrelated process failures must not satisfy I/O regressions."""

import os
import struct
import subprocess
import sys
from pathlib import Path

import pytest

HARNESS = Path(__file__).resolve().parents[1] / "native/deepvariant/tests"
pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="POSIX native harness executables"
)

# Deliberately faulty binary: its controls write valid-shaped outputs, but its
# failures provide no protobuf diagnostic, no VCF write injection, or no prefix.
MUTANT = """
import gzip, os, sys
from pathlib import Path
args = sys.argv[1:]
if args[0] != "postprocess_variants":
    dest = Path(args[0])
    if dest.stem == "control":
        dest.write_bytes(b"".join(Path(p).read_bytes() for p in args[1:]))
        sys.exit(0)
    dest.touch()
    print("INJECTED_ONE_ENOSPC_AT_OUTPUT_FD")
    sys.exit(1)
opts = dict(a[2:].split("=", 1) for a in args[1:])
vcf = Path(opts["output_vcf_outfile"])
if "control" in str(vcf):
    count = 2000 if "nv.tfrecord" in opts.get("nonvariant_site_tfrecord_path", "") or "-control" in vcf.name else 18
    rows = "chr1\\t1\\t.\\tA\\tC\\n" * count
    if vcf.name.endswith(".gz"):
        vcf.write_bytes(gzip.compress(rows.encode(), mtime=0))
    else:
        vcf.write_text(rows)
    if "gvcf_outfile" in opts:
        Path(opts["gvcf_outfile"]).write_text(rows + "chr1\\t2\\t.\\tA\\t<*>\\n")
    sys.exit(0)
print("unrelated process failure", " ".join(opts.values()))
print(str(vcf) + ".variants.tmp.tfrecord")
print("INJECTED_ONE_ENOSPC_AT_OUTPUT_FD WROTE_COMPLETE_RECORD_PREFIX INJECTED_INPUT_EIO TRUNCATED_CLOSED_SPOOL")
sys.exit(1)
"""


@pytest.fixture
def harness_inputs(tmp_path):
    binary = tmp_path / "mutant"
    binary.write_text(f"#!{sys.executable}\n" + MUTANT)
    binary.chmod(0o755)
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    record = struct.pack("<Q", 2) + b"\0" * 4 + b"\x08\x01" + b"\0" * 4
    for name in ("small.tfrecord", "gvcf.tfrecord", "nv.tfrecord", "cvo.tfrecord"):
        (fixture / name).write_bytes(record * 2000)
    for name in ("ref.fa", "ref.fa.fai"):
        (fixture / name).write_text("unused by mutation binary\n")
    return binary, fixture


def _run(script, *args):
    return subprocess.run(
        [sys.executable, HARNESS / script, *map(str, args)],
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_3161_spool_requires_protobuf_diagnostic(tmp_path, harness_inputs):
    binary, fixture = harness_inputs
    result = _run(
        "postprocess_spool_errors.py",
        binary,
        fixture / "ref.fa",
        fixture,
        "unused-write.so",
        "unused-read.so",
        tmp_path / "out",
    )
    assert result.returncode != 0
    assert "protobuf" in result.stderr


def test_3161_write_harness_requires_injected_fault(tmp_path, harness_inputs):
    binary, fixture = harness_inputs
    result = _run(
        "postprocess_write_errors.py", binary, fixture, "unused.so", tmp_path / "out"
    )
    assert result.returncode != 0
    assert "injected VCF write" in result.stderr


def test_3161_trio_harness_requires_record_prefix(tmp_path, harness_inputs):
    binary, fixture = harness_inputs
    result = _run(
        "trio_merge_errors.py",
        binary,
        fixture / "cvo.tfrecord",
        "unused.so",
        tmp_path / "out",
    )
    assert result.returncode != 0
    assert "complete record prefix" in result.stderr


def test_3161_invalid_call_keeps_valid_payload_checksum(tmp_path, harness_inputs):
    binary, fixture = harness_inputs
    out = tmp_path / "out"
    _run(
        "postprocess_spool_errors.py",
        binary,
        fixture / "ref.fa",
        fixture,
        "unused-write.so",
        "unused-read.so",
        out,
    )
    record = (out / "invalid-call/invalid.tfrecord").read_bytes()
    size = struct.unpack_from("<Q", record)[0]
    assert record[12 : 12 + size] == b"\x00\x01"
    # Independent, non-reflected CRC32C calculation for the mutated payload.
    crc = 0xFFFFFFFF
    for byte in record[12 : 12 + size]:
        crc ^= int(f"{byte:08b}"[::-1], 2) << 24
        for _ in range(8):
            crc = ((crc << 1) ^ (0x1EDC6F41 if crc & 0x80000000 else 0)) & 0xFFFFFFFF
    crc = int(f"{crc:032b}"[::-1], 2) ^ 0xFFFFFFFF
    masked = ((crc >> 15 | crc << 17) + 0xA282EAD8) & 0xFFFFFFFF
    assert struct.unpack_from("<I", record, 12 + size)[0] == masked


@pytest.mark.skipif(sys.platform != "linux", reason="Linux LD_PRELOAD fault shims")
def test_3161_single_record_write_preserves_prefix(tmp_path):
    shim = tmp_path / "fail_output.so"
    subprocess.run(
        ["cc", "-shared", "-fPIC", HARNESS / "fail_output_write.c", "-ldl", "-o", shim],
        check=True,
        capture_output=True,
    )
    source = tmp_path / "writer.c"
    source.write_text("""
#include <fcntl.h>
#include <unistd.h>
int main(int argc, char **argv) {
    unsigned char record[18] = {2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 8, 1, 0, 0, 0, 0};
    int fd = open(argv[1], O_WRONLY | O_CREAT, 0600);
    if (write(fd, record, sizeof(record)) != sizeof(record)) return 2;
    return write(fd, record, sizeof(record)) == -1 ? 0 : 3;
}
""")
    binary = tmp_path / "writer"
    subprocess.run(["cc", source, "-o", binary], check=True, capture_output=True)
    output = tmp_path / "records"
    result = subprocess.run(
        [binary, output],
        env={
            **os.environ,
            "LD_PRELOAD": str(shim),
            "WGSE_TEST_FAIL_OUTPUT": str(output),
            "WGSE_TEST_RECORD_PREFIX": "1",
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert output.stat().st_size == 18
    assert "WROTE_COMPLETE_RECORD_PREFIX" in result.stderr
    assert result.stderr.count("INJECTED_ONE_") == 1


@pytest.mark.skipif(sys.platform != "linux", reason="Linux VCF write fault shim")
def test_3161_vcf_fault_emits_marker_at_injection(tmp_path):
    shim = tmp_path / "fail_vcf.so"
    subprocess.run(
        ["cc", "-shared", "-fPIC", HARNESS / "fail_vcf_write.c", "-ldl", "-o", shim],
        check=True,
        capture_output=True,
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import ctypes, errno, sys; lib = ctypes.CDLL(sys.argv[1], use_errno=True); assert lib.bcf_write(None, None, None) == -1; assert ctypes.get_errno() == errno.EINVAL",
            str(shim),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == "INJECTED_VCF_WRITE_EINVAL\n"
