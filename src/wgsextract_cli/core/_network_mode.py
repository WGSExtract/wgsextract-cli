"""Leaf network-mode resolution shared by core.network_policy and process guards."""

from __future__ import annotations

import sys
from collections.abc import Mapping

from wgsextract_cli.core.execution_context import current
from wgsextract_cli.core.network_options import NETWORK_MODES

# Shared default CLI network mode, matching central policy
# ``network_links.network_modes.default_cli_mode`` and re-exported by
# ``core.network_policy.DEFAULT_NETWORK_MODE``.
DEFAULT_NETWORK_MODE = "full"


def _coerce_mode(value: object) -> str:
    """Return ``value`` only when it is a valid network-mode string; fail closed otherwise."""
    return value if isinstance(value, str) and value in NETWORK_MODES else "off"


def resolve_network_mode(
    settings_map: Mapping[str, object] | None = None,
    *,
    default: str = DEFAULT_NETWORK_MODE,
) -> str:
    """Resolve the active network mode from execution context and settings,
    failing closed to ``"off"`` on non-string or unknown values."""
    context = current()
    if context.network_mode:
        return _coerce_mode(context.network_mode)
    if settings_map is not None:
        return _coerce_mode(settings_map.get("network_mode", default))
    if __package__:
        cfg_mod = sys.modules.get(f"{__package__}.config")
        if cfg_mod is not None:
            loaded_settings = getattr(cfg_mod, "settings", None)
            if loaded_settings is not None:
                return _coerce_mode(loaded_settings.get("network_mode", default))
    if context.config is not None:
        return _coerce_mode(context.config.values.get("network_mode", default))
    return _coerce_mode(default)


def effective_network_mode() -> str:
    """Resolve the active network mode, honoring live ``core.network_policy``
    patches when loaded without importing ``core.network_policy``."""
    if __package__:
        net_mod = sys.modules.get(f"{__package__}.network_policy")
        if net_mod is not None:
            network_mode_fn = getattr(net_mod, "network_mode", None)
            if callable(network_mode_fn):
                return _coerce_mode(network_mode_fn())
    return resolve_network_mode()
