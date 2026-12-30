"""Unit tests for atomic realign fixture caches."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from tests.realign_fixtures import (
    RECIPE_SOURCES,
    atomic_prepared_dir,
    copy_prepared_tree,
    realign_session_cache_root,
    run_realign_in_process,
)


def test_atomic_prepared_dir_caches_and_copies_writable_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = tmp_path / "fake-tool"
    tool.write_bytes(b"tool-v1")
    monkeypatch.setattr("tests.realign_fixtures.get_tool_path", lambda name: str(tool))
    cache_root = tmp_path / "cache"
    builds = 0

    def build(root: Path) -> None:
        nonlocal builds
        builds += 1
        (root / "sub").mkdir()
        (root / "sub" / "data.txt").write_text("hello", encoding="utf-8")

    first = atomic_prepared_dir(
        [b"case"], ["tool"], ("sub/data.txt",), build, cache_root=cache_root
    )
    second = atomic_prepared_dir(
        [b"case"], ["tool"], ("sub/data.txt",), build, cache_root=cache_root
    )
    assert first is not None and first == second
    assert builds == 1
    assert (first / "complete").is_file()

    workspace = tmp_path / "work"
    copy_prepared_tree(first, workspace)
    assert (workspace / "sub" / "data.txt").read_text(encoding="utf-8") == "hello"
    assert not (workspace / "complete").exists()


def test_atomic_prepared_dir_recovers_from_leftover_staging_and_half_built_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = tmp_path / "fake-tool"
    tool.write_bytes(b"tool-v1")
    monkeypatch.setattr("tests.realign_fixtures.get_tool_path", lambda name: str(tool))
    cache_root = tmp_path / "cache"
    fail_once = True

    def build(root: Path) -> None:
        nonlocal fail_once
        # Deliberately omit exist_ok to verify leftover staging dirs are cleared.
        (root / "ref").mkdir()
        (root / "ref" / "ref.fa").write_text(">chr1\nACGT\n", encoding="utf-8")
        if fail_once:
            fail_once = False
            raise RuntimeError("simulated interruption")

    with pytest.raises(RuntimeError, match="simulated interruption"):
        atomic_prepared_dir(
            [b"recover"], ["tool"], ("ref/ref.fa",), build, cache_root=cache_root
        )
    # Failed build cleans up its staging dir and publishes nothing.
    assert not any(cache_root.glob("*.staging"))

    # Simulate an unclean crash that left both a staging dir and a half-built target.
    built = atomic_prepared_dir(
        [b"recover"], ["tool"], ("ref/ref.fa",), build, cache_root=cache_root
    )
    assert built is not None
    (built / "complete").unlink()
    leftover_staging = built.with_name(f".{built.name}.staging")
    (leftover_staging / "ref").mkdir(parents=True)
    (leftover_staging / "ref" / "stale.fa").write_text("stale", encoding="utf-8")

    rebuilt = atomic_prepared_dir(
        [b"recover"], ["tool"], ("ref/ref.fa",), build, cache_root=cache_root
    )
    assert rebuilt == built
    assert (rebuilt / "complete").is_file()
    assert (rebuilt / "ref" / "ref.fa").read_text(encoding="utf-8") == ">chr1\nACGT\n"
    assert not (rebuilt / "ref" / "stale.fa").exists()
    assert not leftover_staging.exists()


def test_atomic_prepared_dir_returns_none_for_wrapper_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "tests.realign_fixtures.get_tool_path",
        lambda _name: "pixi run --no-install -e bio bwa",
    )
    called = False

    def build(root: Path) -> None:
        nonlocal called
        called = True

    result = atomic_prepared_dir(
        [b"wrapper"], ["bwa"], ("out.txt",), build, cache_root=tmp_path / "cache"
    )
    assert result is None
    assert not called


def test_atomic_prepared_dir_rebuilds_when_expected_file_missing_or_path_is_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = tmp_path / "fake-tool"
    tool.write_bytes(b"tool-v1")
    monkeypatch.setattr("tests.realign_fixtures.get_tool_path", lambda _name: str(tool))
    cache_root = tmp_path / "cache"
    builds = 0

    def build(root: Path) -> None:
        nonlocal builds
        builds += 1
        (root / "a.txt").write_text("a", encoding="utf-8")
        (root / "b.txt").write_text("b", encoding="utf-8")

    built = atomic_prepared_dir(
        [b"missing-file"], ["tool"], ("a.txt", "b.txt"), build, cache_root=cache_root
    )
    assert built is not None and builds == 1

    # Remove an expected file while leaving the completion marker behind.
    (built / "b.txt").unlink()
    rebuilt = atomic_prepared_dir(
        [b"missing-file"], ["tool"], ("a.txt", "b.txt"), build, cache_root=cache_root
    )
    assert rebuilt == built and builds == 2
    assert (rebuilt / "b.txt").read_text(encoding="utf-8") == "b"

    # Replace the published directory with a stale regular file and rebuild.
    for child in rebuilt.iterdir():
        child.unlink()
    rebuilt.rmdir()
    rebuilt.write_text("corrupt", encoding="utf-8")
    recovered = atomic_prepared_dir(
        [b"missing-file"], ["tool"], ("a.txt", "b.txt"), build, cache_root=cache_root
    )
    assert recovered == built and builds == 3
    assert recovered.is_dir() and (recovered / "complete").is_file()


def test_realign_session_cache_root_shares_parent_under_xdist(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    serial = realign_session_cache_root(tmp_path_factory)
    assert serial == tmp_path_factory.getbasetemp() / "realign-session-baselines"

    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    xdist = realign_session_cache_root(tmp_path_factory)
    assert xdist == tmp_path_factory.getbasetemp().parent / "realign-session-baselines"


@pytest.mark.parametrize("edited", ["htslib_helpers.py", "prepared_data.py"])
def test_atomic_prepared_dir_invalidates_when_helper_source_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edited: str
) -> None:
    tests_dir = Path(__file__).resolve().parent
    assert (tests_dir / "realign_fixtures.py").resolve() in RECIPE_SOURCES
    assert (tests_dir / "htslib_helpers.py").resolve() in RECIPE_SOURCES
    assert (tests_dir / "prepared_data.py").resolve() in RECIPE_SOURCES
    assert (tests_dir.parent / "pixi.lock").resolve() in RECIPE_SOURCES

    tool = tmp_path / "fake-tool"
    tool.write_bytes(b"tool-v1")
    monkeypatch.setattr("tests.realign_fixtures.get_tool_path", lambda _name: str(tool))
    cache_root = tmp_path / "cache"
    builds = 0

    def build(root: Path) -> None:
        nonlocal builds
        builds += 1
        (root / "data.txt").write_text(f"build-{builds}", encoding="utf-8")

    def snapshot_sources(label: str, *, mutate: str | None = None) -> tuple[Path, ...]:
        dest = tmp_path / label
        dest.mkdir()
        copied: list[Path] = []
        for source in RECIPE_SOURCES:
            target = dest / source.name
            data = ("fixture-source:" + source.name).encode()
            if source.name == mutate:
                data += b"\n# helper change\n"
            target.write_bytes(data)
            copied.append(target)
        return tuple(copied)

    monkeypatch.setattr("tests.realign_fixtures.RECIPE_SOURCES", snapshot_sources("v1"))
    first = atomic_prepared_dir(
        [b"recipe"], ["tool"], ("data.txt",), build, cache_root=cache_root
    )
    assert first is not None and builds == 1

    # Identical source contents at a different path reuse the same cache key.
    monkeypatch.setattr(
        "tests.realign_fixtures.RECIPE_SOURCES", snapshot_sources("v1-copy")
    )
    reused = atomic_prepared_dir(
        [b"recipe"], ["tool"], ("data.txt",), build, cache_root=cache_root
    )
    assert reused == first and builds == 1

    # Changing a helper source changes the cache key and rebuilds.
    monkeypatch.setattr(
        "tests.realign_fixtures.RECIPE_SOURCES",
        snapshot_sources("v2", mutate=edited),
    )
    rebuilt = atomic_prepared_dir(
        [b"recipe"], ["tool"], ("data.txt",), build, cache_root=cache_root
    )
    assert rebuilt is not None and rebuilt != first and builds == 2
    assert (rebuilt / "data.txt").read_text(encoding="utf-8") == "build-2"


def test_run_realign_in_process_preserves_existing_file_handlers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_path = tmp_path / "pytest.log"
    handler = logging.FileHandler(log_path, mode="w", encoding="utf-8")
    root_logger = logging.getLogger()
    root_logger.addHandler(handler)
    try:
        logging.getLogger("test.realign_fixtures").warning("before-cli")
        # Pass syntactically valid arguments so main() reaches configure_logging()
        # and its logging.basicConfig(force=True) before failing on missing input.
        result = run_realign_in_process(
            [
                "--input",
                str(tmp_path / "missing.bam"),
                "--ref",
                str(tmp_path / "missing.fa"),
                "--outdir",
                str(tmp_path / "out"),
            ],
            monkeypatch,
        )
        assert result.returncode != 0
        assert handler in root_logger.handlers
        assert handler.stream is not None and not handler.stream.closed
        logging.getLogger("test.realign_fixtures").warning("after-cli")
        handler.flush()
    finally:
        root_logger.removeHandler(handler)
        handler.close()

    logged = log_path.read_text(encoding="utf-8")
    assert "before-cli" in logged
    assert "after-cli" in logged
