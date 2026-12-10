"""Shared test helpers for the VEP, PGS, lookup, typing, MT, and yBrowse suites."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import zlib
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import bgzip_index as _subprocess_bgzip_index
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.config import snapshot_config
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.execution_context import bound
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.pixi_tools import pixi_env_prefix

try:
    import pysam as _pysam
except ImportError:
    _pysam = None

_REPO_ROOT = Path(__file__).resolve().parents[1]
_REAL_SPAWN = process_registry.ProcessRegistry.spawn

BGZF_EOF = (
    b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"
    b"\x1b\x00\x03\x00\x00\x00\x00\x00\x00\x00\x00\x00"
)


def bgzf_block(data: bytes) -> bytes:
    """Encode a single RFC 1952 BGZF block (<= 65,280 bytes) in pure Python."""
    compressor = zlib.compressobj(6, zlib.DEFLATED, -zlib.MAX_WBITS)
    compressed = compressor.compress(data) + compressor.flush()
    bsize = 18 + len(compressed) + 8 - 1
    header = (
        b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"
        + struct.pack("<H", bsize)
    )
    trailer = struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, len(data) & 0xFFFFFFFF)
    return header + compressed + trailer


def bgzip_index_fast(plain: Path, dest: Path | None = None) -> str:
    """Bgzip and tabix-index a VCF in-process when pysam is available,
    removing the plain input file to match ``htslib_helpers.bgzip_index``."""
    if _pysam is None:
        return _subprocess_bgzip_index(plain, dest)
    target = dest or Path(f"{plain}.gz")
    _pysam.tabix_compress(str(plain), str(target), force=True)
    if plain.resolve() != target.resolve():
        plain.unlink(missing_ok=True)
    _pysam.tabix_index(str(target), preset="vcf", force=True)
    return str(target)


@cache
def vep_rs_bin_dir() -> str | None:
    """Return the installed vep-rs Pixi env's bin dir so tests invoke the real
    standalone binaries directly instead of paying `pixi run` startup per call."""
    if shutil.which("vep-rs") and shutil.which("vep-cache-builder"):
        return None
    prefix = pixi_env_prefix("vep-rs")
    if prefix is None or not (prefix / "conda-meta" / "pixi").is_file():
        return None
    for folder in ("bin", "Library/bin", "Scripts"):
        candidate = prefix / folder
        if (
            candidate.is_dir()
            and shutil.which("vep-rs", path=str(candidate))
            and shutil.which("vep-cache-builder", path=str(candidate))
        ):
            return str(candidate)
    return None


def put_vep_rs_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Expose the real vep-rs and vep-cache-builder binaries directly on PATH."""
    bin_dir = vep_rs_bin_dir()
    if bin_dir:
        monkeypatch.setenv("PATH", bin_dir, prepend=os.pathsep)
        clear_tool_caches()


def run_cli_in_process(args: Sequence[str]) -> tuple[int, str, str]:
    """Run ``wgsextract_cli.main.main`` in-process without fd-level hiding."""
    from wgsextract_cli.main import main

    stdout, stderr = io.StringIO(), io.StringIO()
    code = 0
    with (
        bound(config=snapshot_config()),
        redirect_stdout(stdout),
        redirect_stderr(stderr),
    ):
        try:
            main(list(args))
        except SystemExit as exc:
            raw_code = exc.code
            if raw_code is None:
                code = 0
            elif isinstance(raw_code, int):
                code = raw_code
            else:
                stderr.write(f"{raw_code}\n")
                code = 1
    return code, stdout.getvalue(), stderr.getvalue()


# --- Atomic cross-worker fixture cache ----------------------------------------


@cache
def _file_digest(path_str: str) -> bytes:
    return hashlib.sha256(Path(path_str).read_bytes()).digest()


def _resolve_regular_file(tool: str | Path) -> Path | None:
    raw = str(tool)
    located = shutil.which(raw) if not Path(raw).is_absolute() else raw
    if not located:
        return None
    try:
        resolved = Path(located).resolve()
        return resolved if resolved.is_file() else None
    except OSError:
        return None


def shared_basetemp_cache(
    tmp_path_factory: pytest.TempPathFactory, namespace: str
) -> Path:
    """A run-scoped cache dir shared across xdist workers in the same pytest run."""
    basetemp = tmp_path_factory.getbasetemp()
    root = basetemp.parent if os.environ.get("PYTEST_XDIST_WORKER") else basetemp
    return root / f".wgse-{namespace}-cache"


def _clear_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def _entry_complete(root: Path, names: tuple[str, ...]) -> bool:
    if not (root / "complete").is_file():
        return False
    for name in names:
        target = root / name
        if not target.exists():
            return False
    return True


def atomic_fixture_cache(
    cache_dir: Path,
    key_bytes: bytes,
    *,
    source_files: Sequence[Path],
    tools: Sequence[str | Path],
    names: tuple[str, ...],
    build: Callable[[Path], None],
) -> Path:
    """Build or reuse a fixture directory atomically across xdist workers.

    The cache key hashes ``key_bytes``, every listed helper source file (plus
    this module), ``pixi.lock``, the resolved regular-file digests of all listed
    ``tools``, and ``names``. If any tool is not a single regular file (e.g. a
    wrapper command), caching is bypassed safely into a private directory.
    """
    resolved_tools: list[Path] = []
    for tool in tools:
        resolved = _resolve_regular_file(tool)
        if resolved is None:
            cache_dir.mkdir(parents=True, exist_ok=True)
            private = cache_dir / f"uncached.{os.getpid()}.{id(build)}"
            _clear_path(private)
            private.mkdir(parents=True)
            build(private)
            return private
        resolved_tools.append(resolved)

    hasher = hashlib.sha256()
    hasher.update(key_bytes)
    hasher.update(repr(names).encode())
    all_sources = sorted(
        {
            Path(__file__).resolve(),
            _REPO_ROOT / "pixi.lock",
            *(p.resolve() for p in source_files),
        }
    )
    for src in all_sources:
        hasher.update(str(src.name).encode())
        hasher.update(_file_digest(str(src)))
    for tool_path in sorted(resolved_tools):
        hasher.update(str(tool_path).encode())
        hasher.update(_file_digest(str(tool_path)))
    digest = hasher.hexdigest()

    root = cache_dir / digest
    if _entry_complete(root, names):
        return root

    cache_dir.mkdir(parents=True, exist_ok=True)
    staging = cache_dir / f"{digest}.{os.getpid()}.staging"
    with build_lock(str(root) + ".lock"):
        if not _entry_complete(root, names):
            _clear_path(root)
            _clear_path(staging)
            staging.mkdir(parents=True)
            try:
                build(staging)
                missing = [name for name in names if not (staging / name).exists()]
                if missing:
                    raise FileNotFoundError(
                        f"Atomic fixture builder did not produce: {', '.join(missing)}"
                    )
                (staging / "complete").touch()
                staging.rename(root)
            except BaseException:
                _clear_path(staging)
                raise
    return root


# --- In-process fake VEP dispatcher (exact resolved-path matching only) -------


class _CompletedProcess:
    """Minimal Popen-compatible result for synchronous in-process fake runs."""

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


def _stream_result(
    target: Any, content: str, *, text: bool
) -> tuple[Any, str | bytes | None]:
    if target == subprocess.PIPE:
        data: str | bytes = content if text else content.encode("utf-8")
        stream: Any = io.StringIO(content) if text else io.BytesIO(content.encode())
        return stream, data
    if target is not None and target != subprocess.DEVNULL:
        if hasattr(target, "write"):
            if text or isinstance(target, io.TextIOBase):
                target.write(content)
            else:
                target.write(content.encode("utf-8"))
            target.flush()
    return None, None


def _copy_as_bgzf(inp: str, out: str) -> None:
    """Write a bgzipped VCF copy of ``inp`` into ``out``."""
    if _pysam is not None:
        raw = Path(inp).read_bytes()
        if raw[:2] == b"\x1f\x8b":
            with gzip.open(io.BytesIO(raw), "rb") as reader:
                plain = reader.read()
        else:
            plain = raw
        with _pysam.BGZFile(out, "wb") as writer:
            writer.write(plain)
        return
    bcftools = shutil.which("bcftools") or "bcftools"
    subprocess.run([bcftools, "view", "-Oz", "-o", out, inp], check=True)


@dataclass(frozen=True)
class FakeVepTarget:
    """Exact configuration for one registered fake VEP launcher script."""

    log_path: Path
    exit_code: int
    sleep: int


def _resolve_launcher_from_cmd(
    cmd: Sequence[str], env: Mapping[str, str]
) -> tuple[Path | None, list[str]]:
    """Resolve the executable and script argv from ``cmd`` without basename matching."""
    if not cmd:
        return None, []
    # Windows .cmd wrapper launched via cmd.exe /c <wrapper> ...
    if (
        len(cmd) >= 3
        and Path(cmd[0]).stem.lower() == "cmd"
        and cmd[1].lower() in ("/c", "/d")
    ):
        idx = 2
        while idx < len(cmd) and cmd[idx].startswith("/"):
            idx += 1
        if idx < len(cmd):
            candidate = Path(cmd[idx])
            if candidate.is_file():
                return candidate.resolve(), list(cmd[idx + 1 :])
    exe = cmd[0]
    path_env = env.get("PATH")
    located = exe if Path(exe).is_file() else shutil.which(exe, path=path_env)
    if located is None:
        return None, []
    try:
        resolved = Path(located).resolve()
    except OSError:
        return None, []
    return resolved, list(cmd[1:])


def _run_fake_vep_in_process(
    target: FakeVepTarget, argv: list[str], env: Mapping[str, str]
) -> tuple[int, str, str]:
    """Execute the exact logic of ``test_vep_run._FAKE_VEP`` in-process."""
    if "-i" not in argv:
        return 0, "", ""
    if env.get("VEP_CUSTOM") == "https://example.invalid/network-sentinel":
        return 1, "", "inherited VEP_CUSTOM would load a remote annotation\n"
    home_raw = env.get("HOME") or env.get("USERPROFILE")
    home_dir = Path(home_raw) if home_raw else Path.home()
    home_config = home_dir / ".vep" / "vep.ini"
    if home_config.is_file() and "example.invalid" in home_config.read_text(
        encoding="utf-8"
    ):
        return 1, "", "inherited home INI would load a remote annotation\n"
    if "WGSESpaceProbe" in argv:
        plugins = Path(env.get("VEP_DIR_PLUGINS", str(home_dir / ".vep" / "Plugins")))
        if (
            "results with spaces" in str(plugins)
            or not (plugins / "WGSESpaceProbe.pm").is_file()
        ):
            return 1, "", "could not load default plugin\n"
    if "LocalPlugin" in argv and env.get("VEP_DIR_PLUGINS"):
        return 1, "", "default plugin path overrode explicit VEP directory\n"
    with target.log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(argv) + "\n")
    inp, out = argv[argv.index("-i") + 1], argv[argv.index("-o") + 1]
    if "--compress_output" in argv:
        _copy_as_bgzf(inp, out)
    else:
        Path(out).write_text("#Uploaded_variation\tLocation\n", encoding="utf-8")
    Path(f"{out}_summary.html").write_text("<html/>", encoding="utf-8")
    return target.exit_code, "", ""


class InProcessVepDispatcher:
    """Intercepts only registered exact-path fake VEP launchers at ProcessRegistry.spawn."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._targets: dict[Path, FakeVepTarget] = {}
        dispatcher = self

        def _spawn(
            registry: Any, key: str, command: Any, *args: Any, **kwargs: Any
        ) -> Any:
            if (
                isinstance(command, (list, tuple))
                and command
                and not kwargs.get("shell")
            ):
                cmd_list = [str(part) for part in command]
                env = kwargs.get("env") or os.environ
                resolved, argv = _resolve_launcher_from_cmd(cmd_list, env)
                target = dispatcher._targets.get(resolved) if resolved else None
                # Leave version probes on the real subprocess path so Windows'
                # _read_windows_probe_pipes receives genuine TextIOWrapper pipes.
                if target is not None and target.sleep == 0 and "-i" in argv:
                    code, out_text, err_text = _run_fake_vep_in_process(
                        target, argv, env
                    )
                    text_mode = bool(
                        kwargs.get("text") or kwargs.get("universal_newlines")
                    )
                    stdout_stream, stdout_data = _stream_result(
                        kwargs.get("stdout"), out_text, text=text_mode
                    )
                    stderr_target = kwargs.get("stderr")
                    if stderr_target == subprocess.STDOUT:
                        stderr_stream, stderr_data = None, None
                        if err_text:
                            combined = out_text + err_text
                            stdout_stream, stdout_data = _stream_result(
                                kwargs.get("stdout"), combined, text=text_mode
                            )
                    else:
                        stderr_stream, stderr_data = _stream_result(
                            stderr_target, err_text, text=text_mode
                        )
                    return _CompletedProcess(
                        cmd_list,
                        code,
                        stdout_stream,
                        stderr_stream,
                        stdout_data=stdout_data,
                        stderr_data=stderr_data,
                    )
            return _REAL_SPAWN(registry, key, command, *args, **kwargs)

        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)

    def register(self, launcher: Path, target: FakeVepTarget) -> None:
        self._targets[launcher.resolve()] = target
        sibling_py = launcher.with_suffix(".py")
        if sibling_py.is_file():
            self._targets[sibling_py.resolve()] = target

    def unregister(self, launcher: Path) -> None:
        self._targets.pop(launcher.resolve(), None)
        sibling_py = launcher.with_suffix(".py")
        if sibling_py.is_file():
            self._targets.pop(sibling_py.resolve(), None)
