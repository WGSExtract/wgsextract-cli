"""Keep user-guide command paths, flags and literal choices in sync with argparse."""

from __future__ import annotations

import argparse
import html
import re
import shlex
from pathlib import Path

import pytest

from wgsextract_cli.cli.parser import build_parser
from wgsextract_cli.core.config import settings_suspended

REPOSITORY_GUARD = True

ROOT = Path(__file__).resolve().parents[1]
# Maintenance, historical and research documents are not instructions for users.
INTERNAL_DOCS = {
    "ai-isms.md",
    "terminology.md",
    "command-name-changes.md",
    "bootstrap_compression_results.md",
    "developer_setup.md",
    "install_testing.md",
    "ci_routing.md",
    "ci_failures.md",
    "compiler_caches.md",
    "site_generation.md",
    "releasing.md",
    "improvement-audit-2026-12.md",
    "internal-command-modules.md",
    "process_rules.md",
    "pangenome-calling-spike.md",
}


def user_docs() -> list[Path]:
    return [
        ROOT / "README.md",
        *sorted(
            path
            for path in (ROOT / "docs").glob("*.md")
            if path.name not in INTERNAL_DOCS
        ),
        *sorted((ROOT / "site_src").glob("*.md")),
        *sorted((ROOT / "site_src").glob("*.html")),
    ]


def command_examples(text: str) -> list[str]:
    """Read shell blocks (including HTML terminals) and inline command snippets."""
    text = html.unescape(re.sub(r"</?(?:span|code|pre)\b[^>]*>", "", text))
    text = re.sub(r"\\\n\s*", " ", text)
    examples = []
    fenced = False
    shell = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            fenced = not fenced
            shell = line.strip()[3:] in {
                "",
                "sh",
                "bash",
                "shell",
                "powershell",
                "console",
            }
            continue
        if (fenced and shell) or re.match(r"\s*\$?\s*wgsextract\b", line):
            match = re.search(r"\bwgsextract\s+(.+)", line)
            if match:
                examples.append(match[1])
    for code in re.findall(r"(?<!`)`([^`]+)`(?!`)", text):
        match = re.match(
            r"(?:pixi run (?:-e \S+ )?)?wgsextract\s+(.+)", code, re.DOTALL
        )
        if match:
            examples.append(match[1])
    return examples


def _placeholder(value: str) -> bool:
    return bool(re.search(r"[<>$\[\]]|\.\.\.|…", value)) or value.isupper()


def command_errors(root: argparse.ArgumentParser, example: str) -> list[str]:
    # Redirection belongs to the shell, not argparse. Keep quoted loci such as T>C.
    tokens = shlex.split(example, comments=True)
    tokens = tokens[
        : next(
            (i for i, t in enumerate(tokens) if t in {">", ">>", "|", "&&"}),
            len(tokens),
        )
    ]
    parser = root
    errors = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token == "--":
            if parser.prog.endswith(("tools needs", "tools ready")):
                errors.extend(command_errors(root, shlex.join(tokens[i + 1 :])))
            break
        if token.startswith("-"):
            # A placeholder value such as --input=<path> still has a real flag.
            flag, separator, attached = token.partition("=")
            if _placeholder(flag):
                i += 1
                continue
            action = next(
                (a for a in parser._actions if flag in a.option_strings), None
            )
            if action is None:
                errors.append("unknown option " + flag + " for " + parser.prog)
                i += 1
                continue
            if action.nargs != 0:
                count = action.nargs if isinstance(action.nargs, int) else 1
                values = [attached] if separator else []
                if not separator:
                    for value in tokens[i + 1 : i + 1 + count]:
                        if parser._parse_optional(value) is not None:
                            break
                        values.append(value)
                    i += len(values)
                required = 0 if action.nargs in ("?", "*") else count
                if len(values) < required:
                    errors.append("missing value for " + flag)
                for value in values:
                    if action.choices is not None and not _placeholder(value):
                        choices = {str(c) for c in action.choices}
                        if value not in choices:
                            errors.append("invalid choice " + value + " for " + flag)
            i += 1
            continue
        if _placeholder(token):
            i += 1
            continue
        sub = next(
            (a for a in parser._actions if isinstance(a, argparse._SubParsersAction)),
            None,
        )
        if sub is not None:
            if token in sub.choices:
                parser = sub.choices[token]
            else:
                errors.append("unknown command " + token + " for " + parser.prog)
                break
        elif parser.prog == "wgsextract help":
            # Help accepts a command path or a topic, not an executable invocation.
            from wgsextract_cli.cli.help_topics import HELP_TOPICS

            if token not in HELP_TOPICS and token != "topics":
                errors.extend(command_errors(root, shlex.join(tokens[i:])))
            break
        i += 1
    return errors


@pytest.fixture(scope="module")
def parser() -> argparse.ArgumentParser:
    with settings_suspended():
        return build_parser()[0]


def test_user_docs_command_examples(parser: argparse.ArgumentParser) -> None:
    findings = []
    for path in user_docs():
        for example in command_examples(path.read_text(encoding="utf-8")):
            for error in command_errors(parser, example):
                findings.append(
                    str(path.relative_to(ROOT)) + ": " + example + ": " + error
                )
    assert not findings, "\n".join(findings)


@pytest.mark.parametrize(
    "example",
    [
        "data get bootstrap",
        "ref list",
        "ref get hs38",
        "inspect --input sample.cram --detailed --ref matching.fa",
        "inspect --input sample.cram --detailed --ref hs38",
        "qc coverage --input sample.cram --ref hs38",
        "--input sample.bam call small --caller bcftools",
        "tools needs -- microarray make --input sample.cram --formats 23andme_v5",
    ],
)
def test_current_command_examples(
    parser: argparse.ArgumentParser, example: str
) -> None:
    assert command_errors(parser, example) == []
    parser.parse_args(shlex.split(example))


@pytest.mark.parametrize(
    "example, error",
    [
        ("data fetch bootstrap", "unknown command fetch"),
        ("inspect --not-an-option", "unknown option --not-an-option"),
        ("inspect --not-an-option=<path>", "unknown option --not-an-option"),
        ("call small --caller unknown", "invalid choice unknown"),
        ("tools needs -- data fetch bootstrap", "unknown command fetch"),
    ],
)
def test_command_example_guard_rejects_invalid_examples(
    parser: argparse.ArgumentParser,
    example: str,
    error: str,
) -> None:
    assert any(error in finding for finding in command_errors(parser, example))


def test_command_example_guard_accepts_placeholder_values_of_real_options(
    parser: argparse.ArgumentParser,
) -> None:
    assert command_errors(parser, "inspect --input=<path> --ref <ref>") == []


def test_command_example_extraction() -> None:
    assert command_examples(
        "```sh\nwgsextract ref list\nwgsextract inspect \\\n --input sample.cram\n```\n"
        "Use `wgsextract help inspect`.\n"
        '<pre><code><span class="cmd">wgsextract tools check</span></code></pre>'
    ) == ["ref list", "inspect  --input sample.cram", "tools check", "help inspect"]


@pytest.mark.parametrize(
    "example",
    [
        "inspect --input --not-an-option",
        "inspect --input",
        "inspect --input --detailed",
    ],
)
def test_required_option_values_cannot_consume_flags(parser, example):
    assert any("missing value" in error for error in command_errors(parser, example))


def test_option_values_accept_negative_numbers_and_attached_empty_strings():
    parser = argparse.ArgumentParser()
    parser.add_argument("--number", type=float)
    parser.add_argument("--label")
    assert command_errors(parser, "--number -1.5 --label=") == []
