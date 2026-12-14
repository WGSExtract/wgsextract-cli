"""In-process libhts (pysam) acceleration for read-only bcftools/tabix queries.

Intercepts exact, deterministic metadata queries and tabix indexing calls at
``ProcessRegistry.spawn`` using the same htslib C library (via ``pysam``) when
installed, falling back to the configured external binary on any unknown flag,
non-standard I/O target, missing ``.tbi``, wrapper executable, or parse error.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.in_process_cli import _CompletedProcess, _deliver_stream
from tests.prepared_data import cacheable_tool
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.pixi_lock import file_stamp

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_PYSAM_LOCK = threading.Lock()
_VERSION_CACHE: dict[tuple[Path, object], tuple[int, str, str]] = {}
_INTERCEPTED_TOOLS = frozenset({"bcftools", "tabix"})


def _configured_cacheable_path(tool_name: str) -> Path | None:
    configured = get_tool_path(tool_name)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_resolved_tool(
    exe: str,
    expected: Path | None,
    *,
    path_env: str | None = None,
) -> Path | None:
    if expected is None:
        return None
    try:
        candidate = (
            shutil.which(exe, path=path_env)
            if os.sep not in exe and "/" not in exe
            else exe
        )
        if candidate and Path(candidate).resolve() == expected:
            return expected
    except OSError:
        return None
    return None


def _run_pysam_query(
    cmd: list[str],
    *,
    bcftools_expected: Path | None = None,
    tabix_expected: Path | None = None,
    pre_resolved: bool = False,
    path_env: str | None = None,
) -> tuple[int, str, str] | None:
    """Execute a strictly matched libhts query via pysam, or return ``None``."""
    if _pysam is None or len(cmd) < 2:
        return None

    exe = cmd[0]
    exe_stem = Path(exe).stem.lower()
    if exe_stem not in _INTERCEPTED_TOOLS:
        return None

    bcftools_path = (
        _matches_resolved_tool(
            exe,
            bcftools_expected
            if pre_resolved
            else _configured_cacheable_path("bcftools"),
            path_env=path_env,
        )
        if exe_stem == "bcftools"
        else None
    )
    if bcftools_path is not None:
        args = cmd[1:]
        if args == ["--version"]:
            key = (bcftools_path, file_stamp(bcftools_path))
            cached = _VERSION_CACHE.get(key)
            if cached is not None:
                return cached
            proc = subprocess.run(
                [str(bcftools_path), "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            if proc.returncode == 0:
                result = (0, proc.stdout, proc.stderr)
                _VERSION_CACHE[key] = result
                return result
            return None

        # bcftools view [-h | --no-version -h] <path>
        if (len(args) == 3 and args[0] == "view" and args[1] == "-h") or (
            len(args) == 4
            and args[0] == "view"
            and args[1] == "--no-version"
            and args[2] == "-h"
        ):
            target = args[-1]
            if target == "-" or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.VariantFile(target) as vf:
                        return (0, str(vf.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

        # bcftools query -l <path>
        if len(args) == 3 and args[0] == "query" and args[1] == "-l":
            target = args[2]
            if target == "-" or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.VariantFile(target) as vf:
                        samples = list(vf.header.samples)
                    out = "\n".join(samples) + "\n" if samples else ""
                    return (0, out, "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

        # bcftools index -s <path> / bcftools index --nrecords <path>
        if len(args) == 3 and args[0] == "index" and args[1] in ("-s", "--nrecords"):
            target = args[2]
            tbi = Path(f"{target}.tbi")
            csi = Path(f"{target}.csi")
            if (
                target == "-"
                or not Path(target).is_file()
                or not tbi.is_file()
                or csi.is_file()
            ):
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    if args[1] == "--nrecords":
                        with _pysam.TabixFile(target) as tbx:
                            total = sum(
                                sum(1 for _ in tbx.fetch(chrom))
                                for chrom in tbx.contigs
                            )
                        return (0, f"{total}\n", "")
                    with (
                        _pysam.VariantFile(target) as vf,
                        _pysam.TabixFile(target) as tbx,
                    ):
                        lines: list[str] = []
                        for chrom in tbx.contigs:
                            count = sum(1 for _ in tbx.fetch(chrom))
                            if count <= 0:
                                continue
                            contig = vf.header.contigs.get(chrom)
                            length = (
                                str(contig.length)
                                if contig is not None and contig.length is not None
                                else "."
                            )
                            lines.append(f"{chrom}\t{length}\t{count}\n")
                        return (0, "".join(lines), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

        return None

    tabix_path = (
        _matches_resolved_tool(
            exe,
            tabix_expected if pre_resolved else _configured_cacheable_path("tabix"),
            path_env=path_env,
        )
        if exe_stem == "tabix"
        else None
    )
    if tabix_path is not None:
        args = cmd[1:]
        # tabix -l <path>
        if len(args) == 2 and args[0] == "-l":
            target = args[1]
            if not Path(target).is_file() or not Path(f"{target}.tbi").is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.TabixFile(target) as tbx:
                        contigs = list(tbx.contigs)
                    out = "\n".join(contigs) + "\n" if contigs else ""
                    return (0, out, "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

        # tabix [-f] -p vcf <path>
        if args in (["-f", "-p", "vcf", args[-1]], ["-p", "vcf", args[-1]]):
            target = args[-1]
            force = args[0] == "-f"
            if not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    _pysam.tabix_index(target, preset="vcf", force=force)
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

        # tabix -f -s 1 -b 2 -e 2 <path>  or  tabix -f -s1 -b2 -e2 <path>
        if (len(args) == 8 and args[:7] == ["-f", "-s", "1", "-b", "2", "-e", "2"]) or (
            len(args) == 5 and args[:4] == ["-f", "-s1", "-b2", "-e2"]
        ):
            target = args[-1]
            if not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    _pysam.tabix_index(
                        target,
                        seq_col=0,
                        start_col=1,
                        end_col=1,
                        force=True,
                    )
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

    return None


def install_fast_htslib_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route strictly matched read-only bcftools/tabix queries through pysam."""
    if _pysam is None:
        return
    # Resolve direct cacheable binaries once before patching spawn so the hook
    # never calls get_tool_path() inside ProcessRegistry.spawn (avoiding
    # pixi_tools._metadata_lock re-entrancy on unrelated subprocesses).
    bcftools_expected = _configured_cacheable_path("bcftools")
    tabix_expected = _configured_cacheable_path("tabix")
    if bcftools_expected is None and tabix_expected is None:
        return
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
        if same_cwd and compatible_stdin:
            env = kwargs.get("env")
            path_env = env.get("PATH") if isinstance(env, Mapping) else None
            result = _run_pysam_query(
                cmd_list,
                bcftools_expected=bcftools_expected,
                tabix_expected=tabix_expected,
                pre_resolved=True,
                path_env=path_env,
            )
            if result is not None:
                code, stdout_text, stderr_text = result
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
                    fallback_stream=None,
                )
                err_stream, err_data = _deliver_stream(
                    stderr_target,
                    stderr_text,
                    text=text,
                    fallback_stream=None,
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
