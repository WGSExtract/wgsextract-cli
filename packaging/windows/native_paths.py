"""Install and qualify native Windows tool manifests on small generated data.

The original ASCII-path records must match the candidate's ASCII, accented,
non-Latin and long-path records exactly. Unsupported CPU variants retain the
mandatory resource/header/code/data comparison and are reported explicitly.
On Linux and macOS, BWA is checked in place, up to the system's path limit.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import hashlib
import json
import os
import platform
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from collections.abc import Callable
from functools import partial
from pathlib import Path

from windows_manifest import embed, read_manifests, verify_binary_unchanged

VCF_HEADER = b"##fileformat=VCFv4.2\n##contig=<ID=ref,length=2000>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
VCF_RECORDS = b"ref\t1\t.\tA\tC\t.\tPASS\t.\nref\t2\t.\tA\tG\t.\tPASS\t.\n"
GLIMPSE_HELP_TOOLS = {
    "GLIMPSE2_concordance",
    "GLIMPSE2_inspect",
    "GLIMPSE2_ligate",
    "GLIMPSE2_phase",
    "GLIMPSE2_split_reference",
}


def bgzf(data: bytes) -> bytes:
    compressor = zlib.compressobj(wbits=-15)
    payload = compressor.compress(data) + compressor.flush()
    block = bytes.fromhex("1f8b08040000000000ff060042430200") + struct.pack(
        "<H", len(payload) + 25
    )
    return block + payload + struct.pack("<II", zlib.crc32(data), len(data))


def run(
    executable: Path, *args: object, cwd: Path, stdin: bytes | None = None
) -> bytes:
    result = subprocess.run(
        [str(executable), *map(str, args)],
        input=stdin,
        # Explicit application name avoids CreateProcess's argv-only MAX_PATH limit.
        executable=str(executable),
        cwd=cwd,
        capture_output=True,
        check=False,
        timeout=60,
    )
    if result.returncode:
        message = result.stderr or result.stdout
        raise RuntimeError(
            f"{executable.name} exited {result.returncode}: {message.decode('utf-8', errors='replace')}"
        )
    return result.stdout


def record_lines(sam: bytes) -> bytes:
    # @PG CL contains the intentionally different fixture paths. All records and
    # other header lines must remain identical, not just counts or exit codes.
    return b"".join(
        line for line in sam.splitlines(keepends=True) if not line.startswith(b"@PG\t")
    )


def glimpse_chunk(executable: Path, root: Path, *, cwd: Path) -> bytes:
    repo = Path(__file__).resolve().parents[2]
    panel_fixture = repo / "packaging/glimpse2/tests"
    for name in ("chunk-panel.vcf.gz", "chunk-panel.vcf.gz.tbi"):
        shutil.copyfile(panel_fixture / name, root / name)
    genetic_map = root / "chr20.b38.gmap.gz"
    shutil.copyfile(
        repo / "tests/fixtures/imputation_hg002" / genetic_map.name, genetic_map
    )
    chunks = root / "chunks.txt"
    log = root / "chunk.log"
    run(
        executable,
        "--input",
        root / "chunk-panel.vcf.gz",
        "--region",
        "chr20",
        "--sequential",
        "--map",
        genetic_map,
        "--threads",
        "1",
        "--output",
        chunks,
        "--log",
        log,
        "--window-mb",
        "0.1",
        "--buffer-mb",
        "0.02",
        "--window-cm",
        "0.05",
        "--buffer-cm",
        "0.01",
        "--window-count",
        "200",
        "--buffer-count",
        "20",
        cwd=cwd,
    )
    records = chunks.read_bytes()
    if not records.strip() or not log.stat().st_size:
        raise AssertionError("GLIMPSE2_chunk did not write chunk records and a log")
    return records


def legacy_bwa(
    command: Callable[..., bytes], reference: Path, fastq: Path, mate: Path
) -> bytes:
    """aln, samse and sampe build index paths apart from mem's loader."""
    alignments = []
    for reads in (fastq, mate):
        alignment = reads.with_suffix(".sai")
        command("aln", "-f", alignment, reference, reads)
        alignments.append(alignment)
    outputs = [command("samse", reference, alignments[0], fastq)]
    for options in ((), ("-P",)):
        outputs.append(command("sampe", *options, reference, *alignments, fastq, mate))
    records = b""
    for output in outputs:
        lines = record_lines(output)
        if b"\tref\t101\t" not in lines:
            raise AssertionError("Legacy BWA did not align the read to its origin")
        records += lines
    return records


def exercise(executable: Path, root: Path, *, cwd: Path) -> bytes:
    root.mkdir(parents=True)
    command = partial(run, executable, cwd=cwd)
    name = executable.stem
    if name == "GLIMPSE2_chunk":
        return glimpse_chunk(executable, root, cwd=cwd)
    vcf = root / "variants.vcf"
    vcf.write_bytes(VCF_HEADER + VCF_RECORDS)
    if name == "htsfile":
        return command(vcf).split(b"\t", 1)[1]
    if name == "bgzip":
        command("-f", "-i", vcf)
        compressed = Path(str(vcf) + ".gz")
        if not Path(str(compressed) + ".gzi").is_file():
            raise AssertionError("bgzip did not publish its index")
        return command("-d", "-c", compressed)
    if name == "tabix":
        compressed = root / "variants.vcf.gz"
        compressed.write_bytes(bgzf(VCF_HEADER + VCF_RECORDS) + bgzf(b""))
        command("-p", "vcf", compressed)
        if not Path(str(compressed) + ".tbi").is_file():
            raise AssertionError("tabix did not publish its index")
        return command(compressed, "ref:1-2")
    if name == "bcftools":
        vcf.write_bytes(
            VCF_HEADER + b"".join(reversed(VCF_RECORDS.splitlines(keepends=True)))
        )
        output = root / "sorted.vcf.gz"
        command(
            "sort",
            "-m",
            "16M",
            "-T",
            root / "sort-work",
            "-Oz",
            "-o",
            output,
            vcf,
        )
        command("index", "-t", output)
        if not Path(str(output) + ".tbi").is_file():
            raise AssertionError("bcftools did not publish its index")
        return command("view", "--no-version", "-H", output)
    rng = random.Random(1)
    sequence = "".join(rng.choices("ACGT", k=2000))
    read = sequence[100:250]
    reference = root / "reference.fa"
    reference.write_bytes(f">ref\n{sequence}\n".encode("ascii"))
    fastq = root / "reads.fq"
    fastq.write_bytes(f"@read\n{read}\n+\n{'I' * len(read)}\n".encode("ascii"))
    sam = root / "reads.sam"
    sam.write_bytes(
        (
            f"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:ref\tLN:2000\nread\t0\tref\t101\t60\t150M\t*\t0\t0\t{read}\t{'I' * len(read)}\n"
        ).encode("ascii")
    )
    if name in {"samtools", "samtools-mimalloc"}:
        bam = root / "reads.bam"
        output = root / "sorted.bam"
        command("view", "--no-PG", "-b", "-o", bam, sam)
        command("sort", "--no-PG", "-T", root / "sort-work", "-o", output, bam)
        command("index", output)
        if not Path(str(output) + ".bai").is_file():
            raise AssertionError("samtools did not publish its index")
        bam_records = command("view", "--no-PG", "-h", output)
        command("faidx", reference)
        index = reference.with_suffix(".fa.fai")
        index_contents = index.read_bytes()
        custom_index = root / "custom.fai"
        custom_index.write_bytes(index_contents)
        cram = root / "reads.cram"
        decoded = []
        reference_options = (
            ("-T", reference),
            ("--output-fmt-option", f"reference={reference}"),
            ("--output-fmt-option", f"reference={reference}##idx##{custom_index}"),
        )
        expected_uri = b"UR:" + str(reference).encode("utf-8")
        for options in reference_options:
            command("view", "--no-PG", "-C", *options, "-o", cram, sam)
            header = command("view", "--no-PG", "-H", cram)
            if not any(
                expected_uri in line.split(b"\t")
                for line in header.splitlines()
                if line.startswith(b"@SQ\t")
            ):
                raise AssertionError("CRAM header lost the reference filename")
            # No -T here: exercise lookup of the complete @SQ UR path.
            records = command("view", "--no-PG", cram)
            if not records:
                raise AssertionError("CRAM did not decode any records")
            decoded.append(records)
        return bam_records + index_contents + b"".join(decoded)
    if name == "samblaster":
        output = root / "marked.sam"
        command("-i", sam, "-o", output)
        return record_lines(output.read_bytes())
    if name in {"fastq-extractor", "genotyper", "analyzer"}:
        t1k_ref = root / "hla_dna_seq.fa"
        t1k_ref.write_bytes(
            f">HLA-A*01:01:01:01 1 50 {len(sequence) - 51}\n{sequence}\n".encode(
                "ascii"
            )
        )
        rc = str.maketrans("ACGT", "TGCA")
        r1_lines: list[str] = []
        r2_lines: list[str] = []
        a1_lines: list[str] = []
        a2_lines: list[str] = []
        for idx, pos in enumerate(range(60, 1260, 100), 1):
            s1 = sequence[pos : pos + 150]
            s2 = sequence[pos + 200 : pos + 350].translate(rc)[::-1]
            r1_lines.append(f"@r{idx}/1\n{s1}\n+\n{'I' * len(s1)}\n")
            r2_lines.append(f"@r{idx}/2\n{s2}\n+\n{'I' * len(s2)}\n")
            a1_lines.append(f">r{idx}/1\n{s1}\n")
            a2_lines.append(f">r{idx}/2\n{s2}\n")
        r1 = root / "r1.fq"
        r2 = root / "r2.fq"
        r1.write_bytes("".join(r1_lines).encode("ascii"))
        r2.write_bytes("".join(r2_lines).encode("ascii"))
        prefix = root / "t1k"
        if name == "fastq-extractor":
            command(
                "-t", "1", "-f", t1k_ref, "-o", prefix, "-s", "0.97", "-1", r1, "-2", r2
            )
            out1 = Path(f"{prefix}_1.fq")
            out2 = Path(f"{prefix}_2.fq")
            if not (out1.is_file() and out2.is_file()):
                raise AssertionError("fastq-extractor did not write candidate FASTQs")
            return out1.read_bytes() + out2.read_bytes()
        if name == "genotyper":
            command(
                "-s", "0.97", "-o", prefix, "-t", "1", "-f", t1k_ref, "-1", r1, "-2", r2
            )
            geno = Path(f"{prefix}_genotype.tsv")
            allele = Path(f"{prefix}_allele.tsv")
            if not (geno.is_file() and allele.is_file()):
                raise AssertionError("genotyper did not write genotype/allele TSVs")
            return geno.read_bytes() + allele.read_bytes()
        allele_tsv = root / "alleles.tsv"
        allele_tsv.write_bytes(b"HLA-A*01:01:01:01\t12.0\t60\n")
        a1 = root / "aligned_1.fa"
        a2 = root / "aligned_2.fa"
        a1.write_bytes("".join(a1_lines).encode("ascii"))
        a2.write_bytes("".join(a2_lines).encode("ascii"))
        command(
            "-s",
            "0.97",
            "-o",
            prefix,
            "-t",
            "1",
            "-f",
            t1k_ref,
            "-a",
            allele_tsv,
            "-1",
            a1,
            "-2",
            a2,
        )
        vcf_out = Path(f"{prefix}_allele.vcf")
        if not vcf_out.is_file():
            raise AssertionError("analyzer did not write its allele VCF")
        return vcf_out.read_bytes()
    if name == "fastp":
        output = root / "filtered.fq"
        report = root / "report.json"
        html = root / "report.html"
        command(
            "-i",
            fastq,
            "-o",
            output,
            "--json",
            report,
            "--html",
            html,
            "--thread",
            "1",
            "--disable_adapter_trimming",
            "--disable_quality_filtering",
            "--disable_length_filtering",
            "--disable_trim_poly_g",
            "--dont_eval_duplication",
        )
        json.loads(report.read_text(encoding="utf-8"))
        if not html.is_file():
            raise AssertionError("fastp did not publish its HTML report")
        return output.read_bytes()
    if name in {"minimap2", "wgse-minimap2"}:
        index = root / "reference.mmi"
        command("-d", index, reference)
        return record_lines(command("-a", "-t", "1", index, fastq))
    if name in {"bwa", "wgse-bwa", "wgse-bwa-mem2"} or name.startswith("bwa-mem2"):
        command("index", reference)
        suffixes = (
            (".0123", ".ann", ".amb", ".bwt.2bit.64", ".pac")
            if name == "wgse-bwa-mem2" or name.startswith("bwa-mem2")
            else (".bwt", ".sa", ".ann", ".amb", ".pac")
        )
        if not all(Path(str(reference) + suffix).is_file() for suffix in suffixes):
            raise AssertionError(
                f"{name} did not publish its reference indexes beside the input"
            )
        records = record_lines(command("mem", "-t", "1", reference, fastq))
        if name != "wgse-bwa-mem2" and not name.startswith("bwa-mem2"):
            mate = root / "mates.fq"
            mate_read = sequence[350:500].translate(str.maketrans("ACGT", "TGCA"))[::-1]
            mate.write_bytes(
                f"@read\n{mate_read}\n+\n{'I' * len(mate_read)}\n".encode("ascii")
            )
            records += legacy_bwa(command, reference, fastq, mate)
        prefix = root / "custom-prefix"
        command("index", "-p", prefix, reference)
        for suffix in suffixes:
            if (
                Path(str(prefix) + suffix).read_bytes()
                != Path(str(reference) + suffix).read_bytes()
            ):
                raise AssertionError(f"{name} -p wrote a different {suffix} index")
        # Without the .alt file the aligner carries on, so check its effect.
        Path(str(reference) + ".alt").write_bytes(b"ref\n")
        alternate = record_lines(command("mem", "-t", "1", reference, fastq))
        if b"\tAH:*\n" not in alternate:
            raise AssertionError(f"{name} ignored the reference's .alt file")
        records += alternate
        indexes = [Path(str(reference) + suffix).read_bytes() for suffix in suffixes]
        return (
            b"".join(struct.pack("<Q", len(data)) + data for data in indexes) + records
        )
    raise ValueError(f"No native path qualification for {name}")


def unsupported_cpu(executable: Path, *, cpu_probe: Path | None = None) -> str | None:
    if executable.name == "bwa-mem2.avx512bw.exe":
        if cpu_probe is None:
            raise RuntimeError("AVX512BW capability helper is required")
        try:
            probe = subprocess.run(
                [str(cpu_probe)], capture_output=True, check=True, timeout=10
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise RuntimeError(
                f"AVX512BW capability helper failed: {cpu_probe}"
            ) from error
        capability = probe.stdout.strip()
        if capability not in {b"avx512bw=0", b"avx512bw=1"}:
            raise RuntimeError(
                f"Invalid AVX512BW capability helper output: {probe.stdout!r}"
            )
        return None if capability == b"avx512bw=1" else "not run: CPU/OS lacks AVX512BW"
    features = {
        "sse41": (37, "SSE4.1"),
        "sse42": (38, "SSE4.2"),
        "avx": (39, "AVX"),
        "avx2": (40, "AVX2"),
    }
    suffix = executable.stem.removeprefix("bwa-mem2.")
    if executable.stem.startswith("bwa-mem2.") and suffix in features:
        flag, label = features[suffix]
        if not ctypes.windll.kernel32.IsProcessorFeaturePresent(flag):
            return f"not run: CPU lacks {label}"
    return None


def qualify(
    original: Path, candidate: Path, root: Path, *, cpu_probe: Path | None = None
) -> dict[str, object]:
    result: dict[str, object] = {
        "tool": candidate.name,
        "manifests": len(read_manifests(candidate)),
    }
    if reason := unsupported_cpu(candidate, cpu_probe=cpu_probe):
        result["runtime"] = reason
        return result
    if candidate.stem == "wgse-deepvariant":
        # Calling needs model weights, which the package doesn't have.
        run(candidate, "--version", cwd=root)
        result["runtime"] = (
            "passed: --version; file path parity needs model weights, not run here"
        )
        return result
    if candidate.stem in GLIMPSE_HELP_TOOLS:
        run(candidate, "--help", cwd=root)
        result["runtime"] = (
            "passed: --help; file path parity is tested by GLIMPSE2_chunk"
        )
        return result
    cwd = root / "cwd"
    cwd.mkdir()
    expected = exercise(original, root / "baseline", cwd=cwd)
    if list(cwd.iterdir()):
        raise AssertionError("Baseline left index files in its working directory")
    cases = [root / "plain", root / "accent-é", root / "日本_данные"]
    # Just past MAX_PATH, then past the 1024-byte buffers some tools use, then
    # past the 4096-byte PATH_MAX of BWA-MEM2 (Windows itself allows 32,767).
    minimums = [300, 1100]
    if candidate.stem.startswith(("bwa", "wgse-bwa")):
        minimums.append(4200)
    for minimum in minimums:
        long = root / f"long-{minimum}"
        while len(str(long)) <= minimum:
            long /= "component-" + "x" * 70
        cases.append(long)
    for path in cases:
        actual = exercise(candidate, path, cwd=cwd)
        if list(cwd.iterdir()):
            raise AssertionError(
                f"{candidate.name}: stray files in its working directory"
            )
        if actual != expected:
            raise AssertionError(
                f"{candidate.name}: records or indexes changed for {path.name}"
            )
    if candidate.stem == "bwa-mem2":
        # The over-1100-character folder.
        installed = cases[4] / "installed-日本"
        installed.mkdir()
        for binary in candidate.parent.glob("bwa-mem2*.exe"):
            shutil.copyfile(binary, installed / binary.name)
        actual = exercise(installed / candidate.name, root / "installed-input", cwd=cwd)
        if actual != expected or list(cwd.iterdir()):
            raise AssertionError(
                "Long-path dispatcher installation changed records or left stray files"
            )
    result["runtime"] = (
        "passed: ASCII, accented, non-Latin and long paths, over "
        + ", ".join(map(str, minimums))
        + " characters"
    )
    return result


def folder_of_length(root: Path, length: int) -> Path:
    """A path under ``root`` that is exactly ``length`` bytes long."""
    folder = os.fsencode(root)
    while (missing := length - len(folder)) > 0:
        # Leave room for a separator and a name after every component.
        size = missing - 1 if missing <= 101 else min(80, missing - 3)
        folder += b"/" + b"x" * size
    if len(folder) != length:
        raise ValueError(f"{root} is too long for a {length}-byte folder")
    return Path(os.fsdecode(folder))


def refuses(executable: Path, *args: object, cwd: Path, reason: bytes) -> None:
    """The tool must report a path the system rejects, not crash or misplace files."""
    result = subprocess.run(
        [str(executable), *map(str, args)],
        cwd=cwd,
        capture_output=True,
        check=False,
        timeout=60,
    )
    if result.returncode != 1 or reason not in result.stderr:
        raise AssertionError(
            f"{executable.name} {args[0]} exited {result.returncode} for a path over the "
            f"system limit: {result.stderr[-300:].decode('utf-8', errors='replace')}"
        )
    if list(cwd.iterdir()):
        raise AssertionError(f"{executable.name}: stray files in its working directory")


def qualify_posix(executable: Path, root: Path) -> dict[str, object]:
    if executable.stem == "wgse-bwa-mem2":
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "native/tests"))
        from test_mem2_index_paths import qualify

        return qualify(executable, root)
    if executable.stem not in {"bwa", "wgse-bwa"}:
        raise ValueError(f"No path qualification for {executable.stem} on this system")
    cwd = root / "cwd"
    cwd.mkdir()
    expected = exercise(executable, root / "baseline", cwd=cwd)
    # The system's limit counts the terminating NUL.
    longest = os.pathconf(root, "PC_PATH_MAX") - 1
    at_limit = longest - len("/custom-prefix.bwt")
    lengths = [length for length in (301, 1101) if length < at_limit] + [at_limit]
    cases = [root / "accent-é", root / "日本_данные"]
    cases += [folder_of_length(root / "long", length) for length in lengths]
    for path in cases:
        if exercise(executable, path, cwd=cwd) != expected:
            raise AssertionError(
                f"{executable.name}: records or indexes changed for a "
                f"{len(os.fsencode(path))}-byte folder"
            )
        if list(cwd.iterdir()):
            raise AssertionError(
                f"{executable.name}: stray files in its working directory"
            )
    # The reference opens, but its index files' paths are over the limit.
    folder = folder_of_length(root / "edge", longest - len("/reference.fa"))
    folder.mkdir(parents=True)
    reference = root / "baseline/reference.fa"
    edge = folder / reference.name
    shutil.copyfile(reference, edge)
    too_long = os.strerror(errno.ENAMETOOLONG).encode()
    refuses(executable, "index", edge, cwd=cwd, reason=too_long)
    prefix = folder_of_length(root, longest + 30)
    refuses(executable, "index", "-p", prefix, reference, cwd=cwd, reason=too_long)
    reads = root / "baseline/reads.fq"
    missing = b"fail to locate the index files"
    refuses(executable, "mem", prefix, reads, cwd=cwd, reason=missing)
    return {
        "tool": executable.name,
        "path_limit": longest,
        "folder_lengths": lengths,
        "runtime": "passed: accented, non-Latin and long paths; paths over the limit refused",
    }


def write_result(result: dict[str, object], executable: Path, path: Path) -> None:
    result["sha256"] = hashlib.sha256(executable.read_bytes()).hexdigest()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument(
        "destination",
        type=Path,
        nargs="?",
        help="Where to write the copy with the path manifest (Windows only)",
    )
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument(
        "--cpu-probe",
        type=Path,
        help="Build-only AVX512BW capability helper (Windows x64)",
    )
    args = parser.parse_args()
    original = args.original.resolve(strict=True)
    if (args.destination is None) != (os.name == "posix"):
        parser.error("Give a destination on Windows only")
    if os.name == "posix":
        with tempfile.TemporaryDirectory(prefix="wgse-paths-") as temporary:
            result = qualify_posix(original, Path(temporary).resolve())
        write_result(result, original, args.result)
        return
    destination = args.destination.absolute()
    if original == destination.resolve():
        parser.error("The destination must be a separate executable")
    before = original.read_bytes()
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(original, destination)
    embed(destination)
    verify_binary_unchanged(before, destination.read_bytes())
    with tempfile.TemporaryDirectory(prefix="wgse-paths-") as temporary:
        result = qualify(
            original, destination, Path(temporary), cpu_probe=args.cpu_probe
        )
    # The ARM64 build is one executable, qualified above, without CPU variants.
    if destination.stem == "bwa-mem2" and platform.machine().upper() != "ARM64":
        variants = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in args.result.parent.glob("bwa-mem2.*.json")
        ]
        if not any(
            str(item.get("runtime", "")).startswith("passed:")
            and (destination.parent / str(item["tool"])).is_file()
            and hashlib.sha256(
                (destination.parent / str(item["tool"])).read_bytes()
            ).hexdigest()
            == item.get("sha256")
            for item in variants
        ):
            raise AssertionError(
                "bwa-mem2 needs a real path qualification of at least one CPU variant"
            )
    result["binary_comparison"] = "passed"
    write_result(result, destination, args.result)


if __name__ == "__main__":
    main()
