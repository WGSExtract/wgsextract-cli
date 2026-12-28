"""FASTQ mode of ``reads merge``, and ``reads split``: one sample's FASTQs by lane, run and mate.

Vendors deliver a sample as many files (one pair per lane, as Nucleus does, or
per sequencing run), as one interleaved file, or, at worst, as one file mixing
runs (a WGS and an exome run, even two samples). Merge joins the pieces;
split takes them apart by each read's own name."""

from __future__ import annotations

import logging
import subprocess
import tempfile
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from typing import IO

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.reads import ReadsMergeParams, ReadsSplitParams
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.fastq_reads import (
    FastqFile,
    fastq_family,
    fastq_records,
    open_fastq,
    read_origin,
    sample_fastqs,
)
from wgsextract_cli.core.resource_policy import get_resource_threads
from wgsextract_cli.core.results import current_result, human_output, warn
from wgsextract_cli.core.temp_directory import move_file
from wgsextract_cli.core.utils import UsageError, WGSExtractError, popen
from wgsextract_cli.core.variant_files import verify_paths_exist

_CHUNK = 1 << 20


class _BgzfWriter:
    """A BGZF file written through ``bgzip`` as bytes arrive; counts lines."""

    def __init__(self, path: Path, threads: str) -> None:
        self.path = path
        self.lines = 0
        self._file = open(path, "wb")
        try:
            self._proc = popen(
                ["bgzip", "-c", "-@", threads],
                stdin=subprocess.PIPE,
                stdout=self._file,
                stderr=subprocess.PIPE,
            )
        except BaseException:
            self._file.close()
            raise
        assert self._proc.stdin is not None
        self._stdin: IO[bytes] = self._proc.stdin

    def write(self, data: bytes) -> None:
        self.lines += data.count(b"\n")
        self._stdin.write(data)

    def close(self) -> None:
        close_error: OSError | None = None
        try:
            try:
                self._stdin.close()
            except OSError as exc:
                close_error = exc  # Collect the compressor diagnostic first.
            error = self._proc.stderr.read() if self._proc.stderr else b""
            code = self._proc.wait()
            if code != 0:
                raise WGSExtractError(
                    f"bgzip failed writing {self.path.name}: {error.decode(errors='replace')}"
                )
            if close_error is not None:
                raise close_error
        finally:
            if self._proc.poll() is None:
                self._proc.kill()
            self._proc.wait()
            if self._proc.stderr:
                self._proc.stderr.close()
            self._file.close()

    @property
    def reads(self) -> int:
        return self.lines // 4


def _copy_text(path: Path, writer: _BgzfWriter) -> None:
    """Stream a FASTQ's decompressed bytes into ``writer``."""

    def copy(stream: IO[bytes]) -> None:
        needs_lf = False
        while chunk := stream.read(_CHUNK):
            writer.write(chunk)
            needs_lf = not chunk.endswith(b"\n")
        if needs_lf:
            writer.write(b"\n")

    with open(path, "rb") as stream:
        if stream.read(2) != b"\x1f\x8b":
            stream.seek(0)
            copy(stream)
            return
    proc = popen(["bgzip", "-dc", str(path)], stdout=subprocess.PIPE)
    assert proc.stdout is not None
    try:
        copy(proc.stdout)
    except BaseException:
        if proc.poll() is None:
            proc.kill()
        raise
    finally:
        proc.stdout.close()
        proc.wait()
    if proc.returncode != 0:
        raise WGSExtractError(f"Could not decompress {path.name}.")


def _pair_name(header: str) -> str:
    """A read's name without its mate: the part before any comment or /1 /2."""
    name = header[1:].split(None, 1)[0] if header.strip() else ""
    return name[:-2] if name.endswith(("/1", "/2")) else name


@dataclass
class _Output:
    name: str
    role: str
    files: list[FastqFile]
    mate: int | None = None


def _outdir(params: ReadsMergeParams | ReadsSplitParams) -> Path:
    source = (
        params.fastq_input if isinstance(params, ReadsMergeParams) else params.input
    )
    assert source is not None
    folder = (
        Path(params.outdir).expanduser()
        if params.outdir
        else source.expanduser().parent
    )
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _order(files: list[FastqFile]) -> list[FastqFile]:
    return sorted(files, key=lambda f: (f.run or "", f.lane or 0, f.chunk, f.path.name))


def _plan_merge(
    params: ReadsMergeParams, files: list[FastqFile]
) -> list[list[_Output]]:
    """The outputs, grouped as written together (a pair, or one file)."""
    if not any(f.mate == 2 for f in files) and all(f.name_mate is None for f in files):
        files = [replace(f, mate=None) for f in files]
    runs = {f.run for f in files}
    lanes = {f.lane for f in files}
    groups: dict[tuple[str | None, int | None], list[FastqFile]] = defaultdict(list)
    for f in files:
        groups[
            (
                None if params.merge_runs else f.run,
                None if params.merge_lanes else f.lane,
            )
        ].append(f)
    family = files[0].family
    plans = []
    for (run, lane), members in sorted(
        groups.items(), key=lambda item: (item[0][0] or "", item[0][1] or 0)
    ):
        base = family
        if run is not None and len(runs) > 1:
            base += f"_{run}"
        if lane is not None and len(lanes) > 1:
            base += f"_L{lane:03d}"
        mates = {f.mate for f in members}
        if mates == {None}:
            if params.interleave:
                raise UsageError(
                    f"{family}'s reads are single-end: there are no pairs to interleave."
                )
            plans.append([_Output(f"{base}.fastq.gz", "fastq", _order(members))])
            continue
        if mates in ({1}, {2}):
            missing = 2 if mates == {1} else 1
            raise UsageError(
                f"{base} has no read {missing} files beside "
                + ", ".join(f.path.name for f in members)
                + "."
            )
        if None in mates or mates != {1, 2}:
            raise UsageError(
                f"Can't tell read 1 from read 2 in every file of {family}: "
                + ", ".join(f.path.name for f in members)
            )
        r1 = _order([f for f in members if f.mate == 1])
        r2 = _order([f for f in members if f.mate == 2])
        if [(f.run, f.lane, f.chunk) for f in r1] != [
            (f.run, f.lane, f.chunk) for f in r2
        ]:
            raise UsageError(
                f"The read 1 and read 2 files of {base} don't match up: "
                f"{[f.path.name for f in r1]} against {[f.path.name for f in r2]}."
            )
        if params.interleave:
            plans.append(
                [_Output(f"{base}_interleaved.fastq.gz", "fastq_interleaved", r1 + r2)]
            )
        else:
            plans.append(
                [
                    _Output(f"{base}_R1.fastq.gz", "fastq_r1", r1, 1),
                    _Output(f"{base}_R2.fastq.gz", "fastq_r2", r2, 2),
                ]
            )
    return plans


def run_merge(params: ReadsMergeParams) -> None:
    verify_dependencies(["bgzip"])
    seed = params.fastq_input
    if seed is None:
        raise UsageError("FASTQ merge requires --input or a FASTQ file.")
    named_paths = (
        {"--input": str(params.input)}
        if params.input is not None
        else {f"input {i}": str(path) for i, path in enumerate(params.inputs, 1)}
    )
    verify_paths_exist(named_paths)
    seed = seed.expanduser()
    files = sample_fastqs(seed)
    if params.inputs:
        discovered = {f.path.resolve() for f in files}
        missing = [
            path.name
            for path in params.inputs
            if path.expanduser().resolve() not in discovered
        ]
        if missing:
            raise UsageError(
                "Named FASTQ input(s) are not part of the discovered sample set for "
                f"{seed.name}: {', '.join(missing)}."
            )
    plans = _plan_merge(params, files)
    if not params.interleave and all(len(o.files) == 1 for plan in plans for o in plan):
        raise UsageError(
            f"Nothing to merge: {fastq_family(seed)} has one file per mate"
            + (" and lane" if not params.merge_lanes else "")
            + (" and run" if not params.merge_runs else "")
            + "."
        )
    threads = get_resource_threads(params.threads, stage="compression")
    folder = _outdir(params)
    inputs = {f.path.resolve() for f in files}
    result = current_result()
    for f in files:
        result.add_input(f.path, "fastq")
    logging.info(
        f"Merging {len(files)} FASTQs of {files[0].family}: "
        + ", ".join(f.path.name for f in files)
    )
    with tempfile.TemporaryDirectory(dir=folder, prefix=".wgse_publish_") as staging:
        written: list[tuple[_Output, _BgzfWriter]] = []
        for plan in plans:
            for output in plan:
                target = folder / output.name
                if target.resolve() in inputs:
                    output.name = output.name.replace(".fastq.gz", "_merged.fastq.gz")
            if plan[0].role == "fastq_interleaved":
                written.append((plan[0], _interleave(plan[0], Path(staging), threads)))
                continue
            for output in plan:
                writer = _BgzfWriter(Path(staging, output.name), threads)
                try:
                    for f in output.files:
                        _copy_text(f.path, writer)
                finally:
                    writer.close()
                written.append((output, writer))
            if len(plan) == 2 and written[-1][1].reads != written[-2][1].reads:
                raise WGSExtractError(
                    f"{plan[0].name} has {written[-2][1].reads:,} reads but "
                    f"{plan[1].name} has {written[-1][1].reads:,}; nothing was written."
                )
        for output, writer in written:
            final = folder / output.name
            move_file(writer.path, final)
            result.add_output(final, output.role, metrics={"reads": writer.reads})
    human_output(
        "\n".join(
            f"{output.name}: {writer.reads:,} reads from {len(output.files)} files"
            for output, writer in written
        )
    )


def _interleave(output: _Output, staging: Path, threads: str) -> _BgzfWriter:
    """Alternate the pairs' reads; each pair's names must agree."""
    half = len(output.files) // 2
    r1_files, r2_files = output.files[:half], output.files[half:]
    writer = _BgzfWriter(staging / output.name, threads)
    try:
        for f1, f2 in zip(r1_files, r2_files, strict=True):
            with open_fastq(f1.path) as h1, open_fastq(f2.path) as h2:
                reads2 = fastq_records(h2, f2.path)
                for rec1 in fastq_records(h1, f1.path):
                    rec2 = next(reads2, None)
                    if rec2 is None or _pair_name(rec1[0]) != _pair_name(rec2[0]):
                        raise WGSExtractError(
                            f"{f1.path.name} and {f2.path.name} fall out of step at "
                            f"read {rec1[0].strip()[:60]!r}; nothing was written."
                        )
                    writer.write("".join(rec1 + rec2).encode("ascii"))
                if next(reads2, None) is not None:
                    raise WGSExtractError(
                        f"{f2.path.name} has more reads than {f1.path.name}."
                    )
    finally:
        writer.close()
    return writer


def run_split(params: ReadsSplitParams) -> None:
    verify_dependencies(["bgzip"])
    source = Path(params.input).expanduser()
    verify_paths_exist({"--input": str(source)})
    threads = get_resource_threads(params.threads, stage="compression")
    folder = _outdir(params)
    family = fastq_family(source)
    result = current_result()
    result.add_input(source, "fastq")
    writers: dict[tuple[str | None, int | None, int | None], _BgzfWriter] = {}
    unknown = 0
    with tempfile.TemporaryDirectory(dir=folder, prefix=".wgse_publish_") as staging:
        try:
            with open_fastq(source) as handle:
                for index, record in enumerate(fastq_records(handle, source)):
                    origin = read_origin(record[0])
                    if (params.split_runs and origin.run is None) or (
                        params.split_lanes and origin.lane is None
                    ):
                        unknown += 1
                    key = (
                        origin.run if params.split_runs else None,
                        origin.lane if params.split_lanes else None,
                        (origin.mate or 1 + index % 2) if params.split_pairs else None,
                    )
                    writer = writers.get(key)
                    if writer is None:
                        run, lane, mate = key
                        label = (run or "unknown") if params.split_runs else None
                        name = _part_name(family, label, lane, mate)
                        stem = name.removesuffix(".fastq.gz")
                        number = 1
                        while (
                            Path(staging, name).exists()
                            or (folder / name).resolve() == source.resolve()
                        ):
                            suffix = "_split" if number == 1 else f"_split{number}"
                            name = f"{stem}{suffix}.fastq.gz"
                            number += 1
                        writer = writers[key] = _BgzfWriter(
                            Path(staging, name), threads
                        )
                    writer.write("".join(record).encode("ascii"))
        finally:
            first_error: BaseException | None = None
            for writer in writers.values():
                try:
                    writer.close()
                except BaseException as exc:
                    if first_error is None:
                        first_error = exc
            if first_error is not None:
                raise first_error
        if len(writers) < 2:
            raise UsageError(
                f"Nothing to split: every read of {source.name} is from one "
                "run and lane"
                + (", and none is a second mate" if params.split_pairs else "")
                + "."
            )
        if unknown:
            warn(
                "fastq_split_unknown_origin",
                f"{unknown:,} reads name no run or lane; they went to the "
                "'unknown' files.",
                reads=unknown,
            )
        _check_pairs(writers)
        lines = []
        for (run, lane, mate), writer in sorted(
            writers.items(), key=lambda item: tuple(str(v) for v in item[0])
        ):
            final = folder / writer.path.name
            move_file(writer.path, final)
            metrics: dict[str, str | int] = {"reads": writer.reads}
            metrics.update(
                {
                    k: v
                    for k, v in (("run", run), ("lane", lane), ("mate", mate))
                    if v is not None
                }
            )
            result.add_output(final, "fastq_part", metrics=metrics)
            lines.append(f"{final.name}: {writer.reads:,} reads")
    human_output("\n".join(lines))


def _part_name(family: str, run: str | None, lane: int | None, mate: int | None) -> str:
    name = family
    if run is not None:
        name += f"_{run}"
    if lane is not None:
        name += f"_L{lane:03d}"
    if mate is not None:
        name += f"_R{mate}"
    return f"{name}.fastq.gz"


def _check_pairs(
    writers: dict[tuple[str | None, int | None, int | None], _BgzfWriter],
) -> None:
    """R1 and R2 of each run and lane hold the same number of reads."""
    counts: dict[tuple[str | None, int | None], dict[int, int]] = defaultdict(dict)
    for (run, lane, mate), writer in writers.items():
        if mate is not None:
            counts[(run, lane)][mate] = writer.reads
    for (run, lane), mates in counts.items():
        if len(set(mates.values())) > 1 or set(mates) != {1, 2}:
            warn(
                "fastq_split_unpaired",
                f"Run {run or '-'}, lane {lane or '-'} has "
                + ", ".join(f"{n:,} read-{m} reads" for m, n in sorted(mates.items()))
                + ": the pairs don't match up.",
            )


cmd_split = cli_handler(ReadsSplitParams, run_split)
