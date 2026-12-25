"""Local, offline dependency errors for #1131's opt-in CUDA PairHMM."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import struct
import subprocess
import sys
import threading
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fake_tool_launchers import expose_tool_fakes, python_tool
from tests.htslib_helpers import require_runnable
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.core import native_host, native_pairhmm, windows_arm64
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.native_pairhmm import cuda_pairhmm_java_options
from wgsextract_cli.core.utils import UsageError, run_command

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


def _write_fasta_and_fai(path: Path, contigs: dict[str, str]) -> Path:
    fa_chunks: list[bytes] = []
    fai_lines: list[bytes] = []
    offset = 0
    for name, seq in contigs.items():
        header = f">{name}\n".encode("ascii")
        fa_chunks.append(header)
        offset += len(header)
        seq_bytes = seq.encode("ascii")
        line_bases = len(seq_bytes)
        body = seq_bytes + b"\n"
        fa_chunks.append(body)
        fai_lines.append(
            f"{name}\t{line_bases}\t{offset}\t{line_bases}\t{line_bases + 1}\n".encode(
                "ascii"
            )
        )
        offset += len(body)
    path.write_bytes(b"".join(fa_chunks))
    Path(f"{path}.fai").write_bytes(b"".join(fai_lines))
    return path


def _write_bam_and_bai(lines: Sequence[str], bam_path: Path) -> Path:
    pysam = _get_pysam()
    if pysam is None:
        sam_path = bam_path.with_suffix(".unsorted.sam")
        sam_lines = [
            "@HD\tVN:1.6\tSO:unsorted",
            *(line for line in lines if not line.startswith("@HD\t")),
        ]
        sam_path.write_bytes(("\n".join(sam_lines) + "\n").encode("utf-8"))
        run_command(["samtools", "sort", "-o", str(bam_path), str(sam_path)])
        run_command(["samtools", "index", str(bam_path)])
        return bam_path

    sq: list[dict[str, object]] = []
    rg: list[dict[str, str]] = []
    records_text: list[str] = []
    for line in lines:
        if line.startswith("@SQ\t"):
            fields = dict(part.split(":", 1) for part in line.split("\t")[1:])
            sq.append({"SN": fields["SN"], "LN": int(fields["LN"])})
        elif line.startswith("@RG\t"):
            rg.append(dict(part.split(":", 1) for part in line.split("\t")[1:]))
        elif not line.startswith("@"):
            records_text.append(line)
    header_dict: dict[str, object] = {
        "HD": {"VN": "1.6", "SO": "coordinate"},
        "SQ": sq,
    }
    if rg:
        header_dict["RG"] = rg
    with _PYSAM_LOCK:
        prev = pysam.set_verbosity(0)
        try:
            header = pysam.AlignmentHeader.from_dict(header_dict)
            records = [
                pysam.AlignedSegment.fromstring(line, header) for line in records_text
            ]
            records.sort(
                key=lambda r: (
                    r.reference_id if r.reference_id >= 0 else 1_000_000,
                    r.reference_start,
                )
            )
            with pysam.AlignmentFile(str(bam_path), "wb", header=header) as out:
                for rec in records:
                    out.write(rec)
            pysam.index(str(bam_path))
        finally:
            pysam.set_verbosity(prev)
    return bam_path


@pytest.fixture
def _fast_gatk_cuda_runtime(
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
    trusted: list[Any] = []
    if _get_pysam() is not None and samtools_expected is not None:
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
                if (
                    isinstance(env, Mapping)
                    and isinstance(env.get("PATH"), str)
                    and _matches_tool(command[0], samtools_expected, env["PATH"])
                ):
                    str_args: list[str] = []
                    for part in command[1:]:
                        raw = os.fspath(part) if isinstance(part, os.PathLike) else part
                        if not isinstance(raw, str):
                            str_args = []
                            break
                        str_args.append(raw)
                    out_text: str | None = None
                    pysam = _get_pysam()
                    if pysam is not None and str_args:
                        # Delegate plain `view -H` / `-h` per #2297 guardrails.
                        if (
                            len(str_args) == 4
                            and str_args[:3] == ["quickcheck", "-v", "-u"]
                            and not str_args[3].startswith("-")
                            and Path(str_args[3]).is_file()
                            and _is_bgzf_file(Path(str_args[3]))
                        ):
                            with _PYSAM_LOCK:
                                prev = pysam.set_verbosity(0)
                                try:
                                    out_text = pysam.quickcheck("-v", "-u", str_args[3])
                                except (OSError, ValueError, pysam.SamtoolsError):
                                    out_text = None
                                finally:
                                    pysam.set_verbosity(prev)
                        elif (
                            len(str_args) == 2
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
                                except (OSError, ValueError, pysam.SamtoolsError):
                                    out_text = None
                                finally:
                                    pysam.set_verbosity(prev)
                        elif (
                            len(str_args) == 2
                            and str_args[0] == "view"
                            and not str_args[1].startswith("-")
                            and Path(str_args[1]).is_file()
                            and _is_bgzf_file(Path(str_args[1]))
                        ):
                            with _PYSAM_LOCK:
                                prev = pysam.set_verbosity(0)
                                try:
                                    out_text = pysam.view(str_args[1])
                                except (OSError, ValueError, pysam.SamtoolsError):
                                    out_text = None
                                finally:
                                    pysam.set_verbosity(prev)
                        elif (
                            len(str_args) == 8
                            and str_args[:5]
                            == ["bedcov", "-j", "-d", "1", "--reference"]
                            and all(not p.startswith("-") for p in str_args[5:])
                            and Path(str_args[5]).is_file()
                            and Path(str_args[6]).is_file()
                            and Path(str_args[7]).is_file()
                            and Path(f"{str_args[7]}.bai").is_file()
                            and _is_bgzf_file(Path(str_args[7]))
                        ):
                            with _PYSAM_LOCK:
                                prev = pysam.set_verbosity(0)
                                try:
                                    out_text = pysam.bedcov(*str_args[1:])
                                except (OSError, ValueError, pysam.SamtoolsError):
                                    out_text = None
                                finally:
                                    pysam.set_verbosity(prev)
                        elif (
                            len(str_args) == 8
                            and str_args[:4] == ["head", "-h", "0", "-n"]
                            and _is_positive_ascii_int(str_args[4])
                            and str_args[5] == "--reference"
                            and not str_args[6].startswith("-")
                            and not str_args[7].startswith("-")
                            and Path(str_args[6]).is_file()
                            and Path(str_args[7]).is_file()
                            and _is_bgzf_file(Path(str_args[7]))
                        ):
                            with _PYSAM_LOCK:
                                prev = pysam.set_verbosity(0)
                                try:
                                    out_text = pysam.head(*str_args[1:])
                                except (OSError, ValueError, pysam.SamtoolsError):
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


def sidecar(path: Path, *, complete: bool = True) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "META-INF/wgse-pairhmm.json",
            json.dumps(
                {
                    "schema": 1,
                    "gatk": "4.6.2.0",
                    "gkl": "0.8.11",
                    "backend": "cuda",
                }
            ),
        )
        if complete:
            for suffix in ("", "_omp"):
                archive.writestr(
                    f"com/intel/gkl/native/libgkl_pairhmm{suffix}.so", b"fixture"
                )
    return path


@pytest.fixture
def linux_x86(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: None)
    host = SimpleNamespace(platform="linux")
    arch = SimpleNamespace(machine=lambda: "x86_64")
    for module in (native_pairhmm, native_host):
        monkeypatch.setattr(module, "sys", host)
        monkeypatch.setattr(module, "platform", arch)


@pytest.fixture
def cuda_jar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linux_x86: None) -> Path:
    # Simulate a launcher-safe Linux resolution, but read the real test archive.
    # A resolved Windows path includes a drive colon and fails the earlier guard.
    monkeypatch.chdir(tmp_path)
    path = Path("cuda.jar")
    original_resolve = Path.resolve

    def resolve(candidate: Path, strict: bool = False) -> Path:
        if candidate == path:
            return path
        return original_resolve(candidate, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    return path


@pytest.mark.parametrize("kind", ["missing", "corrupt", "incomplete"])
def test_1131_missing_or_invalid_sidecar_errors_without_fetching(
    tmp_path: Path, cuda_jar: Path, kind: str
) -> None:
    if kind == "corrupt":
        cuda_jar.write_bytes(b"not a jar")
    elif kind == "incomplete":
        sidecar(cuda_jar, complete=False)
    with pytest.raises(UsageError, match="nothing is installed or downloaded"):
        cuda_pairhmm_java_options(cuda_jar, "4.6.2.0")
    assert sorted(p.name for p in tmp_path.iterdir()) == (
        [] if kind == "missing" else ["cuda.jar"]
    )


def test_1131_incompatible_gatk_is_rejected_before_native_execution(
    cuda_jar: Path,
) -> None:
    with pytest.raises(UsageError, match="requires GATK 4.6.2.0"):
        cuda_pairhmm_java_options(sidecar(cuda_jar), "4.7.0.0")


@pytest.mark.usefixtures("linux_x86")
def test_1131_launcher_cannot_silently_drop_space_in_native_path(
    tmp_path: Path,
) -> None:
    with pytest.raises(UsageError, match="without whitespace"):
        cuda_pairhmm_java_options(sidecar(tmp_path / "cuda pairhmm.jar"), "4.6.2.0")


@pytest.mark.parametrize("gpu,scatter", [(True, False), (False, True)])
def test_1131_native_cuda_cannot_silently_select_parabricks_or_scattering(
    gpu: bool, scatter: bool
) -> None:
    from wgsextract_cli.api._specs.call_variants import VcfGatkParams

    with pytest.raises(UsageError, match="cannot be combined"):
        VcfGatkParams(
            input=Path("reads.bam"),
            pair_hmm_cuda=Path("cuda.jar"),
            gpu=gpu,
            scatter=scatter,
        )


def test_1131_native_cuda_and_neon_cannot_be_selected_together() -> None:
    from wgsextract_cli.api._specs.call_variants import VcfGatkParams

    with pytest.raises(UsageError, match="cannot be combined with --pair-hmm-neon"):
        VcfGatkParams(
            input=Path("reads.bam"),
            pair_hmm_cuda=Path("cuda.jar"),
            pair_hmm_neon=Path("neon.jar"),
        )


@pytest.mark.usefixtures("_fast_gatk_cuda_runtime")
def test_1131_flow_aware_ultima_rejects_cuda_without_running_caller(
    tmp_path: Path,
    cuda_jar: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_runnable("samtools")
    bindir = tmp_path / "bin"
    started = tmp_path / "caller-started"
    if os.name == "nt":
        python_tool(
            bindir,
            "gatk",
            "import sys\n"
            "from pathlib import Path\n"
            "if '--version' in sys.argv:\n"
            "    print('The Genome Analysis Toolkit v4.6.2.0')\n"
            "else:\n"
            f"    Path({str(started)!r}).touch()\n"
            "    sys.exit(1)\n",
        )
    else:
        bindir.mkdir(parents=True, exist_ok=True)
        fake_gatk = bindir / "gatk"
        fake_gatk.write_bytes(
            (
                "#!/bin/sh\n"
                'for arg in "$@"; do\n'
                '  if [ "$arg" = "--version" ]; then\n'
                "    printf 'The Genome Analysis Toolkit v4.6.2.0\\n'\n"
                "    exit 0\n"
                "  fi\n"
                "done\n"
                f": > {shlex.quote(str(started))}\n"
                "exit 1\n"
            ).encode()
        )
        fake_gatk.chmod(0o755)
    expose_tool_fakes(monkeypatch, bindir, "gatk")
    clear_tool_caches()
    ref = _write_fasta_and_fai(tmp_path / "ref.fa", {"chr1": "A" * 200})
    bam = tmp_path / "ultima.bam"
    _write_bam_and_bai(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:200",
            "@RG\tID:rg\tSM:S\tPL:ULTIMA\tFO:TGCA",
            f"read\t0\tchr1\t1\t60\t100M\t*\t0\t0\t{'A' * 100}"
            f"\t{'I' * 100}\tRG:Z:rg\ttp:B:c{',0' * 100}\tt0:Z:{'I' * 100}",
        ],
        bam,
    )
    from tests.fakes.in_process_cli import run_cli_in_process

    out = tmp_path / "out"
    code, _stdout, stderr = run_cli_in_process(
        [
            "call",
            "small",
            "--caller",
            "gatk",
            "--input",
            str(bam),
            "--ref",
            str(ref),
            "--outdir",
            str(out),
            "--pair-hmm-cuda",
            str(sidecar(cuda_jar)),
            "--json",
        ]
    )
    assert code != 0
    assert "flow likelihood model" in stderr
    assert not started.exists()
    assert not (out / "ultima_snp.indel.gatk.vcf.gz").exists()
