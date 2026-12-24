"""Lossless alignment output profiles; the default keeps samtools' defaults."""

import subprocess

from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.process_registry import launch_program
from wgsextract_cli.core.ref_library.lookup import restricted_hts_env
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import (
    ToolLaunchError,
    UsageError,
    WGSExtractError,
)

_CRAM_PROFILES = {
    "archive": (("archive", "version=3.1"), (3, 1)),
    "calling": (("version=3.0",), (3, 0)),
    "fast": (("version=3.1", "fast"), (3, 1)),
}
OUTPUT_PROFILES = ("default", *_CRAM_PROFILES)


def resolve_alignment_output(
    format_: str | None,
    profile: str | None,
    configured_profile: str,
) -> tuple[str, str]:
    """Resolve the output format and profile without probing the encoder."""
    selected = profile or configured_profile
    output_profile_options(selected)
    if selected == "default":
        return format_ or "BAM", selected
    if format_ == "BAM":
        if profile is not None:
            raise UsageError(
                f"--output-profile {selected} writes CRAM, not "
                "explicit --format BAM. Use --output-profile default "
                "for BAM, or --format CRAM."
            )
        return "BAM", "default"
    return "CRAM", selected


def output_profile_options(profile: str) -> list[str]:
    if profile == "default":
        return []
    try:
        options, _ = _CRAM_PROFILES[profile]
    except KeyError:
        raise UsageError(f"Unknown output profile: {profile!r}.") from None
    return [arg for option in options for arg in ("--output-fmt-option", option)]


def validate_output_profile(profile: str) -> None:
    """Check the installed encoder, including the version it actually writes."""
    options = output_profile_options(profile)
    if not options:
        return
    try:
        version = probe_cram_output_version(options)
    except ToolLaunchError:
        raise  # it says why this samtools can't run here
    except (OSError, subprocess.SubprocessError) as error:
        raise WGSExtractError(
            f"Installed samtools cannot write the {profile} output profile. "
            "Use --output-profile default or install a samtools supporting "
            "the requested CRAM options."
        ) from error
    _, expected = _CRAM_PROFILES[profile]
    if version != expected:
        raise WGSExtractError(
            f"Installed samtools did not write the CRAM version required by "
            f"the {profile} output profile."
        )


def probe_cram_output_version(options: list[str]) -> tuple[int, int] | None:
    """Return the CRAM version actually emitted by the configured samtools."""
    tool = get_tool_path("samtools")
    if not tool:
        raise WGSExtractError("samtools is required for CRAM output.")
    command = [*_tool_command_parts(tool), "view", "-C", *options, "-o", "-", "-"]
    result: subprocess.CompletedProcess[bytes] = launch_program(
        subprocess.run,
        command,
        input=b"@HD\tVN:1.6\n",
        capture_output=True,
        check=True,
        timeout=30,
        env=restricted_hts_env(command, None),
    )
    output = result.stdout
    if len(output) >= 6 and output[:4] == b"CRAM":
        return output[4], output[5]
    return None
