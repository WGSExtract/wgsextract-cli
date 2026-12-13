import itertools
import os
import platform
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextvars import Context
from pathlib import Path
from typing import Any

import pytest

from tests.home_isolation import isolate_home, state_directory_setting
from tests.macos_openmp import sweep_unwritten_openmp_registrations
from tests.path_budget import utf16_len
from wgsextract_cli.core import config as config_module
from wgsextract_cli.core.config import get_config_path, reload_settings, settings
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.runtime import repo_root

_POWERSHELL_TEST_MODULES = frozenset(
    {
        "test_dev_setup.py",
        "test_lab_gui_collection.py",
        "test_qualify_30x.py",
        "test_windows_native_optional_deps.py",
        "test_windows_source_archive.py",
        "test_windows_uninstall.py",
    }
)


try:
    from hypothesis.configuration import set_hypothesis_home_dir
except ImportError:  # pragma: no cover - Hypothesis is a dev dependency
    pass
else:
    # Keep Hypothesis's cache out of the repository tree, where repository-wide
    # scanners would read it.
    set_hypothesis_home_dir(
        str(Path(__file__).resolve().parents[1] / "out" / ".hypothesis")
    )


@pytest.fixture(params=["native", "windows-polling"])
def cancellable_socket_mode(monkeypatch, request) -> None:
    if request.param == "windows-polling":
        from wgsextract_cli.core import cancellable_http

        shutdown = socket.socket.shutdown

        def delayed_shutdown(sock, how):
            if how != socket.SHUT_RDWR:
                shutdown(sock, how)

        monkeypatch.setattr(cancellable_http, "is_windows_host", lambda: True)
        # Winsock need not wake a thread blocked in a socket read on shutdown.
        monkeypatch.setattr(socket.socket, "shutdown", delayed_shutdown)


def _parse_ci_shard(value: str) -> tuple[int, int] | None:
    if value == "all":
        return None
    index, sep, count = value.partition("/")
    if not sep or not index.isascii() or not count.isascii():
        raise ValueError("expected an index/count shard or 'all'")
    if not index.isdecimal() or not count.isdecimal() or int(index) >= int(count):
        raise ValueError("expected 0 <= shard index < shard count")
    return int(index), int(count)


@pytest.hookimpl(optionalhook=True, tryfirst=True)
def pytest_xdist_make_scheduler(config: pytest.Config, log: Any) -> Any:
    """Keep modules with shared resources on the same xdist worker.

    The xdist controller sees only node IDs, so groups are derived from the
    module path. xdist's own loadgroup stopped working with pytest 9.2 (#515,
    pytest-dev/pytest-xdist#1386), which this does not depend on.
    """
    if config.getvalue("dist") != "loadgroup":
        return None
    from xdist.scheduler import LoadScopeScheduling

    from scripts.ci_test_tiers import shared_fake_data

    linux_arm64 = sys.platform == "linux" and platform.machine().lower() in {
        "aarch64",
        "arm64",
    }

    class ModuleGroupScheduling(LoadScopeScheduling):  # type: ignore[misc]
        def _split_scope(self, nodeid: str) -> str:
            path = nodeid.split("::", 1)[0]
            # #1831: avoid concurrent pwsh startups on hosted Linux ARM64.
            if linux_arm64 and Path(path).name in _POWERSHELL_TEST_MODULES:
                return "powershell"
            if shared_fake_data(config.rootpath / path):
                return "shared-smoke"
            return path

    return ModuleGroupScheduling(config, log)


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("wgsextract", "WGS Extract real-data test inputs")
    group.addoption(
        "--job-server-model-profile",
        choices=("ci", "long"),
        default="ci",
        help="Select the job-server state machine's example budget.",
    )
    group.addoption(
        "--ci-tier",
        choices=("all", "core", "integration"),
        default="all",
        help="Partition CI suites without changing the default local collection.",
    )
    group.addoption(
        "--ci-shard",
        type=_parse_ci_shard,
        default=None,
        help="Fallback local partition index/count when no duration plan is supplied.",
    )
    group.addoption(
        "--ci-require-real-data",
        action="store_true",
        help="Fail real-data smoke setup instead of skipping missing benchmark data.",
    )
    group.addoption(
        "--yleaf-upstream", help="Local tagged Yleaf checkout for optional parity."
    )
    group.addoption(
        "--yleaf-parity-output",
        help="Existing upstream output directory for QC parity.",
    )
    group.addoption(
        "--yleaf-library", help="Extracted Yleaf data root for optional parity."
    )
    group.addoption(
        "--yleaf-parity-input", help="Original input for optional extraction parity."
    )
    group.addoption(
        "--yleaf-parity-build",
        choices=("hg19", "hg38", "t2t"),
        help="Reference build of --yleaf-parity-input.",
    )
    group.addoption(
        "--yleaf-parity-ref", help="Matching FASTA for CRAM/VCF extraction parity."
    )
    group.addoption(
        "--fake-data",
        action="store_true",
        help="Run the E2E suites against generated synthetic data even when "
        "input_path/reference_fasta are configured.",
    )
    group.addoption(
        "--full-data",
        action="store_true",
        help="Run real-data microarray checks over the whole genome instead of chr1.",
    )
    group.addoption("--real-input", help="Real BAM/CRAM input for real-data tests.")
    group.addoption("--real-vcf", help="Real VCF input for real-data smoke tests.")
    group.addoption(
        "--real-ref", help="Reference FASTA or library directory for real-data tests."
    )
    group.addoption(
        "--real-targets", help="Microarray *.targets.tab.gz for real-data tests."
    )
    group.addoption("--real-fastq-r1", help="Real FASTQ R1 for alignment smoke tests.")
    group.addoption("--real-fastq-r2", help="Real FASTQ R2 for alignment smoke tests.")
    group.addoption("--real-region", help="Region override for real-data smoke tests.")
    group.addoption(
        "--pet-species", default="dog", help="Species for the real pet-align test."
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    tier = config.getoption("--ci-tier")
    shard = config.getoption("--ci-shard")
    if tier == "all" and shard is None:
        return
    from scripts.ci_test_tiers import module_shard, shared_fake_data, test_tier

    selected: list[pytest.Item] = []
    deselected: list[pytest.Item] = []
    for item in items:
        keep = tier == "all" or test_tier(str(item.path)) == tier
        if shard is not None and keep:
            index, count = shard
            group = "shared-smoke" if shared_fake_data(item.path) else str(item.path)
            keep = module_shard(group, count) == index
        (selected if keep else deselected).append(item)
    items[:] = selected
    config.hook.pytest_deselected(items=deselected)


_StateEntry = tuple[int, int, int]
_StateSnapshot = dict[str, _StateEntry]

_CHECKOUT_STATE = repo_root() / "state"
_CHECKOUT_STATE_SNAPSHOT = pytest.StashKey[_StateSnapshot]()


def _snapshot_state(root: Path) -> _StateSnapshot:
    """Snapshot relative paths under ``root`` with (entry type, mtime_ns, size)."""
    try:
        root_stat = root.lstat()
    except FileNotFoundError:
        return {}
    entries: _StateSnapshot = {
        ".": (stat.S_IFMT(root_stat.st_mode), root_stat.st_mtime_ns, root_stat.st_size)
    }
    if not stat.S_ISDIR(root_stat.st_mode):
        return entries

    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        current, prefix = stack.pop()
        try:
            with os.scandir(current) as children:
                entries_list = list(children)
        except (FileNotFoundError, PermissionError):
            continue
        for child in entries_list:
            rel = f"{prefix}/{child.name}" if prefix else child.name
            try:
                child_stat = child.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            entries[rel] = (
                stat.S_IFMT(child_stat.st_mode),
                child_stat.st_mtime_ns,
                child_stat.st_size,
            )
            if stat.S_ISDIR(child_stat.st_mode):
                stack.append((Path(child.path), rel))
    return entries


def _state_changes(before: _StateSnapshot, after: _StateSnapshot) -> list[str]:
    """Return relative paths that are new or modified in ``after``."""
    changed = sorted(rel for rel, meta in after.items() if before.get(rel) != meta)
    children = [rel for rel in changed if rel != "."]
    return children or changed


# Repository scans (import graph, test inputs) shared by workers and sessions.
_REPO_SCANS = repo_root() / "out" / "test-fixtures" / "repo-scan"
_REPO_SCAN_WARMUP = pytest.StashKey["subprocess.Popen[bytes]"]()


def _start_repo_scan_warmup(config: pytest.Config) -> None:
    """Under xdist, scan the checkout once while the workers collect, so that
    no worker's first CI-policy test builds it. Only for whole-folder runs:
    a run of named modules may not scan the repository at all."""
    if not config.getoption("numprocesses", None) or not any(
        Path(config.invocation_params.dir, arg.split("::")[0]).is_dir()
        for arg in config.args
    ):
        return
    config.stash[_REPO_SCAN_WARMUP] = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "scripts.ci_scan_cache",
            str(_REPO_SCANS),
            str(repo_root()),
        ],
        cwd=repo_root(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session: pytest.Session) -> None:
    """Initialize real/session test defaults explicitly, not during config import."""
    from scripts import ci_scan_cache

    ci_scan_cache.DIRECTORY = _REPO_SCANS
    if not hasattr(session.config, "workerinput"):
        if sys.platform == "darwin":
            sweep_unwritten_openmp_registrations(Path("/private/tmp"))
        session.config.stash[_CHECKOUT_STATE_SNAPSHOT] = _snapshot_state(
            _CHECKOUT_STATE
        )
        _start_repo_scan_warmup(session.config)
    reload_settings()


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    """Fail the run if a test recorded a run in the checkout's state/."""
    warmup = session.config.stash.get(_REPO_SCAN_WARMUP, None)
    if warmup is not None and warmup.poll() is None:
        warmup.kill()
        warmup.wait()
    before = session.config.stash.get(_CHECKOUT_STATE_SNAPSHOT, None)
    if before is None:
        return
    changes = _state_changes(before, _snapshot_state(_CHECKOUT_STATE))
    if changes:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        shown = ", ".join(changes[:10])
        if len(changes) > 10:
            shown += f" (+{len(changes) - 10} more)"
        print(
            f"\nA test wrote {_CHECKOUT_STATE} ({shown}); "
            "point state_directory at tmp_path."
        )


_REAL_CONFIG = get_config_path()


def _isolate(
    monkeypatch: pytest.MonkeyPatch, home: Path, config_text: str = ""
) -> None:
    """Point the home/config dirs at ``home``, with ``config_text`` as its
    config.toml. Commands record the last run (and report-issue saves reports)
    in the data folder, which is this checkout; keep them in ``home``, from
    CLI subprocesses through the config and in-process also when a test
    replaces the config."""
    monkeypatch.setattr(config_module._PROCESS_CONFIG, "path", None)
    isolate_home(monkeypatch, home)
    config = get_config_path()
    config.parent.mkdir(parents=True, exist_ok=True)
    # First: a top-level key after config_text's [dev] or [y_trees.*] tables
    # would land in the last table.
    config.write_text(state_directory_setting(home) + config_text, encoding="utf-8")
    monkeypatch.setattr(
        "wgsextract_cli.core.last_run._default_state_directory",
        lambda: home / "state",
    )
    reload_settings()


@pytest.fixture(scope="session", autouse=True)
def _isolate_session_config(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    """The same isolation for module and session fixtures, which run before
    a test's own."""
    saved = dict(settings)
    with pytest.MonkeyPatch.context() as monkeypatch:
        _isolate(monkeypatch, tmp_path_factory.mktemp("session-home"))
        yield
    settings.clear()
    settings.update(saved)


_HOMES = pytest.StashKey[tuple[Path, "itertools.count[int]"]]()


def _new_home(config: pytest.Config, factory: pytest.TempPathFactory) -> Path:
    """A fresh, empty home directory. All homes share one parent and are
    numbered here: tmp_path_factory.mktemp lists the whole base temporary
    directory on each call, so a home apiece from it slowed every later test
    as they piled up (#1218). Names keep a "home" prefix: issue reports
    redact the home folder's name as the user name, and a bare number would
    redact numbers in report text."""
    if _HOMES not in config.stash:
        config.stash[_HOMES] = (factory.mktemp("homes"), itertools.count())
    parent, numbers = config.stash[_HOMES]
    home = parent / f"home{next(numbers)}"
    home.mkdir()
    return home


@pytest.fixture(autouse=True)
def _isolate_user_config(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Hide the developer's config.toml from tests and the CLI subprocesses they
    spawn by pointing the home/config dirs at a per-test home. Tests marked
    ``real_config`` get a copy of the real config.
    """
    saved = dict(settings)
    real = ""
    if request.node.get_closest_marker("real_config") is not None:
        real = (
            _REAL_CONFIG.read_text(encoding="utf-8-sig")
            if _REAL_CONFIG.is_file()
            else ""
        )
        real = "".join(
            line + "\n"
            for line in real.splitlines()
            if not line.lstrip().startswith("state_directory")
        )
    _isolate(monkeypatch, _new_home(request.config, tmp_path_factory), real)
    try:
        yield
    finally:
        settings.clear()
        settings.update(saved)


@pytest.fixture(autouse=True)
def _no_segmented_size_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """download_file asks a server for the file's size (HEAD) before a large
    download; keep tests that mock urlopen off the network. Tests of the
    segmented path call it directly."""
    from wgsextract_cli.core.ref_library import segmented

    monkeypatch.setattr(
        segmented, "ranged_revision", lambda url, cancel_event=None: None
    )


@pytest.fixture(autouse=True)
def _fresh_tool_caches(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Tool resolution is cached per process; isolate tests that mock it.

    `pixi run` exports PIXI_EXE, which pixi resolution prefers; hide it so tests
    that mock pixi lookup don't depend on how the test runner was launched.
    """
    monkeypatch.delenv("PIXI_EXE", raising=False)
    clear_tool_caches()
    yield
    clear_tool_caches()


@pytest.fixture(autouse=True)
def _restore_signal_handlers() -> Iterator[None]:
    """Tests that run the CLI's entry point install its SIGINT/SIGTERM
    handlers (exit 128+N); put Python's back so a later test sees Ctrl-C as
    KeyboardInterrupt whatever ran before it on the same worker."""
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


@pytest.fixture(scope="session")
def packaged_templates() -> Iterator[Context]:
    """Reuse packaged microarray template IDs across modules and workers."""
    from tests.microarray_template_cache import packaged_template_context

    with packaged_template_context() as context:
        yield context


@pytest.fixture(params=[False, True], ids=["library-json", "shared-catalog"])
def shared_catalog(request: pytest.FixtureRequest) -> bool:
    """Run a library server test both with people kept in library.json (no My
    Genomes root) and in the shared genome-config.toml catalogs, as
    `wgsextract serve` runs it."""
    return bool(request.param)


@pytest.fixture
def short_tmp_path() -> Iterator[Path]:
    """A temporary folder with a short absolute path, for paths built up to a
    fixed length (Windows' 175-UTF-16-unit library budget): pytest's
    ``tmp_path`` can be longer than that alone, as under a worktree's
    certification basetemp. Uses the system temp folder, else ``/tmp`` when
    that is too deep; fails, rather than skips, if neither is short."""
    for parent in [None, *(["/tmp"] if os.name == "posix" else [])]:
        try:
            path = Path(tempfile.mkdtemp(prefix="wgse-", dir=parent))
        except OSError:
            continue
        if utf16_len(str(path.absolute())) <= 120:
            yield path
            shutil.rmtree(path, ignore_errors=True)
            return
        shutil.rmtree(path, ignore_errors=True)
    pytest.fail(
        f"{tempfile.gettempdir()} is too long to build 175-character paths "
        "under; point TMPDIR (TEMP on Windows) at a shorter folder."
    )


@pytest.fixture
def ram(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Set this computer's RAM: ``ram(total, available=total)`` in bytes, as
    psutil reports it, with no Linux cgroup cap below it (the test runner's
    own cgroup can be capped)."""
    import psutil

    from wgsextract_cli.core.alignment import memory as alignment_memory

    def set_ram(total: int, available: int | None = None) -> None:
        memory = psutil.virtual_memory()._replace(
            total=total, available=total if available is None else available
        )
        monkeypatch.setattr(psutil, "virtual_memory", lambda: memory)
        monkeypatch.setattr(alignment_memory, "_cgroup_available_memory", lambda: None)
        monkeypatch.setattr(alignment_memory, "_cgroup_limits", lambda: [])

    return set_ram


@pytest.fixture
def open_stdin() -> Iterator[None]:
    """Our stdin is an open pipe with nothing in it, like a terminal."""
    read, write = os.pipe()
    saved = os.dup(0)
    os.dup2(read, 0)
    yield
    os.dup2(saved, 0)
    for fd in (read, write, saved):
        os.close(fd)


@pytest.fixture
def fake_aadr_download(monkeypatch: pytest.MonkeyPatch) -> bytes:
    """Serve a stand-in AADR v66.p1 bundle (HO, 1240K, 2M) instead of fetching it;
    returns the compressed 2M panel bytes."""
    import gzip
    import hashlib
    import io
    import tarfile

    from wgsextract_cli.core import aadr_resources

    ho_bytes = gzip.compress(b"# AADR\nrs1\t1\t0.01\t100\tA\tG\t1\n")
    two_m_bytes = gzip.compress(b"rs1 1 0.001 100 A G\n")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, payload in (
            (f"aadr/{aadr_resources.AADR_HO_1240K_FILENAME}", ho_bytes),
            (f"aadr/{aadr_resources.AADR_2M_GZ_FILENAME}", two_m_bytes),
            (f"aadr/{aadr_resources.AADR_README_FILENAME}", b"CC0\n"),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    archive_bytes = buf.getvalue()
    monkeypatch.setattr(
        aadr_resources,
        "AADR_ARCHIVE_SHA256",
        hashlib.sha256(archive_bytes).hexdigest(),
    )
    monkeypatch.setattr(
        aadr_resources,
        "AADR_HO_1240K_SHA256",
        hashlib.sha256(ho_bytes).hexdigest(),
    )
    monkeypatch.setattr(
        aadr_resources,
        "AADR_2M_GZ_SHA256",
        hashlib.sha256(two_m_bytes).hexdigest(),
    )

    def fetch(url: str, dest: str, **kwargs: Any) -> bool:
        Path(dest).write_bytes(archive_bytes)
        return True

    monkeypatch.setattr(aadr_resources, "download_file", fetch)
    return two_m_bytes
