"""Child Python scripts inside tests select the modules they import (#3030, #3038)."""

from __future__ import annotations

import ast
import functools
import io
import re
import subprocess
import textwrap
import tokenize
from pathlib import Path

import pytest

from scripts import _ci_select_graph, ci_select_tests, ci_test_dependencies
from scripts.ci_select_tests import import_graph, select_tests
from scripts.ci_test_dependencies import ROOT
from tests.fixtures import ci_select_scan_baseline
from tests.test_ci_selection import _lazy_cli_repo, repository

CI_POLICY = True


def _assert_selection_superset(root: Path, paths: list[str]) -> None:
    current = import_graph(root)
    selected = {path: select_tests([path], repository=root) for path in paths}
    # The fixture is the unmodified scanner from 28f49479c. Never refresh it
    # alongside scanner edits or let the two scans share cached entries.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            _ci_select_graph, "scan_module", ci_select_scan_baseline.scan_module
        )
        old = ci_select_tests.ImportGraph(
            root, parse=lambda p: ast.parse(p.read_text(encoding="utf-8"))
        )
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


def test_3030_python_c_dynamic_import_widens_cli_selection(tmp_path: Path) -> None:
    root, app = _lazy_cli_repo(
        tmp_path,
        {
            "tests/test_script.py": '''
import subprocess, sys
from tests.cli_helpers import run_wgsextract
def test_script():
    run_wgsextract("reads", "stats")
    code = """
import sys
from importlib import import_module
import_module("wgsextract_cli.cli.registration." + sys.argv[1]).register()
"""
    subprocess.run([sys.executable, "-c", code, "vcf"], check=True)
''',
        },
    )
    assert select_tests([f"{app}/cli/registration/vcf.py"], repository=root) == "all"


def test_3030_python_c_import_in_helper_selects_its_readers(
    tmp_path: Path,
) -> None:
    root = repository(
        tmp_path,
        {
            "src/wgsextract_cli/unrelated.py": "",
            "src/wgsextract_cli/used.py": "",
            "tests/helper.py": (
                "import subprocess, sys\n"
                "def probe(module):\n"
                '    subprocess.run([sys.executable, "-c", '
                '"import sys; __import__(sys.argv[1])", module], check=True)\n'
            ),
            "tests/test_probe.py": "from tests.helper import probe\n",
            "tests/test_assigned.py": (
                'code = "import importlib; load = importlib.import_module; '
                "load('wgsextract_cli.used')\"\n"
            ),
            "tests/test_literal.py": (
                "import subprocess, sys\n"
                'subprocess.run([sys.executable, "-c", '
                '"from importlib import import_module as load; '
                "load('wgsextract_cli.used')\"], check=True)\n"
            ),
        },
    )
    assert select_tests(["src/wgsextract_cli/unrelated.py"], repository=root) == [
        "tests/test_probe.py"
    ]
    assert select_tests(["src/wgsextract_cli/used.py"], repository=root) == [
        "tests/test_assigned.py",
        "tests/test_literal.py",
        "tests/test_probe.py",
    ]


@pytest.mark.parametrize(
    "files",
    [
        {
            "tests/test_child.py": 'code = f"import wgsextract_cli.cli.registration.{name}"'
        },
        {"tests/test_child.py": 'code = f"from {name} import register"'},
        {"tests/test_child.py": 'code = "import %s" % name'},
        {"tests/test_child.py": 'code = "from {} import register".format(name)'},
        {
            "tests/test_child.py": (
                'setup = "import sys; from importlib import import_module; "\n'
                'code = setup + "import_module(sys.argv[1])"'
            )
        },
        {
            "tests/test_child.py": (
                'code = "\\n".join(["import sys", "from importlib import import_module", '
                '"import_module(sys.argv[1])"])'
            )
        },
        {
            "tests/test_child.py": (
                'code = "\\n".join(["import sys", "from importlib import import_module as load", '
                '"load(sys.argv[1])"])'
            )
        },
        {"tests/test_child.py": 'code = b"import sys; __import__(sys.argv[1])"'},
        {
            "tests/test_child.py": 'code = "import runpy, sys; runpy.run_module(sys.argv[1])"'
        },
    ],
    ids=[
        "f-import",
        "f-from",
        "percent",
        "format",
        "concat",
        "join",
        "join-alias",
        "bytes",
        "runpy",
    ],
)
def test_3030_unresolved_child_imports_select_the_reader(
    tmp_path: Path, files: dict[str, str]
) -> None:
    test = "tests/test_child.py"
    source = (
        "import subprocess, sys\nname = sys.argv[1]\n"
        f"{files[test]}\n"
        'subprocess.run([sys.executable, "-c", code, name], check=True)\n'
    )
    root, app = _lazy_cli_repo(tmp_path, {test: source, "tests/test_other.py": ""})
    assert select_tests([f"{app}/cli/registration/vcf.py"], repository=root) == [test]


@pytest.mark.parametrize(
    "files",
    [
        {
            "tests/test_child.py": '''
code = """
from wgsextract_cli.cli.registration import (
    vcf,
)
vcf.register(%s)
""" % name
subprocess.run([sys.executable, "-c", code], check=True)
'''
        },
        {
            "tests/test_child.py": """
code = "import wgsextract_cli.cli.registration.MODULE".replace("MODULE", name)
subprocess.run([sys.executable, "-c", code], check=True)
"""
        },
        {
            "tests/test_child.py": """
from string import Template
code = Template("import wgsextract_cli.cli.registration.$name").substitute(name=name)
subprocess.run([sys.executable, "-c", code], check=True)
"""
        },
        {
            "tests/test_child.py": """
setup = "import sys; from importlib import import_module as load; "
code = setup + "load(sys.argv[1])"
subprocess.run([sys.executable, "-c", code, name], check=True)
"""
        },
        {
            "tests/test_child.py": """
subprocess.run([sys.executable, "-m", f"wgsextract_cli.cli.registration.{name}"], check=True)
"""
        },
    ],
    ids=[
        "multiline-template",
        "replace",
        "dollar-template",
        "concat-alias",
        "computed-module",
    ],
)
def test_3038_embedded_script_forms_select_the_reader(
    tmp_path: Path, files: dict[str, str]
) -> None:
    test = "tests/test_child.py"
    source = "import subprocess, sys\nname = sys.argv[1]\n" + files[test]
    root, app = _lazy_cli_repo(tmp_path, {test: source, "tests/test_other.py": ""})
    assert select_tests([f"{app}/cli/registration/vcf.py"], repository=root) == [test]


@pytest.mark.parametrize(
    ("changed", "test"),
    [
        ("src/wgsextract_cli/server/worker.py", "tests/test_network_mode.py"),
        ("src/wgsextract_cli/main.py", "tests/test_resource_mirrors.py"),
    ],
)
def test_3030_child_imports_select_real_readers(changed: str, test: str) -> None:
    assert test in select_tests([changed])


def _script_imports(tree: ast.Module) -> set[str]:
    """Independent inventory of named imports, without using the selector scan."""
    imports: set[str] = set()
    loaders = {
        name: name
        for name in ("import_module", "__import__", "run_module", "command_handler")
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            imports.add(node.module)
            for alias in node.names:
                imports.add(f"{node.module}.{alias.name}")
                if alias.name in loaders and alias.asname:
                    loaders[alias.asname] = alias.name
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            loader = loaders.get(func.id)
        elif isinstance(func, ast.Attribute):
            loader = loaders.get(func.attr)
        else:
            continue
        if not loader:
            continue
        args = node.args or [
            kw.value for kw in node.keywords if kw.arg in {"name", "module", "mod_name"}
        ]
        if (
            args
            and isinstance(args[0], ast.Constant)
            and isinstance(args[0].value, str)
        ):
            target = args[0].value
            imports.add(target)
            if loader == "run_module":
                imports.add(f"{target}.__main__")
    return imports


def _template_script_imports(text: str) -> set[str]:
    """Inventory complete logical import lines even if the script cannot parse."""
    imports: set[str] = set()
    for start in re.finditer(r"(?m)(?:^|;)[ \t]*(?=(?:from|import)[ \t])", text):
        source = text[start.end() :]
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        statement = []
        try:
            for token in tokens:
                if token.type == tokenize.NEWLINE or token.string == ";":
                    break
                statement.append((token.type, token.string))
            imports.update(_script_imports(ast.parse(tokenize.untokenize(statement))))
        except (SyntaxError, ValueError, tokenize.TokenError):
            continue
    return imports


def test_3030_all_embedded_imports_reach_their_test_file() -> None:
    graph = import_graph(ROOT)
    missing = []
    for name, file in graph.files.items():
        if not name.startswith("tests.") or not ci_test_dependencies.is_test_filename(
            file.name
        ):
            continue
        tree = ast.parse(file.read_bytes(), filename=str(file))
        # Ignore docstrings and files in synthetic checkout fixtures.
        excluded: set[ast.AST] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Expr):
                excluded.add(node.value)
            elif isinstance(node, ast.Dict):
                excluded.update(
                    value
                    for key, value in zip(node.keys, node.values, strict=True)
                    if key and ".py" in ast.unparse(key)
                )
            elif isinstance(node, ast.DictComp) and ".py" in ast.unparse(node.key):
                excluded.add(node.value)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "write"
            ):
                excluded.update(node.args[1:])
            elif isinstance(node, ast.JoinedStr):
                excluded.update(node.values)
        for node in ast.walk(tree):
            if node in excluded:
                continue
            if isinstance(node, ast.JoinedStr):
                text = "".join(
                    str(part.value) if isinstance(part, ast.Constant) else "_"
                    for part in node.values
                )
            elif isinstance(node, ast.Constant) and isinstance(
                node.value, (str, bytes)
            ):
                text = (
                    node.value
                    if isinstance(node.value, str)
                    else node.value.decode(errors="replace")
                )
            else:
                continue
            if "import" not in text and "run_module" not in text:
                continue
            try:
                targets = _script_imports(ast.parse(textwrap.dedent(text)))
            except (SyntaxError, ValueError):
                targets = _template_script_imports(text)
            for target in targets:
                for module in graph.module(target) - graph.reaches(name):
                    missing.append((name, node.lineno, module))
    assert not missing, "\n".join(map(str, missing))
