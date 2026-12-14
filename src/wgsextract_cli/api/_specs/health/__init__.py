"""Parameter declarations for the health API and command runners."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "INDEX_FASTA": ("._typing_specs", "INDEX_FASTA"),
    "INDEX_NAME": ("._typing_specs", "INDEX_NAME"),
    "SEXES": ("._typing_specs", "SEXES"),
    "HealthCyp2d6Params": ("._typing_specs", "HealthCyp2d6Params"),
    "HealthHlaParams": ("._typing_specs", "HealthHlaParams"),
    "HealthParalogsParams": ("._typing_specs", "HealthParalogsParams"),
    "HealthRepeatsParams": ("._typing_specs", "HealthRepeatsParams"),
    "HealthSmnParams": ("._typing_specs", "HealthSmnParams"),
    "HealthTargetCnvParams": ("._typing_specs", "HealthTargetCnvParams"),
    "_HealthTypingParams": ("._typing_specs", "_HealthTypingParams"),
    "index_folder": ("._typing_specs", "index_folder"),
    "HealthAcmgParams": (".clinical", "HealthAcmgParams"),
    "HealthCallabilityParams": (".clinical", "HealthCallabilityParams"),
    "HealthPgsParams": (".clinical", "HealthPgsParams"),
    "HealthPgxParams": (".clinical", "HealthPgxParams"),
    "HealthPanelAuditParams": (".panel", "HealthPanelAuditParams"),
    "HealthPanelBedParams": (".panel", "HealthPanelBedParams"),
    "HealthPanelCheckParams": (".panel", "HealthPanelCheckParams"),
}
__all__ = list(_LAZY_EXPORTS)

if TYPE_CHECKING:
    from ._typing_specs import (
        INDEX_FASTA as INDEX_FASTA,
    )
    from ._typing_specs import (
        INDEX_NAME as INDEX_NAME,
    )
    from ._typing_specs import (
        SEXES as SEXES,
    )
    from ._typing_specs import (
        HealthCyp2d6Params as HealthCyp2d6Params,
    )
    from ._typing_specs import (
        HealthHlaParams as HealthHlaParams,
    )
    from ._typing_specs import (
        HealthParalogsParams as HealthParalogsParams,
    )
    from ._typing_specs import (
        HealthRepeatsParams as HealthRepeatsParams,
    )
    from ._typing_specs import (
        HealthSmnParams as HealthSmnParams,
    )
    from ._typing_specs import (
        HealthTargetCnvParams as HealthTargetCnvParams,
    )
    from ._typing_specs import (
        _HealthTypingParams as _HealthTypingParams,
    )
    from ._typing_specs import (
        index_folder as index_folder,
    )
    from .clinical import (
        HealthAcmgParams as HealthAcmgParams,
    )
    from .clinical import (
        HealthCallabilityParams as HealthCallabilityParams,
    )
    from .clinical import (
        HealthPgsParams as HealthPgsParams,
    )
    from .clinical import (
        HealthPgxParams as HealthPgxParams,
    )
    from .panel import (
        HealthPanelAuditParams as HealthPanelAuditParams,
    )
    from .panel import (
        HealthPanelBedParams as HealthPanelBedParams,
    )
    from .panel import (
        HealthPanelCheckParams as HealthPanelCheckParams,
    )
else:

    def __getattr__(name: str) -> Any:
        target = _LAZY_EXPORTS.get(name)
        if target is not None:
            module_name, attr_name = target
            module = import_module(module_name, __package__)
            return module if attr_name is None else getattr(module, attr_name)
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __dir__() -> list[str]:
        return sorted(globals().keys() | set(__all__) | set(_LAZY_EXPORTS))
