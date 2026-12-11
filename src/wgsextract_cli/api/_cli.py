"""Run typed command handlers from parsed CLI arguments."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from typing import TypeVar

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
        run_inline(from_namespace(cls, args), lambda p: impl(p, **options), explicit)

    handler.__module__ = impl.__module__
    handler.__name__ = handler.__qualname__ = f"cli_{cls.__name__}"
    handler.__doc__ = f"Run {cls.COMMAND!r} from parsed CLI arguments."
    return handler
