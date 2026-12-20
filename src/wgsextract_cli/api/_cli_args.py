"""Generate a command's argparse options from its Params without loading API runtime."""

from __future__ import annotations

import argparse
import os
import typing
from collections.abc import Callable
from typing import Any

from ._params import UNSET, Params, fixed_length, param_fields

_COMMAND_PARAMS: dict[str, type[Params]] = {}


def command_params(command: str) -> type[Params] | None:
    """The typed contract registered for this CLI command."""
    return _COMMAND_PARAMS.get(command)


def add_typed_subcommand(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
    cls: type[Params],
    func: Callable[[argparse.Namespace], None],
    *,
    help_text: str,
    config_defaults: bool = False,
) -> argparse.ArgumentParser:
    """Register the CLI leaf using the same command path as API discovery."""
    parser = subparsers.add_parser(
        cls.COMMAND.rsplit(" ", 1)[-1], parents=[base_parser], help=help_text
    )
    add_arguments(parser, cls, config_defaults=config_defaults)
    parser.set_defaults(func=func)
    return parser


def add_arguments(
    parser: argparse.ArgumentParser, cls: type[Params], *, config_defaults: bool = False
) -> None:
    """Add an option for every non-shared field of ``cls``, in field order.

    With ``config_defaults``, an option whose field has a ``config_key``
    defaults to that setting, so the run's recorded parameters show the value
    in effect (as the shared options' do).
    """
    from wgsextract_cli.core.config import settings

    _COMMAND_PARAMS[cls.COMMAND] = cls
    groups: dict[str, argparse._MutuallyExclusiveGroup] = {}
    sections: dict[str, argparse._ArgumentGroup] = {}
    for item in param_fields(cls):
        spec = item.spec
        if spec.shared:
            continue
        if spec.positional:
            # argparse shows a positional by its dest when it has no metavar.
            metavar = None if spec.metavar == item.dest else spec.metavar
            positional: dict[str, Any] = {"metavar": metavar, "help": spec.help}
            if spec.remainder:
                positional["nargs"] = argparse.REMAINDER
            elif typing.get_origin(item.base_type) is tuple:
                positional["nargs"] = "+" if item.required else "*"
            elif not item.required:
                positional.update(nargs="?", default=item.default)
            parser.add_argument(item.dest, **positional)
            continue
        target: argparse._ActionsContainer = parser
        if spec.group:
            title, description = spec.group
            if title not in sections:
                sections[title] = parser.add_argument_group(title, description)
            target = sections[title]
        if spec.exclusive:
            if spec.exclusive not in groups:
                groups[spec.exclusive] = target.add_mutually_exclusive_group()
            target = groups[spec.exclusive]
        kwargs: dict[str, Any] = {"dest": item.dest, "help": spec.help}
        if item.required:
            kwargs["required"] = True
        elif spec.action in ("append", "extend"):
            kwargs["default"] = None if item.default is None else list(item.default)
        elif config_defaults and spec.config_key:
            kwargs["default"] = settings.get(spec.config_key, item.default)
        elif isinstance(item.default, os.PathLike):
            kwargs["default"] = os.fspath(item.default)
        else:
            kwargs["default"] = item.default
        if spec.action == "store_true":
            kwargs["action"] = "store_true"
        elif spec.action == "append":
            kwargs["action"] = "append"
        elif spec.action == "extend":
            kwargs.update(action="extend", nargs="+")
        elif spec.action == "boolean_optional":
            kwargs["action"] = argparse.BooleanOptionalAction
        if item.tuple_length is not None:
            kwargs["nargs"] = item.tuple_length
        elif spec.action == "store" and typing.get_origin(item.base_type) is tuple:
            kwargs["nargs"] = "+"
        if spec.action in ("store", "append", "extend"):
            value_type = spec.cli_type or _value_type(_element_type(item.base_type))
            if value_type is not None:
                kwargs["type"] = value_type
            if spec.choices is not None:
                kwargs["choices"] = spec.choices
            if spec.metavar is not None:
                kwargs["metavar"] = spec.metavar
            if spec.bare_value is not UNSET:
                kwargs.update(nargs="?", const=spec.bare_value)
        target.add_argument(*item.flags, **kwargs)
        if spec.hidden_flags:
            target.add_argument(
                *spec.hidden_flags, **{**kwargs, "help": argparse.SUPPRESS}
            )


def _value_type(tp: Any) -> Callable[[str], Any] | None:
    return tp if tp in (int, float) else None


def _element_type(tp: Any) -> Any:
    """A fixed-length tuple's element type (``tuple[float, float]``: float)."""
    return typing.get_args(tp)[0] if fixed_length(tp) is not None else tp
