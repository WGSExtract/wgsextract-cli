"""Repository scan cache regressions across synthetic checkouts."""

import ast
import errno
import json
import os
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import ci_scan_cache, ci_test_dependencies
from scripts.ci_select_tests import select_tests
from scripts.ci_test_dependencies import test_inputs as referenced_inputs
from tests.ci_selection_helpers import _isolate_ci_caches

CI_POLICY = True


@pytest.fixture(autouse=True)
def scan_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ci_scan_cache, "DIRECTORY", tmp_path / "scan-cache")


@pytest.mark.parametrize("directory", sorted(ci_test_dependencies.IGNORED))
@pytest.mark.parametrize("cached", [False, True])
def test_3168_generated_directories_do_not_change_input_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: str, cached: bool
) -> None:
    root = tmp_path / "checkout"
    (root / "tests").mkdir(parents=True)
    (root / "pkg").mkdir()
    reader = "tests/test_reader.py"
    fixture = "tests/test_fixture.py"
    (root / reader).write_text(
        f'INPUT = "{directory}/../pkg/data.txt"\n', encoding="utf-8"
    )
    (root / fixture).write_text(
        'import os\nINPUT = os.path.join("out", "..", "pkg")\n',
        encoding="utf-8",
    )
    if not cached:
        monkeypatch.setattr(ci_scan_cache, "DIRECTORY", None)

    def snapshot() -> tuple[dict[str, frozenset[str]], list[str] | str]:
        with pytest.MonkeyPatch.context() as mp:
            _isolate_ci_caches(mp)
            return referenced_inputs.__wrapped__(root), select_tests(
                ["pkg/data.txt"], repository=root
            )

    absent = snapshot()
    (root / directory).mkdir()
    present = snapshot()
    (root / directory).rmdir()
    removed = snapshot()
    assert absent == present == removed
    assert absent[0]["pkg/data.txt"] == {reader}
    assert reader in absent[1]
    assert fixture not in absent[1]


@pytest.mark.parametrize(
    "expression",
    [
        '"out/../pkg/data.txt"',
        'Path("out/../pkg/data.txt")',
        'Path("out") / ".." / "pkg" / "data.txt"',
        'Path("out").joinpath("..", "pkg", "data.txt")',
        'Path("out").glob("../pkg/*.txt")',
        'Path(__file__).resolve().parents[1] / "out" / ".." / "pkg" / "data.txt"',
    ],
)
def test_3168_normalized_repository_reads_selected_without_output_directory(
    tmp_path: Path, expression: str
) -> None:
    root = tmp_path / "checkout"
    (root / "tests").mkdir(parents=True)
    (root / "pkg").mkdir()
    reader = "tests/test_reader.py"
    (root / reader).write_text(
        f"from pathlib import Path\nread({expression})\n", encoding="utf-8"
    )
    assert reader in select_tests(["pkg/data.txt"], repository=root)


def test_3112_only_rescan_changed_sources_and_invalidated_probes(
    tmp_path: Path,
) -> None:
    root = tmp_path / "checkout"
    (root / "tests").mkdir(parents=True)
    reader = "tests/test_reader.py"
    edited = "tests/test_other.py"
    (root / reader).write_text('INPUT = "future/data.txt"\n', encoding="utf-8")
    (root / edited).write_text("import json\n", encoding="utf-8")
    assert "future/data.txt" not in referenced_inputs(root)

    def rescan(expected: str) -> dict[str, frozenset[str]]:
        with patch("ast.parse", wraps=ast.parse) as parse:
            result = referenced_inputs.__wrapped__(root)
        assert [Path(call.kwargs["filename"]) for call in parse.call_args_list] == [
            root.resolve() / expected
        ]
        return result

    (root / edited).write_text('PATH = "tests/other.txt"\n', encoding="utf-8")
    assert rescan(edited)["tests/other.txt"] == {edited}
    (root / "future").mkdir()
    assert rescan(reader)["future/data.txt"] == {reader}
    (root / "future").rmdir()
    assert "future/data.txt" not in referenced_inputs.__wrapped__(root)


def test_3112_damaged_cached_paths_cannot_suppress_a_reader(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    (root / "tests").mkdir(parents=True)
    reader = "tests/test_reader.py"
    (root / reader).write_text('PATH = "tests/example.txt"\n', encoding="utf-8")
    assert referenced_inputs(root)["tests/example.txt"] == {reader}
    (entry,) = (tmp_path / "scan-cache" / "test-inputs").glob("*.json")
    variants = json.loads(entry.read_text(encoding="utf-8"))
    variants[0][0] = []
    entry.write_text(json.dumps(variants), encoding="utf-8")
    assert referenced_inputs.__wrapped__(root)["tests/example.txt"] == {reader}


def test_3112_incremental_selections_match_full_scans_across_revisions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "checkout"
    (root / "tests/nested").mkdir(parents=True)
    (root / "pkg").mkdir()
    choices = (
        'CONFIG = "pkg/settings.toml"\n',
        'from pathlib import Path\nread(Path(__file__).parent / "fixture.txt")\n',
        'from pathlib import Path\nread(Path("future").glob("*.csv"))\n',
        "from pkg import reader\n",
        'load_schema("data")\n',
        "",
        None,
    )
    tests = ("tests/test_longrun.py", "tests/test_a.py", "tests/nested/test_a.py")
    paths = [
        *tests,
        "pkg/reader.py",
        "pkg/settings.toml",
        "future/data.csv",
        "tests/fixture.txt",
        "tests/nested/fixture.txt",
        "scripts/longrun.py",
        "src/wgsextract_cli/assets/schemas/data.json",
    ]
    rng = random.Random(3112)

    def snapshot(
        cache: Path | None, diffs: list[list[str]]
    ) -> tuple[dict[str, frozenset[str]], list[list[str] | str]]:
        with pytest.MonkeyPatch.context() as mp:
            _isolate_ci_caches(mp)
            mp.setattr(ci_scan_cache, "DIRECTORY", cache)
            return ci_test_dependencies.test_inputs(root), [
                select_tests(diff, repository=root) for diff in diffs
            ]

    for revision in range(64):
        test = root / rng.choice(tests)
        source = rng.choice(choices)
        if source is None:
            test.unlink(missing_ok=True)
        else:
            test.write_text(source, encoding="utf-8")
        if revision % 5 == 0:
            module = root / "pkg/reader.py"
            if module.exists():
                module.unlink()
            else:
                module.touch()
        if revision % 7 == 0:
            folder = root / "future"
            if folder.exists():
                folder.rmdir()
            else:
                folder.mkdir()
        diffs = [[path] for path in paths] + [rng.sample(paths, 3)]
        assert snapshot(ci_scan_cache.DIRECTORY, diffs) == snapshot(None, diffs), (
            revision
        )


def test_2297_test_inputs_cache_revalidates_import_existence(tmp_path: Path) -> None:
    original = tmp_path / "original"
    (original / "tests").mkdir(parents=True)
    (original / "tests/test_reader.py").write_text(
        "from gui.scripts import future\n", encoding="utf-8"
    )
    module = "gui/scripts/future.py"
    (original / module).parent.mkdir(parents=True)
    (original / module).write_text("", encoding="utf-8")
    assert module in referenced_inputs(original)

    copy = tmp_path / "copy"
    shutil.copytree(original, copy)
    (copy / module).unlink()
    assert module not in referenced_inputs(copy)


def test_2454_test_inputs_cache_revalidates_containment_across_checkouts(
    tmp_path: Path,
) -> None:
    # Identical test text naming an absolute path inside checkout `a`:
    # scanning `b` first must not suppress `config.toml` in `a`, and scanning
    # `a` first (or an ancestor checkout) must not leak its relative path.
    checkout_a = (tmp_path / "a").resolve()
    checkout_b = (tmp_path / "b").resolve()
    target_a = checkout_a / "config.toml"
    source_a = (
        "from pathlib import Path\n"
        f"CONFIG = Path({str(target_a)!r})\n"
        "def test_reads():\n"
        "    assert CONFIG.name == 'config.toml'\n"
    )
    for root in (checkout_a, checkout_b, tmp_path.resolve()):
        (root / "tests").mkdir(parents=True, exist_ok=True)
        (root / "tests" / "test_abs.py").write_text(source_a, encoding="utf-8")
    target_a.write_text("", encoding="utf-8")

    assert "config.toml" not in referenced_inputs(checkout_b)
    assert "config.toml" in referenced_inputs(checkout_a)
    assert "a/config.toml" in referenced_inputs(tmp_path)
    assert "config.toml" not in referenced_inputs(tmp_path)

    # Reverse order: scanning the containing checkout first must not leak into
    # a sibling checkout that does not contain the absolute path.
    checkout_c = (tmp_path / "c").resolve()
    checkout_d = (tmp_path / "d").resolve()
    target_c = checkout_c / "config.toml"
    source_c = (
        "from pathlib import Path\n"
        f"CONFIG = Path({str(target_c)!r})\n"
        "def test_reads():\n"
        "    assert CONFIG.name == 'config.toml'\n"
    )
    for root in (checkout_c, checkout_d):
        (root / "tests").mkdir(parents=True, exist_ok=True)
        (root / "tests" / "test_abs.py").write_text(source_c, encoding="utf-8")
    target_c.write_text("", encoding="utf-8")

    assert "config.toml" in referenced_inputs(checkout_c)
    assert "config.toml" not in referenced_inputs(checkout_d)

    # Escaping the checkout root via `.parents` or `..` also depends on the
    # checkout path and must not reuse another checkout's containment decision.
    checkout_e = (tmp_path / "e").resolve()
    checkout_f = (tmp_path / "f").resolve()
    escape_source = (
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "SIBLING = Path(__file__).resolve().parents[2] / 'e' / 'other.toml'\n"
        "DOTDOT = ROOT / '..' / 'e' / 'dotdot.toml'\n"
        "def test_reads():\n"
        "    assert SIBLING.name and DOTDOT.name\n"
    )
    for root in (checkout_e, checkout_f):
        (root / "tests").mkdir(parents=True, exist_ok=True)
        (root / "tests" / "test_escape.py").write_text(escape_source, encoding="utf-8")
    (checkout_e / "other.toml").write_text("", encoding="utf-8")
    (checkout_e / "dotdot.toml").write_text("", encoding="utf-8")

    inputs_f = referenced_inputs(checkout_f)
    assert "other.toml" not in inputs_f
    assert "dotdot.toml" not in inputs_f
    inputs_e = referenced_inputs(checkout_e)
    assert "other.toml" in inputs_e
    assert "dotdot.toml" in inputs_e


def test_2297_import_graph_cache_tracks_edited_imports(tmp_path: Path) -> None:
    original = tmp_path / "original"
    changed = "src/wgsextract_cli/core/changed.py"
    reader = "src/wgsextract_cli/core/reader.py"
    test = "tests/test_reader.py"
    for name, text in (
        (changed, "VALUE = 1"),
        (reader, "from . import changed"),
        (test, "from wgsextract_cli.core import reader"),
        ("tests/test_unrelated.py", "import json"),
    ):
        path = original / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    assert select_tests([changed], repository=original) == [test]

    edited = tmp_path / "edited"
    shutil.copytree(original, edited)
    (edited / reader).write_text("", encoding="utf-8")
    assert select_tests([changed], repository=edited) == []


def test_2977_the_selector_graph_drops_raw_scans(tmp_path: Path) -> None:
    from scripts._ci_select_graph import ImportGraph

    package = tmp_path / "src" / "wgsextract_cli"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "used.py").write_text(
        'import wgsextract_cli\nNAME = "reads/used.txt"\n', encoding="utf-8"
    )
    graph = ImportGraph(tmp_path)

    assert not graph.scans
    text = graph.module_text["wgsextract_cli.used"]
    assert text is not None
    assert "reads/used.txt" in text.strings
    assert "wgsextract_cli" in text.statements


def _age(path: Path, days: float) -> None:
    used = time.time() - days * 24 * 3600
    os.utime(path, (used, used))


def test_3112_sweep_drops_unused_scans_and_keeps_used_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = tmp_path / "shared"
    monkeypatch.setattr(ci_scan_cache, "DIRECTORY", shared / "code")

    def scan(key: str) -> None:
        ci_scan_cache.shared_entries("scans", {key}, lambda _: {key: "x" * 1000})

    folder = shared / "code" / "scans"
    for key in ("used", "unused", "recent"):
        scan(key)
    for key in ("used", "unused"):
        _age(folder / f"{key}.json", 20)
    old_code = shared / "old-code" / "scans" / "entry.json"
    old_code.parent.mkdir(parents=True)
    old_code.write_text("[1]", encoding="utf-8")
    _age(old_code, 20)

    scan("used")
    ci_scan_cache.sweep(shared)
    assert {path.stem for path in folder.iterdir()} == {"used", "recent"}
    assert not (shared / "old-code").exists()

    # The size limit removes the least recently used, at most once an hour.
    monkeypatch.setattr(ci_scan_cache, "_MAX_BYTES", 1500)
    _age(folder / "recent.json", 0.5)
    ci_scan_cache.sweep(shared)
    assert (folder / "recent.json").exists()
    _age(shared / "swept", 1)
    ci_scan_cache.sweep(shared)
    assert {path.stem for path in folder.iterdir()} == {"used"}


def test_3112_scanner_versions_do_not_share_scans(tmp_path: Path) -> None:
    # Test-input scans depend on the marker rules, which no entry key covers.
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "__init__.py").write_text("", encoding="utf-8")
    source = Path(ci_scan_cache.__file__).parent
    for name in ("ci_scan_cache.py", "ci_test_dependencies.py", "ci_test_markers.py"):
        shutil.copyfile(source / name, scripts / name)

    def folder() -> str:
        return subprocess.check_output(
            [
                sys.executable,
                "-c",
                "from pathlib import Path; from scripts import ci_scan_cache as c;"
                "print(c.shared_directory(Path('shared'), Path('fallback')))",
            ],
            cwd=tmp_path,
            env={
                key: value for key, value in os.environ.items() if key != "PYTHONPATH"
            },
            text=True,
        )

    before = folder()
    assert before == folder() != "fallback\n"
    with (scripts / "ci_test_markers.py").open("a", encoding="utf-8") as markers:
        markers.write("# changed\n")
    assert folder() != before


def test_3112_unwritable_user_cache_falls_back_to_the_checkout(tmp_path: Path) -> None:
    (tmp_path / "blocked").write_text("", encoding="utf-8")
    fallback = tmp_path / "checkout"
    assert (
        ci_scan_cache.shared_directory(tmp_path / "blocked" / "cache", fallback)
        == fallback
    )


def test_failed_replacement_removes_staging(tmp_path, monkeypatch):
    from scripts import ci_scan_cache as cache

    def denied(*args):
        raise PermissionError("busy")

    monkeypatch.setattr(cache.os, "replace", denied)
    with pytest.raises(PermissionError):
        cache._write(tmp_path / "entry.json", [1])
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("error", [errno.ENOTSUP, errno.EACCES])
def test_windows_lock_errors_are_bounded(tmp_path, monkeypatch, error):
    from types import SimpleNamespace

    from scripts import ci_scan_cache as cache

    attempts = []

    def lock(*args):
        attempts.append(1)
        if len(attempts) > 4:
            pytest.fail("lock retry was unbounded")
        raise OSError(error, "unavailable")

    clock = iter([0, 61, 122, 183])
    monkeypatch.setattr(cache.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(cache.sys, "platform", "win32")
    monkeypatch.setitem(
        cache.sys.modules,
        "msvcrt",
        SimpleNamespace(locking=lock, LK_LOCK=1, LK_UNLCK=0),
    )
    with pytest.raises(OSError):
        with cache._exclusive(tmp_path / "entry.lock"):
            pytest.fail("unacquired lock")


def test_windows_lock_retries_contention_then_unlocks(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from scripts import ci_scan_cache as cache

    calls = []

    def lock(fd, operation, size):
        calls.append(operation)
        if len(calls) == 1:
            raise OSError(errno.EACCES, "busy")

    monkeypatch.setattr(cache.time, "monotonic", lambda: 0)
    monkeypatch.setattr(cache.time, "sleep", lambda _: None)
    monkeypatch.setattr(cache.sys, "platform", "win32")
    monkeypatch.setitem(
        cache.sys.modules,
        "msvcrt",
        SimpleNamespace(locking=lock, LK_LOCK=1, LK_UNLCK=0),
    )
    with cache._exclusive(tmp_path / "entry.lock"):
        assert calls == [1, 1]
    assert calls == [1, 1, 0]
