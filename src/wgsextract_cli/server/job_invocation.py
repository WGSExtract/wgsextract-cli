"""A terminal invocation for the typed arguments handed to a server worker."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from wgsextract_cli.api._params import Params, param_fields
from wgsextract_cli.core.results import redact_argv

if TYPE_CHECKING:
    from .transport import JobInvocation

_PS_BARE = re.compile(r"[a-zA-Z0-9_/.:+=-]+")
_PS_QUOTES = str.maketrans({quote: quote * 2 for quote in "'‘’‚‛"})


def _powershell_quote(value: str) -> str:
    if _PS_BARE.fullmatch(value):
        return value
    return "'" + value.translate(_PS_QUOTES) + "'"


def _scalar(value: Any) -> bool:
    return isinstance(value, (str, int, float)) and not isinstance(value, bool)


def _flag_value(flag: str, value: str) -> list[str]:
    return [f"{flag}={value}"] if value.startswith("-") else [flag, value]


def _arguments(params: Params) -> list[str] | None:
    command = shlex.split(params.CLI_COMMAND or params.COMMAND)
    options: list[str] = []
    positionals: list[str] = []
    values = params.to_dict()
    for field in param_fields(type(params)):
        value = values[field.name]
        spec = field.spec
        if (
            spec.local_only
            or value is None
            or (not field.required and getattr(params, field.name) == field.default)
        ):
            continue
        flag = field.flags[0]
        if flag in command:
            # A mode alias such as ref library --delete already names this option.
            command.remove(flag)
        if spec.action == "store_true" and value is True:
            options.append(flag)
        elif spec.action == "boolean_optional" and isinstance(value, bool):
            options.append(flag if value else f"--no-{flag.removeprefix('--')}")
        elif spec.positional:
            items = value if isinstance(value, list) else [value]
            if not all(_scalar(item) for item in items):
                return None
            positionals.extend(map(str, items))
        elif isinstance(value, list) and all(_scalar(item) for item in value):
            items = list(map(str, value))
            if spec.action == "append":
                for item in items:
                    options.extend(_flag_value(flag, item))
            elif not items or any(item.startswith("-") for item in items):
                # A multi-value argparse option cannot take arbitrary option-like words.
                return None
            else:
                options.extend([flag, *items])
        elif _scalar(value):
            options.extend(_flag_value(flag, str(value)))
        else:
            return None
    return [*command, *options, *(["--", *positionals] if positionals else [])]


def recorded_invocation(
    params: Params,
    config: str | None,
    *,
    debug: bool,
    card: bool | None,
    working_copy_args: Sequence[str],
    windows: bool = os.name == "nt",
) -> JobInvocation | None:
    if params.PRIVATE_PROVENANCE or not params.certification_path():
        return None
    arguments = _arguments(params)
    if arguments is None:
        return None
    flags = list(working_copy_args)
    if config:
        flags.extend(_flag_value("--config", config))
    if debug:
        flags.append("--debug")
    if card is not None:
        flags.append("--card" if card else "--no-card")
    # The worker calls the typed API directly; the recorded CLI syntax is a
    # replay of those arguments, not the internal Python worker's process argv.
    argv = ["wgsextract", *flags, *arguments]
    if redact_argv(argv) != argv:
        return None
    if windows:
        return {
            "argv": argv,
            "shell": "powershell",
            "command": " ".join(map(_powershell_quote, argv)),
        }
    return {"argv": argv, "shell": "posix", "command": shlex.join(argv)}
