"""`call phase`: read-backed phasing on real HG002 ONT reads (#341).

tests/fixtures/ont_hg002_phasing holds ONT R10.4.1 reads trimmed to a 12 kb
window of chr20 (14,255,001-14,267,000) and GIAB v4.2.1's phased genotypes
there: 25 heterozygous variants, whose haplotypes switch from 1|0 to 0|1
between 14,258,707 and 14,259,373 (provenance.json; rebuilt by
scripts/ont_hg002_data.py phasing-fixture). minimap2, samtools, bcftools,
WhatsHap and LongPhase run for real.
"""

import errno
import os
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import parse_wgsextract, run_wgsextract
from tests.fakes.pixi import fake_pixi as fake_pixi
from tests.htslib_helpers import needs_htslib, needs_tools
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.cli.platform_support import verify_platform_support
from wgsextract_cli.commands.call import phasing
from wgsextract_cli.core import process_registry, space_free_paths
from wgsextract_cli.core.alignment import publication
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.dependency_checks import MissingDependencyError
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.pixi_tools import pixi_env_prefix
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.temp_directory import run_temporary_directory
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

FIXTURE = Path(__file__).parent / "fixtures" / "ont_hg002_phasing"
CORE_TOOLS = {tool: shutil.which(tool) for tool in ("samtools", "bcftools", "tabix")}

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


@cache
def _phasing_bin_dir() -> str | None:
    """Return the installed phasing Pixi env's bin dir so tests invoke real
    WhatsHap/LongPhase binaries directly instead of paying `pixi run` startup."""
    if sys.platform == "win32":
        return None
    missing = tuple(
        tool for tool in ("whatshap", "longphase") if not shutil.which(tool)
    )
    if not missing:
        return None
    prefix = pixi_env_prefix("phasing")
    if prefix is None or not (prefix / "conda-meta" / "pixi").is_file():
        return None
    candidate = prefix / "bin"
    if candidate.is_dir() and any(
        shutil.which(tool, path=str(candidate)) for tool in missing
    ):
        return str(candidate)
    return None


def _resolve_pinned_tool(tool: str) -> Path | None:
    from tests.prepared_data import cacheable_tool

    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        resolved = Path(configured).resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_file():
        return None
    if os.name != "nt" and not os.access(resolved, os.X_OK):
        return None
    return resolved


def _matches_tool(exe: str, expected: Path | None, path_env: str) -> bool:
    if expected is None or not exe:
        return False
    try:
        if os.sep not in exe and "/" not in exe:
            candidate = shutil.which(exe, path=path_env)
            if not candidate:
                return False
            path = Path(candidate)
        else:
            path = Path(exe)
        resolved = path.resolve(strict=True)
        if not resolved.is_file():
            return False
        if os.name != "nt" and not os.access(resolved, os.X_OK):
            return False
        return resolved == expected
    except OSError:
        return False


def _same_cwd(cwd: Any) -> bool:
    if cwd is None:
        return True
    if not isinstance(cwd, (str, os.PathLike)):
        return False
    raw = os.fspath(cwd)
    if not isinstance(raw, str) or not raw:
        return False
    candidate = Path(raw)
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


def _is_cram_file(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            return stream.read(4) == b"CRAM"
    except OSError:
        return False


def _is_positive_ascii_int(value: str) -> bool:
    return value.isascii() and value.isdigit() and int(value) > 0


def _index_bam_with_pysam(pysam: Any, target_path: Path) -> bool:
    fd, tmp_name = tempfile.mkstemp(
        dir=target_path.parent, prefix=".idx.", suffix=".bai"
    )
    staged_out = Path(tmp_name)
    os.close(fd)
    try:
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                pysam.index(str(target_path), str(staged_out))
            finally:
                pysam.set_verbosity(prev)
        os.replace(staged_out, Path(f"{target_path}.bai"))
        return True
    except (OSError, ValueError, pysam.SamtoolsError):
        staged_out.unlink(missing_ok=True)
        return False
    except BaseException:
        staged_out.unlink(missing_ok=True)
        raise


def _query_het_ps_with_pysam(pysam: Any, vcf_path: Path) -> str | None:
    with _PYSAM_LOCK:
        prev = pysam.set_verbosity(0)
        try:
            with pysam.VariantFile(str(vcf_path)) as vf:
                if (
                    len(vf.header.samples) != 1
                    or "GT" not in vf.header.formats
                    or "PS" not in vf.header.formats
                ):
                    return None
                lines: list[str] = []
                for rec in vf:
                    sample = rec.samples[0]
                    gt = sample.get("GT")
                    if not gt:
                        continue
                    if len(gt) != 2:
                        return None
                    if gt[0] is None or gt[1] is None or gt[0] == gt[1]:
                        continue
                    sep = "|" if sample.phased else "/"
                    gt_str = f"{gt[0]}{sep}{gt[1]}"
                    ps_val = sample.get("PS") if "PS" in sample else None
                    if isinstance(ps_val, tuple):
                        return None
                    ps_str = "." if ps_val is None else str(ps_val)
                    lines.append(f"{rec.chrom}\t{rec.pos}\t{gt_str}\t{ps_str}\n")
                return "".join(lines)
        except (OSError, ValueError):
            return None
        finally:
            pysam.set_verbosity(prev)


@pytest.fixture(autouse=True)
def _fast_phasing_runtime(
    request: pytest.FixtureRequest,
    reuse_tool_versions: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    from tests.session_probe_cache import install_session_probe_cache

    if request.node.originalname == "test_missing_phaser_names_its_pixi_environment":
        install_session_probe_cache(monkeypatch, tmp_path_factory)
        return

    bin_dir = _phasing_bin_dir()
    if bin_dir is not None:
        current = os.environ.get("PATH", "")
        monkeypatch.setenv(
            "PATH", f"{current}{os.pathsep}{bin_dir}" if current else bin_dir
        )
        clear_tool_caches()

    trusted: list[Any] = []
    pysam = _get_pysam()
    if pysam is not None:
        from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream

        samtools_expected = _resolve_pinned_tool("samtools")
        bcftools_expected = _resolve_pinned_tool("bcftools")
        if samtools_expected is not None or bcftools_expected is not None:
            orig_spawn = process_registry.ProcessRegistry.spawn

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
                    path_env = (
                        env.get("PATH")
                        if isinstance(env, Mapping) and isinstance(env.get("PATH"), str)
                        else None
                    )
                    if path_env is not None:
                        is_samtools = _matches_tool(
                            command[0], samtools_expected, path_env
                        )
                        is_bcftools = not is_samtools and _matches_tool(
                            command[0], bcftools_expected, path_env
                        )
                        if is_samtools or is_bcftools:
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
                            ps = _get_pysam()
                            if ps is not None and str_args:
                                if is_samtools:
                                    if (
                                        len(str_args) == 4
                                        and str_args[0] == "view"
                                        and set(str_args[1:3]) == {"-H", "--no-PG"}
                                        and not str_args[3].startswith("-")
                                        and Path(str_args[3]).is_file()
                                        and _is_bgzf_file(Path(str_args[3]))
                                    ):
                                        with _PYSAM_LOCK:
                                            prev = ps.set_verbosity(0)
                                            try:
                                                with ps.AlignmentFile(
                                                    str_args[3], "rb"
                                                ) as aln:
                                                    out_text = str(aln.header)
                                            except (OSError, ValueError):
                                                out_text = None
                                            finally:
                                                ps.set_verbosity(prev)
                                    elif (
                                        len(str_args) == 6
                                        and str_args[0] == "view"
                                        and set(str_args[1:3]) == {"-H", "--no-PG"}
                                        and str_args[3] == "-T"
                                        and not str_args[4].startswith("-")
                                        and not str_args[5].startswith("-")
                                        and Path(str_args[4]).is_file()
                                        and Path(str_args[5]).is_file()
                                        and (
                                            _is_bgzf_file(Path(str_args[5]))
                                            or _is_cram_file(Path(str_args[5]))
                                        )
                                    ):
                                        target = Path(str_args[5])
                                        mode = "rc" if _is_cram_file(target) else "rb"
                                        open_kw: dict[str, Any] = (
                                            {"reference_filename": str_args[4]}
                                            if mode == "rc"
                                            else {}
                                        )
                                        with _PYSAM_LOCK:
                                            prev = ps.set_verbosity(0)
                                            try:
                                                with ps.AlignmentFile(
                                                    str_args[5], mode, **open_kw
                                                ) as aln:
                                                    out_text = str(aln.header)
                                            except (OSError, ValueError):
                                                out_text = None
                                            finally:
                                                ps.set_verbosity(prev)
                                    elif (
                                        len(str_args) == 4
                                        and str_args[:3] == ["quickcheck", "-v", "-u"]
                                        and not str_args[3].startswith("-")
                                        and Path(str_args[3]).is_file()
                                        and _is_bgzf_file(Path(str_args[3]))
                                    ):
                                        with _PYSAM_LOCK:
                                            prev = ps.set_verbosity(0)
                                            try:
                                                out_text = ps.quickcheck(
                                                    "-v", "-u", str_args[3]
                                                )
                                            except (
                                                OSError,
                                                ValueError,
                                                ps.SamtoolsError,
                                            ):
                                                out_text = None
                                            finally:
                                                ps.set_verbosity(prev)
                                    elif (
                                        str_args[0] == "idxstats"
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
                                        and Path(f"{str_args[-1]}.bai").is_file()
                                        and _is_bgzf_file(Path(str_args[-1]))
                                    ):
                                        with _PYSAM_LOCK:
                                            prev = ps.set_verbosity(0)
                                            try:
                                                out_text = ps.idxstats(str_args[-1])
                                            except (
                                                OSError,
                                                ValueError,
                                                ps.SamtoolsError,
                                            ):
                                                out_text = None
                                            finally:
                                                ps.set_verbosity(prev)
                                    elif (
                                        len(str_args) == 8
                                        and str_args[:5]
                                        == ["bedcov", "-j", "-d", "1", "--reference"]
                                        and all(
                                            not p.startswith("-") for p in str_args[5:]
                                        )
                                        and Path(str_args[5]).is_file()
                                        and Path(str_args[6]).is_file()
                                        and Path(str_args[7]).is_file()
                                        and Path(f"{str_args[7]}.bai").is_file()
                                        and _is_bgzf_file(Path(str_args[7]))
                                    ):
                                        with _PYSAM_LOCK:
                                            prev = ps.set_verbosity(0)
                                            try:
                                                out_text = ps.bedcov(*str_args[1:])
                                            except (
                                                OSError,
                                                ValueError,
                                                ps.SamtoolsError,
                                            ):
                                                out_text = None
                                            finally:
                                                ps.set_verbosity(prev)
                                    elif (
                                        str_args[0] == "index"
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
                                        if _index_bam_with_pysam(
                                            ps, Path(str_args[-1])
                                        ):
                                            out_text = ""
                                elif is_bcftools:
                                    if (
                                        len(str_args) == 4
                                        and str_args[0] == "view"
                                        and set(str_args[1:3]) == {"--no-version", "-h"}
                                        and not str_args[3].startswith("-")
                                    ):
                                        target_path = Path(str_args[-1])
                                        if target_path.is_file() and (
                                            _is_bgzf_file(target_path)
                                            or target_path.suffix == ".vcf"
                                        ):
                                            with _PYSAM_LOCK:
                                                prev = ps.set_verbosity(0)
                                                try:
                                                    with ps.VariantFile(
                                                        str_args[-1]
                                                    ) as vf:
                                                        out_text = str(vf.header)
                                                except (OSError, ValueError):
                                                    out_text = None
                                                finally:
                                                    ps.set_verbosity(prev)
                                    elif (
                                        len(str_args) == 3
                                        and str_args[:2] == ["query", "-l"]
                                        and not str_args[2].startswith("-")
                                    ):
                                        target_path = Path(str_args[2])
                                        if target_path.is_file() and (
                                            _is_bgzf_file(target_path)
                                            or target_path.suffix == ".vcf"
                                        ):
                                            with _PYSAM_LOCK:
                                                prev = ps.set_verbosity(0)
                                                try:
                                                    with ps.VariantFile(
                                                        str_args[2]
                                                    ) as vf:
                                                        samples = list(
                                                            vf.header.samples
                                                        )
                                                    out_text = (
                                                        "\n".join(samples) + "\n"
                                                        if samples
                                                        else ""
                                                    )
                                                except (OSError, ValueError):
                                                    out_text = None
                                                finally:
                                                    ps.set_verbosity(prev)
                                    elif (
                                        len(str_args) == 3
                                        and str_args[0] == "index"
                                        and str_args[1] in ("-n", "-s")
                                        and not str_args[2].startswith("-")
                                        and Path(str_args[2]).is_file()
                                        and Path(f"{str_args[2]}.tbi").is_file()
                                        and not Path(f"{str_args[2]}.csi").is_file()
                                        and _is_bgzf_file(Path(str_args[2]))
                                    ):
                                        with _PYSAM_LOCK:
                                            prev = ps.set_verbosity(0)
                                            try:
                                                if str_args[1] == "-n":
                                                    with ps.TabixFile(
                                                        str_args[2]
                                                    ) as tbx:
                                                        total = sum(
                                                            sum(1 for _ in tbx.fetch(c))
                                                            for c in tbx.contigs
                                                        )
                                                    out_text = f"{total}\n"
                                                else:
                                                    with (
                                                        ps.VariantFile(
                                                            str_args[2]
                                                        ) as vf,
                                                        ps.TabixFile(
                                                            str_args[2]
                                                        ) as tbx,
                                                    ):
                                                        lines: list[str] = []
                                                        for chrom in tbx.contigs:
                                                            count = sum(
                                                                1
                                                                for _ in tbx.fetch(
                                                                    chrom
                                                                )
                                                            )
                                                            if count <= 0:
                                                                continue
                                                            contig = (
                                                                vf.header.contigs.get(
                                                                    chrom
                                                                )
                                                            )
                                                            length = (
                                                                str(contig.length)
                                                                if contig is not None
                                                                and contig.length
                                                                is not None
                                                                else "."
                                                            )
                                                            lines.append(
                                                                f"{chrom}\t{length}\t{count}\n"
                                                            )
                                                        out_text = "".join(lines)
                                            except (OSError, ValueError):
                                                out_text = None
                                            finally:
                                                ps.set_verbosity(prev)
                                    elif (
                                        len(str_args) == 6
                                        and str_args[:5]
                                        == [
                                            "query",
                                            "-i",
                                            'GT="het"',
                                            "-f",
                                            "%CHROM\t%POS[\t%GT\t%PS]\n",
                                        ]
                                        and not str_args[5].startswith("-")
                                        and Path(str_args[5]).is_file()
                                        and _is_bgzf_file(Path(str_args[5]))
                                    ):
                                        out_text = _query_het_ps_with_pysam(
                                            ps, Path(str_args[5])
                                        )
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
                return orig_spawn(
                    self, key, command, new_group=new_group, factory=factory, **kwargs
                )

            monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
            trusted.append(_spawn)

    install_session_probe_cache(
        monkeypatch, tmp_path_factory, trusted_spawns=tuple(trusted)
    )


def _run(tool: str, *argv: str) -> str:
    configured = get_tool_path(tool)
    assert configured is not None
    return subprocess.run(
        [*_tool_command_parts(configured), *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout


def _ensure_fai(fasta: Path) -> None:
    if Path(f"{fasta}.fai").is_file():
        return
    pysam = _get_pysam()
    if pysam is not None:
        with _PYSAM_LOCK:
            pysam.faidx(str(fasta))
        return
    _run("samtools", "faidx", str(fasta))


def _index_bam(bam: Path) -> None:
    pysam = _get_pysam()
    if pysam is not None and _is_bgzf_file(bam):
        if _index_bam_with_pysam(pysam, bam):
            return
    _run("samtools", "index", str(bam))


def _truth_haplotypes() -> dict[int, str]:
    """Position: the GIAB phased genotype, for the 0|1 and 1|0 sites."""
    rows = (
        line.split("\t")
        for line in (FIXTURE / "truth_phased.vcf")
        .read_text(encoding="utf-8")
        .splitlines()
        if not line.startswith("#")
    )
    return {int(r[1]): r[9] for r in rows if r[9] in ("0|1", "1|0")}


def _write_calls(path: Path, samples: tuple[str, ...] = ("HG002",)) -> Path:
    """The truth's genotypes, unphased, as the sample's calls."""
    lines = []
    for line in (FIXTURE / "truth_phased.vcf").read_text(encoding="utf-8").splitlines():
        if line.startswith("##"):
            lines.append(line)
            continue
        fields = line.split("\t")
        if line.startswith("#"):
            lines.append("\t".join(fields[:9] + list(samples)))
            continue
        genotype = fields[9].replace("|", "/")
        lines.append("\t".join(fields[:9] + [genotype] * len(samples)))
    path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    return path


@pytest.fixture(scope="module")
def aligned(tmp_path_factory) -> tuple[Path, Path]:
    """(BAM, reference): the fixture reads through `wgsextract reads align`."""
    from tests.vep_pgs_helpers import shared_basetemp_cache

    cache_root = shared_basetemp_cache(tmp_path_factory, "phasing-fixtures")
    entry = cache_root / "aligned-hg002"
    expected = ("ref.fa", "ref.fa.fai", "reads.bam", "reads.bam.bai")
    ready = entry / ".ready"
    if not (ready.is_file() and all((entry / name).is_file() for name in expected)):
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not (
                ready.is_file() and all((entry / name).is_file() for name in expected)
            ):
                stage = cache_root / f".aligned.{os.getpid()}.{threading.get_ident()}"
                shutil.rmtree(stage, ignore_errors=True)
                stage.mkdir(parents=True)
                try:
                    ref = stage / "ref.fa"
                    shutil.copy2(FIXTURE / "ref.fa", ref)
                    out = stage / "aligned"
                    run_wgsextract(
                        "reads", "align", "--r1", str(FIXTURE / "reads.fastq.gz"),
                        "--ref", str(ref), "--outdir", str(out),
                        "--sample", "HG002", "--threads", "2",
                    )  # fmt: skip
                    (bam,) = out.glob("*.bam")
                    bai = Path(f"{bam}.bai")
                    assert bai.is_file(), f"reads align did not produce {bai}"
                    _ensure_fai(ref)
                    entry.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(ref, entry / "ref.fa")
                    shutil.copy2(Path(f"{ref}.fai"), entry / "ref.fa.fai")
                    shutil.copy2(bam, entry / "reads.bam")
                    shutil.copy2(bai, entry / "reads.bam.bai")
                    ready_tmp = (
                        entry / f".ready.{os.getpid()}.{threading.get_ident()}.tmp"
                    )
                    ready_tmp.write_bytes(b"ok\n")
                    ready_tmp.replace(ready)
                finally:
                    shutil.rmtree(stage, ignore_errors=True)
    tmp = tmp_path_factory.mktemp("ont_phasing")
    for name in expected:
        shutil.copy2(entry / name, tmp / name)
    return tmp / "reads.bam", tmp / "ref.fa"


def _phase(aligned, tmp_path: Path, **params) -> CommandResult:
    bam, ref = aligned
    if "vcf_input" not in params:
        params["vcf_input"] = _write_calls(tmp_path / "calls.vcf")
    return api.call.phase(
        api.CallPhaseParams(
            input=bam, ref=ref, outdir=tmp_path / "phased", threads=2, **params
        )
    )


def _phased(vcf: Path) -> dict[int, tuple[str, str]]:
    pysam = _get_pysam()
    if pysam is not None:
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                with pysam.VariantFile(str(vcf)) as vf:
                    if (
                        len(vf.header.samples) == 1
                        and "GT" in vf.header.formats
                        and "PS" in vf.header.formats
                    ):
                        out: dict[int, tuple[str, str]] = {}
                        for rec in vf:
                            sample = rec.samples[0]
                            gt = sample.get("GT")
                            if not gt:
                                gt_str = "."
                            else:
                                sep = "|" if sample.phased else "/"
                                gt_str = sep.join(
                                    "." if allele is None else str(allele)
                                    for allele in gt
                                )
                            ps_val = sample.get("PS") if "PS" in sample else None
                            ps_str = "." if ps_val is None else str(ps_val)
                            out[int(rec.pos)] = (gt_str, ps_str)
                        return out
            except (OSError, ValueError):
                pass
            finally:
                pysam.set_verbosity(prev)
    rows = _run("bcftools", "query", "-f", "%POS[\t%GT\t%PS]\n", str(vcf))
    return {
        int(pos): (gt, ps)
        for pos, gt, ps in (line.split("\t") for line in rows.splitlines())
    }


@needs_tools("minimap2")
@needs_htslib
@pytest.mark.parametrize(
    "phaser",
    [
        pytest.param("whatshap", marks=needs_tools("whatshap")),
        pytest.param("longphase", marks=needs_tools("longphase")),
    ],
)
def test_phaser_recovers_the_giab_haplotypes_and_tags_reads(aligned, tmp_path, phaser):
    result = _phase(aligned, tmp_path, phaser=phaser, haplotag=True)

    outputs = {record.role: Path(record.path) for record in result.outputs}
    phased = _phased(outputs["phased_variants"])
    truth = _truth_haplotypes()
    # Nearly every site in one block (the last one or two, near the window's
    # end, can lack linking reads), with GIAB's haplotypes or both swapped.
    calls = {pos: phased[pos] for pos in truth if phased[pos][1] != "."}
    assert len(calls) >= 0.9 * len(truth)
    assert {ps for _gt, ps in calls.values()} == {str(min(truth))}
    swapped = {"0|1": "1|0", "1|0": "0|1"}
    expected = [truth[pos] for pos in calls]
    assert [gt for gt, _ps in calls.values()] in (
        expected,
        [swapped[gt] for gt in expected],
    )
    assert result.metrics["phaser"] == phaser
    assert {r.role for r in result.inputs} >= {"input", "vcf_input"}
    assert result.metrics["phase_blocks"] == 1
    assert result.metrics["phased_variants"] == len(calls)
    blocks = outputs["phase_blocks"].read_text(encoding="utf-8").splitlines()
    first, last = str(min(calls)), str(max(calls))
    assert blocks[1].split("\t")[:4] == ["chr20", first, first, last]

    tagged = _run("samtools", "view", str(outputs["haplotagged_alignments"]))
    haplotypes = {
        field for line in tagged.splitlines() for field in line.split("\t")[11:]
        if field.startswith("HP:i:")
    }  # fmt: skip
    assert haplotypes == {"HP:i:1", "HP:i:2"}
    assert Path(f"{outputs['haplotagged_alignments']}.bai").is_file()


@needs_tools("minimap2")
@needs_htslib
@pytest.mark.parametrize(
    "phaser",
    [
        pytest.param("whatshap", marks=needs_tools("whatshap")),
        pytest.param("longphase", marks=needs_tools("longphase")),
    ],
)
def test_1895_an_aliased_cram_region_is_phased_and_tagged_as_cram(
    aligned, tmp_path, phaser
):
    bam, ref = aligned
    cram = tmp_path / "reads.cram"
    _run("samtools", "view", "-C", "-T", str(ref), "-o", str(cram), str(bam))
    _run("samtools", "index", str(cram))

    result = _phase(
        (cram, ref), tmp_path, phaser=phaser, haplotag=True, region="20:1-6,000"
    )

    outputs = {record.role: Path(record.path) for record in result.outputs}
    phased = _phased(outputs["phased_variants"])
    assert max(phased) <= 6000
    inside = {pos for pos in _truth_haplotypes() if pos <= 6000}
    linked = {pos for pos, (_gt, ps) in phased.items() if ps != "."}
    assert linked <= inside and len(linked) >= 0.9 * len(inside)
    tagged = outputs["haplotagged_alignments"]
    assert tagged.name == "haplotagged.cram"
    reads = _run("samtools", "view", "-T", str(ref), str(tagged))
    assert "\tHP:i:1" in reads and "\tHP:i:2" in reads


def _phase_and_tag(
    reads: Path, ref: Path, folder: Path
) -> tuple[str, str, set[str], str]:
    """Phased GT:PS, the reads' haplotype tags, the tagged reads' @SQ UR
    values and both outputs' headers, from LongPhase."""
    result = _phase(
        (reads, ref), folder, phaser="longphase", haplotag=True,
        vcf_input=_write_calls(folder / f"{folder.name} calls.vcf"),
    )  # fmt: skip
    outputs = {record.role: Path(record.path) for record in result.outputs}
    phased = _run("bcftools", "query", "-f", "%POS[\t%GT\t%PS]\n",
                  str(outputs["phased_variants"]))  # fmt: skip
    tags = _run(
        "samtools", "view", "-T", str(ref), "--keep-tag", "HP,PS",
        str(outputs["haplotagged_alignments"]),
    )  # fmt: skip
    header = _run("samtools", "view", "-H", str(outputs["haplotagged_alignments"]))
    urls = {
        field
        for line in header.splitlines()
        if line.startswith("@SQ")
        for field in line.split("\t")
        if field.startswith("UR:")
    }
    vcf_header = _run("bcftools", "view", "-h", str(outputs["phased_variants"]))
    return phased, "\n".join(sorted(tags.splitlines())), urls, vcf_header + header


@needs_tools("longphase", "minimap2")
@needs_htslib
@pytest.mark.parametrize("reads_format", ["bam", "cram"])
def test_longphase_phases_and_tags_from_paths_with_spaces(
    aligned, tmp_path, reads_format
):
    """#632: LongPhase splits its -s, -b, -r and -o paths at spaces and fails;
    reads, reference, VCF and output in folders with spaces must phase and tag
    as they do without them."""
    bam, ref = aligned
    runs = []
    for space in ("_", " "):
        home = tmp_path / f"John{space}Smith"
        (home / f"my{space}out").mkdir(parents=True)
        (home / f"my{space}ref").mkdir()
        home_ref = home / f"my{space}ref" / f"my{space}ref.fa"
        shutil.copy(ref, home_ref)
        reads = home / f"my{space}reads.{reads_format}"
        if reads_format == "cram":
            _run("samtools", "view", "-C", "-T", str(ref), "-o", str(reads), str(bam))
        else:
            shutil.copy(bam, reads)
        _run("samtools", "index", str(reads))
        phased, tags, urls, headers = _phase_and_tag(
            reads, home_ref, home / f"my{space}out"
        )
        runs.append((phased, tags))
        # The headers name the user's files, not deleted temporary links.
        assert f"-r {home_ref} " in headers
        if reads_format == "cram":
            # Else htslib would fetch the reference from EBI by M5.
            assert urls == {f"UR:{home_ref}"}
            assert "wgse_longphase_" not in headers
        else:
            assert "wgse_longphase_" not in headers.split("\n@")[0]

    plain, spaced = runs
    assert spaced == plain
    assert "\tHP:i:1" in spaced[1] and "\tHP:i:2" in spaced[1]


@needs_tools("longphase", "minimap2")
@needs_htslib
@pytest.mark.parametrize("space", ["_", " "])
def test_longphase_cram_names_the_reference_given_as_a_relative_path(
    aligned, tmp_path, monkeypatch, space
):
    """#635: a relative reference must not be pasted onto LongPhase's own
    absolute UR (``/cwd//cwd/ref.fa``), with or without links."""
    bam, ref = aligned
    home = tmp_path / f"John{space}Smith"
    home.mkdir()
    shutil.copy(ref, home / "ref.fa")
    _run("samtools", "view", "-C", "-T", str(ref), "-o", str(home / "r.cram"), str(bam))
    _run("samtools", "index", str(home / "r.cram"))
    monkeypatch.chdir(home)
    *_rest, urls, _headers = _phase_and_tag(Path("r.cram"), Path("ref.fa"), home)
    assert urls == {f"UR:{home / 'ref.fa'}"}


@needs_tools("longphase", "minimap2")
@needs_htslib
def test_longphase_links_go_in_the_chosen_temp_dir(aligned, tmp_path, monkeypatch):
    """#632/#633: a system temp folder with a space must not stop a run whose
    paths have none, or whose chosen temporary directory has none; otherwise
    the error says how to choose one."""
    bam, ref = aligned
    spaced_tmp = tmp_path / "Temp Files"
    spaced_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(spaced_tmp))
    home = tmp_path / "John Smith"
    for run in ("first", "second"):
        (home / run).mkdir(parents=True)
    reads = home / "my reads.bam"
    shutil.copy(bam, reads)
    _run("samtools", "index", str(reads))

    # Space-free paths need no links, so the temp folder doesn't matter.
    plain = tmp_path / "plain"
    plain.mkdir()
    assert _phase(aligned, plain, phaser="longphase").metrics["phased_variants"] > 0
    with pytest.raises(api.CommandFailed, match="--tmp-dir"):
        _phase((reads, ref), home / "first", phaser="longphase")
    chosen = tmp_path / "chosen_tmp"
    chosen.mkdir()
    with run_temporary_directory(chosen):
        result = _phase((reads, ref), home / "second", phaser="longphase")
    assert result.metrics["phased_variants"] > 0


@needs_tools("longphase", "minimap2")
@needs_htslib
def test_nanopore_reads_are_phased_with_longphase_by_default(aligned, tmp_path):
    result = _phase(aligned, tmp_path)
    assert result.metrics["phaser"] == "longphase"


@needs_tools("whatshap", "minimap2")
@needs_htslib
def test_1900_the_selected_sample_is_phased_in_a_multi_sample_vcf(aligned, tmp_path):
    calls = _write_calls(tmp_path / "calls.vcf", ("HG001", "HG002"))
    result = _phase(
        aligned, tmp_path, vcf_input=calls, phaser="whatshap", sample="HG002"
    )
    (vcf,) = (r.path for r in result.outputs if r.role == "phased_variants")
    assert _run("bcftools", "query", "-l", vcf).split() == ["HG002"]

    with pytest.raises(api.CommandFailed, match="--sample"):
        _phase(aligned, tmp_path, vcf_input=calls, phaser="whatshap")
    with pytest.raises(api.CommandFailed, match="does not match.*HG002"):
        _phase(aligned, tmp_path, vcf_input=calls, phaser="whatshap", sample="HG001")
    other = _write_calls(tmp_path / "other.vcf", ("HG001", "HG003"))
    with pytest.raises(api.CommandFailed, match="does not match.*HG002"):
        _phase(aligned, tmp_path, vcf_input=other, phaser="whatshap", sample="HG001")


@needs_tools("whatshap", "minimap2")
@needs_htslib
def test_the_api_phases_the_configured_default_vcf(aligned, tmp_path, monkeypatch):
    # #464 review: the API ignored default_input_vcf, unlike the CLI.
    calls = _write_calls(tmp_path / "configured.vcf")
    monkeypatch.setitem(settings, "default_input_vcf", str(calls))
    bam, ref = aligned
    result = api.call.phase(
        api.CallPhaseParams(
            input=bam, ref=ref, outdir=tmp_path / "out", phaser="whatshap"
        )
    )
    assert str(calls) in {r.path for r in result.inputs if r.role == "vcf_input"}
    assert result.metrics["phased_variants"] > 0


@needs_tools("whatshap", "minimap2")
@needs_htslib
def test_short_reads_get_a_warning_and_no_longphase(aligned, tmp_path):
    bam, ref = aligned
    illumina = _reheadered(
        bam, tmp_path / "illumina.bam", lambda h: h.replace("PL:ONT", "PL:ILLUMINA")
    )

    if get_tool_path("longphase"):
        from wgsextract_cli.core.native_support import tool_unsupported_reason

        if reason := tool_unsupported_reason("longphase"):
            with pytest.raises(api.CommandFailed) as error:
                _phase((illumina, ref), tmp_path, phaser="longphase")
            assert str(error.value) == reason
        else:
            with pytest.raises(api.CommandFailed, match="LongPhase phases Nanopore or"):
                _phase((illumina, ref), tmp_path, phaser="longphase")
    result = _phase((illumina, ref), tmp_path)
    assert result.metrics["phaser"] == "whatshap"
    assert [w.code for w in result.warnings] == ["short_read_phasing"]


@pytest.mark.skipif(
    sys.platform == "win32", reason="a batch file can't take a multi-line argument"
)
def test_missing_phaser_names_its_pixi_environment(fake_pixi, monkeypatch):
    # The host has the core tools, and the lockfile has the phasers.
    for tool, found in CORE_TOOLS.items():
        if not found:
            pytest.skip(f"{tool} is not on PATH")
        (fake_pixi.host_bin / tool).symlink_to(found)
    monkeypatch.setattr(sys, "prefix", str(fake_pixi.env("default")))
    monkeypatch.setenv("PIXI_ENVIRONMENT_NAME", "default")
    fake_pixi.env("phasing", locked=("whatshap", "longphase"), installed=False)
    clear_tool_caches()

    with pytest.raises(MissingDependencyError, match=r"whatshap.*-e phasing"):
        run_wgsextract(
            "call", "phase", "--input", "reads.bam", "--vcf-input", "calls.vcf.gz"
        )


def test_windows_is_refused_before_inputs_are_resolved(monkeypatch):
    args, _ = parse_wgsextract(
        "call", "phase", "--input", "reads.bam", "--vcf-input", "calls.vcf.gz"
    )
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(WGSExtractError, match="not available on Windows.*WSL2"):
        verify_platform_support(args)


@pytest.mark.skipif(sys.platform == "win32", reason="call phase is refused first")
def test_a_vcf_is_required(tmp_path):
    with pytest.raises(UsageError, match="--vcf-input"):
        run_wgsextract("call", "phase", "--input", str(tmp_path / "reads.bam"))


@needs_tools("whatshap", "minimap2")
@needs_htslib
def test_a_region_without_calls_is_refused_plainly(aligned, tmp_path):
    # #464 review: an empty selection lost the PS header and failed with
    # bcftools' "no such tag FORMAT/PS" instead of saying what was wrong.
    with pytest.raises(api.CommandFailed, match="no variants for HG002 in chr20:1-20"):
        _phase(aligned, tmp_path, phaser="whatshap", region="chr20:1-20")


@pytest.mark.skipif(sys.platform == "win32", reason="call phase is unavailable")
@needs_tools("minimap2")
@needs_htslib
@pytest.mark.parametrize("linked", [False, True])
def test_rephasing_cannot_replace_input_vcf(aligned, tmp_path, monkeypatch, linked):
    out = tmp_path / "phased"
    out.mkdir()
    destination = out / "phased.vcf.gz"
    source = tmp_path / "calls.vcf.gz" if linked else destination
    calls = _write_calls(tmp_path / "calls.vcf")
    _run("bcftools", "view", "-Oz", "-o", str(source), str(calls))
    if linked:
        destination.hardlink_to(source)
    original = source.read_bytes()
    monkeypatch.setattr(phasing, "verify_dependencies", lambda tools: None)
    monkeypatch.setattr(phasing, "log_dependency_info", lambda tools: None)

    def phase(*args):
        pytest.fail("Started phasing with the input VCF as the destination")

    monkeypatch.setattr(phasing, "run_whatshap", phase)
    with pytest.raises(api.CommandFailed, match="would overwrite"):
        _phase(
            aligned,
            tmp_path,
            vcf_input=source,
            phaser="whatshap",
            region="chr20:1-6000",
        )
    assert source.read_bytes() == original


def _reheadered(bam: Path, out: Path, edit) -> Path:
    pysam = _get_pysam()
    if pysam is not None and _is_bgzf_file(bam):
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                with pysam.AlignmentFile(str(bam), "rb") as reader:
                    new_header = pysam.AlignmentHeader.from_text(
                        edit(str(reader.header))
                    )
                    with pysam.AlignmentFile(
                        str(out), "wb", header=new_header
                    ) as writer:
                        for read in reader.fetch(until_eof=True):
                            writer.write(read)
            finally:
                pysam.set_verbosity(prev)
        _index_bam(out)
        return out
    header = out.with_suffix(".header.sam")
    header.write_bytes(edit(_run("samtools", "view", "-H", str(bam))).encode("utf-8"))
    samtools = get_tool_path("samtools")
    assert samtools is not None
    with out.open("wb") as stream:
        subprocess.run(
            [*_tool_command_parts(samtools), "reheader", str(header), str(bam)],
            stdout=stream, check=True,
        )  # fmt: skip
    _run("samtools", "index", str(out))
    return out


@needs_tools("whatshap", "minimap2")
@needs_htslib
def test_reads_of_several_samples_are_refused(aligned, tmp_path):
    # #464 review: the phasers ignore read groups, so another sample's reads
    # would be phased in with this one's.
    bam, ref = aligned
    mixed = _reheadered(
        bam, tmp_path / "mixed.bam", lambda h: h + "@RG\tID:other\tSM:HG003\n"
    )
    with pytest.raises(api.CommandFailed, match="several samples.*HG002, HG003"):
        _phase((mixed, ref), tmp_path, phaser="whatshap")


HLA = "HLA-A*01:01:01:01"


@pytest.fixture(scope="module")
def two_contigs(aligned, tmp_path_factory) -> tuple[Path, Path]:
    """(BAM, reference): the reads split between chr20 and an hs38DH-style
    HLA contig holding the same sequence, as a two-contig genome."""
    from tests.vep_pgs_helpers import shared_basetemp_cache

    bam, ref = aligned
    cache_root = shared_basetemp_cache(tmp_path_factory, "phasing-fixtures")
    entry = cache_root / "two-contigs-hg002"
    expected = ("ref.fa", "ref.fa.fai", "reads.bam", "reads.bam.bai")
    ready = entry / ".ready"
    if not (ready.is_file() and all((entry / name).is_file() for name in expected)):
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not (
                ready.is_file() and all((entry / name).is_file() for name in expected)
            ):
                stage = cache_root / f".two.{os.getpid()}.{threading.get_ident()}"
                shutil.rmtree(stage, ignore_errors=True)
                stage.mkdir(parents=True)
                try:
                    sequence = "".join(ref.read_text(encoding="utf-8").splitlines()[1:])
                    ref2 = stage / "ref.fa"
                    ref2.write_bytes(
                        f">chr20\n{sequence}\n>{HLA}\n{sequence}\n".encode("ascii")
                    )
                    _ensure_fai(ref2)
                    out = stage / "reads.bam"
                    pysam = _get_pysam()
                    if pysam is not None and _is_bgzf_file(bam):
                        with _PYSAM_LOCK:
                            prev = pysam.set_verbosity(0)
                            try:
                                with pysam.AlignmentFile(str(bam), "rb") as reader:
                                    hdr_lines = str(reader.header).splitlines()
                                    new_hdr_lines = []
                                    for line in hdr_lines:
                                        new_hdr_lines.append(line)
                                        if line.startswith("@SQ"):
                                            new_hdr_lines.append(
                                                f"@SQ\tSN:{HLA}\tLN:{len(sequence)}"
                                            )
                                    header = pysam.AlignmentHeader.from_text(
                                        "\n".join(new_hdr_lines) + "\n"
                                    )
                                    hla_tid = header.get_tid(HLA)
                                    unsorted = stage / "unsorted.bam"
                                    with pysam.AlignmentFile(
                                        str(unsorted), "wb", header=header
                                    ) as writer:
                                        for i, read in enumerate(
                                            reader.fetch(until_eof=True),
                                            start=len(hdr_lines),
                                        ):
                                            seg = pysam.AlignedSegment.fromstring(
                                                read.to_string(), header
                                            )
                                            if i % 2:
                                                seg.reference_id = hla_tid
                                                if seg.has_tag("SA"):
                                                    seg.set_tag("SA", None)
                                            writer.write(seg)
                                pysam.sort("-o", str(out), str(unsorted))
                                unsorted.unlink(missing_ok=True)
                            finally:
                                pysam.set_verbosity(prev)
                        _index_bam(out)
                    else:
                        sam = _run(
                            "samtools", "view", "-h", "--no-PG", str(bam)
                        ).splitlines()
                        lines = []
                        for i, line in enumerate(sam):
                            if line.startswith("@SQ"):
                                line += f"\n@SQ\tSN:{HLA}\tLN:{len(sequence)}"
                            elif not line.startswith("@") and i % 2:
                                fields = line.split("\t")
                                fields[2] = HLA
                                line = "\t".join(
                                    f for f in fields if not f.startswith("SA:Z:")
                                )
                            lines.append(line)
                        sam_path = stage / "reads.sam"
                        sam_path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
                        _run("samtools", "sort", "-o", str(out), str(sam_path))
                        _run("samtools", "index", str(out))
                    entry.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(ref2, entry / "ref.fa")
                    shutil.copy2(Path(f"{ref2}.fai"), entry / "ref.fa.fai")
                    shutil.copy2(out, entry / "reads.bam")
                    shutil.copy2(Path(f"{out}.bai"), entry / "reads.bam.bai")
                    ready_tmp = (
                        entry / f".ready.{os.getpid()}.{threading.get_ident()}.tmp"
                    )
                    ready_tmp.write_bytes(b"ok\n")
                    ready_tmp.replace(ready)
                finally:
                    shutil.rmtree(stage, ignore_errors=True)
    tmp = tmp_path_factory.mktemp("two_contigs")
    for name in expected:
        shutil.copy2(entry / name, tmp / name)
    return tmp / "reads.bam", tmp / "ref.fa"


@needs_tools("whatshap", "minimap2")
@needs_htslib
def test_whatshap_phases_contigs_with_colons_in_parallel(two_contigs, tmp_path):
    # #464 review: `bcftools view -r` split "HLA-A*01:01:01:01" at the colons.
    calls = _write_calls(tmp_path / "chr20.vcf")
    text = calls.read_text(encoding="utf-8").replace(
        "##contig=<ID=chr20,length=12000>",
        f"##contig=<ID=chr20,length=12000>\n##contig=<ID={HLA},length=12000>",
    )
    rows = [line for line in text.splitlines() if line.startswith("chr20\t")]
    both = tmp_path / "both.vcf"
    both.write_text(text + "".join(f"{HLA}{r[5:]}\n" for r in rows), encoding="utf-8")

    result = _phase(two_contigs, tmp_path, vcf_input=both, phaser="whatshap")

    (vcf,) = (r.path for r in result.outputs if r.role == "phased_variants")
    phased = _run("bcftools", "query", "-i", 'GT~"|"', "-f", "%CHROM\n", vcf)
    assert set(phased.split()) == {"chr20", HLA}


@needs_tools("minimap2")
@needs_htslib
@pytest.mark.parametrize(
    "phaser",
    [
        pytest.param("whatshap", marks=needs_tools("whatshap")),
        pytest.param("longphase", marks=needs_tools("longphase")),
    ],
)
def test_reads_on_a_contig_without_calls_are_kept_untagged(
    two_contigs, tmp_path, phaser
):
    # #464 review: WhatsHap haplotag failed on a read contig missing from the
    # VCF header (whole-genome reads, chr20-only calls).
    bam, _ref = two_contigs
    result = _phase(two_contigs, tmp_path, phaser=phaser, haplotag=True)

    (tagged,) = (r.path for r in result.outputs if r.role == "haplotagged_alignments")
    assert _run("samtools", "view", "-c", tagged, HLA) == _run(
        "samtools", "view", "-c", str(bam), HLA
    )
    assert "HP:i:" in _run("samtools", "view", tagged, "chr20")
    assert "HP:i:" not in _run("samtools", "view", tagged, HLA)


@needs_tools("minimap2")
@needs_htslib
@pytest.mark.parametrize(
    "phaser",
    [
        pytest.param("whatshap", marks=needs_tools("whatshap")),
        pytest.param("longphase", marks=needs_tools("longphase")),
    ],
)
def test_several_regions_are_tagged_and_nothing_else(aligned, tmp_path, phaser):
    # #464 review: several --region intervals broke WhatsHap's haplotag
    # arguments, and LongPhase tagged the whole file.
    bam, ref = aligned
    regions = ["chr20:2000-2500", "chr20:9000-9500"]

    result = _phase(
        aligned, tmp_path, phaser=phaser, haplotag=True, region=",".join(regions)
    )

    (tagged,) = (r.path for r in result.outputs if r.role == "haplotagged_alignments")
    names = set(_run("samtools", "view", tagged).split("\n")) - {""}
    overlapping = _run("samtools", "view", "-M", str(bam), *regions)
    assert {n.split("\t")[0] for n in names} == {
        line.split("\t")[0] for line in overlapping.splitlines()
    }


@pytest.mark.parametrize(("version", "sort_threads"), [("1.25", 6), ("1.24", 1)])
def test_2642_phasing_threads_and_piped_whatshap_sort(
    tmp_path, monkeypatch, version, sort_threads
):
    from wgsextract_cli.commands.call import phasing
    from wgsextract_cli.core import dependency_checks

    monkeypatch.setattr(
        dependency_checks, "get_tool_version", lambda _tool: f"bcftools {version}"
    )

    def effective_bcftools_threads(cmd: list[str]) -> int:
        return 1 + int(cmd[cmd.index("--threads") + 1]) if "--threads" in cmd else 1

    pipes: list[list[list[str]]] = []
    cmds: list[list[str]] = []

    def fake_pipeline(stages, **_kw):
        pipes.append([[str(c) for c in s] for s in stages])

    def fake_command(cmd, **_kw):
        cmds.append([str(c) for c in cmd])
        return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")

    monkeypatch.setattr(phasing, "run_pipeline", fake_pipeline)
    monkeypatch.setattr(phasing, "run_command", fake_command)
    monkeypatch.setattr(phasing, "ensure_vcf_indexed", lambda _p: None)

    phasing.prepare_vcf(
        str(tmp_path / "in.vcf.gz"),
        "HG002",
        None,
        str(tmp_path / "prepared.vcf.gz"),
        threads=8,
    )
    view_cmd, ann_cmd = pipes[-1]
    assert effective_bcftools_threads(view_cmd) == 2
    assert effective_bcftools_threads(ann_cmd) == 6
    assert sum(effective_bcftools_threads(s) for s in pipes[-1]) == 8

    # Low budgets (1 or 2 across 2 stages) emit no extra worker threads.
    phasing.prepare_vcf(
        str(tmp_path / "in.vcf.gz"),
        "HG002",
        None,
        str(tmp_path / "prepared2.vcf.gz"),
        threads=2,
    )
    assert all("--threads" not in stage for stage in pipes[-1])

    pipes.clear()
    monkeypatch.setattr(phasing, "contig_batches", lambda _v, _t: [["chr1"], ["chr2"]])
    phasing.run_whatshap(
        str(tmp_path / "prepared.vcf.gz"),
        str(tmp_path / "reads.bam"),
        str(tmp_path / "ref.fa"),
        "HG002",
        8,
        str(tmp_path),
        str(tmp_path / "phased.vcf.gz"),
    )
    merge_stages = pipes[-1]
    assert "concat" in merge_stages[0] and "-Ou" in merge_stages[0]
    assert "sort" in merge_stages[1] and merge_stages[1][-1] == "-"
    assert effective_bcftools_threads(merge_stages[0]) == 2
    # bcftools sort has no --threads before 1.25 (#3049).
    assert effective_bcftools_threads(merge_stages[1]) == sort_threads
    assert not (tmp_path / "concat.bcf").exists()


@pytest.fixture
def haplotag_input(tmp_path, monkeypatch):
    home = tmp_path / "input with spaces"
    home.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setitem(settings, "temp_directory", str(scratch))
    ref = home / "ref.fa"
    ref.write_text(">chr1\n" + "A" * 1000 + "\n", encoding="utf-8")
    _ensure_fai(ref)
    sam = home / "reads.sam"
    sam.write_text(
        "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:1000\n"
        "@RG\tID:rg\tSM:sample\n"
        + "".join(
            f"read{i}\t0\tchr1\t{pos}\t60\t20M\t*\t0\t0\t"
            + "A" * 20
            + "\t"
            + "I" * 20
            + f"\tRG:Z:rg\tHP:i:{i % 2 + 1}\tPS:i:100\tNM:i:0\tXX:Z:kept\n"
            for i, pos in enumerate((100, 200, 300, 900))
        ),
        encoding="utf-8",
    )
    vcf = home / "phased.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=PS,Number=1,Type=Integer,Description="Phase set">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tsample\n"
        "chr1\t100\t.\tA\tC\t60\tPASS\t.\tGT:PS\t0|1:100\n",
        encoding="utf-8",
    )
    result = CommandResult(command="call phase")
    monkeypatch.setattr(phasing, "current_result", lambda: result)
    return sam, ref, vcf, scratch, result


def _haplotag_alignment(
    sam: Path, ref: Path, fmt: str, *, include_pg: bool = False
) -> Path:
    reads = sam.with_suffix("." + fmt)
    args = [
        "view",
        *([] if include_pg else ["--no-PG"]),
        "-C" if fmt == "cram" else "-b",
        "-T",
        str(ref),
        "-o",
        str(reads),
        str(sam),
    ]
    pysam = _get_pysam()
    if pysam is None:
        _run("samtools", *args)
    else:
        with _PYSAM_LOCK:
            pysam.view(*args[1:], catch_stdout=False)
    _index_bam(reads)
    return reads


def _haplotag_view(*args: str) -> str:
    pysam = _get_pysam()
    if pysam is None:
        return _run("samtools", "view", *args)
    with _PYSAM_LOCK:
        return pysam.view(*args)


def _fake_haplotagger(
    monkeypatch, destination, scratch, *, failure=None, fallback=False
):
    real_command = run_command
    calls = []

    def command(cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] in ("whatshap", "longphase"):
            if cmd[0] == "whatshap":
                output, reads, ref = (
                    cmd[cmd.index("-o") + 1],
                    cmd[-1],
                    cmd[cmd.index("--reference") + 1],
                )
                region = cmd[cmd.index("--regions") + 1] if "--regions" in cmd else None
            else:
                output = cmd[cmd.index("-o") + 1] + (
                    ".cram" if "--cram" in cmd else ".bam"
                )
                reads, ref = cmd[cmd.index("-b") + 1], cmd[cmd.index("-r") + 1]
                region = cmd[cmd.index("--region") + 1] if "--region" in cmd else None
                assert all(
                    not any(c.isspace() for c in path)
                    for path in (
                        cmd[cmd.index("-s") + 1],
                        reads,
                        ref,
                        output,
                    )
                )
                assert Path(cmd[cmd.index("-s") + 1]).resolve().is_relative_to(scratch)
            target = Path(output).resolve()
            assert target.parent.parent == destination
            assert target.parent.name.startswith(".wgse_alignment_")
            view = [
                "samtools",
                "view",
                "--no-PG",
                "-C" if output.endswith(".cram") else "-b",
                "-T",
                ref,
                "-o",
                output,
                reads,
            ]
            if fallback:
                # Let @PG CL record the LongPhase links so restoration must run.
                view.remove("--no-PG")
            if region:
                view.append(region)
            real_command(view)
            if failure == "tool":
                raise WGSExtractError("injected haplotagger failure")
            if failure == "cancel":
                raise KeyboardInterrupt("injected cancellation")
            return subprocess.CompletedProcess(cmd, 0)
        if (
            failure == "index"
            and cmd[:2] == ["samtools", "index"]
            and Path(cmd[-1]).parent.parent == destination
        ):
            raise WGSExtractError("injected index failure")
        if fallback and cmd[:3] == ["samtools", "reheader", "-i"]:
            return subprocess.CompletedProcess(cmd, 1)
        if fallback and cmd[:2] == ["samtools", "reheader"]:
            staged = Path(cmd[-1]).resolve()
            rewrite = Path(kwargs["stdout"].name).resolve()
            assert staged.parent.parent == destination
            assert staged.parent.name.startswith(".wgse_alignment_")
            assert rewrite.parent.parent == staged.parent
            assert rewrite.parent.name.startswith(".wgse_reheader_")
            assert Path(cmd[-2]).resolve().is_relative_to(scratch)
        return real_command(cmd, **kwargs)

    def no_alignment_move(source, target):
        raise AssertionError(f"main haplotag output was moved: {source} -> {target}")

    real_copyfile, real_copy2 = shutil.copyfile, shutil.copy2

    def no_alignment_copy(copy):
        def guarded(source, target, **kwargs):
            # Small VCF index publication copies are unrelated to the alignment.
            if Path(source).suffix in (".bam", ".cram"):
                raise OSError(
                    errno.EXDEV, f"unexpected alignment copy: {source} -> {target}"
                )
            return copy(source, target, **kwargs)

        return guarded

    monkeypatch.setattr(phasing, "run_command", command)
    monkeypatch.setattr(space_free_paths, "run_command", command)
    monkeypatch.setattr(phasing, "move_file", no_alignment_move, raising=False)
    monkeypatch.setattr(shutil, "copyfile", no_alignment_copy(real_copyfile))
    monkeypatch.setattr(shutil, "copy2", no_alignment_copy(real_copy2))
    return calls


@needs_htslib
@pytest.mark.parametrize("phaser", ["whatshap", "longphase"])
@pytest.mark.parametrize("fmt", ["bam", "cram"])
@pytest.mark.parametrize("region", [None, "chr1:90-220", "chr1:90-220,chr1:190-320"])
def test_haplotag_writes_destination_stage_and_preserves_ordered_records(
    haplotag_input,
    tmp_path,
    monkeypatch,
    phaser,
    fmt,
    region,
):
    sam, ref, vcf, scratch, result = haplotag_input
    reads = _haplotag_alignment(sam, ref, fmt)
    destination = tmp_path / "destination with spaces"
    destination.mkdir()
    output = destination / f"haplotagged.{fmt}"
    fallback = fmt == "cram" and phaser == "longphase"
    calls = _fake_haplotagger(monkeypatch, destination, scratch, fallback=fallback)

    phasing.haplotag(
        phaser, str(vcf), str(reads), str(ref), "sample", 1, str(output), region
    )

    expected_args = ["-T", str(ref)]
    if region:
        expected_args.append("-M")
    expected = _haplotag_view(
        *expected_args, str(reads), *(region.split(",") if region else [])
    )
    assert _haplotag_view("-T", str(ref), str(output)) == expected
    source_header = _haplotag_view("-H", str(reads))
    output_header = _haplotag_view("-H", str(output))
    assert [
        line for line in output_header.splitlines() if not line.startswith("@PG")
    ] == [line for line in source_header.splitlines() if not line.startswith("@PG")]
    queries = ("chr1:200-200", "chr1:900-900")
    if phaser == "whatshap" and fmt == "bam":
        queries = ("chr1:100-100", "chr1:110-110", *queries)
    for query in queries:
        linear = "".join(
            line + "\n"
            for line in expected.splitlines()
            if int(line.split("\t")[3])
            <= int(query.split(":")[1].split("-")[0])
            < int(line.split("\t")[3]) + 20
        )
        assert _haplotag_view("-T", str(ref), str(output), query) == linear
    assert len([cmd for cmd in calls if cmd[0] == phaser]) == 1
    if fallback:
        rewrites = [
            cmd
            for cmd in calls
            if cmd[:2] == ["samtools", "reheader"] and cmd[2] != "-i"
        ]
        assert len(rewrites) == 1
        staged = Path(rewrites[0][-1])
        assert staged.parent.parent == destination
        assert staged.parent.name.startswith(".wgse_alignment_")
        index_call = next(
            cmd
            for cmd in calls
            if cmd[:2] == ["samtools", "index"] and cmd[-1] == str(staged)
        )
        assert calls.index(rewrites[0]) < calls.index(index_call)
    assert Path(str(output) + (".crai" if fmt == "cram" else ".bai")).is_file()
    assert not list(destination.glob(".wgse_alignment_*"))
    assert not list(scratch.iterdir())
    assert [record.role for record in result.outputs] == ["haplotagged_alignments"]


@needs_htslib
@pytest.mark.parametrize("phaser", ["whatshap", "longphase"])
@pytest.mark.parametrize("fmt", ["bam", "cram"])
@pytest.mark.parametrize("failure", ["tool", "index", "cancel", "publication"])
def test_haplotag_failure_preserves_old_generation_and_reruns(
    haplotag_input,
    tmp_path,
    monkeypatch,
    phaser,
    fmt,
    failure,
):
    sam, ref, vcf, scratch, result = haplotag_input
    reads = _haplotag_alignment(sam, ref, fmt, include_pg=True)
    destination = tmp_path / "destination with spaces"
    destination.mkdir()
    output = destination / f"haplotagged.{fmt}"
    ext = ".crai" if fmt == "cram" else ".bai"
    index = Path(str(output) + ext)
    output.write_bytes(reads.read_bytes())
    index.write_bytes(Path(str(reads) + ext).read_bytes())
    old = output.read_bytes(), index.read_bytes()
    _fake_haplotagger(monkeypatch, destination, scratch, failure=failure)
    publish = publication.publish_alignment
    if failure == "publication":

        def failed_publish(*args, **kwargs):
            raise WGSExtractError("injected publication failure")

        monkeypatch.setattr(publication, "publish_alignment", failed_publish)
    with pytest.raises(KeyboardInterrupt if failure == "cancel" else WGSExtractError):
        phasing.haplotag(
            phaser, str(vcf), str(reads), str(ref), "sample", 1, str(output), None
        )
    assert (output.read_bytes(), index.read_bytes()) == old
    assert not result.outputs
    assert not list(destination.glob(".wgse_alignment_*"))
    assert not list(scratch.iterdir())
    if failure == "publication":
        monkeypatch.setattr(publication, "publish_alignment", publish)
        _fake_haplotagger(monkeypatch, destination, scratch)
        phasing.haplotag(
            phaser, str(vcf), str(reads), str(ref), "sample", 1, str(output), None
        )
        assert _haplotag_view(str(output)) == _haplotag_view(str(reads))


@pytest.mark.skipif(os.name == "nt", reason="SIGKILL is a POSIX signal")
@needs_htslib
def test_haplotag_sigkill_leaves_destination_stage_and_reruns(
    haplotag_input, tmp_path, monkeypatch
):
    sam, ref, vcf, scratch, result = haplotag_input
    reads = sam.with_suffix(".bam")
    _run("samtools", "view", "-b", "-o", str(reads), str(sam))
    _run("samtools", "index", str(reads))
    destination = tmp_path / "destination with spaces"
    destination.mkdir()
    output = destination / "haplotagged.bam"
    index = Path(str(output) + ".bai")
    output.write_bytes(reads.read_bytes())
    index.write_bytes(Path(str(reads) + ".bai").read_bytes())
    original = output.read_bytes(), index.read_bytes()
    marker = tmp_path / "stage-ready.txt"
    code = """
import subprocess
import sys
import time
from pathlib import Path
from wgsextract_cli.commands.call import phasing
from wgsextract_cli.core.config import settings
settings['temp_directory'] = sys.argv[5]
real_command = phasing.run_command
def command(cmd, **kwargs):
    if cmd[0] == 'whatshap':
        target = Path(cmd[cmd.index('-o') + 1])
        target.write_bytes(b'partial haplotag output')
        Path(sys.argv[6]).write_text(str(target), encoding='utf-8')
        time.sleep(60)
        return subprocess.CompletedProcess(cmd, 0)
    return real_command(cmd, **kwargs)
phasing.run_command = command
phasing.haplotag('whatshap', sys.argv[1], sys.argv[2], sys.argv[3],
                'sample', 1, sys.argv[4], None)
"""
    with (tmp_path / "killed-run.log").open("wb") as log:
        proc = subprocess.Popen(
            [
                sys.executable, "-c", code, str(vcf), str(reads), str(ref),
                str(output), str(scratch), str(marker),
            ],
            stdout=log,
            stderr=log,
            start_new_session=True,
        )  # fmt: skip
        try:
            deadline = time.monotonic() + 15
            # Opening the marker precedes writing its path. Wait for the reported
            # staged file, not just the empty marker, before killing its writer.
            while True:
                if marker.is_file():
                    reported = marker.read_text(encoding="utf-8")
                    if reported and Path(reported).is_file():
                        break
                if proc.poll() is not None or time.monotonic() > deadline:
                    pytest.fail("haplotag did not reach its private output stage")
                time.sleep(0.01)
        finally:
            if proc.poll() is None:
                process_registry.safe_killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
    orphaned = list(destination.glob(".wgse_alignment_*"))
    try:
        assert proc.returncode == -signal.SIGKILL
        assert len(orphaned) == 1
        staged = Path(marker.read_text(encoding="utf-8"))
        assert staged.parent == orphaned[0]
        assert staged.read_bytes() == b"partial haplotag output"
        assert not list(scratch.glob("**/.wgse_alignment_*"))
        assert (output.read_bytes(), index.read_bytes()) == original
        _fake_haplotagger(monkeypatch, destination, scratch)
        phasing.haplotag(
            "whatshap", str(vcf), str(reads), str(ref), "sample", 1, str(output), None
        )
        assert _run("samtools", "view", str(output)) == _run(
            "samtools", "view", str(reads)
        )
        assert _run("samtools", "view", str(output), "chr1:900-900").startswith(
            "read3\t"
        )
        assert staged.read_bytes() == b"partial haplotag output"
        assert list(destination.glob(".wgse_alignment_*")) == orphaned
        assert [record.role for record in result.outputs] == ["haplotagged_alignments"]
    finally:
        for stage in orphaned:
            shutil.rmtree(stage)
        for work in scratch.iterdir():
            if work.is_dir():
                shutil.rmtree(work)


@needs_htslib
@pytest.mark.parametrize("failure", [False, True])
def test_cram_reheader_fallback_stays_on_destination_volume(
    haplotag_input, tmp_path, monkeypatch, failure
):
    sam, ref, _vcf, scratch, _result = haplotag_input
    destination = tmp_path / "destination with spaces"
    destination.mkdir()
    cram = destination / "alignment.cram"
    _run("samtools", "view", "-C", "-T", str(ref), "-o", str(cram), str(sam))
    before = _run("samtools", "view", "-T", str(ref), str(cram))
    old_bytes = cram.read_bytes()
    real_command = space_free_paths.run_command
    real_replace = Path.replace
    rewrites = []

    def command(cmd, **kwargs):
        if cmd[:3] == ["samtools", "reheader", "-i"]:
            return subprocess.CompletedProcess(cmd, 1)
        if cmd[:2] == ["samtools", "reheader"]:
            rewrites.append(Path(kwargs["stdout"].name))
            if failure:
                kwargs["stdout"].write(b"partial rewrite")
                raise WGSExtractError("injected reheader failure")
        return real_command(cmd, **kwargs)

    def replace(source, target):
        if source.resolve().is_relative_to(scratch):
            raise OSError(errno.EXDEV, "simulated cross-volume rename")
        return real_replace(source, target)

    monkeypatch.setattr(space_free_paths, "run_command", command)
    monkeypatch.setattr(Path, "replace", replace)
    if failure:
        with pytest.raises(WGSExtractError, match="injected reheader failure"):
            space_free_paths.restore_cram_paths(
                str(cram),
                {str(ref.resolve()): str(ref.resolve()) + ".restored"},
                str(scratch),
            )
        assert cram.read_bytes() == old_bytes
    else:
        space_free_paths.restore_cram_paths(
            str(cram),
            {str(ref.resolve()): str(ref.resolve()) + ".restored"},
            str(scratch),
        )
    assert len(rewrites) == 1
    assert rewrites[0].is_relative_to(destination)
    assert not rewrites[0].exists()
    assert _run("samtools", "view", "-T", str(ref), str(cram)) == before
    if not failure:
        assert "UR:" + str(ref.resolve()) + ".restored" in _run(
            "samtools", "view", "-H", str(cram)
        )
    assert [p.name for p in destination.iterdir()] == ["alignment.cram"]
