"""Compact discovery caching across separate CLI invocations."""

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixture_cache_paths import shared_basetemp_cache
from tests.home_isolation import isolated_home_env
from wgsextract_cli.cli import help_index
from wgsextract_cli.cli.help import HELP_INDEX_SCHEMA
from wgsextract_cli.cli.help_index import PACKAGE_INDEX
from wgsextract_cli.core.file_lock import build_lock

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def _disposable_checkout(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, str]:
    """Build one disposable checkout without bundled help-index artifacts."""
    source_key = help_index.registry_key(ROOT / "src/wgsextract_cli")
    digest = hashlib.sha256(
        f"{source_key}:{sys.version_info[:3]}:{sys.implementation.cache_tag}".encode()
    ).hexdigest()[:16]
    cache_root = shared_basetemp_cache(tmp_path_factory, "help-index-checkout")
    entry = cache_root / digest
    source = entry / "source"
    package = source / "wgsextract_cli"
    marker = entry / "complete"
    if not marker.is_file():
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(cache_root / f"{digest}.lock")):
            if not marker.is_file():
                staging = cache_root / f"{digest}.staging.{os.getpid()}"
                if staging.exists():
                    shutil.rmtree(staging)
                staged_pkg = staging / "source" / "wgsextract_cli"
                shutil.copytree(
                    ROOT / "src/wgsextract_cli",
                    staged_pkg,
                    ignore=shutil.ignore_patterns(
                        "help-index.json",
                        "help-index.key",
                    ),
                    copy_function=shutil.copy2,
                )
                shutil.copytree(
                    ROOT / "policy",
                    staged_pkg / "assets" / "policy",
                    copy_function=shutil.copy2,
                )
                (staging / "complete").write_text("ok\n", encoding="utf-8")
                if entry.exists():
                    shutil.rmtree(entry)
                staging.replace(entry)
    key = help_index.registry_key(package)
    return source, key


def _expected_cache_path(
    monkeypatch: pytest.MonkeyPatch,
    package: Path,
    home_env: dict[str, str],
    key: str,
) -> Path:
    with monkeypatch.context() as mp:
        for name, value in home_env.items():
            mp.setenv(name, value)
        mp.setattr(help_index, "PACKAGE_ROOT", package)
        return help_index.cache_path(key)


@pytest.mark.parametrize("old_cache", [None, "stale", "broken", "incomplete"])
def test_1531_help_recovers_without_writing_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _disposable_checkout: tuple[Path, str],
    old_cache: str | None,
) -> None:
    """Run from a disposable checkout with no built artifact."""
    base_source, key = _disposable_checkout
    if old_cache is None:
        source = tmp_path / "source"
        shutil.copytree(base_source, source, copy_function=shutil.copy2)
    else:
        source = base_source
    package = source / "wgsextract_cli"
    home_env = isolated_home_env(tmp_path / "home")
    env = {
        **os.environ,
        **home_env,
        "PYTHONPATH": str(source),
    }
    if old_cache is not None:
        env["PYTHONDONTWRITEBYTECODE"] = "1"
    discovery = [sys.executable, "-m", "wgsextract_cli.main", "help", "--all", "--json"]
    cache_path = _expected_cache_path(monkeypatch, package, home_env, key)
    assert cache_path.is_relative_to(tmp_path)
    if old_cache == "incomplete":
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "key": key,
            "index": {
                "schema": HELP_INDEX_SCHEMA,
                "details": "",
                "full": "",
                "global_options": [{"flags": ["--help"]}],
                "commands": [],
                "topics": [],
            },
        }
        cache_path.write_text(json.dumps(record), encoding="utf-8")
    elif old_cache is not None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            "{" if old_cache == "broken" else '{"key":"0.0.0-old","index":{}}',
            encoding="utf-8",
        )
    cold = subprocess.check_output(discovery, env=env, cwd=tmp_path)
    original = cache_path.read_bytes()
    warm = subprocess.check_output(discovery, env=env, cwd=tmp_path)
    assert warm == cold and cache_path.read_bytes() == original
    assert "call small" in {item["path"] for item in json.loads(warm)["commands"]}
    assert not (package / PACKAGE_INDEX).exists()
    if old_cache is None:
        messages = package / "core" / "messages.py"
        with messages.open("a", encoding="utf-8") as stream:
            stream.write('\nCLI_HELP["arg_input"] = "Updated input help"\n')
        Path(importlib.util.cache_from_source(str(messages))).unlink(missing_ok=True)
        updated = subprocess.check_output(discovery, env=env, cwd=tmp_path)
        assert b"Updated input help" in updated
        assert cache_path.read_bytes() == original
        assert len(list(cache_path.parent.parent.glob("*/help-index.json"))) == 2
        # A command-summary edit must also invalidate the already-warm index.
        messages = package / "core" / "command_messages" / "vcf.py"
        with messages.open("a", encoding="utf-8") as stream:
            stream.write('\nCLI_HELP["cmd_small"] = "Updated SNP summary"\n')
        Path(importlib.util.cache_from_source(str(messages))).unlink(missing_ok=True)
        updated = subprocess.check_output(discovery, env=env, cwd=tmp_path)
        commands = json.loads(updated)["commands"]
        assert next(
            item["summary"] for item in commands if item["path"] == "call small"
        ) == ("Updated SNP summary")
