"""Shared reference-library lookup for annotation tracks and their liftOver chain."""

from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

from wgsextract_cli.core import execution_context, read_scope
from wgsextract_cli.core.builds import (
    HG37_BUILD_ALIASES,
    HG38_BUILD_ALIASES,
    is_hg37_build,
    is_hg38_build,
)
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.liftover_chains import GRCH38_TO_GRCH37_CHAIN
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.paths import absolute_path, expand_path
from wgsextract_cli.core.ref_library.layout import DOWNLOAD_DIRS
from wgsextract_cli.core.utils import UsageError

# Annotation track -> (config_key, filename prefix, preferred extensions).
ANNOTATION_TRACK_SPECS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "clinvar": ("clinvar_vcf_path", "clinvar", (".vcf.gz",)),
    "revel": ("revel_tsv_path", "revel", (".tsv.gz", ".vcf.gz")),
    "phylop": ("phylop_tsv_path", "phylop", (".bw", ".tsv.gz", ".vcf.gz")),
    "cadd": ("cadd_tsv_path", "cadd", (".tsv.gz",)),
    "cadd_indel": ("cadd_indel_tsv_path", "cadd_indel", (".tsv.gz",)),
    "gerp": ("gerp_bigwig_path", "gerp", (".bw", ".bigWig")),
    # The v4.1 allele-frequency table (`data get gnomad --release 4.1`) wins over
    # the v2.1.1 exome VCF when both are installed.
    "gnomad": ("gnomad_vcf_path", "gnomad", (".tsv.gz", ".vcf.bgz", ".vcf.gz")),
    "spliceai": ("spliceai_vcf_path", "spliceai", (".vcf.gz", ".vcf.bgz")),
    "alphamissense": (
        "alphamissense_vcf_path",
        "alphamissense",
        (".tsv.gz", ".vcf.gz", ".vcf.bgz"),
    ),
    "pharmgkb": ("pharmgkb_vcf_path", "pharmgkb", (".vcf.gz", ".vcf.bgz", ".tsv.gz")),
}


def annotation_search_groups(resource_roots: Sequence[str]) -> list[list[str]]:
    """Per resource root: the root, then downloads/ and ref/ as one place,
    so a better-ranked name (gnomAD v4.1 over v2.1.1) wins across both."""
    return [
        [str(Path(root, d)) for d in group]
        for root in resource_roots
        for group in ([""], DOWNLOAD_DIRS)
    ]


def _first_existing(
    search_dirs: Sequence[str],
    names: Sequence[str],
    *,
    exists: Callable[[Path], bool] = Path.is_file,
) -> str | None:
    for search_dir in search_dirs:
        if not read_scope.may_follow(search_dir) or not Path(search_dir).is_dir():
            continue
        for name in names:
            potential = Path(search_dir, name)
            if read_scope.may_follow(potential) and exists(potential):
                return str(potential)
    return None


def resolve_annotation_file(
    configured_path: object,
    prefix: str,
    extensions: Sequence[str],
    search_groups: Sequence[Sequence[str]],
    build: str | None,
    *,
    exists: Callable[[Path], bool] = Path.is_file,
) -> str | None:
    """Resolve an annotation file across folder groups and build aliases:
    group by group, the best-ranked name in any folder of a group."""
    if isinstance(configured_path, str) and configured_path:
        expanded = expand_path(configured_path)
        if (
            not is_network_path(expanded)
            and read_scope.may_follow(expanded)
            and exists(Path(expanded))
        ):
            return expanded

    if not build:
        return None

    aliases = [build]
    if is_hg38_build(build):
        aliases.extend([*sorted(HG38_BUILD_ALIASES), "GRCh38"])
    elif is_hg37_build(build):
        aliases.extend([*sorted(HG37_BUILD_ALIASES), "GRCh37"])
    names = [f"{prefix}_{alias}{ext}" for alias in aliases for ext in extensions]
    names.extend(f"{prefix}{ext}" for ext in extensions)

    for group in search_groups:
        for name in names:
            found = _first_existing(group, [name], exists=exists)
            if found:
                return found
    return None


def resolve_annotation_track(
    track: str,
    resource_roots: Sequence[str],
    build: str | None,
    *,
    exists: Callable[[Path], bool] = Path.is_file,
) -> str | None:
    """Resolve a named annotation track via config overrides, resource roots, and build aliases."""
    spec = ANNOTATION_TRACK_SPECS.get(track)
    if spec is None:
        return None
    from wgsextract_cli.core.config import settings

    config_key, prefix, extensions = spec
    groups = annotation_search_groups(resource_roots)
    return resolve_annotation_file(
        settings.get(config_key), prefix, extensions, groups, build, exists=exists
    )


def find_liftover_chain(
    resource_roots: Sequence[str],
    build: str | None,
    *,
    exists: Callable[[Path], bool] = Path.is_file,
) -> str | None:
    """Find the bootstrap's GRCh38->GRCh37 liftOver chain across resource roots
    in runtime order."""
    if not (build and is_hg38_build(build)):
        return None
    dirs = [
        str(Path(root, sub))
        for root in resource_roots
        for sub in ("", *DOWNLOAD_DIRS, "microarray")
    ]
    return _first_existing(dirs, [GRCH38_TO_GRCH37_CHAIN.name], exists=exists)


def annotation_index_paths(table: Path) -> Iterator[Path]:
    """Both index spellings HTSlib may consume beside a compressed track."""
    if table.suffix.lower() in {".gz", ".bgz", ".bgzf"}:
        for suffix in (".tbi", ".csi"):
            yield Path(f"{table}{suffix}")
            yield table.with_suffix(suffix)


def require_annotation_access(table: str) -> str:
    """Refuse undisclosed tracks and indexes before Python or native readers."""
    context = execution_context.current()
    if context.cli_run or context.server_job:
        path = Path(table)
        for candidate in (path, *annotation_index_paths(path)):
            if context.server_job and (
                is_network_path(str(candidate)) or not read_scope.may_follow(candidate)
            ):
                raise UsageError(
                    f"Annotation resource {candidate} is outside the allowed folders."
                )
            with reference_read(candidate):
                pass
    return table


def annotation_path_spellings(table: Path) -> tuple[Path, ...]:
    """The track's original spelling and, if different, the journal's."""
    return (table, absolute_path(table)) if ".." in table.parts else (table,)


def require_annotation_fingerprint_access(table: str) -> None:
    """Check both the track's spelling and the one the step journal opens."""
    for path in annotation_path_spellings(Path(table)):
        require_annotation_access(str(path))
