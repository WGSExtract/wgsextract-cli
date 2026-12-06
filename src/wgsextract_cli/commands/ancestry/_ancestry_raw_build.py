"""Choose the genome build for ancestry from a parsed microarray raw file."""

from __future__ import annotations

from wgsextract_cli.core import ancestry_reference
from wgsextract_cli.core.microarray.raw_parse import ParsedRawFile, build_key
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.utils import WGSExtractError


def select_raw_build(raw: ParsedRawFile, given: str | None) -> str | None:
    """The build to read ``raw`` on, or None to try every reference build.

    An exact chip-coordinate fingerprint outranks the file header (notably,
    an older SelfDecode export declares GRCh38 but reports GRCh37 positions)."""
    declared = build_key(raw.export.declared_build)
    revision = raw.detection.best
    detected = (
        build_key(raw.build)
        if revision is not None and revision.match == "exact"
        else None
    )
    if detected and declared and detected != declared:
        warn(
            "ancestry_raw_build_mismatch",
            f"{raw.filename} declares {declared}, but its coordinates match "
            f"the {detected} chip revision exactly; using {detected}.",
        )
    elif given and declared and given != declared and not detected:
        warn(
            "ancestry_raw_build_mismatch",
            f"{raw.filename} declares {declared}; using the explicit --build {given}.",
        )
    selected = detected or given or declared
    if selected and selected not in ancestry_reference.BUILDS:
        raise WGSExtractError(
            f"{raw.filename} uses {raw.build if detected else raw.export.declared_build}, "
            "which the ancestry reference does not cover. "
            "Convert it first with microarray liftover."
        )
    if given and detected and given != detected:
        raise WGSExtractError(
            f"--build {given} conflicts with the exact {detected} chip coordinates "
            f"in {raw.filename}."
        )
    return selected
