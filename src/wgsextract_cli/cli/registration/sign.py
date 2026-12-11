from __future__ import annotations

import argparse

from wgsextract_cli.api._arguments import add_arguments
from wgsextract_cli.api._specs.sign import (
    SignCreateParams,
    SignVerifyParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._certification import tested
from wgsextract_cli.commands._command_needs import (
    MINUTES,
    _n,
)
from wgsextract_cli.commands._messages.sign import CLI_HELP

_REVIEWED = "2026-11-25"
CERTIFICATION = {
    "sign create": tested(
        _REVIEWED,
        "test_sign.py",
        "Fixture signatures created and checked with ssh-keygen.",
    ),
    "sign verify": tested(
        _REVIEWED,
        "test_sign.py",
        "Verification and tamper detection checked on fixture signatures.",
    ),
}

NEEDS = {
    "sign create": _n(MINUTES, optional="ssh-keygen", scale=" for genome-sized files"),
    "sign verify": _n(MINUTES, optional="ssh-keygen", scale=" for genome-sized files"),
}


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("sign", help=CLI_HELP["cmd_sign"])
    subs = parser.add_subparsers(dest="sign_cmd", required=True)
    for name, cls, impl in (
        ("create", SignCreateParams, "create_manifest"),
        ("verify", SignVerifyParams, "verify_manifest"),
    ):
        sub = subs.add_parser(
            name, parents=[base_parser], help=CLI_HELP[f"cmd_sign-{name}"]
        )
        add_arguments(sub, cls)
        sub.set_defaults(
            func=command_handler("wgsextract_cli.commands.sign", impl, cls)
        )
