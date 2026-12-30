import itertools
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests import macos_spawn
from tests.fat_volume import exfat_mount as exfat_mount
from tests.fat_volume import exfat_volume as exfat_volume
from tests.home_isolation import (
    StateSnapshot,
    external_state_owner_dirs,
    isolate_home,
    merged_real_config_text,
    partition_external_state_changes,
    snapshot_state,
    snapshot_targets,
    state_changes,
    state_directory_setting,
    target_write_violations,
)
from tests.import_isolation import rebind_captured_imports
from tests.macos_openmp import sweep_unwritten_openmp_registrations
from tests.path_budget import utf16_len
from tests.process_memory import release_module_caches, release_product_data
from tests.timeout_guard import (
    DEFAULT_TEST_TIMEOUT_SECONDS,
    cancel_active_timeouts,
    configure_stderr_fd,
    enforce_item_phase_timeout,
    parse_test_timeout,
    unconfigure_stderr_fd,
)
from wgsextract_cli.core import config as config_module
from wgsextract_cli.core import download_progress
from wgsextract_cli.core.config import get_config_path, reload_settings, settings
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.dev_download_cache import wgsextract_cache_root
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


def _parse_ci_shard(value: str) -> tuple[int, int] | None:
    if value == "all":
        return None
    index, sep, count = value.partition("/")
    if not sep or not index.isascii() or not count.isascii():
        raise ValueError("expected an index/count shard or 'all'")
    if not index.isdecimal() or not count.isdecimal() or int(index) >= int(count):
        raise ValueError("expected 0 <= shard index < shard count")
    return int(index), int(count)


_AUTO_WORKERS = pytest.StashKey[bool]()


@pytest.hookimpl(optionalhook=True, wrapper=True)
def pytest_xdist_auto_num_workers(config: pytest.Config) -> Generator[None, int, int]:
    from tests.worker_resources import (
        available_test_memory,
        leased_test_memory,
        load_worker_limit,
        memory_worker_limit,
    )

    cores = yield
    available = available_test_memory()
    override = os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS")
    leased = leased_test_memory(os.environ)
    if leased is not None:
        available = min(available, leased)
    elif override is not None:
        try:
            int(override)
        except ValueError:
            pass  # xdist diagnoses invalid values and chooses its normal default.
        else:
            return cores
    config.stash[_AUTO_WORKERS] = True
    return load_worker_limit(min(cores, memory_worker_limit(available)), os.environ)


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
        "--warm-repo-scans",
        action="store_true",
        help="Warm content-keyed repository scans during whole-folder collection.",
    )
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
        "--pet-species",
        default="dog",
        help="Species for the real non-human reads align test.",
    )
    group.addoption(
        "--test-timeout",
        type=parse_test_timeout,
        default=DEFAULT_TEST_TIMEOUT_SECONDS,
        help="Per-test timeout in seconds (0 disables it; default: 420).",
    )
    group.addoption(
        "--real-stand-ins",
        action="store_true",
        default=False,
        help="Disable in-process caller/DV stand-in interception and run real subprocess stand-in scripts.",
    )


_TOOL_AVAILABILITY_CACHE = pytest.StashKey[dict[str, bool]]()


def _check_needs_tools(item: pytest.Item) -> None:
    """Lazily resolve ``@needs_tools(...)`` once per tool per pytest session."""
    markers = list(item.iter_markers("needs_tools"))
    if not markers:
        return
    cache = item.session.config.stash.setdefault(_TOOL_AVAILABILITY_CACHE, {})
    missing: list[str] = []
    for mark in markers:
        for tool in mark.args:
            name = str(tool)
            from wgsextract_cli.core.native_support import tool_unsupported_reason

            if reason := tool_unsupported_reason(name):
                pytest.skip(reason)
            if name not in cache:
                from wgsextract_cli.core.dependencies import get_tool_path

                cache[name] = bool(get_tool_path(name))
            if not cache[name] and name not in missing:
                missing.append(name)
    if missing:
        pytest.skip(f"{'/'.join(missing)} missing")


def pytest_configure(config: pytest.Config) -> None:
    configure_stderr_fd(config)
    macos_spawn.install()
    workers = config.getoption("numprocesses", None)
    if not hasattr(config, "workerinput") and isinstance(workers, int) and workers > 0:
        from tests.worker_resources import (
            CONTROLLER_BYTES,
            GIB,
            WORKER_BYTES,
            available_test_memory,
        )

        maximum = config.getoption("maxprocesses", None)
        selected = min(workers, maximum) if maximum else workers
        automatic = config.stash.get(_AUTO_WORKERS, False)
        mode = "automatic" if automatic else "explicit"
        print(f"pytest workers: {selected} ({mode})", file=sys.stderr)
        available = available_test_memory()
        needed = CONTROLLER_BYTES + selected * WORKER_BYTES
        if not automatic and needed > available:
            noun, verb = ("worker", "needs") if selected == 1 else ("workers", "need")
            print(
                f"Warning: {selected} explicit pytest {noun} {verb} about {needed / GIB:.2f} GiB; "
                f"{available / GIB:.2f} GiB is available. Keeping the override; "
                "use -n auto for memory-aware worker selection.",
                file=sys.stderr,
            )
    from tests.fakes.in_process_callers import set_real_stand_ins

    set_real_stand_ins(bool(config.getoption("--real-stand-ins", False)))


def pytest_unconfigure(config: pytest.Config) -> None:
    from tests.fakes.in_process_callers import set_real_stand_ins

    set_real_stand_ins(False)
    macos_spawn.uninstall()
    unconfigure_stderr_fd(config)


class _WorkerReports:
    def __init__(self, stats: dict[str, list[Any]]) -> None:
        self._stats = stats

    @pytest.hookimpl(trylast=True)
    def pytest_runtest_logreport(self) -> None:
        self._stats.clear()


def _drop_worker_reports(config: pytest.Config) -> None:
    """xdist workers send each report to the controller, which prints them. The
    worker's own silent terminal reporter would also keep every one, with its
    captured output, until the run ends (#2977)."""
    if reporter := config.pluginmanager.get_plugin("terminalreporter"):
        config.pluginmanager.register(_WorkerReports(reporter.stats))


@pytest.hookimpl(tryfirst=True)
def pytest_enter_pdb() -> None:
    """Disarm per-test timeout guards before entering an interactive debugger."""
    cancel_active_timeouts()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item: pytest.Item) -> Iterator[None]:
    _check_needs_tools(item)
    with enforce_item_phase_timeout(item, phase="setup"):
        yield


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Iterator[None]:
    with enforce_item_phase_timeout(item, phase="call"):
        yield


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Iterator[None]:
    with enforce_item_phase_timeout(item, phase="teardown"):
        yield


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


_snapshot_state = snapshot_state
_state_changes = state_changes
_CHECKOUT_STATE = repo_root() / "state"
_CHECKOUT_STATE_SNAPSHOT = pytest.StashKey[StateSnapshot]()
_CHECKOUT_STATE_EXTERNAL_OWNERS = pytest.StashKey[tuple[str, ...]]()
_REAL_CONFIG_TARGETS: tuple[Path, ...] = tuple(
    dict.fromkeys(
        [
            *(path.parent for path in config_module.legacy_config_paths()),
            config_module.workspace_config_path(),
        ]
    )
)
_REAL_CONFIG_INITIAL_SNAPSHOT = snapshot_targets(_REAL_CONFIG_TARGETS)


# Repository scans (import graph, test inputs) shared by workers, sessions and
# worktrees.
_REPO_SCANS = wgsextract_cache_root() / "repo-scan"
_REPO_SCAN_WARMUP = pytest.StashKey["subprocess.Popen[bytes]"]()


def _start_repo_scan_warmup(config: pytest.Config, scans: Path) -> None:
    """Scan the checkout once during collection, so that no worker's first
    CI-policy test builds it. Queue collection can opt in
    before its named-module smoke run. Only for whole-folder runs: a run of
    named modules may not scan the repository at all."""
    if not (
        config.getoption("numprocesses", None)
        or config.getoption("warm_repo_scans", False)
    ) or not any(
        Path(config.invocation_params.dir, arg.split("::")[0]).is_dir()
        for arg in config.args
    ):
        return
    config.stash[_REPO_SCAN_WARMUP] = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "scripts.ci_scan_cache",
            str(scans),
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

    scans = ci_scan_cache.shared_directory(
        _REPO_SCANS, repo_root() / "out" / "test-fixtures" / "repo-scan"
    )
    ci_scan_cache.DIRECTORY = scans
    if not hasattr(session.config, "workerinput"):
        if sys.platform == "darwin":
            sweep_unwritten_openmp_registrations(Path("/private/tmp"))
        session.config.stash[_CHECKOUT_STATE_SNAPSHOT] = snapshot_state(_CHECKOUT_STATE)
        session.config.stash[_CHECKOUT_STATE_EXTERNAL_OWNERS] = (
            external_state_owner_dirs(_CHECKOUT_STATE)
        )
        ci_scan_cache.sweep(_REPO_SCANS)
        _start_repo_scan_warmup(session.config, scans)
    else:
        _drop_worker_reports(session.config)
    reload_settings()


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    """Fail the run if a test wrote the checkout's state/ or real user config."""
    warmup = session.config.stash.get(_REPO_SCAN_WARMUP, None)
    if warmup is not None:
        code = warmup.poll()
        if code is None:
            warmup.kill()
            warmup.wait()
            status = "stopped"
        else:
            status = "finished" if code == 0 else f"failed (exit {code})"
        print(f"\nRepository scan warmer: {status}", flush=True)
    before = session.config.stash.get(_CHECKOUT_STATE_SNAPSHOT, None)
    if before is None:
        return
    changes = state_changes(before, snapshot_state(_CHECKOUT_STATE))
    if changes:
        owned_dirs = session.config.stash.get(_CHECKOUT_STATE_EXTERNAL_OWNERS, ())
        owned_changes, unowned_changes = partition_external_state_changes(
            changes, owned_dirs
        )
        if owned_changes:
            shown_owned = ", ".join(owned_changes[:10])
            if len(owned_changes) > 10:
                shown_owned += f" (+{len(owned_changes) - 10} more)"
            print(
                f"\nNote: {_CHECKOUT_STATE} changed inside an externally locked "
                f"subtree ({shown_owned}); skipping checkout-state failure for those paths."
            )
        if unowned_changes:
            shown = ", ".join(unowned_changes[:10])
            if len(unowned_changes) > 10:
                shown += f" (+{len(unowned_changes) - 10} more)"
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
            print(
                f"\nA test wrote {_CHECKOUT_STATE} ({shown}); "
                "point state_directory at tmp_path."
            )
    config_violations = target_write_violations(_REAL_CONFIG_INITIAL_SNAPSHOT)
    if config_violations:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        shown = ", ".join(config_violations[:10])
        if len(config_violations) > 10:
            shown += f" (+{len(config_violations) - 10} more)"
        print(
            f"\nA test wrote to the real user config directory ({shown}); "
            "keep HOME/XDG_CONFIG_HOME isolated or pass --config."
        )


_REAL_HOME = Path.home()
_REAL_CONFIG_LAYERS: tuple[Path, ...] = tuple(
    path for path in config_module.config_layer_paths() if path.is_file()
)


@pytest.fixture(scope="session")
def real_e2e_inputs() -> tuple[str | None, str | None]:
    """Read only the E2E input selection from the pre-isolation config layers."""
    import tomllib

    real = tomllib.loads(
        merged_real_config_text(_REAL_CONFIG_LAYERS, real_home=_REAL_HOME)
    )
    ref, reads = real.get("reference_fasta"), real.get("input_path")
    return (
        ref if isinstance(ref, str) else None,
        reads if isinstance(reads, str) else None,
    )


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


@pytest.fixture(scope="module", autouse=True)
def _release_module_caches(request: pytest.FixtureRequest) -> Iterator[None]:
    imported = frozenset(sys.modules)
    yield
    # Set up before the file's own fixtures, so its fakes are undone by now.
    rebind_captured_imports(imported)
    release_module_caches(request.module)
    release_product_data()
    # Do not import microarray helpers for tests that never use them. Resetting
    # a module's ContextVar leaves these sets in the session-owned context.
    if "tests.microarray_template_cache" in sys.modules:
        from tests.microarray_template_cache import (
            release_packaged_template_materializations,
        )

        release_packaged_template_materializations(request.session)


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
        real = merged_real_config_text(_REAL_CONFIG_LAYERS, real_home=_REAL_HOME)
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
    segmented path enable download_progress.SEGMENTED_SIZE_PROBES_ENABLED."""
    monkeypatch.setattr(download_progress, "SEGMENTED_SIZE_PROBES_ENABLED", False)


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
def reference_memory_capacity(ram: Callable[..., None]) -> None:
    """Tiny reference workflows test output, not this computer's RAM: neither
    its size nor what other programs or a container's cap leave free."""
    ram(16 * 1024**3)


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


@pytest.fixture(scope="session", autouse=True)
def native_python_tool_cache(tmp_path_factory: pytest.TempPathFactory) -> None:
    from tests.native_launcher_session import (
        HOST_IS_WINDOWS_ARM64,
        configure_native_python_launcher,
    )

    if HOST_IS_WINDOWS_ARM64:
        from tests.vep_pgs_helpers import shared_basetemp_cache

        configure_native_python_launcher(
            shared_basetemp_cache(tmp_path_factory, "native-python-launcher")
        )
