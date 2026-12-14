"""Cached CLI parser and dispatch helpers split out from ``tests.vcf_pipeline_helpers``."""

from __future__ import annotations

import functools
import sys
from collections.abc import Sequence
from typing import Any

from wgsextract_cli.core.config import settings

# Keys verified never read by ``build_parser`` or any command registration.
_PARSER_IGNORED_SETTINGS_KEYS = frozenset({"state_directory"})


def _settings_snapshot() -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted(
            (key, repr(value))
            for key, value in settings.items()
            if key not in _PARSER_IGNORED_SETTINGS_KEYS
        )
    )


def _command_names_snapshot() -> tuple[tuple[str, str], ...]:
    params_mod = sys.modules.get("wgsextract_cli.api._params")
    if params_mod is None:
        return ()
    params_base = getattr(params_mod, "Params", None)
    if not isinstance(params_base, type):
        return ()
    seen: list[tuple[str, str]] = []
    stack = list(params_base.__subclasses__())
    while stack:
        cls = stack.pop()
        stack.extend(cls.__subclasses__())
        command = getattr(cls, "COMMAND", None)
        if command:
            seen.append((f"{cls.__module__}.{cls.__qualname__}", str(command)))
    seen.sort()
    return tuple(seen)


@functools.lru_cache(maxsize=32)
def _cached_parser_for(
    snapshot: tuple[tuple[str, str], ...],
    command_names: tuple[tuple[str, str], ...],
    lazy: bool,
) -> tuple[Any, Any]:
    del snapshot, command_names
    return _real_build_parser()(lazy=lazy)


@functools.cache
def _real_build_parser() -> Any:
    from wgsextract_cli.cli import parser as cli_parser

    return cli_parser.build_parser


def cached_lazy_parser() -> tuple[Any, Any]:
    """Return a cached lazy CLI parser matching live ``settings`` and commands."""
    return _cached_parser_for(_settings_snapshot(), _command_names_snapshot(), True)


def cached_eager_parser() -> tuple[Any, Any]:
    """Return a cached full CLI parser matching live ``settings`` and commands."""
    return _cached_parser_for(_settings_snapshot(), _command_names_snapshot(), False)


def install_cached_build_parser(monkeypatch: Any) -> None:
    """Route ``cli.parser.build_parser`` through the settings-keyed parser cache."""
    from wgsextract_cli.cli import parser as cli_parser

    # Capture the real builder before monkeypatching so recursive calls use it.
    _real_build_parser()

    def _cached(*, lazy: bool = False) -> tuple[Any, Any]:
        return cached_lazy_parser() if lazy else cached_eager_parser()

    monkeypatch.setattr(cli_parser, "build_parser", _cached)


def fast_run_wgsextract(*argv: str) -> None:
    """Parse and run a CLI command using a settings-keyed cached lazy parser."""
    from wgsextract_cli.cli.parser import parse_args

    args, _ = parse_args(*cached_lazy_parser(), list(argv))
    args.func(args)


def fast_parse_and_dispatch(argv: Sequence[str]) -> None:
    """Parse with the cached lazy parser and run through ``dispatch_command``."""
    from wgsextract_cli.cli.dispatch import dispatch_command
    from wgsextract_cli.cli.parser import parse_args

    args, explicit = parse_args(*cached_lazy_parser(), list(argv))
    dispatch_command(args, explicit)
