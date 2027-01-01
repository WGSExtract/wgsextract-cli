"""The embedded-script scanner selects at least what the previous scanner did (#3044)."""

from __future__ import annotations

import ast
import functools
import subprocess
from pathlib import Path

import pytest

from scripts import _ci_select_graph, ci_select_tests
from scripts.ci_scan_cache import digest
from scripts.ci_select_tests import import_graph, select_tests
from scripts.ci_test_dependencies import ROOT
from tests.fixtures import ci_select_scan_baseline

# The real-tree scanner check must retain its existing product-source test route.
from tests.test_ci_selection import repository

CI_POLICY = True

# The frozen scanner lives outside scripts/, so its own dependency lookup
# misses the shared AST helpers. Include their versions and the fixture itself.
_BASELINE_SCANNER = digest(
    ci_select_tests._SCANNER, Path(ci_select_scan_baseline.__file__).read_bytes()
).encode()


def _assert_selection_superset(root: Path, paths: list[str]) -> None:
    current = import_graph(root)
    selected = {path: select_tests([path], repository=root) for path in paths}
    # The fixture is the unmodified scanner from 28f49479c. Never refresh it
    # alongside scanner edits or let the two scans share cached entries.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ci_select_scan_baseline, "_SCANNER", _BASELINE_SCANNER)
        patch.setattr(
            _ci_select_graph, "_scan_files", ci_select_scan_baseline._scan_files
        )
        patch.setattr(
            _ci_select_graph, "scan_module", ci_select_scan_baseline.scan_module
        )
        old = ci_select_tests.ImportGraph(root)
        patch.setattr(ci_select_tests, "import_graph", lambda _: old)
        patch.setattr(
            ci_select_tests,
            "selection_context",
            functools.cache(ci_select_tests.selection_context.__wrapped__),
        )
        baseline = {path: select_tests([path], repository=root) for path in paths}
    assert old.unsafe <= current.unsafe
    wider = fallbacks = 0
    for path, before in baseline.items():
        after = selected[path]
        if after == "all":
            fallbacks += before != "all"
        else:
            assert before != "all", path
            assert not (missing := set(before) - set(after)), (path, missing)
        wider += before != after
    if root == ROOT:
        print(
            f"{len(paths)} paths, {len(current.files)} modules, {wider} wider, "
            f"{fallbacks} extra fallbacks, extra unsafe: {sorted(current.unsafe - old.unsafe)}"
        )


def test_3044_embedded_scan_never_selects_less() -> None:
    tracked = subprocess.check_output(
        ["git", "ls-files", "-z", "*.py"], cwd=ROOT, text=True
    )
    paths = tracked.rstrip("\0").split("\0")
    assert paths and paths[0]
    _assert_selection_superset(ROOT, paths)


@pytest.mark.parametrize(
    "files",
    [
        pytest.param(
            {
                "child.py": """code = f"import importlib; importlib.import_module('json'); {body}" """
            },
            id="dynamic-literal-with-unknown-body",
        ),
        pytest.param(
            {"child.py": 'code = "import wgsextract_cli.vcf"'},
            id="literal-baseline",
        ),
        pytest.param(
            {
                "child.py": """code = "import sys, importlib; load = importlib.import_module; load('json'); " + body"""
            },
            id="alias-opaque-body",
        ),
        pytest.param(
            {
                "child.py": """code = "import sys, importlib; load = importlib.import_module; load('json')\\n{}".format(body)"""
            },
            id="alias-format-body",
        ),
        pytest.param(
            {
                "child.py": """s = "import sys, importlib; load = importlib.import_module; load('json'); "
code = f"{s}load(sys.argv[1])"
"""
            },
            id="alias-f-string-body",
        ),
        pytest.param(
            {
                "child.py": """s = "import sys, importlib; load = importlib.import_module; load('json'); "
code = "{setup}load(sys.argv[1])".format(setup=s)
"""
            },
            id="alias-format-argument",
        ),
        pytest.param(
            {
                "child.py": """def a():
    s = "import sys, importlib; load = importlib.import_module; load('json'); "
    return s + "load(sys.argv[1])"
def b():
    s = "import sys, importlib; load = importlib.import_module; load('json'); "
    return s + "load(sys.argv[1])"
code = b()
"""
            },
            id="alias-two-functions-body",
        ),
        pytest.param(
            {
                "child.py": """code = "import sys, importlib; load = importlib.import_module; load('wgsextract_cli.%-3s')" % "vcf" """
            },
            id="alias-percent-width",
        ),
        pytest.param(
            {
                "child.py": """s = "import sys; from importlib import import_module as load; load('json'); "
code = f"{s}load(sys.argv[1])"
"""
            },
            id="import-alias-f-string-body",
        ),
        pytest.param(
            {
                "child.py": """def a():
    s = "import sys; from importlib import import_module as load; load('json'); "
    return s + "load(sys.argv[1])"
def b():
    s = "import sys; from importlib import import_module as load; load('json'); "
    return s + "load(sys.argv[1])"
code = b()
"""
            },
            id="import-alias-two-functions-body",
        ),
        pytest.param(
            {
                "child.py": 'code = "from wgsextract_cli import (\\n vcf, # noqa (x)\\n)\\nprint(%s)" % name'
            },
            id="commented-parenthesis",
        ),
        pytest.param(
            {
                "child.py": 'code = "from wgsextract_cli \\\\\\n import \\\\\\n vcf\\nprint(%s)" % name'
            },
            id="continued",
        ),
        pytest.param(
            {"child.py": 'code = "from wgsextract_cli import (\\n %s" % (name + ")")'},
            id="unfinished",
        ),
        pytest.param(
            {
                "child.py": """
def a():
    setup = "import sys; from importlib import import_module as load; "
    return setup + "load(sys.argv[1])"
def b():
    setup = "import sys; from importlib import import_module as load; "
    return setup + "load(sys.argv[1])"
code = b()
"""
            },
            id="two-functions",
        ),
        pytest.param(
            {
                "child.py": 'setup = "import sys; from importlib import import_module as load; "\n'
                'code = f"{setup}load(sys.argv[1])"'
            },
            id="f-string",
        ),
        pytest.param(
            {
                "child.py": 'setup = "import sys; from importlib import import_module as load; "\n'
                'code = f"{setup!s}load(sys.argv[1])"'
            },
            id="conversion",
        ),
        pytest.param(
            {
                "child.py": 'setup = "import sys; from importlib import import_module as load; "\n'
                "body = sys.argv[2]\ncode = setup + body"
            },
            id="unknown-body",
        ),
        pytest.param(
            {
                "child.py": 'group = "qc"; code = (lambda group="vcf": "import wgsextract_cli." + group)()'
            },
            id="lambda",
        ),
        pytest.param(
            {"child.py": 'code = "import wgsextract_cli." + name.replace("_", "")'},
            id="replace",
        ),
        pytest.param(
            {
                "child.py": 'code = "{setup}\\\nimport wgsextract_cli.vcf".format(setup="import sys; ")'
            },
            id="format",
        ),
        pytest.param(
            {
                "child.py": 'line = "1"\ncode = f"import sys, importlib; load = importlib.import_module; '
                'load(sys.argv[{line}])"'
            },
            id="assigned-loader",
        ),
        pytest.param(
            {
                "child.py": 'group = "vcf"\ndef f(code=f"from wgsextract_cli import {group}"):\n'
                '    group = "qc"\n    return code\ncode = f()'
            },
            id="default",
        ),
        pytest.param(
            {
                "child.py": 'group = "vcf"\ndef save(s): return lambda f: s\n'
                '@save(f"from wgsextract_cli import {group}")\ndef code(): group = "qc"'
            },
            id="decorator",
        ),
        pytest.param(
            {
                "child.py": 'group = "qc"\ndef f():\n    from settings import group\n'
                '    return "import wgsextract_cli." + group\ncode = f()'
            },
            id="imported-binding",
        ),
        pytest.param(
            {
                "child.py": 'group = "qc"\nclass C:\n    group = "vcf"\ncode = "import wgsextract_cli." + C.group'
            },
            id="class-attribute",
        ),
        pytest.param(
            {
                "child.py": 'group = "qc"\ncode = (lambda group="vcf": "".join(["import wgsextract_cli.", group]))()'
            },
            id="join",
        ),
        pytest.param(
            {
                "child.py": 'group = b"qc"\ncode = (lambda group=b"vcf": b"import wgsextract_cli." + group)()'
            },
            id="bytes",
        ),
    ],
)
def test_3044_script_selects_reader(tmp_path: Path, files: dict[str, str]) -> None:
    test = "tests/test_child.py"
    reader = (
        "import subprocess, sys\nname = sys.argv[1]\n"
        f"{files['child.py']}\n"
        'subprocess.run([sys.executable, "-c", code, name], check=True)\n'
    )
    ast.parse(reader)
    changed = "src/wgsextract_cli/vcf.py"
    root = repository(tmp_path, {test: reader, "tests/test_other.py": "", changed: ""})
    _assert_selection_superset(root, [changed, test, "tests/test_other.py"])
    assert select_tests([changed], repository=root) == [test]
