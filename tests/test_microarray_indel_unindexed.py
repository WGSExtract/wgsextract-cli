from __future__ import annotations

import hashlib
import os
import re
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
from tests.microarray_helpers import kit_text
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.commands import microarray
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

alignment = indel_fixtures.alignment
probe_inputs = indel_fixtures.probe_inputs

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL
_CONTIG_ID_RE = re.compile(r"(##contig=<[^>]*\bID=)([^,>]+)")

_SOURCE_VCF_BYTES = (
    b"##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n"
    b'##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    b'##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
    b'##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
    b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tsample\n"
    b"1\t700\t.\tCGT\tC\t.\tPASS\t.\tGT:DP:GQ\t0/1:30:60\n"
)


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


def _rename_chrs_plain_vcf(map_path: str, src_path: str, dst_path: str) -> bool:
    """Emulate ``bcftools annotate --rename-chrs <map> -Ov -o <dst> <src>`` for plain VCF."""
    mp, sp = Path(map_path), Path(src_path)
    if not mp.is_file() or not sp.is_file() or is_bgzf(src_path):
        return False
    if src_path.endswith((".gz", ".bgz", ".bcf")):
        return False
    try:
        with sp.open("rb") as fh:
            if fh.read(2) == b"\x1f\x8b":
                return False
    except OSError:
        return False
    rename_map: dict[str, str] = {}
    for line in mp.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if not parts:
            continue
        if len(parts) != 2:
            return False
        rename_map[parts[0]] = parts[1]
    if not rename_map:
        return False
    try:
        out_lines: list[str] = []
        for line in sp.read_text(encoding="utf-8").splitlines(keepends=True):
            if line.startswith("##contig=<"):
                line = _CONTIG_ID_RE.sub(
                    lambda m: m.group(1) + rename_map.get(m.group(2), m.group(2)),
                    line,
                    count=1,
                )
            elif not line.startswith("#") and "\t" in line:
                chrom, rest = line.split("\t", 1)
                new_chrom = rename_map.get(chrom)
                if new_chrom is not None:
                    line = f"{new_chrom}\t{rest}"
            out_lines.append(line)
        Path(dst_path).write_bytes("".join(out_lines).encode("utf-8"))
        return True
    except (OSError, UnicodeDecodeError):
        return False


def _run_unindexed_pysam_op(
    cmd: Sequence[Any],
    *,
    bcftools_expected: Path | None,
    tabix_expected: Path | None,
    bgzip_expected: Path | None,
    samtools_expected: Path | None,
    path_env: str,
) -> tuple[int, str, str] | None:
    pysam = _get_pysam()
    if pysam is None or len(cmd) < 2 or not isinstance(cmd[0], str):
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

        # Intercept `bcftools annotate --rename-chrs <map> -Ov -o <dst> <src>`.
        if (
            len(str_args) == 7
            and str_args[0] == "annotate"
            and str_args[1] == "--rename-chrs"
            and str_args[3:5] == ["-Ov", "-o"]
        ):
            map_path, dst_path, src_path = str_args[2], str_args[5], str_args[6]
            if (
                not dst_path.startswith("-")
                and not src_path.startswith("-")
                and _rename_chrs_plain_vcf(map_path, src_path, dst_path)
            ):
                return (0, "", "")
            return None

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

    if _matches_tool(exe, bgzip_expected, path_env):
        # Intercept `bgzip [-@ <ascii_digits>] [-f] <file>` in-place compression.
        # Never intercept `-d`/`-dc`/`-c`.
        idx = 0
        force = False
        while idx < len(str_args) - 1:
            tok = str_args[idx]
            if tok == "-@" and idx + 1 < len(str_args) - 1:
                threads = str_args[idx + 1]
                if not (threads.isascii() and threads.isdigit()):
                    return None
                idx += 2
            elif tok == "-f":
                force = True
                idx += 1
            else:
                return None
        if idx == len(str_args) - 1:
            target = str_args[idx]
            dst = Path(f"{target}.gz")
            if (
                target
                and not target.startswith("-")
                and Path(target).is_file()
                and not is_bgzf(target)
                and (force or not dst.exists())
            ):
                with _PYSAM_LOCK:
                    prev = pysam.set_verbosity(0)
                    try:
                        pysam.tabix_compress(target, str(dst), force=force)
                        Path(target).unlink()
                        return (0, "", "")
                    except (OSError, ValueError):
                        return None
                    finally:
                        pysam.set_verbosity(prev)
        return None

    if _matches_tool(exe, tabix_expected, path_env):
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
    return None


@pytest.fixture(autouse=True)
def _fast_microarray_indel_unindexed_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    del reuse_tool_versions
    from tests.vcf_pipeline_helpers import install_cached_build_parser

    install_cached_build_parser(monkeypatch)
    bcftools_expected = _resolve_pinned_tool("bcftools")
    tabix_expected = _resolve_pinned_tool("tabix")
    bgzip_expected = _resolve_pinned_tool("bgzip")
    samtools_expected = _resolve_pinned_tool("samtools")
    trusted: list[Any] = []
    if _get_pysam() is not None and (
        bcftools_expected or tabix_expected or bgzip_expected or samtools_expected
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
                and len(command) >= 2
                and isinstance(command[0], str)
                and kwargs.get("stdin") in (None, subprocess.DEVNULL)
                and kwargs.get("stderr") != subprocess.STDOUT
                and _same_cwd(kwargs.get("cwd"))
            ):
                env = kwargs.get("env")
                if isinstance(env, Mapping) and isinstance(env.get("PATH"), str):
                    result = _run_unindexed_pysam_op(
                        command,
                        bcftools_expected=bcftools_expected,
                        tabix_expected=tabix_expected,
                        bgzip_expected=bgzip_expected,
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


def _cached_unindexed_inputs(
    tmp_path_factory: pytest.TempPathFactory, dest_dir: Path, kind: str
) -> tuple[Path, Path]:
    """Build and cache ``targets.tsv.gz`` (+ ``.tbi``) and ``input.<kind>``."""
    from tests.vep_pgs_helpers import shared_basetemp_cache

    cache_root = shared_basetemp_cache(
        tmp_path_factory, "microarray-indel-unindexed-inputs"
    )
    target_content = b"chr1\t700\tC\n"
    key = hashlib.sha256(
        f"{kind}\0".encode() + target_content + _SOURCE_VCF_BYTES
    ).hexdigest()[:16]
    entry = cache_root / key
    src_name = f"input.{kind}"
    needed = ("targets.tsv.gz", "targets.tsv.gz.tbi", src_name)
    ready = entry / ".ready"
    if not (ready.is_file() and all((entry / name).is_file() for name in needed)):
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not (
                ready.is_file() and all((entry / name).is_file() for name in needed)
            ):
                staging = cache_root / f"{key}.staging.{os.getpid()}"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                try:
                    plain_target = staging / "targets.tsv"
                    plain_target.write_bytes(target_content)
                    staged_target = staging / "targets.tsv.gz"
                    pysam = _get_pysam()
                    if pysam is not None:
                        with _PYSAM_LOCK:
                            prev = pysam.set_verbosity(0)
                            try:
                                pysam.tabix_compress(
                                    str(plain_target), str(staged_target), force=True
                                )
                                pysam.tabix_index(
                                    str(staged_target),
                                    seq_col=0,
                                    start_col=1,
                                    end_col=1,
                                    force=True,
                                )
                            finally:
                                pysam.set_verbosity(prev)
                    else:
                        with staged_target.open("wb") as stream:
                            run_command(
                                ["bgzip", "-c", str(plain_target)], stdout=stream
                            )
                        run_command(
                            [
                                "tabix",
                                "-s",
                                "1",
                                "-b",
                                "2",
                                "-e",
                                "2",
                                str(staged_target),
                            ]
                        )
                    plain_src = staging / "input.vcf"
                    plain_src.write_bytes(_SOURCE_VCF_BYTES)
                    if kind == "vcf.gz" and pysam is not None:
                        with _PYSAM_LOCK:
                            prev = pysam.set_verbosity(0)
                            try:
                                pysam.tabix_compress(
                                    str(plain_src),
                                    str(staging / src_name),
                                    force=True,
                                )
                            finally:
                                pysam.set_verbosity(prev)
                    elif kind != "vcf":
                        output_type = "-Ob" if kind == "bcf" else "-Oz"
                        run_command(
                            [
                                "bcftools",
                                "view",
                                output_type,
                                "-o",
                                str(staging / src_name),
                                str(plain_src),
                            ]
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
    dest_target = dest_dir / "targets.tsv.gz"
    dest_source = dest_dir / src_name
    shutil.copy2(entry / "targets.tsv.gz", dest_target)
    shutil.copy2(entry / "targets.tsv.gz.tbi", Path(f"{dest_target}.tbi"))
    shutil.copy2(entry / src_name, dest_source)
    return dest_target, dest_source


@needs_tools("bcftools", "samtools", "bgzip", "tabix")
@pytest.mark.parametrize("kind", ["vcf", "bcf", "vcf.gz"])
def test_cli_prepares_unindexed_sources_without_changing_originals(
    tmp_path, tmp_path_factory, monkeypatch, probe_inputs, kind
):
    manifest, lib = probe_inputs
    monkeypatch.setattr(microarray, "ReferenceLibrary", lambda *a, **k: lib)
    monkeypatch.setattr(
        microarray, "_template_search_roots", lambda *a: [str(tmp_path)]
    )
    target, source = _cached_unindexed_inputs(tmp_path_factory, tmp_path, kind)
    original = source.read_bytes()
    out = tmp_path / "out"
    run_wgsextract(
        "microarray",
        "--input",
        str(source),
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
        "--indel-manifest",
        "23andme_v4=" + manifest,
        "--outdir",
        str(out),
    )
    exported = kit_text(next(out.glob("*23andMe_V4.zip")))
    assert exported.rstrip().endswith("rsProbe\t1\t700\tDI")
    assert source.read_bytes() == original
    if kind != "vcf.gz":  # a bgzipped VCF is indexed beside itself
        assert not source.with_name(source.name + ".gz").exists()
        assert not source.with_name(source.name + ".csi").exists()
    # No working copy is left in the output folder (issue #1242).
    assert not list(out.rglob("input.vcf.gz"))
