#!/usr/bin/env python3
"""Require every literal Next catalogue key to be used and fully translated."""

from __future__ import annotations

import re
import tomllib
from collections import Counter
from pathlib import Path

GUI = Path(__file__).resolve().parents[2]
LOCALES = ("en", "de", "fr", "pt-BR")
REFERENCE = re.compile(r"""["'](next\.[\w.-]+)["']""")
PLACEHOLDER = re.compile(r"%\{(\w+)\}")


def catalogue(locale: str) -> dict[str, str]:
    path = GUI / "resources" / "BuiltinStrings" / f"strings.{locale}.toml"
    with path.open("rb") as stream:
        return {
            key: value
            for key, value in tomllib.load(stream).items()
            if key.startswith("next.")
        }


def main() -> int:
    used = {
        key
        for path in (GUI / "next" / "src").rglob("*")
        if path.suffix in {".ts", ".svelte", ".json"}
        for key in REFERENCE.findall(path.read_text(encoding="utf-8"))
    }
    english = catalogue("en")
    errors = [f"en: unused {key}" for key in sorted(english.keys() - used)]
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
