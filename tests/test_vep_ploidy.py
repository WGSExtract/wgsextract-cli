"""`annotate vep` ploidy for calling a BAM or CRAM (#1244)."""

from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fake_tool_launchers import python_tool
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import needs_htslib, vcf_calls
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.api import AnnotateVepParams
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.ref_library.assets import sequence_signature
from wgsextract_cli.core.utils import run_command

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_GENOME = "ACGTTGCAAGCTTCGATCGGATCCTAGCATGCAAGTCCGATAGCTAGCTTACGGATCAGTCAGGATC" * 8
_T2T = {"chr1": 248387328, "chrX": 154259566, "chrY": 62460029, "chrM": 16569}

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL

_VEP_BOOL_FLAGS = frozenset(
    {
        "--vcf",
        "--json",
        "--tab",
        "--offline",
        "--everything",
        "--symbol",
        "--canonical",
        "--mane",
        "--biotype",
        "--variant_class",
        "--overlaps",
    }
)
_VEP_VALUE_OPTS = frozenset(
    {
        "-i",
        "-o",
        "--fork",
        "--assembly",
        "--fasta",
        "--dir_cache",
        "--cache_version",
        "--sift",
        "--polyphen",
        "--max_sv_size",
        "--buffer_size",
        "--compress_output",
    }
)

_FAKE_VEP_SCRIPT = """\
import json, subprocess, sys
from pathlib import Path

BOOL_FLAGS = {bool_flags!r}
VALUE_OPTS = {value_opts!r}

argv = sys.argv[1:]
if argv == ["--version"]:
    print("ensembl-vep : 116.0")
    sys.exit(0)

inp = None
out = None
compress_output = False
idx = 0
while idx < len(argv):
    tok = argv[idx]
    if tok in BOOL_FLAGS:
        idx += 1
    elif tok in VALUE_OPTS:
        if idx + 1 >= len(argv):
            sys.exit(2)
        val = argv[idx + 1]
        if not val or val.startswith("-"):
            sys.exit(2)
        if tok == "-i":
            if inp is not None:
                sys.exit(2)
            inp = val
        elif tok == "-o":
            if out is not None:
                sys.exit(2)
            out = val
        elif tok == "--compress_output":
            if val != "bgzip" or compress_output:
                sys.exit(2)
            compress_output = True
        idx += 2
    else:
        sys.exit(2)

if inp is None or out is None:
    sys.exit(2)

with open({log!r}, "a", encoding="utf-8", newline="\\n") as handle:
    handle.write(json.dumps(argv) + "\\n")
if compress_output:
    subprocess.run([{bcftools!r}, "view", "-Oz", "-o", out, inp], check=True)
else:
    Path(out).write_bytes(b"#Uploaded_variation\\tLocation\\n")
Path(out + "_summary.html").write_bytes(b"<html/>")
sys.exit(0)
"""


def _parse_fake_vep_args(argv: list[str]) -> tuple[str, str, bool] | None:
    """Strictly validate fake VEP CLI arguments; return ``None`` on invalid argv."""
    inp: str | None = None
    out: str | None = None
    compress_output = False
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok in _VEP_BOOL_FLAGS:
            idx += 1
        elif tok in _VEP_VALUE_OPTS:
            if idx + 1 >= len(argv):
                return None
            val = argv[idx + 1]
            if not val or val.startswith("-"):
                return None
            if tok == "-i":
                if inp is not None:
                    return None
                inp = val
            elif tok == "-o":
                if out is not None:
                    return None
                out = val
            elif tok == "--compress_output":
                if val != "bgzip" or compress_output:
                    return None
                compress_output = True
            idx += 2
        else:
            return None
    if inp is None or out is None:
        return None
    return inp, out, compress_output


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
    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _resolve_exe(exe: str, path_env: str) -> Path | None:
    try:
        candidate = (
            shutil.which(exe, path=path_env)
            if os.sep not in exe and "/" not in exe
            else exe
        )
        return Path(candidate).resolve() if candidate else None
    except OSError:
        return None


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


def _run_fake_vep_in_process(argv: list[str], log: Path) -> tuple[int, str, str] | None:
    if argv == ["--version"]:
        return (0, "ensembl-vep : 116.0\n", "")
    parsed = _parse_fake_vep_args(argv)
    if parsed is None:
        return (2, "", "")
    inp, out, compress_output = parsed
    inp_path = Path(inp)
    if compress_output:
        if not inp_path.is_file():
            return None
        inp_is_bgzf = is_bgzf(inp)
        if not inp_is_bgzf:
            try:
                with inp_path.open("rb") as fh:
                    magic = fh.read(2)
            except OSError:
                return None
            # Delegate ordinary non-BGZF gzip inputs to the real launcher (`bcftools view -Oz`).
            if magic == b"\x1f\x8b":
                return None
            if _get_pysam() is None:
                return None
    with log.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(argv) + "\n")
    if compress_output:
        if inp_is_bgzf:
            shutil.copy2(inp, out)
        else:
            pysam = _get_pysam()
            assert pysam is not None
            with _PYSAM_LOCK:
                raw = inp_path.read_bytes()
                with pysam.BGZFile(out, "wb") as sink:
                    sink.write(raw)
    else:
        Path(out).write_bytes(b"#Uploaded_variation\tLocation\n")
    Path(out + "_summary.html").write_bytes(b"<html/>")
    return (0, "", "")


def _run_vep_ploidy_pysam_op(
    cmd: Sequence[Any],
    *,
    samtools_expected: Path | None,
    bcftools_expected: Path | None,
    tabix_expected: Path | None,
    fake_vep_targets: dict[Path, tuple[Path, str]],
    path_env: str,
) -> tuple[int, str, str] | None:
    if len(cmd) < 2 or not isinstance(cmd[0], str):
        return None
    exe = cmd[0]
    str_args: list[str] = []
    for part in cmd[1:]:
        raw = os.fspath(part) if isinstance(part, os.PathLike) else part
        if not isinstance(raw, str):
            return None
        str_args.append(raw)

    resolved_exe = _resolve_exe(exe, path_env)
    if resolved_exe is None:
        return None

    fake_target = fake_vep_targets.get(resolved_exe)
    if fake_target is not None:
        log, _bcftools_path = fake_target
        return _run_fake_vep_in_process(str_args, log)

    pysam = _get_pysam()
    if pysam is None or len(str_args) < 2:
        return None

    if samtools_expected is not None and resolved_exe == samtools_expected:
        # Intercept explicit `--no-PG` header reads only (delegate plain `view -H`).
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

        if (
            len(str_args) == 6
            and str_args[0] == "view"
            and str_args[1:3] in (["--no-PG", "-H"], ["-H", "--no-PG"])
            and str_args[3] == "-T"
        ):
            ref_path, target = str_args[4], str_args[5]
            if (
                not target
                or target.startswith("-")
                or not Path(target).is_file()
                or not Path(ref_path).is_file()
            ):
                return None
            mode = "rc" if target.endswith(".cram") else "rb"
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.AlignmentFile(
                        target, mode, reference_filename=ref_path
                    ) as af:
                        return (0, str(af.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        if len(str_args) == 4 and str_args[:3] == ["quickcheck", "-v", "-u"]:
            target = str_args[3]
            if not target or target.startswith("-") or not Path(target).is_file():
                return None
            if not target.endswith(".bam"):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.AlignmentFile(target, "rb") as af:
                        _ = af.header
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)
        return None

    if bcftools_expected is not None and resolved_exe == bcftools_expected:
        # Intercept `--no-version -h` only (delegate plain `bcftools view -h`).
        if (
            len(str_args) == 4
            and str_args[0] == "view"
            and str_args[1] == "--no-version"
            and str_args[2] == "-h"
        ):
            target = str_args[3]
            if not target or target.startswith("-") or not Path(target).is_file():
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
        return None

    if tabix_expected is not None and resolved_exe == tabix_expected:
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
    return None


@pytest.fixture
def _vep_ploidy_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> dict[Path, tuple[Path, str]]:
    from tests.vcf_pipeline_helpers import install_cached_build_parser

    install_cached_build_parser(monkeypatch)
    samtools_expected = _resolve_pinned_tool("samtools")
    bcftools_expected = _resolve_pinned_tool("bcftools")
    tabix_expected = _resolve_pinned_tool("tabix")
    fake_vep_targets: dict[Path, tuple[Path, str]] = {}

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
                result = _run_vep_ploidy_pysam_op(
                    command,
                    samtools_expected=samtools_expected,
                    bcftools_expected=bcftools_expected,
                    tabix_expected=tabix_expected,
                    fake_vep_targets=fake_vep_targets,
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
                    return _CompletedProcess(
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
    install_session_probe_cache(monkeypatch, tmp_path_factory, trusted_spawns=(_spawn,))
    return fake_vep_targets


@pytest.fixture
def fake_vep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _vep_ploidy_runtime: dict[Path, tuple[Path, str]],
) -> Any:
    """Install a lightweight fake `vep` / `vep-rs` with in-process dispatch."""
    from wgsextract_cli.api import _platform_support
    from wgsextract_cli.core.config import settings

    monkeypatch.setitem(settings, "vep_engine", "ensembl")
    monkeypatch.setattr(_platform_support, "sys", SimpleNamespace(platform="linux"))
    for assembly in ("GRCh38", "GRCh37"):
        release = tmp_path / "homo_sapiens" / f"116_{assembly}"
        (release / "1").mkdir(parents=True)
        (release / "info.txt").touch()
    log = tmp_path / "vep_calls.jsonl"
    bcftools_path = shutil.which("bcftools") or "bcftools"

    def install(dirname: str = "fakebin", tool: str = "vep") -> None:
        bindir = tmp_path / dirname
        bindir.mkdir(exist_ok=True)
        source = _FAKE_VEP_SCRIPT.format(
            bool_flags=set(_VEP_BOOL_FLAGS),
            value_opts=set(_VEP_VALUE_OPTS),
            log=str(log),
            bcftools=bcftools_path,
        )
        launcher = python_tool(bindir, tool, source)
        _vep_ploidy_runtime[launcher.resolve()] = (log, bcftools_path)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
        clear_tool_caches()

    def calls() -> list[list[str]]:
        if not log.exists():
            return []
        return [
            json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
        ]

    install()
    calls.install = install  # type: ignore[attr-defined]
    return calls


def _write_lf_fasta_indexed(path: Path, contigs: dict[str, str]) -> Path:
    """Write a single-line FASTA and its ``.fai`` index with explicit LF bytes."""
    fasta_chunks: list[bytes] = []
    fai_lines: list[str] = []
    offset = 0
    for name, seq in contigs.items():
        header = f">{name}\n".encode("ascii")
        seq_bytes = seq.encode("ascii")
        offset += len(header)
        fai_lines.append(f"{name}\t{len(seq)}\t{offset}\t{len(seq)}\t{len(seq) + 1}\n")
        offset += len(seq_bytes) + 1
        fasta_chunks.append(header)
        fasta_chunks.append(seq_bytes + b"\n")
    path.write_bytes(b"".join(fasta_chunks))
    Path(f"{path}.fai").write_bytes("".join(fai_lines).encode("ascii"))
    return path


def _write_lf_sam_to_bam(lines: Sequence[str], bam_path: Path) -> str:
    """Write SAM with explicit LF bytes, then sort and index with samtools."""
    sam = bam_path.with_suffix(".sam")
    sam.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    samtools = get_tool_path("samtools")
    assert samtools is not None
    run_command([samtools, "sort", "-o", str(bam_path), str(sam)])
    run_command([samtools, "index", str(bam_path)])
    return str(bam_path)


@pytest.fixture(scope="session")
def _cached_snps_bam_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the shared SNP BAM + reference once per session under basetemp."""
    from tests.fixture_cache_paths import shared_basetemp_cache

    cache_root = shared_basetemp_cache(tmp_path_factory, "vep-ploidy-snps-bam")
    entry = cache_root / "snps-v1"
    marker = entry / ".ready"
    needed = ("ref.fa", "ref.fa.fai", "s.bam", "s.bam.bai")
    if not (marker.is_file() and all((entry / name).is_file() for name in needed)):
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not (
                marker.is_file() and all((entry / name).is_file() for name in needed)
            ):
                staging = cache_root / f"snps-v1.staging.{os.getpid()}"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                try:
                    _write_lf_fasta_indexed(staging / "ref.fa", {"chr1": _GENOME})
                    alt = {"A": "C", "C": "G", "G": "T", "T": "A"}
                    lines = [
                        "@HD\tVN:1.6\tSO:unsorted",
                        f"@SQ\tSN:chr1\tLN:{len(_GENOME)}",
                    ]
                    for snp in (101, 301):
                        start = snp - 50
                        seq = list(_GENOME[start - 1 : start + 99])
                        seq[snp - start] = alt[seq[snp - start]]
                        for i in range(20):
                            lines.append(
                                f"r{snp}_{i}\t0\tchr1\t{start}\t60\t100M\t*\t0\t0\t"
                                f"{''.join(seq)}\t{'I' * 100}"
                            )
                    _write_lf_sam_to_bam(lines, staging / "s.bam")
                    (staging / ".ready").write_bytes(b"ok\n")
                    if entry.exists():
                        shutil.rmtree(entry)
                    staging.rename(entry)
                finally:
                    if staging.exists():
                        shutil.rmtree(staging)
    return entry


def _copy_bam_with_snps(tmp_path: Path, cached_dir: Path) -> tuple[str, str]:
    for name in ("ref.fa", "ref.fa.fai", "s.bam", "s.bam.bai"):
        shutil.copy2(cached_dir / name, tmp_path / name)
    return str(tmp_path / "ref.fa"), str(tmp_path / "s.bam")


def _vep_rs_caches(tmp_path: Path, *assemblies: str) -> None:
    for assembly in assemblies:
        (tmp_path / "vep-rs" / "homo_sapiens" / f"116_{assembly}").mkdir(parents=True)


def _write_header_only_bam(
    bam_path: Path,
    contigs: list[tuple[str, int]],
    *,
    comments: list[str] | None = None,
) -> str:
    pysam = _get_pysam()
    if pysam is None:
        header_lines = ["@HD\tVN:1.6\tSO:coordinate"]
        header_lines += [f"@SQ\tSN:{name}\tLN:{length}" for name, length in contigs]
        header_lines += [f"@CO\t{comment}" for comment in (comments or ())]
        return _write_lf_sam_to_bam(header_lines, bam_path)
    header: dict[str, Any] = {
        "HD": {"VN": "1.6", "SO": "coordinate"},
        "SQ": [{"SN": name, "LN": length} for name, length in contigs],
    }
    if comments:
        header["CO"] = list(comments)
    with _PYSAM_LOCK:
        prev = pysam.set_verbosity(0)
        try:
            with pysam.AlignmentFile(str(bam_path), "wb", header=header):
                pass
            pysam.index(str(bam_path))
        finally:
            pysam.set_verbosity(prev)
    return str(bam_path)


def _read_less_bam(
    tmp_path: Path, contigs: dict[str, int], bam_contigs: list[str] | None = None
) -> tuple[str, str]:
    """A FASTA stand-in indexed with ``contigs`` and a read-less BAM whose
    header lists ``bam_contigs`` of them (default: all)."""
    fasta = tmp_path / "ref.fa"
    fasta.write_bytes("".join(f">{name}\nA\n" for name in contigs).encode("utf-8"))
    Path(f"{fasta}.fai").write_bytes(
        "".join(
            f"{name}\t{length}\t0\t1\t2\n" for name, length in contigs.items()
        ).encode("utf-8")
    )
    selected = [(name, contigs[name]) for name in (bam_contigs or contigs)]
    bam = _write_header_only_bam(tmp_path / "s.bam", selected)
    return str(fasta), bam


def _fast_vcf_calls(vcf: str | Path) -> list[tuple[str, ...]]:
    pysam = _get_pysam()
    if pysam is None:
        return vcf_calls(vcf)
    with _PYSAM_LOCK:
        prev = pysam.set_verbosity(0)
        try:
            with pysam.VariantFile(str(vcf)) as vf:
                if len(vf.header.samples) != 1:
                    return vcf_calls(vcf)
                sample = vf.header.samples[0]
                rows: list[tuple[str, ...]] = []
                for rec in vf:
                    alts = ",".join(rec.alts) if rec.alts else "."
                    s = rec.samples[sample]
                    alleles = s.allele_indices
                    sep = "|" if s.phased else "/"
                    gt = (
                        sep.join("." if a is None else str(a) for a in alleles)
                        if alleles
                        else "."
                    )
                    rows.append((rec.chrom, str(rec.pos), rec.ref, alts, gt))
                return rows
        except (OSError, ValueError):
            return vcf_calls(vcf)
        finally:
            pysam.set_verbosity(prev)


@pytest.mark.parametrize("build", ["unknown", "t2t"])
def test_1244_bam_of_a_build_without_a_ploidy_preset_is_refused(
    tmp_path, fake_vep, _cached_snps_bam_dir, build
):
    """#1244: a BAM of an unrecognised build was called with GRCh37's ploidy,
    and a T2T one with GRCh38's, whose PAR coordinates aren't CHM13's. Like
    `call small`, `annotate vep` refuses both and names the fix; a ploidy file runs."""
    fake_vep.install(tool="vep-rs")
    _vep_rs_caches(tmp_path, "T2T-CHM13v2.0" if build == "t2t" else "GRCh38")
    fasta, bam = (
        _read_less_bam(tmp_path, _T2T)
        if build == "t2t"
        else _copy_bam_with_snps(tmp_path, _cached_snps_bam_dir)
    )
    # With the sex known, the other build's sex-dependent preset applied.
    run_wgsextract("library", "facts", "set", "--input", bam, "--sex", "Male")
    params = AnnotateVepParams(
        input=Path(bam), ref=Path(fasta), engine="vep-rs", vep_cache=tmp_path
    )

    result = api.annotate.vep(params, check=False)

    assert result.status != "ok"
    [failure] = [w for w in result.warnings if w.code == "input_failed"]
    assert "--ploidy-file" in failure.message
    assert f"reference build: {build}" in failure.message
    assert fake_vep() == []
    assert not (tmp_path / "WGSEv6" / "s_vep.vcf.gz").exists()

    ploidy = tmp_path / "ploidy.txt"
    ploidy.write_text("* * * M 2\n* * * F 2\n", encoding="utf-8")
    api.annotate.vep(replace(params, ploidy_file=ploidy))
    assert len(fake_vep()) == 1
    assert (tmp_path / "WGSEv6" / "s_vep.vcf.gz").exists()


@pytest.mark.parametrize("shown_by", ["header", "reference"])
def test_1244_assembly_contradicting_the_alignment_is_refused(
    tmp_path, fake_vep, shown_by
):
    """Copilot reviews of #1333 (annotate vep wrong-build ploidy): `--assembly
    GRCh38` on a T2T BAM with a neutrally named FASTA bypassed the refusal and
    called it with GRCh38's ploidy, also when only the FASTA's index showed
    T2T because the BAM's header lacked chr1."""
    fake_vep.install(tool="vep-rs")
    _vep_rs_caches(tmp_path, "GRCh38")
    bam_contigs = None if shown_by == "header" else ["chrX", "chrY", "chrM"]
    fasta, bam = _read_less_bam(tmp_path, _T2T, bam_contigs)
    run_wgsextract("library", "facts", "set", "--input", bam, "--sex", "Male")
    params = AnnotateVepParams(
        input=Path(bam),
        ref=Path(fasta),
        engine="vep-rs",
        vep_cache=tmp_path,
        vep_assembly="GRCh38",
    )

    result = api.annotate.vep(params, check=False)

    [failure] = [w for w in result.warnings if w.code == "input_failed"]
    assert "t2t" in failure.message and "--assembly" in failure.message
    assert fake_vep() == []


def test_1346_cached_contig_count_does_not_choose_ploidy_or_override_assembly(
    tmp_path, fake_vep
):
    """Copilot review of #1333 (annotate vep wrong-build ploidy): an 86-contig
    header without chr1, which only its contig count calls hg19, refused
    `--assembly GRCh38` despite a matching FASTA and an explicit ploidy."""
    fake_vep.install(tool="vep-rs")
    _vep_rs_caches(tmp_path, "GRCh38")
    fasta, bam = _read_less_bam(tmp_path, {f"c{i}": 1000 for i in range(1, 87)})

    params = AnnotateVepParams(
        input=Path(bam), ref=Path(fasta), engine="vep-rs", vep_cache=tmp_path
    )
    for _ in range(2):  # The second run reads the weak build from the workspace.
        result = api.annotate.vep(params, check=False)
        [failure] = [w for w in result.warnings if w.code == "input_failed"]
        assert "not confirmed" in failure.message and "--assembly" in failure.message

    api.annotate.vep(replace(params, vep_assembly="GRCh38", ploidy="2"))

    assert len(fake_vep()) == 1
    assert (tmp_path / "WGSEv6" / "s_vep.vcf.gz").exists()


def test_1346_vep_refuses_a_filename_only_preset_until_assembly_is_given(
    tmp_path, fake_vep, _cached_snps_bam_dir
):
    fake_vep.install(tool="vep-rs")
    _vep_rs_caches(tmp_path, "GRCh38")
    fasta, bam = _copy_bam_with_snps(tmp_path, _cached_snps_bam_dir)
    named_ref = Path(fasta).with_name("hg38.fa")
    Path(fasta).rename(named_ref)
    params = AnnotateVepParams(
        input=Path(bam), ref=named_ref, engine="vep-rs", vep_cache=tmp_path
    )

    result = api.annotate.vep(params, check=False)

    [failure] = [w for w in result.warnings if w.code == "input_failed"]
    assert result.status == "failed"
    assert "not confirmed" in failure.message
    assert "--assembly" in failure.message and "--ploidy-file" in failure.message
    assert not (tmp_path / "WGSEv6" / "s_vep.vcf.gz").exists()

    api.annotate.vep(replace(params, vep_assembly="GRCh38"))
    assert [row[1] for row in _fast_vcf_calls(tmp_path / "WGSEv6" / "s_vep.vcf.gz")] == [
        "101", "301",
    ]  # fmt: skip


@pytest.mark.parametrize("assembly", ["GRCh38", "T2T-CHM13v2.0", None])
def test_1435_vep_refuses_t2t_reference_for_grch38_bam(tmp_path, fake_vep, assembly):
    fake_vep.install(tool="vep-rs")
    _vep_rs_caches(tmp_path, "GRCh38", "T2T-CHM13v2.0")
    fasta, _ = _read_less_bam(tmp_path, _T2T)
    bam = _write_header_only_bam(tmp_path / "grch38.bam", [("chr1", 248956422)])

    result = api.annotate.vep(
        AnnotateVepParams(
            input=Path(bam), ref=Path(fasta), engine="vep-rs", vep_cache=tmp_path,
            vep_assembly=assembly, ploidy="2",
        ),
        check=False,
    )  # fmt: skip

    [failure] = [w for w in result.warnings if w.code == "input_failed"]
    assert result.status == "failed"
    assert "alignment header is hg38" in failure.message
    assert "--ref is t2t" in failure.message
    if assembly:
        assert f"--assembly is {assembly}" in failure.message
    assert fake_vep() == []


def test_1346_stale_header_md5_does_not_choose_ploidy_over_contig_lengths(
    tmp_path, fake_vep
):
    fake_vep.install(tool="vep-rs")
    _vep_rs_caches(tmp_path, "GRCh38", "T2T-CHM13v2.0")
    fasta, _ = _read_less_bam(tmp_path, _T2T)
    bam = _write_header_only_bam(
        tmp_path / "t2t-with-grch38-tag.bam",
        list(_T2T.items()),
        comments=["MD5:bd894134bddba260df88a90123a2ee9c"],
    )

    result = api.annotate.vep(
        AnnotateVepParams(
            input=Path(bam), ref=Path(fasta), engine="vep-rs", vep_cache=tmp_path
        ),
        check=False,
    )

    [failure] = [w for w in result.warnings if w.code == "input_failed"]
    assert (
        "reference build: t2t" in failure.message and "--ploidy-file" in failure.message
    )
    assert fake_vep() == []


@pytest.mark.parametrize(
    "override",
    [
        "--assembly GRCh37",
        "-FAS=foreign.fa",
        "--as GRCh37",
        "--fa foreign.fa",
        "--grch37",
        "--grc",
    ],
)
def test_1435_raw_vep_arguments_cannot_replace_validated_inputs(
    tmp_path, fake_vep, _cached_snps_bam_dir, override
):
    fasta, bam = _copy_bam_with_snps(tmp_path, _cached_snps_bam_dir)
    result = api.annotate.vep(
        AnnotateVepParams(
            input=Path(bam), ref=Path(fasta), engine="ensembl", vep_cache=tmp_path,
            vep_assembly="GRCh38", ploidy="2", vep_args=override,
        ),
        check=False,
    )  # fmt: skip

    assert result.status == "failed"
    assert "--vep-args" in str(result.error) and "--assembly" in str(result.error)
    assert fake_vep() == []


@pytest.mark.parametrize("case", ["mismatch", "missing_cache", "matching_cache"])
def test_1435_vep_detects_an_unindexed_gzip_reference_by_signature(
    tmp_path, fake_vep, _cached_snps_bam_dir, monkeypatch, case
):
    from wgsextract_cli.core.constants import REFERENCE_MODELS

    source, bam = _copy_bam_with_snps(tmp_path, _cached_snps_bam_dir)
    original = Path(source).read_bytes()
    fasta = tmp_path / "reference.fa.gz"
    fasta.write_bytes(gzip.compress(original + b">chr2\nCCCC\n"))
    signature = sequence_signature({"chr1": len(original.splitlines()[1]), "chr2": 4})
    monkeypatch.setitem(REFERENCE_MODELS, signature, ["hg38", "", "catalog.fa.gz"])
    fake_vep.install(tool="vep-rs")
    _vep_rs_caches(tmp_path, "GRCh38" if case == "matching_cache" else "GRCh37")

    result = api.annotate.vep(
        AnnotateVepParams(
            input=Path(bam), ref=fasta, engine="vep-rs", vep_cache=tmp_path,
            vep_assembly="GRCh37" if case == "mismatch" else None,
        ),
        check=False,
    )  # fmt: skip

    if case == "matching_cache":
        assert result.status == "ok", result.error
        assert [
            row[1] for row in _fast_vcf_calls(tmp_path / "WGSEv6" / "s_vep.vcf.gz")
        ] == [
            "101", "301",
        ]  # fmt: skip
        [args] = fake_vep()
        # contract: annotation must use the assembly confirmed before calling.
        assert args[args.index("--assembly") + 1] == "GRCh38"
        return
    assert result.status == "failed"
    if case == "mismatch":
        [failure] = [w for w in result.warnings if w.code == "input_failed"]
        assert "--ref is hg38" in failure.message
        assert "--assembly is GRCh37" in failure.message
    else:
        assert "Missing or incomplete" in str(result.error)
        assert "116_GRCh38" in str(result.error)
    assert fake_vep() == []


@pytest.mark.parametrize(
    ("name", "assembly"),
    [("ploidy.txt", None), ("ploidy_t2t.txt", "T2T-CHM13v2.0")],
)
def test_1244_unknown_build_bam_uses_the_library_ploidy_file(
    tmp_path, fake_vep, _cached_snps_bam_dir, name, assembly
):
    """Copilot review of #1333 (annotate vep wrong-build ploidy): an unknown-build
    BAM ignored the build-agnostic ploidy.txt beside its FASTA, and with
    `--assembly T2T-CHM13v2.0` ignored ploidy_t2t.txt, so both were refused."""
    fake_vep.install(tool="vep-rs")
    _vep_rs_caches(tmp_path, "GRCh38", "T2T-CHM13v2.0")
    fasta, bam = _copy_bam_with_snps(tmp_path, _cached_snps_bam_dir)
    (tmp_path / name).write_text("* * * M 1\n* * * F 1\n", encoding="utf-8")

    api.annotate.vep(
        AnnotateVepParams(
            input=Path(bam),
            ref=Path(fasta),
            engine="vep-rs",
            vep_cache=tmp_path,
            vep_assembly=assembly,
        )
    )

    calls = _fast_vcf_calls(tmp_path / "WGSEv6" / "s_vep.vcf.gz")
    assert [(c[1], c[4]) for c in calls] == [("101", "1"), ("301", "1")]
