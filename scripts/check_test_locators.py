"""Check literal GUI test locators against current English UI text (Python 3.11+)."""

from __future__ import annotations

import argparse
import re
import sys
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from html import unescape
from itertools import chain
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
ENGLISH_CATALOGS = (
    "gui/resources/BuiltinStrings/strings.en.toml",
    "gui/examples/WGSExtract/strings/strings.en.toml",
)
TEST_DIRS = ("gui/next/tests", "gui/app/tests")
TYPESCRIPT_SUFFIXES = {".ts", ".mts", ".cts"}
TEST_SUFFIXES = {".js", ".mjs", ".cjs"} | TYPESCRIPT_SUFFIXES
RENDER_DIRS = ("gui/next/src", "gui/app/web/src/client")
RENDER_ENTRYPOINTS = (
    "gui/next/index.html",
    "gui/app/web/index.html",
    "gui/app/web/viewer.html",
)
METHODS = {"getByRole", "getByText", "getByLabel", "getByPlaceholder"}

_LINE_TERMINATOR_CHARS = r"\n\r\u2028\u2029"
_LINE_TERMINATOR = re.compile(rf"[{_LINE_TERMINATOR_CHARS}]")
_LITERALS_AND_COMMENTS = (
    rf"(?P<comment>//[^{_LINE_TERMINATOR_CHARS}]*|/\*[\s\S]*?\*/)"
    r"|\"(?:\\[\s\S]|[^\"\\\n])*\"|'(?:\\[\s\S]|[^'\\\n])*'|`(?:\\[\s\S]|[^`\\])*`"
)
_REGEX_SOURCE = r"/(?![/*])(?:\\[^\n]|\[(?:\\[^\n]|[^\]\\\n])*\]|[^/\[\\\n])+/[a-z]*"
# Keep operators intact where their individual characters would change
# expression or type context. Angle brackets are split for nested generics.
_PUNCTUATION_AND_WORDS = r"|=>|\.\.\.|\+\+|--|&&|\|\||\?\?|[\w$]+|\S"
_TOKENS = re.compile(_LITERALS_AND_COMMENTS + _PUNCTUATION_AND_WORDS)
_EXPRESSION_TOKENS = re.compile(
    _LITERALS_AND_COMMENTS + rf"|(?P<regex>{_REGEX_SOURCE})" + _PUNCTUATION_AND_WORDS
)
_REGEX_PREFIX_PUNCTUATION = set("(:,=[!&|?;{~^<>+*-/%") | {
    "=>",
    "...",
    "&&",
    "||",
    "??",
}
_REGEX_PREFIX_WORDS = {
    "await",
    "case",
    "default",
    "delete",
    "do",
    "else",
    "in",
    "instanceof",
    "new",
    "return",
    "throw",
    "typeof",
    "void",
    "yield",
}
# Render fallbacks include mixed HTML and Svelte; don't treat markup such as
# a closing tag as a JavaScript operator followed by a regex.
_RENDER_LITERALS = re.compile(
    _LITERALS_AND_COMMENTS + r"|(?<=[(:,=\[!&|?;{])\s*" + _REGEX_SOURCE
)
_ESCAPE = re.compile(r"\\(u\{[\da-fA-F]+\}|u[\da-fA-F]{4}|x[\da-fA-F]{2}|[\s\S])")
_INTERPOLATION = re.compile(r"\\[\s\S]|(\$\{)")
_ALLOW = re.compile(r"//[ \t]*locator-guard:[ \t]*dynamic[ \t]+.*\w")
_CLOSERS = {"(": ")", "[": "]", "{": "}"}
_STATEMENT_HEAD_WORDS = {"if", "while", "for", "with"}
_IDENTIFIER = re.compile(r"[^\W\d][\w$]*|\$[\w$]*")
_DECLARATION_WORDS = {"const", "let", "var"}
_TYPE_ASSERTIONS = {"as", "satisfies"}
_TYPE_INTRODUCERS = _TYPE_ASSERTIONS | {"extends", "implements"}
_TYPE_OPERAND_PREFIXES = _TYPE_INTRODUCERS | set("(:=[<,?&|") | {"=>", "..."}
_TYPE_WORD_PREFIXES = _TYPE_INTRODUCERS | {
    "keyof",
    "typeof",
    "readonly",
    "infer",
    "asserts",
    "is",
}
_TYPE_CLOSERS = {")", "]", "}", ">"}
_ESCAPE_CHARS = dict(zip("bfnrtv0", "\b\f\n\r\t\v\0", strict=True)) | {"\n": ""}
_PLACEHOLDER = re.compile(r"%\{\w+\}|\{\{\w+(?:\.\w+)*\}\}")
_STATIC_WORD = re.compile(r"[^\W\d_]+")
# Do not swallow a composed label's middle-dot separators. When a single
# static word bounds an edge slot, infer a short value, not arbitrary prose.
_SLOT = r"[^·]{1,40}?"
_SHORT_SLOT = r"[^ ·]{1,40}(?: [^ ·]{1,40})?"
_SVELTE_TEXT = re.compile(r">\s*([^<>{}]+?)\s*</[a-zA-Z]")
_LOCATOR_ATTRIBUTE = re.compile(r"""\s(?:aria-label|placeholder)\s*=\s*(["'])(.*?)\1""")


def _literal(token: str) -> str | None:
    if len(token) < 2 or token[0] not in "\"'`" or token[-1] != token[0]:
        return None
    value = token[1:-1]
    if token[0] == "`" and any(m[1] for m in _INTERPOLATION.finditer(value)):
        return None

    def unescape(match: re.Match[str]) -> str:
        escape = match[1]
        if len(escape) > 1:
            return chr(int(escape[1:].strip("{}"), 16))
        return _ESCAPE_CHARS.get(escape, escape)

    return _ESCAPE.sub(unescape, value)


def _parts(tokens: list[str], start: int) -> Iterator[tuple[int, int]]:
    """Yield half-open spans of top-level arguments or object properties."""
    closers = [_CLOSERS[tokens[start]]]
    first = start + 1
    for position in range(first, len(tokens)):
        token = tokens[position]
        if token in _CLOSERS:
            closers.append(_CLOSERS[token])
        elif token == closers[-1]:
            closers.pop()
            if not closers:
                if first < position:
                    yield first, position
                return
        elif len(closers) == 1 and token == ",":
            yield first, position
            first = position + 1


@dataclass
class _TypeContext:
    closer: str = ""
    in_type: bool = False
    type_container: bool = False
    in_declaration: bool = False
    in_heritage: bool = False
    expect_binding: bool = False
    after_binding: bool = False
    conditional_types: int = 0

    def consume_binding_token(self, token: str, previous: str) -> bool:
        """Recognize a colon after a declaration or parameter binding."""
        annotates_binding = token == ":" and self.after_binding
        if token in _DECLARATION_WORDS and previous != "." and not self.in_type:
            self.in_declaration = True
            self.expect_binding = True
            self.after_binding = False
        elif token == ",":
            self.expect_binding = self.in_declaration or self.closer == ")"
            self.after_binding = False
        elif token != "...":
            self.after_binding = (
                self.expect_binding and bool(_IDENTIFIER.fullmatch(token))
            ) or (self.after_binding and token == "?")
            self.expect_binding = False
        return annotates_binding


def _continues_type(token: str, previous: str) -> bool:
    if token in {".", "&", "|", "=>", "...", "is"} or token[0] in "\"'`0123456789":
        return True
    # Adjacent operands can belong to a new, semicolonless statement.
    return bool(_IDENTIFIER.fullmatch(token)) and (
        previous in _TYPE_WORD_PREFIXES
        or (previous not in _TYPE_CLOSERS and not _IDENTIFIER.fullmatch(previous))
    )


def _advance_type_context(
    contexts: list[_TypeContext],
    token: str,
    previous: str,
    before_previous: str,
    *,
    after_operand: bool,
) -> bool:
    """Track local TS type positions and report whether this token closes a generic."""
    context = contexts[-1]
    if token == context.closer:
        contexts.pop()
        return token == ">"

    if (
        token == "<"
        and context.in_type
        and (_IDENTIFIER.fullmatch(previous) or previous in _TYPE_OPERAND_PREFIXES)
    ):
        contexts.append(_TypeContext(">", in_type=True, type_container=True))
        return False

    if token in _CLOSERS:
        # A brace after a heritage type starts the class body, not a type literal.
        in_type = context.in_type and (
            token != "{" or previous in _TYPE_OPERAND_PREFIXES
        )
        context.after_binding = context.expect_binding and token in {"[", "{"}
        context.expect_binding = False
        if not in_type:
            context.in_type = context.in_heritage = False
            context.conditional_types = 0
        contexts.append(
            _TypeContext(_CLOSERS[token], in_type, in_type, expect_binding=token == "(")
        )
        return False

    annotates_binding = context.consume_binding_token(token, previous)
    if token in {"extends", "implements"} and previous != ".":
        if context.in_type and token == "extends":
            context.conditional_types += 1
        context.in_heritage |= not context.in_type
        context.in_type = True
    elif (token in _TYPE_ASSERTIONS and after_operand and previous != ".") or (
        annotates_binding
        or (
            token == "="
            and before_previous == "type"
            and _IDENTIFIER.fullmatch(previous)
        )
    ):
        context.in_type = True
    elif token == ",":
        context.in_type = context.type_container or context.in_heritage
        context.conditional_types = 0
    elif token in {"?", ":"}:
        # Only an `extends` conditional at this depth keeps a type active
        # across an otherwise expression-level ternary separator.
        context.in_type = context.type_container or context.conditional_types > 0
        if token == ":" and context.conditional_types:
            context.conditional_types -= 1
    elif token == ";":
        context.in_type = context.type_container
        context.in_declaration = context.in_heritage = False
        context.conditional_types = 0
    elif context.in_type and not _continues_type(token, previous):
        context.in_type = context.in_heritage = False
        context.conditional_types = 0
    return False


def _token_matches(source: str, *, typescript: bool) -> Iterator[re.Match[str]]:
    """Scan using expression context, emitting one token per source span."""
    contexts = [_TypeContext()]
    paren_heads: list[bool] = []
    statement_head = after_operand = False
    previous = before_previous = ""
    pattern = _EXPRESSION_TOKENS
    position = previous_end = 0
    while match := pattern.search(source, position):
        if not match["comment"]:
            token = match[0]
            generic_closer = typescript and _advance_type_context(
                contexts, token, previous, before_previous, after_operand=after_operand
            )
            # The gap includes comments and is scanned at most once.
            postfix = (
                token in {"!", "++", "--"}
                and after_operand
                and not _LINE_TERMINATOR.search(source, previous_end, match.start())
            )
            postfix_assertion = typescript and token == "!" and postfix
            closes_statement_head = (
                token == ")" and bool(paren_heads) and paren_heads.pop()
            )
            if token == "(":
                paren_heads.append(statement_head)
            statement_head = (token in _STATEMENT_HEAD_WORDS and previous != ".") or (
                token == "await" and previous == "for" and statement_head
            )
            regex_allowed = not (generic_closer or postfix_assertion) and (
                closes_statement_head
                or token in _REGEX_PREFIX_PUNCTUATION
                or (previous != "." and token in _REGEX_PREFIX_WORDS)
            )
            after_operand = not (
                regex_allowed or statement_head or closes_statement_head
            ) and (
                generic_closer
                or postfix
                or token in {")", "]", "}"}
                or token[0].isalnum()
                or token[0] in "_$"
                or (len(token) > 1 and token[0] in "\"'`")
                or match.lastgroup == "regex"
            )
            pattern = _EXPRESSION_TOKENS if regex_allowed else _TOKENS
            before_previous, previous = previous, token
            previous_end = match.end()
        yield match
        position = match.end()


def literal_locators(
    source: str, *, typescript: bool = True
) -> Iterator[tuple[int, str, str, bool]]:
    """Yield (line, method, literal, exact) for supported calls in JS/TS source."""
    if not any(method in source for method in METHODS):
        return
    line_breaks = [m.start() for m in re.finditer("\n", source)]
    matches = []
    allowed_lines = set()
    for match in _token_matches(source, typescript=typescript):
        if not match["comment"]:
            matches.append(match)
        elif _ALLOW.match(match[0]):
            allowed_lines.add(bisect_right(line_breaks, match.start()) + 1)
    tokens = [match[0] for match in matches]
    locators: list[tuple[int, str, str, bool]] = []
    allowlisted_on_line: dict[int, int] = {}
    for index in range(1, len(tokens) - 1):
        method = tokens[index]
        if (
            method not in METHODS
            or tokens[index - 1] != "."
            or tokens[index + 1] != "("
        ):
            continue
        args = list(_parts(tokens, index + 1))
        if not args:
            continue
        exact = False
        literal_at = None
        if len(args) > 1:
            start, end = args[1]
            if tokens[start] == "{" and tokens[end - 1] == "}":
                for first, last in _parts(tokens, start):
                    if last - first != 3 or tokens[first + 1] != ":":
                        continue
                    key = _literal(tokens[first]) or tokens[first]
                    if key == "exact":
                        exact = tokens[first + 2] == "true"
                    elif key == "name" and method == "getByRole":
                        literal_at = first + 2
        first, last = args[0]
        if method != "getByRole" and last - first == 1:
            literal_at = first
        if literal_at is None or (value := _literal(tokens[literal_at])) is None:
            continue
        line = bisect_right(line_breaks, matches[literal_at].start()) + 1
        call_line = bisect_right(line_breaks, matches[index].start()) + 1
        # A trailing directive applies only to the last literal locator on
        # the line, not to earlier UI locators in the same chain.
        for marked in {line, call_line} & allowed_lines:
            allowlisted_on_line[marked] = len(locators)
        locators.append((line, method, value, exact))
    allowlisted = set(allowlisted_on_line.values())
    for index, locator in enumerate(locators):
        if index not in allowlisted:
            yield locator


def _string_values(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _string_values(child)
    elif isinstance(value, list):
        for child in value:
            yield from _string_values(child)


def _normalize(text: str) -> str:
    return " ".join(text.replace("\u200b", "").replace("\u00ad", "").split())


def _english_text(root: Path) -> Iterator[str]:
    for catalog in ENGLISH_CATALOGS:
        with (root / catalog).open("rb") as stream:
            yield from _string_values(tomllib.load(stream))
    # Legacy hard-coded text and label fallbacks in UI source, not mockups
    # or test code. Only catalogues and markup supply single-token strings.
    entrypoints = (root / path for path in RENDER_ENTRYPOINTS)
    render_sources = ((root / directory).rglob("*") for directory in RENDER_DIRS)
    for path in chain(entrypoints, *render_sources):
        if path.suffix not in {".svelte", ".ts", ".html"} or not path.is_file():
            continue
        source = path.read_text(encoding="utf-8")
        if path.suffix in {".svelte", ".html"}:
            source = re.sub(r"<!--[\s\S]*?-->", "", source)
            yield from (unescape(m[1]) for m in _SVELTE_TEXT.finditer(source))
            yield from (unescape(m[2]) for m in _LOCATOR_ATTRIBUTE.finditer(source))
        for match in _RENDER_LITERALS.finditer(source):
            if (literal := _literal(match[0])) and " " in literal:
                yield literal


@dataclass(frozen=True)
class _Template:
    parts: tuple[str, ...]
    words: tuple[str, ...]

    def matches(self, text: str, exact: bool) -> bool:
        if not any(word in text for word in self.words):
            return False
        short_first = len(self.words) == 1 and not self.parts[0]
        short_last = len(self.words) == 1 and not self.parts[-1]
        if exact:
            return (
                re.fullmatch(
                    _template_pattern(self.parts, short_first, short_last), text
                )
                is not None
            )
        # A substring can start/end within static text or within a slot. Try
        # spans of slots, clipping only the outside static parts of each span.
        left = [_overlaps(text, part, from_left=True) for part in self.parts[:-1]]
        right = [_overlaps(text, part, from_left=False) for part in self.parts[1:]]
        for first, prefixes in enumerate(left):
            for last in range(first, len(right)):
                middle = self.parts[first + 1 : last + 1]
                middle_words = sum(len(_STATIC_WORD.findall(part)) for part in middle)
                for start, prefix_words in prefixes:
                    for end, suffix_words in right[last]:
                        word_count = middle_words + prefix_words + suffix_words
                        if not word_count or start >= end:
                            continue
                        # Clipping away a bound can also leave a weak edge:
                        # "Open %{name} in genome viewer" must not license prose.
                        pattern = _template_pattern(
                            ("", *middle, ""),
                            (short_first and first == 0)
                            or (word_count == 1 and start == 0),
                            (short_last and last == len(right) - 1)
                            or (word_count == 1 and end == len(text)),
                        )
                        if re.fullmatch(pattern, text[start:end]):
                            return True
        return False


def _overlaps(text: str, part: str, *, from_left: bool) -> list[tuple[int, int]]:
    """Return locator slice boundaries and the number of whole static words in each clip."""
    words = list(_STATIC_WORD.finditer(part))
    result = [(0 if from_left else len(text), 0)]
    for length in range(1, min(len(text) - 1, len(part)) + 1):
        if from_left and text.startswith(part[-length:]):
            result.append(
                (length, sum(word.start() >= len(part) - length for word in words))
            )
        elif not from_left and text.endswith(part[:length]):
            result.append(
                (len(text) - length, sum(word.end() <= length for word in words))
            )
    return result


@cache
def _template_pattern(
    parts: tuple[str, ...], short_first: bool, short_last: bool
) -> str:
    slots = [
        _SHORT_SLOT
        if (i == 0 and short_first) or (i == len(parts) - 2 and short_last)
        else _SLOT
        for i in range(len(parts) - 1)
    ]
    return re.escape(parts[0]) + "".join(
        slot + re.escape(part) for slot, part in zip(slots, parts[1:], strict=True)
    )


def _rendered_templates(english: set[str]) -> Iterator[_Template]:
    for text in sorted(english):
        parts = tuple(_PLACEHOLDER.split(text))
        if len(parts) == 1:
            continue
        # A bare placeholder or punctuation-only separator cannot establish
        # that any of the locator's words come from current UI text.
        words = tuple(word for part in parts for word in _STATIC_WORD.findall(part))
        if words:
            yield _Template(parts, words)


def find_stale_locators(root: Path, files: list[Path] | None = None) -> list[str]:
    english = {_normalize(text) for text in _english_text(root)}
    plain_text = {text for text in english if not _PLACEHOLDER.search(text)}
    lowercased = {text.lower() for text in english}
    exact_templates = list(_rendered_templates(english))
    lowercased_templates = list(_rendered_templates(lowercased))
    # Search only static text, not placeholder names. Normalized locators
    # cannot contain newlines, so matches cannot span separate parts.
    lowercased_text = "\n".join(
        part for text in lowercased for part in _PLACEHOLDER.split(text)
    )

    @cache
    def is_current(literal: str, exact: bool) -> bool:
        text = _normalize(literal)
        if not exact:
            text = text.lower()
            if text in lowercased_text:
                return True
            templates = lowercased_templates
        else:
            if text in plain_text:
                return True
            templates = exact_templates
        return any(template.matches(text, exact) for template in templates)

    paths = (
        (
            path
            for test_dir in TEST_DIRS
            for path in sorted((root / test_dir).rglob("*"))
        )
        if files is None
        else iter(sorted({root / file for file in files}))
    )
    findings = []
    for path in paths:
        if path.suffix not in TEST_SUFFIXES or not path.is_file():
            continue
        source = path.read_text(encoding="utf-8")
        for line, method, literal, exact in literal_locators(
            source, typescript=path.suffix in TYPESCRIPT_SUFFIXES
        ):
            if not is_current(literal, exact):
                mode = "exact match" if exact else "substring match"
                findings.append(
                    f"{path.relative_to(root).as_posix()}:{line}: {method}({literal!r}): no English {mode}"
                )
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "files", type=Path, nargs="*", help="limit the scan to these tests"
    )
    args = parser.parse_args(argv)
    findings = find_stale_locators(ROOT, files=args.files or None)
    if findings:
        print(
            "Update stale GUI locators or mark test-data locators with // locator-guard: dynamic and a reason:"
        )
        print(*findings, sep="\n")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
