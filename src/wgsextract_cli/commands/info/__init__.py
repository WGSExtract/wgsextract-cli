from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

__all__ = ["run_coverage", "run_info"]
_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "run_coverage": (".runner", "run_coverage"),
    "run_info": (".runner", "run_info"),
}

if TYPE_CHECKING:
    from .runner import run_coverage as run_coverage
    from .runner import run_info as run_info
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
