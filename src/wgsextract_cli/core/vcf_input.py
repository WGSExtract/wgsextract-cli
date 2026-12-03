"""VCF input selection and callset kind detection."""

import argparse
import subprocess
from collections.abc import Callable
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


def _read_header(path: str) -> str:
    from .utils import run_command

    return run_command(
        ["bcftools", "view", "-h", "--no-version", path], capture_output=True
    ).stdout


def _any_record(
    path: str, matches: Callable[[str, str, str], bool], *selection: str
) -> bool:
    from .utils import ToolExecutionError, popen

    command = [
        "bcftools",
        "query",
        "--allow-undef-tags",
        "-f",
        "%POS\t%ALT\t%INFO/END\n",
        *selection,
        path,
    ]
    with popen(command, stdout=subprocess.PIPE, text=True) as proc:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                pos, alts, end = line.rstrip("\n").split("\t")
                if matches(pos, alts, end):
                    return True
            if code := proc.wait():
                raise ToolExecutionError(code, command)
            return False
        finally:
            if proc.poll() is None:
                proc.kill()


def is_gvcf(path: str, header: str | None = None) -> bool:
    """Detect reference-confidence VCF/BCF, independent of suffix or record order.

    WGS Extract evidence or GATK bands identify a gVCF even with no blocks.
    An ALT declaration alone is not proof: e.g. ``bcftools call -mv`` also
    declares ``<*>`` in variant-only output. Otherwise, scan until a record
    has a symbolic reference ALT (even alongside real ALTs), or a reference-only
    ALT of ``.`` and a valid ``INFO/END`` span. END on a structural variant,
    a bare spanning-deletion ``*``, and a single-site ``.`` alone do not count.
    """
    from .reference_evidence_records import header_declares_gvcf
    from .variant_confidence import SYMBOLIC_REFERENCE_ALTS

    if header_declares_gvcf(_read_header(path) if header is None else header):
        return True

    def evidence(pos: str, alts: str, end: str) -> bool:
        if alts == ".":
            return end.isdecimal() and int(end) >= int(pos)
        if "," in alts:
            return bool(SYMBOLIC_REFERENCE_ALTS.intersection(alts.split(",")))
        return alts in SYMBOLIC_REFERENCE_ALTS

    return _any_record(path, evidence)


def has_spanning_symbolic_variant(path: str, region: str | None) -> bool:
    """Whether a real symbolic variant uses END to give its span."""
    from .variant_confidence import SYMBOLIC_REFERENCE_ALTS
    from .vcf_header import attributes

    if not any(
        line.startswith("##INFO=<") and attributes(line[8:-1]).get("ID") == "END"
        for line in _read_header(path).splitlines()
    ):
        return False

    def symbolic_variant(_pos: str, alts: str, _end: str) -> bool:
        return any(
            alt.startswith("<") and alt not in SYMBOLIC_REFERENCE_ALTS
            for alt in alts.split(",")
        )

    selection = ("-r", region) if region else ()
    return _any_record(
        path, symbolic_variant, *selection, "-i", 'INFO/END>POS && ALT~"<"'
    )
