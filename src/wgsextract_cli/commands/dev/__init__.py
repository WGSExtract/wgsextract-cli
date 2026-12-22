"""Developer task implementations."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

__all__ = ["cmd_fake_data", "generate_fake_genomics_data", "run_fake_data"]
_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "cmd_fake_data": (".fake_data_cmd", "cmd_fake_data"),
    "run_fake_data": (".fake_data_cmd", "run_fake_data"),
    "generate_fake_genomics_data": (".fake_data", "generate_fake_genomics_data"),
}

if TYPE_CHECKING:
    from .fake_data import (
        generate_fake_genomics_data as generate_fake_genomics_data,
    )
    from .fake_data_cmd import (
        cmd_fake_data as cmd_fake_data,
    )
    from .fake_data_cmd import (
        run_fake_data as run_fake_data,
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
