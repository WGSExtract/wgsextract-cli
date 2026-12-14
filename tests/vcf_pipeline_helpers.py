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

import functools
import gzip
import hashlib
import math
import struct
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from tests.fakes.in_process_cli import (
    _CompletedProcess as _CompletedProcess,
)
from tests.fakes.in_process_cli import (
    _deliver_stream as _deliver_stream,
)
from tests.fakes.in_process_cli import (
    _is_wgsextract_cli_command as _is_wgsextract_cli_command,
)
from tests.fakes.in_process_cli import (
    in_process_cli_children as in_process_cli_children,
)
from tests.fakes.in_process_cli import (
    install_in_process_cli_children as install_in_process_cli_children,
)
from tests.fakes.in_process_cli import (
    run_cli_in_process as run_cli_in_process,
)
from tests.prepared_data import cacheable_tool, prepared_files
from wgsextract_cli.cli import parser as _cli_parser
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import run_command

_REAL_BUILD_PARSER = _cli_parser.build_parser

# Every ``settings`` key read by ``build_parser`` and its registrations.
# Excluding per-test keys like ``state_directory`` lets the cached parser hit
# across isolated-home tests while invalidating whenever any parser default changes.
_PARSER_SETTINGS_KEYS = (
    "atomic_outputs",
    "debug_mode",
    "default_input_vcf",
    "input_path",
    "keep_awake",
    "log_dir",
    "memory_limit",
    "output_directory",
    "quiet_mode",
    "reference_fasta",
    "temp_directory",
)

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_HELPER_SOURCE = Path(__file__).read_bytes()


@functools.cache
def _file_digest(path: str) -> bytes:
    return hashlib.sha256(Path(path).read_bytes()).digest()


def _settings_snapshot() -> tuple[tuple[str, str], ...]:
    return tuple((key, repr(settings.get(key))) for key in _PARSER_SETTINGS_KEYS)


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
    return _REAL_BUILD_PARSER(lazy=lazy)


def cached_lazy_parser() -> tuple[Any, Any]:
    """Return a cached lazy CLI parser matching live ``settings`` and commands."""
    return _cached_parser_for(_settings_snapshot(), _command_names_snapshot(), True)


def cached_eager_parser() -> tuple[Any, Any]:
    """Return a cached full CLI parser matching live ``settings`` and commands."""
    return _cached_parser_for(_settings_snapshot(), _command_names_snapshot(), False)


def install_cached_build_parser(monkeypatch: Any) -> None:
    """Route ``cli.parser.build_parser`` through the settings-keyed parser cache."""

    def _cached(*, lazy: bool = False) -> tuple[Any, Any]:
        return cached_lazy_parser() if lazy else cached_eager_parser()

    monkeypatch.setattr(_cli_parser, "build_parser", _cached)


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
