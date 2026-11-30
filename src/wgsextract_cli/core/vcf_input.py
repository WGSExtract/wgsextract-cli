"""Selection of a VCF from the parsed input options."""

import argparse
from typing import Literal


def vcf_input_option(args: argparse.Namespace) -> Literal["vcf_input", "input"] | None:
    """
    Pick the VCF a command should read.

    An explicit --vcf-input wins, then an explicit --input; otherwise the
    genome-selected or configured VCF, then the configured input.
    """
    input_path = getattr(args, "input", None)
    vcf_input = getattr(args, "vcf_input", None)
    explicit_dests: set[str] = getattr(args, "_explicit_dests", set())

    if vcf_input and "vcf_input" in explicit_dests:
        return "vcf_input"
    if "input" in explicit_dests and input_path:
        return "input"
    if vcf_input:
        return "vcf_input"
    return "input" if input_path else None


def select_vcf_input(args: argparse.Namespace) -> str | None:
    option = vcf_input_option(args)
    return str(getattr(args, option)) if option else None
