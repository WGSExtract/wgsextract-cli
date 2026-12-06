"""One-way translation of retired CLI command paths in on-disk manifests and job records.

This module is an internal reader-only migration table, never a CLI alias or HTTP
operation alias. Old command paths and op names are rejected by the CLI and server;
only already-written result manifests and saved job records on disk are translated
when read so existing results remain visible in reports, cohorts and the GUI.

Each reorganisation phase extends ``RENAMED_COMMANDS`` with the commands moved in
that phase. ``tests/test_command_renames.py`` imports this table to guard against
stale retired command paths remaining in ``src/``, ``gui/``, ``docs/`` or ``tests/``.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

# Retired CLI command path -> current CLI command path.
# Only include commands renamed in landed/current phases; later phases append here.
RENAMED_COMMANDS: Mapping[str, str] = MappingProxyType(
    {
        # Phase 1: ancestry, lineage, health
        "qc ancestry": "ancestry admixture",
        "qc relate": "ancestry relate",
        "qc roh": "ancestry roh",
        "lineage y-haplogroup": "lineage y",
        "lineage mt-haplogroup": "lineage mt",
        "vcf acmg": "health acmg",
        "vcf pharmcat": "health pgx",
        "vcf callability": "health callability",
        "typing cyp2d6": "health cyp2d6",
        "typing hla": "health hla",
        "typing smn": "health smn",
        "typing str": "health repeats",
        "typing paraphase": "health paralogs",
        "typing target-cnv": "health target-cnv",
        "score pgs": "health pgs",
        "panel bed": "health panel bed",
        "panel check": "health panel check",
        "panel audit": "health panel audit",
    }
)

# Retired HTTP op name ("group/verb") -> current HTTP op name.
RENAMED_OPS: Mapping[str, str] = MappingProxyType(
    {
        old.replace(" ", "/"): new.replace(" ", "/")
        for old, new in RENAMED_COMMANDS.items()
    }
)


def canonical_command(command: str) -> str:
    """Translate a retired manifest command path to its current CLI command path."""
    return RENAMED_COMMANDS.get(command, command)


def canonical_op(op: str) -> str:
    """Translate a retired server op name (e.g. ``qc/ancestry``) to its current name."""
    return RENAMED_OPS.get(op, op)


def normalize_manifest(document: Mapping[str, Any]) -> dict[str, Any]:
    """Return a manifest dict whose ``command`` is translated if retired."""
    command = document.get("command")
    if isinstance(command, str) and command in RENAMED_COMMANDS:
        return {**document, "command": RENAMED_COMMANDS[command]}
    return document if isinstance(document, dict) else dict(document)
