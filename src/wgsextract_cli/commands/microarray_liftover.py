"""``microarray liftover``: lift a consumer microarray RAW file to another build."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from wgsextract_cli import __version__
from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.microarray import MicroarrayLiftoverParams
from wgsextract_cli.commands.microarray_compare import _template_roots
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.microarray.raw_liftover import (
    DROP_REASONS,
    lift_raw_file,
    provenance_line,
)
from wgsextract_cli.core.microarray.raw_liftover_chains import (
    BUILD_NAMES,
    BUILD_TAGS,
    BUILDS,
    LiftStep,
    TargetStatus,
    all_target_statuses,
    chain_directories,
    missing_chains_message,
    parse_build,
    target_status,
    unavailable_message,
)
from wgsextract_cli.core.microarray.raw_parse import (
    ParsedRawFile,
    build_key,
    parse_raw_file,
    raw_stem,
)
from wgsextract_cli.core.microarray.targets import download_chain, installed_chain_copy
from wgsextract_cli.core.ref_library.assets import resolve_reference_library
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.variant_files import verify_paths_exist


def liftover_library(params: MicroarrayLiftoverParams) -> tuple[str, list[str]]:
    """The reference library chains are downloaded into (--ref when it names a
    folder, else the configured library), and the folders searched for them:
    --ref (or its FASTA's folder) first, then the configured library."""
    configured = resolve_reference_library()
    reflib = configured
    search: list[str] = []
    if params.ref is not None:
        ref = Path(params.ref).expanduser().absolute()
        is_dir = read_scope.may_follow(ref) and ref.is_dir()
        if is_dir:
            reflib = str(ref)
        search.append(str(ref if is_dir else ref.parent))
    return reflib, list(dict.fromkeys(chain_directories(configured, search)))


_library = liftover_library


def _parse(params: MicroarrayLiftoverParams, input_path: Path) -> ParsedRawFile:
    return parse_raw_file(
        input_path,
        template_roots=_template_roots(str(params.ref) if params.ref else None),
    )


def resolve_source_build(
    params: MicroarrayLiftoverParams, input_path: Path
) -> tuple[str, str, ParsedRawFile | None]:
    """The source build key, where it came from, and the parsed file when this
    had to parse it."""
    if params.source_build:
        given = parse_build(params.source_build, "--source-build")
        return given, "--source-build", None
    parsed = _parse(params, input_path)
    key = build_key(parsed.build)
    if key not in BUILDS:
        raise UsageError(
            f"{input_path.name} is on {parsed.build} ({parsed.build_source}), which "
            "no liftOver chain covers; pass --source-build if that is wrong."
        )
    return key, parsed.build_source, parsed


_source_build = resolve_source_build


def _target_values(statuses: list[TargetStatus], download: bool) -> dict[str, str]:
    """GUI values: liftover.<build>Available ("true"/"false") and <build>State."""
    values: dict[str, str] = {}
    for status in statuses:
        tag = BUILD_TAGS[status.target]
        usable = status.state == "ready" or (status.state == "download" and download)
        values[f"liftover.{tag}Available"] = "true" if usable else "false"
        values[f"liftover.{tag}State"] = status.state
    return values


def _list_targets(params: MicroarrayLiftoverParams) -> None:
    result = current_result()
    source: str | None = None
    source_from = ""
    if params.input is not None:
        input_path = Path(params.input).expanduser().absolute()
        verify_paths_exist({"--input": str(input_path)})
        source, source_from, _ = _source_build(params, input_path)
    _reflib, directories = _library(params)
    statuses = all_target_statuses(source, directories)
    download = params.download is True
    values = _target_values(statuses, download)
    if source:
        values["liftover.sourceBuild"] = BUILD_TAGS[source]
    result.set_details(
        {
            "source_build": BUILD_TAGS[source] if source else None,
            "source_build_from": source_from or None,
            "targets": [status.to_dict() for status in statuses],
            "values": values,
        }
    )
    if params.values:
        human_output(json.dumps({"values": values}, sort_keys=True))
        return
    if source:
        human_output(f"Input build: {BUILD_NAMES[source]} ({source_from})")
    for status in statuses:
        note = {
            "ready": "available",
            "same": "the input is already on this build",
            "unavailable": "no liftOver chain leads here",
            "download": "needs --download: "
            + ", ".join(c.name for c in status.missing),
        }[status.state]
        human_output(f"  {BUILD_NAMES[status.target]:<20} {note}")


def _install_missing(
    status: TargetStatus, reflib: str, directories: list[str]
) -> TargetStatus:
    steps: list[LiftStep] = []
    for step in status.steps:
        if step.path is None:
            Path(reflib).mkdir(parents=True, exist_ok=True)
            dest = str(Path(reflib, step.chain.name))
            if not download_chain(step.chain, dest):
                raise WGSExtractError(
                    f"Could not download {step.chain.name} "
                    f"(tried {', '.join(step.chain.urls)})."
                )
            found = installed_chain_copy(step.chain, [reflib, *directories])
            step = LiftStep(step.source, step.target, step.chain, str(found or dest))
        steps.append(step)
    return TargetStatus(status.target, "ready", tuple(steps))


def _output_path(folder: Path, input_path: Path, target: str) -> Path:
    """<stem>_<build>.<the input's text extension>; archives are written unpacked."""
    name = input_path.name.lower().removesuffix(".gz").removesuffix(".zip")
    suffix = next((s for s in (".csv", ".tsv") if name.endswith(s)), ".txt")
    return folder / f"{raw_stem(input_path)}_{BUILD_TAGS[target]}{suffix}"


def run_microarray_liftover(params: MicroarrayLiftoverParams) -> None:
    if params.targets:
        _list_targets(params)
        return
    assert params.input is not None and params.target is not None
    result = current_result()
    input_path = Path(params.input).expanduser().absolute()
    verify_paths_exist({"--input": str(input_path)})
    result.add_input(input_path, "raw_file")
    target = parse_build(params.target, "--target")
    source, source_from, parsed = _source_build(params, input_path)
    # Known reverse-strand calls of the detected chip are put right first.
    strand_quirks = (parsed or _parse(params, input_path)).strand_quirks
    if source == target:
        raise UsageError(
            f"{input_path.name} is already on {BUILD_NAMES[target]} ({source_from}); "
            "pass --source-build if that is wrong."
        )
    reflib, directories = _library(params)
    status = target_status(source, target, directories)
    if status.state == "unavailable":
        raise UsageError(unavailable_message(source, target))
    if status.state == "download":
        if params.download is not True:
            raise UsageError(missing_chains_message(status, source))
        status = _install_missing(status, reflib, directories)

    folder = params.output_folder().expanduser().absolute()
    output = _output_path(folder, input_path, target)
    if output == input_path or (output.exists() and output.samefile(input_path)):
        raise UsageError(
            f"Output {output} would overwrite the input; choose another --outdir."
        )
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder, prefix=".wgse_raw_liftover_") as work:
        staged = Path(work, output.name)
        tally = lift_raw_file(
            input_path,
            staged,
            status.steps,
            target=target,
            provenance=provenance_line(target, __version__),
            strand_quirks=strand_quirks,
        )
        publish_output_set({staged: output})

    chains = [step.chain.name for step in status.steps]
    result.set_manifest_stem(folder / output.stem)
    result.add_output(
        output, "raw_liftover", kind="csv" if output.suffix == ".csv" else "tsv"
    )
    details = {
        "source_build": BUILD_TAGS[source],
        "source_build_from": source_from,
        "target_build": BUILD_TAGS[target],
        "chains": chains,
        **tally.to_dict(),
    }
    result.set_details(details)
    result.add_metrics(
        total_markers=tally.total,
        lifted_markers=tally.lifted,
        dropped_markers=tally.dropped_total,
        complemented_markers=tally.inverted,
        strand_corrected_markers=tally.strand_corrected,
        **{
            f"dropped_{reason}": tally.dropped.get(reason, 0) for reason in DROP_REASONS
        },
    )
    if tally.dropped_total:
        reasons = ", ".join(
            f"{reason.replace('_', ' ')} {count:,}"
            for reason in DROP_REASONS
            if (count := tally.dropped.get(reason, 0))
        )
        result.warn(
            "raw_liftover_dropped",
            f"{tally.dropped_total:,} of {tally.total:,} markers could not be placed "
            f"on {BUILD_NAMES[target]} and were left out ({reasons}).",
            dropped=tally.dropped_total,
            total=tally.total,
        )
    human_output(
        f"Lifted {input_path.name} from {BUILD_NAMES[source]} ({source_from}) to "
        f"{BUILD_NAMES[target]} with {', '.join(chains)}.\n"
        f"  Markers kept: {tally.lifted:,} of {tally.total:,} "
        f"({tally.inverted:,} complemented in inverted regions, "
        f"{tally.strand_corrected:,} known reverse-strand calls corrected)\n"
        f"  Markers dropped: {tally.dropped_total:,}\n"
        f"  Output: {output}"
    )


run = cli_handler(MicroarrayLiftoverParams, run_microarray_liftover)
