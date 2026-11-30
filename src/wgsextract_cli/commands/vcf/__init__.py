"""VCF runners and lazy CLI registration."""

from __future__ import annotations

import argparse


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    from wgsextract_cli.cli.registration.vcf import register

    register(subparsers, base_parser)
