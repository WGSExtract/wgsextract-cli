from __future__ import annotations

import ast
from typing import TYPE_CHECKING

import pytest

from scripts.check_env_settings import (
    environment_sites,
    find_new_environment_sites,
    main,
)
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
        'import os as system\nKEY = "EXISTING"\nsystem.environ.get("EXISTING")\n'
        'system.environ.get(KEY)\nsystem.environ[KEY] = "some value"\n'
        'system.environ.get("NEW")\n',
        encoding="utf-8",
    )
    assert find_new_environment_sites(tmp_path, allowed) == [
        "src/example.py: 2 sites of environ.get() 'EXISTING' (allowed 1) at lines 3, 4",
        "src/example.py: 1 sites of environ Store['EXISTING'] (allowed 0) at lines 5",
        "src/example.py: 1 sites of environ.get() 'NEW' (allowed 0) at lines 6",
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
        'import os.path\nsettings = os.environ\nother = settings\nother.get("ALIAS")\n'
        'obj.env = os.environ\nos.path.expandvars("$DIRECT")\n'
        'from os.path import expandvars as expand\nexpand("$IMPORTED")\n'
        'from os import *\nenviron.get("STAR")\npath.expandvars("$STAR")\n'
        '# os.environ.get("COMMENT")\ncode = "os.environ[anything]"\n',
        encoding="utf-8",
    )
    assert find_new_environment_sites(tmp_path, {}) == [
        "src/example.py: 1 sites of getenv() 'DIRECT' (allowed 0) at lines 2",
        "src/example.py: 1 sites of environ Load[name] (allowed 0) at lines 3",
        "src/example.py: 1 sites of environ Del[name] (allowed 0) at lines 4",
        "src/example.py: 1 sites of environ contains name (allowed 0) at lines 5",
        "src/example.py: 1 sites of environ.update() (allowed 0) at lines 5",
        "src/example.py: 1 sites of putenv() 'WRITE' (allowed 0) at lines 6",
        "src/example.py: 1 sites of unsetenv() 'REMOVE' (allowed 0) at lines 7",
        "src/example.py: 3 sites of environ alias (allowed 0) at lines 9, 10, 12",
        "src/example.py: 1 sites of environ.get() 'ALIAS' (allowed 0) at lines 11",
        "src/example.py: 1 sites of expandvars() '$DIRECT' (allowed 0) at lines 13",
        "src/example.py: 1 sites of expandvars() '$IMPORTED' (allowed 0) at lines 15",
        "src/example.py: 1 sites of environ.get() 'STAR' (allowed 0) at lines 17",
        "src/example.py: 1 sites of expandvars() '$STAR' (allowed 0) at lines 18",
    ]


def test_function_and_class_local_aliases_do_not_leak_to_other_scopes() -> None:
    tree = ast.parse(
        """
def reader():
    from os import environ as env
    def nested():
        return env.get("CLOSURE")
    return nested()

def options(env):
    return env.get("PARAMETER")

class Settings:
    from os import environ as class_env
    setting = class_env.get("CLASS")

    def options(self):
        return class_env.get("NOT_CLASS_SCOPE")

env.get("NOT_FUNCTION_SCOPE")
class_env.get("NOT_CLASS_SCOPE")
"""
    )
    assert sorted(site for _, site in environment_sites(tree)) == [
        "environ.get() 'CLASS'",
        "environ.get() 'CLOSURE'",
    ]


def test_local_bindings_shadow_enclosing_environment_aliases() -> None:
    tree = ast.parse(
        """
from os import environ as env

def options(env):
    return env.get("PARAMETER")

def defaults():
    env = {}
    return env.get("LOCAL")

class Settings:
    env = {}
    setting = env.get("CLASS_LOCAL")

    def get(self, default=env.get("CLASS_DEFAULT")):
        return env.get("MODULE")

def use_comprehension(items):
    values = [env.get("LOOP") for env in items]
    return values, env.get("AFTER_LOOP")
"""
    )
    assert sorted(site for _, site in environment_sites(tree)) == [
        "environ.get() 'AFTER_LOOP'",
        "environ.get() 'MODULE'",
    ]


def test_stale_environment_allowances_must_shrink_or_disappear(tmp_path: Path) -> None:
    module = tmp_path / "src" / "example.py"
    module.parent.mkdir()
    module.write_text('import os\nos.getenv("HERE")\n', encoding="utf-8")
    allowed = {
        "src/example.py": {"getenv() 'HERE'": 2},
        "src/deleted.py": {"getenv() 'GONE'": 1},
    }
    assert find_new_environment_sites(tmp_path, allowed) == [
        "src/example.py: stale allowance for getenv() 'HERE': 1 sites (allowed 2); lower to 1",
        "src/deleted.py: stale allowance for getenv() 'GONE': 0 sites (allowed 1); remove the entry",
    ]


def test_only_direct_child_env_dict_expansion_is_exempt(tmp_path: Path) -> None:
    module = tmp_path / "src" / "example.py"
    module.parent.mkdir()
    module.write_text(
        "import os\n"
        'run(argv, env={**os.environ, "THREADS": workers})\n'
        "run(argv, env=dict(os.environ))\n"
        "run(argv, env=os.environ.copy())\n"
        "settings = {**os.environ}\n"
        'run(argv, env={"SETTING": os.environ["SETTING"]})\n',
        encoding="utf-8",
    )
    assert find_new_environment_sites(tmp_path, {}) == [
        "src/example.py: 2 sites of environ (allowed 0) at lines 3, 5",
        "src/example.py: 1 sites of environ.copy() (allowed 0) at lines 4",
        "src/example.py: 1 sites of environ Load['SETTING'] (allowed 0) at lines 6",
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


def test_module_constant_shadowed_by_parameter_is_dynamic():
    import ast

    from scripts.check_env_settings import environment_sites

    tree = ast.parse(
        'import os\nNAME = "HOME"\ndef read(NAME):\n    return os.getenv(NAME)\n'
    )
    assert list(environment_sites(tree)) == [(4, "getenv() NAME")]
