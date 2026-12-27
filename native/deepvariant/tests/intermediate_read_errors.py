"""Damage completed native DeepVariant intermediates between stages (#3087).

Arguments: binary, smoke.sh output, weights directory, new output directory.
Supply the ONT weights to smoke.sh to include its phased-read shards.
"""

from __future__ import annotations

import gzip
import json
import shutil
import struct
import subprocess
import sys
from pathlib import Path

from make_examples_write_errors import count_path, record_count


def invalid_proto(record: bytes) -> bytes:
    """Invalidate a protobuf field tag without invalidating the TFRecord CRC."""
    end = struct.unpack_from("<Q", record)[0] + 12
    payload = b"\x00" + record[13:end]
    crc = 0xFFFFFFFF
    for value in payload:
        crc ^= value
        for _ in range(8):
            crc = (crc >> 1) ^ (0x82F63B78 if crc & 1 else 0)
    crc ^= 0xFFFFFFFF
    masked = ((crc >> 15 | crc << 17) + 0xA282EAD8) & 0xFFFFFFFF
    return record[:12] + payload + struct.pack("<I", masked) + record[end + 4 :]


def main() -> None:
    binary, smoke_dir, weights, output = sys.argv[1:]
    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=False)
    smoke = Path(smoke_dir).resolve()
    shutil.copytree(smoke / "inter", root / "inter")
    ref = f"--ref={smoke / 'reference.fa'}"
    failures = []

    def run(name: str, args: list[str], error: str = "") -> str:
        child = subprocess.run(
            [binary, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=120,
            check=False,
        )
        (root / f"{name}.log").write_bytes(child.stdout)
        text = child.stdout.decode(errors="replace")
        print(f"{name}: exit {child.returncode}", flush=True)
        if error:
            failed = child.returncode and error in text
            if not failed or f"{args[0]} done:" in text:
                failures.append(name)
        elif child.returncode:
            failures.append(name)
        return text

    examples = root / "examples.tfrecord@2.gz"
    calls = root / "calls.tfrecord"
    blocks = root / "blocks.tfrecord@2"
    run(
        "make",
        [
            "make_examples",
            ref,
            f"--reads={smoke / 'reads.bam'}",
            f"--examples={examples}",
            f"--gvcf={blocks}",
            "--small_model=",
            "--threads=2",
        ],
    )
    infer = [
        "call_variants",
        f"--examples={examples}",
        f"--outfile={calls}",
        f"--checkpoint={Path(weights) / 'wgs.dvw'}",
        "--batch_size=4",
        "--cpu_threads=2",
    ]
    run("call", infer)
    post = [
        "postprocess_variants",
        ref,
        f"--output_vcf_outfile={root / 'calls.vcf'}",
        f"--gvcf_outfile={root / 'calls.g.vcf'}",
        f"--nonvariant_site_tfrecord_path={blocks}",
    ]
    finish = [*post, f"--infile={calls}"]
    run("post", finish)
    if failures:
        raise AssertionError(f"failed controls: {failures}")
    if record_count(calls) != 18:
        raise AssertionError("expected 18 big-model calls")
    control = (root / "calls.vcf").read_bytes()
    if sum(not row.startswith(b"#") for row in control.splitlines()) != 18:
        raise AssertionError("expected 18 final calls")

    def damage(
        name: str, path: Path, data: bytes, args: list[str], error: str = ""
    ) -> None:
        original = path.read_bytes()
        try:
            path.write_bytes(data)
            run(name, args, error or str(path))
        finally:
            path.write_bytes(original)

    # Copying with "cp work/* dest/" leaves the hidden counts behind.
    missing = "Missing record count file"
    accept = "--allow_missing_record_counts=true"
    legacy = root / "legacy.tfrecord"
    legacy.write_bytes(calls.read_bytes())
    run("uncounted", [*post, f"--infile={legacy}"], missing)
    log = run("legacy", [*post, f"--infile={legacy}", accept])
    if "older input" not in log or (root / "calls.vcf").read_bytes() != control:
        failures.append("legacy")
    run("run-legacy", ["run", ref, accept], f"{accept} is only for")

    def damage_uncounted(name: str, path: Path, data: bytes, args: list[str]) -> None:
        """Lose records together with the count that would reveal the loss."""
        count = count_path(path)
        saved = count.read_bytes() if count.exists() else None
        count.unlink(missing_ok=True)
        try:
            damage(name, path, data, args, f"{missing} {json.dumps(str(count))}")
        finally:
            if saved is not None:
                count.write_bytes(saved)

    for kind, path, args in (
        ("calls", calls, finish),
        ("blocks", max(root.glob("blocks.tfrecord-*"), key=record_count), finish),
        (
            "small",
            max((root / "inter").glob("small_cvo.tfrecord-*"), key=record_count),
            [*post, f"--infile={root / 'inter/small_cvo.tfrecord@2'}"],
        ),
    ):
        raw = path.read_bytes()
        end = struct.unpack_from("<Q", raw)[0] + 16
        if end >= len(raw):
            raise AssertionError(f"need two records in {path}")
        damage(
            f"{kind}-boundary", path, raw[:end], args, "Record count or size mismatch"
        )
        damage(f"{kind}-partial", path, raw[:-1], args)
        damage_uncounted(f"{kind}-uncounted", path, raw[:end], args)
    raw = calls.read_bytes()
    damage("zero", calls, b"", finish, "Record count or size mismatch")
    damage("bad-proto", calls, invalid_proto(raw), finish, "Invalid CallVariantsOutput")
    for field, location in (("length", 8), ("payload", len(raw) - 1)):
        bad = bytearray(raw)
        bad[location] ^= 1
        damage(f"{field}-crc", calls, bytes(bad), finish, f"{field} checksum")
    sidecar = count_path(calls)
    if sidecar.exists():
        damage("incomplete", sidecar, b"", finish, "invalid final record count")
        damage("wrong-size", sidecar, b"18 0\n", finish, "size mismatch")
        damage(
            "wrong-count", sidecar, f"17 {len(raw)}\n".encode(), finish, "Record count"
        )
    else:
        failures.append("missing count")

    if (smoke / "ont").exists():
        shutil.copytree(smoke / "ont", root / "ont")
        phase = root / "ont/read-phasing-00000-of-00001.tsv"
        phase_args = [
            *finish,
            f"--phased_reads_input_path={root / 'ont/read-phasing@1.tsv'}",
            f"--phased_reads_switches_output_path={root / 'switches.tsv'}",
        ]
        rows = phase.read_bytes().splitlines(keepends=True)
        damage("phase-boundary", phase, b"".join(rows[:-1]), phase_args)
        damage("phase-partial", phase, b"".join(rows)[:-1], phase_args)
        damage_uncounted("phase-uncounted", phase, b"".join(rows[:-1]), phase_args)

    # Failed inference can leave an unfinished output, never overwrite controls.
    damaged = root / "damaged.tfrecord"
    infer[2] = f"--outfile={damaged}"
    shard = max(root.glob("examples.tfrecord-*.gz"), key=record_count)
    data = shard.read_bytes()
    raw = gzip.decompress(data)
    end = struct.unpack_from("<Q", raw)[0] + 16
    if end >= len(raw):
        raise AssertionError("need two examples in the same shard")
    damage("gzip-footer", shard, data[:-1], infer)
    empty = next(
        (
            p
            for p in (root / "inter").glob("examples.tfrecord-*.gz")
            if not record_count(p)
        ),
        None,
    )
    if empty is not None:
        empty_args = [*infer]
        empty_args[1] = f"--examples={empty}"
        damage("empty-gzip", empty, b"", empty_args, "size mismatch")
    damage("examples-boundary", shard, gzip.compress(raw[:end]), infer, "size mismatch")
    damage("examples-partial", shard, gzip.compress(raw[:-1]), infer)
    damage_uncounted("examples-uncounted", shard, gzip.compress(raw[:end]), infer)
    if count_path(damaged).exists() and count_path(damaged).read_bytes():
        failures.append("valid count for calls from a damaged input")
    damage(
        "examples-proto",
        shard,
        gzip.compress(invalid_proto(raw)),
        infer,
        "Invalid Example",
    )
    if failures:
        raise AssertionError(f"unreported intermediate errors: {failures}")


if __name__ == "__main__":
    main()
