"""Compare native fork source identities with the build recipes, offline."""

from __future__ import annotations

import re
import sys
from collections import defaultdict
from pathlib import Path

import yaml

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "native/upstream.toml"
GITHUB = r"https://(?:codeload\.)?github\.com/([\w.-]+/[\w.-]+?)"
ARCHIVE = re.compile(
    rf"{GITHUB}/(?:archive/(?:refs/tags/)?|releases/download/|tar\.gz/refs/tags/)"
    r"([\w.-]+?)(?:\.tar\.(?:gz|bz2|xz)\b|/|\s|$)",
    re.MULTILINE,
)
GIT_CLONE = re.compile(rf"git clone [^\n]*--branch ([\w.-]+)\s+{GITHUB}\.git\b")
GIT_FETCH = re.compile(rf"git fetch [^\n]*{GITHUB}\.git refs/tags/([\w.-]+)")
GIT_HEAD = re.compile(
    r'test "\$\(git rev-parse (HEAD|FETCH_HEAD)\)" = ([0-9a-f]{40})\b'
)
VARIABLES = re.compile(
    r'^\s*([\w]+):\s*["\']?([\w.-]+)["\']?\s*$|'
    r"^\s*set\(([\w]+) ([\w.-]+)\)",
    re.MULTILINE,
)
EXPANSION = re.compile(r"\$\{\{\s*([\w.]+)\s*\}\}|\$\{(\w+)\}")
LOAD_FROM_FILE = re.compile(
    r'^\s+(\w+):\s+\$\{\{\s*load_from_file\("([^"]+)"\)((?:\.\w+)*)\s*\}\}',
    re.MULTILINE,
)


def _lookup(values: object, key: str) -> object:
    for part in key.split("."):
        values = values.get(part) if isinstance(values, dict) else None
    return values


def _recipe_pins(
    text: str, filename: Path, root: Path
) -> tuple[dict[str, set[str]], dict[str, str]]:
    # No recipe is executed. Resolve only literal scalar substitutions in
    # CMake and rattler-build URLs; unfamiliar source forms fail closed.
    text = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )
    variables: dict[str, object] = {
        a or c: b or d for a, b, c, d in VARIABLES.findall(text)
    }
    for name, relative, selector in LOAD_FROM_FILE.findall(text):
        source = (filename.parent / relative).resolve()
        if not source.is_relative_to(root):
            raise ValueError(
                f"{filename.name}: source pin file is outside the checkout"
            )
        document = yaml.safe_load(source.read_text(encoding="utf-8"))
        variables[name] = _lookup(document, selector[1:]) if selector else document

    def expand(match: re.Match[str]) -> str:
        value = _lookup(variables, match[1] or match[2])
        return value if isinstance(value, str) else match[0]

    text = EXPANSION.sub(expand, text)
    text = re.sub(r"\\\s*\n\s*", " ", text)
    refs: dict[str, set[str]] = defaultdict(set)
    commits: dict[str, str] = {}
    for repo, ref in ARCHIVE.findall(text):
        refs[repo.casefold()].add(ref)
    heads = dict(GIT_HEAD.findall(text))
    for matches, head in (
        ([(repo, ref) for ref, repo in GIT_CLONE.findall(text)], "HEAD"),
        (GIT_FETCH.findall(text), "FETCH_HEAD"),
    ):
        for repo, ref in matches:
            refs[repo.casefold()].add(ref)
            if head in heads:
                commits[repo.casefold()] = heads[head]
    return refs, commits


def check(root: Path = ROOT) -> list[str]:
    """Return one message per recipe with a missing or changed pin."""
    root = root.resolve()
    manifest = tomllib.loads((root / MANIFEST).read_text(encoding="utf-8"))
    if not manifest.get("source"):
        return [f"{MANIFEST}: no native source pins"]
    expected: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    expected_commits: dict[tuple[str, str], str] = {}
    for source in manifest["source"]:
        repo = source["repository"].casefold()
        for recipe in source["recipes"]:
            expected[recipe][repo].add(source["ref"])
            if "commit" in source:
                expected_commits[recipe, repo] = source["commit"]
    drift = []
    for recipe, pins in sorted(expected.items()):
        filename = root / recipe
        try:
            text = filename.read_text(encoding="utf-8")
            refs, commits = _recipe_pins(text, filename, root)
        except OSError as exc:
            drift.append(f"{recipe}: {exc.strerror}")
            continue
        except (ValueError, yaml.YAMLError) as exc:
            drift.append(f"{recipe}: {exc}")
            continue
        for repo, expected_refs in pins.items():
            actual_refs = refs.get(repo, set())
            if actual_refs != expected_refs:
                actual = ", ".join(sorted(actual_refs)) or "(none)"
                expected_ref = ", ".join(sorted(expected_refs))
                drift.append(
                    f"{recipe}: {repo}: expected {expected_ref}; found {actual}"
                )
            if (commit := expected_commits.get((recipe, repo))) and commits.get(
                repo
            ) != commit:
                drift.append(
                    f"{recipe}: {repo}: expected commit {commit}; "
                    f"found {commits.get(repo, '(none)')}"
                )
    return drift


def main() -> int:
    try:
        drift = check()
    except (OSError, ValueError, KeyError) as exc:
        drift = [f"{MANIFEST}: {exc}"]
    if drift:
        print("Native upstream source drift:", *drift, sep="\n", file=sys.stderr)
        return 1
    print("Native upstream source pins match the recipes.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
