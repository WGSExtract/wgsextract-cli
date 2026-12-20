"""Y extractions of a female sample say they hold no Y-DNA."""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests._vcf_cli_helpers import (
    fast_run_wgsextract as run_wgsextract,
)
from tests.htslib_helpers import needs_htslib
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import run_command

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL


def _get_pysam() -> Any | None:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        try:
            import pysam as mod
        except ImportError:  # pragma: no cover - Windows/minimal fallback
            _PYSAM_MOD = None
        else:
            _PYSAM_MOD = mod
    return _PYSAM_MOD


def _resolve_pinned_tool(tool: str) -> Path | None:
    from tests.prepared_data import cacheable_tool

    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_tool(exe: str, expected: Path | None, path_env: str) -> bool:
    if expected is None:
        return False
    try:
        candidate = (
            shutil.which(exe, path=path_env)
            if os.sep not in exe and "/" not in exe
            else exe
        )
        return bool(candidate and Path(candidate).resolve() == expected)
    except OSError:
        return False


def _same_cwd(cwd: Any) -> bool:
    if cwd is None:
        return True
    if not isinstance(cwd, str) or not cwd:
        return False
    candidate = Path(cwd)
    try:
        if not candidate.is_dir():
            return False
        return candidate.resolve() == Path.cwd().resolve()
    except OSError:
        return False


def _is_bgzf_file(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            fixed = stream.read(12)
            if len(fixed) < 12 or fixed[:4] != b"\x1f\x8b\x08\x04":
                return False
            xlen = struct.unpack("<H", fixed[10:12])[0]
            extra = stream.read(xlen)
            if len(extra) < xlen:
                return False
    except OSError:
        return False
    pos = 0
    while pos + 4 <= len(extra):
        si1, si2, slen = (
            extra[pos],
            extra[pos + 1],
            struct.unpack("<H", extra[pos + 2 : pos + 4])[0],
        )
        pos += 4
        if pos + slen > len(extra):
            return False
        if si1 == ord("B") and si2 == ord("C") and slen == 2:
            return True
        pos += slen
    return False


def _is_positive_ascii_int(value: str) -> bool:
    return value.isascii() and value.isdigit() and int(value) > 0


@pytest.fixture(autouse=True)
def _fast_extract_y_female_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    from tests._vcf_cli_helpers import install_cached_build_parser
    from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
    from tests.session_probe_cache import install_session_probe_cache
    from wgsextract_cli.core import process_registry

    install_cached_build_parser(monkeypatch)
    samtools_expected = _resolve_pinned_tool("samtools")
    sambamba_expected = _resolve_pinned_tool("sambamba")
    trusted: list[Any] = []
    if _get_pysam() is not None and (
        samtools_expected is not None or sambamba_expected is not None
    ):
        prev_spawn = process_registry.ProcessRegistry.spawn

        def _spawn(
            self: process_registry.ProcessRegistry,
            key: str,
            command: Sequence[Any],
            *,
            new_group: bool = True,
            factory: Any = None,
            **kwargs: Any,
        ) -> Any:
            if (
                factory is None
                and not kwargs.get("shell")
                and kwargs.get("executable") is None
                and isinstance(command, Sequence)
                and not isinstance(command, (str, bytes))
                and len(command) >= 3
                and isinstance(command[0], str)
                and kwargs.get("stdin") in (None, subprocess.DEVNULL)
                and kwargs.get("stderr") != subprocess.STDOUT
                and _same_cwd(kwargs.get("cwd"))
            ):
                env = kwargs.get("env")
                if isinstance(env, Mapping) and isinstance(env.get("PATH"), str):
                    is_samtools = _matches_tool(
                        command[0], samtools_expected, env["PATH"]
                    )
                    is_sambamba = not is_samtools and _matches_tool(
                        command[0], sambamba_expected, env["PATH"]
                    )
                    if is_samtools or is_sambamba:
                        str_args: list[str] = []
                        for part in command[1:]:
                            raw = (
                                os.fspath(part)
                                if isinstance(part, os.PathLike)
                                else part
                            )
                            if not isinstance(raw, str):
                                str_args = []
                                break
                            str_args.append(raw)
                        out_text: str | None = None
                        pysam = _get_pysam()
                        if pysam is not None and str_args:
                            # Delegate plain `view -H` / `-h` per #2297 guardrails.
                            if (
                                is_samtools
                                and len(str_args) == 4
                                and str_args[:3] == ["quickcheck", "-v", "-u"]
                                and not str_args[3].startswith("-")
                                and Path(str_args[3]).is_file()
                                and _is_bgzf_file(Path(str_args[3]))
                            ):
                                with _PYSAM_LOCK:
                                    prev = pysam.set_verbosity(0)
                                    try:
                                        out_text = pysam.quickcheck(
                                            "-v", "-u", str_args[3]
                                        )
                                    except (
                                        OSError,
                                        ValueError,
                                        pysam.SamtoolsError,
                                    ):
                                        out_text = None
                                    finally:
                                        pysam.set_verbosity(prev)
                            elif (
                                is_samtools
                                and len(str_args) == 2
                                and str_args[0] == "idxstats"
                                and not str_args[1].startswith("-")
                                and Path(str_args[1]).is_file()
                                and Path(f"{str_args[1]}.bai").is_file()
                                and _is_bgzf_file(Path(str_args[1]))
                            ):
                                with _PYSAM_LOCK:
                                    prev = pysam.set_verbosity(0)
                                    try:
                                        out_text = pysam.idxstats(str_args[1])
                                    except (
                                        OSError,
                                        ValueError,
                                        pysam.SamtoolsError,
                                    ):
                                        out_text = None
                                    finally:
                                        pysam.set_verbosity(prev)
                            elif (
                                is_samtools
                                and len(str_args) == 8
                                and str_args[:3] == ["view", "-bh", "-@"]
                                and _is_positive_ascii_int(str_args[3])
                                and str_args[4] == "-o"
                                and all(not p.startswith("-") for p in str_args[5:])
                                and "," not in str_args[7]
                            ):
                                out_bam, in_bam, region = str_args[5:8]
                                out_path = Path(out_bam)
                                if (
                                    Path(in_bam).is_file()
                                    and Path(f"{in_bam}.bai").is_file()
                                    and _is_bgzf_file(Path(in_bam))
                                    and out_path.parent.is_dir()
                                    and not out_path.is_dir()
                                ):
                                    staged_out: Path | None = None
                                    with _PYSAM_LOCK:
                                        prev = pysam.set_verbosity(0)
                                        try:
                                            fd, tmp_name = tempfile.mkstemp(
                                                prefix=f".{out_path.name}.",
                                                suffix=".tmp",
                                                dir=str(out_path.parent),
                                            )
                                            staged_out = Path(tmp_name)
                                            os.close(fd)
                                            with pysam.AlignmentFile(
                                                in_bam, "rb"
                                            ) as src:
                                                with pysam.AlignmentFile(
                                                    str(staged_out),
                                                    "wb",
                                                    template=src,
                                                ) as dst:
                                                    for rec in src.fetch(region):
                                                        dst.write(rec)
                                            os.replace(staged_out, out_path)
                                            staged_out = None
                                            out_text = ""
                                        except (
                                            OSError,
                                            ValueError,
                                            KeyError,
                                            pysam.SamtoolsError,
                                        ):
                                            if staged_out is not None:
                                                staged_out.unlink(missing_ok=True)
                                            out_text = None
                                        finally:
                                            pysam.set_verbosity(prev)
                            elif (
                                is_sambamba
                                and len(str_args) == 4
                                and str_args[:2] == ["index", "-t"]
                                and _is_positive_ascii_int(str_args[2])
                                and not str_args[3].startswith("-")
                                and Path(str_args[3]).is_file()
                                and _is_bgzf_file(Path(str_args[3]))
                            ) or (
                                is_samtools
                                and str_args[0] == "index"
                                and (
                                    (
                                        len(str_args) == 2
                                        and not str_args[1].startswith("-")
                                    )
                                    or (
                                        len(str_args) == 4
                                        and str_args[1] == "-@"
                                        and _is_positive_ascii_int(str_args[2])
                                        and not str_args[3].startswith("-")
                                    )
                                )
                                and Path(str_args[-1]).is_file()
                                and _is_bgzf_file(Path(str_args[-1]))
                            ):
                                with _PYSAM_LOCK:
                                    prev = pysam.set_verbosity(0)
                                    try:
                                        pysam.index(str_args[-1])
                                        out_text = ""
                                    except (
                                        OSError,
                                        ValueError,
                                        pysam.SamtoolsError,
                                    ):
                                        out_text = None
                                    finally:
                                        pysam.set_verbosity(prev)
                        if out_text is not None:
                            is_text = bool(
                                kwargs.get("text")
                                or kwargs.get("universal_newlines")
                                or kwargs.get("encoding")
                                or kwargs.get("errors")
                            )
                            stdout_stream, stdout_data = _deliver_stream(
                                kwargs.get("stdout"),
                                out_text,
                                text=is_text,
                                fallback_stream=sys.stdout,
                            )
                            stderr_stream, stderr_data = _deliver_stream(
                                kwargs.get("stderr"),
                                "",
                                text=is_text,
                                fallback_stream=sys.stderr,
                            )
                            return _CompletedProcess(
                                [str(part) for part in command],
                                0,
                                stdout=stdout_stream,
                                stderr=stderr_stream,
                                stdout_data=stdout_data,
                                stderr_data=stderr_data,
                            )
            return prev_spawn(
                self, key, command, new_group=new_group, factory=factory, **kwargs
            )

        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
        trusted.append(_spawn)

    install_session_probe_cache(
        monkeypatch, tmp_path_factory, trusted_spawns=tuple(trusted)
    )


@pytest.fixture(scope="module")
def _cached_sample_bam(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path]:
    from tests.fixture_cache_paths import shared_basetemp_cache

    cache_dir = shared_basetemp_cache(tmp_path_factory, "extract-y-female-bam")
    cache_dir.mkdir(parents=True, exist_ok=True)
    bam = cache_dir / "sample.bam"
    bai = cache_dir / "sample.bam.bai"
    ready = cache_dir / ".ready"
    if not ready.is_file() or not bam.is_file() or not bai.is_file():
        with build_lock(str(cache_dir / "build.lock")):
            if not ready.is_file() or not bam.is_file() or not bai.is_file():
                stage = cache_dir / f".stage.{os.getpid()}.{threading.get_ident()}"
                stage.mkdir(parents=True, exist_ok=True)
                try:
                    stage_bam = stage / "sample.bam"
                    pysam = _get_pysam()
                    if pysam is not None:
                        with _PYSAM_LOCK:
                            prev = pysam.set_verbosity(0)
                            try:
                                header = pysam.AlignmentHeader.from_dict(
                                    {
                                        "HD": {"VN": "1.6", "SO": "coordinate"},
                                        "SQ": [
                                            {"SN": "chr1", "LN": 1000},
                                            {"SN": "chrY", "LN": 1000},
                                        ],
                                    }
                                )
                                with pysam.AlignmentFile(
                                    str(stage_bam), "wb", header=header
                                ):
                                    pass
                                pysam.index(str(stage_bam))
                            finally:
                                pysam.set_verbosity(prev)
                    else:
                        sam_path = stage / "sample.sam"
                        sam_path.write_bytes(
                            b"@HD\tVN:1.6\tSO:unsorted\n"
                            b"@SQ\tSN:chr1\tLN:1000\n"
                            b"@SQ\tSN:chrY\tLN:1000\n"
                        )
                        run_command(
                            ["samtools", "sort", "-o", str(stage_bam), str(sam_path)]
                        )
                        run_command(["samtools", "index", str(stage_bam)])
                    stage_bai = Path(f"{stage_bam}.bai")
                    os.replace(stage_bam, bam)
                    os.replace(stage_bai, bai)
                    tmp_ready = stage / ".ready"
                    tmp_ready.write_bytes(b"ok\n")
                    os.replace(tmp_ready, ready)
                finally:
                    shutil.rmtree(stage, ignore_errors=True)
    return bam, bai


@pytest.mark.parametrize(("sex", "warns"), [("Female", True), ("Male", False)])
def test_y_extraction_of_a_female_sample_warns(
    tmp_path: Path,
    sex: str,
    warns: bool,
    _cached_sample_bam: tuple[Path, Path],
) -> None:
    cached_bam, cached_bai = _cached_sample_bam
    bam_path = tmp_path / "sample.bam"
    shutil.copy2(cached_bam, bam_path)
    shutil.copy2(cached_bai, tmp_path / "sample.bam.bai")
    bam = str(bam_path)
    run_wgsextract("library", "facts", "set", "--input", bam, "--sex", sex)
    result = api.reads.extract(
        api.ReadsExtractParams(region="y", input=bam, outdir=tmp_path / "out")
    )
    assert ("sample_female" in {w.code for w in result.warnings}) == warns
