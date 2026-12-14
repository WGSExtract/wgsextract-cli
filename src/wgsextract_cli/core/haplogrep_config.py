"""Haplogrep 3 YAML configuration writer (isolated from tree downloads)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol

CONFIG_FILENAME = "haplogrep3.yaml"


class _HasTreePath(Protocol):
    @property
    def path(self) -> Path: ...


def write_config(tree: _HasTreePath | None, home: Path) -> None:
    """Write a Haplogrep 3 configuration that loads only ``tree`` (or, for a
    version probe, no tree and no tree repository) into ``home``.

    Haplogrep reads ``haplogrep3.yaml`` from its working directory, else the
    one beside its jar, whose trees it downloads at startup; it loads a tree
    listed by the path of its tree.yaml.
    """
    trees = f"\n  - {json.dumps(tree.path.absolute().as_posix())}" if tree else " []"
    (home / CONFIG_FILENAME).write_text(
        f"repositories: []\nphylotrees:{trees}\n",
        encoding="utf-8",
        newline="\n",
    )
