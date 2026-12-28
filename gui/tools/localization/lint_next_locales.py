#!/usr/bin/env python3
"""Require every literal Next catalogue key to be used and fully translated."""

from __future__ import annotations

import re
import tomllib
from collections import Counter
from pathlib import Path

GUI = Path(__file__).resolve().parents[2]
LOCALES = ("en", "de", "fr", "pt-BR")
# A literal ending in "." is a key prefix (for example in routes/learn/site-islands.ts), not a key.
REFERENCE = re.compile(
    r"""(?:(?<=")next\.[\w.-]*[\w-](?=")|(?<=')next\.[\w.-]*[\w-](?=')|(?<=`)next\.[\w.-]*[\w-](?=`))"""
)
PLACEHOLDER = re.compile(r"%\{(\w+)\}")
MESSAGE_WITHOUT_VALUES = re.compile(
    r"""(?<![\w.])message\(\s*(["'`])(next\.[\w.-]+)\1\s*,?\s*\)"""
)
# parity-text exposes these templates for callers to interpolate via formatSetting.
DEFERRED_TEMPLATES = {
    ("settings/parity-text.ts", "next.storage.changeFolder"),
    ("settings/parity-text.ts", "next.storage.chooseNamed"),
    ("settings/parity-text.ts", "next.storage.used"),
}


def catalogue(locale: str) -> dict[str, str]:
    path = GUI / "resources" / "BuiltinStrings" / f"strings.{locale}.toml"
    with path.open("rb") as stream:
        return {
            key: value
            for key, value in tomllib.load(stream).items()
            if key.startswith("next.")
        }


def missing_message_values(
    path: str, source: str, english: dict[str, str]
) -> list[str]:
    errors = []
    for match in MESSAGE_WITHOUT_VALUES.finditer(source):
        key = match[2]
        if (path, key) not in DEFERRED_TEMPLATES and PLACEHOLDER.search(
            english.get(key, "")
        ):
            line = source.count("\n", 0, match.start()) + 1
            errors.append(f"{path}:{line}: message({key!r}) needs placeholder values")
    return errors


def main() -> int:
    english = catalogue("en")
    source_root = GUI / "next" / "src"
    used = set()
    errors = []
    for path in sorted(source_root.rglob("*")):
        if path.suffix not in {".ts", ".svelte", ".json"}:
            continue
        source = path.read_text(encoding="utf-8")
        used.update(REFERENCE.findall(source))
        if path.suffix != ".json":
            errors.extend(
                missing_message_values(
                    path.relative_to(source_root).as_posix(), source, english
                )
            )
    errors.extend(f"en: unused {key}" for key in sorted(english.keys() - used))
    for locale in LOCALES:
        table = catalogue(locale)
        print(f"Next {locale}: {len(table)} keys")
        errors.extend(f"{locale}: missing {key}" for key in sorted(used - table.keys()))
        errors.extend(
            f"{locale}: extra {key}" for key in sorted(table.keys() - english.keys())
        )
        for key in sorted(table.keys() & english.keys()):
            if Counter(PLACEHOLDER.findall(table[key])) != Counter(
                PLACEHOLDER.findall(english[key])
            ):
                errors.append(f"{locale}: placeholders differ for {key}")
    if errors:
        print("\n".join(errors))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
