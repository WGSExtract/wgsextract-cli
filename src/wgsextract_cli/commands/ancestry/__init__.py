"""Ancestry, relatedness and runs of homozygosity commands."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

__all__ = ["cmd_relate"]
_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "cmd_relate": (".relate", "cmd_relate"),
    "run_relate": (".relate", "run_relate"),
}

if TYPE_CHECKING:
    from .relate import cmd_relate as cmd_relate
    from .relate import run_relate as run_relate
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
