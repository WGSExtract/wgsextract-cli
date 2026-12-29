"""Exercise gVCF spool and reference-block I/O with the small smoke control.

Arguments: binary, smoke reference, small-control directory from
make_examples_write_errors.py, output shim, input shim, new output directory.
"""

from __future__ import annotations

import os
import struct
import subprocess
import sys
from pathlib import Path

from intermediate_read_errors import invalid_proto
from make_examples_write_errors import write_count


def main() -> None:
    binary, ref, control, write_shim, read_shim, output = sys.argv[1:]
    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=False)
    original = Path(control) / "small.tfrecord"
    blocks = (Path(control) / "gvcf.tfrecord").read_bytes()
    first_end = struct.unpack_from("<Q", blocks)[0] + 16
    failures = []
    for case in (
        "control",
        "write",
        "close",
        "prefix",
        "empty",
        "spool-read",
        "spool-boundary",
        "spool-partial",
        "blocks-read",
        "missing",
        "header",
        "payload",
        "footer",
        "length-crc",
        "payload-crc",
        "invalid-call",
    ):
        dest = root / case
        dest.mkdir()
        vcf = dest / "calls.vcf"
        gvcf = dest / "calls.g.vcf"
        spool = dest / "calls.vcf.variants.tmp.tfrecord"
        shard = dest / "blocks.tfrecord"
        cvo = original
        env = dict(os.environ)
        data = bytearray(blocks)
        expected = shard
        marker = ""
        if case in ("write", "close", "prefix", "empty"):
            expected = spool
            marker = "INJECTED_ONE_"
            env.update(
                LD_PRELOAD=str(Path(write_shim).resolve()),
                WGSE_TEST_FAIL_OUTPUT=str(spool),
            )
            if case == "close":
                env["WGSE_TEST_FAIL_CLOSE"] = "1"
            elif case == "prefix":
                env["WGSE_TEST_RECORD_PREFIX"] = "1"
            elif case == "empty":
                env["WGSE_TEST_EMPTY_SPOOL"] = "1"
        elif case.startswith("spool-") or case == "blocks-read":
            expected = shard if case == "blocks-read" else spool
            marker = "INJECTED_INPUT_EIO"
            env.update(
                LD_PRELOAD=str(Path(read_shim).resolve()),
                WGSE_TEST_FAIL_INPUT=str(expected),
                WGSE_TEST_INPUT_OFFSET="0",
            )
            if not case.endswith("-read"):
                marker = "TRUNCATED_CLOSED_SPOOL"
                env["WGSE_TEST_CUT_SPOOL"] = case.removeprefix("spool-")
        elif case in ("header", "payload", "footer"):
            cut = {"header": first_end + 2, "payload": first_end + 14, "footer": -1}
            data = data[: cut[case]]
        elif case.endswith("-crc"):
            data[8 if case == "length-crc" else -1] ^= 1
        elif case == "invalid-call":
            cvo = expected = dest / "invalid.tfrecord"
            cvo.write_bytes(invalid_proto(original.read_bytes()))
            write_count(cvo)
        if case != "missing":
            shard.write_bytes(blocks)
            write_count(shard)
            shard.write_bytes(data)
        child = subprocess.run(
            [
                binary,
                "postprocess_variants",
                f"--infile={cvo}",
                f"--ref={ref}",
                f"--output_vcf_outfile={vcf}",
                f"--gvcf_outfile={gvcf}",
                f"--nonvariant_site_tfrecord_path={shard}",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=30,
            check=False,
        )
        (dest / "stage.log").write_bytes(child.stdout)
        log = child.stdout.decode(errors="replace")
        print(f"{case}: exit {child.returncode}", flush=True)
        if case == "control":
            child.check_returncode()
            for path in (vcf, gvcf):
                rows = [
                    r for r in path.read_text().splitlines() if not r.startswith("#")
                ]
                if sum(row.split("\t")[4] != "<*>" for row in rows) != 18:
                    raise AssertionError(f"missing control calls in {path}")
                if path == gvcf and len(rows) == 18:
                    raise AssertionError("missing control reference blocks")
        elif case == "invalid-call" and "Invalid CallVariantsOutput" not in log:
            raise AssertionError("invalid-call: missing protobuf parse diagnostic")
        elif marker and marker not in log:
            raise AssertionError(f"{case}: fault did not reach {expected}")
        elif case == "prefix" and "WROTE_COMPLETE_RECORD_PREFIX" not in log:
            raise AssertionError("no complete record written before ENOSPC")
        elif (
            not child.returncode
            or str(expected) not in log
            or "postprocess_variants done:" in log
        ):
            failures.append(case)
    if failures:
        raise AssertionError(f"unreported gVCF I/O errors: {failures}")


if __name__ == "__main__":
    main()
