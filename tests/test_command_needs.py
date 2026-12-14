"""The per-command tools and runtime classes that help publishes stay true to the code."""

import ast
import dis
import functools
import json
import os
import re
import textwrap
import types
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from tests import dependency_scan as ds
from tests.dependency_scan import Scan, tool_vocabulary
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.cli import help as cli_help
from wgsextract_cli.cli import parser
from wgsextract_cli.cli.dispatch import checks_alignment_input
from wgsextract_cli.commands._command_needs import (
    COMMAND_NEEDS,
    HOURS,
    RUNTIME_LIMITS,
    RUNTIMES,
)
from wgsextract_cli.commands._help_catalog import COMMAND_HELP
from wgsextract_cli.core.warnings import EXPECTED_TIME
from wgsextract_cli.main import main

_INTERESTING_NAMES = ds.CHECKS | ds.PROBES | ds.RUNNERS | {"print_warning"}


def _contains_vocab_str(value: object, vocab: Mapping[str, str]) -> bool:
    if isinstance(value, str):
        return value in vocab
    if isinstance(value, (tuple, frozenset)):
        return any(_contains_vocab_str(item, vocab) for item in value)
    return False


def _add_vocab_strs(value: object, vocab: Mapping[str, str], out: set[str]) -> None:
    if isinstance(value, str):
        if value in vocab:
            out.add(value)
    elif isinstance(value, (tuple, frozenset)):
        for item in value:
            _add_vocab_strs(item, vocab, out)


def _import_fromlist_const_indices(code: types.CodeType) -> set[int]:
    """Return co_consts indices used only as ``from ... import ...`` fromlists."""
    indices: set[int] = set()
    prev_const: int | None = None
    for instr in dis.get_instructions(code):
        if instr.opname == "IMPORT_NAME" and prev_const is not None:
            indices.add(prev_const)
        prev_const = instr.arg if instr.opname == "LOAD_CONST" else None
    return indices


def _walk_code(
    code: types.CodeType,
    vocab: Mapping[str, str],
    names: set[str],
    strs: set[str],
) -> None:
    names.update(code.co_names)
    consts = code.co_consts
    has_vocab_tuple = any(
        isinstance(c, tuple) and _contains_vocab_str(c, vocab) for c in consts
    )
    skip = _import_fromlist_const_indices(code) if has_vocab_tuple else ()
    for idx, const in enumerate(consts):
        if isinstance(const, types.CodeType):
            _walk_code(const, vocab, names, strs)
        elif idx not in skip:
            _add_vocab_strs(const, vocab, strs)


def _max_lineno(code: types.CodeType) -> int:
    highest = code.co_firstlineno
    for _, _, line in code.co_lines():
        if line is not None and line > highest:
            highest = line
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            sub = _max_lineno(const)
            if sub > highest:
                highest = sub
    return highest


def _fast_scan_handlers(
    handlers: Mapping[str, Callable[..., Any]],
) -> dict[str, Scan]:
    """Equivalent to ``dependency_scan.scan_handlers`` without parsing ASTs for
    functions that neither invoke tool checks/runners nor forward parameters."""
    vocab = tool_vocabulary()
    orig_definition = ds._definition
    file_lines: dict[str, list[str]] = {}

    @functools.cache
    def fast_definition(func: Callable[..., Any]) -> ast.AST | None:
        code = getattr(func, "__code__", None)
        if code is None or code.co_name == "<lambda>":
            return orig_definition(func)
        filename = code.co_filename
        lines = file_lines.get(filename)
        if lines is None:
            try:
                lines = (
                    Path(filename).read_text(encoding="utf-8").splitlines(keepends=True)
                )
            except OSError:
                return orig_definition(func)
            file_lines[filename] = lines
        start = code.co_firstlineno - 1
        if start < 0 or start >= len(lines):
            return orig_definition(func)
        first_line = lines[start]
        stripped = first_line.lstrip()
        if not (stripped.startswith("def ") or stripped.startswith("async def ")):
            return orig_definition(func)
        base_indent = len(first_line) - len(stripped)
        end = min(len(lines), _max_lineno(code))
        while end < len(lines):
            line = lines[end]
            s = line.lstrip()
            if s and not s.startswith("#") and (len(line) - len(s)) <= base_indent:
                break
            end += 1
        try:
            tree = ast.parse(
                textwrap.dedent("".join(lines[start:end])), filename=filename
            )
        except SyntaxError:
            return orig_definition(func)
        if tree.body and isinstance(
            tree.body[0], (ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            return tree.body[0]
        return orig_definition(func)

    def fast_function_scan(
        func: types.FunctionType,
    ) -> tuple[Scan, list[types.FunctionType]]:
        names: set[str] = set()
        strs: set[str] = set()
        _walk_code(func.__code__, vocab, names, strs)
        if names & _INTERESTING_NAMES:
            return ds._function_scan(func)

        scope = func.__globals__

        targets = [
            cell.cell_contents
            for cell in func.__closure__ or ()
            if isinstance(cell.cell_contents, types.FunctionType)
        ]
        containers: list[Any] = []
        for name in names:
            value = scope.get(name)
            if isinstance(value, types.FunctionType):
                if value.__module__.startswith("wgsextract_cli"):
                    targets.append(value)
            elif isinstance(value, (types.ModuleType, type)):
                containers.append(value)
        seen_containers: set[int] = set()
        while containers:
            obj = containers.pop()
            oid = id(obj)
            if oid in seen_containers:
                continue
            seen_containers.add(oid)
            obj_dict = getattr(obj, "__dict__", None)
            if obj_dict is None:
                continue
            for name in names:
                if name not in obj_dict:
                    continue
                value = obj_dict[name]
                if isinstance(value, types.FunctionType):
                    if value.__module__.startswith("wgsextract_cli"):
                        targets.append(value)
                elif isinstance(value, (types.ModuleType, type)):
                    containers.append(value)

        for target in targets:
            if ds._forwarded_param(target) is not None:
                return ds._function_scan(func)
        return Scan(mentioned=strs), targets

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ds, "_definition", fast_definition)
        lookup = functools.cache(fast_function_scan)
        return {
            path: ds._scan(handler, lookup, vocab) for path, handler in handlers.items()
        }


@pytest.fixture(scope="module")
def entries() -> list[cli_help.CommandEntry]:
    return cli_help.command_index(parser.build_parser()[0])


@pytest.fixture(scope="module")
def scans(
    entries: list[cli_help.CommandEntry], tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Scan]:
    cache_file = shared_basetemp_cache(tmp_path_factory, "command-needs") / "scans.json"
    if cache_file.is_file():
        try:
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
            return {
                path: Scan(
                    set(row["checked"]),
                    set(row["optional"]),
                    set(row["mentioned"]),
                    set(row["warning_keys"]),
                )
                for path, row in payload.items()
            }
        except (OSError, ValueError, KeyError, TypeError):
            pass
    computed = _fast_scan_handlers(
        {entry.path: entry.parser._defaults["func"] for entry in entries}
    )
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_file.with_name(f"{cache_file.name}.{os.getpid()}.tmp")
    tmp.write_text(
        json.dumps(
            {
                path: {
                    "checked": sorted(s.checked),
                    "optional": sorted(s.optional),
                    "mentioned": sorted(s.mentioned),
                    "warning_keys": sorted(s.warning_keys),
                }
                for path, s in computed.items()
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    os.replace(tmp, cache_file)
    return computed


def test_every_runnable_command_declares_its_needs(entries):
    paths = {entry.path for entry in entries}
    assert sorted(paths - set(COMMAND_NEEDS)) == [], "commands without needs"
    assert sorted(set(COMMAND_NEEDS) - paths) == [], "needs for unknown commands"
    vocab = set(tool_vocabulary().values())
    for path, needs in COMMAND_NEEDS.items():
        assert needs.runtime in RUNTIMES, path
        assert set(needs.tools) <= vocab, path
        assert set(needs.optional) <= vocab, path
        assert not set(needs.tools) & set(needs.optional), path


def _preflight(path: str) -> set[str]:
    """samtools, when the documented examples give the BAM/CRAM ``--input``
    that the CLI checks with ``samtools quickcheck`` before the handler runs."""
    examples = " ".join(COMMAND_HELP[path].examples)
    alignment = re.search(r"(--input|-i) \S+\.(bam|cram)\b", examples)
    return {"samtools"} if alignment and checks_alignment_input(path) else set()


def test_declared_tools_are_those_the_command_uses(scans):
    """The published tools match what the command's code reaches.

    ``tools`` are those every documented run checks for; ``optional`` are those
    only some options or inputs check, probe for or run. Every tool the code
    checks, probes or runs is declared one way or the other, and a declared
    optional tool must at least be named in the code (an option's choices).
    """
    wrong = {}
    for path, found in scans.items():
        needs = COMMAND_NEEDS[path]
        tools, declared = set(needs.tools), {*needs.tools, *needs.optional}
        preflight = _preflight(path)
        reached = found.checked | found.optional | preflight
        if not (
            preflight <= tools <= found.checked | preflight
            and reached <= declared <= reached | found.mentioned
        ):
            wrong[path] = {
                "declared": sorted(needs.tools),
                "optional": sorted(needs.optional),
                "checked": sorted(found.checked | preflight),
                "reached": sorted(reached),
            }
    assert wrong == {}


def test_runtime_classes_agree_with_the_gui_time_estimates(scans):
    """A command that warns with a GUI time estimate is in that estimate's class."""
    mismatched = {}
    for path, found in scans.items():
        needs = COMMAND_NEEDS[path]
        for key in found.warning_keys & set(EXPECTED_TIME):
            seconds = EXPECTED_TIME[key]
            expected = next(
                (cls for cls, limit in RUNTIME_LIMITS.items() if seconds < limit),
                HOURS,
            )
            if needs.runtime != expected:
                mismatched[path] = (key, seconds, needs.runtime)
    assert mismatched == {}


def test_help_publishes_the_needs_in_text_and_json(capsys):
    needs = COMMAND_NEEDS["call sv"]
    with pytest.raises(SystemExit):
        main(["call", "sv", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    for tool in (*needs.tools, *needs.optional, needs.runtime):
        assert tool in text

    main(["help", "--all", "--json", "--full"])
    commands = json.loads(capsys.readouterr().out)["commands"]
    for command in commands:
        declared = COMMAND_NEEDS[command["path"]]
        assert command["tools"] == list(declared.tools)
        assert command["optional_tools"] == list(declared.optional)
        assert command["runtime"] == declared.runtime
