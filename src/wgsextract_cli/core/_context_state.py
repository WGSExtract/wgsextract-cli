"""Shared operation state, without initializing the full execution runtime."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

    from wgsextract_cli.core.execution_context import ExecutionContext


class ConfigState:
    """One configuration: its explicit config.toml path (None: default layered
    discovery), optional workspace_dir override for discovery, values, and the
    config file that supplied each loaded key."""

    def __init__(
        self,
        path: Path | None = None,
        values: dict[str, Any] | None = None,
        loaded: bool = False,
        origins: dict[str, Path] | None = None,
        workspace_dir: Path | None = None,
    ) -> None:
        self.path = path
        self.values = {} if values is None else values
        self.loaded = loaded
        self.origins = {} if origins is None else origins
        self.workspace_dir = workspace_dir


execution: ContextVar[ExecutionContext | None] = ContextVar(
    "wgsextract_execution_context", default=None
)

# The process's configuration: what the CLI's --config selects and library
# calls use unless they run inside ``scoped_config``.
PROCESS_CONFIG = ConfigState()


def active_config_state() -> ConfigState:
    """The configuration of the running operation."""
    context = execution.get()
    return (
        context.config
        if context is not None and context.config is not None
        else PROCESS_CONFIG
    )


def active_settings() -> Mapping[str, Any]:
    """Read-only view of active settings without importing ``core.config``.

    Honors live ``core.config.settings`` replacements when ``core.config`` is
    loaded and shares the same ``ConfigState`` backing store otherwise.
    """
    if __package__:
        cfg_mod = sys.modules.get(f"{__package__}.config")
        if cfg_mod is not None:
            loaded_settings = getattr(cfg_mod, "settings", None)
            if isinstance(loaded_settings, Mapping):
                return loaded_settings
    return active_config_state().values
