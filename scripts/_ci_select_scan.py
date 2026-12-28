"""Per-module AST scanning and content-keyed scan caching for test selection."""

from __future__ import annotations

import ast
import re
import sys
import textwrap
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path
from typing import Any

from scripts._ci_select_ast import (
    _IMPORTS,
    _bound_literal_attrs,
    _call_argument,
    _dotted_chain_attrs,
    _index_name_uses,
    _is_module_level,
    _is_non_name_rebind,
    _lazy_export_table,
    _nodes_of,
    _runtime_nodes_and_parents,
    _top_level_defined_names,
)
from scripts._ci_select_cli_groups import (
    _overrides_monkeypatch_fixture,
    _scan_cli_groups,
)
from scripts._ci_select_constants import (
    APP_PACKAGE,
    APP_PREFIX,
    CLI_BOUNDARY,
    CLI_HELPERS,
    CLI_MAIN,
    CLI_PARSER,
    COMMAND_REGISTRY,
    IN_PROCESS_CLI,
    LAZY_LOADER,
    REGISTRATION_PREFIX,
    VCF_CLI_HELPERS,
    FileScan,
)
from scripts._ci_select_verifiers import (
    _is_verified_cli_helpers,
    _is_verified_in_process_cli,
    _is_verified_lazy_main,
    _is_verified_lazy_parser,
    _is_verified_vcf_cli_helpers,
)
from scripts.ci_scan_cache import digest, shared_entries

_SCANNED = _IMPORTS | frozenset(
    {ast.Constant, ast.JoinedStr, ast.BinOp, ast.Call, ast.List, ast.Tuple}
)

_SCANNER_MODULES = (
    "_ci_select_constants.py",
    "_ci_select_ast.py",
    "_ci_select_verifiers.py",
    "_ci_select_cli_groups.py",
    "_ci_select_scan.py",
    "_ci_select_graph.py",
    "ci_select_tests.py",
)
# Scans depend on all selector modules and on the Python version's ast.
_SCRIPTS_DIR = Path(__file__).resolve().parent
_SCANNER = (
    b"".join(
        (_SCRIPTS_DIR / name).read_bytes()
        for name in _SCANNER_MODULES
        if (_SCRIPTS_DIR / name).is_file()
    )
    + sys.version.encode()
)


def _checkout_file(key: ast.expr | None) -> bool:
    if isinstance(key, ast.JoinedStr) and key.values:
        key = key.values[-1]
    return (
        isinstance(key, ast.Constant)
        and isinstance(key.value, str)
        and key.value.endswith(".py")
    )


_SCRIPT = "tests._embedded_script"
_HOLE = "__ci_interpolation__"
_IMPORT_STATEMENT = re.compile(
    r"(?m)(?:^|;)[ \t]*("
    r"from[ \t]+[^;\n]+?[ \t]+import[ \t]*\([^)]*\)"
    r"|(?:from|import)[ \t]+[^;\n]*)"
)
_IMPORT_FORMAT = re.compile(
    r"%(?:\(\w+\))?[#0 +\-]*(?:\d+|\*)?(?:\.(?:\d+|\*))?[hlL]?[diouxXeEfFgGcrsa]"
    r"|\{(?:[\w.:!\[\]<>^=+\-, #%]|\{[\w.:!\[\]]*\})*\}"
    r"|\$(?:[a-zA-Z_]\w*|\{\w+\})"
)


def _literal_script_fragments(
    names: dict[str, list[ast.Name]],
    parents: dict[ast.AST, ast.AST],
    shadowed: set[str],
) -> dict[str, ast.Constant]:
    fragments: dict[str, ast.Constant] = {}
    for name in names.keys() - shadowed:
        uses = names[name]
        bindings = [use for use in uses if not isinstance(use.ctx, ast.Load)]
        if len(bindings) != 1:
            continue
        parent = parents.get(bindings[0])
        if (
            isinstance(parent, (ast.Assign, ast.AnnAssign))
            and isinstance(parent.value, ast.Constant)
            and isinstance(parent.value.value, (str, bytes))
            and (
                bindings[0] in parent.targets
                if isinstance(parent, ast.Assign)
                else parent.target is bindings[0]
            )
        ):
            fragments[name] = parent.value
    return fragments


def _script_text(node: ast.AST, fragments: dict[str, ast.Constant] | None) -> str:
    """Keep substitutions visible, including those inside a module name."""
    if isinstance(node, ast.Name) and fragments and node.id in fragments:
        node = fragments[node.id]
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bytes):
            return node.value.decode(errors="replace")
        if isinstance(node.value, str):
            return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(_script_text(part, fragments) for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _script_text(node.left, fragments) + _script_text(node.right, fragments)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if (
            node.func.attr == "join"
            and len(node.args) == 1
            and isinstance(node.args[0], (ast.List, ast.Tuple))
        ):
            return _script_text(node.func.value, fragments).join(
                _script_text(part, fragments) for part in node.args[0].elts
            )
        if node.func.attr == "replace" and len(node.args) in {2, 3}:
            token = _script_text(node.args[0], fragments)
            subject = _script_text(node.func.value, fragments)
            if fragments is None and (_HOLE in subject or _HOLE in token):
                # Never apply string methods to the sentinel itself: e.g.
                # replace("_", "") would turn it into a plausible identifier.
                return _HOLE
            if token and token != _HOLE:
                # The replacement can change a module name that otherwise looks literal.
                replacement = _script_text(node.args[1], fragments)
                count = -1
                if len(node.args) == 3:
                    limit = node.args[2]
                    if isinstance(limit, ast.Constant) and isinstance(limit.value, int):
                        count = limit.value
                    else:
                        replacement = _HOLE
                return subject.replace(token, replacement, count)
    return _HOLE


def _embedded_ops(
    node: ast.AST,
    parents: dict[ast.AST, ast.AST],
    names: dict[str, list[ast.Name]],
    fragments: dict[str, ast.Constant],
) -> Iterator[list[Any]]:
    """Scan scripts such as ``python -c`` without executing the source."""
    parent = parents.get(node)
    if isinstance(parent, (ast.Expr, ast.JoinedStr)):
        return
    # Synthetic checkout files are input data, not scripts. Tests provide
    # them either as {path: source} mappings or through write(path, source).
    if (
        isinstance(parent, ast.Call)
        and isinstance(parent.func, ast.Name)
        and parent.func.id == "write"
        and len(parent.args) == 2
        and parent.args[1] is node
    ):
        return
    if isinstance(parent, ast.DictComp) and _checkout_file(parent.key):
        return
    if isinstance(parent, ast.Dict) and any(
        value is node and _checkout_file(key)
        for key, value in zip(parent.keys, parent.values, strict=True)
    ):
        return
    text = _script_text(node, fragments)
    if scan := _scan_script_text(node, text):
        yield from scan["ops"]
    yield from _additional_script_ops(node, text, parents, names)


_LOADER_NAMES = "import_module|__import__|run_module|command_handler"
_LOADER_ALIAS = re.compile(rf"\b(?:{_LOADER_NAMES})\s+as\s+(\w+)")
_ASSIGNED_LOADER = re.compile(rf"\b(\w+)\s*=\s*(?:\w+\.)?({_LOADER_NAMES})\b(?!\s*\()")
_SETUP_PLACEHOLDER = re.compile(
    rf"(?m)^[ \t]*(?:{_IMPORT_FORMAT.pattern})(?=(?:from|import)\s)"
)
_PAREN_IMPORT = re.compile(r"from[ \t]+[^;\n]+?[ \t]+import[ \t]*\(")


def _assigned_loader_ops(text: str) -> Iterator[list[Any]]:
    aliases = _ASSIGNED_LOADER.findall(text)
    if not aliases:
        return
    try:
        tree = ast.parse(textwrap.dedent(text))
    except (SyntaxError, ValueError):
        yield ["unsafe", ""]
        return
    nodes, parents, _ = _runtime_nodes_and_parents(tree)
    for alias, loader in aliases:
        called = False
        for use in nodes:
            if not (
                isinstance(use, ast.Name)
                and use.id == alias
                and isinstance(use.ctx, ast.Load)
            ):
                continue
            call = parents[use]
            if not (
                isinstance(call, ast.Call)
                and call.func is use
                and len(call.args) == 1
                and not call.keywords
                and isinstance(call.args[0], ast.Constant)
                and isinstance(target := call.args[0].value, str)
                and not target.startswith(".")
                and _HOLE not in target
                and not _IMPORT_FORMAT.search(target)
            ):
                yield ["unsafe", ""]
                return
            called = True
            yield ["import", target]
            if loader == "run_module":
                yield ["import", f"{target}.__main__"]
        if not called:
            yield ["unsafe", ""]


def _combined_fragment(
    node: ast.AST,
    parents: dict[ast.AST, ast.AST],
    names: dict[str, list[ast.Name]],
) -> bool:
    """A literal call proves nothing about calls in the rest of a script."""
    pending = [node]
    seen: set[str] = set()
    while pending:
        part = pending.pop()
        parent = parents.get(part)
        if isinstance(parent, (ast.BinOp, ast.FormattedValue, ast.Attribute)):
            return True
        if isinstance(parent, (ast.List, ast.Tuple, ast.keyword, ast.Dict)):
            pending.append(parent)
        if (
            isinstance(parent, ast.Call)
            and isinstance(parent.func, ast.Attribute)
            and parent.func.attr in {"join", "format", "format_map", "replace"}
        ):
            return True
        if isinstance(parent, (ast.Assign, ast.AnnAssign)) and parent.value is part:
            targets = (
                parent.targets if isinstance(parent, ast.Assign) else [parent.target]
            )
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in seen:
                    seen.add(target.id)
                    pending.extend(
                        use
                        for use in names.get(target.id, ())
                        if isinstance(use.ctx, ast.Load)
                    )
    return False


def _additional_script_ops(
    node: ast.AST,
    expanded: str,
    parents: dict[ast.AST, ast.AST],
    names: dict[str, list[ast.Name]],
) -> Iterator[list[Any]]:
    # Keep the original scan above, including its literal substitutions. Also
    # scan without any bindings: a name might refer to a parameter, import,
    # class attribute or a different local at the point of evaluation.
    plain = expanded if isinstance(node, ast.Constant) else _script_text(node, None)
    if plain != expanded and (scan := _scan_script_text(node, plain)):
        yield from scan["ops"]
    for text in (plain,) if plain == expanded else (plain, expanded):
        if (
            "import" not in text
            and "run_module" not in text
            and "command_handler" not in text
        ):
            continue
        # A loader bound in a setup fragment can be used in another string
        # (including an f-string or an opaque body). Do not assume a unique
        # assignment or try to emulate Python scope rules across fragments.
        aliases = _LOADER_ALIAS.findall(text)
        if aliases or _ASSIGNED_LOADER.search(text):
            # Widths, conversions and nested format fields can all disguise
            # a target or add a second call after an apparently literal one.
            if (
                _HOLE in text
                or re.search(r"[%{$]", text)
                or _combined_fragment(node, parents, names)
                or any(not re.search(rf"\b{alias}\s*\(", text) for alias in aliases)
            ):
                yield ["unsafe", ""]
            yield from _assigned_loader_ops(text)

        # Recover a leading setup placeholder and logical import lines. Strip
        # comments only in this extra pass, never in the original source.
        logical = _SETUP_PLACEHOLDER.sub("", re.sub(r"\\\r?\n", "", text))
        if _PAREN_IMPORT.search(logical):
            logical = re.sub(r"#[^\n]*", "", logical)
            for statement in _IMPORT_STATEMENT.findall(logical):
                if not _PAREN_IMPORT.match(statement):
                    continue
                try:
                    ast.parse(_IMPORT_FORMAT.sub(_HOLE, statement))
                except (SyntaxError, ValueError):
                    yield ["unsafe", ""]
        if logical != text and (scan := _scan_script_text(node, logical)):
            yield from scan["ops"]


def _scan_script_text(node: ast.AST, text: str) -> FileScan | None:
    dynamic = "(" in text and any(
        name in text for name in ("import_module", "__import__", "command_handler")
    )
    if not dynamic and "run_module" not in text and "import" not in text:
        return None
    # A setup snippet may end with a newline before the first import.
    text = re.sub(rf"(?m)^{_HOLE}(?=(?:from|import)\s)", "", text)
    unsafe = dynamic and isinstance(node, ast.JoinedStr)
    try:
        tree = ast.parse(textwrap.dedent(text))
    except (SyntaxError, ValueError):
        # A template or shell wrapper may still contain complete import statements.
        unsafe |= dynamic or bool(re.search(r"\brun_module\s*\(", text))
        tree = ast.Module(body=[], type_ignores=[])
        for statement in _IMPORT_STATEMENT.findall(text):
            try:
                tree.body.extend(ast.parse(_IMPORT_FORMAT.sub(_HOLE, statement)).body)
            except (SyntaxError, ValueError):
                # The module name is missing or uses a placeholder we cannot parse.
                # JavaScript's `import { name }` has a space inside the brace.
                if re.fullmatch(r"import\s+", statement) or re.match(
                    r"(?:from|import)\s+(?!\d)[\w.]*(?:[%$]|\{(?!\s))", statement
                ):
                    unsafe = True
    if not tree.body and not unsafe:
        return None
    scan = scan_module(_SCRIPT, False, tree)
    if unsafe:
        scan["ops"].append(["unsafe", ""])
    return scan


def _joined_argv(node: ast.BinOp) -> list[ast.expr]:
    argv: list[ast.expr] = []
    pending: list[ast.expr] = [node]
    sequence_type: type[ast.List] | type[ast.Tuple] | None = None
    while pending:
        part = pending.pop()
        if isinstance(part, ast.BinOp) and isinstance(part.op, ast.Add):
            pending.extend((part.right, part.left))
        elif isinstance(part, (ast.List, ast.Tuple)):
            if sequence_type is not None and type(part) is not sequence_type:
                return []
            sequence_type = type(part)
            argv.extend(part.elts)
        else:
            return []
    return argv


# A literal target joined to its flag, as in -mwgsextract_cli.leaf or -Imwgsextract_cli.leaf.
_ATTACHED_MODULE = re.compile(
    rf"-[^-cmWX]*m({re.escape(APP_PACKAGE)}(?:\.[\w.]+)?)", re.ASCII
)


def _computed_python_module(argv: list[ast.expr]) -> bool:
    if len(argv) < 2:
        return False
    executable = argv[0]
    if not (
        isinstance(executable, ast.Attribute)
        and executable.attr == "executable"
        and isinstance(executable.value, ast.Name)
        and executable.value.id == "sys"
    ):
        return False
    arguments = iter(argv[1:])
    opaque = False
    for argument in arguments:
        formatted = False
        if isinstance(argument, ast.JoinedStr):
            formatted = True
            opaque = True
            if argument.values:
                argument = argument.values[0]
        if not (isinstance(argument, ast.Constant) and isinstance(argument.value, str)):
            if formatted:
                return True
            opaque = True
            continue
        flag = argument.value
        if formatted and not flag:
            return True
        if flag.startswith("--"):
            if not formatted and flag == "--check-hash-based-pycs":
                next(arguments, None)
            continue
        if not flag.startswith("-") or (flag == "-" and not formatted):
            # This may be the value of an option held in a variable.
            if opaque:
                continue
            return False
        # Short options can be combined, as in -Im. These four take the rest
        # of the argument, or the next one, as their value.
        option = re.search(r"[cmWX]", flag)
        if formatted:
            # Interpolation can supply either -m or its attached target.
            if option is None or option[0] == "m":
                return True
            continue
        if option is None:
            continue
        if option[0] == "c":
            return False
        if option.end() < len(flag):
            if option[0] == "m":
                return False
            continue
        target = next(arguments, None)
        if option[0] == "m":
            # A list ending in -m gets its target from code outside the list.
            return not (
                isinstance(target, ast.Constant) and isinstance(target.value, str)
            )
    return False


def scan_module(name: str, is_package: bool, tree: ast.Module) -> FileScan:
    package = name if is_package else name.rpartition(".")[0]
    ops: dict[tuple[str, Any], None] = {}
    module_exports: dict[tuple[str, ...], None] = {}

    def add(kind: str, value: Any = "") -> None:
        ops[(kind, value)] = None

    def add_export(*parts: str) -> None:
        module_exports[parts] = None

    strings: set[str] = set()
    nodes, parents, all_nodes = _runtime_nodes_and_parents(tree)
    shadowed_names, names_by_id = _index_name_uses(nodes, parents)
    fragments = _literal_script_fragments(names_by_id, parents, shadowed_names)
    lazy_table: dict[str, str] = {}
    lazy_defined: list[str] = []
    authorized_lazy_call: ast.Call | None = None
    verified = _lazy_export_table(package, nodes, parents, tree)
    if verified is not None:
        lazy_table, authorized_lazy_call = verified
        lazy_defined = [
            sym
            for sym in _top_level_defined_names(tree)
            if sym not in lazy_table and sym != "__getattr__"
        ]
    builtin_names = {"__import__"}
    # The import of the loader may live in another concatenated/joined fragment.
    dynamic_names: set[str] = {"import_module"} if name == _SCRIPT else set()
    run_names = {"run_module"} if name == _SCRIPT else set()
    lazy_names = {"command_handler"}
    for node in _nodes_of(nodes, _IMPORTS):
        if (
            name == _SCRIPT
            and isinstance(node, ast.ImportFrom)
            and node.module == "runpy"
        ):
            run_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "run_module"
            )
        if isinstance(node, ast.ImportFrom) and node.module == "importlib":
            dynamic_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "import_module"
            )
        if isinstance(node, ast.ImportFrom) and node.module == "builtins":
            builtin_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "__import__"
            )
        if isinstance(node, ast.ImportFrom) and node.module == LAZY_LOADER:
            lazy_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "command_handler"
            )
    embedded_cli = False
    for node in _nodes_of(nodes, _SCANNED):
        if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.Call)):
            for kind, value in _embedded_ops(node, parents, names_by_id, fragments):
                if kind in {"statement", "import", "reference"} and (
                    value.startswith("tests.") or value in CLI_BOUNDARY
                ):
                    embedded_cli = True
                if kind == "bound_module":
                    attrs = None if value[1] is None else tuple(value[1])
                    add(kind, (value[0], attrs))
                else:
                    add(kind, tuple(value) if isinstance(value, list) else value)
        if isinstance(node, ast.Import):
            top_level = _is_module_level(node, parents)
            for alias in node.names:
                if name == _SCRIPT and _HOLE in alias.name:
                    add("unsafe")
                add("statement", alias.name)
                if alias.asname is not None:
                    attrs = _bound_literal_attrs(
                        alias.asname, shadowed_names, names_by_id, parents
                    )
                    add("bound_module", (alias.name, attrs))
                    if top_level:
                        add_export("module", alias.asname, alias.name)
                elif "." not in alias.name:
                    attrs = _bound_literal_attrs(
                        alias.name, shadowed_names, names_by_id, parents
                    )
                    add("bound_module", (alias.name, attrs))
                    if top_level:
                        add_export("module", alias.name, alias.name)
                else:
                    parts = alias.name.split(".")
                    if top_level:
                        add_export("module", parts[0], parts[0])
                    # Track chained attribute accesses on every prefix package
                    # reachable through the bound root (e.g. wgsextract_cli.api).
                    for length in range(2, len(parts) + 1):
                        prefix_mod = ".".join(parts[:length])
                        attrs = _dotted_chain_attrs(
                            parts[0],
                            tuple(parts[1:length]),
                            shadowed_names,
                            names_by_id,
                            parents,
                        )
                        if attrs is None or attrs:
                            add("bound_module", (prefix_mod, attrs))
        elif isinstance(node, ast.ImportFrom):
            top_level = _is_module_level(node, parents)
            prefix = node.module or ""
            if node.level:
                parts = package.split(".")
                prefix = ".".join(parts[: len(parts) - node.level + 1])
                if node.module:
                    prefix += "." + node.module
            add("statement", prefix)
            for alias in node.names:
                full = f"{prefix}.{alias.name}" if prefix else alias.name
                if name == _SCRIPT and _HOLE in full:
                    add("unsafe")
                add("statement", full)
                if prefix:
                    add("from_attr", (prefix, alias.name))
                if alias.name != "*":
                    local = alias.asname or alias.name
                    attrs = _bound_literal_attrs(
                        local, shadowed_names, names_by_id, parents
                    )
                    add("bound_module", (full, attrs))
                    if top_level:
                        add_export("from", local, prefix, alias.name, full)
                elif top_level and prefix:
                    add_export("star", prefix)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            strings.add(node.value)
            # Patch targets and subprocess -m are useful, but not proof of an import.
            if node.value.startswith(APP_PREFIX):
                add("reference", node.value)
            elif attached := _ATTACHED_MODULE.fullmatch(node.value):
                module_name = attached[1]
                if module_name == APP_PACKAGE or module_name in CLI_BOUNDARY:
                    # The CLI-group scan can't read arguments after this form.
                    add("unsafe")
                else:
                    add("reference", module_name)
            if (
                name.startswith("tests.")
                and node.value
                in {
                    "wgsextract",
                    "wgsextract-cli",
                    "wgsextract_cli",
                }
                and isinstance(parents.get(node), (ast.List, ast.Tuple))
            ):
                add("reference", CLI_MAIN)
        elif isinstance(node, (ast.List, ast.Tuple)):
            if _computed_python_module(node.elts):
                add("unsafe")
        elif isinstance(node, ast.BinOp):
            if _computed_python_module(_joined_argv(node)):
                add("unsafe")
        elif isinstance(node, ast.Call):
            if node is authorized_lazy_call:
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "create_subprocess_exec"
                or isinstance(func, ast.Name)
                and func.id == "create_subprocess_exec"
            ) and _computed_python_module(node.args):
                add("unsafe")
            if name == _SCRIPT and (
                isinstance(func, ast.Name)
                and func.id in run_names
                or isinstance(func, ast.Attribute)
                and func.attr == "run_module"
            ):
                module = _call_argument(node, 0, "mod_name")
                if (
                    isinstance(module, ast.Constant)
                    and isinstance(module.value, str)
                    and _HOLE not in module.value
                    and not _IMPORT_FORMAT.search(module.value)
                ):
                    add("import", module.value)
                    add("import", f"{module.value}.__main__")
                else:
                    add("unsafe")
                continue
            builtin = (isinstance(func, ast.Name) and func.id in builtin_names) or (
                isinstance(func, ast.Attribute) and func.attr == "__import__"
            )
            dynamic = (
                builtin
                or (isinstance(func, ast.Name) and func.id in dynamic_names)
                or (isinstance(func, ast.Attribute) and func.attr == "import_module")
            )
            lazy = isinstance(func, ast.Name) and func.id in lazy_names
            if not (dynamic or lazy):
                continue
            if builtin and (level := _call_argument(node, 4, "level")) is not None:
                if not (isinstance(level, ast.Constant) and level.value == 0):
                    add("unsafe")
                    continue
            argument = _call_argument(node, 0, "module" if lazy else "name")
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                target = argument.value
                if name == _SCRIPT and (
                    _HOLE in target or _IMPORT_FORMAT.search(target)
                ):
                    add("unsafe")
                if argument.value.startswith("."):
                    supplied = _call_argument(node, 1, "package")
                    if isinstance(supplied, ast.Constant) and isinstance(
                        supplied.value, str
                    ):
                        anchor = supplied.value
                    elif (
                        isinstance(supplied, ast.Name) and supplied.id == "__package__"
                    ):
                        anchor = package
                    else:
                        add("unsafe")
                        continue
                    try:
                        target = resolve_name(target, anchor)
                    except ImportError:
                        add("unsafe")
                        continue
                add("import", target)
                if (
                    builtin
                    and (names := _call_argument(node, 3, "fromlist")) is not None
                ):
                    if isinstance(names, ast.Constant) and names.value is None:
                        continue
                    if not isinstance(names, (ast.List, ast.Tuple)):
                        add("unsafe")
                        continue
                    for item in names.elts:
                        if (
                            isinstance(item, ast.Constant)
                            and isinstance(item.value, str)
                            and item.value != "*"
                        ):
                            add("import", f"{target}.{item.value}")
                        else:
                            add("unsafe")
            elif name == LAZY_LOADER:
                # Resolved at command_handler call sites, not on this shared
                # execution wrapper (which must not depend on every command).
                if not (
                    isinstance(argument, ast.Attribute)
                    and isinstance(argument.value, ast.Name)
                    and argument.value.id == "self"
                    and argument.attr == "_module"
                ):
                    add("unsafe")
            elif name == COMMAND_REGISTRY:
                pairs = registry_command_map(tree, argument)
                if pairs is None:
                    add("unsafe")
                else:
                    add("registry", pairs)
            else:
                add("unsafe")
    lazy_entrypoint: str | None = None
    if name == CLI_MAIN and _is_verified_lazy_main(tree, nodes):
        lazy_entrypoint = "main"
    elif name == CLI_PARSER and _is_verified_lazy_parser(tree, nodes):
        lazy_entrypoint = "parser"
    elif name == CLI_HELPERS and _is_verified_cli_helpers(tree, nodes):
        lazy_entrypoint = "cli_helpers"
    elif name == IN_PROCESS_CLI and _is_verified_in_process_cli(tree):
        lazy_entrypoint = "in_process_cli"
    elif name == VCF_CLI_HELPERS and _is_verified_vcf_cli_helpers(tree):
        lazy_entrypoint = "vcf_cli_helpers"
    cli_groups: list[str] | None = None
    local_cli_wrappers: dict[str, str] = {}
    verified_cli_boundaries: list[str] = []
    if name not in CLI_BOUNDARY and not embedded_cli:
        cli_groups, local_cli_wrappers, verified_cli_boundaries = _scan_cli_groups(
            name,
            package,
            tree,
            nodes,
            parents,
            shadowed_names,
            names_by_id,
            dynamic_names=dynamic_names,
            builtin_names=builtin_names,
        )
    return {
        "ops": [
            [
                kind,
                [
                    value[0],
                    list(value[1]) if isinstance(value[1], tuple) else value[1],
                ]
                if kind == "bound_module"
                else (
                    [list(item) for item in value]
                    if kind == "registry"
                    else (list(value) if isinstance(value, tuple) else value)
                ),
            ]
            for kind, value in ops
        ],
        "strings": sorted(strings),
        "lazy_exports": lazy_table,
        "lazy_defined": lazy_defined,
        "module_exports": [list(entry) for entry in module_exports],
        "lazy_cli_entrypoint": lazy_entrypoint,
        "cli_groups": cli_groups,
        "local_cli_wrappers": local_cli_wrappers,
        "verified_cli_boundaries": verified_cli_boundaries,
        "overrides_monkeypatch_fixture": _overrides_monkeypatch_fixture(
            tree, all_nodes=all_nodes
        ),
    }


def registry_command_map(
    tree: ast.Module, argument: ast.AST | None
) -> tuple[tuple[str, str], ...] | None:
    """Resolve #804's finite CommandRegistration comprehension into ``(cli_name, module)`` pairs.

    Verifies the complete top-level ``COMMAND_MODULES = tuple(CommandRegistration(...) for ...)``
    contract with no rebinding, augmentation, mutation, or extra ``CommandRegistration`` calls.
    """
    if not (
        isinstance(argument, ast.JoinedStr)
        and len(argument.values) == 2
        and isinstance(argument.values[0], ast.Constant)
        and argument.values[0].value == REGISTRATION_PREFIX
        and isinstance(argument.values[1], ast.FormattedValue)
        and isinstance(argument.values[1].value, ast.Attribute)
        and ast.unparse(argument.values[1].value) == "self.module"
    ):
        return None
    # Verify COMMAND_MODULES is assigned exactly once at top level and never mutated/rebound.
    cm_assigns: list[ast.Assign | ast.AnnAssign] = []
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and stmt.targets[0].id == "COMMAND_MODULES"
        ):
            cm_assigns.append(stmt)
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "COMMAND_MODULES"
            and stmt.value is not None
        ):
            cm_assigns.append(stmt)
    if len(cm_assigns) != 1:
        return None
    cm_stmt = cm_assigns[0]
    cm_target = (
        cm_stmt.targets[0] if isinstance(cm_stmt, ast.Assign) else cm_stmt.target
    )
    parents = {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }
    # Reject any import-time / definition-time consumer of COMMAND_MODULES
    # (including ClassDef bodies, FunctionDef decorators/defaults/annotations —
    # ONLY FunctionDef.body / AsyncFunctionDef.body statements are skipped).
    def_body_nodes: set[ast.AST] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for bstmt in node.body:
                def_body_nodes.update(ast.walk(bstmt))
    for node in ast.walk(tree):
        if _is_non_name_rebind(node, "COMMAND_MODULES"):
            return None
        if isinstance(node, ast.Name) and node.id == "COMMAND_MODULES":
            if node is cm_target:
                continue
            if node not in def_body_nodes:
                return None
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                return None
            p = parents.get(node)
            if isinstance(p, (ast.AugAssign, ast.Attribute, ast.Subscript)):
                return None
    rhs = cm_stmt.value
    if not (
        isinstance(rhs, ast.Call)
        and isinstance(rhs.func, ast.Name)
        and rhs.func.id == "tuple"
        and len(rhs.args) == 1
        and not rhs.keywords
        and isinstance(rhs.args[0], ast.GeneratorExp)
    ):
        return None
    gen_node = rhs.args[0]
    # Reject any CommandRegistration(...) call outside this single verified comprehension.
    cr_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "CommandRegistration"
    ]
    if len(cr_calls) != 1 or cr_calls[0] is not gen_node.elt:
        return None
    if not (
        isinstance(gen_node.elt, ast.Call)
        and isinstance(gen_node.elt.func, ast.Name)
        and gen_node.elt.func.id == "CommandRegistration"
        and gen_node.elt.args
        and isinstance(gen_node.elt.args[0], ast.Name)
        and len(gen_node.generators) == 1
    ):
        return None
    generator = gen_node.generators[0]
    if (
        not isinstance(generator.target, ast.Name)
        or generator.target.id != gen_node.elt.args[0].id
        or generator.ifs
        or not isinstance(generator.iter, (ast.Tuple, ast.List))
    ):
        return None
    overrides: dict[str, str] = {}
    if len(gen_node.elt.args) == 2 and not gen_node.elt.keywords:
        name_expr = gen_node.elt.args[1]
        if not (
            isinstance(name_expr, ast.Call)
            and isinstance(name_expr.func, ast.Attribute)
            and name_expr.func.attr == "get"
            and isinstance(name_expr.func.value, ast.Dict)
            and len(name_expr.args) == 2
            and isinstance(name_expr.args[0], ast.Name)
            and name_expr.args[0].id == generator.target.id
            and isinstance(name_expr.args[1], ast.Name)
            and name_expr.args[1].id == generator.target.id
            and not name_expr.keywords
        ):
            return None
        for k_node, v_node in zip(
            name_expr.func.value.keys, name_expr.func.value.values, strict=True
        ):
            if not (
                isinstance(k_node, ast.Constant)
                and isinstance(k_node.value, str)
                and isinstance(v_node, ast.Constant)
                and isinstance(v_node.value, str)
            ):
                return None
            overrides[k_node.value] = v_node.value
    elif len(gen_node.elt.args) != 1 or gen_node.elt.keywords:
        return None
    pairs: list[tuple[str, str]] = []
    seen_names: set[str] = set()
    for item in generator.iter.elts:
        if not isinstance(item, ast.Constant) or not isinstance(item.value, str):
            return None
        cli_name = overrides.get(item.value, item.value)
        if cli_name in seen_names:
            return None
        seen_names.add(cli_name)
        pairs.append((cli_name, REGISTRATION_PREFIX + item.value))
    return tuple(pairs)


def registry_targets(
    tree: ast.Module, argument: ast.AST | None
) -> tuple[str, ...] | None:
    """Resolve #804's finite CommandRegistration comprehension explicitly."""
    pairs = registry_command_map(tree, argument)
    return None if pairs is None else tuple(target for _, target in pairs)


def _scan_files(files: dict[str, Path]) -> dict[str, FileScan | None]:
    """Scan each file once per content; None marks an unreadable module."""
    keys: dict[str, str] = {}
    sources: dict[str, bytes] = {}
    scans: dict[str, FileScan | None] = {}
    for name, file in files.items():
        try:
            sources[name] = file.read_bytes()
        except OSError:
            scans[name] = None
            continue
        package = b"1" if file.name == "__init__.py" else b"0"
        keys[name] = digest(_SCANNER, name.encode(), package, sources[name])

    def build(missing: set[str]) -> dict[str, FileScan | None]:
        built: dict[str, FileScan | None] = {}
        for name, key in keys.items():
            if key not in missing or key in built:
                continue
            try:
                # As Path.read_text: UTF-8 with universal newlines.
                text = sources[name].decode("utf-8")
                text = text.replace("\r\n", "\n").replace("\r", "\n")
                built[key] = scan_module(
                    name, files[name].name == "__init__.py", ast.parse(text)
                )
            except (SyntaxError, ValueError):
                built[key] = None
        return built

    entries = shared_entries("file-scans", set(keys.values()), build)
    scans.update((name, entries[key]) for name, key in keys.items())
    return scans
