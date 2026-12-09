from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from scripts.check_env_settings import find_new_environment_sites, main
from scripts.ci_select_tests import ci_path, ci_test_targets
from scripts.ci_test_dependencies import docs_test_targets

if TYPE_CHECKING:
    from pathlib import Path

CI_POLICY = True
REPOSITORY_GUARD = True


def test_cli_environment_baseline_is_current() -> None:
    assert main() == 0


def test_environment_sites_are_ratcheted_by_file_operation_and_key(
    tmp_path: Path,
) -> None:
    module = tmp_path / "src" / "example.py"
    module.parent.mkdir()
    module.write_text(
        'import os\nKEY = "EXISTING"\n\nos.environ.get(KEY, "default")\n',
        encoding="utf-8",
    )
    allowed = {"src/example.py": {"environ.get() 'EXISTING'": 1}}
    assert find_new_environment_sites(tmp_path, allowed) == []

    module.write_text(
        'import os as system\nKEY = "EXISTING"\nsystem.environ.get(KEY)\n'
        'system.environ.get("EXISTING")\nsystem.environ[KEY] = "some value"\n'
        'system.environ.get("NEW")\n',
        encoding="utf-8",
    )
    assert find_new_environment_sites(tmp_path, allowed) == [
        "src/example.py:4: new environment access: environ.get() 'EXISTING'",
        "src/example.py:5: new environment access: environ Store['EXISTING']",
        "src/example.py:6: new environment access: environ.get() 'NEW'",
    ]


def test_environment_sites_include_imported_apis_and_dynamic_keys(
    tmp_path: Path,
) -> None:
    module = tmp_path / "src" / "example.py"
    module.parent.mkdir()
    module.write_text(
        "from os import getenv as get, environ as env, putenv, unsetenv\n"
        'get(key="DIRECT")\nfound = env[name]\ndel env[name]\n'
        'if name in env: env.update(NEW="value")\n'
        'putenv("WRITE", "value")\nunsetenv("REMOVE")\n'
        '# os.environ.get("COMMENT")\ncode = "os.environ[anything]"\n',
        encoding="utf-8",
    )
    assert find_new_environment_sites(tmp_path, {}) == [
        "src/example.py:2: new environment access: getenv() 'DIRECT'",
        "src/example.py:3: new environment access: environ Load[name]",
        "src/example.py:4: new environment access: environ Del[name]",
        "src/example.py:5: new environment access: environ contains name",
        "src/example.py:5: new environment access: environ.update()",
        "src/example.py:6: new environment access: putenv() 'WRITE'",
        "src/example.py:7: new environment access: unsetenv() 'REMOVE'",
    ]


@pytest.mark.parametrize("name", ["env_settings", "machine_paths", "main_checkout"])
def test_guard_implementation_changes_route_to_policy(name: str) -> None:
    path = f"scripts/check_{name}.py"
    assert ci_path(path)
    assert f"tests/test_check_{name}.py" in ci_test_targets([path])
    if name != "main_checkout":
        allowlist = f"scripts/check_{name}_allowlist.json"
        assert ci_path(allowlist)
        assert f"tests/test_check_{name}.py" in ci_test_targets([allowlist])
        assert f"tests/test_check_{name}.py" in docs_test_targets(["README.md"])
