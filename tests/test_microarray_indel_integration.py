from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests import test_microarray_indels as indel_fixtures
from tests.cli_helpers import run_wgsextract
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import needs_tools
from tests.microarray_helpers import kit_text, microarray_params
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.test_microarray_vendor_formats import _kit, _templates
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.commands import microarray
from wgsextract_cli.commands._microarray import vcf as microarray_vcf
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.microarray import identity
from wgsextract_cli.core.microarray import indels as microarray_indels
from wgsextract_cli.core.microarray.indels import indel_manifest_bindings
from wgsextract_cli.core.microarray.templates import convert_to_vendor_format
from wgsextract_cli.core.utils import WGSExtractError, run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

alignment = indel_fixtures.alignment
probe_inputs = indel_fixtures.probe_inputs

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


class _ContextCompletedProcess(_CompletedProcess):
    """Popen-compatible shim supporting ``with popen(...) as proc:``."""

    def __enter__(self) -> _ContextCompletedProcess:
        return self

    def __exit__(self, *_exc: object) -> None:
        if self.stdout is not None and hasattr(self.stdout, "close"):
            self.stdout.close()
        if self.stderr is not None and hasattr(self.stderr, "close"):
            self.stderr.close()


def _resolve_pinned_tool(tool: str) -> Path | None:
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


def _verified_vcf_readable(target: str) -> bool:
    if not target or target.startswith("-") or not Path(target).is_file():
        return False
    if target.endswith((".gz", ".bgz")):
        return is_bgzf(target)
    return True


def _run_indel_integration_pysam_op(
    cmd: Sequence[Any],
    *,
    bcftools_expected: Path | None,
    tabix_expected: Path | None,
    samtools_expected: Path | None,
    path_env: str,
) -> tuple[int, str, str] | None:
    pysam = _get_pysam()
    if pysam is None or len(cmd) < 3 or not isinstance(cmd[0], str):
        return None
    exe = cmd[0]
    str_args: list[str] = []
    for part in cmd[1:]:
        raw = os.fspath(part) if isinstance(part, os.PathLike) else part
        if not isinstance(raw, str):
            return None
        str_args.append(raw)

    if _matches_tool(exe, bcftools_expected, path_env):
        # Intercept `bcftools query -l <path>`.
        if len(str_args) == 3 and str_args[0] == "query" and str_args[1] == "-l":
            target = str_args[2]
            if not _verified_vcf_readable(target):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.VariantFile(target) as vf:
                        samples = list(vf.header.samples)
                        out = ("\n".join(samples) + "\n") if samples else ""
                        return (0, out, "")
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # Intercept `bcftools view --no-version -h <path>` only (delegate plain `-h`).
        if (
            len(str_args) == 4
            and str_args[0] == "view"
            and str_args[1] == "--no-version"
            and str_args[2] == "-h"
        ):
            target = str_args[3]
            if not _verified_vcf_readable(target):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.VariantFile(target) as vf:
                        return (0, str(vf.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # Intercept index creation on BGZF VCFs only (never `-n`/`--nrecords`/`-s`).
        if str_args[0] == "index" and len(str_args) in (2, 3, 4):
            flags = str_args[1:-1]
            target = str_args[-1]
            allowed = {"-f", "--force", "-t", "--tbi", "-c", "--csi"}
            if (
                all(f in allowed for f in flags)
                and not ({"-t", "--tbi"} & set(flags) and {"-c", "--csi"} & set(flags))
                and target
                and not target.startswith("-")
                and target.endswith((".vcf.gz", ".vcf.bgz"))
                and Path(target).is_file()
                and is_bgzf(target)
            ):
                force = bool({"-f", "--force"} & set(flags))
                use_tbi = bool({"-t", "--tbi"} & set(flags))
                idx_path = Path(f"{target}.tbi" if use_tbi else f"{target}.csi")
                if not force and idx_path.exists():
                    return None
                with _PYSAM_LOCK:
                    prev = pysam.set_verbosity(0)
                    try:
                        pysam.tabix_index(
                            target, preset="vcf", csi=not use_tbi, force=force
                        )
                        return (0, "", "")
                    except (OSError, ValueError):
                        return None
                    finally:
                        pysam.set_verbosity(prev)
        return None

    if _matches_tool(exe, tabix_expected, path_env):
        # `tabix -l <bgzf>`
        if len(str_args) == 2 and str_args[0] == "-l":
            target = str_args[1]
            if (
                not target
                or target.startswith("-")
                or not Path(target).is_file()
                or not is_bgzf(target)
            ):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.TabixFile(target) as tb:
                        contigs = list(tb.contigs)
                        return (
                            0,
                            ("\n".join(contigs) + "\n") if contigs else "",
                            "",
                        )
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # `tabix <bgzf> <single_chrom>` (no comma)
        if (
            len(str_args) == 2
            and not str_args[0].startswith("-")
            and not str_args[1].startswith("-")
            and "," not in str_args[1]
        ):
            target, region = str_args
            if not Path(target).is_file() or not is_bgzf(target):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.TabixFile(target) as tb:
                        lines = [line + "\n" for line in tb.fetch(region=region)]
                        return (0, "".join(lines), "")
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # `tabix [-f] -p vcf <bgzf>`
        if (len(str_args) == 4 and str_args[:3] == ["-f", "-p", "vcf"]) or (
            len(str_args) == 3 and str_args[:2] == ["-p", "vcf"]
        ):
            force = str_args[0] == "-f"
            target = str_args[-1]
            if (
                not target
                or target.startswith("-")
                or not Path(target).is_file()
                or not is_bgzf(target)
                or (not force and Path(f"{target}.tbi").exists())
            ):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    pysam.tabix_index(target, preset="vcf", force=force)
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)
        # `tabix [-f] -s <c> -b <b> -e <e> <bgzf>`
        if len(str_args) in (7, 8) and (
            (len(str_args) == 7 and str_args[0] == "-s")
            or (len(str_args) == 8 and str_args[0] == "-f" and str_args[1] == "-s")
        ):
            force = str_args[0] == "-f"
            off = 1 if force else 0
            if (
                str_args[off] == "-s"
                and str_args[off + 2] == "-b"
                and str_args[off + 4] == "-e"
                and all(
                    tok.isascii() and tok.isdigit() and int(tok) >= 1
                    for tok in (
                        str_args[off + 1],
                        str_args[off + 3],
                        str_args[off + 5],
                    )
                )
            ):
                target = str_args[off + 6]
                if (
                    target
                    and not target.startswith("-")
                    and Path(target).is_file()
                    and is_bgzf(target)
                    and (force or not Path(f"{target}.tbi").exists())
                ):
                    with _PYSAM_LOCK:
                        prev = pysam.set_verbosity(0)
                        try:
                            pysam.tabix_index(
                                target,
                                seq_col=int(str_args[off + 1]) - 1,
                                start_col=int(str_args[off + 3]) - 1,
                                end_col=int(str_args[off + 5]) - 1,
                                force=force,
                            )
                            return (0, "", "")
                        except (OSError, ValueError):
                            return None
                        finally:
                            pysam.set_verbosity(prev)
        return None

    if _matches_tool(exe, samtools_expected, path_env):
        if (
            len(str_args) == 4
            and str_args[0] == "view"
            and str_args[1:3] in (["--no-PG", "-H"], ["-H", "--no-PG"])
        ):
            target = str_args[3]
            if not target or target.startswith("-") or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.AlignmentFile(target, "rb") as af:
                        return (0, str(af.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)
        if len(str_args) == 2 and str_args[0] == "idxstats":
            target = str_args[1]
            if (
                not target
                or target.startswith("-")
                or not Path(target).is_file()
                or not (
                    Path(f"{target}.bai").is_file()
                    or Path(target).with_suffix(".bai").is_file()
                )
            ):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.AlignmentFile(target, "rb") as af:
                        lines = [
                            f"{stat.contig}\t{af.get_reference_length(stat.contig)}\t{stat.mapped}\t{stat.unmapped}\n"
                            for stat in af.get_index_statistics()
                        ]
                        lines.append(f"*\t0\t0\t{af.nocoordinate}\n")
                        return (0, "".join(lines), "")
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)
        if len(str_args) == 2 and str_args[0] == "faidx":
            target = str_args[1]
            if (
                not target
                or target.startswith("-")
                or not Path(target).is_file()
                or is_bgzf(target)
            ):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    pysam.faidx(target)
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)
    return None


def _pipeline_cache_key(
    commands: Sequence[Sequence[Any]],
    bcftools_expected: Path,
) -> tuple[str, Path] | None:
    """Return ``(key, output_path)`` for cacheable 2-stage mpileup|call runs."""
    if len(commands) != 2:
        return None
    stage0 = [os.fspath(p) if isinstance(p, os.PathLike) else p for p in commands[0]]
    stage1 = [os.fspath(p) if isinstance(p, os.PathLike) else p for p in commands[1]]
    if not all(isinstance(p, str) for p in (*stage0, *stage1)):
        return None
    if stage0[:2] != ["bcftools", "mpileup"] or stage1[:2] != ["bcftools", "call"]:
        return None
    if "-o" not in stage1:
        return None
    out_idx = stage1.index("-o")
    if out_idx + 1 >= len(stage1):
        return None
    out_path = Path(stage1[out_idx + 1])

    try:
        st = bcftools_expected.stat()
    except OSError:
        return None

    hasher = hashlib.sha256()
    hasher.update(
        f"bcftools:{bcftools_expected}:{st.st_size}:{st.st_mtime_ns}\0".encode()
    )
    mpileup_file_flags = {"-f", "-T", "-R", "--targets-file", "--regions-file"}
    call_file_flags = {
        "-T",
        "-R",
        "--targets-file",
        "--regions-file",
        "--ploidy-file",
        "-S",
        "--samples-file",
    }

    def _feed_stage(
        args: list[str], file_flags: set[str], skip_out_idx: int | None
    ) -> bool:
        hasher.update(b"STAGE\0")
        for idx, token in enumerate(args):
            if skip_out_idx is not None and idx == skip_out_idx:
                hasher.update(b"<OUT>\0")
                continue
            prev_flag = args[idx - 1] if idx > 0 else ""
            is_file_flag = prev_flag in file_flags
            is_positional_input = (
                idx == len(args) - 1
                and args[:2] == ["bcftools", "mpileup"]
                and not token.startswith("-")
            )
            if is_file_flag or is_positional_input:
                p = Path(token)
                if not p.is_file():
                    return False
                hasher.update(f"FILE:{p.suffix}:".encode())
                hasher.update(hashlib.sha256(p.read_bytes()).digest())
                hasher.update(b"\0")
                for ext in (".fai", ".bai", ".tbi", ".csi"):
                    companion = Path(f"{p}{ext}")
                    if companion.is_file():
                        hasher.update(f"IDX:{ext}:".encode())
                        hasher.update(hashlib.sha256(companion.read_bytes()).digest())
                        hasher.update(b"\0")
            else:
                hasher.update(token.encode("utf-8"))
                hasher.update(b"\0")
        return True

    if not _feed_stage(stage0, mpileup_file_flags, None) or not _feed_stage(
        stage1, call_file_flags, out_idx + 1
    ):
        return None
    return hasher.hexdigest()[:24], out_path


@pytest.fixture(autouse=True)
def _fast_microarray_indel_integration_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    del reuse_tool_versions
    from tests.vcf_pipeline_helpers import install_cached_build_parser
    from tests.vep_pgs_helpers import shared_basetemp_cache

    install_cached_build_parser(monkeypatch)
    bcftools_expected = _resolve_pinned_tool("bcftools")
    tabix_expected = _resolve_pinned_tool("tabix")
    samtools_expected = _resolve_pinned_tool("samtools")
    trusted: list[Any] = []
    if _get_pysam() is not None and (
        bcftools_expected or tabix_expected or samtools_expected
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
                    result = _run_indel_integration_pysam_op(
                        command,
                        bcftools_expected=bcftools_expected,
                        tabix_expected=tabix_expected,
                        samtools_expected=samtools_expected,
                        path_env=env["PATH"],
                    )
                    if result is not None:
                        rc, out_text, err_text = result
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
                            err_text,
                            text=is_text,
                            fallback_stream=sys.stderr,
                        )
                        return _ContextCompletedProcess(
                            [str(part) for part in command],
                            rc,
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

    if bcftools_expected is not None:
        cache_root = shared_basetemp_cache(
            tmp_path_factory, "microarray-indel-integration-mpileup"
        )
        orig_vcf_run_pipeline = microarray_vcf.run_pipeline
        orig_indels_run_pipeline = microarray_indels.run_pipeline

        def _make_cached_run_pipeline(orig_fn: Any) -> Any:
            def _cached_run_pipeline(
                commands: Sequence[Sequence[Any]], *args: Any, **kwargs: Any
            ) -> Any:
                if kwargs.get("cancel_event") is not None or kwargs.get(
                    "stdout"
                ) not in (None, subprocess.DEVNULL):
                    return orig_fn(commands, *args, **kwargs)
                info = _pipeline_cache_key(commands, bcftools_expected)
                if info is None:
                    return orig_fn(commands, *args, **kwargs)
                cache_key, out_path = info
                entry = cache_root / cache_key
                cached_out = entry / "out.vcf.gz"
                ready = entry / ".ready"
                if not (ready.is_file() and cached_out.is_file()):
                    cache_root.mkdir(parents=True, exist_ok=True)
                    with build_lock(str(entry) + ".lock"):
                        if not (ready.is_file() and cached_out.is_file()):
                            res = orig_fn(commands, *args, **kwargs)
                            if out_path.is_file():
                                staging = (
                                    cache_root / f"{cache_key}.staging.{os.getpid()}"
                                )
                                if staging.exists():
                                    shutil.rmtree(staging)
                                staging.mkdir(parents=True)
                                try:
                                    shutil.copy2(out_path, staging / "out.vcf.gz")
                                    tmp_ready = staging / ".ready.tmp"
                                    tmp_ready.write_bytes(b"ok\n")
                                    tmp_ready.replace(staging / ".ready")
                                    if entry.exists():
                                        shutil.rmtree(entry)
                                    staging.rename(entry)
                                finally:
                                    if staging.exists():
                                        shutil.rmtree(staging)
                            return res
                out_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(cached_out, out_path)
                return None

            return _cached_run_pipeline

        monkeypatch.setattr(
            microarray_vcf,
            "run_pipeline",
            _make_cached_run_pipeline(orig_vcf_run_pipeline),
        )
        monkeypatch.setattr(
            microarray_indels,
            "run_pipeline",
            _make_cached_run_pipeline(orig_indels_run_pipeline),
        )


def _cached_targets_tab(
    tmp_path_factory: pytest.TempPathFactory, dest: Path, content: bytes
) -> Path:
    """Build and cache a BGZF-compressed, tabix-indexed targets TSV."""
    from tests.vep_pgs_helpers import shared_basetemp_cache

    cache_root = shared_basetemp_cache(
        tmp_path_factory, "microarray-indel-integration-targets"
    )
    key = hashlib.sha256(content).hexdigest()[:16]
    entry = cache_root / key
    cached_gz = entry / "targets.tsv.gz"
    cached_tbi = entry / "targets.tsv.gz.tbi"
    ready = entry / ".ready"
    if not (ready.is_file() and cached_gz.is_file() and cached_tbi.is_file()):
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not (ready.is_file() and cached_gz.is_file() and cached_tbi.is_file()):
                staging = cache_root / f"{key}.staging.{os.getpid()}"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                try:
                    plain = staging / "targets.tsv"
                    plain.write_bytes(content)
                    staged_gz = staging / "targets.tsv.gz"
                    pysam = _get_pysam()
                    if pysam is not None:
                        with _PYSAM_LOCK:
                            prev = pysam.set_verbosity(0)
                            try:
                                pysam.tabix_compress(
                                    str(plain), str(staged_gz), force=True
                                )
                                pysam.tabix_index(
                                    str(staged_gz),
                                    seq_col=0,
                                    start_col=1,
                                    end_col=1,
                                    force=True,
                                )
                            finally:
                                pysam.set_verbosity(prev)
                    else:
                        with staged_gz.open("wb") as stream:
                            run_command(["bgzip", "-c", str(plain)], stdout=stream)
                        run_command(
                            ["tabix", "-s", "1", "-b", "2", "-e", "2", str(staged_gz)]
                        )
                    tmp_ready = staging / ".ready.tmp"
                    tmp_ready.write_bytes(b"ok\n")
                    tmp_ready.replace(staging / ".ready")
                    if entry.exists():
                        shutil.rmtree(entry)
                    staging.rename(entry)
                finally:
                    if staging.exists():
                        shutil.rmtree(staging)
    shutil.copy2(cached_gz, dest)
    shutil.copy2(cached_tbi, Path(f"{dest}.tbi"))
    return dest


@pytest.mark.parametrize(
    ("formats", "entries", "message"),
    [
        ("23andme_v4", ["bad"], "FORMAT=PATH"),
        ("all", ["23andme_v4={path}"], "selected"),
        ("ftdna_v2", ["ftdna_v2={path}"], "No verified"),
        ("23andme_v5", ["unknown={path}"], "Unknown microarray format"),
        (
            "23andme_v4",
            ["23andme_v4={path}", "23andMe-V4={path}"],
            "Duplicate",
        ),
        ("23andme_v4", ["23andme_v4={path}.missing"], "not found"),
    ],
)
def test_manifest_bindings_reject_unsupported_or_ambiguous_requests(
    tmp_path, formats, entries, message
):
    path = tmp_path / "manifest.csv"
    path.touch()
    args = microarray_params(
        formats=formats, indel_manifest=[entry.format(path=path) for entry in entries]
    )
    with pytest.raises(WGSExtractError, match=message):
        indel_manifest_bindings(args)


@pytest.mark.parametrize(
    ("fmt", "suffix", "body", "expected"),
    [
        (
            "23andMe_V4",
            ".txt",
            "rs1\t1\t700\nrs2\t1\t701\nrs20\t1\t702\nrs3\t1\t703\n",
            "rs1\t1\t700\tDI\nrs2\t1\t701\t--\nrs20\t1\t702\t--\nrs3\t1\t703\tGG\n",
        ),
        (
            "Ancestry_V2cd",
            ".txt",
            "rs1\t1\t700\nrs2\t1\t701\nrs20\t1\t702\nrs3\t1\t703\n",
            "rs1\t1\t700\tD\tI\nrs2\t1\t701\t0\t0\nrs20\t1\t702\t0\t0\nrs3\t1\t703\tG\tG\n",
        ),
        (
            "MyHeritage_V3",
            ".csv",
            '"rs1","1","700",\n"rs2","1","701",\n"rs20","1","702",\n"rs3","1","703",\n',
            '"rs1","1","700","DI"\n"rs2","1","701","--"\n"rs20","1","702","--"\n"rs3","1","703","GG"\n',
        ),
    ],
)
def test_indel_overlay_uses_real_vendor_layouts_without_restoring_retired_ids(
    tmp_path, monkeypatch, fmt, suffix, body, expected
):
    monkeypatch.setattr(
        identity,
        "load_rsid_map",
        lambda: {"rs20": identity.RsidIdentity(None, "withdrawn")},
    )
    root = _templates(tmp_path / "lib", fmt + suffix, "", body)
    kit = _kit(
        tmp_path / "kit.txt",
        [
            ("rs1", "1", "700", "CC"),
            ("rs2", "1", "701", "AA"),
            ("rs20", "1", "702", "AA"),
            ("rs3", "1", "703", "GG"),
        ],
    )
    out = tmp_path / ("export" + suffix)
    convert_to_vendor_format(
        fmt,
        kit,
        str(out),
        root,
        identity=identity.MicroarrayIdentity(resolve_rsids=True),
        indel_calls={
            ("rs1", "1", "700"): "DI",
            ("rs2", "1", "701"): "--",
            ("rs20", "1", "702"): "DD",
        },
    )
    assert out.read_text(encoding="utf-8") == expected


@needs_tools("bcftools", "samtools", "bgzip", "tabix")
@pytest.mark.parametrize(
    ("options", "expected"),
    [([], "DI"), (["--min-dp", "30"], "--"), (["--resolve-rsids"], "--")],
)
def test_cli_indel_opt_in_preserves_combinedkit_and_honors_masks(
    tmp_path,
    tmp_path_factory,
    monkeypatch,
    alignment,
    probe_inputs,
    options,
    expected,
):
    manifest, lib = probe_inputs
    monkeypatch.setattr(microarray, "ReferenceLibrary", lambda *a, **k: lib)
    monkeypatch.setattr(
        microarray, "_template_search_roots", lambda *a: [str(tmp_path)]
    )
    monkeypatch.setattr(
        identity,
        "load_rsid_map",
        lambda: {"rsProbe": identity.RsidIdentity(None, "withdrawn")},
    )
    target = _cached_targets_tab(
        tmp_path_factory, tmp_path / "targets.tsv.gz", b"chr1\t700\tC\n"
    )
    common = [
        "microarray",
        "--input",
        alignment["bam"],
        "--ref",
        lib.fasta,
        "--ref-vcf-tab",
        str(target),
        "--threads",
        "1",
        "--region",
        "chr1:650-780",
        "--formats",
        "23andme_v4",
        *options,
    ]
    before, after = tmp_path / "before", tmp_path / "after"
    run_wgsextract(*common, "--outdir", str(before))
    run_wgsextract(
        *common,
        "--outdir",
        str(after),
        "--indel-manifest",
        "23andme_v4=" + manifest,
    )
    combined = next(before.glob("*CombinedKit.txt"))
    assert (after / combined.name).read_bytes() == combined.read_bytes()
    assert not list(before.glob("Indels_*"))
    exported = kit_text(next(after.glob("*23andMe_V4.zip")))
    assert exported.rstrip().endswith("rsProbe\t1\t700\t" + expected)
    assert list(after.glob("Indels_*/summary.json"))
