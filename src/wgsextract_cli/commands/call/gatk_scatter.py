"""Opt-in GATK scattering; process state and assembly can change genotypes."""

__lazy_modules__ = ["psutil"]

import json
import logging
import math
import subprocess
import sys
from collections import deque
from pathlib import Path
from threading import Event

import psutil

from wgsextract_cli.core.alignment.memory import available_memory
from wgsextract_cli.core.execution_context import ContextThreadPoolExecutor
from wgsextract_cli.core.paths import java_local_path
from wgsextract_cli.core.progress import Heartbeat
from wgsextract_cli.core.ref_library.assets import read_fai_lengths
from wgsextract_cli.core.region_selection import selected_intervals
from wgsextract_cli.core.resource_estimates import GATK_WORKER_BYTES
from wgsextract_cli.core.run_log import active_run_log
from wgsextract_cli.core.stop import completed
from wgsextract_cli.core.utils import WGSExtractError, popen
from wgsextract_cli.core.vcf_output import publish_called_vcf

Interval = tuple[str, int, int]
_GATHER_SHARDS = [sys.executable, str(Path(__file__).with_name("_gatk_gather.py"))]


def scatter_intervals(
    reference: str, region: str | None, threads: str
) -> list[list[Interval]]:
    """Disjoint, approximately equal-sized shards in reference dictionary order."""
    lengths = read_fai_lengths(reference)
    if not lengths:
        raise WGSExtractError("GATK --scatter requires a reference FASTA index.")
    try:
        requested = (
            selected_intervals(region, lengths, commas=True, files=False)
            if region
            else {chrom: [(0, length)] for chrom, length in lengths.items()}
        )
    except ValueError as exc:
        raise WGSExtractError(f"Invalid GATK scatter region: {exc}") from exc
    intervals: list[Interval] = [
        (contig, start + 1, end)
        for contig in lengths
        for start, end in requested.get(contig, ())
    ]
    try:
        memory_workers = max(1, available_memory() // GATK_WORKER_BYTES)
    except (OSError, ValueError):
        logging.warning(
            "Available RAM unknown; limiting GATK scattering to one worker."
        )
        memory_workers = 1
    workers = min(int(threads), memory_workers)
    if workers < int(threads):
        logging.warning(
            "Limiting GATK scattering to %s worker(s): allow 6 GiB RAM per worker.",
            workers,
        )
    total = sum(end - start + 1 for _, start, end in intervals)
    if not total:
        raise WGSExtractError("GATK --scatter selected no reference bases.")
    target = math.ceil(total / workers)
    shards: list[list[Interval]] = [[]]
    used = 0
    for contig, start, end in intervals:
        while start <= end:
            if used == target:
                shards.append([])
                used = 0
            stop = min(end, start + target - used - 1)
            shards[-1].append((contig, start, stop))
            used += stop - start + 1
            start = stop + 1
    return shards


def _stop_worker(process: subprocess.Popen[bytes]) -> None:
    """Reap the launcher and its Java children, including on native Windows."""
    try:
        children = psutil.Process(process.pid).children(recursive=True)
    except psutil.Error:
        children = []
    for child in reversed(children):
        try:
            child.terminate()
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(children, timeout=2)
    for child in alive:
        try:
            child.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(alive, timeout=2)
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _run_worker(command: list[str], log: Path, cancelled: Event) -> None:
    if cancelled.is_set():
        return
    with log.open("wb") as stream:
        process = popen(command, stdout=stream, stderr=subprocess.STDOUT)
        try:
            while process.poll() is None:
                if cancelled.wait(0.1):
                    raise WGSExtractError("GATK scattering cancelled.")
            if process.returncode:
                with log.open(encoding="utf-8", errors="replace") as source:
                    tail = "".join(deque(source, maxlen=20)).strip()
                raise WGSExtractError(
                    f"GATK scatter worker failed (exit {process.returncode}):\n{tail}"
                )
        finally:
            if process.poll() is None:
                _stop_worker(process)
            if active_run_log():
                with log.open("rb") as source:
                    while chunk := source.read(65536):
                        logging.debug(
                            "GATK shard %s: %s",
                            log.name,
                            chunk.decode(errors="replace"),
                        )


def scatter_worker_commands(
    command: list[str],
    shards: list[list[Interval]],
    work: Path,
    gatk_tmp: str,
    *,
    is_rgatk: bool = False,
) -> tuple[list[list[str]], list[Path]]:
    """Build per-shard worker argv lists and output part paths."""
    parts: list[Path] = []
    commands: list[list[str]] = []
    for index, intervals in enumerate(shards):
        prefix = f"{index:06d}"
        request = work / f"{prefix}.intervals"
        request.write_text(
            "".join(f"{contig}:{start}-{end}\n" for contig, start, end in intervals),
            encoding="utf-8",
            newline="\n",
        )
        part = work / f"{prefix}.vcf.gz"
        parts.append(part)
        temporary = Path(gatk_tmp, prefix)
        temporary.mkdir()
        if is_rgatk:
            # rgatk invoked as `rgatk` requires the tool name directly after argv[0]
            # (no leading --java-options) and uses --RGATK_THREADS 1 per shard for a
            # strict scatter thread budget.
            worker_cmd = [
                *command,
                "--RGATK_THREADS",
                "1",
                "--tmp-dir",
                java_local_path(temporary),
                "-L",
                java_local_path(request),
                "-O",
                java_local_path(part),
            ]
        else:
            worker_cmd = [
                command[0],
                "--java-options",
                "-Xmx4g -XX:ActiveProcessorCount=1 -XX:ParallelGCThreads=1 "
                "-XX:ConcGCThreads=1",
                *command[1:],
                "--native-pair-hmm-threads",
                "1",
                "--tmp-dir",
                java_local_path(temporary),
                "-L",
                java_local_path(request),
                "-O",
                java_local_path(part),
            ]
        commands.append(worker_cmd)
    return commands, parts


def call_scattered(
    command: list[str],
    shards: list[list[Interval]],
    output: str,
    work: Path,
    gatk_tmp: str,
    *,
    is_rgatk: bool = False,
) -> None:
    """Gather only after every worker succeeds; preserve an existing final VCF."""
    cancelled = Event()
    commands, parts = scatter_worker_commands(
        command, shards, work, gatk_tmp, is_rgatk=is_rgatk
    )
    logging.warning(
        "GATK scattering can change annotations and genotypes, including away "
        "from interval boundaries; it is opt-in."
    )
    if is_rgatk:
        logging.info("Calling %s rgatk shards with one CPU each.", len(shards))
    else:
        logging.info(
            "Calling %s GATK shards with one CPU and a 4 GiB heap each.", len(shards)
        )
    logging.debug("GATK scatter intervals: %s", shards)
    with (
        ContextThreadPoolExecutor(max_workers=len(shards)) as pool,
        Heartbeat(
            "GATK scatter", len(shards), "shards", step="gatk/scatter"
        ) as progress,
    ):
        futures = [
            pool.submit(_run_worker, cmd, work / f"{index:06d}.log", cancelled)
            for index, cmd in enumerate(commands)
        ]
        try:
            for future in completed(futures):
                future.result()
                progress.advance()
                progress.report()
        except BaseException:
            cancelled.set()
            for future in futures:
                future.cancel()
            raise
    # GATK emits any variant overlapping -L; stream only records whose POS
    # belongs to each shard directly into publication so mid-contig boundary
    # indels are neither duplicated nor materialized as a second shard copy.
    gather_plan = work / "gather.json"
    gather_plan.write_text(
        json.dumps(
            [
                {"part": str(part), "intervals": intervals}
                for part, intervals in zip(parts, shards, strict=True)
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    publish_called_vcf(output, stages=([*_GATHER_SHARDS, str(gather_plan)],))
