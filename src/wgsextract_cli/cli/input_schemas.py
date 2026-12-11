"""Typed command input schemas for CLI help, from registered arguments."""

from typing import Any

from wgsextract_cli.core.network_options import NETWORK_PARAMS


def input_schema(path: str, *, include_network: bool) -> dict[str, Any] | None:
    """Use the Args spec already registered for the command, not the public API."""
    from wgsextract_cli.api._arguments import command_params
    from wgsextract_cli.api._params import param_fields, parameter_schema

    cls = command_params(path)
    if cls is None or not cls.CLI_INPUT_SCHEMA:
        return None
    schema = parameter_schema(cls)
    schema.pop("$schema", None)
    for field in param_fields(cls):
        if not include_network and field.name in NETWORK_PARAMS:
            schema["properties"].pop(field.name)
            continue
        key = "x-cli-positional" if field.spec.positional else "x-cli-flag"
        schema["properties"][field.name][key] = max(field.flags, key=len)
    return schema
