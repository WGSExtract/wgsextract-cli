"""Focused native aligners linux regressions."""

import ast
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from argparse import Namespace
from collections.abc import Iterator, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

import psutil
import pytest

from tests.fakes.fast_collate import install_fast_samtools_collate
from tests.fakes.in_process_callers import (
    _build_process,
    _try_cached_samtools_header,
)
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from tests.prepared_data import copy_prepared
from tests.test_alignment_commands import _samtools
from tests.test_native_aligners import (
    _CRASHING_BWA_MEM3,
    _GENOME_SIZED,
    GIB,
    _align,
    _bloat_0123,
    _capabilities,
    _cuda_capabilities,
    _env_bwa_mem3,
    _install_build,
    _install_bwa_mem3,
    _install_wgse_bwa_mem2,
    _linux_wgse_bwa_mem3_capabilities,
    _mapper,
    _mem3_needed,
    _mem3_reads,
    _mem3_realign_source,
    _native,
    _run_realign,
    _sort_memory,
)
from tests.test_native_aligners import (
    apple_silicon as apple_silicon,
)
from tests.test_native_aligners import (
    bwa_bin as bwa_bin,
)
from tests.test_native_aligners import (
    glibc_2_44 as glibc_2_44,
)
from tests.test_native_aligners import (
    linux as linux,
)
from tests.test_native_aligners import (
    linux_x86_64 as linux_x86_64,
)
from tests.test_native_aligners import (
    mem3_bin as mem3_bin,
)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.commands.alignment import preparation
from wgsextract_cli.commands.alignment.common import AlignJob
from wgsextract_cli.commands.alignment.short_reads import native_short_read_aligner
from wgsextract_cli.core import native_aligners, process_registry
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.results import CommandResult, collecting
from wgsextract_cli.core.utils import WGSExtractError

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_REAL_SUBPROCESS_POPEN = subprocess.Popen
_PIXI_STATE_RE = re.compile(r"^sys\.argv\.insert\(1,\s*(.+)\)$", re.MULTILINE)
_CAPS_RE = re.compile(r"sys\.stdout\.write\((.+)\)")
_STATUS_RE = re.compile(r"sys\.exit\((\d+)\)")
_EXECV_RE = re.compile(r'os\.execv\((.+),\s*\[" "\.join\(\[(.+),\s*\*backend\]\)')
_MEM3_REAL_RE = re.compile(r"^real = (.+)\[\"bwa-mem2\"", re.MULTILINE)
_MEM3_NAME_RE = re.compile(
    r'^command_line = " "\.join\(\[(.+), \*backend, mem, mode\]\)', re.MULTILINE
)


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically publish a metadata file via same-directory temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


class _RewritePgProcess:
    """Run real aligner child process and rewrite its ``@PG CL:`` line in a thread."""

    def __init__(
        self,
        args: list[str],
        real_cmd: list[str],
        old_cl: bytes,
        new_cl: bytes,
        stdout_target: Any,
        stderr_target: Any,
    ) -> None:
        self.args = args
        self.stdin: Any = None
        self.stdout: Any = None
        self.stderr: Any = None
        self.returncode: int | None = None
        self._proc = _REAL_SUBPROCESS_POPEN(
            real_cmd, stdout=subprocess.PIPE, stderr=stderr_target
        )
        self.pid = self._proc.pid
        write_fd: int | None = None
        if stdout_target == subprocess.PIPE:
            read_fd, write_fd = os.pipe()
            self.stdout = os.fdopen(read_fd, "rb")
        elif isinstance(stdout_target, int) and stdout_target >= 0:
            write_fd = os.dup(stdout_target)

        def _pump() -> None:
            assert self._proc.stdout is not None
            try:
                for line in self._proc.stdout:
                    if line.startswith(b"@PG"):
                        line = line.replace(old_cl, new_cl, 1)
                    if write_fd is not None:
                        view = memoryview(line)
                        offset = 0
                        while offset < len(view):
                            offset += os.write(write_fd, view[offset:])
                    elif hasattr(stdout_target, "write"):
                        stdout_target.write(line)
            except OSError:
                pass
            finally:
                with suppress(OSError):
                    self._proc.stdout.close()
                if write_fd is not None:
                    with suppress(OSError):
                        os.close(write_fd)
                self.returncode = self._proc.wait()

        self._thread = threading.Thread(target=_pump, daemon=True)
        self._thread.start()

    def poll(self) -> int | None:
        return self.returncode

    def _internal_poll(self, *_args: Any, **_kwargs: Any) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            assert timeout is not None
            raise subprocess.TimeoutExpired(self.args, timeout)
        if self.returncode is None:
            self.returncode = self._proc.wait(timeout=timeout)
        return self.returncode

    def communicate(
        self, input: Any = None, timeout: float | None = None
    ) -> tuple[Any, Any]:
        del input
        self.wait(timeout=timeout)
        return None, None

    def terminate(self) -> None:
        self._proc.terminate()

    def kill(self) -> None:
        self._proc.kill()

    def join_cleanup(self) -> None:
        if self._proc.poll() is None:
            with suppress(OSError):
                self._proc.kill()
        self._thread.join(timeout=5)


def _resolve_cmd_path(exe: str, env: Mapping[str, str] | None) -> Path | None:
    path_env = env.get("PATH") if env is not None else None
    found = shutil.which(exe, path=path_env) if Path(exe).name == exe else exe
    if not found:
        return None
    p = Path(found)
    return p if p.is_file() else None


def _read_small_python_script(path: Path) -> str | None:
    try:
        if path.stat().st_size > 16_384:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw.startswith(b"#!"):
        return None
    first_line = raw.splitlines()[0]
    if b"python" not in first_line.lower():
        return None
    return raw.decode("utf-8", errors="replace")


def _unwrap_fake_pixi_run(script: str, args: list[str], cwd: Path) -> list[str] | None:
    if len(args) < 2 or args[0] != "run":
        return None
    match = _PIXI_STATE_RE.search(script)
    if not match:
        return None
    state_path = Path(ast.literal_eval(match.group(1)))
    if not state_path.is_file():
        return None
    state = json.loads(state_path.read_text(encoding="utf-8"))
    rest = args[1:]
    manifest: str | Path | None = None
    env_name = "default"
    argv: list[str] = []
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--manifest-path":
            manifest, i = rest[i + 1], i + 2
        elif arg.startswith("--manifest-path="):
            manifest, i = arg.split("=", 1)[1], i + 1
        elif arg in ("-e", "--environment"):
            env_name, i = rest[i + 1], i + 2
        elif arg.startswith("--"):
            i += 1
        else:
            argv = rest[i:]
            break
    if not argv or env_name not in state["envs"]:
        return None
    if state.get("run_stdout") is not None:
        return None
    if state["manifest"] is not None:
        resolved_manifest = manifest or next(
            (
                p / "pixi.toml"
                for p in (cwd, *cwd.parents)
                if (p / "pixi.toml").is_file()
            ),
            None,
        )
        if resolved_manifest is None or os.path.normcase(
            os.path.abspath(cwd / resolved_manifest)
        ) != os.path.normcase(os.path.abspath(cwd / state["manifest"])):
            return None
    prefix = Path(state["envs"][env_name]["prefix"])
    if not (prefix / "conda-meta" / "pixi").is_file():
        return None
    tool = prefix / "bin" / argv[0]
    if not tool.is_file():
        return None
    return [str(tool), *argv[1:]]


def _install_fast_native_aligner_fakes(
    monkeypatch: pytest.MonkeyPatch, active_rewrites: list[_RewritePgProcess]
) -> None:
    current_spawn = process_registry.ProcessRegistry.spawn

    def spawn(
        self: process_registry.ProcessRegistry,
        key: str,
        command: Sequence[str],
        **kwargs: Any,
    ) -> subprocess.Popen[Any]:
        cmd = [str(part) for part in command]
        if not cmd:
            return current_spawn(self, key, command, **kwargs)
        cached_header = _try_cached_samtools_header(cmd, kwargs)
        if cached_header is not None:
            return cast(subprocess.Popen[Any], cached_header)
        env = cast(Mapping[str, str] | None, kwargs.get("env"))
        cwd = Path(kwargs["cwd"]) if kwargs.get("cwd") else Path.cwd()
        resolved = _resolve_cmd_path(cmd[0], env)
        if resolved is not None:
            script = _read_small_python_script(resolved)
            if script is not None and "pixi-state.json" in script:
                unwrapped = _unwrap_fake_pixi_run(script, cmd[1:], cwd)
                if unwrapped is not None:
                    cmd = unwrapped
                    resolved = Path(cmd[0])
                    script = _read_small_python_script(resolved)
            if script is not None:
                is_probe = kwargs.get("stdout") == subprocess.PIPE
                if (
                    is_probe
                    and "signal.SIGSEGV" in script
                    and "os.kill(os.getpid()" in script
                ):
                    return cast(
                        subprocess.Popen[Any],
                        _build_process(cmd, -signal.SIGSEGV, "", "", kwargs),
                    )
                if is_probe and script.strip().endswith("print('0.15.0')"):
                    return cast(
                        subprocess.Popen[Any],
                        _build_process(cmd, 0, "0.15.0\n", "", kwargs),
                    )
                if (
                    'if args[:1] == ["capabilities"]:' in script
                    and "os.execv(" in script
                ):
                    caps_m = _CAPS_RE.search(script)
                    status_m = _STATUS_RE.search(script)
                    execv_m = _EXECV_RE.search(script)
                    if caps_m and status_m and execv_m:
                        args = cmd[1:]
                        if args[:1] == ["capabilities"] and is_probe:
                            return cast(
                                subprocess.Popen[Any],
                                _build_process(
                                    cmd,
                                    int(status_m.group(1)),
                                    ast.literal_eval(caps_m.group(1)),
                                    "",
                                    kwargs,
                                ),
                            )
                        if args[:1] != ["capabilities"]:
                            real_exe = ast.literal_eval(execv_m.group(1))
                            name = ast.literal_eval(execv_m.group(2))
                            backend = args[:2] if args[:1] == ["--backend"] else []
                            rest = args[len(backend) :]
                            argv0 = " ".join([name, *backend])
                            return current_spawn(
                                self,
                                key,
                                [argv0, *rest],
                                **{**kwargs, "executable": real_exe},
                            )
                if (
                    'if args[:1] == ["version"]:' in script
                    and "--compat=bwa-mem2" in script
                ):
                    caps_m = _CAPS_RE.search(script)
                    real_m = _MEM3_REAL_RE.search(script)
                    name_m = _MEM3_NAME_RE.search(script)
                    if caps_m and real_m and name_m:
                        args = cmd[1:]
                        if args[:1] == ["capabilities"] and is_probe:
                            return cast(
                                subprocess.Popen[Any],
                                _build_process(
                                    cmd,
                                    0,
                                    ast.literal_eval(caps_m.group(1)),
                                    "",
                                    kwargs,
                                ),
                            )
                        if args[:1] == ["version"] and is_probe:
                            return cast(
                                subprocess.Popen[Any],
                                _build_process(cmd, 0, "0.16.0\n", "", kwargs),
                            )
                        if args[:1] not in (
                            ["capabilities"],
                            ["version"],
                        ) and kwargs.get("stdout") not in (None, subprocess.DEVNULL):
                            real_map = ast.literal_eval(real_m.group(1))
                            name = ast.literal_eval(name_m.group(1))
                            backend = args[:2] if args[:1] == ["--backend"] else []
                            mem, mode, *rest = args[len(backend) :]
                            real_exe = real_map[
                                "bwa-mem2" if mode == "--compat=bwa-mem2" else "bwa"
                            ]
                            command_line = " ".join([name, *backend, mem, mode])
                            proc = _RewritePgProcess(
                                cmd,
                                [real_exe, mem, *rest],
                                b"CL:" + real_exe.encode(),
                                b"CL:" + command_line.encode(),
                                kwargs["stdout"],
                                kwargs.get("stderr"),
                            )
                            active_rewrites.append(proc)
                            return cast(subprocess.Popen[Any], proc)
        return current_spawn(self, key, cmd, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", spawn)


@pytest.fixture(autouse=True)
def _fast_collate(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    active_rewrites: list[_RewritePgProcess] = []
    install_fast_samtools_collate(monkeypatch)
    _install_fast_native_aligner_fakes(monkeypatch, active_rewrites)
    try:
        yield
    finally:
        for proc in active_rewrites:
            proc.join_cleanup()


@pytest.fixture(scope="module")
def _realign_source_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path]:
    base = tmp_path_factory.getbasetemp()
    shared = base.parent if os.environ.get("PYTEST_XDIST_WORKER") else base
    root = shared / "_native_aligners_linux_shared" / "realign-source"
    meta = root / "paths.json"
    if not meta.is_file():
        root.parent.mkdir(parents=True, exist_ok=True)
        with exclusive_lock(root.parent / ".realign-source.lock", timeout=180):
            if not meta.is_file():
                if root.exists():
                    shutil.rmtree(root)
                root.mkdir(parents=True, exist_ok=True)
                source, ref = _mem3_realign_source(root)
                _atomic_write_text(meta, json.dumps({"source": source, "ref": ref}))
    data = json.loads(meta.read_text(encoding="utf-8"))
    return Path(data["source"]), Path(data["ref"])


def _copy_realign_source(
    template: tuple[Path, Path], tmp_path: Path
) -> tuple[str, str]:
    src_bam, src_ref = template
    dst_ref = tmp_path / src_ref.name
    for p in src_ref.parent.iterdir():
        if p.name.startswith(src_ref.name):
            copy_prepared(p, tmp_path / p.name)
    dst_bam = tmp_path / src_bam.name
    copy_prepared(src_bam, dst_bam)
    bai = Path(f"{src_bam}.bai")
    if bai.is_file():
        copy_prepared(bai, Path(f"{dst_bam}.bai"))
    return str(dst_bam), str(dst_ref)


@pytest.fixture(scope="module")
def _upstream_baselines(tmp_path_factory):
    """Build each upstream ``--native-aligners off`` baseline once per session."""
    base = tmp_path_factory.getbasetemp()
    shared = base.parent if os.environ.get("PYTEST_XDIST_WORKER") else base
    root = shared / "_native_aligners_linux_shared" / "baselines"
    cache: dict[tuple[str, int], Namespace] = {}

    def get(aligner: str, comment: int = 0) -> Namespace:
        key = (aligner, comment)
        if key in cache:
            return cache[key]
        slug = f"{aligner}-c{comment}"
        slot = root / slug
        meta = slot / "baseline.json"
        if not meta.is_file():
            root.mkdir(parents=True, exist_ok=True)
            with exclusive_lock(root / f".{slug}.lock", timeout=180):
                if not meta.is_file():
                    if slot.exists():
                        shutil.rmtree(slot)
                    reads = _mem3_reads(slot, comment=comment)
                    memory = psutil.virtual_memory()._replace(
                        total=64 * GIB, available=64 * GIB
                    )
                    with pytest.MonkeyPatch.context() as mp:
                        mp.setattr(psutil, "virtual_memory", lambda: memory)
                        bam, result = _align(
                            reads,
                            slot / "off",
                            "--aligner",
                            aligner,
                            "--native-aligners",
                            "off",
                        )
                    _atomic_write_text(
                        meta,
                        json.dumps(
                            {
                                "bam": bam,
                                "metrics": result.metrics,
                                "records": _samtools("view", bam),
                                "mapper": _mapper(bam, aligner),
                            }
                        ),
                    )
        data = json.loads(meta.read_text(encoding="utf-8"))
        entry = Namespace(
            bam=data["bam"],
            result=Namespace(metrics=data["metrics"]),
            records=data["records"],
            mapper=data["mapper"],
        )
        cache[key] = entry
        return entry

    return get


@pytest.mark.usefixtures("linux")
@pytest.mark.parametrize(
    ("aligner", "mapper"),
    [
        ("bwa", "bwa-mem3 mem --compat=bwa-mem "),
        # #3067: Bioconda's build lacks bwa-mem2's reference-start fix.
        ("bwa-mem2", "bwa-mem2 mem "),
    ],
)
def test_linux_bwa_mem3_from_its_environment_stands_in_for_bwa_only(
    tmp_path, mem3_bin, fake_pixi, _upstream_baselines, aligner, mapper
):
    reads = _mem3_reads(tmp_path)
    _env_bwa_mem3(fake_pixi, mem3_bin)

    bam, result = _align(reads, tmp_path / "auto", "--aligner", aligner)
    upstream = _upstream_baselines(aligner)

    # contract: --compat=<target> is what makes bwa-mem3 write the target's records.
    assert _mapper(bam, aligner).startswith(mapper)
    assert upstream.mapper.startswith(f"{aligner} mem ")
    assert _samtools("view", bam) == upstream.records
    assert result.metrics["aligner"] == aligner
    assert not result.warnings
    if aligner == "bwa-mem2":
        assert _native(result) == {}
        return
    assert result.metrics["bwa_mem3_mode"] == "compat=bwa-mem"
    assert _native(result) == {
        "native_aligner": "bwa-mem3",
        "native_aligner_version": "0.16.0",
        "native_aligner_backend": "cpu",
    }
    assert result.provenance.tools["bwa-mem3"] == "0.16.0"
    assert "bwa_mem3_mode" not in upstream.result.metrics


@pytest.mark.usefixtures("linux")
@pytest.mark.parametrize("cuda", [True, False])
@pytest.mark.parametrize("options", [("--aligner", "bwa"), ()])
def test_3058_linux_auto_and_explicit_bwa_prefer_mem3(
    tmp_path, mem3_bin, fake_pixi, _upstream_baselines, cuda, options
):
    # Auto and explicit BWA both prefer a fitting MEM3.
    reads = _mem3_reads(tmp_path)
    # Without bwa-mem2's .0123 file auto keeps bwa's records.
    Path(reads.ref + ".0123").unlink(missing_ok=True)
    _install_build(mem3_bin, "bwa", _cuda_capabilities("bwa", cuda_available=cuda))
    _env_bwa_mem3(fake_pixi, mem3_bin)

    bam, result = _align(reads, tmp_path / "auto", *options)
    upstream = _upstream_baselines("bwa")

    assert _mapper(bam).startswith("bwa-mem3 mem --compat=bwa-mem ")
    assert result.metrics["native_aligner"] == "bwa-mem3"
    assert result.metrics["native_aligner_backend"] == "cpu"
    assert _samtools("view", bam) == upstream.records
    assert result.metrics["aligner"] == "bwa"
    assert not result.warnings


@pytest.mark.usefixtures("linux")
@pytest.mark.parametrize("native", ["usable", "absent", "unusable", "off"])
@pytest.mark.parametrize("mem3", [False, True])
def test_3058_linux_auto_mem3_and_bwa_availability(
    tmp_path, mem3_bin, fake_pixi, _upstream_baselines, native, mem3
):
    reads = _mem3_reads(tmp_path)
    Path(reads.ref + ".0123").unlink(missing_ok=True)
    if native != "absent":
        _install_build(
            mem3_bin,
            "bwa",
            _cuda_capabilities("bwa"),
            status=1 if native == "unusable" else 0,
        )
    if mem3:
        _env_bwa_mem3(fake_pixi, mem3_bin)
    options = ("--native-aligners", "off") if native == "off" else ()

    bam, result = _align(reads, tmp_path / "out", *options)

    expected = (
        "bwa-mem3"
        if mem3 and native != "off"
        else ("wgse-bwa" if native == "usable" else "bwa")
    )
    assert _mapper(bam).startswith(
        {
            "bwa-mem3": "bwa-mem3 mem --compat=bwa-mem ",
            "wgse-bwa": "wgse-bwa --backend auto mem ",
            "bwa": "bwa mem ",
        }[expected]
    )
    assert result.metrics.get("native_aligner", "bwa") == expected
    assert _samtools("view", bam) == _upstream_baselines("bwa").records
    if native == "unusable" and not mem3:
        (warning,) = result.warnings
        assert warning.code == "native_aligner_unusable"
        assert warning.details["binary"] == "wgse-bwa"
        assert warning.details["aligner"] == expected
        assert f"Aligning with {expected} instead" in warning.message
    else:
        assert not result.warnings


@pytest.mark.usefixtures("linux")
@pytest.mark.parametrize("aligner", ["bwa-mem2", "bwa-mem3"])
def test_3058_linux_explicit_mem2_or_mem3_ignores_wgse_bwa(
    tmp_path, mem3_bin, fake_pixi, _upstream_baselines, aligner
):
    reads = _mem3_reads(tmp_path)
    _install_build(mem3_bin, "bwa", _cuda_capabilities("bwa"))
    _env_bwa_mem3(fake_pixi, mem3_bin)

    bam, result = _align(reads, tmp_path / "out", "--aligner", aligner)

    assert result.metrics["aligner"] == aligner
    assert _mapper(bam, "bwa-mem2" if aligner == "bwa-mem2" else "bwa").startswith(
        "bwa-mem2 mem " if aligner == "bwa-mem2" else "bwa-mem3 mem --compat=bwa-mem "
    )
    assert (
        _samtools("view", bam)
        == _upstream_baselines("bwa-mem2" if aligner == "bwa-mem2" else "bwa").records
    )
    assert not result.warnings


@pytest.mark.usefixtures("apple_silicon")
def test_3058_mac_auto_keeps_mem3_ahead_of_wgse_bwa(
    tmp_path, mem3_bin, _upstream_baselines
):
    reads = _mem3_reads(tmp_path)
    Path(reads.ref + ".0123").unlink(missing_ok=True)
    _install_build(mem3_bin, "bwa")
    _install_bwa_mem3(mem3_bin)

    bam, result = _align(reads, tmp_path / "out")

    assert _mapper(bam).startswith("wgse-bwa-mem3 --backend auto mem --compat=bwa-mem ")
    assert result.metrics["aligner"] == "bwa"
    assert result.metrics["native_aligner"] == "wgse-bwa-mem3"
    assert _samtools("view", bam) == _upstream_baselines("bwa").records
    assert not result.warnings


@pytest.mark.usefixtures("linux_x86_64")
@pytest.mark.parametrize("why", ["crashes", "does not fit"])
def test_736_wgse_bwa_on_cuda_aligns_when_bwa_mem3_cannot(
    tmp_path, mem3_bin, fake_pixi, ram, _upstream_baselines, why
):
    # #736 keeps wgse-bwa --cuda next, for a bwa-mem3 that crashes (#727) or
    # whose pipeline doesn't fit the RAM available.
    reads = _mem3_reads(tmp_path, **_GENOME_SIZED)
    _install_build(mem3_bin, "bwa", _cuda_capabilities("bwa"))
    _env_bwa_mem3(fake_pixi, mem3_bin, _CRASHING_BWA_MEM3 if why == "crashes" else None)
    if why == "does not fit":
        bwa = _mem3_needed(reads, "bwa")
        stand_in = _mem3_needed(reads, "bwa-mem3")
        assert stand_in > bwa  # so halfway leaves room for bwa only
        ram(64 * GIB, available=(bwa + stand_in) // 2)

    bam, result = _align(reads, tmp_path / "out", "--aligner", "bwa")
    upstream = _upstream_baselines("bwa", _GENOME_SIZED["comment"])

    assert _mapper(bam).startswith("wgse-bwa --backend auto mem ")
    assert _samtools("view", bam) == upstream.records
    assert result.metrics["native_aligner"] == "wgse-bwa"
    assert result.metrics["native_aligner_backend"] == "cuda"
    if why == "crashes":
        (warning,) = result.warnings
        assert warning.code == "native_aligner_unusable"


@pytest.mark.usefixtures("linux")
@pytest.mark.parametrize(
    ("source", "problem"),
    [
        # Bioconda's x86-64 build crashed at startup on glibc 2.44 (#672).
        (_CRASHING_BWA_MEM3, "crashed (SIGSEGV)"),
        ("print('0.15.0')\n", "its version '0.15.0' isn't 0.16.0 or later"),
    ],
)
def test_linux_bwa_mem3_that_fails_its_check_warns_and_bwa_aligns(
    tmp_path, mem3_bin, fake_pixi, source, problem
):
    reads = _mem3_reads(tmp_path)
    _env_bwa_mem3(fake_pixi, mem3_bin, source)

    bam, result = _align(reads, tmp_path / "out", "--aligner", "bwa")

    assert _mapper(bam).startswith("bwa mem ")
    (warning,) = result.warnings
    assert warning.code == "native_aligner_unusable"
    assert problem in warning.message
    assert warning.details["aligner"] == "bwa"


@pytest.mark.parametrize(
    ("machine", "aligner", "mapper", "native"),
    [
        (
            "x86_64",
            "bwa-mem2",
            "wgse-bwa-mem3 --backend auto mem --compat=bwa-mem2 ",
            ("wgse-bwa-mem3", "0.4.2", "cuda"),
        ),
        # wgse-bwa-mem3 is built for x86-64 only.
        (
            "aarch64",
            "bwa",
            "bwa-mem3 mem --compat=bwa-mem ",
            ("bwa-mem3", "0.16.0", "cpu"),
        ),
    ],
)
def test_linux_x86_64_wgse_bwa_mem3_stands_in_before_biocondas_on_its_gpu(
    tmp_path,
    mem3_bin,
    fake_pixi,
    monkeypatch,
    ram,
    _upstream_baselines,
    machine,
    aligner,
    mapper,
    native,
):
    # #674: the Linux package, found on PATH as wgse-bwa does, runs its CUDA
    # backend in Bioconda's bwa-mem3's place, with the same records.
    monkeypatch.setattr(
        native_aligners,
        "platform",
        Namespace(system=lambda: "Linux", machine=lambda: machine),
    )
    ram(64 * GIB)
    reads = _mem3_reads(tmp_path)
    _install_bwa_mem3(mem3_bin, capabilities=_linux_wgse_bwa_mem3_capabilities())
    _env_bwa_mem3(fake_pixi, mem3_bin)

    bam, result = _align(reads, tmp_path / "auto", "--aligner", aligner)
    upstream = _upstream_baselines(aligner)

    assert _mapper(bam, aligner).startswith(mapper)
    assert _samtools("view", bam) == upstream.records
    assert _native(result) == dict(
        zip(
            ("native_aligner", "native_aligner_version", "native_aligner_backend"),
            native,
            strict=True,
        )
    )
    assert not result.warnings


@pytest.mark.usefixtures("linux_x86_64")
@pytest.mark.parametrize("options", [("--aligner", "bwa"), ()])
def test_3058_linux_auto_prefers_native_mem3_on_cuda(
    tmp_path, mem3_bin, fake_pixi, _upstream_baselines, options
):
    # With both native packages installed, MEM3 runs when it fits.
    reads = _mem3_reads(tmp_path)
    # Without bwa-mem2's .0123 file auto keeps bwa's records.
    Path(reads.ref + ".0123").unlink(missing_ok=True)
    _install_build(mem3_bin, "bwa", _cuda_capabilities("bwa"))
    _install_bwa_mem3(mem3_bin, capabilities=_linux_wgse_bwa_mem3_capabilities())
    _env_bwa_mem3(fake_pixi, mem3_bin)

    bam, result = _align(reads, tmp_path / "auto", *options)
    upstream = _upstream_baselines("bwa")

    assert _mapper(bam).startswith("wgse-bwa-mem3 --backend auto mem --compat=bwa-mem ")
    assert _samtools("view", bam) == upstream.records
    assert result.metrics["aligner"] == "bwa"
    assert result.metrics["native_aligner"] == "wgse-bwa-mem3"
    assert result.metrics["native_aligner_backend"] == "cuda"
    assert not result.warnings


@pytest.mark.usefixtures("linux_x86_64")
@pytest.mark.parametrize(
    ("bioconda", "mapper", "aligner"),
    [
        (None, "bwa-mem3 mem --compat=bwa-mem ", "bwa-mem3"),
        ("print('0.15.0')\n", "bwa mem ", "bwa"),
        ("print('Preparing cache')\n", "bwa mem ", "bwa"),
    ],
)
def test_linux_unusable_wgse_bwa_mem3_warns_naming_what_aligns_instead(
    tmp_path, mem3_bin, fake_pixi, bioconda, mapper, aligner
):
    # #742 review: with Bioconda's bwa-mem3 unusable too, bwa aligns, and the
    # warning must say so rather than name bwa-mem3.
    reads = _mem3_reads(tmp_path)
    build = _install_bwa_mem3(
        mem3_bin, capabilities=_linux_wgse_bwa_mem3_capabilities(cpu_available=False)
    )
    _env_bwa_mem3(fake_pixi, mem3_bin, bioconda)

    bam, result = _align(reads, tmp_path / "out", "--aligner", "bwa")

    assert _mapper(bam).startswith(mapper)
    warnings = {w.details["binary"]: w for w in result.warnings}
    assert warnings["wgse-bwa-mem3"].code == "native_aligner_unusable"
    assert warnings["wgse-bwa-mem3"].details == {
        "binary": "wgse-bwa-mem3",
        "path": str(build),
        "aligner": aligner,
    }
    if bioconda == "print('Preparing cache')\n":
        assert "no recognizable version" in warnings["bwa-mem3"].message
        assert "Unknown" not in warnings["bwa-mem3"].message


@pytest.mark.usefixtures("linux_x86_64", "glibc_2_44")
def test_727_crashing_bwa_mem3_stand_in_falls_back_and_names_the_cause(
    tmp_path, mem3_bin, fake_pixi
):
    # #727: Bioconda's bwa-mem3 0.16.0 segfaults at startup on glibc 2.44;
    # standing in for bwa it must not take the alignment down with it.
    reads = _mem3_reads(tmp_path)
    _env_bwa_mem3(fake_pixi, mem3_bin, _CRASHING_BWA_MEM3)

    bam, result = _align(reads, tmp_path / "out")

    # Auto's next choice for these reads, bwa-mem2, aligns.
    assert _mapper(bam, "bwa-mem2").startswith("bwa-mem2 mem ")
    assert result.metrics["aligner"] == "bwa-mem2"
    (warning,) = result.warnings
    assert warning.code == "native_aligner_unusable"
    assert warning.details["aligner"] == "bwa-mem2"
    assert "SIGSEGV" in warning.message
    assert "glibc 2.44" in warning.message and "#727" in warning.message


@pytest.mark.usefixtures("linux_x86_64", "glibc_2_44")
@pytest.mark.parametrize(
    ("command", "options"),
    [
        ("align", ("--aligner", "bwa-mem3")),
        ("align", ("--fast",)),
        ("realign", ("--aligner", "bwa-mem3")),
    ],
)
def test_727_explicit_bwa_mem3_that_crashes_stops_with_the_cause(
    tmp_path, mem3_bin, fake_pixi, _realign_source_template, command, options
):
    # #727: --aligner bwa-mem3 ran the crashing build and failed with a bare
    # "exit -11" and errors from samblaster and samtools sort downstream.
    _env_bwa_mem3(fake_pixi, mem3_bin, _CRASHING_BWA_MEM3)
    out = tmp_path / "out"
    if command == "align":
        reads = _mem3_reads(tmp_path)
        run = lambda: _align(reads, out, *options)  # noqa: E731
    else:
        source, ref = _copy_realign_source(_realign_source_template, tmp_path)
        run = lambda: _run_realign(source, ref, out, aligner="bwa-mem3")  # noqa: E731

    with pytest.raises(WGSExtractError) as raised:
        run()

    message = str(raised.value)
    assert f"{' '.join(options)} needs bwa-mem3" in message
    assert "crashed (SIGSEGV)" in message and "glibc 2.44" in message
    if command == "align":
        assert sorted(p.name for p in out.iterdir()) == [
            ".reads_aligned.bam.steps.json.lock.guard"
        ]
    else:
        assert not out.exists()


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("command", ["align", "realign"])
def test_auto_aligns_with_wgse_bwa_mem2_0_5_0_without_upstream_or_0123(
    tmp_path, mem3_bin, _realign_source_template, caplog, command
):
    # #660: auto took bwa-mem2 only with upstream bwa-mem2 on PATH and the
    # .0123 file, neither of which wgse-bwa-mem2 0.5.0 needs. #664 review:
    # realign's preflight still reported the .0123 file missing.
    if command == "align":
        reads = _mem3_reads(tmp_path)
        ref = reads.ref
    else:
        source, ref = _copy_realign_source(_realign_source_template, tmp_path)
    Path(ref + ".0123").unlink()
    (mem3_bin / "bwa-mem2").unlink()
    _install_wgse_bwa_mem2(mem3_bin, "0.5.0")
    outdir = tmp_path / "out"
    caplog.set_level("INFO")

    if command == "align":
        bam, result = _align(reads, outdir)
    else:
        result = _run_realign(source, ref, outdir)
        bam = str(outdir / "x_aligned.bam")

    assert _mapper(bam, "bwa").startswith("wgse-bwa-mem2 mem ")
    assert result.metrics["native_aligner"] == "wgse-bwa-mem2"
    assert not Path(ref + ".0123").exists()
    assert "Missing reference indexes" not in caplog.text


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize(
    ("version", "options", "mapper"),
    [
        ("0.5.0", (), "wgse-bwa-mem2 mem "),
        ("0.4.1", (), "wgse-bwa "),
        ("0.5.0", ("--native-aligners", "off"), "bwa mem "),
    ],
)
def test_auto_budgets_wgse_bwa_mem2_0_5_0_without_its_0123_file(
    tmp_path, mem3_bin, ram, version, options, mapper
):
    # #660: auto counted the .0123 file that wgse-bwa-mem2 0.5.0 doesn't load,
    # and picked bwa when only that build fit. Builds that load it, and
    # upstream bwa-mem2, still count it.
    reads = _mem3_reads(tmp_path)
    _bloat_0123(reads.ref)
    _install_wgse_bwa_mem2(mem3_bin, version)
    _install_build(mem3_bin, "bwa", _capabilities("bwa", metal_available=False))
    without_0123 = _mem3_needed(reads, "wgse-bwa-mem2", memory="256M")
    ram(64 * GIB, available=without_0123 + 2 * GIB)

    bam, _ = _align(reads, tmp_path / "out", *options)

    assert _mapper(bam, "bwa").startswith(mapper)


@pytest.mark.usefixtures("apple_silicon")
def test_auto_keeps_wgse_bwa_when_wgse_bwa_mem2_does_not_fit(tmp_path, mem3_bin, ram):
    # #660: a 16 GB Mac whose available RAM can't hold even wgse-bwa-mem2
    # 0.5.0's pipeline still aligns with wgse-bwa.
    reads = _mem3_reads(tmp_path)
    _install_wgse_bwa_mem2(mem3_bin, "0.5.0")
    _install_build(mem3_bin, "bwa", _capabilities("bwa", metal_available=False))
    ram(16 * GIB, available=_mem3_needed(reads, "wgse-bwa-mem2", memory="256M") // 2)

    bam, result = _align(reads, tmp_path / "out")

    assert _mapper(bam, "bwa").startswith("wgse-bwa ")
    assert result.metrics["native_aligner"] == "wgse-bwa"


@pytest.mark.usefixtures("apple_silicon")
def test_auto_keeps_wgse_bwa_mem2_when_only_it_fits_the_ram_available(
    tmp_path, mem3_bin, ram
):
    # #664 review: auto chose bwa-mem2 because wgse-bwa-mem2 fit the RAM
    # available, then the bigger wgse-bwa-mem3 stood in, checked only against
    # this Mac's RAM less headroom, and started over budget.
    reads = _mem3_reads(tmp_path)
    Path(reads.ref + ".0123").unlink(missing_ok=True)
    _install_bwa_mem3(mem3_bin, mem2="bwa")
    _install_wgse_bwa_mem2(mem3_bin, "0.5.0")
    mem2 = _mem3_needed(reads, "wgse-bwa-mem2", memory="256M")
    stand_in = _mem3_needed(reads, "bwa-mem3", memory="256M", gpu_bytes=GIB // 4)
    ram(64 * GIB, available=(mem2 + stand_in) // 2)

    bam, result = _align(reads, tmp_path / "out")

    assert _mapper(bam, "bwa").startswith("wgse-bwa-mem2 mem ")
    assert "bwa_mem3_mode" not in result.metrics


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("upstream", [True, False])
def test_auto_names_the_aligner_it_uses_for_an_unusable_wgse_bwa_mem2(
    tmp_path, mem3_bin, upstream
):
    # #664 review: auto's look at an unusable wgse-bwa-mem2 warned "Aligning
    # with bwa-mem2 instead" when, without upstream bwa-mem2, bwa aligned.
    reads = _mem3_reads(tmp_path)
    if not upstream:
        (mem3_bin / "bwa-mem2").unlink()
    _install_build(mem3_bin, "bwa-mem2", status=1)

    bam, result = _align(reads, tmp_path / "out")

    if upstream:
        assert _mapper(bam, "bwa-mem2").startswith("bwa-mem2 mem ")
        (warning,) = result.warnings
        assert warning.details["aligner"] == "bwa-mem2"
    else:
        assert _mapper(bam).startswith("bwa mem ")
        assert not result.warnings


@pytest.mark.usefixtures("apple_silicon")
def test_auto_with_only_wgse_bwa_mem3_keeps_bwas_records(tmp_path, mem3_bin):
    # #660 owner rule: wgse-bwa-mem3 alone (no .0123 file, no upstream
    # bwa-mem2) stands in for bwa with bwa's records; auto doesn't switch to
    # bwa-mem2's.
    reads = _mem3_reads(tmp_path)
    Path(reads.ref + ".0123").unlink(missing_ok=True)
    (mem3_bin / "bwa-mem2").unlink()
    _install_bwa_mem3(mem3_bin, mem2="bwa")

    _, result = _align(reads, tmp_path / "out")

    assert result.metrics["aligner"] == "bwa"
    assert result.metrics["bwa_mem3_mode"] == "compat=bwa-mem"


@pytest.mark.usefixtures("linux")
@pytest.mark.parametrize("native", ["usable", "absent", "unusable"])
@pytest.mark.parametrize("margin", [-1, 0, 1])
@pytest.mark.parametrize("memory", ["256M", "1G"])
def test_3058_linux_auto_mem3_memory_boundary(
    tmp_path, mem3_bin, fake_pixi, ram, native, margin, memory
):
    reads = _mem3_reads(tmp_path, **_GENOME_SIZED)
    Path(reads.ref + ".0123").unlink(missing_ok=True)
    _env_bwa_mem3(fake_pixi, mem3_bin)
    if native != "absent":
        _install_build(
            mem3_bin,
            "bwa",
            _cuda_capabilities("bwa", cuda_available=False),
            status=1 if native == "unusable" else 0,
        )
    needed = _mem3_needed(reads, "bwa-mem3", memory=memory)
    ram(64 * GIB, available=needed + margin)

    result = CommandResult(command="reads align")
    with collecting(result):
        command, sorting = native_short_read_aligner(
            AlignJob(threads=2),
            "bwa",
            reads.ref,
            threads="2",
            memory=memory,
            samblaster=False,
            reads=280,
            read_length=100,
        )

    expected = (
        "bwa-mem3" if margin >= 0 else ("wgse-bwa" if native == "usable" else "bwa")
    )
    assert command.binary == expected
    assert sorting == memory
    notes = [w for w in result.warnings if w.code == "bwa_mem3_memory"]
    if margin < 0:
        (note,) = notes
        assert note.details["aligner"] == expected
        assert note.details["required_bytes"] == needed
        assert note.details["available_bytes"] == needed - 1
        assert f"Aligning with {expected}" in note.message
        assert "memory" in note.message
    else:
        assert not notes


@pytest.mark.usefixtures("linux")
@pytest.mark.parametrize("available_gib,expected", [(3.5, "wgse-bwa"), (5, "bwa-mem3")])
def test_3058_realign_reports_only_final_mem3_memory_fallback(
    tmp_path,
    mem3_bin,
    fake_pixi,
    ram,
    _realign_source_template,
    available_gib,
    expected,
):
    source, ref = _copy_realign_source(_realign_source_template, tmp_path)
    Path(ref + ".0123").unlink()
    _install_build(mem3_bin, "bwa", _cuda_capabilities("bwa", cuda_available=False))
    _env_bwa_mem3(fake_pixi, mem3_bin)
    # The initial streaming plan uses 1G per sort thread; the final plan for
    # this small BAM uses less. Only the latter may announce the aligner.
    ram(64 * GIB, available=int(available_gib * GIB))

    result = _run_realign(source, ref, tmp_path / "out", threads=2, memory="1G")

    (bam,) = (tmp_path / "out").glob("*_aligned.bam")
    assert _mapper(str(bam)).startswith(expected + " mem ")
    assert result.metrics["native_aligner"] == expected
    notes = [w for w in result.warnings if w.code == "bwa_mem3_memory"]
    if expected == "wgse-bwa":
        (note,) = notes
        assert note.details["aligner"] == expected
        assert "instead of bwa-mem3" in note.message
    else:
        assert not notes


@pytest.mark.usefixtures("linux")
@pytest.mark.parametrize("retry_gib,expected", [(3.5, "wgse-bwa"), (5, "bwa-mem3")])
def test_3202_realign_reports_only_aligner_used_after_late_streaming_retry(
    tmp_path,
    mem3_bin,
    fake_pixi,
    ram,
    _realign_source_template,
    monkeypatch,
    caplog,
    retry_gib,
    expected,
):
    source, ref = _copy_realign_source(_realign_source_template, tmp_path)
    Path(ref + ".0123").unlink()
    _install_build(mem3_bin, "bwa", _cuda_capabilities("bwa", cuda_available=False))
    _env_bwa_mem3(fake_pixi, mem3_bin)
    ram(64 * GIB, available=int(3.5 * GIB))
    streaming_fits = preparation.streaming_mapping_fits

    def check_after_memory_drop(*args, **kwargs):
        # The estimate allowed streaming with wgse-bwa, but by the final
        # check another process has used that RAM. Model RAM at the retry too.
        ram(64 * GIB, available=256 * 1024**2)
        try:
            return streaming_fits(*args, **kwargs)
        finally:
            ram(64 * GIB, available=int(retry_gib * GIB))

    monkeypatch.setattr(preparation, "streaming_mapping_fits", check_after_memory_drop)
    caplog.set_level("INFO")

    result = _run_realign(source, ref, tmp_path / "out", threads=2, memory="256M")

    (bam,) = (tmp_path / "out").glob("*_aligned.bam")
    assert _mapper(str(bam)).startswith(expected + " mem ")
    assert result.metrics["native_aligner"] == expected
    assert "Available RAM changed before streaming started" in caplog.text
    notes = [
        w.details["aligner"] for w in result.warnings if w.code == "bwa_mem3_memory"
    ]
    assert notes == (["wgse-bwa"] if expected == "wgse-bwa" else [])
    assert caplog.text.count("instead of bwa-mem3: bwa-mem3 needs") == len(notes)


@pytest.mark.usefixtures("linux")
def test_3058_linux_auto_full_mem2_index_keeps_mem2_records(
    tmp_path, mem3_bin, fake_pixi, ram, _upstream_baselines
):
    reads = _mem3_reads(tmp_path)
    assert Path(reads.ref + ".0123").is_file()
    _env_bwa_mem3(fake_pixi, mem3_bin)
    _install_build(mem3_bin, "bwa", _cuda_capabilities("bwa"))
    ram(64 * GIB)

    bam, result = _align(reads, tmp_path / "out")

    # Bioconda's MEM3 cannot safely produce bwa-mem2's records (#3067).
    # Auto must not switch to BWA records merely to use MEM3.
    assert _mapper(bam, "bwa-mem2").startswith("bwa-mem2 mem ")
    assert result.metrics["aligner"] == "bwa-mem2"
    assert "bwa_mem3_mode" not in result.metrics
    assert _samtools("view", bam) == _upstream_baselines("bwa-mem2").records
    assert not result.warnings


@pytest.mark.usefixtures("linux_x86_64")
def test_3058_linux_auto_mem3_uses_cpu_when_cuda_does_not_fit(tmp_path, mem3_bin, ram):
    reads = _mem3_reads(tmp_path, **_GENOME_SIZED)
    Path(reads.ref + ".0123").unlink()
    _install_bwa_mem3(mem3_bin, capabilities=_linux_wgse_bwa_mem3_capabilities())
    _install_build(mem3_bin, "bwa", _cuda_capabilities("bwa"))
    cpu = _mem3_needed(reads, "bwa-mem3")
    cuda = _mem3_needed(reads, "bwa-mem3", gpu_bytes=GIB // 2)
    ram(64 * GIB, available=(cpu + cuda) // 2)

    bam, result = _align(reads, tmp_path / "out")

    assert _mapper(bam).startswith("wgse-bwa-mem3 mem --compat=bwa-mem ")
    assert result.metrics["native_aligner"] == "wgse-bwa-mem3"
    assert result.metrics["native_aligner_backend"] == "cpu"
    assert not result.warnings


@pytest.mark.usefixtures("linux_x86_64")
def test_3058_linux_auto_mem2_memory_fallback_names_mem2(tmp_path, mem3_bin, ram):
    reads = _mem3_reads(tmp_path)
    _install_bwa_mem3(mem3_bin, capabilities=_linux_wgse_bwa_mem3_capabilities())
    bwa_mem2 = _mem3_needed(reads, "bwa-mem2", memory="256M")
    mem3 = _mem3_needed(reads, "bwa-mem3", memory="256M")
    assert bwa_mem2 < mem3
    ram(64 * GIB, available=(bwa_mem2 + mem3) // 2)

    bam, result = _align(reads, tmp_path / "out")

    assert _mapper(bam, "bwa-mem2").startswith("bwa-mem2 mem ")
    assert result.metrics["aligner"] == "bwa-mem2"
    (note,) = [w for w in result.warnings if w.code == "bwa_mem3_memory"]
    assert note.details["aligner"] == "bwa-mem2"
    assert "Aligning with bwa-mem2" in note.message


@pytest.mark.usefixtures("linux")
@pytest.mark.parametrize("memory,expected", [("256M", "bwa-mem3"), ("1G", "wgse-bwa")])
def test_3058_linux_auto_mem3_honors_config_memory_limit(
    tmp_path, mem3_bin, fake_pixi, ram, monkeypatch, memory, expected
):
    reads = _mem3_reads(tmp_path, **_GENOME_SIZED)
    Path(reads.ref + ".0123").unlink()
    _env_bwa_mem3(fake_pixi, mem3_bin)
    _install_build(mem3_bin, "bwa", _cuda_capabilities("bwa", cuda_available=False))
    low = _mem3_needed(reads, "bwa-mem3", memory="256M")
    high = _mem3_needed(reads, "bwa-mem3", memory="1G")
    ram(64 * GIB, available=(low + high) // 2)
    monkeypatch.setitem(settings, "memory_limit", memory)

    bam, result = _align(reads, tmp_path / "out", memory=None)

    assert _mapper(bam).startswith(expected + " mem ")
    assert result.metrics["native_aligner"] == expected
    assert _sort_memory(bam) == memory
    notes = [w for w in result.warnings if w.code == "bwa_mem3_memory"]
    assert len(notes) == (1 if expected == "wgse-bwa" else 0)
