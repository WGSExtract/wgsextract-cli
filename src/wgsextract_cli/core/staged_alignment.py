"""Compressed, resumable BWA/duplicate-marking phases sized independently."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unicodedata
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, BinaryIO

from wgsextract_cli.core import stop
from wgsextract_cli.core._resource_budget import samtools_thread_args
from wgsextract_cli.core.alignment.fastq import (
    discarded_read_count,
    warn_discarded_reads,
)
from wgsextract_cli.core.alignment.profiles import (
    OUTPUT_PROFILES,
    output_profile_options,
)
from wgsextract_cli.core.alignment.samtools_commands import (
    check_samtools_merge_fds,
    indexed_output,
    parse_memory,
    samtools_merge_budget,
    samtools_sort_resources,
)
from wgsextract_cli.core.atomic_output import recover_atomic_output
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.execution_context import context_thread
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.native_aligners import COMPACT_MEM3
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.pipeline_status import wait_for_pipeline
from wgsextract_cli.core.process_registry import (
    ProcessRegistry,
    managed_process,
    proc_registry,
    wait_for_process,
)
from wgsextract_cli.core.results import current_result, fingerprint, warn
from wgsextract_cli.core.step_identity import file_identity
from wgsextract_cli.core.temp_directory import configured_temp_directory
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import WGSExtractError, run_command, run_pipeline

GIB = 1024**3
_FAN_IN = 64


def safety_reserve(reads: int | None) -> int:
    return int(min(25 * GIB, max(64 * 1024**2, (reads or 680_000_000) * 64)) * 1.08)


def _sync_directory(path: Path) -> None:
    if sys.platform != "win32":
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _sync_file(path: Path) -> None:
    # Windows _commit requires a descriptor opened with write access.
    with path.open("r+b") as stream:
        os.fsync(stream.fileno())


def _save(path: Path, value: Any) -> None:
    staged = path.with_suffix(".new")
    with staged.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    staged.replace(path)
    _sync_directory(path.parent)


def _identity(path: Path) -> dict[str, Any]:
    value = fingerprint(path)
    if value is None:
        raise WGSExtractError(f"Cannot fingerprint staged input {path}")
    return {"bytes": path.stat().st_size, "fingerprint": value}


def _index_identity(path: Path) -> dict[str, Any]:
    identity = file_identity(path)
    if identity["fingerprint"] is None:
        raise WGSExtractError(f"Cannot fingerprint staged index {path}")
    if identity["digest"]["strength"] == "full":
        return {"bytes": identity["size"], "fingerprint": identity["fingerprint"]}
    info = path.stat()
    # Large sidecars are checked without a full read. On POSIX, ctime also
    # detects edits that preserve mtime; on Windows it is creation time.
    return {
        **identity,
        "device": info.st_dev,
        "inode": info.st_ino,
        "ctime_ns": info.st_ctime_ns,
    }


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _part_path(workspace: Path, name: str) -> Path:
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts:
        raise WGSExtractError("Invalid staged checkpoint path")
    path = workspace / relative
    if not path.resolve().is_relative_to(workspace.resolve()):
        raise WGSExtractError("Staged checkpoint escapes its workspace")
    return path


def _remember_rg(line: bytes) -> bytes:
    if b"\tzI:" in line or b"\tPG:" in line:
        raise WGSExtractError("Staged BWA output has an unexpected zI/PG auxiliary tag")
    start = line.find(b"\tRG:")
    position = line.count(b"\t", 0, start) - 10 if start >= 0 else -1
    return line[:-1] + b"\tzI:i:" + str(position).encode() + b"\n"


def _restore_rg(line: bytes) -> bytes:
    marker = line.find(b"\tzI:i:")
    if marker < 0:
        raise WGSExtractError("Staged checkpoint is missing its RG-order marker")
    end = line.find(b"\t", marker + 1)
    end = len(line) - 1 if end < 0 else end
    position = int(line[marker + 6 : end])
    line = line[:marker] + line[end:]
    start = line.find(b"\tRG:")
    if position < 0:
        if start >= 0:
            raise WGSExtractError("Merge added an unexpected RG tag")
        return line
    if start < 0:
        raise WGSExtractError("Merge lost an RG tag")
    end = line.find(b"\t", start + 1)
    end = len(line) - 1 if end < 0 else end
    rg = line[start:end]
    remaining = line[:start] + line[end:]
    fields = remaining.split(b"\t", 11 + position)
    if len(fields) < 11 + position:
        raise WGSExtractError("Invalid staged RG-order marker")
    if len(fields) == 11 + position:
        return remaining[:-1] + rg + b"\n"
    return b"\t".join(fields[:-1]) + rg + b"\t" + fields[-1]


def workspace_path(out_path: str) -> Path:
    configured = configured_temp_directory()
    parent = Path(configured) if configured else Path(out_path).parent
    # The command's private run folder is removed on exit; checkpoints are siblings.
    if parent.name.startswith(".wgse_run_"):
        parent = parent.parent
    key = hashlib.sha256(str(Path(out_path).resolve()).encode()).hexdigest()[:16]
    return parent / f".{Path(out_path).name}.staged-{key}"


def compact_checkpoint_memory(workspace: Path) -> str | None:
    """The sort memory saved with an unfinished compact bwa-mem3 mapping."""
    try:
        saved = json.loads((workspace / "alignment.json").read_text(encoding="utf-8"))
        if saved["mapper"] == COMPACT_MEM3:
            return str(saved["contract"]["memory"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _private_directory(path: Path) -> None:
    if path.is_symlink():
        raise WGSExtractError(f"Staged workspace must not be a symbolic link: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if sys.platform != "win32":
        info = path.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise WGSExtractError(
                "Staged workspace must be owned by this user with mode 0700"
            )


@contextmanager
def staged_output_directory(output: Path) -> Iterator[Path]:
    """Keep disposable output on the destination volume, separate from checkpoints."""
    name = unicodedata.normalize("NFC", output.name.casefold())
    key = hashlib.sha256(os.fsencode(name)).hexdigest()[:32]
    directory = output.parent / f".wgse_staged_output-{key}"
    with exclusive_lock(directory, timeout=0):
        _private_directory(directory)
        for attempt in directory.glob("attempt-*"):
            if attempt.is_dir() and not attempt.is_symlink():
                try:
                    original = json.loads(
                        (attempt / "destination").read_text(encoding="ascii")
                    )
                except FileNotFoundError:
                    continue
                if (
                    not isinstance(original, str)
                    or not original
                    or Path(original).name != original
                    or unicodedata.normalize("NFC", original.casefold()) != name
                ):
                    raise WGSExtractError(
                        f"Invalid staged output destination in {attempt}"
                    )
                recover_atomic_output(output.with_name(original), attempt)
        # A killed parent may have left an encoder writing its old attempt.
        # Never reuse the old filename, even after reclaiming its disk space.
        shutil.rmtree(directory)
        _private_directory(directory)
        try:
            with tempfile.TemporaryDirectory(dir=directory, prefix="attempt-") as work:
                attempt = Path(work)
                _save(attempt / "destination", output.name)
                yield attempt
        finally:
            directory.rmdir()


def _worker_lock(workspace: Path) -> Path:
    return workspace.with_name(workspace.name + "-worker")


def _worker_ticket_path(workspace: Path) -> Path:
    return workspace / "worker-ticket"


def discard_partial_mapping(workspace: Path) -> None:
    """Retire only our unfinished mapping when execution switches to the CPU."""
    partial = workspace / "unsorted.partial.bam"
    if workspace.is_symlink() or not partial.is_file():
        return
    with exclusive_lock(_worker_lock(workspace), timeout=0):
        _private_directory(workspace)
        if any(
            (workspace / name).exists() for name in ("alignment.json", "parts.json")
        ):
            raise WGSExtractError(
                f"Staged work appeared in {workspace}; rerun to resume it."
            )
        ticket = _worker_ticket_path(workspace)
        try:
            for path in (ticket, partial):
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    return
                if sys.platform != "win32" and info.st_uid != os.getuid():
                    return
            with ticket.open("rb") as handle:
                marker = handle.read(33)
            if len(marker) == 32 and all(ch in b"0123456789abcdef" for ch in marker):
                partial.unlink()
        except FileNotFoundError:
            return


def _contract(
    commands: Sequence[Sequence[object]], memory: str, chunks: int
) -> dict[str, Any]:
    normalized = []
    for command in commands:
        args: list[Any] = []
        stage = tuple(command[:2])
        for index, argument in enumerate(command):
            value = str(argument)
            preceding = command[index - 1] if index else None
            path = None
            if not index:
                executable = shutil.which(expand_path(value))
                path = Path(executable) if executable else None
            elif (stage, preceding) in (
                (("samtools", "collate"), "-T"),
                (("samtools", "fastq"), "-0"),
            ):
                value = "<extraction-scratch>"
            elif isinstance(argument, Path):
                path = Path(expand_path(argument))
            # Recreated temporary FASTQs have new paths but the same content.
            args.append(
                _identity(path) if path is not None and path.is_file() else value
            )
        normalized.append(args)
    return {"commands": normalized, "memory": memory, "chunk_records": chunks}


@contextmanager
def _disk_guard(paths: Sequence[Path], reads: int | None) -> Iterator[threading.Event]:
    limit = safety_reserve(reads)
    cancelled = threading.Event()
    finished = threading.Event()
    minimum = [min(shutil.disk_usage(path).free for path in paths)]
    if minimum[0] < limit:
        raise WGSExtractError(
            "Not enough free disk for staged alignment's safety reserve"
        )

    def watch() -> None:
        while not finished.wait(1):
            try:
                free = min(shutil.disk_usage(path).free for path in paths)
                minimum[0] = min(minimum[0], free)
                if free < limit:
                    cancelled.set()
                    return
            except OSError:
                cancelled.set()
                return

    thread = context_thread(target=watch, daemon=True)
    thread.start()
    try:
        yield cancelled
    except WGSExtractError as error:
        if cancelled.is_set():
            raise WGSExtractError(
                "Staged alignment stopped to preserve free disk"
            ) from error
        raise
    finally:
        finished.set()
        thread.join()
        current_result().add_metrics(staged_alignment_minimum_free_bytes=minimum[0])


def run_staged_alignment(
    commands: Sequence[Sequence[object]],
    out_path: str,
    staged_output: str,
    *,
    memory: str,
    fmt: str,
    ref: str,
    index_suffixes: Sequence[str],
    threads: str = "1",
    compression_threads: str | None = None,
    retire_fastqs: Sequence[str] = (),
    read_length: float | None = None,
    expected_reads: int | None = None,
    chunk_records: int | None = None,
    output_profile: str = "default",
    dense_sa: Path | None = None,
    discarded_fastq: Path | None = None,
    before_write: Callable[[], None] | None = None,
) -> Path:
    """Keep validated stages on failure. Use Path operands for command input files."""
    workspace = workspace_path(out_path)
    _private_directory(workspace)
    mapper = Path(str(commands[-1][0])).name if commands else ""
    backend = "CPU" if mapper == COMPACT_MEM3 else "Metal"
    amount, unit = parse_memory(memory)
    size = int(amount * (GIB if unit == "G" else 1024**2))
    chunks = chunk_records or max(
        1,
        int(
            2_000_000
            * min(size, 2 * GIB)
            / (2 * GIB)
            * min(1, 150 / (read_length or 150))
        ),
    )
    contract = _contract(commands, memory, chunks)
    contract["threads"] = threads
    compression_threads = compression_threads or threads
    contract["compression_threads"] = compression_threads
    contract["streamed_fastq"] = discarded_fastq is not None
    indexes = [Path(ref + suffix) for suffix in index_suffixes]
    if dense_sa is not None:
        indexes.append(dense_sa)
    contract["indexes"] = {
        str(path): _index_identity(path) for path in indexes if path.is_file()
    }
    state = workspace / "alignment.json"
    raw = workspace / "unsorted.bam"
    manifest_path = workspace / "parts.json"
    samtools = get_tool_path("samtools")
    samblaster = get_tool_path("samblaster")
    if not samtools or not samblaster:
        raise WGSExtractError(
            "Staged alignment requires installed samtools and samblaster"
        )
    with exclusive_lock(_worker_lock(workspace), timeout=0):
        ticket = uuid.uuid4().hex
        _worker_ticket_path(workspace).write_text(
            ticket, encoding="ascii", newline="\n"
        )
    worker = [
        sys.executable,
        "-m",
        "wgsextract_cli.core.staged_alignment",
        "--threads",
        threads,
        "--compression-threads",
        compression_threads,
        "--worker-ticket",
        ticket,
    ]
    try:
        with _disk_guard(
            [workspace.parent, Path(out_path).parent], expected_reads
        ) as cancel:
            previous = json.loads(state.read_text(encoding="utf-8")) if state.exists() else None  # fmt: skip
            if previous and previous["contract"] != contract:
                raise WGSExtractError(
                    f"Staged checkpoint inputs/settings changed; remove {workspace} to discard it"
                )
            manifest = (
                json.loads(manifest_path.read_text(encoding="utf-8"))
                if manifest_path.exists()
                else None
            )
            complete = bool(manifest and manifest.get("complete"))
            if complete and previous is None:
                raise WGSExtractError("Staged checkpoint has no alignment contract")
            discarded = previous["discarded_reads"] if previous else 0
            if complete:
                assert manifest is not None
                check_samtools_merge_fds(min(len(manifest["parts"]), 2))
            else:
                samtools_sort_resources(threads, memory, input_bytes=None)
            if before_write is not None:
                before_write()
            if not complete:
                if previous:
                    if _identity(raw) != previous["output"]:
                        raise WGSExtractError("Staged alignment checkpoint changed")
                else:
                    partial = workspace / "unsorted.partial.bam"
                    partial.unlink(missing_ok=True)
                    run_pipeline(
                        [
                            *commands,
                            [
                                samtools,
                                "view",
                                "-@",
                                compression_threads,
                                "-b",
                                "--output-fmt-option",
                                "level=1",
                                "--no-PG",
                                "-o",
                                partial,
                                "-",
                            ],
                        ],
                        description=f"Staged {backend} alignment",
                        cancel_event=cancel,
                        stderr_dir=workspace,
                        heartbeat=True,
                        expected_reads=expected_reads,
                    )
                    run_command([samtools, "quickcheck", "-v", partial])
                    discarded = discarded_read_count(discarded_fastq)
                    _sync_file(partial)
                    partial.replace(raw)
                    _save(
                        state,
                        {
                            "contract": contract,
                            "mapper": mapper,
                            "output": _identity(raw),
                            "discarded_reads": discarded,
                        },
                    )
            warn_discarded_reads(discarded)
            for path in retire_fastqs:
                Path(path).unlink(missing_ok=True)
            if not complete:
                run_pipeline(
                    [
                        [
                            samtools,
                            "view",
                            *samtools_thread_args(compression_threads),
                            "-h",
                            "--no-PG",
                            raw,
                        ],
                        [samblaster],
                        [
                            *worker,
                            "mark",
                            "--workspace",
                            workspace,
                            "--samtools",
                            samtools,
                            "--memory",
                            memory,
                            "--chunk-records",
                            chunks,
                        ],
                    ],
                    description="Staged duplicate marking/sorting",
                    cancel_event=cancel,
                    stderr_dir=workspace,
                    heartbeat=True,
                )
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest["complete"] = True
                _save(manifest_path, manifest)
                raw.unlink()
            assert manifest is not None
            if complete:
                for part in manifest["parts"]:
                    if _digest(_part_path(workspace, part["name"])) != part["sha256"]:
                        raise WGSExtractError("Staged sorted checkpoint changed")
            run_pipeline(
                [
                    [
                        *worker,
                        "merge",
                        "--workspace",
                        workspace,
                        "--samtools",
                        samtools,
                        "--output",
                        staged_output,
                        "--format",
                        fmt,
                        "--reference",
                        ref,
                        "--output-profile",
                        output_profile,
                    ]
                ],
                description="Staged merge",
                cancel_event=cancel,
                stderr_dir=workspace,
                heartbeat=True,
            )
            current_result().add_metrics(
                alignment_mode=f"staged_{backend.lower()}",
                staged_alignment_checkpoint="compressed_bam",
                staged_alignment_chunk_records=chunks,
                staged_alignment_compression_level=3,
            )
        return workspace
    except BaseException:
        warn(
            "staged_alignment_retained",
            f"Staged checkpoints retained in {workspace}; rerun unchanged inputs to resume.",
            workspace=str(workspace),
        )
        raise


def _checkpoint(cancel_event: threading.Event | None) -> Callable[[], None]:
    if cancel_event is None:
        return stop.checkpoint

    def check() -> None:
        stop.checkpoint()
        if cancel_event.is_set():
            raise KeyboardInterrupt

    return check


def _mark(
    options: argparse.Namespace,
    *,
    input_stream: BinaryIO | None = None,
    cancel_event: threading.Event | None = None,
    registry: ProcessRegistry | None = None,
) -> None:
    samtools = _tool_command_parts(options.samtools)
    threads, memory = samtools_sort_resources(
        options.threads, options.memory, input_bytes=None
    )
    workspace: Path = options.workspace
    parts_dir = workspace / "parts"
    if parts_dir.is_symlink():
        raise WGSExtractError("Staged parts folder must not be a symbolic link")
    parts_dir.mkdir(exist_ok=True)
    for old in parts_dir.glob("*.bam"):
        old.unlink()
    manifest: dict[str, Any] = {
        "schema": 1,
        "complete": False,
        "records": 0,
        "parts": [],
    }
    header: list[bytes] = []
    in_header = True
    writer: subprocess.Popen[bytes] | None = None
    path = parts_dir / "000000.bam"
    count = 0

    def seal() -> None:
        assert writer is not None and writer.stdin is not None
        writer.stdin.close()
        if wait_for_process(writer, checkpoint=_checkpoint(cancel_event)):
            raise WGSExtractError("Staged chunk sorter failed")
        _run_staged_tool(
            [*samtools, "quickcheck", "-v", str(path)],
            cancel_event,
            registry=registry,
        )
        _sync_file(path)
        _sync_directory(parts_dir)
        manifest["parts"].append(
            {
                "name": str(path.relative_to(workspace)),
                "bytes": path.stat().st_size,
                "records": count,
                "sha256": _digest(path),
            }
        )
        manifest["records"] += count
        _save(workspace / "parts.json", manifest)
        print(
            f"Staged checkpoint: {manifest['records']:,} records",
            file=sys.stderr,
            flush=True,
        )

    # Keep stdin on an outer worker-lifetime ExitStack so per-chunk `chunk.close()`
    # only tears down the finished chunk's sorter without closing stdin.
    with ExitStack() as worker_resources, ExitStack() as chunk:
        stream = (
            input_stream
            if input_stream is not None
            else worker_resources.enter_context(
                os.fdopen(os.dup(sys.stdin.fileno()), "rb")
            )
        )
        for line in stream:
            if stop.requested() or (cancel_event is not None and cancel_event.is_set()):
                raise KeyboardInterrupt
            if in_header and line.startswith(b"@"):
                header.append(line)
                continue
            in_header = False
            if writer is None:
                path = parts_dir / f"{len(manifest['parts']):06d}.bam"
                writer = chunk.enter_context(
                    managed_process(
                        [
                            *samtools,
                            "sort",
                            "-@",
                            threads,
                            "-m",
                            memory,
                            "-l",
                            "3",
                            "--no-PG",
                            "-T",
                            str(workspace / "chunk"),
                            "-o",
                            str(path),
                            "-",
                        ],
                        stdin=subprocess.PIPE,
                        new_group=False,
                        registry=registry,
                    )
                )
                assert writer.stdin is not None
                writer.stdin.writelines(header)
                count = 0
            assert writer.stdin is not None
            writer.stdin.write(_remember_rg(line))
            count += 1
            if count == options.chunk_records:
                seal()
                chunk.close()
                writer = None
        if writer is not None:
            seal()
        if not manifest["parts"]:
            raise WGSExtractError("No records reached staged postprocessing")


def _run_staged_tool(
    command: list[str],
    cancel_event: threading.Event | None = None,
    *,
    registry: ProcessRegistry | None = None,
) -> None:
    with managed_process(
        command, new_group=False, registry=registry, stdin=subprocess.DEVNULL
    ) as proc:
        code = wait_for_process(proc, checkpoint=_checkpoint(cancel_event))
        if code:
            raise subprocess.CalledProcessError(code, command)


def _merge(
    options: argparse.Namespace,
    *,
    cancel_event: threading.Event | None = None,
    registry: ProcessRegistry | None = None,
) -> None:
    samtools = _tool_command_parts(options.samtools)
    workspace: Path = options.workspace
    manifest_path = workspace / "parts.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    parts = manifest["parts"]
    for part in parts:
        _part_path(workspace, part["name"])
    referenced = {part["name"] for part in parts}
    for stale in workspace.glob("merge-*.bam"):
        if stale.name not in referenced:
            stale.unlink()
    fan_in = _FAN_IN
    if (budget := samtools_merge_budget()) is not None:
        check_samtools_merge_fds(min(len(parts), 2))
        fan_in = min(fan_in, budget)
    while len(parts) > fan_in:
        replacement = []
        for start in range(0, len(parts), fan_in):
            group = parts[start : start + fan_in]
            target = workspace / f"merge-{uuid.uuid4().hex}.bam"
            listing = workspace / "merge.list"
            listing.write_text(
                "".join(str(workspace / p["name"]) + "\n" for p in group),
                encoding="utf-8",
                newline="\n",
            )
            _run_staged_tool(
                [
                    *samtools,
                    "merge",
                    "-c",
                    "-p",
                    "--no-PG",
                    "-@",
                    options.compression_threads,
                    "-l",
                    "3",
                    "-o",
                    str(target),
                    "-b",
                    str(listing),
                ],
                cancel_event,
                registry=registry,
            )
            _sync_file(target)
            part = {
                "name": target.name,
                "bytes": target.stat().st_size,
                "records": sum(p["records"] for p in group),
                "sha256": _digest(target),
            }
            replacement.append(part)
            manifest["parts"] = [*replacement, *parts[start + len(group) :]]
            _save(manifest_path, manifest)
            for old in group:
                (workspace / old["name"]).unlink()
        parts = replacement
    listing = workspace / "merge.list"
    listing.write_text(
        "".join(str(workspace / p["name"]) + "\n" for p in parts),
        encoding="utf-8",
        newline="\n",
    )
    encoding = (
        ["-O", "BAM,level=3"]
        if options.format == "BAM"
        else [
            "-O",
            "CRAM",
            "--reference",
            options.reference,
            *output_profile_options(options.output_profile),
        ]
    )
    # Keep POSIX tools in this worker's group so the outer pipeline can
    # still kill the entire stage if the worker itself does not respond.
    with (
        managed_process(
            [
                *samtools,
                "merge",
                "-c",
                "-p",
                "--no-PG",
                "-@",
                options.threads,
                "-O",
                "SAM",
                "-o",
                "-",
                "-b",
                str(listing),
            ],
            new_group=False,
            registry=registry,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
        ) as merger,
        managed_process(
            [
                *samtools,
                "view",
                "--no-PG",
                "-@",
                options.compression_threads,
                *encoding,
                "--write-index",
                "-o",
                indexed_output(options.output),
                "-",
            ],
            new_group=False,
            registry=registry,
            stdin=subprocess.PIPE,
        ) as encoder,
    ):
        assert merger.stdout is not None and encoder.stdin is not None
        in_header = True
        for line in merger.stdout:
            if stop.requested() or (cancel_event is not None and cancel_event.is_set()):
                raise KeyboardInterrupt
            if in_header and line.startswith(b"@"):
                encoder.stdin.write(line)
                continue
            in_header = False
            encoder.stdin.write(_restore_rg(line))
        encoder.stdin.close()
        merger.stdout.close()
        statuses = wait_for_pipeline(
            [merger, encoder], cancel_event, "Staged merge/encoding", fail_fast=True
        )
        if any(code != 0 for code in statuses.codes):
            raise WGSExtractError("Staged merge/encoding failed")


def _parse_worker_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("mark", "merge"))
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--worker-ticket")
    parser.add_argument("--samtools", required=True)
    parser.add_argument("--memory", default="2G")
    parser.add_argument("--threads", default="1")
    parser.add_argument("--compression-threads")
    parser.add_argument("--chunk-records", type=int, default=2_000_000)
    parser.add_argument("--output")
    parser.add_argument("--format", choices=("BAM", "CRAM"), default="BAM")
    parser.add_argument("--reference")
    parser.add_argument("--output-profile", choices=OUTPUT_PROFILES, default="default")
    options = parser.parse_args(argv)
    options.compression_threads = options.compression_threads or options.threads
    return options


def _run_worker_action(
    options: argparse.Namespace,
    *,
    input_fd: int | None = None,
    cancel_event: threading.Event | None = None,
    registry: ProcessRegistry | None = None,
) -> None:
    # Take deterministic ownership of any caller-supplied input FD before lock,
    # ticket, or symlink checks so early rejection never leaks an open pipe.
    with ExitStack() as resources:
        input_stream = (
            resources.enter_context(os.fdopen(input_fd, "rb"))
            if input_fd is not None
            else None
        )
        # A stopped worker may still be unwinding I/O after the main
        # thread's bounded join. Keep ownership with the writer.
        with exclusive_lock(_worker_lock(options.workspace), timeout=0):
            if options.worker_ticket and (
                not (ticket := _worker_ticket_path(options.workspace)).is_file()
                or ticket.read_text(encoding="ascii") != options.worker_ticket
            ):
                raise WGSExtractError(
                    "Staged checkpoint ownership changed; the worker cannot resume."
                )
            if options.action == "mark":
                _mark(
                    options,
                    input_stream=input_stream,
                    cancel_event=cancel_event,
                    registry=registry,
                )
            else:
                _merge(options, cancel_event=cancel_event, registry=registry)


def main() -> None:
    options = _parse_worker_args()

    with stop.signal_handlers():
        try:
            stop.wait_for_io(
                lambda: _run_worker_action(options), unblock=proc_registry.cancel
            )
        except KeyboardInterrupt:
            if stop.signum is not None:
                raise SystemExit(128 + stop.signum) from None
            raise
        finally:
            proc_registry.accept_new()


if __name__ == "__main__":
    main()
