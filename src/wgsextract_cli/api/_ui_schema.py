"""Presentation-only vocabulary for generated operation parameter schemas."""

from __future__ import annotations

from typing import Any

_GROUPS = (
    ("essentials", "Essentials"),
    ("aligner", "Aligner"),
    ("resources", "Resources"),
    ("options", "Options"),
)
_COMMON = {
    "input": ("essentials", "Input file"),
    "inputs": ("essentials", "Input files"),
    "ref": ("essentials", "Reference"),
    "outdir": ("resources", "Output folder"),
    "threads": ("resources", "CPU threads"),
    "memory": ("resources", "Memory per thread"),
}
_ADVANCED = frozenset(
    {"network", "allow_large_download", "restart", "force_steps", "no_preflight"}
)


def field_annotations(
    command: str,
    name: str,
    *,
    required: bool,
    help_text: str,
    declaration: tuple[str, str, int, bool] | None,
) -> dict[str, Any]:
    group, label = _COMMON.get(
        name,
        ("essentials" if required else "options", name.replace("_", " ").capitalize()),
    )
    order, advanced = 0, name in _ADVANCED
    if declaration:
        group, label, order, advanced = declaration
    op_key = command.replace(" ", ".")
    return {
        "x-ui-group": group,
        "x-ui-label": label,
        "x-ui-label-key": f"tool.{op_key}.{name}.label",
        "x-ui-help": help_text,
        "x-ui-help-key": f"tool.{op_key}.{name}.help",
        "x-ui-order": order,
        "x-ui-advanced": advanced and not required,
    }


def groups(properties: dict[str, Any]) -> list[dict[str, str]]:
    used = {value["x-ui-group"] for value in properties.values()}
    return [
        {"id": group, "label": label, "label-key": f"tool.group.{group}"}
        for group, label in _GROUPS
        if group in used
    ]
