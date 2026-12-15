"""Leaf network-mode lookup for process guards without importing core.network_policy."""

from __future__ import annotations

import sys

from wgsextract_cli.core.execution_context import current

# Mirrors central policy ``network_links.network_modes.default_cli_mode`` for
# cold-import callers before ``core.network_policy`` is loaded; kept in sync by
# ``test_2606_p9_default_network_mode_matches_central_policy``.
DEFAULT_NETWORK_MODE = "full"


def effective_network_mode() -> object:
    """Resolve the active network mode with ``network_policy.network_mode()``
    semantics without importing ``core.network_policy`` or coercing non-strings."""
    if __package__:
        net_mod = sys.modules.get(f"{__package__}.network_policy")
        if net_mod is not None:
            network_mode_fn = getattr(net_mod, "network_mode", None)
            if callable(network_mode_fn):
                return network_mode_fn()
    context = current()
    if context.network_mode:
        return context.network_mode
    if __package__:
        cfg_mod = sys.modules.get(f"{__package__}.config")
        if cfg_mod is not None:
            settings_map = getattr(cfg_mod, "settings", None)
            if settings_map is not None:
                return settings_map.get("network_mode", DEFAULT_NETWORK_MODE)
    if context.config is not None:
        return context.config.values.get("network_mode", DEFAULT_NETWORK_MODE)
    return DEFAULT_NETWORK_MODE
