"""Generating a command's argparse options from its Params, and the CLI handler
that turns parsed arguments back into Params."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from typing import TypeVar

from ._cli_args import (
    _COMMAND_PARAMS as _COMMAND_PARAMS,
)
from ._cli_args import (
    _element_type as _element_type,
)
from ._cli_args import (
    _value_type as _value_type,
)
from ._cli_args import (
    add_arguments as add_arguments,
)
from ._cli_args import (
    add_typed_subcommand as add_typed_subcommand,
)
from ._cli_args import (
    command_params as command_params,
)
from ._params import Params, from_namespace, param_fields
from ._runtime import run_inline

P = TypeVar("P", bound=Params)


def cli_handler(
    cls: type[P], impl: Callable[..., None], **render: str
) -> Callable[[argparse.Namespace], None]:
    """The ``func`` of a command parser: parsed arguments → ``cls`` → ``impl``.

    ``render`` maps keyword arguments of ``impl`` to CLI-only presentation
    options (``as_csv="csv"``) that are not part of the API.
    """

    def handler(args: argparse.Namespace) -> None:
        options = {name: getattr(args, dest, False) for name, dest in render.items()}
        typed: set[str] = getattr(args, "_explicit_dests", set())
        explicit = {item.name for item in param_fields(cls) if item.dest in typed}
        run_inline(
            from_namespace(cls, args),
            lambda p: impl(p, **options),
            explicit,
            preflight=not getattr(args, "_preflight_done", False),
        )

    handler.__module__ = impl.__module__
    handler.__name__ = handler.__qualname__ = f"cli_{cls.__name__}"
    handler.__doc__ = f"Run {cls.COMMAND!r} from parsed CLI arguments."
    return handler
