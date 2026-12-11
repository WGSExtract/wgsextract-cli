"""Enumerate all server operations for discovery and contract generation."""

import functools
from types import ModuleType

from .operation_lookup import Operation, _module_operations


@functools.cache
def operations() -> dict[str, Operation]:
    """Every operation, by name, in the API's order."""
    from wgsextract_cli import api
    from wgsextract_cli.api import _server_bam

    groups = [
        value
        for name in api.__all__
        if isinstance(value := getattr(api, name), ModuleType)
    ]
    return {
        name: operation
        for module in (*groups, _server_bam)
        for name, operation in _module_operations(module).items()
    }


def find_tool(tool_name: str) -> Operation | None:
    return next((o for o in operations().values() if o.tool_name == tool_name), None)
