"""VCF input selection and callset kind detection."""

import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

_SV_NAME_TOKENS = {"sv", "svs", "pbsv", "sniffles"}


def detect_vcf_type(vcf_path: str) -> str:
    """Guess SNV/InDel, CNV, or SV from file-name tokens (e.g. sample_sv.vcf.gz)."""
    tokens = set(re.split(r"[^a-z0-9]+", Path(vcf_path).name.lower()))
    if "cnv" in tokens:
        return "cnv"
    if tokens & _SV_NAME_TOKENS:
        return "sv"
    return "snp-indel"


def vcf_workflow_annotations(vcf_type: str) -> tuple[str, ...]:
    if vcf_type == "snp-indel":
        return (
            "clinvar", "revel", "phylop", "cadd", "gerp", "gnomad",
            "spliceai", "alphamissense", "pharmgkb", "vep",
        )  # fmt: skip
    return "clinvar", "gnomad"  # CNVs and SVs


def vcf_input_option(args: object) -> Literal["vcf_input", "input"] | None:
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


def select_vcf_input(args: object) -> str | None:
    option = vcf_input_option(args)
    return str(getattr(args, option)) if option else None


def resolve_vcf_input(args: Any) -> None:
    """Leave set only the option naming the VCF the command reads, so that
    only it is checked and recorded as an input: ``vcf_input`` (config
    default_input_vcf when not given) or ``input``, as ``select_vcf_input``
    picks; neither when ``vcf trio --proband`` names it. Idempotent."""
    from .config import settings
    from .vcf_repair import ftdna_pipe_mode

    explicit: set[str] = getattr(args, "_explicit_dests", set())
    if getattr(args, "vcf_input", None) is None and "vcf_input" not in explicit:
        args.vcf_input = settings.get("default_input_vcf")
    if getattr(args, "proband", None) or ftdna_pipe_mode(args):
        args.input = args.vcf_input = None
        return
    option = vcf_input_option(args)
    if option != "vcf_input":
        args.vcf_input = None
    if option != "input":
        args.input = None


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
