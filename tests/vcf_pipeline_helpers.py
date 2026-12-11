"""Shared fast helpers for analyze-comprehensive and VCF pipeline tests.

All helpers preserve exact production semantics:
- In-process CLI execution isolates settings, config path, logging handlers,
  ContextVars, and complete stop state, captures OS file descriptors 1/2
  (Python writes, direct fd writes, and inherited native subprocess output)
  while preserving real fds for ``stdout_reserved()``, and never dispatches by
  executable basename.
- Multi-tool prepared caches delegate to ``tests.prepared_data.prepared_files``
  (atomic staging, ``build_lock``, interrupted-build recovery, ``pixi.lock``
  keying) while folding in this module's source and every tool binary digest.
- Fast BGZF/tabix/VCF helpers use in-process htslib via ``pysam`` when
  installed and fall back cleanly to the configured external tools otherwise.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import functools
import gzip
import hashlib
import io
import logging
import math
import os
import stat
import struct
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.prepared_data import cacheable_tool, prepared_files
from wgsextract_cli.core import config as config_module
from wgsextract_cli.core import process_registry, stop
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.core.workspace_activity import WORKSPACE_LEASE_ARGUMENT

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_PYTHON_EXECUTABLE = Path(sys.executable).resolve()
_HELPER_SOURCE = Path(__file__).read_bytes()
_CLI_MODULES = frozenset({"wgsextract_cli", "wgsextract_cli.main"})
_REAL_BUILD_PARSER: Callable[..., tuple[Any, Any]] | None = None


@functools.cache
def _file_digest(path: str) -> bytes:
    return hashlib.sha256(Path(path).read_bytes()).digest()


def _settings_snapshot() -> tuple[tuple[str, str], ...]:
    return tuple(sorted((key, repr(value)) for key, value in settings.items()))


def _command_names_snapshot() -> tuple[tuple[str, str], ...]:
    params_mod = sys.modules.get("wgsextract_cli.api._params")
    if params_mod is None:
        return ()
    params_base = getattr(params_mod, "Params", None)
    if not isinstance(params_base, type):
        return ()
    seen: list[tuple[str, str]] = []
    stack = list(params_base.__subclasses__())
    while stack:
        cls = stack.pop()
        stack.extend(cls.__subclasses__())
        command = getattr(cls, "COMMAND", None)
        if command:
            seen.append((f"{cls.__module__}.{cls.__qualname__}", str(command)))
    seen.sort()
    return tuple(seen)


@functools.lru_cache(maxsize=32)
def _cached_parser_for(
    snapshot: tuple[tuple[str, str], ...],
    command_names: tuple[tuple[str, str], ...],
    lazy: bool,
) -> tuple[Any, Any]:
    del snapshot, command_names
    from wgsextract_cli.cli import parser as cli_parser

    builder = _REAL_BUILD_PARSER or cli_parser.build_parser
    return builder(lazy=lazy)


def cached_lazy_parser() -> tuple[Any, Any]:
    """Return a cached lazy CLI parser matching live ``settings`` and commands."""
    return _cached_parser_for(_settings_snapshot(), _command_names_snapshot(), True)


def cached_eager_parser() -> tuple[Any, Any]:
    """Return a cached full CLI parser matching live ``settings`` and commands."""
    return _cached_parser_for(_settings_snapshot(), _command_names_snapshot(), False)


def fast_run_wgsextract(*argv: str) -> None:
    """Parse and run a CLI command using a settings-keyed cached lazy parser."""
    from wgsextract_cli.cli.parser import parse_args

    args, _ = parse_args(*cached_lazy_parser(), list(argv))
    args.func(args)


def fast_parse_and_dispatch(argv: Sequence[str]) -> None:
    """Parse with the cached lazy parser and run through ``dispatch_command``."""
    from wgsextract_cli.cli.dispatch import dispatch_command
    from wgsextract_cli.cli.parser import parse_args

    args, explicit = parse_args(*cached_lazy_parser(), list(argv))
    dispatch_command(args, explicit)


def fast_bgzip(path: str | Path, text: str) -> str:
    """Write ``text`` as BGZF to ``path`` using pysam when available."""
    return fast_bgzip_bytes(path, text.encode("utf-8"))


def fast_bgzip_bytes(path: str | Path, raw: bytes) -> str:
    """Write ``raw`` bytes as BGZF to ``path`` using pysam when available."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if _pysam is not None:
        with _pysam.BGZFile(str(target), "wb") as sink:
            sink.write(raw)
        return str(target)
    from wgsextract_cli.core.tool_commands import _tool_command_parts

    bgzip = get_tool_path("bgzip")
    assert bgzip is not None
    with target.open("wb") as sink:
        subprocess.run(
            [*_tool_command_parts(bgzip), "-c"], input=raw, stdout=sink, check=True
        )
    return str(target)


def fast_bgzip_index_text(path: str | Path, text: str) -> str:
    """Write BGZF VCF ``text`` to ``path`` and create its ``.tbi`` index."""
    target = Path(path)
    raw = text.encode("utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    if _pysam is not None:
        with _pysam.BGZFile(str(target), "wb") as sink:
            sink.write(raw)
        _pysam.tabix_index(str(target), preset="vcf", force=True)
        return str(target)
    bgzip = get_tool_path("bgzip")
    tabix = get_tool_path("tabix")
    assert bgzip is not None and tabix is not None
    plain = target.with_suffix("")
    plain.write_bytes(raw)
    with target.open("wb") as sink:
        run_command([bgzip, "-c", str(plain)], stdout=sink)
    plain.unlink()
    run_command([tabix, "-f", "-p", "vcf", str(target)])
    return str(target)


def fast_bgzip_index(plain_vcf: str | Path, out: str | Path | None = None) -> str:
    """Drop-in fast replacement for ``tests.htslib_helpers.bgzip_index``."""
    source = Path(plain_vcf)
    target = Path(out or f"{plain_vcf}.gz")
    raw = source.read_bytes()
    if _pysam is not None:
        target.parent.mkdir(parents=True, exist_ok=True)
        with _pysam.BGZFile(str(target), "wb") as sink:
            sink.write(raw)
        source.unlink()
        _pysam.tabix_index(str(target), preset="vcf", force=True)
        return str(target)
    bgzip = get_tool_path("bgzip")
    tabix = get_tool_path("tabix")
    assert bgzip is not None and tabix is not None
    with target.open("wb") as sink:
        run_command([bgzip, "-c", str(source)], stdout=sink)
    source.unlink()
    run_command([tabix, "-f", "-p", "vcf", str(target)])
    return str(target)


def fast_tabix_tsv(
    path: str | Path,
    text: str,
    *,
    seq_col: int = 0,
    start_col: int = 1,
    end_col: int = 1,
    meta_char: str = "#",
) -> str:
    """Write a BGZF TSV and create its tabix ``.tbi`` index."""
    target = Path(fast_bgzip_bytes(path, text.encode("utf-8")))
    if _pysam is not None:
        _pysam.tabix_index(
            str(target),
            seq_col=seq_col,
            start_col=start_col,
            end_col=end_col,
            meta_char=meta_char,
            force=True,
        )
        return str(target)
    tabix = get_tool_path("tabix")
    assert tabix is not None
    run_command(
        [
            tabix,
            "-f",
            f"-s{seq_col + 1}",
            f"-b{start_col + 1}",
            f"-e{end_col + 1}",
            str(target),
        ]
    )
    return str(target)


def read_vcf_rows(vcf: str | Path, region: str | None = None) -> list[list[str]]:
    """Read VCF data rows; uses htslib ``TabixFile`` when ``region`` is given."""
    target = str(vcf)
    if region is not None:
        if _pysam is not None:
            with _pysam.TabixFile(target) as tbx:
                chrom = region.split(":", 1)[0]
                if chrom not in tbx.contigs:
                    return []
                return [
                    line.rstrip("\r\n").split("\t") for line in tbx.fetch(region=region)
                ]
        bcftools = get_tool_path("bcftools")
        assert bcftools is not None
        out = run_command(
            [bcftools, "view", "-H", "-r", region, target], capture_output=True
        ).stdout
        return [line.split("\t") for line in out.splitlines() if line]
    if target.endswith((".gz", ".bgz")):
        with gzip.open(target, "rt", encoding="utf-8") as stream:
            return [
                line.rstrip("\r\n").split("\t")
                for line in stream
                if line and not line.startswith("#")
            ]
    with open(target, encoding="utf-8") as stream:
        return [
            line.rstrip("\r\n").split("\t")
            for line in stream
            if line and not line.startswith("#")
        ]


def read_vcf_ids(vcf: str | Path, region: str | None = None) -> list[str]:
    return [row[2] for row in read_vcf_rows(vcf, region=region)]


def read_vcf_info(row: Sequence[str]) -> dict[str, str]:
    info_field = row[7]
    if not info_field or info_field == ".":
        return {}
    parsed: dict[str, str] = {}
    for item in info_field.split(";"):
        if "=" in item:
            key, value = item.split("=", 1)
            parsed[key] = value
        elif item:
            parsed[item] = ""
    return parsed


def read_vcf_gt(row: Sequence[str], sample_index: int = 0) -> str:
    if len(row) <= 9 + sample_index:
        return "."
    fmt_keys = row[8].split(":")
    if "GT" not in fmt_keys:
        return "."
    idx = fmt_keys.index("GT")
    values = row[9 + sample_index].split(":")
    return values[idx] if idx < len(values) else "."


_FIXED_VCF_COLS = {
    "%CHROM": 0,
    "%POS": 1,
    "%ID": 2,
    "%REF": 3,
    "%ALT": 4,
    "%FILTER": 6,
}

_BCFTOOLS_BUILTIN_QUERY_TAGS = frozenset(
    {
        "CHROM",
        "POS",
        "POS0",
        "END",
        "END0",
        "ID",
        "REF",
        "ALT",
        "FIRST_ALT",
        "QUAL",
        "FILTER",
        "INFO",
        "FORMAT",
        "LINE",
        "TYPE",
        "MASK",
        "N_ALT",
        "N_SAMPLES",
        "N_PASS",
        "N_MISSING",
        "AC",
        "AN",
        "AF",
        "MAF",
        "MAC",
        "TBCSQ",
        "BCSQ",
        "IUPACGT",
        "TGT",
        "PBINOM",
        "SAMPLE",
    }
)

_EMULATED_INFO_TYPES = frozenset({"String", "Integer", "Float", "Flag", "Character"})


def _parse_info_header_entry(line: str) -> tuple[str, str] | None:
    if not line.startswith("##INFO=<"):
        return None
    body = line.rstrip("\r\n")
    if not body.endswith(">"):
        return None
    inner = body[len("##INFO=<") : -1]
    fields: dict[str, str] = {}
    in_quotes = False
    escaped = False
    start = 0
    for idx, ch in enumerate(inner):
        if escaped:
            escaped = False
        elif ch == "\\" and in_quotes:
            escaped = True
        elif ch == '"':
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            part = inner[start:idx]
            if "=" in part:
                key, value = part.split("=", 1)
                fields[key] = value
            start = idx + 1
    part = inner[start:]
    if "=" in part:
        key, value = part.split("=", 1)
        fields[key] = value
    tag_id = fields.get("ID")
    tag_type = fields.get("Type")
    if not tag_id or not tag_type:
        return None
    return tag_id, tag_type


def _is_canonical_bcftools_float_list(raw_val: str) -> bool:
    for item in raw_val.split(","):
        if item == ".":
            continue
        try:
            parsed = float(item)
            if not math.isfinite(parsed):
                return False
            f32 = struct.unpack("f", struct.pack("f", parsed))[0]
        except (ValueError, OverflowError, struct.error):
            return False
        if item != f"{f32:g}":
            return False
    return True


def _is_canonical_bcftools_int_list(raw_val: str) -> bool:
    for item in raw_val.split(","):
        if item == ".":
            continue
        try:
            parsed = int(item)
        except ValueError:
            return False
        if not (-(2**31) + 7 < parsed <= 2**31 - 1) or item != str(parsed):
            return False
    return True


def _try_query_vcf_colon_format(vcf: str | Path, fmt: str) -> list[str] | None:
    """In-process ``bcftools query -f`` emulation for provably equivalent formats.

    Returns ``None`` when any format token, header declaration, or data value
    falls outside the strictly verified subset so callers fall back to real
    ``bcftools query``.
    """
    if not fmt.endswith("\n") or "\n" in fmt[:-1] or fmt == "\n":
        return None
    tokens = fmt[:-1].split(":")
    info_tags: set[str] = set()
    for tok in tokens:
        if tok in _FIXED_VCF_COLS or tok == "[%GT]":
            continue
        if (
            tok.startswith("%")
            and tok[1:].isidentifier()
            and tok[1:] not in _BCFTOOLS_BUILTIN_QUERY_TAGS
        ):
            info_tags.add(tok[1:])
            continue
        return None

    target = str(vcf)
    if not target.endswith((".vcf", ".vcf.gz", ".vcf.bgz")):
        return None

    opener: Callable[..., Any] = gzip.open if target.endswith((".gz", ".bgz")) else open
    info_types: dict[str, str] = {}
    saw_header = False
    n_samples = 0
    rows_out: list[str] = []
    try:
        with opener(target, "rt", encoding="utf-8") as stream:
            for line in stream:
                if not line:
                    continue
                if line.startswith("##"):
                    entry = _parse_info_header_entry(line)
                    if entry is not None:
                        info_types[entry[0]] = entry[1]
                    continue
                if line.startswith("#CHROM\t"):
                    header_cols = line.rstrip("\r\n").split("\t")
                    if len(header_cols) < 8 or len(header_cols) == 9:
                        return None
                    n_samples = max(0, len(header_cols) - 9)
                    if any(
                        info_types.get(tag) not in _EMULATED_INFO_TYPES
                        for tag in info_tags
                    ):
                        return None
                    saw_header = True
                    continue
                if line.startswith("#"):
                    continue
                if not saw_header:
                    return None
                row = line.rstrip("\r\n").split("\t")
                expected_cols = 8 if n_samples == 0 else 9 + n_samples
                if len(row) != expected_cols:
                    return None
                info = read_vcf_info(row) if info_tags else {}
                parts: list[str] = []
                for tok in tokens:
                    if tok in _FIXED_VCF_COLS:
                        val = row[_FIXED_VCF_COLS[tok]]
                        if not val:
                            return None
                        parts.append(val)
                    elif tok == "[%GT]":
                        if n_samples == 0:
                            parts.append("")
                        else:
                            fmt_keys = row[8].split(":")
                            if "GT" not in fmt_keys:
                                parts.append("." * n_samples)
                            else:
                                gt_idx = fmt_keys.index("GT")
                                gts: list[str] = []
                                for sample_idx in range(n_samples):
                                    sample_vals = row[9 + sample_idx].split(":")
                                    if (
                                        gt_idx >= len(sample_vals)
                                        or not sample_vals[gt_idx]
                                    ):
                                        return None
                                    gts.append(sample_vals[gt_idx])
                                parts.append("".join(gts))
                    else:
                        tag = tok[1:]
                        tag_type = info_types[tag]
                        if tag_type == "Flag":
                            if tag not in info:
                                parts.append(".")
                            elif info[tag] == "":
                                parts.append("1")
                            else:
                                return None
                        elif tag not in info:
                            parts.append(".")
                        else:
                            raw_val = info[tag]
                            if not raw_val:
                                return None
                            if (
                                tag_type == "Float"
                                and not _is_canonical_bcftools_float_list(raw_val)
                            ):
                                return None
                            if (
                                tag_type == "Integer"
                                and not _is_canonical_bcftools_int_list(raw_val)
                            ):
                                return None
                            parts.append(raw_val)
                rows_out.append(":".join(parts))
    except (OSError, EOFError, UnicodeDecodeError):
        return None

    if not saw_header:
        return None
    return "\n".join(rows_out).split()


def query_vcf_colon_format(vcf: str | Path, fmt: str = "%ID\n") -> list[str]:
    """Fast drop-in for ``bcftools query -f`` on colon-separated field formats."""
    emulated = _try_query_vcf_colon_format(vcf, fmt)
    if emulated is not None:
        return emulated
    bcftools = get_tool_path("bcftools")
    assert bcftools is not None
    res = run_command([bcftools, "query", "-f", fmt, str(vcf)], capture_output=True)
    return res.stdout.split()


def read_vcf_calls(vcf: str | Path, region: str | None = None) -> list[tuple[str, ...]]:
    """Fast drop-in replacement for ``tests.htslib_helpers.vcf_calls``."""
    return [
        (row[0], row[1], row[3], row[4], read_vcf_gt(row))
        for row in read_vcf_rows(vcf, region=region)
    ]


def prepared_multi_tool_files(
    content: bytes,
    tools: Sequence[str],
    names: tuple[str, ...],
    build: Callable[[Path], None],
    *,
    extra_sources: Sequence[Path] = (),
) -> Path | None:
    """Atomic, wrapper-safe prepared cache keyed on helper sources, ``pixi.lock``,
    and every named tool binary digest. Returns ``None`` if any tool is a wrapper.
    """
    if not tools or not all(cacheable_tool(tool) for tool in tools):
        return None
    parts = [content, b"\0", _HELPER_SOURCE]
    for source in extra_sources:
        parts.extend((b"\0", source.read_bytes()))
    for tool in tools[1:]:
        parts.extend((b"\0", _file_digest(tool)))
    return prepared_files(b"".join(parts), tools[0], names, build)


class _CompletedProcess:
    """Minimal Popen-compatible result for synchronous in-process CLI runs."""

    def __init__(
        self,
        args: list[str],
        returncode: int,
        stdout: Any,
        stderr: Any,
        *,
        stdout_data: str | bytes | None = None,
        stderr_data: str | bytes | None = None,
    ) -> None:
        self.args = args
        self.pid = 0
        self.returncode: int | None = returncode
        self.stdin: Any = None
        self.stdout = stdout
        self.stderr = stderr
        self._stdout_data = stdout_data
        self._stderr_data = stderr_data

    def poll(self) -> int | None:
        return self.returncode

    def _internal_poll(self, *_args: Any, **_kwargs: Any) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        assert self.returncode is not None
        return self.returncode

    def communicate(
        self, input: Any = None, timeout: float | None = None
    ) -> tuple[Any, Any]:
        del input, timeout
        return self._stdout_data, self._stderr_data

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    offset = 0
    while offset < len(view):
        offset += os.write(fd, view[offset:])


def _is_regular_file_fd(fd: int) -> bool:
    try:
        return stat.S_ISREG(os.fstat(fd).st_mode)
    except OSError:
        return False


def _file_object_fd(target: Any) -> int | None:
    fileno = getattr(target, "fileno", None)
    if not callable(fileno):
        return None
    try:
        fd = fileno()
    except (OSError, ValueError, io.UnsupportedOperation):
        return None
    return fd if isinstance(fd, int) else None


def _start_fd_drain(fd: int, raw: bytes) -> None:
    try:
        duped = os.dup(fd)
    except OSError:
        return

    def _drain() -> None:
        try:
            _write_all_fd(duped, raw)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                os.close(duped)

    from wgsextract_cli.core.execution_context import context_thread

    try:
        context_thread(_drain, name="in-process-cli-drain", daemon=True).start()
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(duped)
        raise


def _deliver_stream(
    target: Any, content: str, *, text: bool, fallback_stream: Any
) -> tuple[Any, str | bytes | None]:
    if target == subprocess.PIPE:
        data: str | bytes = content if text else content.encode("utf-8")
        stream: Any = (
            io.StringIO(content) if text else io.BytesIO(content.encode("utf-8"))
        )
        return stream, data
    if target == subprocess.DEVNULL:
        return None, None
    if target is None:
        if content and fallback_stream is not None:
            with contextlib.suppress(OSError, ValueError):
                fallback_stream.write(content)
                fallback_stream.flush()
        return None, None
    raw = content.encode("utf-8")
    if isinstance(target, int):
        if not raw:
            return None, None
        if _is_regular_file_fd(target):
            with contextlib.suppress(OSError):
                _write_all_fd(target, raw)
            return None, None
        _start_fd_drain(target, raw)
        return None, None
    if hasattr(target, "write"):
        if not content:
            return None, None
        fd = _file_object_fd(target)
        if fd is not None and not _is_regular_file_fd(fd):
            with contextlib.suppress(OSError):
                if hasattr(target, "flush"):
                    target.flush()
            encoding = (
                getattr(target, "encoding", None)
                if isinstance(target, io.TextIOBase)
                else None
            )
            payload = content.encode(encoding or "utf-8") if encoding else raw
            _start_fd_drain(fd, payload)
            return None, None
        is_text = isinstance(target, io.TextIOBase) or (
            text and "b" not in getattr(target, "mode", "")
        )
        with contextlib.suppress(OSError):
            target.write(content if is_text else raw)
            if hasattr(target, "flush"):
                target.flush()
    return None, None


def _is_wgsextract_cli_command(cmd: Sequence[str]) -> bool:
    """Match only the exact running Python interpreter invoking ``wgsextract_cli``."""
    if len(cmd) < 3 or cmd[1] != "-m" or cmd[2] not in _CLI_MODULES:
        return False
    try:
        return Path(cmd[0]).resolve() == _PYTHON_EXECUTABLE
    except OSError:
        return False


def _split_lease_arg(argv: Sequence[str]) -> tuple[list[str], str | None]:
    tokens = list(argv)
    if tokens and tokens[0].startswith(WORKSPACE_LEASE_ARGUMENT):
        return tokens[1:], tokens[0][len(WORKSPACE_LEASE_ARGUMENT) :]
    return tokens, None


@contextlib.contextmanager
def _capture_stdio_fds() -> Iterator[list[str]]:
    """Redirect OS fds 1/2 and ``sys.stdout``/``sys.stderr`` to temp files.

    Captures Python writes, direct fd 1/2 writes, and output from native child
    processes inheriting stdout/stderr, while keeping real file descriptors on
    ``sys.stdout`` and ``sys.stderr`` so ``stdout_reserved()`` exercises its
    production fd-redirection path.
    """
    captured = ["", ""]
    saved_py_stdout = sys.stdout
    saved_py_stderr = sys.stderr
    for stream in (saved_py_stdout, saved_py_stderr, sys.__stdout__, sys.__stderr__):
        if stream is not None:
            with contextlib.suppress(OSError, ValueError):
                stream.flush()

    with (
        tempfile.TemporaryFile(mode="w+b") as out_tmp,
        tempfile.TemporaryFile(mode="w+b") as err_tmp,
    ):
        saved_fd1 = os.dup(1)
        try:
            saved_fd2 = os.dup(2)
        except BaseException:
            os.close(saved_fd1)
            raise
        py_out: Any = None
        py_err: Any = None
        try:
            os.dup2(out_tmp.fileno(), 1)
            os.dup2(err_tmp.fileno(), 2)
            py_out = open(  # noqa: SIM115
                1, "w", encoding="utf-8", errors="replace", closefd=False
            )
            py_err = open(  # noqa: SIM115
                2, "w", encoding="utf-8", errors="replace", closefd=False
            )
            sys.stdout = py_out
            sys.stderr = py_err
            yield captured
        finally:
            for stream in (
                sys.stdout,
                sys.stderr,
                py_out,
                py_err,
                sys.__stdout__,
                sys.__stderr__,
            ):
                if stream is not None:
                    with contextlib.suppress(OSError, ValueError):
                        stream.flush()
            sys.stdout = saved_py_stdout
            sys.stderr = saved_py_stderr
            for stream in (py_out, py_err):
                if stream is not None:
                    with contextlib.suppress(OSError, ValueError):
                        stream.close()
            try:
                os.dup2(saved_fd1, 1)
            finally:
                try:
                    os.dup2(saved_fd2, 2)
                finally:
                    os.close(saved_fd1)
                    os.close(saved_fd2)
            out_tmp.seek(0)
            err_tmp.seek(0)
            out_reader = io.TextIOWrapper(
                out_tmp, encoding="utf-8", errors="replace", newline=None
            )
            try:
                captured[0] = out_reader.read()
            finally:
                out_reader.detach()
            err_reader = io.TextIOWrapper(
                err_tmp, encoding="utf-8", errors="replace", newline=None
            )
            try:
                captured[1] = err_reader.read()
            finally:
                err_reader.detach()


def run_cli_in_process(
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    admitted_by: str | None = None,
) -> tuple[int, str, str]:
    """Run ``wgsextract_cli.main.main`` in-process, returning ``(code, stdout, stderr)``.

    Isolates config path, settings, root logging handlers, stop state, and
    ContextVars identically to a fresh subprocess while capturing OS file
    descriptors 1 and 2 (including direct fd writes and inherited native
    subprocess output) and keeping real fds on ``sys.stdout``/``sys.stderr``.
    """
    global _REAL_BUILD_PARSER
    from wgsextract_cli.cli import parser as cli_parser
    from wgsextract_cli.main import main

    tokens, parsed_lease = _split_lease_arg(args)
    lease = admitted_by if admitted_by is not None else parsed_lease

    saved_config_path = config_module._PROCESS_CONFIG.path
    saved_config_values = copy.deepcopy(config_module._PROCESS_CONFIG.values)
    saved_config_loaded = config_module._PROCESS_CONFIG.loaded
    saved_stop_state = (stop.signum, stop._delivered, stop._installed)
    root_logger = logging.getLogger()
    saved_handlers = root_logger.handlers[:]
    saved_level = root_logger.level
    saved_env: dict[str, str | None] | None = None
    if env is not None:
        saved_env = {}
        all_keys = set(os.environ) | set(env)
        for key in all_keys:
            old_val = os.environ.get(key)
            new_val = env.get(key)
            if old_val != new_val:
                saved_env[key] = old_val
                if new_val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = new_val

    prev_build_parser = cli_parser.build_parser
    if _REAL_BUILD_PARSER is None:
        _REAL_BUILD_PARSER = prev_build_parser

    def _cached_build_parser(*p_args: Any, **p_kwargs: Any) -> tuple[Any, Any]:
        if p_kwargs.get("lazy") and not p_args and len(p_kwargs) == 1:
            return cached_lazy_parser()
        assert _REAL_BUILD_PARSER is not None
        return _REAL_BUILD_PARSER(*p_args, **p_kwargs)

    captured = ["", ""]
    code = 0
    # Detach existing handlers before basicConfig(force=True) so pytest's caplog
    # handler is never closed by configure_logging().
    root_logger.handlers.clear()
    cli_parser.build_parser = _cached_build_parser  # type: ignore[assignment]
    try:
        ctx = contextvars.Context()
        with _capture_stdio_fds() as captured:
            try:
                ctx.run(main, tokens, admitted_by=lease)
            except SystemExit as exc:
                if exc.code is None:
                    code = 0
                elif isinstance(exc.code, int):
                    code = exc.code
                else:
                    if sys.stderr is not None:
                        sys.stderr.write(f"{exc.code}\n")
                    code = 1
    finally:
        cli_parser.build_parser = prev_build_parser
        for handler in root_logger.handlers[:]:
            root_logger.removeHandler(handler)
            with contextlib.suppress(Exception):
                handler.close()
        root_logger.handlers[:] = saved_handlers
        root_logger.setLevel(saved_level)
        if saved_env is not None:
            for key, old_val in saved_env.items():
                if old_val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old_val
        config_module._PROCESS_CONFIG.path = saved_config_path
        config_module._PROCESS_CONFIG.values = saved_config_values
        config_module._PROCESS_CONFIG.loaded = saved_config_loaded
        stop.signum, stop._delivered, stop._installed = saved_stop_state

    return code, captured[0], captured[1]


def install_in_process_cli_children(monkeypatch: pytest.MonkeyPatch) -> None:
    """Intercept child ``[sys.executable, '-m', 'wgsextract_cli...']`` launches
    at ``ProcessRegistry.spawn`` and run them in-process on the main thread.
    """
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = [str(part) for part in cmd]
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        compatible_stdin = stdin in (None, subprocess.DEVNULL)
        if (
            threading.current_thread() is threading.main_thread()
            and same_cwd
            and compatible_stdin
            and _is_wgsextract_cli_command(cmd_list)
        ):
            code, stdout_text, stderr_text = run_cli_in_process(
                cmd_list[3:], env=kwargs.get("env")
            )
            text = bool(kwargs.get("text") or kwargs.get("encoding"))
            stdout_target = kwargs.get("stdout")
            stderr_target = kwargs.get("stderr")
            if stderr_target == subprocess.STDOUT:
                stdout_text += stderr_text
                stderr_text = ""
                stderr_target = None
            out_stream, out_data = _deliver_stream(
                stdout_target,
                stdout_text,
                text=text,
                fallback_stream=sys.stdout,
            )
            err_stream, err_data = _deliver_stream(
                stderr_target,
                stderr_text,
                text=text,
                fallback_stream=sys.stderr,
            )
            return _CompletedProcess(
                cmd_list,
                code,
                out_stream,
                err_stream,
                stdout_data=out_data,
                stderr_data=err_data,
            )
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


@pytest.fixture
def in_process_cli_children(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run child ``wgsextract_cli`` CLI subcommands in-process."""
    install_in_process_cli_children(monkeypatch)
