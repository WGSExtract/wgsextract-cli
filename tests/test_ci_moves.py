"""Real Git diffs exercise the narrow pure-move CI path (#1045)."""

from __future__ import annotations

import atexit
import functools
import io
import json
import multiprocessing
import os
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from scripts import (
    ci_changes,
    ci_moves,
    ci_scan_cache,
    ci_select_tests,
    ci_test_dependencies,
)
from scripts.ci_changes import queue_windows_required, routes
from scripts.ci_moves import select_moves
from scripts.ci_select_tests import _SCANNER, ImportGraph, _scan_files, select_tests
from scripts.ci_test_dependencies import ROOT
from tests.test_ci_selection import repository
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.core.file_lock import build_lock

CI_POLICY = True

_TEMPLATE_ROOT: tempfile.TemporaryDirectory[str] | None = None
_SHARED_CACHE_DIR: Path | None = None
_INIT_TEMPLATE: Path | None = None
_DEFAULT_MOVED_TEMPLATE: tuple[Path, str] | None = None


def _remove_tree_if_present(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass


def _template_root() -> Path:
    global _TEMPLATE_ROOT
    if _TEMPLATE_ROOT is None:
        _TEMPLATE_ROOT = tempfile.TemporaryDirectory(prefix="wgse-ci-moves-")
        atexit.register(_TEMPLATE_ROOT.cleanup)
    return Path(_TEMPLATE_ROOT.name)


def _isolate_ci_caches(mp: pytest.MonkeyPatch) -> None:
    """Replace process-global CI scanner caches for the duration of ``mp``."""

    def _fresh_cache(fn: Any) -> Any:
        return functools.lru_cache(maxsize=None)(fn.__wrapped__)

    fresh_marked = _fresh_cache(ci_test_dependencies.marked_test_modules)
    fresh_inputs = _fresh_cache(ci_test_dependencies.test_inputs)
    fresh_graph = _fresh_cache(ci_select_tests.import_graph)
    fresh_ctx = _fresh_cache(ci_select_tests.selection_context)
    fresh_globs = _fresh_cache(ci_select_tests._glob_inputs)

    mp.setattr(ci_test_dependencies, "marked_test_modules", fresh_marked)
    mp.setattr(ci_select_tests, "marked_test_modules", fresh_marked)
    mp.setattr(ci_test_dependencies, "test_inputs", fresh_inputs)
    mp.setattr(ci_select_tests, "test_inputs", fresh_inputs)
    mp.setattr(ci_moves, "test_inputs", fresh_inputs)
    mp.setattr(ci_changes, "test_inputs", fresh_inputs)
    mp.setattr(ci_select_tests, "import_graph", fresh_graph)
    mp.setattr(ci_moves, "import_graph", fresh_graph)
    mp.setattr(ci_select_tests, "selection_context", fresh_ctx)
    mp.setattr(ci_moves, "selection_context", fresh_ctx)
    mp.setattr(ci_select_tests, "_glob_inputs", fresh_globs)
    mp.setattr(ci_changes, "_TEST_INPUT_INDEX", {})


def _run_router_in_process(root: Path, base: str, *args: str) -> str:
    """Run ``scripts.ci_changes.main`` in-process against synthetic ``root``."""
    argv = [
        str(root / "scripts" / "ci_changes.py"),
        "--base",
        base,
        "--head",
        "HEAD",
        *args,
    ]
    stdout_buf = io.StringIO()
    with pytest.MonkeyPatch.context() as mp:
        mp.chdir(root)
        mp.setattr(sys, "argv", argv)
        _isolate_ci_caches(mp)
        for name in (
            "ci_path",
            "ci_policy_tests",
            "ci_test_targets",
            "docs_test_targets",
            "documentation_targets",
            "os_selection",
            "package_smoke_required",
            "queue_test_targets",
            "ready_optional_tests",
            "ready_test_selection",
            "repository_guard_targets",
            "routed_suites",
            "routes",
            "select_moves",
            "select_tests",
            "structural_test_targets",
        ):
            orig = getattr(ci_changes, name)
            mp.setattr(ci_changes, name, functools.partial(orig, repository=root))
        try:
            with redirect_stdout(stdout_buf):
                ci_changes.main()
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            if code != 0:
                raise subprocess.CalledProcessError(code, argv) from None
    return stdout_buf.getvalue()


@pytest.fixture(scope="module", autouse=True)
def _shared_move_templates(tmp_path_factory: pytest.TempPathFactory) -> None:
    global _SHARED_CACHE_DIR, _INIT_TEMPLATE, _DEFAULT_MOVED_TEMPLATE
    _SHARED_CACHE_DIR = shared_basetemp_cache(tmp_path_factory, "ci-moves")
    _INIT_TEMPLATE = None
    _DEFAULT_MOVED_TEMPLATE = None


def _warm_test_inputs_chunk_worker(
    root_str: str,
    top_names: tuple[str, ...],
    test_paths: list[str],
) -> tuple[dict[str, list[str]], dict[str, bool]]:
    root = Path(root_str)
    top = frozenset(top_names)
    sources = {Path(path): Path(path).read_bytes() for path in test_paths}
    probes: dict[str, bool] = {}

    def answer(query: str) -> bool:
        return ci_test_dependencies._probe(root, top, query)

    recorded = ci_test_dependencies._RecordedTopDirectories(top, probes)
    found = ci_test_dependencies._scan_test_inputs(
        root, recorded, sources, probes, answer
    )
    return {path: sorted(readers) for path, readers in found.items()}, probes


def _warm_file_scans_worker(cache_dir: str, items: list[tuple[str, str]]) -> None:
    ci_scan_cache.DIRECTORY = Path(cache_dir)
    _scan_files({name: Path(path) for name, path in items})


def _warm_real_repo_scan_cache(root: Path) -> None:
    """Populate cold ``ci_scan_cache`` entries in parallel across worker processes."""
    cache_dir = ci_scan_cache.DIRECTORY
    if cache_dir is None:
        return
    resolved = root.resolve()
    files = ImportGraph.checkout_files(resolved)
    scan_dir = cache_dir / "file-scans"
    existing_scans = (
        {entry.name for entry in os.scandir(scan_dir)} if scan_dir.is_dir() else set()
    )
    missing: list[tuple[int, str, str]] = []
    cached_bytes: dict[Path, bytes] = {}
    for name, file in files.items():
        try:
            source = file.read_bytes()
        except OSError:
            continue
        cached_bytes[file] = source
        package = b"1" if file.name == "__init__.py" else b"0"
        key = ci_scan_cache.digest(_SCANNER, name.encode(), package, source)
        if f"{key}.json" not in existing_scans:
            missing.append((len(source), name, str(file)))

    top = frozenset(child.name for child in resolved.iterdir() if child.is_dir())
    tests = sorted((resolved / "tests").rglob("*.py"))
    test_sources = {
        test: cached_bytes[test] if test in cached_bytes else test.read_bytes()
        for test in tests
    }
    inputs_key = ci_scan_cache.digest(
        Path(ci_test_dependencies.__file__).read_bytes(),
        sys.version.encode(),
        *(
            part
            for test, source in test_sources.items()
            for part in (test.relative_to(resolved).as_posix().encode(), source)
        ),
    )
    need_inputs = not (cache_dir / "test-inputs" / f"{inputs_key}.json").is_file()
    if len(missing) <= 100 and not need_inputs:
        return

    workers = min(8, os.cpu_count() or 1)
    # Keep each chunk <= ci_scan_cache._LOCKED_BUILD (100) so workers populate
    # independent file-scan entries concurrently without serializing on one lock,
    # and balance chunks by byte size (LPT) to avoid large-file straggler tails.
    chunk_size = 40
    file_chunks: list[list[tuple[str, str]]] = []
    if missing:
        missing.sort(reverse=True)
        num_chunks = max(1, (len(missing) + chunk_size - 1) // chunk_size)
        buckets: list[list[tuple[str, str]]] = [[] for _ in range(num_chunks)]
        bucket_sizes = [0] * num_chunks
        for size, name, path in missing:
            idx = min(
                range(num_chunks),
                key=lambda i: (len(buckets[i]) >= chunk_size, bucket_sizes[i]),
            )
            buckets[idx].append((name, path))
            bucket_sizes[idx] += size
        file_chunks = [bucket for bucket in buckets if bucket]

    test_chunks: list[list[str]] = []
    if need_inputs:
        sized_tests = sorted(
            ((len(src), str(test)) for test, src in test_sources.items()),
            reverse=True,
        )
        test_buckets: list[list[str]] = [[] for _ in range(workers)]
        test_sizes = [0] * workers
        for size, path in sized_tests:
            idx = min(range(workers), key=lambda i: test_sizes[i])
            test_buckets[idx].append(path)
            test_sizes[idx] += size
        test_chunks = [bucket for bucket in test_buckets if bucket]

    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=workers, mp_context=context) as pool:
        scan_futures = [
            pool.submit(_warm_file_scans_worker, str(cache_dir), chunk)
            for chunk in file_chunks
        ]
        input_futures = [
            pool.submit(
                _warm_test_inputs_chunk_worker, str(resolved), tuple(top), chunk
            )
            for chunk in test_chunks
        ]
        for scan_future in scan_futures:
            scan_future.result()
        if input_futures:
            merged_refs: defaultdict[str, set[str]] = defaultdict(set)
            merged_probes: dict[str, bool] = {}
            for input_future in input_futures:
                chunk_refs, chunk_probes = input_future.result()
                for rel, readers in chunk_refs.items():
                    merged_refs[rel].update(readers)
                merged_probes.update(chunk_probes)

            def answer(query: str) -> bool:
                return ci_test_dependencies._probe(resolved, top, query)

            ci_scan_cache.validated(
                "test-inputs",
                inputs_key,
                lambda: (
                    {path: sorted(readers) for path, readers in merged_refs.items()},
                    merged_probes,
                ),
                answer,
            )


def test_1045_whole_tree_scanners_do_not_disable_real_repository_moves(
    tmp_path: Path,
) -> None:
    root = tmp_path / "checkout"
    subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "clone",
            "--shared",
            "--quiet",
            "--no-tags",
            "--single-branch",
            "--config",
            "core.longpaths=true",
            "--config",
            "gc.auto=0",
            "--config",
            "maintenance.auto=false",
            str(ROOT),
            str(root),
        ],
        check=True,
    )
    registration = root / "src" / "wgsextract_cli" / "cli" / "registration"
    probe = registration / ("ci_move_probe" + ".py")
    target = registration / ("ci_move_relocated" + ".py")
    # Keep the real registry intact: removing a registered handler without
    # updating its lazy target correctly falls back for a different reason.
    shutil.copyfile(registration / ("pet" + ".py"), probe)
    git(root, "add", "--", str(probe))
    git(
        root,
        "-c",
        "user.email=test@example.com",
        "-c",
        "user.name=CI test",
        "commit",
        "-qm",
        "real source tree with unreferenced handler",
    )
    base = git(root, "rev-parse", "HEAD")
    git(root, "mv", str(probe), str(target))
    git(
        root,
        "-c",
        "user.email=test@example.com",
        "-c",
        "user.name=CI test",
        "commit",
        "-qm",
        "byte-identical handler move",
    )

    _warm_real_repo_scan_cache(root)
    selected = select_moves(base, "HEAD", repository=root)

    assert selected is not None
    assert "wgsextract_cli.cli.registration.ci_move_relocated" in selected.modules
    assert "tests/test_subprocess_text.py" in selected.tests
    assert "tests/test_text_newlines.py" in selected.tests
    assert "tests/test_import_layers.py" in selected.tests
    assert "tests/test_command_renames.py" in selected.tests
    assert len(selected.tests) < len(list((root / "tests").rglob("test_*.py")))


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "gc.auto=0",
            "-c",
            "maintenance.auto=false",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=root,
        text=True,
        encoding="utf-8",
    ).strip()


def _init_template() -> Path:
    global _INIT_TEMPLATE
    if _INIT_TEMPLATE is not None and _INIT_TEMPLATE.is_dir():
        return _INIT_TEMPLATE
    cache_dir = _SHARED_CACHE_DIR if _SHARED_CACHE_DIR is not None else _template_root()
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / "init"
    ready = target / ".ready"
    repo_dir = target / "repo"
    if ready.is_file() and repo_dir.is_dir():
        _INIT_TEMPLATE = repo_dir
        return repo_dir
    with build_lock(str(target) + ".lock"):
        if ready.is_file() and repo_dir.is_dir():
            _INIT_TEMPLATE = repo_dir
            return repo_dir
        staging = cache_dir / f"init-staging.{os.getpid()}"
        _remove_tree_if_present(staging)
        template = staging / "repo"
        template.mkdir(parents=True)
        try:
            git(template, "init", "-q")
            git(template, "config", "user.email", "test@example.com")
            git(template, "config", "user.name", "CI test")
            git(template, "config", "gc.auto", "0")
            git(template, "config", "maintenance.auto", "false")
            _remove_tree_if_present(target)
            staging.rename(target)
            tmp_ready = target / f".ready.{os.getpid()}.tmp"
            tmp_ready.write_text("ok\n", encoding="utf-8")
            tmp_ready.replace(ready)
            _INIT_TEMPLATE = repo_dir
            return repo_dir
        finally:
            _remove_tree_if_present(staging)


def _default_moved_template() -> tuple[Path, str]:
    global _DEFAULT_MOVED_TEMPLATE
    if _DEFAULT_MOVED_TEMPLATE is not None and _DEFAULT_MOVED_TEMPLATE[0].is_dir():
        return _DEFAULT_MOVED_TEMPLATE
    cache_dir = _SHARED_CACHE_DIR if _SHARED_CACHE_DIR is not None else _template_root()
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / "default-moved"
    ready = target / ".ready"
    sha_file = target / "base_sha.txt"
    repo_dir = target / "repo"
    if ready.is_file() and sha_file.is_file() and repo_dir.is_dir():
        _DEFAULT_MOVED_TEMPLATE = (
            repo_dir,
            sha_file.read_text(encoding="utf-8").strip(),
        )
        return _DEFAULT_MOVED_TEMPLATE
    init_src = _init_template()
    with build_lock(str(target) + ".lock"):
        if ready.is_file() and sha_file.is_file() and repo_dir.is_dir():
            _DEFAULT_MOVED_TEMPLATE = (
                repo_dir,
                sha_file.read_text(encoding="utf-8").strip(),
            )
            return _DEFAULT_MOVED_TEMPLATE
        staging = cache_dir / f"default-moved-staging.{os.getpid()}"
        _remove_tree_if_present(staging)
        template = staging / "repo"
        staging.mkdir(parents=True)
        try:
            shutil.copytree(init_src, template, ignore=shutil.ignore_patterns("*.lock"))
            repository(
                template,
                {
                    "src/wgsextract_cli/core/old.py": "VALUE = 1\n",
                    "src/wgsextract_cli/core/reader.py": "from .old import VALUE\n",
                    "tests/test_reader.py": "from wgsextract_cli.core.reader import VALUE\n",
                    "tests/test_other.py": "import json\n",
                },
            )
            git(template, "add", ".")
            git(template, "commit", "-qm", "base")
            base = git(template, "rev-parse", "HEAD")
            git(
                template,
                "mv",
                "src/wgsextract_cli/core/old.py",
                "src/wgsextract_cli/core/new.py",
            )
            (template / "src/wgsextract_cli/core/reader.py").write_text(
                "from .new import VALUE\n", encoding="utf-8"
            )
            (staging / "base_sha.txt").write_text(base + "\n", encoding="utf-8")
            _remove_tree_if_present(target)
            staging.rename(target)
            tmp_ready = target / f".ready.{os.getpid()}.tmp"
            tmp_ready.write_text("ok\n", encoding="utf-8")
            tmp_ready.replace(ready)
            _DEFAULT_MOVED_TEMPLATE = (repo_dir, base)
            return _DEFAULT_MOVED_TEMPLATE
        finally:
            _remove_tree_if_present(staging)


def moved_repository(
    root: Path, *, body: str = "VALUE = 1\n", extra: dict[str, str] | None = None
) -> tuple[Path, str]:
    if body == "VALUE = 1\n" and not extra:
        template, base = _default_moved_template()
        shutil.copytree(template, root, dirs_exist_ok=True)
        return root, base
    shutil.copytree(_init_template(), root, dirs_exist_ok=True)
    repository(
        root,
        {
            "src/wgsextract_cli/core/old.py": body,
            "src/wgsextract_cli/core/reader.py": "from .old import VALUE\n",
            "tests/test_reader.py": "from wgsextract_cli.core.reader import VALUE\n",
            "tests/test_other.py": "import json\n",
            **(extra or {}),
        },
    )
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    base = git(root, "rev-parse", "HEAD")
    git(root, "mv", "src/wgsextract_cli/core/old.py", "src/wgsextract_cli/core/new.py")
    (root / "src/wgsextract_cli/core/reader.py").write_text(
        "from .new import VALUE\n", encoding="utf-8"
    )
    return root, base


@pytest.mark.parametrize("layer", ["core", "api"])
def test_1872_pure_move_keeps_import_guards_without_deleted_module_fallback(
    tmp_path: Path, layer: str
) -> None:
    guard = "tests/test_import_layers.py"
    root, base = moved_repository(tmp_path, extra={guard: "def test_layers(): pass\n"})
    package = root / "src" / "wgsextract_cli"
    if layer != "core":
        (package / layer).mkdir()
        git(
            root,
            "mv",
            str(package / "core" / "new.py"),
            str(package / layer / "new.py"),
        )
        (package / "core" / "reader.py").write_text(
            f"from ..{layer}.new import VALUE\n", encoding="utf-8"
        )
    git(root, "add", ".")
    git(root, "commit", "-qm", "move")
    selected = select_moves(base, "HEAD", repository=root)
    assert selected is not None
    assert selected.tests == [guard, "tests/test_reader.py"]
    assert f"wgsextract_cli.{layer}.new" in selected.modules
    assert "wgsextract_cli.core.reader" in selected.modules


def test_1045_synthetic_merge_checkout_with_the_same_tree_still_proves_moves(
    tmp_path: Path,
) -> None:
    root, base = moved_repository(tmp_path)
    git(root, "add", ".")
    git(root, "commit", "-qm", "move")
    head = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-qb", "merge-checkout", base)
    git(root, "merge", "--no-ff", "-qm", "synthetic merge", head)
    assert git(root, "rev-parse", "HEAD") != head
    selected = select_moves(base, head, repository=root)
    assert selected is not None
    assert selected.tests == ["tests/test_reader.py"]


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("src/wgsextract_cli/core/reader.py", "from .new import VALUE\nVALUE += 1\n"),
        ("src/wgsextract_cli/core/new.py", "VALUE = 2\n"),
        ("src/wgsextract_cli/core/reader.py", "def broken(\n"),
        ("pixi.toml", "[workspace]\n"),
        ("tests/test_reader.py", "assert False\n"),
    ],
)
def test_1045_uncertain_or_behavior_changing_moves_keep_normal_selection(
    tmp_path: Path, path: str, text: str
) -> None:
    root, base = moved_repository(tmp_path)
    (root / path).write_text(text, encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "not a pure move")
    assert select_moves(base, "HEAD", repository=root) is None


def test_1045_import_only_change_without_a_move_keeps_normal_selection(
    tmp_path: Path,
) -> None:
    root, base = moved_repository(tmp_path)
    git(root, "mv", "src/wgsextract_cli/core/new.py", "src/wgsextract_cli/core/old.py")
    git(root, "add", ".")
    git(root, "commit", "-qm", "imports only")
    assert select_moves(base, "HEAD", repository=root) is None


@pytest.mark.parametrize("docs_only", [True, False])
def test_1045_queue_smokes_windows_for_code_but_not_prose(
    tmp_path: Path, docs_only: bool
) -> None:
    root, base = moved_repository(tmp_path)
    if docs_only:
        git(
            root,
            "mv",
            "src/wgsextract_cli/core/new.py",
            "src/wgsextract_cli/core/old.py",
        )
        (root / "src/wgsextract_cli/core/reader.py").write_text(
            "from .old import VALUE\n", encoding="utf-8"
        )
        (root / "README.md").write_text("Documentation\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "queue group")
    output = _run_router_in_process(root, base, "--queue")
    selected = dict(line.split("=", 1) for line in output.splitlines())
    assert selected["windows_tests"] == "[]"
    assert selected["ubuntu_tests"] == "[]"
    assert json.loads(selected["queue_runners"]) == (
        [] if docs_only else ["ubuntu-latest", "windows-latest"]
    )
    assert selected["move_modules"] == "[]"


def test_1045_import_failure_cannot_pass_move_validation() -> None:
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/ci_check_moves.py"),
            "--modules",
            '["wgsextract_cli.missing_move_target"]',
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode != 0
    assert "ModuleNotFoundError" in result.stderr


def test_1045_root_package_reexports_are_imported_after_moves(tmp_path: Path) -> None:
    root, base = moved_repository(
        tmp_path, extra={"src/wgsextract_cli/__init__.py": ""}
    )
    (root / "src/wgsextract_cli/__init__.py").write_text(
        "from .core.new import VALUE\n", encoding="utf-8"
    )
    git(root, "add", ".")
    git(root, "commit", "-qm", "move and reexport")
    selection = select_moves(base, "HEAD", repository=root)
    assert selection is not None and "wgsextract_cli" in selection.modules
    existing_pythonpath = os.environ.get("PYTHONPATH")
    src_path = str(root / "src")
    pythonpath = (
        f"{src_path}{os.pathsep}{existing_pythonpath}"
        if existing_pythonpath
        else src_path
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import runpy, sys; runpy.run_path(sys.argv[1])['import_modules'](['wgsextract_cli'])",
            str(ROOT / "scripts/ci_check_moves.py"),
        ],
        env={**os.environ, "PYTHONPATH": pythonpath},
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "loader",
    [
        "def load():\n    from . import old\n    return old.VALUE\n",
        "def load():\n    import old\n    return old.VALUE\n",
        "from importlib import import_module\ndef load():\n    return import_module('wgsextract_cli.core.old').VALUE\n",
    ],
)
def test_1045_deferred_old_name_consumers_force_normal_selection(
    tmp_path: Path, loader: str
) -> None:
    root, base = moved_repository(
        tmp_path,
        extra={
            "src/wgsextract_cli/core/loader.py": loader,
            "tests/test_loader.py": "from wgsextract_cli.core.loader import load\ndef test_load():\n    assert load() == 1\n",
        },
    )
    git(root, "add", ".")
    git(root, "commit", "-qm", "move with unresolved consumer")
    assert select_moves(base, "HEAD", repository=root) is None


def test_1045_renamed_away_source_readers_force_normal_selection(
    tmp_path: Path,
) -> None:
    root, base = moved_repository(
        tmp_path,
        extra={
            "tests/test_source.py": "from pathlib import Path\ndef test_source():\n    assert Path('src/wgsextract_cli/core/old.py').read_text()\n"
        },
    )
    git(root, "add", ".")
    git(root, "commit", "-qm", "move with source reader")
    assert select_moves(base, "HEAD", repository=root) is None


def test_1045_whole_tree_globs_keep_scanners_without_forcing_full_fallback(
    tmp_path: Path,
) -> None:
    root, base = moved_repository(
        tmp_path,
        extra={
            "tests/test_scan.py": "from pathlib import Path\nSOURCE = Path(__file__).resolve().parents[1] / 'src'\ndef test_scan():\n    assert list(SOURCE.rglob('*.py'))\n"
        },
    )
    git(root, "add", ".")
    git(root, "commit", "-qm", "move under source scanner")

    selected = select_moves(base, "HEAD", repository=root)

    assert selected is not None
    assert "tests/test_reader.py" in selected.tests
    assert "tests/test_scan.py" in selected.tests


def test_1045_narrow_directory_glob_still_forces_normal_selection(
    tmp_path: Path,
) -> None:
    root, base = moved_repository(
        tmp_path,
        extra={
            "tests/test_scan.py": "from pathlib import Path\nSOURCE = Path(__file__).resolve().parents[1] / 'src' / 'wgsextract_cli' / 'core'\ndef test_scan():\n    assert list(SOURCE.glob('*.py'))\n"
        },
    )
    git(root, "add", ".")
    git(root, "commit", "-qm", "move under narrower scanner")

    assert select_moves(base, "HEAD", repository=root) is None


def test_1045_opaque_importer_consumers_are_not_omitted(tmp_path: Path) -> None:
    root, base = moved_repository(
        tmp_path,
        extra={
            "src/wgsextract_cli/core/loader.py": "from importlib import import_module\ndef load(name):\n    return import_module(name)\n",
            "tests/test_loader.py": "from wgsextract_cli.core.loader import load\n",
        },
    )
    git(root, "add", ".")
    git(root, "commit", "-qm", "move beside opaque importer")
    selected = select_moves(base, "HEAD", repository=root)
    assert selected is not None
    assert "tests/test_loader.py" in selected.tests


def test_1045_autouse_fixture_consumers_run_after_import_rewrites(
    tmp_path: Path,
) -> None:
    root, base = moved_repository(
        tmp_path,
        extra={
            "tests/conftest.py": "import pytest\nfrom wgsextract_cli.core.reader import VALUE\n@pytest.fixture(autouse=True)\ndef isolate():\n    assert VALUE == 1\n"
        },
    )
    git(root, "add", ".")
    git(root, "commit", "-qm", "move behind fixture")
    selected = select_moves(base, "HEAD", repository=root)
    assert selected is not None
    assert "tests/test_other.py" in selected.tests


def test_2425_ready_move_selection_keeps_repository_guards(tmp_path: Path) -> None:
    guard = "tests/test_command_renames.py"
    root, base = moved_repository(
        tmp_path,
        extra={guard: "REPOSITORY_GUARD = True\ndef test_guard():\n    pass\n"},
    )
    # A comment containing a retired-command reference passes pure-move AST
    # equivalence, while cli=true suppresses docs_tests (#2425).
    (root / "src/wgsextract_cli/core/reader.py").write_text(
        "from .new import VALUE  # retired command reference\n",
        encoding="utf-8",
    )
    git(root, "add", ".")
    git(root, "commit", "-qm", "pure move with comment")

    output = _run_router_in_process(root, base, "--ready")
    selected = dict(line.split("=", 1) for line in output.splitlines())

    assert selected["cli"] == "true"
    assert selected["docs_tests"] == "[]"
    assert json.loads(selected["move_modules"]) == [
        "wgsextract_cli.core.new",
        "wgsextract_cli.core.reader",
    ]
    assert json.loads(selected["tests"]) == [guard, "tests/test_reader.py"]
    for os_name in ("ubuntu", "macos", "windows", "arm64"):
        assert json.loads(selected[f"{os_name}_tests"]) == [
            guard,
            "tests/test_reader.py",
        ]


def test_1045_new_code_without_discovered_consumers_still_requires_queue_windows(
    tmp_path: Path,
) -> None:
    path = "src/wgsextract_cli/core/unreferenced.py"
    root = repository(
        tmp_path, {path: "VALUE = 1\n", "tests/test_other.py": "import json\n"}
    )
    assert select_tests([path], repository=root) == []
    assert not routes([path], repository=root)["cli"]
    assert queue_windows_required([path])
