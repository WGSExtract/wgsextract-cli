"""Text files the CLI writes end lines with \\n on every platform.

Python's text mode writes \\r\\n on Windows unless `newline=` says otherwise, so
the same command made different files there: microarray kits with \\r\\n headers
over \\n genotype rows, and region and target lists that htslib tools read. Every
text-mode write in the package must pass `newline=` (normally "\\n").
The generators run by scripts/regen.py must explicitly choose LF to avoid
Windows-only diffs.
"""

import ast
import re
from pathlib import Path

from scripts.regen import GENERATOR_COMMANDS

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "wgsextract_cli"
WRITE_MODES = {"w", "a", "x", "w+", "a+", "x+", "r+", "wt", "at", "xt"}
_CALL_RE = re.compile(r"\b(write_text|fdopen|open)\s*([()#\\])")
_PAREN_TOKEN_RE = re.compile(r"""[()"'#]""")


def _mode(call: ast.Call, position: int) -> str | None:
    """The call's mode argument, when it's a string literal."""
    for keyword in call.keywords:
        if keyword.arg == "mode":
            node: ast.expr | None = keyword.value
            break
    else:
        node = call.args[position] if len(call.args) > position else None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _text_writes_without_newline(
    tree: ast.AST, *, require_lf: bool = False
) -> list[int]:
    lines = []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        if any(
            keyword.arg == "newline"
            and (
                not require_lf
                or isinstance(keyword.value, ast.Constant)
                and keyword.value.value == "\n"
            )
            for keyword in call.keywords
        ):
            continue
        func = call.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name == "write_text":
            lines.append(call.lineno)
        elif name in {"open", "fdopen"}:
            # open(path, mode), os.fdopen(fd, mode), Path(...).open(mode),
            # gzip.open(path, mode).
            path_method = isinstance(func, ast.Attribute) and not (
                isinstance(func.value, ast.Name)
                and func.value.id in {"os", "io", "gzip", "bz2", "lzma", "codecs"}
            )
            mode = _mode(call, 0 if path_method else 1)
            if mode in WRITE_MODES:
                lines.append(call.lineno)
    return lines


def _find_call_end(text: str, lparen: int) -> int | None:
    """Return the index of the ')' matching '(' at ``lparen``, or ``None`` on
    syntax that should fall back to a full ``ast.parse``."""
    depth = 0
    pos = lparen
    length = len(text)
    while True:
        match = _PAREN_TOKEN_RE.search(text, pos)
        if match is None:
            return None
        ch = match.group(0)
        idx = match.start()
        if ch == "(":
            depth += 1
            pos = idx + 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return idx
            pos = idx + 1
        elif ch == "#":
            newline = text.find("\n", idx)
            if newline == -1:
                return None
            pos = newline + 1
        else:
            if text[idx : idx + 3] == ch * 3:
                return None
            quote = ch
            cursor = idx + 1
            while cursor < length:
                cur = text[cursor]
                if cur == "\\":
                    cursor += 2
                elif cur == quote:
                    cursor += 1
                    break
                elif cur == "\n":
                    return None
                else:
                    cursor += 1
            else:
                return None
            pos = cursor


def _has_required_newline(call: ast.Call, *, require_lf: bool) -> bool:
    return any(
        keyword.arg == "newline"
        and (
            not require_lf
            or isinstance(keyword.value, ast.Constant)
            and keyword.value.value == "\n"
        )
        for keyword in call.keywords
    )


def _may_have_offending_write(text: str, *, require_lf: bool = False) -> bool:
    """Sound prefilter: returns ``False`` only when every candidate call in
    ``text`` is provably exempt from ``_text_writes_without_newline``."""
    if not text.isascii():
        return True
    if "open" not in text and "write_text" not in text:
        return False
    for match in _CALL_RE.finditer(text):
        name, follower = match.group(1), match.group(2)
        if follower != "(":
            return True
        lparen = match.start(2)
        end = _find_call_end(text, lparen)
        if end is None:
            return True
        try:
            expr = ast.parse("f" + text[lparen : end + 1], mode="eval")
        except SyntaxError:
            return True
        call = expr.body
        if not (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "f"
        ):
            return True
        if _has_required_newline(call, require_lf=require_lf):
            continue
        if name == "write_text":
            return True
        if any(
            isinstance(arg, ast.Constant)
            and isinstance(arg.value, str)
            and arg.value in WRITE_MODES
            for arg in call.args[:2]
        ):
            return True
        if any(
            kw.arg == "mode"
            and isinstance(kw.value, ast.Constant)
            and isinstance(kw.value.value, str)
            and kw.value.value in WRITE_MODES
            for kw in call.keywords
        ):
            return True
    return False


def _offending_lines(source: Path, *, require_lf: bool = False) -> list[int]:
    text = source.read_text(encoding="utf-8")
    if not _may_have_offending_write(text, require_lf=require_lf):
        return []
    tree = ast.parse(text, str(source))
    return _text_writes_without_newline(tree, require_lf=require_lf)


def test_text_writes_choose_their_line_endings() -> None:
    offenders = []
    for source in sorted(PACKAGE.rglob("*.py")):
        offenders += [
            f"{source.relative_to(PACKAGE.parent)}:{line}"
            for line in _offending_lines(source)
        ]
    assert not offenders, (
        "text-mode writes without newline= (they write \\r\\n on Windows):\n"
        + "\n".join(offenders)
    )


def test_1469_regeneration_writes_lf() -> None:
    offenders: list[str] = []
    for source, *_ in GENERATOR_COMMANDS:
        offenders.extend(
            f"{source}:{line}"
            for line in _offending_lines(ROOT / source, require_lf=True)
        )
    assert not offenders, 'generated text writes must use newline="\\n":\n' + "\n".join(
        offenders
    )


def test_2186_extended_ystr_builder_chooses_line_endings() -> None:
    source = ROOT / "scripts" / "build_ystr_extended_panel.py"
    assert not _offending_lines(source)


def test_checker_finds_each_form() -> None:
    snippet = (
        "open(p, 'w')\n"
        "open(p, mode='a')\n"
        "os.fdopen(fd, 'w')\n"
        "Path(p).open('w')\n"
        "gzip.open(p, 'wt')\n"
        "p.write_text(s)\n"
        "open(p, 'w', newline='\\n')\n"
        "open(p, 'wb')\n"
        "open(p)\n"
        "p.write_text(s, newline='\\n')\n"
    )
    tree = ast.parse(snippet)
    assert _text_writes_without_newline(tree) == [1, 2, 3, 4, 5, 6]
    for offending in (
        "open(p, 'w')\n",
        "open(p, mode='a')\n",
        "os.fdopen(fd, 'w')\n",
        "Path(p).open('w')\n",
        "gzip.open(p, 'wt')\n",
        "p.write_text(s)\n",
        "(open)(p, 'w')\n",
        "open\\\n(p, 'w')\n",
        "open  # comment\n(p, 'w')\n",
        "open(open(p, 'w'), 'r')\n",
        "ｏｐｅｎ(p, 'w')\n",
    ):
        assert _may_have_offending_write(offending)
    assert _text_writes_without_newline(ast.parse("ｏｐｅｎ(p, 'w')\n")) == [1]
    assert not _may_have_offending_write(
        "open(p, 'w', newline='\\n')\n"
        "open(p, 'wb')\n"
        "open(p)\n"
        "p.write_text(s, newline='\\n')\n"
    )
    assert _may_have_offending_write("open(p, 'w', newline='')\n", require_lf=True)
