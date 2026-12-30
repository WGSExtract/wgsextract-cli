"""FASTQ mode of reads merge, and reads split on vendor-style FASTQ sets: per-lane pairs (as
Nucleus Genomics delivers), several runs, and interleaved or mixed files."""

from __future__ import annotations

import gzip
import io
import os
import shutil
import struct
import subprocess
import threading
import zlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import needs_tools
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.api import ReadsMergeParams, ReadsSplitParams
from wgsextract_cli.core import process_registry

pytestmark = needs_tools("bgzip")

_BGZF_MAX_BLOCK = 65280
_SUPPORTED_SPAWN_KEYS = frozenset(
    {"stdout", "stderr", "stdin", "text", "encoding", "errors", "env", "cwd"}
)


def _bgzf_block(data: bytes) -> bytes:
    compressor = zlib.compressobj(1, zlib.DEFLATED, -zlib.MAX_WBITS)
    compressed = compressor.compress(data) + compressor.flush()
    bsize = 18 + len(compressed) + 8 - 1
    header = (
        b"\x1f\x8b\x08\x04"
        + b"\x00\x00\x00\x00"
        + b"\x00\xff"
        + struct.pack("<H", 6)
        + b"BC"
        + struct.pack("<HH", 2, bsize)
    )
    trailer = struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, len(data))
    return header + compressed + trailer


def _write_bgzf(data: bytes, stream: Any) -> None:
    for offset in range(0, len(data), _BGZF_MAX_BLOCK):
        stream.write(_bgzf_block(data[offset : offset + _BGZF_MAX_BLOCK]))
    stream.write(_bgzf_block(b""))
    stream.flush()


class _BgzfStdinBuffer(io.BytesIO):
    def __init__(self, on_close: Any) -> None:
        super().__init__()
        self._on_close = on_close
        self._flushed = False

    def close(self) -> None:
        if not self._flushed:
            self._flushed = True
            payload = self.getvalue()
            super().close()
            self._on_close(payload)
        else:
            super().close()


class _InProcessBgzfWriterProcess:
    def __init__(self, stdout_stream: Any, *, capture_stderr: bool) -> None:
        self.pid = 0
        self.returncode: int | None = None
        self.stdout = None
        self.stderr = io.BytesIO(b"") if capture_stderr else None
        self._done = threading.Event()
        self._stdout_stream = stdout_stream
        self.stdin = _BgzfStdinBuffer(self._finish)

    def _finish(self, payload: bytes) -> None:
        try:
            _write_bgzf(payload, self._stdout_stream)
            self.returncode = 0
        except OSError as exc:
            if self.stderr is not None:
                self.stderr = io.BytesIO(str(exc).encode("utf-8", "replace"))
            self.returncode = 1
        finally:
            self._done.set()

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired(["bgzip", "-c"], timeout or 0)
        assert self.returncode is not None
        return self.returncode

    def terminate(self) -> None:
        if not self._done.is_set():
            self.returncode = -15
            self._done.set()

    def kill(self) -> None:
        if not self._done.is_set():
            self.returncode = -9
            self._done.set()

    def __enter__(self) -> _InProcessBgzfWriterProcess:
        return self

    def __exit__(self, *args: object) -> None:
        if not self.stdin.closed:
            self.stdin.close()
        self.wait()


def _valid_env_and_cwd(
    kwargs: Mapping[str, Any],
) -> tuple[Mapping[str, str], Path | None] | None:
    env = kwargs.get("env")
    if not (
        isinstance(env, Mapping)
        and isinstance(env.get("PATH"), str)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())
    ):
        return None
    cwd = kwargs.get("cwd")
    if cwd is None:
        return env, None
    if not (isinstance(cwd, str) and bool(cwd) and Path(cwd).is_dir()):
        return None
    return env, Path(cwd)


def _resolve_executable(
    exe: str, env_path: str, resolved_cwd: Path | None
) -> str | None:
    cwd_differs = (
        resolved_cwd is not None and resolved_cwd.resolve() != Path.cwd().resolve()
    )
    if cwd_differs and not os.path.isabs(exe):
        if os.name == "nt" or os.path.dirname(exe):
            return None
        entries = env_path.split(os.pathsep) if env_path else [""]
        if any(not entry or not os.path.isabs(entry) for entry in entries):
            return None
    located = shutil.which(exe, path=env_path)
    return os.path.realpath(located) if located else None


def _is_positive_ascii_int(value: str) -> bool:
    return value.isascii() and value.isdigit() and int(value) >= 1


def _is_bgzip_compress_args(args: Sequence[str]) -> bool:
    if args == ["-c"]:
        return True
    if (
        len(args) == 3
        and args[0] == "-c"
        and args[1] == "-@"
        and _is_positive_ascii_int(args[2])
    ):
        return True
    return (
        len(args) == 3
        and args[0] == "-@"
        and _is_positive_ascii_int(args[1])
        and args[2] == "-c"
    )


@pytest.fixture(autouse=True)
def _in_process_bgzip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    del reuse_tool_versions
    real_bgzip = shutil.which("bgzip")
    if not real_bgzip:
        return
    real_bgzip_path = os.path.realpath(real_bgzip)
    real_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        key: str,
        command: Any,
        *,
        new_group: bool = True,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if (
            factory is None
            and isinstance(command, (list, tuple))
            and len(command) >= 2
            and isinstance(command[0], str)
            and all(isinstance(part, str) for part in command)
            and set(kwargs).issubset(_SUPPORTED_SPAWN_KEYS)
            and not kwargs.get("text")
            and kwargs.get("encoding") is None
            and kwargs.get("errors") is None
        ):
            checked = _valid_env_and_cwd(kwargs)
            if checked is not None:
                env, resolved_cwd = checked
                resolved_exe = _resolve_executable(
                    command[0], env["PATH"], resolved_cwd
                )
                if resolved_exe == real_bgzip_path:
                    args = list(command[1:])
                    stderr_opt = kwargs.get("stderr")
                    if (
                        _is_bgzip_compress_args(args)
                        and kwargs.get("stdin") is subprocess.PIPE
                        and stderr_opt in (None, subprocess.PIPE)
                    ):
                        stdout_stream = kwargs.get("stdout")
                        if hasattr(stdout_stream, "write") and not isinstance(
                            stdout_stream, (int, bool)
                        ):
                            return _InProcessBgzfWriterProcess(
                                stdout_stream,
                                capture_stderr=stderr_opt is subprocess.PIPE,
                            )
        return real_spawn(
            self, key, command, new_group=new_group, factory=factory, **kwargs
        )

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
    install_session_probe_cache(monkeypatch, tmp_path_factory, trusted_spawns=(_spawn,))


SEQ, QUAL = "ACGTACGTAC", "IIIIIIIIII"


def _read(flowcell: str, lane: int, n: int, mate: int) -> str:
    return (
        f"@A00123:8:{flowcell}:{lane}:1101:{1000 + n}:2000 {mate}:N:0:ACGT\n"
        f"{SEQ}\n+\n{QUAL}\n"
    )


def _fastq(path: Path, reads: list[str]) -> Path:
    path.write_bytes(gzip.compress("".join(reads).encode()))
    return path


def _lane_pair(folder: Path, flowcell: str, lane: int, reads: int, sample="s_S16"):
    for mate in (1, 2):
        _fastq(
            folder / f"{sample}_L{lane:03d}_R{mate}_001.fastq.gz",
            [_read(flowcell, lane, n, mate) for n in range(reads)],
        )


def _names(path: Path) -> list[str]:
    lines = gzip.decompress(path.read_bytes()).decode().splitlines()
    return [line.split()[0] + " " + line.split()[1][0] for line in lines[::4]]


def test_merge_lanes_joins_a_nucleus_style_set_from_one_file(tmp_path):
    for lane in (1, 2):
        _lane_pair(tmp_path, "HABCDEFXX", lane, 3)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    result = api.reads.merge(
        ReadsMergeParams(
            input=tmp_path / "s_S16_L002_R2_001.fastq.gz",
            merge_lanes=True,
            outdir=tmp_path / "o",
        )
    )
    r1, r2 = tmp_path / "o" / "s_S16_R1.fastq.gz", tmp_path / "o" / "s_S16_R2.fastq.gz"
    assert [(o.role, o.metrics["reads"]) for o in result.outputs] == [
        ("fastq_r1", 6),
        ("fastq_r2", 6),
    ]
    # Lane 1 before lane 2 in both, so the mates stay in step.
    assert [n.split(":")[3] for n in _names(r1)] == ["1"] * 3 + ["2"] * 3
    assert [n[:-2] for n in _names(r1)] == [n[:-2] for n in _names(r2)]
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before


def test_merge_keeps_runs_apart_unless_told(tmp_path):
    _lane_pair(tmp_path, "HAAAAAAXX", 1, 2)
    _lane_pair(tmp_path, "HBBBBBBXX", 1, 3)  # same lane token, another run
    first = tmp_path / "s_S16_L001_R1_001.fastq.gz"
    # Both runs' files have the same names here, so give the second its own chunk.
    for mate in (1, 2):
        (tmp_path / f"s_S16_L001_R{mate}_001.fastq.gz").rename(
            tmp_path / f"s_S16_L001_R{mate}_002.fastq.gz"
        )
    _lane_pair(tmp_path, "HAAAAAAXX", 1, 2)
    _lane_pair(tmp_path, "HAAAAAAXX", 2, 1)
    kept = api.reads.merge(
        ReadsMergeParams(input=first, merge_lanes=True, outdir=tmp_path / "a")
    )
    assert sorted(Path(o.path).name for o in kept.outputs) == [
        "s_S16_HAAAAAAXX_R1.fastq.gz",
        "s_S16_HAAAAAAXX_R2.fastq.gz",
        "s_S16_HBBBBBBXX_R1.fastq.gz",
        "s_S16_HBBBBBBXX_R2.fastq.gz",
    ]
    joined = api.reads.merge(
        ReadsMergeParams(input=first, merge_runs=True, outdir=tmp_path / "b")
    )
    # Lanes kept apart: lane 1 joins both runs, lane 2 is run A's alone.
    assert {Path(o.path).name: o.metrics["reads"] for o in joined.outputs} == {
        "s_S16_L001_R1.fastq.gz": 5,
        "s_S16_L001_R2.fastq.gz": 5,
        "s_S16_L002_R1.fastq.gz": 1,
        "s_S16_L002_R2.fastq.gz": 1,
    }


def test_merge_interleave_alternates_mates(tmp_path):
    _lane_pair(tmp_path, "HABCDEFXX", 1, 2)
    result = api.reads.merge(
        ReadsMergeParams(
            input=tmp_path / "s_S16_L001_R1_001.fastq.gz",
            interleave=True,
            outdir=tmp_path / "o",
        )
    )
    out = Path(result.outputs[0].path)
    assert out.name == "s_S16_interleaved.fastq.gz"
    assert [n[-1] for n in _names(out)] == ["1", "2", "1", "2"]


def test_merge_refuses_read_files_that_do_not_pair_up(tmp_path):
    _lane_pair(tmp_path, "HABCDEFXX", 1, 2)
    _fastq(
        tmp_path / "s_S16_L002_R1_001.fastq.gz",
        [_read("HABCDEFXX", 2, 0, 1)],
    )  # its R2 is missing
    result = api.reads.merge(
        ReadsMergeParams(
            input=tmp_path / "s_S16_L001_R1_001.fastq.gz",
            merge_lanes=True,
            outdir=tmp_path / "o",
        ),
        check=False,
    )
    assert result.error is not None and "don't match up" in result.error.message
    assert not (tmp_path / "o").exists() or not list((tmp_path / "o").glob("*.gz"))


def test_split_disentangles_runs_and_mates_of_a_mixed_file(tmp_path):
    # A vendor's single file: two runs (say WGS and an exome), pairs interleaved.
    reads = []
    for flowcell, count in (("HWGSWGSXX", 3), ("HWESWESXX", 2)):
        for n in range(count):
            reads += [_read(flowcell, 1, n, 1), _read(flowcell, 1, n, 2)]
    mixed = _fastq(tmp_path / "dante_interleaved.fastq.gz", reads)
    result = api.reads.split(
        ReadsSplitParams(
            input=mixed, split_runs=True, split_pairs=True, outdir=tmp_path / "o"
        )
    )
    parts = {Path(o.path).name: o.metrics["reads"] for o in result.outputs}
    assert parts == {
        "dante_HWESWESXX_R1.fastq.gz": 2,
        "dante_HWESWESXX_R2.fastq.gz": 2,
        "dante_HWGSWGSXX_R1.fastq.gz": 3,
        "dante_HWGSWGSXX_R2.fastq.gz": 3,
    }
    assert {n[-1] for n in _names(tmp_path / "o" / "dante_HWGSWGSXX_R2.fastq.gz")} == {
        "2"
    }


@pytest.mark.parametrize("missing_first", [False, True])
def test_split_keeps_unknown_flowcell_apart_from_missing_run(tmp_path, missing_first):
    reads = [
        _read("unknown", 1, 0, 1),
        _read("OTHER", 1, 1, 1),
        f"@unassigned\n{SEQ}\n+\n{QUAL}\n",
    ]
    source = _fastq(tmp_path / "s.fastq.gz", reads[::-1] if missing_first else reads)
    result = api.reads.split(
        ReadsSplitParams(input=source, split_runs=True, outdir=tmp_path / "o")
    )
    parts = {
        output.metrics.get("run"): gzip.decompress(
            Path(output.path).read_bytes()
        ).decode()
        for output in result.outputs
    }
    assert parts == {"unknown": reads[0], "OTHER": reads[1], None: reads[2]}


def test_split_with_nothing_to_split_is_refused(tmp_path):
    one_run = _fastq(
        tmp_path / "s_R1.fastq.gz", [_read("HABCDEFXX", 1, n, 1) for n in range(3)]
    )
    result = api.reads.split(
        ReadsSplitParams(input=one_run, split_runs=True, outdir=tmp_path / "o"),
        check=False,
    )
    assert result.error is not None and "Nothing to split" in result.error.message


def test_merge_and_split_need_something_to_do(tmp_path):
    with pytest.raises(Exception, match="Choose what to merge"):
        ReadsMergeParams(input=tmp_path / "x.fastq.gz")
    with pytest.raises(Exception, match="Choose how to split"):
        ReadsSplitParams(input=tmp_path / "x.fastq.gz")


def test_merge_declares_every_sibling_it_will_read(tmp_path):
    # PR #1740 review: a server checks only declared paths; merge reads all.
    _lane_pair(tmp_path, "HABCDEFXX", 1, 1)
    params = ReadsMergeParams(
        input=tmp_path / "s_S16_L001_R1_001.fastq.gz", merge_lanes=True
    )
    declared = {path.name for _, path in params.implied_paths()}
    assert declared == {"s_S16_L001_R1_001.fastq.gz", "s_S16_L001_R2_001.fastq.gz"}


def test_split_never_publishes_over_its_input(tmp_path):
    # PR #1740 review: an interleaved file named like its own R1 part.
    reads = [_read("HABCDEFXX", 1, n, mate) for n in range(2) for mate in (1, 2)]
    source = _fastq(tmp_path / "s_R1.fastq.gz", reads)
    before = source.read_bytes()
    result = api.reads.split(
        ReadsSplitParams(input=source, split_pairs=True, outdir=tmp_path)
    )
    assert source.read_bytes() == before
    assert sorted(Path(o.path).name for o in result.outputs) == [
        "s_R1_split.fastq.gz",
        "s_R2.fastq.gz",
    ]


def test_merge_lanes_of_a_single_end_casava_sample(tmp_path):
    # PR #1740 review: Casava says 1:N: on single-end reads too.
    for lane in (1, 2):
        _fastq(
            tmp_path / f"s_L00{lane}.fastq.gz",
            [_read("HABCDEFXX", lane, n, 1) for n in range(2)],
        )
    result = api.reads.merge(
        ReadsMergeParams(
            input=tmp_path / "s_L001.fastq.gz", merge_lanes=True, outdir=tmp_path / "o"
        )
    )
    assert [(Path(o.path).name, o.metrics["reads"]) for o in result.outputs] == [
        ("s.fastq.gz", 4)
    ]


def test_merge_names_the_missing_mate(tmp_path):
    for lane in (1, 2):
        _fastq(
            tmp_path / f"s_L00{lane}_R1_001.fastq.gz", [_read("HABCDEFXX", lane, 0, 1)]
        )
    result = api.reads.merge(
        ReadsMergeParams(
            input=tmp_path / "s_L001_R1_001.fastq.gz",
            merge_lanes=True,
            outdir=tmp_path / "o",
        ),
        check=False,
    )
    assert result.error is not None and "no read 2 files" in result.error.message


@pytest.mark.parametrize("compressed", [True, False])
def test_merge_separates_unterminated_lane_records(tmp_path, compressed):
    suffix = ".fastq.gz" if compressed else ".fastq"
    lanes = [tmp_path / f"s_L00{n}{suffix}" for n in (1, 2)]
    reads = [_read("HABCDEFXX", n, 0, 1).encode() for n in (1, 2)]
    for lane, read in zip(lanes, reads, strict=True):
        data = read.rstrip(b"\n")
        lane.write_bytes(gzip.compress(data) if compressed else data)
    result = api.reads.merge(
        ReadsMergeParams(input=lanes[0], merge_lanes=True, outdir=tmp_path / "o")
    )
    [output] = result.outputs
    assert gzip.decompress(Path(output.path).read_bytes()) == b"".join(reads)
    assert output.metrics["reads"] == 2


def test_interleave_keeps_records_apart_when_a_file_lacks_its_last_newline(tmp_path):
    # PR #1740 review: the last quality line ran into the next mate's header.
    _lane_pair(tmp_path, "HABCDEFXX", 1, 2)
    r1 = tmp_path / "s_S16_L001_R1_001.fastq.gz"
    r1.write_bytes(gzip.compress(gzip.decompress(r1.read_bytes()).rstrip(b"\n")))
    result = api.reads.merge(
        ReadsMergeParams(input=r1, interleave=True, outdir=tmp_path / "o")
    )
    lines = gzip.decompress(Path(result.outputs[0].path).read_bytes()).splitlines()
    assert len(lines) == 16 and all(line.startswith(b"@") for line in lines[::4])
    assert result.outputs[0].metrics["reads"] == 4


def test_reads_merge_accepts_positional_fastq_and_rejects_mixed_mode_options(tmp_path):
    for lane in (1, 2):
        _lane_pair(tmp_path, "HABCDEFXX", lane, 2)
    seed = tmp_path / "s_S16_L001_R1_001.fastq.gz"
    params = ReadsMergeParams(inputs=(seed,), merge_lanes=True, outdir=tmp_path / "o")
    assert params.fastq_input == seed
    assert {p.name for _, p in params.implied_paths()} == {
        "s_S16_L001_R1_001.fastq.gz",
        "s_S16_L001_R2_001.fastq.gz",
        "s_S16_L002_R1_001.fastq.gz",
        "s_S16_L002_R2_001.fastq.gz",
    }
    result = api.reads.merge(params)
    assert [(o.role, o.metrics["reads"]) for o in result.outputs] == [
        ("fastq_r1", 4),
        ("fastq_r2", 4),
    ]
    with pytest.raises(api.UsageError, match="not both"):
        ReadsMergeParams(input=seed, inputs=(seed,), merge_lanes=True)
    with pytest.raises(api.UsageError, match="Cannot mix FASTQ and BAM/CRAM"):
        ReadsMergeParams(inputs=(seed, tmp_path / "a.bam"), merge_lanes=True)
    with pytest.raises(api.UsageError, match="BAM/CRAM merging"):
        ReadsMergeParams(input=seed, merge_lanes=True, cram=True)
    with pytest.raises(api.UsageError, match="FASTQ merging"):
        ReadsMergeParams(
            inputs=(tmp_path / "a.bam", tmp_path / "b.bam"), merge_lanes=True
        )


def test_reads_merge_fastq_ignores_configured_reference_and_input_path(tmp_path):
    """P1: config.toml reference_fasta/input_path must not break FASTQ or BAM reads merge."""
    from tests.cli_helpers import parse_wgsextract, run_wgsextract
    from wgsextract_cli.api._params import (
        from_namespace,
        output_directory_default,
        with_config_defaults,
    )
    from wgsextract_cli.core import config

    fastq_dir = tmp_path / "fastqs"
    fastq_dir.mkdir()
    for lane in (1, 2):
        _lane_pair(fastq_dir, "HABCDEFXX", lane, 2)
    seed = fastq_dir / "s_S16_L001_R1_001.fastq.gz"

    bam_dir = tmp_path / "bams"
    bam_dir.mkdir()
    bam1, bam2 = bam_dir / "lane1.bam", bam_dir / "lane2.bam"
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    cfg_input = other_dir / "unrelated.bam"
    cfg_ref = other_dir / "hs38.fa"
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        f'input_path = "{cfg_input.as_posix()}"\n'
        f'reference_fasta = "{cfg_ref.as_posix()}"\n',
        encoding="utf-8",
    )

    with config.scoped_config(cfg_file):
        # 1. Python API FASTQ merge ignores configured reference_fasta (and input_path when positional).
        api_out = tmp_path / "api_out"
        res_input = api.reads.merge(
            ReadsMergeParams(input=seed, merge_lanes=True, outdir=api_out)
        )
        assert [(o.role, o.metrics["reads"]) for o in res_input.outputs] == [
            ("fastq_r1", 4),
            ("fastq_r2", 4),
        ]
        api_pos_out = tmp_path / "api_pos_out"
        res_pos = api.reads.merge(
            ReadsMergeParams(inputs=(seed,), merge_lanes=True, outdir=api_pos_out)
        )
        assert [(o.role, o.metrics["reads"]) for o in res_pos.outputs] == [
            ("fastq_r1", 4),
            ("fastq_r2", 4),
        ]
        # Explicit --ref on FASTQ merge is STILL rejected.
        with pytest.raises(api.UsageError, match="--ref applies only to BAM/CRAM"):
            ReadsMergeParams(input=seed, merge_lanes=True, ref=cfg_ref)

        # 2. CLI FASTQ merge ignores configured reference_fasta and input_path.
        cli_out = tmp_path / "cli_out"
        run_wgsextract(
            "reads",
            "merge",
            "--input",
            str(seed),
            "--merge-lanes",
            "--outdir",
            str(cli_out),
        )
        assert (cli_out / "s_S16_R1.fastq.gz").is_file()

        cli_pos_out = tmp_path / "cli_pos_out"
        run_wgsextract(
            "reads", "merge", str(seed), "--merge-lanes", "--outdir", str(cli_pos_out)
        )
        assert (cli_pos_out / "s_S16_R1.fastq.gz").is_file()

        # Explicit --ref on CLI FASTQ merge is STILL rejected.
        with pytest.raises(api.UsageError, match="--ref applies only to BAM/CRAM"):
            run_wgsextract(
                "reads",
                "merge",
                "--input",
                str(seed),
                "--merge-lanes",
                "--ref",
                str(cfg_ref),
            )

        # 3. Positional BAM merge clears inherited config input_path before outdir inference & validation.
        args, _explicit = parse_wgsextract("reads", "merge", str(bam1), str(bam2))
        assert args.input is None
        parsed_bam = from_namespace(ReadsMergeParams, args)
        assert parsed_bam.input is None and parsed_bam.inputs == (bam1, bam2)
        filled_bam = with_config_defaults(ReadsMergeParams(inputs=(bam1, bam2)))
        assert filled_bam.input is None and filled_bam.ref == cfg_ref
        assert (
            Path(
                output_directory_default(ReadsMergeParams, {"inputs": (bam1, bam2)})
                or ""
            )
            == bam_dir / "WGSEv6"
        )

        # Explicit --input with positional BAMs is STILL rejected.
        args_bad, _ = parse_wgsextract(
            "reads", "merge", "--input", str(cfg_input), str(bam1), str(bam2)
        )
        with pytest.raises(api.UsageError, match="not both"):
            from_namespace(ReadsMergeParams, args_bad)


def test_reads_merge_multiple_positional_fastqs_verifies_every_named_file(tmp_path):
    """P1: multiple positional FASTQ inputs must never silently skip a missing named file."""
    for lane in (1, 2):
        _lane_pair(tmp_path, "HABCDEFXX", lane, 2)
    l1 = tmp_path / "s_S16_L001_R1_001.fastq.gz"
    missing_l3 = tmp_path / "s_S16_L003_R1_001.fastq.gz"
    result = api.reads.merge(
        ReadsMergeParams(
            inputs=(l1, missing_l3), merge_lanes=True, outdir=tmp_path / "o"
        ),
        check=False,
    )
    assert result.error is not None
    assert "s_S16_L003_R1_001.fastq.gz" in result.error.message
    assert not (tmp_path / "o").exists() or not list((tmp_path / "o").glob("*.gz"))


def test_split_expands_home_input(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    _fastq(
        tmp_path / "mixed.fastq.gz", [_read("RUN1", 1, 0, 1), _read("RUN2", 1, 1, 1)]
    )
    result = api.reads.split(
        ReadsSplitParams(
            input=Path("~/mixed.fastq.gz"), split_runs=True, outdir=tmp_path / "out"
        )
    )
    assert len(result.outputs) == 2


def test_split_closes_every_compressor_after_failure(tmp_path, monkeypatch):
    import sys

    from wgsextract_cli.commands.reads import fastq_sets
    from wgsextract_cli.core.utils import WGSExtractError

    children = []

    def compressor(command, **kwargs):
        code = 1 if not children else 0
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                f"import sys; sys.stdin.buffer.read(); sys.exit({code})",
            ],
            **kwargs,
        )
        children.append(proc)
        return proc

    monkeypatch.setattr(fastq_sets, "popen", compressor)
    source = _fastq(
        tmp_path / "mixed.fastq.gz", [_read("RUN1", 1, 0, 1), _read("RUN2", 1, 1, 1)]
    )
    try:
        with pytest.raises(WGSExtractError, match="bgzip failed"):
            fastq_sets.run_split(
                ReadsSplitParams(input=source, split_runs=True, outdir=tmp_path / "out")
            )
        assert len(children) == 2
        for proc in children:
            proc.wait(timeout=3)
    finally:
        for proc in children:
            if proc.poll() is None:
                proc.kill()
            proc.wait()


def test_merge_expands_home_input(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    _lane_pair(tmp_path, "HAAAAAAXX", 1, 2)
    _lane_pair(tmp_path, "HAAAAAAXX", 2, 3)
    result = api.reads.merge(
        ReadsMergeParams(
            input=Path("~/s_S16_L001_R1_001.fastq.gz"),
            merge_lanes=True,
            outdir=tmp_path / "out",
        )
    )
    assert [output.metrics["reads"] for output in result.outputs] == [5, 5]


def test_record_parser_rejects_bare_marker():
    import io

    from wgsextract_cli.core.fastq_reads import fastq_records
    from wgsextract_cli.core.utils import WGSExtractError

    with pytest.raises(WGSExtractError, match="FASTQ"):
        list(fastq_records(io.StringIO("@\nA\n+\nI\n"), "bad.fq"))


def test_bgzf_launch_failure_closes_destination(tmp_path, monkeypatch):
    import builtins
    import subprocess

    from wgsextract_cli.commands.reads import fastq_sets

    handles = []

    def tracked_open(*a, **kw):
        handle = builtins.open(*a, **kw)
        handles.append(handle)
        return handle

    monkeypatch.setattr(fastq_sets, "open", tracked_open, raising=False)
    monkeypatch.setattr(
        fastq_sets,
        "popen",
        lambda *a, **kw: subprocess.Popen([str(tmp_path / "missing")], **kw),
    )
    with pytest.raises(OSError):
        fastq_sets._BgzfWriter(tmp_path / "out.gz", "1")
    assert handles[0].closed


def test_bgzf_flush_failure_closes_destination(tmp_path, monkeypatch):
    import subprocess
    import sys

    from wgsextract_cli.commands.reads import fastq_sets
    from wgsextract_cli.core.utils import WGSExtractError

    monkeypatch.setattr(
        fastq_sets,
        "popen",
        lambda *a, **kw: subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('compressor failed'); sys.exit(1)",
            ],
            **kw,
        ),
    )
    writer = fastq_sets._BgzfWriter(tmp_path / "out.gz", "1")
    writer._proc.wait(timeout=10)
    writer.write(b"buffered")
    with pytest.raises(WGSExtractError, match="compressor failed"):
        writer.close()
    assert writer._file.closed
    assert writer._stdin.closed
    assert writer._proc.stderr.closed


def test_copy_text_reaps_child_on_downstream_failure(tmp_path, monkeypatch):
    import subprocess
    import sys

    from wgsextract_cli.commands.reads import fastq_sets

    path = tmp_path / "in.gz"
    path.write_bytes(b"\x1f\x8b")
    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x' * 10000000)"],
        stdout=subprocess.PIPE,
    )
    monkeypatch.setattr(fastq_sets, "popen", lambda *a, **kw: proc)
    with open(tmp_path / "closed", "wb") as writer:
        pass
    try:
        with pytest.raises(ValueError):
            fastq_sets._copy_text(path, writer)
        assert proc.stdout.closed
        assert proc.poll() is not None
    finally:
        proc.stdout.close()
        proc.kill() if proc.poll() is None else None
        proc.wait()


@pytest.mark.parametrize("second_fails", [False, True])
def test_split_closes_every_writer_after_first_compressor_fails(
    tmp_path, monkeypatch, second_fails
):
    import sys

    from wgsextract_cli.commands.reads import fastq_sets

    source = tmp_path / "mixed.fastq"
    source.write_text(_read("FIRST", 1, 0, 1) + _read("SECOND", 1, 0, 1))
    children = []
    destinations = []

    def compressor(_command, **kwargs):
        index = len(children)
        code = 1 if index == 0 or second_fails else 0
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdin.buffer.read(); "
                f"sys.stderr.write('compressor {index} failed'); sys.exit({code})",
            ],
            **kwargs,
        )
        children.append(child)
        destinations.append(kwargs["stdout"])
        return child

    monkeypatch.setattr(fastq_sets, "popen", compressor)
    outdir = tmp_path / "out"
    try:
        result = api.reads.split(
            ReadsSplitParams(input=source, split_runs=True, outdir=outdir),
            check=False,
        )
        assert len(children) == 2
        assert all(child.stdin.closed and child.stderr.closed for child in children)
        assert all(child.poll() is not None for child in children)
        assert all(handle.closed for handle in destinations)
        assert result.status == "failed"
        assert "compressor 0 failed" in result.error.message
        assert not list(outdir.glob("*.fastq.gz"))
        assert not list(outdir.glob(".wgse_publish_*"))
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=10)
            try:
                child.stdin.close()
            except OSError:
                pass  # Failed child may leave buffered bytes during test cleanup.
            child.stderr.close()
        for handle in destinations:
            handle.close()
