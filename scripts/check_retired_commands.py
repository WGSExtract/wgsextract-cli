"""Find references to retired command names in tracked repository files."""

from __future__ import annotations

import argparse
import functools
import os
import re
import shlex
import string
import tomllib
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING

from scripts.maintainer_git import git_bytes
from tests.powershell_array import extract_ps_array_tokens
from wgsextract_cli.core.command_migration import RENAMED_COMMANDS, RENAMED_OPS

if TYPE_CHECKING:
    from collections.abc import Sequence

ROOT = Path(__file__).resolve().parents[1]

_BINARY_SUFFIXES = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".woff",
        ".woff2",
        ".ttf",
        ".pdf",
        ".bam",
        ".cram",
        ".gz",
        ".bgz",
        ".tbi",
        ".csi",
        ".bai",
        ".crai",
        ".zip",
        ".tar",
        ".lock",
        ".sqlite",
        ".db",
        ".bin",
        ".pyc",
        ".bed",
        ".npz",
    }
)
# Files allowed to mention retired command paths (the one-time migration module,
# its tests, the New UI guard that asserts labels never show them, immutable
# historical changelogs, and the #2181 rename-table notes).
_ALLOWED_EXACT = frozenset(
    {
        "src/wgsextract_cli/core/command_migration.py",
        "src/wgsextract_cli/core/_command_migration_rewrite.py",
        "tests/test_command_renames.py",
        "docs/command-name-changes.md",
        "gui/docs/CHANGELOG.md",
        "docs/improvement-audit-2026-12.md",
        "docs/release-notes/unreleased/3074-command-spellings.md",
        "docs/release-notes/unreleased/2181-cli-reorganisation.md",
        "docs/release-notes/unreleased/2181-phase-3-command-renames.md",
        "docs/release-notes/unreleased/2181-qc-multiqc-metrics-only.md",
        "docs/release-notes/unreleased/2181-report-lookup-workflow.md",
        "docs/release-notes/unreleased/2181-tools-and-dev-groups.md",
        "docs/release-notes/unreleased/2181-qc-coverage-vcf-convert.md",
        "docs/release-notes/unreleased/2181-library-group.md",
        "docs/release-notes/unreleased/2181-ref-genome-verbs.md",
        "docs/release-notes/unreleased/2181-data-group.md",
        "docs/release-notes/unreleased/2626-t2t-maskedy-catalog.md",
        "docs/release-notes/unreleased/2720-offline-download-sizes.md",
        "docs/release-notes/unreleased/2721-download-network-speed.md",
        "docs/release-notes/unreleased/2731-info-chip-detailed-list.md",
        "docs/release-notes/unreleased/2733-ftp-genome-downloads.md",
        "docs/release-notes/unreleased/2181-inspect-group.md",
        "docs/release-notes/unreleased/2181-microarray-group.md",
        "docs/release-notes/unreleased/2181-consensus-compare-phase.md",
        "docs/release-notes/unreleased/2181-retire-extract-and-clair3-onnx.md",
        "gui/docs/changelog/unreleased/2181-cli-reorganisation.md",
        "gui/docs/changelog/unreleased/2181-qc-multiqc-metrics-only.md",
        "gui/docs/changelog/unreleased/2181-consensus-compare-phase.md",
        "gui/docs/changelog/unreleased/2181-retire-extract-and-clair3-onnx.md",
        # Guard test listing retired op names so humanised labels never show them.
        "gui/next/tests/humanised-labels.test.ts",
    }
)
_ALLOWED_PREFIXES = ("docs/release-notes/v", "contracts/baselines/")

# Command paths that are also ordinary English words or noun phrases; only match
# them in command/code/op/identifier contexts rather than bare prose.
_ENGLISH_PHRASE_COMMANDS = frozenset({"panel audit", "sample set", "mygenomes import"})
_SINGLE_WORD_COMMANDS = frozenset(
    {"align", "realign", "basecall", "benchmark", "pet-align", "info"}
)
# Bare-root commands that became command groups (e.g. ``report`` -> ``report make``,
# ``lookup`` -> ``lookup variant``); valid when followed by a subcommand or help.
_BARE_GROUP_COMMANDS: dict[str, tuple[str, ...]] = {
    "report": ("make", "diff", "hirisplex-s"),
    "lookup": ("variant", "gene"),
    "microarray": ("make", "compare", "merge", "liftover", "identify", "to-vcf"),
    "library facts": ("show", "set", "unset", "detect-sex"),
    "library examples": ("list", "get", "remove"),
}
_HEALTH_PREFIX_RX = re.compile(r'["\']health["\']\s*,\s*$')


def _is_allowed(rel: str) -> bool:
    return rel in _ALLOWED_EXACT or rel.startswith(_ALLOWED_PREFIXES)


_LEFT_CMD = frozenset(string.ascii_letters + string.digits + "_-")
_RIGHT_CMD = frozenset(string.ascii_letters + string.digits + "_/-")
_IDENT_CHARS = frozenset(string.ascii_letters + string.digits + "_")
_QUOTE_CHARS = frozenset("\"'`")
_OP_SEPARATORS = ("/", "%2F", "%2f")
_IDENT_ANCHORS = (
    "api.align",
    "AlignParams",
    "RealignParams",
    "BasecallParams",
    "api.pet",
    "PetAlignParams",
    "api.fastq.merge",
    "FastqMergeParams",
)


def _find_literal_bounded(
    text: str,
    token: str,
    left: frozenset[str],
    right: frozenset[str],
    guard_prefix: str | None = None,
) -> bool:
    n = len(text)
    tlen = len(token)
    pos = text.find(token)
    while pos != -1:
        end = pos + tlen
        if (pos == 0 or text[pos - 1] not in left) and (
            end == n or text[end] not in right
        ):
            if (
                guard_prefix is None
                or text[max(0, pos - len(guard_prefix)) : pos] != guard_prefix
            ):
                return True
        pos = text.find(token, pos + 1)
    return False


@functools.cache
def _retired_scanner_tables() -> tuple[
    tuple[tuple[str, tuple[str, ...]], ...],
    tuple[tuple[str, tuple[str, ...]], ...],
    tuple[str, ...],
    re.Pattern[str],
    re.Pattern[str],
    tuple[
        tuple[tuple[str, str], tuple[tuple[str, str, str, re.Pattern[str]], ...]], ...
    ],
]:
    unambiguous = sorted(
        (
            k
            for k in RENAMED_COMMANDS
            if k not in _ENGLISH_PHRASE_COMMANDS
            and k not in _SINGLE_WORD_COMMANDS
            and k not in _BARE_GROUP_COMMANDS
        ),
        key=len,
        reverse=True,
    )
    unambiguous_ops = sorted(
        (
            k
            for k in RENAMED_OPS
            if "/" in k
            and k not in _SINGLE_WORD_COMMANDS
            and k not in _BARE_GROUP_COMMANDS
        ),
        key=len,
        reverse=True,
    )
    cmd_groups: dict[str, list[str]] = defaultdict(list)
    for k in unambiguous:
        parts = k.split()
        cmd_groups[parts[0] + " " if len(parts) > 1 else k].append(k)
    op_groups: dict[str, list[str]] = defaultdict(list)
    for k in unambiguous_ops:
        group = k.split("/", 1)[0]
        for sep in _OP_SEPARATORS:
            # An encoded separator can't end a name: library%2Ffacts%2Fset is current.
            if sep == "/" or k.replace("/", " ") not in _BARE_GROUP_COMMANDS:
                op_groups[group + sep].append(k.replace("/", sep))

    english_phrases = tuple(sorted(_ENGLISH_PHRASE_COMMANDS, key=len, reverse=True))
    single_words = tuple(sorted(_SINGLE_WORD_COMMANDS, key=len, reverse=True))
    bare_group_patterns = tuple(
        rf"{re.escape(group)}(?![A-Za-z0-9_/-])"
        rf"(?!\s+(?:{'|'.join(re.escape(sub) for sub in subs)}|--help|-h)(?![A-Za-z0-9_-]))"
        for group, subs in sorted(_BARE_GROUP_COMMANDS.items())
    )
    wgse_alternatives = [
        *(
            rf"{re.escape(w)}(?![A-Za-z0-9_/-])"
            for w in sorted((*english_phrases, *single_words), key=len, reverse=True)
        ),
        *bare_group_patterns,
    ]
    wgse_rx = re.compile(r"wgsextract (" + "|".join(wgse_alternatives) + r")")
    ops_single = tuple(
        sorted(
            (*single_words, *(g.replace(" ", "/") for g in _BARE_GROUP_COMMANDS)),
            key=len,
            reverse=True,
        )
    )
    ops_rx = re.compile(
        r"/ops/(" + "|".join(re.escape(w) for w in ops_single) + r")(?![A-Za-z0-9_/-])"
    )

    pair_groups: dict[str, list[tuple[str, str, str, re.Pattern[str]]]] = defaultdict(
        list
    )
    for old in sorted(RENAMED_COMMANDS):
        parts = old.split()
        if len(parts) == 2:
            a, b = parts
            kept = "|".join(_BARE_GROUP_COMMANDS.get(old, ()))
            # A verb held in a variable can't be judged here.
            followed = rf"(?!\s*,\s*(?:[\"'](?:{kept})[\"']|[a-z_]+\b))" if kept else ""
            pair_groups[a].append(
                (
                    old,
                    f'"{b}"',
                    f"'{b}'",
                    re.compile(
                        # A Literal type is a set of values, not CLI arguments.
                        rf'(?<!Literal\[)(["\']){re.escape(a)}\1\s*,\s*(["\']){re.escape(b)}\2{followed}'
                    ),
                )
            )
    return (
        tuple((pfx, tuple(toks)) for pfx, toks in cmd_groups.items()),
        tuple((pfx, tuple(toks)) for pfx, toks in op_groups.items()),
        english_phrases,
        wgse_rx,
        ops_rx,
        tuple(((f'"{a}"', f"'{a}'"), tuple(items)) for a, items in pair_groups.items()),
    )


type _TokenGroup = tuple[bytes, str | None, tuple[tuple[bytes, str], ...]]
type _ArgvGroup = tuple[
    bytes, bytes, tuple[tuple[str, bytes, bytes, re.Pattern[str]], ...]
]
type _WordBucket = tuple[list[_TokenGroup], list[_TokenGroup], list[_ArgvGroup]]


@functools.cache
def _retired_word_tables() -> tuple[
    tuple[
        tuple[
            bytes,
            tuple[_TokenGroup, ...],
            tuple[_TokenGroup, ...],
            tuple[_ArgvGroup, ...],
        ],
        ...,
    ],
    tuple[tuple[bytes, str, str | None], ...],
    tuple[tuple[bytes, str], ...],
    re.Pattern[str],
    re.Pattern[str],
]:
    """Group cmd, op and argv-pair tables by shared first word for byte prefiltering."""
    (
        cmd_groups,
        op_groups,
        english_phrases,
        wgse_rx,
        ops_rx,
        pair_groups,
    ) = _retired_scanner_tables()
    by_word: dict[str, _WordBucket] = {}

    def _bucket(word: str) -> _WordBucket:
        bucket = by_word.get(word)
        if bucket is None:
            bucket = ([], [], [])
            by_word[word] = bucket
        return bucket

    for pfx, toks in cmd_groups:
        word = pfx[:-1] if pfx.endswith(" ") else pfx
        # In `tabix -p vcf gnomad.vcf.gz`, `vcf` is the format preset.
        guard = {"panel ": "health ", "vcf ": "tabix -p "}.get(pfx)
        _bucket(word)[0].append(
            (pfx.encode("utf-8"), guard, tuple((t.encode("utf-8"), t) for t in toks))
        )
    for pfx, toks in op_groups:
        for sep in _OP_SEPARATORS:
            if pfx.endswith(sep):
                word = pfx[: -len(sep)]
                if word == "panel":
                    guard = "health" + sep
                elif pfx == "vcf/":
                    # Real Python source paths live under src/wgsextract_cli/commands/vcf/*.py.
                    guard = "commands/"
                else:
                    guard = None
                _bucket(word)[1].append(
                    (
                        pfx.encode("utf-8"),
                        guard,
                        tuple((t.encode("utf-8"), t) for t in toks),
                    )
                )
                break
    for (dq_a, sq_a), items in pair_groups:
        word = dq_a[1:-1]
        _bucket(word)[2].append(
            (
                dq_a.encode("utf-8"),
                sq_a.encode("utf-8"),
                tuple(
                    (label, dq_b.encode("utf-8"), sq_b.encode("utf-8"), rx)
                    for label, dq_b, sq_b, rx in items
                ),
            )
        )
    word_tables = tuple(
        (w.encode("utf-8"), tuple(cmds), tuple(ops), tuple(pairs))
        for w, (cmds, ops, pairs) in by_word.items()
    )
    english_entries = tuple(
        (tok.encode("utf-8"), tok, "health " if tok.startswith("panel ") else None)
        for tok in english_phrases
    )
    ident_entries = tuple((tok.encode("utf-8"), tok) for tok in _IDENT_ANCHORS)
    return word_tables, english_entries, ident_entries, wgse_rx, ops_rx


_CLI_ENTRY_RX = re.compile(
    r"(?:(?<![A-Za-z0-9_./-])(?:wgsextract(?:\.exe)?|run-wgsextract\.(?:sh|ps1))"
    r"|python3?\s+-m\s+wgsextract_cli(?:\.main)?"
    r'|"?\$\{?WGSE\}?"?)'
    r"(?=\s|$)"
)
_PS_WRAPPER_PREFIX_RX = re.compile(
    r'(?:Invoke-Wgse\b|\bW\s+"[^"]+"|\bStep\s+"[^"]+")[^\n@]*@\('
)
_PS_ARRAY_START_RX = re.compile(r"@\(")
_SHELL_STOP_TOKENS = frozenset(
    {";", "|", "&&", "||", "&", ">", ">>", "<", "2>&1", "1>&2"}
)


@functools.cache
def _cli_caller_metadata() -> tuple[frozenset[str], frozenset[str]]:
    from wgsextract_cli.cli import help as cli_help
    from wgsextract_cli.cli import parser as cli_parser
    from wgsextract_cli.core.config import settings_suspended

    with settings_suspended():
        root_parser, base_parser = cli_parser.build_parser(lazy=True)
    current_top = {
        entry.path.split()[0] for entry in cli_help.walk_commands(root_parser)
    }
    retired_top = frozenset(k.split()[0] for k in RENAMED_COMMANDS) - current_top
    global_val_opts = frozenset(
        opt
        for action in base_parser._actions
        if action.option_strings and action.nargs != 0
        for opt in action.option_strings
    )
    return retired_top, global_val_opts


def _check_cli_argv(tokens: list[str]) -> set[str]:
    retired_top, global_val_opts = _cli_caller_metadata()
    hits: set[str] = set()
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in _SHELL_STOP_TOKENS:
            break
        if tok.startswith("-"):
            i += 2 if ("=" not in tok and tok in global_val_opts) else 1
            continue
        if tok in retired_top:
            hits.add(f"cli:{tok}")
        elif tok in _BARE_GROUP_COMMANDS:
            nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
            if nxt not in (*_BARE_GROUP_COMMANDS[tok], "-h", "--help"):
                hits.add(f"cli:{tok}")
        elif i + 1 < len(tokens) and f"{tok} {tokens[i + 1]}" in RENAMED_COMMANDS:
            pair = f"{tok} {tokens[i + 1]}"
            verb = tokens[i + 2] if i + 2 < len(tokens) else ""
            if verb not in (*_BARE_GROUP_COMMANDS.get(pair, ()), "-h", "--help"):
                hits.add(f"cli:{pair}")
        break
    return hits


def _split_shell_tokens(rest: str) -> list[str]:
    try:
        lex = shlex.shlex(rest, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        return list(lex)
    except ValueError:
        return [tok.strip("\"'") for tok in rest.split() if tok.strip("\"'")]


def _is_cli_caller_file(rel: str) -> bool:
    return (
        rel.endswith((".ps1", ".sh"))
        or rel == "justfile"
        or rel.startswith(".github/workflows/")
        or Path(rel).name == "pixi.toml"
    )


def _scan_cli_caller_text(rel: str, text: str) -> set[str]:
    hits: set[str] = set()
    joined = re.sub(r"(?:\\|`)\r?\n[ \t]*", " ", text)
    for line in joined.splitlines():
        if line.lstrip().startswith("#"):
            continue
        for m in _CLI_ENTRY_RX.finditer(line):
            tokens = _split_shell_tokens(line[m.end() :].strip())
            hits.update(_check_cli_argv(tokens))
            # The entry regex may start inside a shell wrapper quote; retain the
            # earlier comment-boundary interpretation as well as quoted hashes.
            legacy = re.split(r"\s+#", line[m.end() :].strip(), maxsplit=1)[0]
            hits.update(_check_cli_argv(_split_shell_tokens(legacy)))

    if rel.endswith(".ps1"):
        for m in _PS_WRAPPER_PREFIX_RX.finditer(text):
            tokens = extract_ps_array_tokens(text, m.end() - 1)
            if "wgsextract" in tokens:
                tokens = tokens[tokens.index("wgsextract") + 1 :]
            hits.update(_check_cli_argv(tokens))
        for m in _PS_ARRAY_START_RX.finditer(text):
            tokens = extract_ps_array_tokens(text, m.end() - 1)
            if "wgsextract" in tokens:
                after = tokens[tokens.index("wgsextract") + 1 :]
                hits.update(_check_cli_argv(after))

    if Path(rel).name == "pixi.toml":
        try:
            doc = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            doc = {}
        task_tables: list[dict[str, object]] = []
        if isinstance(doc.get("tasks"), dict):
            task_tables.append(doc["tasks"])
        features = doc.get("feature")
        if isinstance(features, dict):
            for feat in features.values():
                if isinstance(feat, dict) and isinstance(feat.get("tasks"), dict):
                    task_tables.append(feat["tasks"])
        for tbl in task_tables:
            for spec in tbl.values():
                cmd = spec.get("cmd") if isinstance(spec, dict) else spec
                if isinstance(cmd, list):
                    toks = [str(item) for item in cmd]
                    if "wgsextract" in toks:
                        hits.update(
                            _check_cli_argv(toks[toks.index("wgsextract") + 1 :])
                        )
                    elif (
                        len(toks) >= 3
                        and toks[1] == "-m"
                        and toks[2] in {"wgsextract_cli", "wgsextract_cli.main"}
                    ):
                        hits.update(_check_cli_argv(toks[3:]))
                elif isinstance(cmd, str):
                    for m in _CLI_ENTRY_RX.finditer(cmd):
                        toks = _split_shell_tokens(cmd[m.end() :].strip())
                        hits.update(_check_cli_argv(toks))
    return hits


def _anchored_finditer(
    rx: re.Pattern[str], text: str, anchors: tuple[str, ...]
) -> list[re.Match[str]]:
    """Return ``rx.finditer(text)`` for a pattern whose matches start at an anchor.

    Lookbehinds still see text before the anchor, so trying ``rx.match`` only at
    anchor offsets keeps the same non-overlapping matches without making the
    regex engine try every offset.
    """
    starts: set[int] = set()
    for anchor in anchors:
        pos = text.find(anchor)
        while pos != -1:
            starts.add(pos)
            pos = text.find(anchor, pos + 1)
    matches: list[re.Match[str]] = []
    resume = 0
    for pos in sorted(starts):
        if pos < resume:
            continue
        m = rx.match(text, pos)
        if m is not None:
            matches.append(m)
            resume = m.end()
    return matches


def _bare_group_may_match(text: str, bare: str) -> bool:
    """Cheap necessary condition for the bare-group regex in the scanner.

    Three branches need ``bare`` followed by a quote; the other needs
    ``bare``, whitespace, ``--`` and one of four option names.
    """
    return (
        f'{bare}"' in text
        or f"{bare}'" in text
        or re.search(rf"{re.escape(bare)}\s+--(?:detailed|input|json|no-cache)", text)
        is not None
    )


def find_retired_command_references(
    root: Path,
    *,
    files: Sequence[str] = (),
    exhaustive_regex_scan: bool = False,
) -> list[str]:
    """List tracked files under ``root`` that still name retired commands.

    ``exhaustive_regex_scan`` runs every per-file regex over the whole text, as
    the scanner did before #2297; the default skips offsets and files where a
    match is impossible and must report the same findings.
    """
    (
        word_tables,
        english_entries,
        ident_entries,
        wgse_rx,
        ops_rx,
    ) = _retired_word_tables()
    findings: list[str] = []
    root_str = str(root)

    # Filter paths before reading files. A whole-tree git grep -E also ran
    # the entire alternation over compressed assets on hosted Macs.
    for name in git_bytes(
        "--literal-pathspecs", "ls-files", "-z", "--", *files, cwd=root
    ).split(b"\0"):
        if not name:
            continue
        rel = os.fsdecode(name)
        if (
            rel == "scripts/check_retired_commands.py"
            or _is_allowed(rel)
            or "vendor" in rel.split("/")[:-1]
            or Path(rel).suffix.lower() in _BINARY_SUFFIXES
        ):
            continue
        full = os.path.join(root_str, rel)
        if os.path.islink(full):
            continue
        try:
            with open(full, "rb") as handle:
                raw = handle.read()
        except OSError:
            continue
        if rel == "contracts/output-contracts.json":
            # Keep this exact stable field meaning from the shipped baseline.
            raw = raw.replace(b"The subcommand path that ran, e.g. 'vcf snp'.", b"")
        hits: set[str] = set()
        text: str | None = None
        invalid_utf8 = False

        def _ensure_text(payload: bytes = raw) -> str | None:
            nonlocal text, invalid_utf8
            if text is not None:
                return text
            if invalid_utf8:
                return None
            try:
                text = payload.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            except UnicodeDecodeError:
                invalid_utf8 = True
                return None
            return text

        is_schema_json = rel.endswith(".schema.json")
        for w_bytes, cmd_entries, op_entries, pair_entries in word_tables:
            if w_bytes not in raw:
                continue
            for pfx_b, guard, toks in cmd_entries:
                if pfx_b in raw:
                    for tok_b, tok in toks:
                        if tok_b in raw:
                            decoded = _ensure_text()
                            if decoded is None:
                                break
                            if _find_literal_bounded(
                                decoded, tok, _LEFT_CMD, _RIGHT_CMD, guard
                            ):
                                hits.add(tok)
                    if invalid_utf8:
                        break
            if invalid_utf8:
                break
            for pfx_b, guard, toks in op_entries:
                if pfx_b in raw:
                    for tok_b, tok in toks:
                        if tok_b in raw:
                            decoded = _ensure_text()
                            if decoded is None:
                                break
                            if _find_literal_bounded(
                                decoded, tok, _LEFT_CMD, _RIGHT_CMD, guard
                            ):
                                hits.add(tok)
                    if invalid_utf8:
                        break
            if invalid_utf8:
                break
            for dq_a_b, sq_a_b, items in pair_entries:
                if dq_a_b not in raw and sq_a_b not in raw:
                    continue
                for label, dq_b_b, sq_b_b, rx in items:
                    if dq_b_b not in raw and sq_b_b not in raw:
                        continue
                    decoded = _ensure_text()
                    if decoded is None:
                        break
                    # Every argv-pair match starts at the quoted first word.
                    pair_matches = (
                        rx.finditer(decoded)
                        if exhaustive_regex_scan
                        else _anchored_finditer(
                            rx, decoded, (dq_a_b.decode(), sq_a_b.decode())
                        )
                    )
                    for m in pair_matches:
                        before = decoded[max(0, m.start() - 40) : m.start()]
                        if label.startswith("panel ") and _HEALTH_PREFIX_RX.search(
                            before
                        ):
                            continue
                        # JSON Schema enums, like Literal types, are not argv lists.
                        if is_schema_json and re.search(r'"enum"\s*:\s*\[\s*$', before):
                            continue
                        hits.add(f"argv:{label}")
                        break
                if invalid_utf8:
                    break
            if invalid_utf8:
                break
        if invalid_utf8:
            continue
        if b"wgsextract " in raw:
            decoded = _ensure_text()
            if decoded is None:
                continue
            for m in wgse_rx.finditer(decoded):
                hits.add(m.group(1))
        if b"/ops/" in raw:
            decoded = _ensure_text()
            if decoded is None:
                continue
            for m in ops_rx.finditer(decoded):
                hits.add(m.group(1))
        if _BARE_GROUP_COMMANDS and any(
            bare.encode("utf-8") in raw for bare in _BARE_GROUP_COMMANDS
        ):
            decoded = _ensure_text()
            if decoded is not None:
                for bare, kept in _BARE_GROUP_COMMANDS.items():
                    if bare not in decoded:
                        continue
                    if not exhaustive_regex_scan and not _bare_group_may_match(
                        decoded, bare
                    ):
                        continue
                    # Catch bare group invocations in Python/JS callers and help text:
                    # `["info", "--input", ...]`, `["wgsextract-cli", "info", "--..."]`,
                    # `("info", {"input": ...})`, `"op": "info"`, `find("info")`,
                    # `"info --detailed"` (unless followed by a retained subcommand).
                    kept_alt = "|".join(re.escape(sub) for sub in kept)
                    bare_rx = re.compile(
                        rf"""(?:(?:\[|\()\s*(?:["']wgsextract(?:-cli)?["']\s*,\s*)?["']{re.escape(bare)}["']\s*,\s*(?:\{{|["']--(?!help\b)))"""
                        rf"""|(?:\b{re.escape(bare)}\s+--(?!help\b)(?:detailed|input|json|no-cache)\b)"""
                        rf"""|(?:["']?op["']?\s*:\s*["']{re.escape(bare)}["'])"""
                        rf"""|(?:\b(?:find|inspect_submission)\(\s*["']{re.escape(bare)}["']\s*[\),])"""
                    )
                    for m in bare_rx.finditer(decoded):
                        line_start = decoded.rfind("\n", 0, m.start()) + 1
                        line_end = decoded.find("\n", m.end())
                        line = decoded[
                            line_start : line_end if line_end != -1 else len(decoded)
                        ]
                        before = decoded[line_start : m.start()]
                        if bare == "info" and (
                            before.endswith("pixi ")
                            or "pixi" in line.lower()
                            or "cmd[1:3]" in before
                            or "command[1:3]" in before
                        ):
                            continue
                        if bare == "microarray" and before.endswith("taskHref"):
                            continue
                        rest = decoded[
                            m.end() : line_end if line_end != -1 else len(decoded)
                        ]
                        if not re.search(rf"""["'](?:{kept_alt})["']""", rest):
                            hits.add(f"bare:{bare}")
                            break
        for tok_b, tok, guard in english_entries:
            if tok_b in raw:
                decoded = _ensure_text()
                if decoded is None:
                    break
                n = len(decoded)
                pos = decoded.find(tok)
                tlen = len(tok)
                while pos != -1:
                    end = pos + tlen
                    if (
                        pos > 0
                        and end < n
                        and decoded[pos - 1] in _QUOTE_CHARS
                        and decoded[end] in _QUOTE_CHARS
                    ):
                        if (
                            guard is None
                            or decoded[max(0, pos - len(guard)) : pos] != guard
                        ):
                            hits.add(tok)
                            break
                    pos = decoded.find(tok, pos + 1)
        if invalid_utf8:
            continue
        for tok_b, tok in ident_entries:
            if tok_b in raw:
                decoded = _ensure_text()
                if decoded is None:
                    break
                if _find_literal_bounded(decoded, tok, _IDENT_CHARS, _IDENT_CHARS):
                    hits.add(tok)
        if invalid_utf8:
            continue
        if _is_cli_caller_file(rel):
            decoded = _ensure_text()
            if decoded is None:
                continue
            hits.update(_scan_cli_caller_text(rel, decoded))
        if hits:
            findings.append(f"{rel}: {', '.join(sorted(hits))}")
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "files", nargs="*", help="limit the scan to these tracked paths"
    )
    args = parser.parse_args(argv)
    findings = find_retired_command_references(ROOT, files=args.files)
    if findings:
        print(
            "Retired command paths or op names found (see docs/command-name-changes.md):"
        )
        print(*findings, sep="\n")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
