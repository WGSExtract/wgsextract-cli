"""Time serial/parallel microarray runs and compare final exports (Linux).

Wrap the whole comparison in an agent-coord run --exclusive-lock bench
--headroom 2 lease sized from a trial run. Inputs must be a real multi-contig
alignment with matching FASTA and target table; omit --region.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import psutil

from wgsextract_cli.commands.dev.benchmark.chip import CONSUMER_FORMATS
from wgsextract_cli.core.paths import absolute_path


def measure(command: list[str], output: Path) -> dict[str, float]:
    output.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    peak_tree_rss = 0
    environment = os.environ.copy()
    source = str(Path(__file__).resolve().parents[1] / "src")
    environment["PYTHONPATH"] = os.pathsep.join(
        part for part in (source, environment.get("PYTHONPATH", "")) if part
    )
    with (
        (output / "stdout.log").open("w", encoding="utf-8", newline="\n") as stdout,
        (output / "stderr.log").open("w", encoding="utf-8", newline="\n") as stderr,
    ):
        process = subprocess.Popen(
            command,
            stdout=stdout,
            stderr=stderr,
            env=environment,
        )
        root = psutil.Process(process.pid)
        while True:
            pid, status, usage = os.wait4(process.pid, os.WNOHANG)
            if pid:
                process.returncode = os.waitstatus_to_exitcode(status)
                break
            rss = 0
            try:
                children = [root, *root.children(recursive=True)]
            except psutil.NoSuchProcess:
                children = []
            for child in children:
                try:
                    rss += child.memory_info().rss
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            peak_tree_rss = max(peak_tree_rss, rss)
            time.sleep(0.1)
        elapsed = time.perf_counter() - started
        if process.returncode:
            raise RuntimeError(
                f"Benchmark command failed ({process.returncode}); see {output}"
            )
    # wait4 includes resource use of children reaped by the command, unlike
    # sampling live process CPU counters, which misses short-lived descendants.
    user, system, rss_kib = usage.ru_utime, usage.ru_stime, usage.ru_maxrss
    return {
        "wall_seconds": elapsed,
        "user_seconds": user,
        "system_seconds": system,
        "cpu_seconds": user + system,
        "peak_process_rss_bytes": rss_kib * 1024,
        "sampled_peak_tree_rss_bytes": float(peak_tree_rss),
    }


def export_hashes(directory: Path) -> dict[str, str]:
    hashes = {}
    for path in sorted(directory.iterdir()):
        if path.suffix not in {
            ".txt",
            ".csv",
            ".bed",
            ".bim",
            ".fam",
            ".geno",
            ".snp",
            ".ind",
            ".zip",
        }:
            continue
        digest = hashlib.sha256()
        if path.suffix == ".zip":
            # A zipped vendor file: hash its contents, not the archive, whose
            # member timestamps differ between otherwise identical runs.
            with zipfile.ZipFile(path) as archive:
                for member in sorted(archive.namelist()):
                    digest.update(member.encode() + b"\0" + archive.read(member))
        else:
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
        hashes[path.name] = digest.hexdigest()
    if not hashes:
        raise ValueError(f"No final exports found in {directory}")
    return hashes


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--ref", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--ref-vcf-tab", type=Path, required=True)
    parser.add_argument("--outdir", type=Path, required=True)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--repeats", type=int, default=1)
    args = parser.parse_args()
    if sys.platform != "linux" or not hasattr(os, "wait4"):
        parser.error("Resource accounting requires Linux wait4")
    if args.repeats < 1 or args.threads < 2:
        parser.error("Use at least one pair and two threads")
    if args.input.suffix.lower() not in {".bam", ".cram"}:
        parser.error("Parallel calling must be measured from a BAM/CRAM alignment")
    for path in (args.input, args.ref, args.config, args.ref_vcf_tab):
        if not path.is_file():
            parser.error(f"Required input is missing: {path}")
    if args.outdir.exists() and (
        not args.outdir.is_dir() or any(args.outdir.iterdir())
    ):
        parser.error("Use a fresh output directory to avoid stale comparisons")
    args.outdir.mkdir(parents=True, exist_ok=True)
    report_path = args.outdir / "parallel-comparison.json"
    formats = ",".join(
        name.lower().replace("23andme_snps_api", "23andme_api")
        for name in CONSUMER_FORMATS
    )
    report: dict[str, object] = {
        "threads": args.threads,
        "repeats": args.repeats,
        "source_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True, encoding="utf-8"
        ).strip(),
        "rss_definition": (
            "wait4 maximum individual-process RSS; sampled sum of live process-tree "
            "RSS every 100ms is also reported (shared pages counted more than once)."
        ),
    }
    results = []
    reference_hashes = None
    for repeat in range(args.repeats):
        for mode in (
            ("serial", "parallel") if repeat % 2 == 0 else ("parallel", "serial")
        ):
            run = args.outdir / f"{repeat + 1}-{mode}"
            command = [
                sys.executable,
                "-m",
                "wgsextract_cli.main",
                "microarray",
                "make",
                "--config",
                str(absolute_path(args.config)),
                "--input",
                str(absolute_path(args.input)),
                "--ref",
                str(absolute_path(args.ref)),
                "--ref-vcf-tab",
                str(absolute_path(args.ref_vcf_tab)),
                "--formats",
                formats,
                "--threads",
                str(args.threads),
                "--outdir",
                str(absolute_path(run / "kit")),
            ]
            command.append("--parallel" if mode == "parallel" else "--no-parallel")
            metrics = measure(command, run)
            if mode == "parallel":
                logs = (run / "stdout.log").read_text(encoding="utf-8") + (
                    run / "stderr.log"
                ).read_text(encoding="utf-8")
                chunks = re.search(r"Merging (\d+) chromosome VCFs", logs)
                if chunks is None or int(chunks[1]) < 2:
                    raise RuntimeError(
                        "The parallel run did not call at least two chromosomes"
                    )
            hashes = export_hashes(run / "kit")
            for name in ("CombinedKit", *CONSUMER_FORMATS):
                # Vendor files are zipped; the CombinedKit stays plain.
                suffix = ".txt" if name == "CombinedKit" else ".zip"
                if not any(path.endswith(f"_{name}{suffix}") for path in hashes):
                    raise RuntimeError(f"Missing requested final export: {name}")
            if reference_hashes is None:
                reference_hashes = hashes
            results.append(
                {
                    "repeat": repeat + 1,
                    "mode": mode,
                    **metrics,
                    "exports": hashes,
                    "byte_identical": hashes == reference_hashes,
                }
            )
            report["runs"] = results
            report["all_byte_identical"] = all(r["byte_identical"] for r in results)
            report_path.write_text(
                json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n"
            )
            print(f"{repeat + 1} {mode}: {json.dumps(metrics)}", flush=True)
    if not report["all_byte_identical"]:
        sys.exit("Serial/parallel final exports differ; do not change defaults.")


if __name__ == "__main__":
    main()
