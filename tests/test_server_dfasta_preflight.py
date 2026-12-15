"""Server preflight readiness tests for diploid consensus FASTA (.dfna) inputs."""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from tests import server_preflight_client
from tests.consent_disclosure import record_consent_access
from tests.consent_worker import read_worker_access
from tests.consent_worker import recorded_worker as _raw_recorded_worker_command
from tests.htslib_helpers import needs_tools, write_fasta
from tests.online_only_helpers import (
    _CLOUD_REPARSE_TAG,
    _cloud_stat_key,
    _patch_cloud_stats,
)
from tests.server_contract_validation import validate
from tests.server_helpers import _serve
from tests.session_probe_cache import install_session_probe_cache
from tests.test_lineage_haplogroups import _haplogrep as fake_haplogrep
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.commands.ancestry._dfasta_relate import resolve_relate_reference
from wgsextract_cli.core import config, execution_context
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE
from wgsextract_cli.core.raw._io import iter_reference_fasta
from wgsextract_cli.core.raw.dfasta_evidence import extract_dfasta_region_vcf
from wgsextract_cli.core.raw.reader import DiploidFastaReader
from wgsextract_cli.core.ref_library.assets import MAX_INDEX_BYTES
from wgsextract_cli.core.ref_library.mitochondrial import RCRS_MD5, pinned_sequences
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.server.job_paths import online_only_input_paths
from wgsextract_cli.server.operation_specs import find_spec as find
from wgsextract_cli.server.path_guard import PathGuard, params_from_json

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL: Any = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL

_REAL_PREFLIGHT_POPEN = server_preflight_client.subprocess.Popen
_POSIX_FORK_ZYGOTE = sys.platform != "win32" and hasattr(os, "fork")
_RECORDED_REGISTRY_LOCK = threading.Lock()
_RECORDED_WORKERS: dict[tuple[str, ...], tuple[str, list[str], str]] = {}

_ZYGOTE_SCRIPT = """
import json, os, sys
import pytest
from tests import consent_worker, online_only_helpers
from wgsextract_cli import api as _api
from wgsextract_cli.commands import extract as _ex, lineage as _lin, raw_info as _ri
from wgsextract_cli.core import config as _cfg, paths as _paths
from wgsextract_cli.core.raw import dfasta_evidence as _de, reader as _rd
from wgsextract_cli.server import operations as _ops, worker as _worker

_ = (
    pytest, consent_worker, online_only_helpers, _api, _ex, _lin, _ri,
    _cfg, _paths, _de, _rd, _ops, _worker,
)
sys.stdout.write("READY\\n")
sys.stdout.flush()

for raw_line in sys.stdin:
    raw_line = raw_line.strip()
    if not raw_line:
        continue
    job = json.loads(raw_line)
    in_r, in_w = os.pipe()
    out_r, out_w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(in_w)
        os.close(out_r)
        try:
            os.dup2(in_r, 0)
            os.close(in_r)
            os.dup2(out_w, 1)
            os.close(out_w)
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, 2)
            os.close(devnull)
            sys.stdin = os.fdopen(0, "r", encoding="utf-8", closefd=False)
            sys.stdout = os.fdopen(1, "w", encoding="utf-8", buffering=1, closefd=False)
            os.environ.clear()
            os.environ.update(job["env"])
            os.chdir(job["cwd"])
            _cfg.reload_settings()
            if job["setup"]:
                exec(job["setup"], {})
            rc = consent_worker._run_recorded_worker(
                job["trace"], job["online_only"], []
            )
            os._exit(int(rc))
        except SystemExit as exc:
            code = exc.code
            os._exit(code if isinstance(code, int) else (0 if code is None else 1))
        except BaseException:
            os._exit(1)
    os.close(in_r)
    os.close(out_w)
    payload_bytes = job["stdin"].encode("utf-8")
    written = 0
    while written < len(payload_bytes):
        written += os.write(in_w, payload_bytes[written:])
    sys.stdout.write(json.dumps({"pid": pid}) + "\\n")
    sys.stdout.flush()
    try:
        with os.fdopen(out_r, "r", encoding="utf-8", errors="replace") as pipe_in:
            for out_line in pipe_in:
                sys.stdout.write(json.dumps({"line": out_line}) + "\\n")
                sys.stdout.flush()
    finally:
        os.close(in_w)
    _, status = os.waitpid(pid, 0)
    rc = os.waitstatus_to_exitcode(status)
    sys.stdout.write(json.dumps({"done": rc}) + "\\n")
    sys.stdout.flush()
""".strip()


def _load_pysam() -> Any:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        with _PYSAM_LOCK:
            if _PYSAM_MOD is _PYSAM_SENTINEL:
                try:
                    import pysam as mod
                except ImportError:  # pragma: no cover - Windows/minimal fallback
                    mod = None
                _PYSAM_MOD = mod
    return _PYSAM_MOD


def _shared_basetemp_cache(
    tmp_path_factory: pytest.TempPathFactory, namespace: str
) -> Path:
    basetemp = tmp_path_factory.getbasetemp()
    root = basetemp.parent if os.environ.get("PYTEST_XDIST_WORKER") else basetemp
    return root / f".wgse-{namespace}-cache"


def _bgzip_and_faidx(plain_bytes: bytes, dest: Path) -> None:
    """Create a BGZF-compressed FASTA plus ``.fai`` and ``.gzi`` sidecars."""
    plain_lf = plain_bytes.replace(b"\r\n", b"\n")
    pysam = _load_pysam()
    if pysam is not None:
        raw = dest.with_name(f".{dest.name}.{uuid4().hex}.plain")
        try:
            raw.write_bytes(plain_lf)
            pysam.tabix_compress(str(raw), str(dest), force=True)
            pysam.faidx(str(dest))
        finally:
            raw.unlink(missing_ok=True)
        return
    bgzip = get_tool_path("bgzip") or "bgzip"
    samtools = get_tool_path("samtools") or "samtools"
    raw = dest.with_name(f".{dest.name}.{uuid4().hex}.plain")
    try:
        raw.write_bytes(plain_lf)
        with dest.open("wb") as stream:
            run_command([bgzip, "-c", str(raw)], stdout=stream)
        run_command([samtools, "faidx", str(dest)])
    finally:
        raw.unlink(missing_ok=True)


def _cached_bgzf_faidx(
    tmp_path_factory: pytest.TempPathFactory,
    namespace: str,
    plain_bytes: bytes,
    dest: Path,
) -> None:
    """Build or copy a cached BGZF FASTA + ``.fai`` + ``.gzi`` bundle."""
    plain_lf = plain_bytes.replace(b"\r\n", b"\n")
    digest = hashlib.sha256(plain_lf).hexdigest()[:16]
    cache_dir = _shared_basetemp_cache(tmp_path_factory, namespace) / digest
    ready = cache_dir / ".ready"
    cached_ref = cache_dir / "ref.fa.bgz"
    cached_fai = Path(f"{cached_ref}.fai")
    cached_gzi = Path(f"{cached_ref}.gzi")
    if not ready.is_file():
        cache_dir.parent.mkdir(parents=True, exist_ok=True)
        with build_lock(str(cache_dir) + ".lock"):
            if not ready.is_file():
                staging = cache_dir.with_name(f".{cache_dir.name}.{uuid4().hex}.tmp")
                staging.mkdir(parents=True, exist_ok=True)
                try:
                    staged_ref = staging / "ref.fa.bgz"
                    _bgzip_and_faidx(plain_lf, staged_ref)
                    cache_dir.mkdir(parents=True, exist_ok=True)
                    for src, dst in (
                        (staged_ref, cached_ref),
                        (Path(f"{staged_ref}.fai"), cached_fai),
                        (Path(f"{staged_ref}.gzi"), cached_gzi),
                    ):
                        shutil.copy2(src, dst)
                    ready_tmp = cache_dir / f".ready.{uuid4().hex}"
                    ready_tmp.write_bytes(b"ok\n")
                    os.replace(ready_tmp, ready)
                finally:
                    shutil.rmtree(staging, ignore_errors=True)
    shutil.copy2(cached_ref, dest)
    shutil.copy2(cached_fai, Path(f"{dest}.fai"))
    shutil.copy2(cached_gzi, Path(f"{dest}.gzi"))


def _query_ref_alt(vcf_path: Path, chrom: str, pos: int) -> str:
    pysam = _load_pysam()
    if pysam is not None:
        with pysam.VariantFile(str(vcf_path)) as vf:
            rows = [
                f"{rec.ref}\t{','.join(rec.alts or ())}"
                for rec in vf.fetch(chrom, pos - 1, pos)
            ]
        return "\n".join(rows)
    bcftools = get_tool_path("bcftools") or "bcftools"
    calls = run_command(
        [
            bcftools,
            "query",
            "-r",
            f"{chrom}:{pos}-{pos}",
            "-f",
            "%REF\t%ALT\n",
            str(vcf_path),
        ],
        capture_output=True,
    )
    return calls.stdout.strip()


class _WarmWorkerZygote:
    """Single-threaded POSIX child process that forks isolated recorded workers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        if not _POSIX_FORK_ZYGOTE:
            return
        repo_root = Path(__file__).resolve().parents[1]
        env = dict(os.environ)
        py_entries = [str(repo_root), str(repo_root / "src")]
        if existing_py := env.get("PYTHONPATH"):
            py_entries.append(existing_py)
        env["PYTHONPATH"] = os.pathsep.join(py_entries)
        proc = subprocess.Popen(
            [sys.executable, "-c", _ZYGOTE_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=env,
        )
        assert proc.stdout is not None
        ready = proc.stdout.readline()
        if ready.strip() == "READY":
            self._proc = proc
        else:
            with contextlib.suppress(OSError):
                proc.kill()
                proc.wait(timeout=3)

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def run_job(
        self,
        trace: str,
        online_only: list[str],
        setup: str,
        stdin_text: str,
        cwd: str,
        env: dict[str, str],
        on_pid: Any,
    ) -> tuple[list[str], int]:
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None:
                raise RuntimeError("warm worker zygote is not running")
            assert proc.stdin is not None and proc.stdout is not None
            payload = {
                "trace": trace,
                "online_only": online_only,
                "setup": setup,
                "stdin": stdin_text,
                "cwd": cwd,
                "env": env,
            }
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
            lines: list[str] = []
            rc = 1
            for raw in proc.stdout:
                msg = json.loads(raw)
                if "pid" in msg:
                    on_pid(msg["pid"])
                elif "line" in msg:
                    lines.append(msg["line"])
                elif "done" in msg:
                    rc = int(msg["done"])
                    break
            return lines, rc

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        with contextlib.suppress(OSError):
            if proc.stdin is not None:
                proc.stdin.close()
        with contextlib.suppress(OSError):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
        with contextlib.suppress(OSError):
            if proc.stdout is not None:
                proc.stdout.close()


class _ZygoteStdin:
    def __init__(self, owner: _ZygotePopen) -> None:
        self._owner = owner
        self._buf: list[str] = []
        self._closed = False

    def write(self, text: str) -> int:
        if self._closed:
            raise ValueError("I/O operation on closed file")
        self._buf.append(text)
        return len(text)

    def flush(self) -> None:
        if self._closed:
            return
        data = "".join(self._buf)
        if "\n" in data:
            self._owner._start(data)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            data = "".join(self._buf)
            if data and not self._owner._started:
                self._owner._start(data)


class _ZygoteStdout:
    def __init__(self, owner: _ZygotePopen) -> None:
        self._owner = owner
        self._closed = False

    def __iter__(self) -> Iterator[str]:
        self._owner._ensure_finished()
        yield from self._owner._lines

    def close(self) -> None:
        self._closed = True


class _ZygotePopen:
    """Minimal ``subprocess.Popen``-compatible wrapper backed by ``_WarmWorkerZygote``."""

    def __init__(
        self,
        zygote: _WarmWorkerZygote,
        entry: tuple[str, list[str], str],
        *,
        cwd: str,
        env: dict[str, str],
    ) -> None:
        self._zygote = zygote
        self._entry = entry
        self._cwd = cwd
        self._env = env
        self._started = False
        self._done = threading.Event()
        self._lines: list[str] = []
        self.returncode: int | None = None
        self.pid: int | None = None
        self.stdin = _ZygoteStdin(self)
        self.stdout = _ZygoteStdout(self)
        self.stderr = None

    def _on_pid(self, pid: Any) -> None:
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            self.pid = pid

    def _start(self, stdin_text: str) -> None:
        if self._started:
            return
        self._started = True
        trace, online_only, setup = self._entry

        def _runner() -> None:
            try:
                lines, rc = self._zygote.run_job(
                    trace,
                    online_only,
                    setup,
                    stdin_text,
                    self._cwd,
                    self._env,
                    self._on_pid,
                )
                self._lines = lines
                self.returncode = rc
            except Exception:
                self.returncode = 1
            finally:
                self._done.set()

        threading.Thread(target=_runner, daemon=True).start()

    def _ensure_finished(self, timeout: float | None = 120.0) -> None:
        if not self._started:
            self._start("")
        self._done.wait(timeout=timeout)

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self._ensure_finished(timeout=timeout)
        if not self._done.is_set():
            raise subprocess.TimeoutExpired(cmd="recorded_worker", timeout=timeout or 0)
        return 0 if self.returncode is None else self.returncode

    def _signal_child(self, sig: int) -> None:
        pid = self.pid
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            with contextlib.suppress(OSError):
                os.kill(pid, sig)

    def terminate(self) -> None:
        self._signal_child(signal.SIGTERM)

    def kill(self) -> None:
        self._signal_child(getattr(signal, "SIGKILL", signal.SIGTERM))


def recorded_worker_command(
    trace: Path,
    setup: str = "",
    *,
    online_only: Iterable[Path] = (),
) -> list[str]:
    cmd = _raw_recorded_worker_command(trace, setup, online_only=online_only)
    if _POSIX_FORK_ZYGOTE:
        with _RECORDED_REGISTRY_LOCK:
            _RECORDED_WORKERS[tuple(cmd)] = (
                str(trace),
                list(map(str, online_only)),
                setup,
            )
    return cmd


@pytest.fixture(scope="module")
def _worker_zygote() -> Iterator[_WarmWorkerZygote]:
    zygote = _WarmWorkerZygote()
    try:
        yield zygote
    finally:
        zygote.close()
        with _RECORDED_REGISTRY_LOCK:
            _RECORDED_WORKERS.clear()


@pytest.fixture(autouse=True)
def _fast_dfasta_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    _worker_zygote: _WarmWorkerZygote,
) -> None:
    install_session_probe_cache(monkeypatch, tmp_path_factory)
    if not _worker_zygote.is_alive():
        return

    def _popen(command: Any, *args: Any, **kwargs: Any) -> Any:
        if (
            not args
            and not kwargs.get("shell")
            and kwargs.get("executable") is None
            and isinstance(command, Sequence)
            and not isinstance(command, (str, bytes))
            and len(command) >= 1
            and isinstance(command[0], str)
            and all(isinstance(part, str) for part in command)
        ):
            with _RECORDED_REGISTRY_LOCK:
                entry = _RECORDED_WORKERS.get(tuple(command))
            if entry is not None and _worker_zygote.is_alive():
                raw_env = kwargs.get("env")
                if raw_env is not None:
                    if not isinstance(raw_env, Mapping) or not isinstance(
                        raw_env.get("PATH"), str
                    ):
                        return _REAL_PREFLIGHT_POPEN(command, *args, **kwargs)
                    env = dict(raw_env)
                else:
                    env = dict(os.environ)
                raw_cwd = kwargs.get("cwd")
                if raw_cwd is not None:
                    cwd_path = Path(os.fspath(raw_cwd))
                    if not cwd_path.is_dir():
                        return _REAL_PREFLIGHT_POPEN(command, *args, **kwargs)
                    cwd = str(cwd_path.resolve())
                else:
                    cwd = os.getcwd()
                return _ZygotePopen(_worker_zygote, entry, cwd=cwd, env=env)
        return _REAL_PREFLIGHT_POPEN(command, *args, **kwargs)

    monkeypatch.setattr(server_preflight_client.subprocess, "Popen", _popen)


@pytest.fixture(scope="module")
def _offline_native_daemon(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Any, Path, Path]]:
    """Module-scoped native ``wgsextractd`` daemon shared across offline estimate tests."""
    shared_root = tmp_path_factory.mktemp("dfasta_preflight_native_daemon")
    shared_config = shared_root / "config.toml"
    shared_config.write_text("", encoding="utf-8")
    with contextlib.ExitStack() as stack:
        with config.scoped_config(shared_config):
            client = stack.enter_context(
                _serve(shared_root, [shared_root], network="off")
            )
        yield client, shared_root, shared_config


@contextlib.contextmanager
def _daemon_case(
    daemon: tuple[Any, Path, Path],
) -> Iterator[tuple[Any, Path, Path]]:
    client, shared_root, shared_config = daemon
    case_dir = shared_root / f"case_{uuid4().hex}"
    case_dir.mkdir()
    shared_config.write_text("", encoding="utf-8")
    try:
        yield client, case_dir, shared_config
    finally:
        shared_config.write_text("", encoding="utf-8")
        shutil.rmtree(case_dir, ignore_errors=True)


def _write_plain_dfna(
    path: Path,
    *,
    chrom: str = "chr1",
    seq: str = "ACGTACGTAC",
    reference: str = "GRCh38",
    sample: str = "S1",
    make_fai: bool = True,
    ref_md5: str | None = None,
) -> Path:
    header = (
        f">{chrom} [name={sample}] [reference={reference}] [LN={len(seq)}]"
        " [format=wgse-diploid-fasta/1.0]"
        + (f" [M5={ref_md5}]" if ref_md5 else "")
        + f"\n{seq}\n"
    )
    # The .fai offsets below count LF bytes, even on Windows.
    path.write_text(header, encoding="utf-8", newline="\n")
    if make_fai:
        offset = len(header.splitlines(keepends=True)[0].encode("utf-8"))
        Path(f"{path}.fai").write_text(
            f"{chrom}\t{len(seq)}\t{offset}\t{len(seq)}\t{len(seq) + 1}\n",
            encoding="utf-8",
            newline="\n",
        )
    return path


@pytest.mark.xdist_group("dfasta_preflight_native_daemon")
def test_dfasta_preflight_ready_and_missing_index_warns(
    _offline_native_daemon: tuple[Any, Path, Path],
) -> None:
    with _daemon_case(_offline_native_daemon) as (client, case_dir, _):
        indexed = _write_plain_dfna(case_dir / "indexed.dfna", make_fai=True)
        unindexed = _write_plain_dfna(case_dir / "unindexed.dfna", make_fai=False)
        broken = case_dir / "broken.dfna"
        broken.write_text("not a fasta header\nACGT\n", encoding="utf-8")

        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(indexed)}},
        )
        assert status == 200 and report["ready"], report
        validate(report, "Estimate")
        assert report["diagnostics"] == []

        # Missing .fai warns (sequential fallback), does not block.
        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(unindexed)}},
        )
        assert status == 200 and report["ready"], report
        codes = {item["code"]: item["severity"] for item in report["diagnostics"]}
        assert codes.get("index_missing") == "warning"

        # Unreadable header blocks with dfasta_header_unreadable.
        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(broken)}},
        )
        assert status == 200 and not report["ready"], report
        codes = {item["code"]: item["severity"] for item in report["diagnostics"]}
        assert codes.get("dfasta_header_unreadable") == "error"


@pytest.mark.xdist_group("dfasta_preflight_native_daemon")
def test_dfasta_preflight_stale_index_and_plain_gzip(
    _offline_native_daemon: tuple[Any, Path, Path],
) -> None:
    with _daemon_case(_offline_native_daemon) as (client, case_dir, _):
        stale = _write_plain_dfna(case_dir / "stale.dfna", make_fai=True)
        fai = Path(f"{stale}.fai")
        now = stale.stat().st_mtime
        os.utime(fai, (now - 120, now - 120))

        plain_gz = case_dir / "plain.dfna.gz"
        with gzip.open(plain_gz, "wt", encoding="utf-8") as stream:
            stream.write(">chr1 [name=S1] [reference=GRCh38] [LN=8]\nACGTACGT\n")

        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(stale)}},
        )
        assert status == 200 and report["ready"], report
        assert any(
            item["code"] == "index_stale" and item["severity"] == "warning"
            for item in report["diagnostics"]
        )

        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(plain_gz)}},
        )
        assert status == 200 and report["ready"], report
        assert any(
            item["code"] == "dfasta_not_bgzf" and item["severity"] == "warning"
            for item in report["diagnostics"]
        )


@pytest.mark.xdist_group("dfasta_preflight_native_daemon")
def test_dfasta_preflight_build_mismatch_compare_and_phase(
    _offline_native_daemon: tuple[Any, Path, Path],
) -> None:
    with _daemon_case(_offline_native_daemon) as (client, case_dir, _):
        hg38_a = _write_plain_dfna(case_dir / "child_38.dfna", reference="GRCh38")
        hg38_b = _write_plain_dfna(case_dir / "mom_38.dfna", reference="GRCh38")
        hg19_b = _write_plain_dfna(case_dir / "other_19.dfna", reference="GRCh37")

        status, ok_cmp = client.request(
            "POST",
            "/estimate",
            {
                "op": "raw/compare",
                "params": {"input": str(hg38_a), "input2": str(hg38_b)},
            },
        )
        assert status == 200 and ok_cmp["ready"], ok_cmp

        status, bad_cmp = client.request(
            "POST",
            "/estimate",
            {
                "op": "raw/compare",
                "params": {"input": str(hg38_a), "input2": str(hg19_b)},
            },
        )
        assert status == 200 and not bad_cmp["ready"], bad_cmp
        assert any(
            item["code"] == "assembly_mismatch" and item["severity"] == "error"
            for item in bad_cmp["diagnostics"]
        )

        status, ok_phase = client.request(
            "POST",
            "/estimate",
            {
                "op": "raw/phase",
                "params": {"input": str(hg38_a), "mother": str(hg38_b)},
            },
        )
        assert status == 200 and ok_phase["ready"], ok_phase

        status, bad_phase = client.request(
            "POST",
            "/estimate",
            {
                "op": "raw/phase",
                "params": {"input": str(hg38_a), "mother": str(hg19_b)},
            },
        )
        assert status == 200 and not bad_phase["ready"], bad_phase
        assert any(
            item["code"] == "assembly_mismatch" and item["severity"] == "error"
            for item in bad_phase["diagnostics"]
        )


@pytest.mark.xdist_group("dfasta_preflight_native_daemon")
def test_dfasta_preflight_microarray_no_ref_and_relate_pair(
    _offline_native_daemon: tuple[Any, Path, Path],
) -> None:
    with _daemon_case(_offline_native_daemon) as (client, case_dir, _):
        s1 = _write_plain_dfna(case_dir / "s1.dfna", reference="GRCh38", sample="S1")
        s2 = _write_plain_dfna(case_dir / "s2.dfna", reference="GRCh38", sample="S2")

        # Microarray export from dFASTA should not require a reference FASTA.
        status, micro = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray",
                "params": {"input": str(s1), "formats": "combined_v5"},
            },
        )
        assert status == 200, micro
        assert not any(
            item["code"] == "reference_unconfirmed" for item in micro["diagnostics"]
        ), micro

        # Relatedness pair check accepts two dFASTA files.
        status, relate = client.request(
            "POST",
            "/estimate",
            {
                "op": "ancestry/relate",
                "params": {
                    "inputs": [str(s1), str(s2)],
                    "require_pair": True,
                },
            },
        )
        assert status == 200 and relate["ready"], relate
        assert not any(
            item["code"] == "relatedness_needs_pair" for item in relate["diagnostics"]
        )

        # Single dFASTA triggers relatedness_needs_pair when require_pair is set.
        status, relate_one = client.request(
            "POST",
            "/estimate",
            {
                "op": "ancestry/relate",
                "params": {
                    "inputs": [str(s1)],
                    "require_pair": True,
                },
            },
        )
        assert status == 200 and not relate_one["ready"], relate_one
        assert any(
            item["code"] == "relatedness_needs_pair"
            for item in relate_one["diagnostics"]
        )


@pytest.mark.xdist_group("dfasta_preflight_worker_zygote")
@pytest.mark.parametrize("filename", ["consensus.txt", "consensus.vcf"])
@pytest.mark.parametrize("source_online_only", [False, True], ids=["local", "cloud"])
def test_dfasta_header_tag_discloses_index_without_dfna_suffix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_online_only: bool,
    filename: str,
) -> None:
    source = _write_plain_dfna(tmp_path / filename)
    fai = Path(f"{source}.fai")
    placeholders = (source, fai) if source_online_only else (fai,)
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=placeholders)
    params = {"input": str(source)}
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        _patch_cloud_stats(
            monkeypatch,
            {
                _cloud_stat_key(path.stat()): (
                    FILE_ATTRIBUTE_OFFLINE,
                    _CLOUD_REPARSE_TAG,
                )
                for path in placeholders
            },
        )
        route = "/ops/raw/info"
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        access.assert_disclosed(urls=[f"{client.url}{route}"])
        assert status == 409, refused
        assert refused["error"]["code"] == "file_online_only"
        review = refused["online_only"]
        disclosed = {source.parent / name for name in review["files"]}
        assert disclosed == set(placeholders)
        assert not trace.exists()

        status, done = client.request(
            "POST",
            f"{route}?wait=15&allow_online_only=1&online_only_digest={review['digest']}",
            params,
        )
        assert status == 200 and done["status"] == "succeeded", done
        access = read_worker_access(trace)
        access.assert_disclosed(paths=disclosed)
        assert access.opened_paths == {path.resolve() for path in placeholders}


@pytest.mark.xdist_group("dfasta_preflight_worker_zygote")
@pytest.mark.parametrize(
    ("op", "options", "offline_file", "input_name"),
    [
        ("raw/info", {"verify_md5": True}, "hg38.fa", "sample.dfna"),
        ("consensus/to-gvcf", {}, "hg38.fa", "sample.dfna"),
        ("microarray", {"formats": "combined_v5"}, "hg38.fa.fai", "sample.dfna"),
        ("microarray", {"formats": "combined_v5"}, "hg38.fa.fai", "sample.txt"),
        ("lineage/y-private", {}, "hg38.fa", "sample.dfna"),
    ],
)
def test_dfasta_discloses_header_selected_library_reference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    op: str,
    options: dict[str, str | bool],
    offline_file: str,
    input_name: str,
) -> None:
    source = _write_plain_dfna(
        tmp_path / input_name,
        reference="hg38",
        ref_md5="45aff2fecf7615d56bc0567dffab9fa8",
    )
    library = tmp_path / "ref"
    library.mkdir()
    (library / "first.fa").write_text(">chr1\nAAAAAAAAAA\n", encoding="utf-8")
    (library / "hg38.fa").write_bytes(b">chr1\nACGTACGTAC\n")
    (library / "hg38.fa.fai").write_bytes(b"chr1\t10\t6\t10\t11\n")
    placeholder = library / offline_file
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=(placeholder,))
    route = f"/ops/{op}"
    params = {"input": str(source), "ref": str(library), **options}

    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        _patch_cloud_stats(
            monkeypatch,
            {
                _cloud_stat_key(placeholder.stat()): (
                    FILE_ATTRIBUTE_OFFLINE,
                    _CLOUD_REPARSE_TAG,
                )
            },
        )
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        access.assert_disclosed(urls=[f"{client.url}{route}"])
        assert status == 409, refused
        assert refused["error"]["code"] == "file_online_only"
        assert refused["online_only"]["files"] == [offline_file]
        assert not trace.exists()

        if op == "raw/info":
            digest = refused["online_only"]["digest"]
            status, done = client.request(
                "POST",
                f"{route}?wait=15&allow_online_only=1&online_only_digest={digest}",
                params,
            )
            assert status == 200 and done["status"] == "succeeded", done
            access = read_worker_access(trace)
            access.assert_disclosed(paths=(placeholder,))
            assert access.opened_paths == {placeholder.resolve()}


def test_microarray_keeps_vcf_precedence_over_dfasta_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_plain_dfna(tmp_path / "consensus.vcf")
    fai = Path(f"{source}.fai")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(fai.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    values = {"input": str(source), "formats": "combined_v5"}
    op = find("microarray")
    assert (
        online_only_input_paths(
            op.name, params_from_json(op, values), values, PathGuard([str(tmp_path)])
        )
        == ()
    )


def test_relate_discloses_reference_for_each_dfasta_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "ref"
    library.mkdir()
    refs = (library / "first.fa", library / "second.fa")
    for ref in refs:
        ref.write_text(">chr1\nACGTACGTAC\n", encoding="utf-8")
    inputs = [
        _write_plain_dfna(tmp_path / f"sample{i}.dfna", reference=ref.stem)
        for i, ref in enumerate(refs)
    ]
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(ref.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for ref in refs
        },
    )
    route = "/ops/ancestry/relate"
    params = {"inputs": list(map(str, inputs)), "ref": str(library)}
    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        access.assert_disclosed(urls=[f"{client.url}{route}"])
    assert status == 409, refused
    assert set(refused["online_only"]["files"]) == {ref.name for ref in refs}


@needs_tools("samtools")
def test_relate_does_not_decompress_unapproved_dfasta_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = tmp_path / "hg38.fa.gz"
    with gzip.open(ref, "wt", encoding="utf-8") as stream:
        stream.write(">chr1\nACGTACGTAC\n")
    source = _write_plain_dfna(tmp_path / "sample.dfna", reference="hg38")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(ref.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    with (
        contextlib.ExitStack() as stack,
        execution_context.bound(server_job=True),
        record_consent_access() as access,
    ):
        with pytest.raises(OnlineOnlyError, match=ref.name):
            resolve_relate_reference(
                str(source), "dfasta", ref, str(tmp_path), stack, {}
            )
    access.assert_disclosed()


@pytest.mark.xdist_group("dfasta_preflight_worker_zygote")
def test_cloud_dfasta_and_header_selected_reference_complete_after_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "ref"
    library.mkdir()
    other = library / "first.fa"
    other.write_text(">chr1\nAAAAAAAAAA\n", encoding="utf-8")
    ref = library / "hg38.fa"
    ref.write_text(">chr1\nACGTACGTAC\n", encoding="utf-8")
    source = _write_plain_dfna(
        tmp_path / "sample.dfna",
        reference=ref.stem,
        ref_md5="45aff2fecf7615d56bc0567dffab9fa8",
    )
    placeholders = (source, ref)
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=placeholders)
    route = "/ops/raw/info"
    params = {"input": str(source), "ref": str(library), "verify_md5": True}
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        _patch_cloud_stats(
            monkeypatch,
            {
                _cloud_stat_key(p.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
                for p in placeholders
            },
        )
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        access.assert_disclosed(urls=[f"{client.url}{route}"])
        assert status == 409, refused
        review = refused["online_only"]
        assert set(review["files"]) == {path.name for path in placeholders}
        assert review["references"] == [source.name]
        assert not trace.exists()
        status, done = client.request(
            "POST",
            f"{route}?wait=15&allow_online_only=1&online_only_digest={review['digest']}",
            params,
        )
        assert status == 200 and done["status"] == "succeeded", done
    assert read_worker_access(trace).opened_paths == {
        path.resolve() for path in placeholders
    }


def test_microarray_discloses_reference_candidates_without_reading_cloud_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_plain_dfna(tmp_path / "consensus.txt", reference="hg38")
    library = tmp_path / "ref"
    library.mkdir()
    ref = library / "hg38.fa"
    ref.write_text(">chr1\nACGTACGTAC\n", encoding="utf-8")
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(p.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for p in (source, ref)
        },
    )
    route = "/ops/microarray"
    params = {"input": str(source), "ref": str(library), "formats": "combined_v5"}
    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        access.assert_disclosed(urls=[f"{client.url}{route}"])
    assert status == 409, refused
    assert set(refused["online_only"]["files"]) == {source.name, ref.name}
    assert refused["online_only"]["references"] == [source.name]


@pytest.mark.parametrize("name", ["raw/info", "raw/compare"])
def test_raw_info_and_compare_do_not_disclose_vcf_assets_for_cloud_dfasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    source = _write_plain_dfna(tmp_path / "consensus.vcf")
    other = _write_plain_dfna(tmp_path / "other.dfna")
    vcsi = Path(f"{source}.csi")
    vcsi.touch()
    ref = tmp_path / "hg38.fa"
    ref.write_text(">chr1\nACGTACGTAC\n", encoding="utf-8")
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(p.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for p in (source, ref, vcsi)
        },
    )
    values = {"input": str(source)}
    if name == "raw/info":
        values["ref"] = str(tmp_path)
    else:
        values["input2"] = str(other)
    op = find(name)
    assert online_only_input_paths(
        name, params_from_json(op, values), values, PathGuard([str(tmp_path)])
    ) == (source,)


def test_extract_region_discloses_library_reference_for_dfasta_vcf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_plain_dfna(tmp_path / "sample.dfna")
    library = tmp_path / "ref"
    library.mkdir()
    ref = library / "hg38.fa"
    ref.write_text(">chr1\nACGTACGTAC\n", encoding="utf-8")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(ref.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    values = {
        "input": str(source),
        "ref": str(library),
        "target": "autox",
        "formats": "vcf",
    }
    op = find("extract/region")
    assert online_only_input_paths(
        op.name, params_from_json(op, values), values, PathGuard([str(tmp_path)])
    ) == (ref,)


def test_extract_dfasta_region_does_not_index_unapproved_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_plain_dfna(tmp_path / "sample.dfna")
    ref = tmp_path / "hg38.fa"
    ref.write_text(">chr1\nACGTACGTAC\n", encoding="utf-8")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(ref.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    with execution_context.bound(server_job=True), record_consent_access() as access:
        with pytest.raises(OnlineOnlyError, match=ref.name):
            extract_dfasta_region_vcf(source, ref, ["chr1"], tmp_path / "region.vcf.gz")
    access.assert_disclosed()


def test_dfasta_online_only_header_is_not_opened_on_approval_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_plain_dfna(tmp_path / "sample.dfna", reference="hg38")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(source.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    route = "/ops/raw/info?allow_online_only=1&online_only_digest=stale"
    params = {"input": str(source), "ref": str(tmp_path), "verify_md5": True}
    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        access.assert_disclosed(urls=[f"{client.url}{route}"])
        assert status == 409, refused
        assert refused["online_only"]["files"] == [source.name]
        assert refused["online_only"]["references"] == [source.name]


@pytest.mark.xdist_group("dfasta_preflight_worker_zygote")
@pytest.mark.parametrize(
    ("ref_online_only", "large_library"),
    [
        pytest.param(False, False, id="local"),
        pytest.param(True, False, id="cloud"),
        pytest.param(True, True, id="2580-cloud-large-library"),
    ],
)
def test_dfasta_reference_probe_limit_requires_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ref_online_only: bool,
    large_library: bool,
) -> None:
    source = _write_plain_dfna(
        tmp_path / "sample.dfna",
        reference="hg38",
        ref_md5="45aff2fecf7615d56bc0567dffab9fa8",
    )
    library = tmp_path / "ref"
    library.mkdir()
    ref = library / "hg38.fa"
    ref.write_bytes(b">chr1\nACGTACGTAC\n")
    fai = library / "hg38.fa.fai"
    with fai.open("wb") as index:
        index.write(b"chr1\t10\t6\t10\t11\n")
        index.truncate(MAX_INDEX_BYTES + 1)
    if large_library:
        for entry in range(257):
            (library / f"unrelated-{entry}.txt").touch()

    placeholders = (ref,) if ref_online_only else ()
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=placeholders)
    route = "/ops/raw/info"
    params = {"input": str(source), "ref": str(library), "verify_md5": True}
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        _patch_cloud_stats(
            monkeypatch,
            {
                _cloud_stat_key(path.stat()): (
                    FILE_ATTRIBUTE_OFFLINE,
                    _CLOUD_REPARSE_TAG,
                )
                for path in placeholders
            },
        )
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        access.assert_disclosed(urls=[f"{client.url}{route}"])
        assert status == 409, refused
        review = refused["online_only"]
        assert review["files"] == [path.name for path in placeholders]
        assert review["references"] == [fai.name]
        assert refused["error"]["code"] == (
            "file_online_only" if ref_online_only else "reference_unconfirmed"
        )
        assert not trace.exists()

        status, done = client.request(
            "POST",
            f"{route}?wait=15&allow_online_only=1&online_only_digest={review['digest']}",
            params,
        )
        assert status == 200 and done["status"] == "succeeded", done
    assert read_worker_access(trace).opened_paths == {
        path.resolve() for path in placeholders
    }


@pytest.mark.xdist_group("dfasta_preflight_worker_zygote")
@needs_tools("bcftools", "bgzip", "samtools", "tabix")
@pytest.mark.parametrize("bgzf", [False, True], ids=["plain", "bgzf"])
def test_extract_region_discloses_indexed_reference_despite_oversized_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    bgzf: bool,
) -> None:
    source = _write_plain_dfna(tmp_path / "sample.dfna", seq="TCGTACGTAC")
    library = tmp_path / "library"
    library.mkdir()
    for entry in range(257):
        (library / f"unrelated-{entry}.txt").touch()
    ref = tmp_path / "selected.fa"
    decoy = tmp_path / "alternate.fa"
    decoy.write_bytes(b">chr1\nGGGGGGGGGG\n")
    plain = b">chr1\nACGTACGTAC\n"
    if bgzf:
        _cached_bgzf_faidx(tmp_path_factory, "dfasta_preflight_bgzf", plain, ref)
    else:
        ref.write_bytes(plain)
        Path(f"{ref}.fai").write_bytes(b"chr1\t10\t6\t10\t11\n")
    fai, gzi = Path(f"{ref}.fai"), Path(f"{ref}.gzi")
    if not bgzf:
        # An unused sidecar is online-only both at admission and in the worker.
        gzi.touch()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"files": {"ref": ref.name}}).ljust(MAX_INDEX_BYTES + 1),
        encoding="utf-8",
    )
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=[fai, gzi])
    route = "/ops/extract/region?wait=15"
    params = {
        "input": str(source),
        "ref": str(library),
        "target": "autox",
        "formats": "vcf",
        "outdir": str(tmp_path),
    }
    cloud = (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        with monkeypatch.context() as first:
            placeholders = [fai] if bgzf else [fai, gzi]
            _patch_cloud_stats(
                first, {_cloud_stat_key(path.stat()): cloud for path in placeholders}
            )
            with record_consent_access() as access:
                status, refused = client.request("POST", route, params)
            access.assert_disclosed(urls=[f"{client.url}{route}"])
        assert status == 409, refused
        review = refused["online_only"]
        assert review["files"] == [fai.name]
        assert review["references"] == [manifest.name]
        assert not trace.exists()

        _patch_cloud_stats(
            monkeypatch, {_cloud_stat_key(path.stat()): cloud for path in (fai, gzi)}
        )
        approved_route = f"{route}&allow_online_only=1&online_only_digest="
        if bgzf:
            status, refused = client.request(
                "POST", approved_route + review["digest"], params
            )
            assert status == 409, refused
            fresh = refused["online_only"]
            assert fresh["digest"] != review["digest"]
            assert set(fresh["files"]) == {fai.name, gzi.name}
            assert fresh["references"] == [manifest.name]
            assert not trace.exists()
            review = fresh
        status, done = client.request("POST", approved_route + review["digest"], params)
        assert status == 200 and done["status"] == "succeeded", done

    read_worker_access(trace).assert_disclosed(paths=[fai, gzi] if bgzf else [fai])
    # Query the indexed output; the alternate reference would call other alleles.
    output = tmp_path / "sample_autosomes_X.vcf.gz"
    assert _query_ref_alt(output, "chr1", 1) == "A\tT"


@pytest.mark.xdist_group("dfasta_preflight_worker_zygote")
def test_raw_info_ignores_online_only_gzi_for_plain_dfasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_plain_dfna(tmp_path / "sample.dfna")
    gzi = Path(f"{source}.gzi")
    gzi.touch()
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=[gzi])
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(gzi.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        status, done = client.request(
            "POST", "/ops/raw/info?wait=15", {"input": str(source)}
        )
    assert status == 200 and done["status"] == "succeeded", done
    read_worker_access(trace).assert_disclosed()


def test_dfasta_reference_body_that_becomes_online_only_is_not_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = _write_plain_dfna(tmp_path / "hg38.fa")
    with DiploidFastaReader(ref, reference=True) as reader:
        _patch_cloud_stats(
            monkeypatch,
            {_cloud_stat_key(ref.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
        )
        entry = reader.main_contigs["chr1"]
        with (
            execution_context.bound(server_job=True),
            record_consent_access() as access,
        ):
            with pytest.raises(OnlineOnlyError, match=ref.name):
                next(iter_reference_fasta(str(ref)))
            with pytest.raises(OnlineOnlyError, match=ref.name):
                DiploidFastaReader(ref, reference=True)
            with pytest.raises(OnlineOnlyError, match=ref.name):
                reader.fetch_raw_slice(entry, 0, 1)
        access.assert_disclosed()


@pytest.mark.xdist_group("dfasta_preflight_worker_zygote")
@needs_tools("bgzip", "samtools")
@pytest.mark.parametrize("filename", ["sample.dfna.gz", "sample.dfna", "sample.fa"])
def test_dfasta_bgzf_indexes_are_disclosed_before_worker_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    filename: str,
) -> None:
    plain = _write_plain_dfna(tmp_path / "source.dfna", make_fai=False)
    bgz = tmp_path / filename
    _cached_bgzf_faidx(
        tmp_path_factory, "dfasta_preflight_bgzf", plain.read_bytes(), bgz
    )
    plain.unlink()
    fai, gzi = Path(f"{bgz}.fai"), Path(f"{bgz}.gzi")
    indexes = (fai, gzi)
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=indexes)
    params = {"input": str(bgz)}

    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        status, report = client.request(
            "POST", "/estimate", {"op": "raw/info", "params": params}
        )
        assert status == 200 and report["ready"], report
        assert report["diagnostics"] == []

        _patch_cloud_stats(
            monkeypatch,
            {
                _cloud_stat_key(path.stat()): (
                    FILE_ATTRIBUTE_OFFLINE,
                    _CLOUD_REPARSE_TAG,
                )
                for path in indexes
            },
        )
        route = "/ops/raw/info"
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        access.assert_disclosed(urls=[f"{client.url}{route}"])
        assert (status, refused["error"]["code"]) == (409, "file_online_only")
        review = refused["online_only"]
        disclosed = {bgz.parent / name for name in review["files"]}
        assert disclosed == set(indexes)
        assert not trace.exists()

        status, done = client.request(
            "POST",
            "/ops/raw/info?wait=15&allow_online_only=1"
            f"&online_only_digest={review['digest']}",
            params,
        )
        assert status == 200 and done["status"] == "succeeded", done
        access = read_worker_access(trace)
        access.assert_disclosed(paths=disclosed)
        assert access.opened_paths == {path.resolve() for path in indexes}

    # A worker may see an index become online-only after admission.
    for approved, refused_index in (((), fai), ((fai,), gzi)):
        with (
            execution_context.bound(
                server_job=True,
                approved_online_only=frozenset(
                    map(execution_context.online_only_key, approved)
                ),
            ),
            record_consent_access() as access,
            pytest.raises(OnlineOnlyError) as error,
        ):
            DiploidFastaReader(bgz)
        assert refused_index.name in str(error.value)
        access.assert_disclosed(paths=approved)


@pytest.mark.xdist_group("dfasta_preflight_worker_zygote")
@needs_tools("bcftools", "bgzip", "samtools")
@pytest.mark.parametrize(
    "name", ["reference.fa", "reference"], ids=["fa", "suffixless"]
)
def test_lineage_mt_dfasta_discloses_explicit_bgzf_reference_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    name: str,
) -> None:
    rcrs, _ = pinned_sequences()
    source = _write_plain_dfna(
        tmp_path / "sample.dfna", chrom="chrM", seq=rcrs, ref_md5=RCRS_MD5
    )
    ref = tmp_path / name
    _cached_bgzf_faidx(
        tmp_path_factory, "dfasta_preflight_bgzf", f">chrM\n{rcrs}\n".encode(), ref
    )
    gzi = Path(f"{ref}.gzi")

    with get_config_path().open("a", encoding="utf-8") as config:
        config.write(f"haplogrep_executable = {json.dumps(fake_haplogrep(tmp_path))}\n")
    reload_settings()
    trace = tmp_path / "consent-access.json"
    # The Python classifier needs no installed tree and uses native paths,
    # even when cloud-stat simulation selects Windows path conversion.
    worker = recorded_worker_command(
        trace,
        "from wgsextract_cli.commands import lineage\n"
        "from wgsextract_cli.core.haplogrep_trees import tree_location\n"
        "lineage.ensure_tree = tree_location\n"
        "lineage.java_local_path = str\n",
        online_only=[gzi],
    )
    route = "/ops/lineage/mt?wait=15"
    params = {"input": str(source), "ref": str(ref)}
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        # If the index becomes online-only after admission, the worker refuses it.
        status, done = client.request("POST", route, params)
        assert status == 200 and done["status"] == "failed", done
        assert gzi.name in done["result"]["error"]["message"]
        read_worker_access(trace).assert_disclosed()
        trace.unlink()

        _patch_cloud_stats(
            monkeypatch,
            {_cloud_stat_key(gzi.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
        )
        status, refused = client.request("POST", route, params)
        assert (status, refused.get("error", {}).get("code")) == (
            409,
            "file_online_only",
        ), refused
        review = refused["online_only"]
        assert review["files"] == [gzi.name]
        assert not trace.exists()

        status, done = client.request(
            "POST",
            f"{route}&allow_online_only=1&online_only_digest={review['digest']}",
            params,
        )
        assert status == 200 and done["status"] == "succeeded", done
    read_worker_access(trace).assert_disclosed(paths=[gzi])


@pytest.mark.xdist_group("dfasta_preflight_native_daemon")
def test_dfasta_preflight_corrupt_gz_reports_unreadable_header(
    _offline_native_daemon: tuple[Any, Path, Path],
) -> None:
    with _daemon_case(_offline_native_daemon) as (client, case_dir, _):
        corrupt = case_dir / "corrupt.dfna.gz"
        # Valid gzip magic header followed by corrupt DEFLATE stream bytes -> zlib.error.
        corrupt.write_bytes(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x02\xff\xff\xff\x00\x00")
        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(corrupt)}},
        )
        assert status == 200 and not report["ready"], report
        assert any(
            item["code"] == "dfasta_header_unreadable" and item["severity"] == "error"
            for item in report["diagnostics"]
        ), report


@pytest.mark.xdist_group("dfasta_preflight_native_daemon")
@needs_tools("samtools")
def test_dfasta_preflight_selects_matching_header_reference_from_library(
    _offline_native_daemon: tuple[Any, Path, Path],
) -> None:
    with _daemon_case(_offline_native_daemon) as (client, case_dir, _):
        # Put a wrong-build FASTA first alphabetically so naive default selection mismatches.
        write_fasta(case_dir / "first.fa", {"chr1": "A" * 100}, assembly="GRCh37")
        write_fasta(case_dir / "second.fa", {"chr1": "A" * 100}, assembly="CHM13v2.0")
        source = case_dir / "sample.dfna"
        seq = "A" * 100
        header = f">chr1 [name=S1] [reference=second] [LN={len(seq)}]\n{seq}\n"
        source.write_text(header, encoding="utf-8", newline="\n")
        offset = len(header.splitlines(keepends=True)[0].encode("utf-8"))
        Path(f"{source}.fai").write_text(
            f"chr1\t{len(seq)}\t{offset}\t{len(seq)}\t{len(seq) + 1}\n",
            encoding="utf-8",
            newline="\n",
        )

        for op, extra in (
            ("consensus/to-gvcf", {}),
            ("raw/info", {"verify_md5": True}),
        ):
            status, report = client.request(
                "POST",
                "/estimate",
                {
                    "op": op,
                    "params": {"input": str(source), "ref": str(case_dir), **extra},
                },
            )
            assert status == 200 and report["ready"], (op, report)
            assert not any(
                item["code"] == "assembly_mismatch" for item in report["diagnostics"]
            ), (op, report)
