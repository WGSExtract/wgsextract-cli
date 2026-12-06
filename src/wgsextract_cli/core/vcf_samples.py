"""Sample identity for single-person VCF/BCF operations."""

import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Literal, overload

from .paths import PathInput
from .utils import UsageError, run_command

COHORT_INFO = frozenset({"AC", "AN", "AF", "NS", "DP", "DP4"})


def header_samples(header: str) -> list[str]:
    """Return sample columns, in file order, from the VCF column header."""
    for line in header.splitlines():
        if line.startswith("#CHROM\t"):
            return line.split("\t")[9:]
    return []


def list_samples(path: PathInput) -> list[str]:
    """Read all sample names; do not mistake a failed read for a sites-only VCF."""
    result = run_command(["bcftools", "query", "-l", path], capture_output=True)
    return result.stdout.splitlines()


def _identity(path: PathInput | None) -> str | None:
    from .config import get
    from .genome_library import GENOME_CONFIG_NAME, read_genome_config
    from .paths import is_cloud_offline_path
    from .read_scope import may_follow
    from .sample_context import workspace_for

    workspace = workspace_for(path)
    if workspace:
        config = workspace.folder / GENOME_CONFIG_NAME
        if may_follow(config) and not is_cloud_offline_path(config):
            identity = read_genome_config(config).get("vcf_sample")
            if isinstance(identity, str) and identity:
                return identity
    configured = get("vcf_sample")
    if isinstance(configured, str) and configured:
        return configured
    return workspace.folder.name if workspace else None


@overload
def vcf_sample_index(
    samples: Sequence[str],
    selected: str | None,
    *,
    path: PathInput | None = None,
    label: str | None = None,
    option: str = "--sample",
    use_identity: bool = True,
    allow_sites_only: Literal[False] = False,
) -> int: ...


@overload
def vcf_sample_index(
    samples: Sequence[str],
    selected: str | None,
    *,
    path: PathInput | None = None,
    label: str | None = None,
    option: str = "--sample",
    use_identity: bool = True,
    allow_sites_only: Literal[True],
) -> int | None: ...


def vcf_sample_index(
    samples: Sequence[str],
    selected: str | None,
    *,
    path: PathInput | None = None,
    label: str | None = None,
    option: str = "--sample",
    use_identity: bool = True,
    allow_sites_only: bool = False,
) -> int | None:
    """Resolve an exact sample column, never falling back to the first of many."""
    source = label or str(path or "Input VCF")
    if not samples:
        if selected is None and allow_sites_only:
            return None
        raise UsageError(f"{source} has no samples.")
    if selected is None:
        if len(samples) == 1:
            return 0
        identity = _identity(path) if use_identity else None
        if identity is not None and samples.count(identity) == 1:
            return samples.index(identity)
        raise UsageError(
            f"{source} has {len(samples)} samples; "
            f"choose one with {option} ({', '.join(samples)})."
        )
    if samples.count(selected) != 1:
        problem = (
            "no sample named" if selected not in samples else "an ambiguous sample name"
        )
        raise UsageError(
            f"{source} has {problem} {selected!r} (samples: {', '.join(samples)})."
        )
    return samples.index(selected)


def select_sample(path: PathInput, selected: str | None = None) -> str:
    """Select the sample of a VCF/BCF from its header and original input path."""
    samples = list_samples(path)
    return samples[vcf_sample_index(samples, selected, path=path)]


def sample_file_args(directory: PathInput, sample: str) -> list[str]:
    """Pass one literal name to bcftools, not a comma list or caret exclusion."""
    names = Path(directory, "selected.samples")
    names.write_text(f"{sample}\n", encoding="utf-8", newline="\n")
    return ["--samples-file", str(names)]


def check_sample_view(
    path: PathInput, names: Sequence[str], sample: str | None
) -> None:
    if list(names) != ([sample] if sample is not None else []):
        raise UsageError(f"{path} changed after sample selection; retry.")


@contextmanager
def sample_view_args(
    sample: str | None, *, fallback: PathInput | None = None
) -> Iterator[list[str]]:
    """Keep bcftools' sample file alive while the selected VCF view is read."""
    if sample is None:
        yield []
        return
    from .temp_directory import configured_temp_directory

    with tempfile.TemporaryDirectory(
        dir=configured_temp_directory() or fallback, prefix=".wgse_sample_"
    ) as directory:
        yield [*sample_file_args(directory, sample), "--no-update"]
