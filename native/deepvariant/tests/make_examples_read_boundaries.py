"""#3088 valid boundary inputs: compare complete old/new VCF and gVCF bytes.

Arguments: old binary, new binary, weights, samtools, new output directory, protobuf comparator.
The generated inputs also exercise an empty contig, N-only reference, a
60-base contig, dictionary subsets, unmapped-only reads and circular soft clips.
"""

from __future__ import annotations

import hashlib
import json
import random
import shlex
import subprocess
import sys
from pathlib import Path


def fixture(root: Path, samtools: str) -> None:
    rng = random.Random(3088)
    seqs = {
        c: "".join(rng.choices("ACGT", k=n))
        for c, n in (("chr1", 1200), ("chrM", 1200), ("chr2", 60), ("chr4", 1000))
    }
    seqs["chr3"] = "N" * 300
    for name, missing in (("ref", False), ("missing", True)):
        with (root / f"{name}.fa").open("w") as out:
            for c, seq in seqs.items():
                out.write(f">{c}\n{seq}\n")
            if missing:
                out.write(">chrY\n" + "A" * 300 + "\n")
        subprocess.run(
            [samtools, "faidx", str(root / f"{name}.fa")], check=True, timeout=30
        )
    header = (
        "@HD\tVN:1.6\tSO:coordinate\n"
        + "".join(f"@SQ\tSN:{c}\tLN:{len(s)}\n" for c, s in seqs.items())
        + "@SQ\tSN:extra\tLN:300\n@RG\tID:rg\tSM:boundary\n"
    )
    lines = []
    for c, seq in seqs.items():
        if c == "chr4":
            continue  # Header present, genuinely no reads.
        n = min(100, len(seq))
        for start in sorted({0, max(0, len(seq) - n)}):
            for i in range(40):
                bases = seq[start : start + n]
                cigar = f"{n}M"
                if i < 24 and c in ("chr1", "chrM", "chr2"):
                    bases = bases[:20] + ("A" if bases[20] != "A" else "C") + bases[21:]
                    if c != "chr2":
                        # An insertion and deletion within 80 bp of each end.
                        bases = bases[:40] + "AC" + bases[40:60] + bases[62:]
                        cigar = "40M2I20M2D38M"
                if c == "chrM" and i >= 30:
                    if start == 0:
                        bases = seq[-20:] + bases
                        cigar = "20S" + cigar
                    else:
                        bases += seq[:20]
                        cigar += "20S"
                lines.append(
                    f"{c}-{start}-{i}\t0\t{c}\t{start + 1}\t60\t{cigar}\t*\t0\t0\t{bases}\t{'I' * len(bases)}\tRG:Z:rg\n"
                )
    lines.append(
        "extra\t0\textra\t1\t60\t50M\t*\t0\t0\t"
        + "A" * 50
        + "\t"
        + "I" * 50
        + "\tRG:Z:rg\n"
    )
    unmapped = "unmapped\t4\t*\t0\t0\t*\t*\t0\t0\tACGT\tIIII\tRG:Z:rg\n"
    for name, records in (("reads", lines + [unmapped]), ("unmapped", [unmapped])):
        sam = root / f"{name}.sam"
        sam.write_text(header + "".join(records))
        bam = root / f"{name}.bam"
        subprocess.run(
            [samtools, "sort", "-o", str(bam), str(sam)], check=True, timeout=30
        )
        subprocess.run([samtools, "index", str(bam)], check=True, timeout=30)
    header = subprocess.check_output(
        [samtools, "view", "-H", str(root / "reads.bam")], text=True, timeout=30
    )
    alias_header = root / "aliases.header.sam"
    alias_header.write_text(header.replace("SN:chr1\t", "SN:1\tAN:chr1\t"))
    alias_bam = root / "aliases.bam"
    with alias_bam.open("wb") as output:
        subprocess.run(
            [samtools, "reheader", "-P", str(alias_header), str(root / "reads.bam")],
            stdout=output,
            check=True,
            timeout=30,
        )
    subprocess.run([samtools, "index", str(alias_bam)], check=True, timeout=30)
    (root / "ends.bed").write_text(
        "chr1\t0\t80\nchr1\t1120\t1200\nchrM\t0\t80\nchrM\t1120\t1200\nchr2\t0\t60\n"
    )


def run_stages(
    args: list[str], dest: Path, threads: int, sample_name: str = "boundary"
) -> int:
    # Native run treats num_shards=1 as auto, not one worker. Execute its
    # complete plan with explicit make_examples and inference worker counts.
    plan = subprocess.check_output(
        [*args, "--dry_run=true"], cwd=dest, text=True, timeout=30
    )
    plan = (
        plan.replace("--threads=2", f"--threads={threads}")
        .replace("--cpu_threads=2", f"--cpu_threads={threads}")
        .replace("@2", "" if threads == 1 else "@2")
    )
    (dest / "plan.txt").write_text(plan)
    lines = plan.splitlines()
    stages = [
        shlex.split(lines[i + 1])
        for i, line in enumerate(lines)
        if line == "***** Running the command:*****"
    ]
    assert len(stages) == 3
    assert f"--threads={threads}" in stages[0]
    assert "--realigner_enabled=true" in stages[0]
    assert f"--cpu_threads={threads}" in stages[1]
    for stage in stages:
        if stage[1] == "postprocess_variants":
            stage.append(f"--sample_name={sample_name}")
        with (dest / (stage[1] + ".log")).open("wb") as log:
            child = subprocess.run(
                stage,
                cwd=dest,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=120,
                check=False,
            )
        if child.returncode:
            return child.returncode
    return 0


def main() -> None:
    old, new, weights, samtools, output, comparator = sys.argv[1:]
    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=False)
    fixture(root, samtools)
    results = []
    for threads in (1, 2):
        for case, ref, reads, regions in (
            ("ends", "ref", "reads", ""),
            ("dictionary-subset", "missing", "reads", ""),
            ("aliases", "ref", "aliases", ""),
            ("unmapped", "ref", "unmapped", ""),
            ("bed", "ref", "reads", str(root / "ends.bed")),
            (
                "regions",
                "ref",
                "reads",
                "chr1:1-80 chr1:1120-1300 chrM:1-80 chrM:1120-1300 chr2:1-100",
            ),
        ):
            previous_hashes = None
            for version, binary in (("old", old), ("new", new)):
                dest = root / f"{case}-{threads}-{version}"
                dest.mkdir()
                args = [
                    binary,
                    "run",
                    "--model_type=WGS",
                    f"--ref={root / (ref + '.fa')}",
                    f"--reads={root / (reads + '.bam')}",
                    f"--checkpoint={weights}/wgs.dvw",
                    f"--small_model_path={weights}/wgs_small_weights",
                    "--num_shards=2",
                    "--batch_size=4",
                    "--inference_backend=cpu",
                    "--output_vcf=calls.vcf.gz",
                    "--output_gvcf=calls.g.vcf.gz",
                    "--intermediate_results_dir=inter",
                ]
                if regions:
                    args.append(f"--regions={regions}")
                exit_code = run_stages(args, dest, threads)
                hashes = (
                    {
                        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                        for p in dest.glob("calls*.gz")
                    }
                    if exit_code == 0
                    else {}
                )
                row = {
                    "case": case,
                    "threads": threads,
                    "version": version,
                    "exit": exit_code,
                    "hashes": hashes,
                }
                results.append(row)
                print(row, flush=True)
                (root / "results.json").write_text(json.dumps(results, indent=2) + "\n")
                assert exit_code == 0 and len(hashes) == 2, row
                if previous_hashes is not None:
                    assert hashes == previous_hashes, row
                previous_hashes = hashes

    # Without qualified DeepTrio weights, compare every Example field after
    # deterministic protobuf serialization (ordinary map serialization varies).
    for threads in (1, 2):
        for case, ref, reads, regions in (
            ("trio-ends", "ref", "reads", ""),
            ("trio-subset", "missing", "reads", ""),
            ("trio-aliases", "ref", "aliases", ""),
            ("trio-unmapped", "ref", "unmapped", ""),
            ("trio-bed", "ref", "reads", str(root / "ends.bed")),
            (
                "trio-regions",
                "ref",
                "reads",
                "chr1:1-80 chr1:1120-1300 chrM:1-80 chrM:1120-1300 chr2:1-100",
            ),
        ):
            previous_dir = None
            for version, binary in (("old", old), ("new", new)):
                dest = root / f"{case}-{threads}-{version}"
                dest.mkdir()
                args = [
                    binary,
                    "make_examples",
                    f"--ref={root / (ref + '.fa')}",
                    f"--reads={root / (reads + '.bam')}",
                    f"--reads_parent1={root / (reads + '.bam')}",
                    f"--reads_parent2={root / (reads + '.bam')}",
                    "--sample_name=child",
                    "--sample_name_parent1=parent1",
                    "--sample_name_parent2=parent2",
                    f"--threads={threads}",
                    "--realigner_enabled=true",
                    "--small_model=",
                ]
                for role in ("child", "parent1", "parent2"):
                    suffix = "" if threads == 1 else "@2"
                    args.append(f"--examples_{role}={dest / role}.tfrecord{suffix}")
                args.append(f"--examples={dest / 'child.tfrecord'}")
                if regions:
                    args.append(f"--regions={regions}")
                with (dest / "make_examples.log").open("wb") as log:
                    subprocess.run(
                        args,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        timeout=120,
                        check=True,
                    )
                if previous_dir is not None:
                    files = sorted(dest.glob("[!.]*.tfrecord*"))
                    assert len(files) == 3 * threads
                    with (dest / "equivalence.log").open("wb") as log:
                        for role in ("child", "parent1", "parent2"):
                            left = ",".join(
                                str(p)
                                for p in sorted(previous_dir.glob(role + ".tfrecord*"))
                            )
                            right = ",".join(
                                str(p) for p in sorted(dest.glob(role + ".tfrecord*"))
                            )
                            subprocess.run(
                                [comparator, "example-set", left, right],
                                stdout=log,
                                stderr=subprocess.STDOUT,
                                timeout=30,
                                check=True,
                            )
                    row = {
                        "case": case,
                        "threads": threads,
                        "comparison": (dest / "equivalence.log").read_text(),
                    }
                    results.append(row)
                    print(row, flush=True)
                    (root / "results.json").write_text(
                        json.dumps(results, indent=2) + "\n"
                    )
                previous_dir = dest


if __name__ == "__main__":
    main()
