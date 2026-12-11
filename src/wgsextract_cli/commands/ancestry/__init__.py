"""Ancestry, relatedness and runs of homozygosity commands."""

from __future__ import annotations

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.ancestry import AncestryRelateParams
from wgsextract_cli.cli.registration.ancestry import register as register

from .relate import run_relate

cmd_relate = cli_handler(AncestryRelateParams, run_relate)
