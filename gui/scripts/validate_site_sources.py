#!/usr/bin/env python3
"""Validate static site Markdown front matter."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# When run with -m from gui/, the scripts package already refers to gui/scripts.
sys.path.insert(0, str(ROOT.parent / "scripts"))

from site_source_validation import DESKTOP_DIAGNOSTICS, validate_site_sources  # noqa: E402


def main() -> None:
    validate_site_sources(ROOT, DESKTOP_DIAGNOSTICS)


if __name__ == "__main__":
    main()
