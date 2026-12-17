"""Discover the library files a checksum check can read, without verifying them."""

from __future__ import annotations

import errno
import os
import re
import sys
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from wgsextract_cli.api._params import Params, with_config_defaults
from wgsextract_cli.core import online_only, read_scope, sample_workspace
from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.config import mygenomes_library, settings
from wgsextract_cli.core.dataless_io import (
    OnlineOnlyError,
    without_dataless_materialization,
)
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.ref_library.annotation_resolver import (
    annotation_index_paths,
    annotation_path_spellings,
    resolve_annotation_track,
)
from wgsextract_cli.core.ref_library.assets import (
    DISCLOSURE_PROBE,
    ReferenceProbe,
    ReferenceProbeLimit,
)
from wgsextract_cli.core.ref_library.download_manifest import (
    genome_source_manifest_key,
    indexed_download_files,
    manifest_path,
)
from wgsextract_cli.core.ref_library.download_resume import partial_paths
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary, library_roots
from wgsextract_cli.core.resource_mirrors import mirror_for, mirror_staging_paths
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.variant_files import is_vcf_path
from wgsextract_cli.core.vcf_repair import probe_vcf_header
from wgsextract_cli.policy import load_default_policy

from .analysis_downloads import input_header_build
from .reference_resources import resource_download_files

if TYPE_CHECKING:
    from wgsextract_cli.api._ref_acmg import RefAcmgDataParams
    from wgsextract_cli.api._ref_genomes import (
        RefGetParams,
        RefStatusParams,
    )
    from wgsextract_cli.api._ref_resources import (
        RefGnomadParams,
        RefSpliceaiParams,
    )
    from wgsextract_cli.api._ref_ybrowse import RefYbrowseParams
    from wgsextract_cli.api._specs.ancestry import AncestryRelateParams
    from wgsextract_cli.api._specs.extract import CallYParams, ExtractRegionParams
    from wgsextract_cli.api._specs.health import (
        HealthAcmgParams,
        HealthPgsParams,
        HealthPgxParams,
        HealthTargetCnvParams,
    )
    from wgsextract_cli.api._specs.library import LibraryExamplesParams
    from wgsextract_cli.api._specs.lineage import YPrivateParams
    from wgsextract_cli.api._specs.lookup import LookupGeneParams
    from wgsextract_cli.api._specs.ref import (
        RefGeneMapParams,
        RefGnomadSvParams,
        RefSomalierParams,
    )
    from wgsextract_cli.api._specs.vep import VepDownloadParams, VepVerifyParams
    from wgsextract_cli.api._specs.workflow import WorkflowRunParams
    from wgsextract_cli.api.vcf_specs.annotations import (
        AnnotateChainParams,
        AnnotateGnomadSvParams,
    )
    from wgsextract_cli.api.vcf_specs.calling import (
        VcfClair3Params,
        VcfDeepvariantParams,
    )
    from wgsextract_cli.api.vcf_specs.files import AnnotateCustomParams
    from wgsextract_cli.api.vcf_specs.shared import _VcfFileParams


def _mygenomes_library_for(library: Path | None) -> Path:
    return Path(absolute_path(str(library or mygenomes_library())))


_MANAGED_TRACK_COMMANDS = frozenset(
    {
        "ref gtex",
        "ref regulatory",
        "annotate gtex",
        "annotate regulatory",
    }
)
_STAGED_ANNOTATION_INSTALLER_COMMANDS = frozenset(
    {
        "ref alphamissense",
        "ref clinvar",
        "ref revel",
    }
)
_CATALOG_INSTALLER_COMMANDS = _STAGED_ANNOTATION_INSTALLER_COMMANDS | frozenset(
    {
        "ref bootstrap",
        "ref cadd",
        "ref dbsnp",
        "ref gerp",
        "ref pharmgkb",
        "ref phylop",
        "ref spliceai",
    }
)

INDEXED_ANNOTATIONS: tuple[tuple[str, str, str], ...] = (
    ("annotate clinvar", "clinvar", "clinvar_file"),
    ("annotate revel", "revel", "revel_file"),
    ("annotate alphamissense", "alphamissense", "am_file"),
    ("annotate spliceai", "spliceai", "spliceai_file"),
    ("annotate phylop", "phylop", "phylop_file"),
    ("annotate gerp", "gerp", "gerp_file"),
    ("annotate cadd", "cadd", "cadd_file"),
    ("annotate gnomad", "gnomad", "gnomad_file"),
    ("annotate pharmgkb", "pharmgkb", "pharmgkb_file"),
)

_INDEXED_ANNOTATION_COMMANDS = frozenset(cmd for cmd, _, _ in INDEXED_ANNOTATIONS)

_GENE_LOOKUP_COMMANDS = frozenset(
    {
        "reads convert",
        "reads extract",
        "reads sort",
        "reads subset",
    }
)

_ANNOTATION_PROBE = ReferenceProbe()

CHECKSUM_OPERATIONS = frozenset(
    cmd.replace(" ", "/")
    for cmd in (
        *_MANAGED_TRACK_COMMANDS,
        *_CATALOG_INSTALLER_COMMANDS,
        *_GENE_LOOKUP_COMMANDS,
        *_INDEXED_ANNOTATION_COMMANDS,
        "ref acmg-data",
        "ref gnomad",
        "ref gene-map",
        "ref get",
        "ref gnomad-sv",
        "ref somalier",
        "ref status",
        "library examples",
        "ref ybrowse",
        "workflow run",
        "ancestry relate",
        "call y",
        "extract region",
        "health acmg",
        "health pgs",
        "health pgx",
        "health target-cnv",
        "lookup gene",
        "methylation regions",
        "lineage y-private",
        "annotate chain",
        "annotate custom",
        "annotate gnomad-sv",
        "call small",
        "vep download",
        "vep verify",
    )
)


def _candidate(path: Path) -> bool:
    try:
        return (
            not is_network_path(str(path))
            and read_scope.may_follow(path)
            and path.is_file()
        )
    except OSError:
        return False


def _annotation_library(
    ref: Path | None, sample: Path | None, *, probe: ReferenceProbe = _ANNOTATION_PROBE
) -> ReferenceLibrary:
    """The worker's build and resource roots, inferred without records or tools."""
    header = ""
    with without_dataless_materialization(), sample_workspace.recording_paused():
        if (
            sample
            and is_vcf_path(sample, bcf=False)
            and _candidate(sample)
            and online_only.may_read(sample)
        ):
            with online_only.reference_read(sample):
                header = probe_vcf_header(sample).text or ""
        return ReferenceLibrary(
            ref,
            input_path=sample,
            header=header,
            verify_download=False,
            probe=probe,
        )


def _annotation_builds(build: str | None, unknown: bool) -> tuple[str | None, ...]:
    # The worker may refine a build from local VCF records or newly called VCFs.
    return tuple(dict.fromkeys((build, "hg38", "hg19", "t2t"))) if unknown else (build,)


def _custom_annotation_paths(
    params: AnnotateCustomParams, report_unconfirmed: Callable[[Path], None]
) -> Iterator[tuple[str, Path]]:
    if params.ann_vcf is not None:
        yield from _annotation_paths("ann_vcf", params.ann_vcf)
        return
    sample = params.vcf_input or params.input
    try:
        try:
            lib = _annotation_library(params.ref, sample)
        except ReferenceProbeLimit:
            lib = _annotation_library(params.ref, sample, probe=DISCLOSURE_PROBE)
    except ReferenceProbeLimit as limit:
        report_unconfirmed(limit.path)
        return
    except OSError as error:
        if error.filename is not None:
            report_unconfirmed(Path(error.filename))
        return
    except OnlineOnlyError:
        return
    for build in _annotation_builds(lib.build, bool(lib.build_needs_records)):
        if build is not None:
            lib.set_assembly(build)
        try:
            with (
                without_dataless_materialization(),
                sample_workspace.recording_paused(),
            ):
                try:
                    selected = lib.resolve_ref_vcf_tab()
                except ReferenceProbeLimit:
                    selected = lib.resolve_ref_vcf_tab(probe=DISCLOSURE_PROBE)
        except ReferenceProbeLimit as limit:
            report_unconfirmed(limit.path)
        except OSError as error:
            if error.filename is not None:
                report_unconfirmed(Path(error.filename))
        except OnlineOnlyError:
            continue
        else:
            if selected is not None:
                yield from _annotation_paths("ann_vcf", Path(selected))


def _inferred_annotation_tracks(
    ref: Path | None, sample: Path | None, tracks: Sequence[str]
) -> Iterator[Path]:
    try:
        lib = _annotation_library(ref, sample)
    except (OnlineOnlyError, ReferenceProbeLimit, OSError):
        roots = library_roots(ref)
        folders = [p for p in (roots.beside_fasta, roots.root) if p]
        builds = _annotation_builds(None, True)
    else:
        folders = lib.resource_roots
        builds = _annotation_builds(
            lib.build, sample is None or bool(lib.build_needs_records)
        )
    # A library with no configured root doesn't infer tracks in the worker.
    if folders:
        for track in tracks:
            for build in builds:
                if selected := resolve_annotation_track(
                    track, folders, build, exists=_candidate
                ):
                    yield Path(selected)


def _analyze_annotation_paths(
    params: WorkflowRunParams,
) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core.vcf_input import (
        detect_vcf_type,
        vcf_workflow_annotations,
    )

    samples: list[tuple[Path | None, str]]
    if params.vcf_inputs:
        samples = [
            (sample, detect_vcf_type(str(sample))) for sample in params.vcf_inputs
        ]
    elif params.input and params.skip_calling:
        return
    elif (
        params.input
        or settings.get("vcf_input_paths")
        or settings.get("batch_file_path")
    ):
        # Called VCFs and server-configured defaults have no request VCF header.
        samples = [(None, "snp-indel")]
    else:
        return
    for sample, kind in samples:
        yield from _chain_annotation_paths(
            params.ref, sample, vcf_workflow_annotations(kind)
        )


def _annotation_paths(field: str, table: Path) -> Iterator[tuple[str, Path]]:
    yield field, table
    yield from ((field, index) for index in annotation_index_paths(table))


def _journal_annotation_paths(table: Path) -> Iterator[tuple[str, Path]]:
    yield from _indexed_verification_paths("ref", table)
    for alternate in annotation_path_spellings(table)[1:]:
        yield from _annotation_paths("ref", alternate)


def _indexed_annotation_fields(annotations: Iterable[str]) -> dict[str, str]:
    names = set(annotations)
    tracks = {track: field for _, track, field in INDEXED_ANNOTATIONS if track in names}
    if "cadd" in tracks:
        tracks["cadd_indel"] = "cadd_indel_file"
    return tracks


def _chain_annotation_paths(
    ref: Path | None, sample: Path | None, annotations: Iterable[str]
) -> Iterator[tuple[str, Path]]:
    tracks = tuple(_indexed_annotation_fields(annotations))
    if tracks:
        for table in _inferred_annotation_tracks(ref, sample, tracks):
            yield from _journal_annotation_paths(table)


def _indexed_annotation_paths(params: _VcfFileParams) -> Iterator[tuple[str, Path]]:
    sample = params.vcf_input or params.input
    ref = getattr(params, "ref", None)
    if params.COMMAND == "annotate chain":
        chain_params = cast("AnnotateChainParams", params)
        # Even a dry run fingerprints its declared tracks in the step journal.
        if sample:
            yield from _chain_annotation_paths(
                ref,
                sample,
                (
                    value.strip().lower()
                    for value in chain_params.annotations.split(",")
                ),
            )
        return
    tracks = _indexed_annotation_fields(
        track for cmd, track, _ in INDEXED_ANNOTATIONS if params.COMMAND == cmd
    )
    inferred = []
    for track, field in tracks.items():
        if isinstance(explicit := getattr(params, field), Path):
            yield from _indexed_verification_paths(field, explicit)
        else:
            inferred.append(track)
    if inferred and sample:
        for path in _inferred_annotation_tracks(ref, sample, inferred):
            yield from _indexed_verification_paths("ref", path)


def _indexed_verification_paths(field: str, dest: Path) -> Iterator[tuple[str, Path]]:
    verified = tuple(indexed_download_files(dest, is_file=_candidate))
    for path in dict.fromkeys((*verified, *annotation_index_paths(dest))):
        yield field, path
    for path in verified:
        yield field, manifest_path(path)


def _clair3_paths(params: VcfClair3Params) -> Iterator[Path]:
    from wgsextract_cli.commands.vcf.clair3_models import (
        MODEL_FILES,
        bundled_models_dir,
        choose_model,
        model_chemistry,
        resolve_model,
    )
    from wgsextract_cli.commands.vcf.clair3_runtime import MPS_CLAIR3
    from wgsextract_cli.core.alignment.cram_header import read_cram_header
    from wgsextract_cli.core.artifact_facts import read_header
    from wgsextract_cli.core.dependencies import get_tool_path

    sample = params.input
    header = ""
    offline_header = _candidate(sample) and not online_only.may_read(sample)
    if not params.model and not offline_header and _candidate(sample):
        header = (
            read_cram_header(sample)
            if sample.suffix.casefold() == ".cram"
            else read_header(sample, "bam")
        ) or ""
    launcher = (
        get_tool_path(MPS_CLAIR3) if params.gpu and sys.platform == "darwin" else None
    )
    if offline_header and not (params.model or settings.get("clair3_model")):
        # The header can select a bundled model or an installed folder with
        # the same name in the working directory. Disclose candidates unread.
        bundled = bundled_models_dir(launcher)
        names = {
            path.name
            for folder in (Path.cwd(), bundled)
            if folder is not None
            for path in _directory_entries(folder)
            if model_chemistry(path.name)
        }
        for name in sorted(names):
            try:
                model = resolve_model(name, bundled)
            except WGSExtractError:
                continue
            yield from (model / weight for weight in MODEL_FILES)
        return
    try:
        model = choose_model(params.model, header, launcher)
    except WGSExtractError:
        return  # Missing or unresolvable models are diagnosed by caller readiness.
    yield from (model / name for name in MODEL_FILES)


def _metadata_directory(path: Path) -> bool:
    return read_scope.may_follow(path) and online_only.may_read(path)


def _directory_entries(path: Path) -> Iterator[Path]:
    if _metadata_directory(path):
        with without_dataless_materialization():
            try:
                yield from path.iterdir()
            except OSError:
                return  # Missing or unlistable folders supply no candidates.


def _download_paths(path: Path, url: str | None = None) -> Iterator[Path]:
    yield path
    yield manifest_path(path)
    yield from _download_staging_paths(path, url)


def _download_staging_paths(path: Path, url: str | None) -> Iterator[Path]:
    partials = partial_paths(path)
    yield from partials
    if url and not partials[0].exists() and (entry := mirror_for(url)):
        work = Path(f"{path}.mirror")
        yield from (
            staged for staged in mirror_staging_paths(entry, work) if staged != work
        )


def _genome_checksum_paths(params: RefGetParams) -> Iterator[Path]:
    from wgsextract_cli.core.ref_library.assets import (
        genome_restart_target,
        reference_genomes_dir,
    )
    from wgsextract_cli.core.ref_library.catalog import library_mirrors

    if not params.genome:
        return
    try:
        mirrors = library_mirrors(params.genome)
    except WGSExtractError:
        return  # An invalid catalog selection has no paths to disclose.
    library = params.library()
    folder = Path(reference_genomes_dir(library))
    for index, mirror in enumerate(mirrors):
        fasta = folder / mirror["final"]
        url = mirror["url"]
        # Only the first mirror uses the live destination; fallbacks resume
        # under URL-specific restart folders to avoid mixing different bytes.
        target = genome_restart_target(fasta, url) if index else fasta
        yield from _download_paths(target, url)
        if not mirror.get("sha256"):
            yield manifest_path(genome_source_manifest_key(library, fasta.name, url))


def _gene_map_checksum_paths(params: RefGeneMapParams) -> Iterator[Path]:
    from wgsextract_cli.core.gene_map import GENE_MAP_URLS, gene_map_source
    from wgsextract_cli.core.ref_library.layout import downloads_dir

    folder = downloads_dir(params.library())
    for build, url in GENE_MAP_URLS.items():
        source = gene_map_source(folder, build)
        yield manifest_path(source)
        yield from _download_staging_paths(source, url)


def _gene_lookup_paths(params: Params) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core.gene_map import GENE_MAP_URLS, gene_map_path
    from wgsextract_cli.core.paths import expand_path
    from wgsextract_cli.core.ref_library.assets import (
        library_of_genomes_dir,
        resolve_reference_library,
    )

    gene = getattr(params, "gene", None)
    region = getattr(params, "literal_region", None) or getattr(params, "region", None)
    if not gene or region:
        return
    sample = getattr(params, "input", None)
    detected = (
        canonical_build(input_header_build(sample))
        if isinstance(sample, Path)
        else None
    )
    if detected is not None and detected not in GENE_MAP_URLS:
        return
    builds = (detected,) if detected in GENE_MAP_URLS else tuple(GENE_MAP_URLS)

    configured = settings.get("reference_library")
    configured_root = (
        expand_path(configured) if isinstance(configured, str) and configured else None
    )
    ref = getattr(params, "ref", None)
    ref_is_file = isinstance(ref, Path) and _candidate(ref)
    roots: list[str] = []
    if (
        isinstance(ref, Path)
        and not is_network_path(str(ref))
        and read_scope.may_follow(ref)
    ):
        if ref_is_file:
            for folder in (ref.parent, ref.parent.parent):
                if not is_network_path(str(folder)) and read_scope.may_follow(folder):
                    roots.append(str(folder))
        else:
            roots.append(str(ref))
            if owner := library_of_genomes_dir(ref):
                if not is_network_path(owner) and read_scope.may_follow(Path(owner)):
                    roots.append(owner)
            elif not is_network_path(str(ref.parent)) and read_scope.may_follow(
                ref.parent
            ):
                roots.append(str(ref.parent))
    if configured_root:
        if not is_network_path(configured_root) and read_scope.may_follow(
            Path(configured_root)
        ):
            roots.append(configured_root)
    else:
        default_root = resolve_reference_library()
        if (
            default_root
            and not is_network_path(default_root)
            and read_scope.may_follow(Path(default_root))
        ):
            roots.append(default_root)

    for build in builds:
        for root in dict.fromkeys(roots):
            path = gene_map_path(root, build)
            if path is not None and _candidate(path):
                yield "ref", path
                yield "ref", manifest_path(path)
                if ref_is_file:
                    break


def _info_gene_transcript_paths(
    params: LookupGeneParams,
) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core.gene_models import transcripts_path
    from wgsextract_cli.core.gene_summary import TRANSCRIPT_BUILDS
    from wgsextract_cli.core.ref_library.assets import is_fasta_path

    ref_arg = str(params.ref) if params.ref else None
    reflib = library_roots(
        ref_arg if ref_arg and not is_fasta_path(ref_arg) else None
    ).root
    if not reflib:
        return
    inputs = tuple(
        path for path in (params.input, params.vcf_input) if path is not None
    )
    if params.build:
        builds: tuple[str, ...] = (
            (params.build,) if params.build in TRANSCRIPT_BUILDS else ()
        )
    else:
        detected = {
            build
            for path in inputs
            if (build := canonical_build(input_header_build(path))) is not None
        }
        if len(detected) == 1:
            build = next(iter(detected))
            builds = (build,) if build in TRANSCRIPT_BUILDS else ()
        elif len(detected) > 1:
            builds = ()
        elif inputs:
            builds = TRANSCRIPT_BUILDS
        else:
            builds = ("hg38",)
    for build in builds:
        if path := transcripts_path(reflib, build):
            yield from _indexed_verification_paths("ref", path)


def _recorded_verification_paths(path: Path) -> Iterator[Path]:
    receipt = manifest_path(path)
    yield receipt
    if _candidate(receipt):
        yield path


# Distinct aliases can multiply the scan even without a directory cycle.
BOOTSTRAP_FALLBACK_ENTRY_LIMIT = load_default_policy().limits.library.max_entries
_BOOTSTRAP_FALLBACK_ENTRY_LIMIT = BOOTSTRAP_FALLBACK_ENTRY_LIMIT


def _unconfirmed_directory(path: Path, fallback: Path) -> Path:
    try:
        return path if path.is_dir() else fallback
    except OSError:
        return fallback


def _bootstrap_manifest_asset_candidates(
    root: Path, report_unconfirmed: Callable[[Path], None]
) -> Iterator[Path]:
    if not read_scope.may_follow(root):
        return
    if not online_only.may_read(root):
        report_unconfirmed(root)
        return
    with without_dataless_materialization():
        try:
            resolved_root = root.resolve()
        except (OSError, RuntimeError):
            report_unconfirmed(root)
            return
        pending: list[tuple[Path, frozenset[Path]]] = [(root, frozenset())]
        remaining = BOOTSTRAP_FALLBACK_ENTRY_LIMIT
        candidates: list[Path] = []
        unconfirmed: set[Path] = set()
        while pending:
            if not remaining:
                report_unconfirmed(root)
                return
            base, ancestors = pending.pop()
            if not read_scope.may_follow(base):
                continue
            if not online_only.may_read(base):
                unconfirmed.add(_unconfirmed_directory(base, root))
                continue
            try:
                resolved = base.resolve()
                if resolved in ancestors:
                    continue
                # Approval uses the recorded spelling, so only prune cycles
                # on this branch, not other aliases of the same directory.
                trail = ancestors | {resolved}
                with os.scandir(base) as entries:
                    for entry in entries:
                        if not remaining:
                            report_unconfirmed(root)
                            return
                        remaining -= 1
                        path = base / entry.name
                        if not read_scope.may_follow(path):
                            continue
                        try:
                            is_directory = entry.is_dir()
                        except OSError as error:
                            if error.errno != errno.ELOOP:
                                unconfirmed.add(_unconfirmed_directory(base, root))
                            continue
                        if is_directory:
                            pending.append((path, trail))
                        else:
                            candidates.append(path)
                            # Verification accepts either spelling of the root.
                            if resolved_root != root:
                                alternate = resolved_root / path.relative_to(root)
                                if read_scope.may_follow(alternate):
                                    candidates.append(alternate)
            except (OSError, RuntimeError):
                unconfirmed.add(_unconfirmed_directory(base, root))
                continue  # A directory may become unavailable or unresolvable.
        if unconfirmed:
            for folder in sorted(unconfirmed):
                report_unconfirmed(folder)
            return
        yield from candidates


def _bootstrap_verification_paths(
    root: Path, report_unconfirmed: Callable[[Path], None]
) -> Iterator[Path]:
    from wgsextract_cli.commands.ref.managed_resources import (
        bootstrap_manifest_path,
        bootstrap_manifest_records,
        bootstrap_raw_verification_chains,
    )
    from wgsextract_cli.core.ref_library.bootstrap_scope import (
        BOOTSTRAP_SUPPORT_SENTINELS,
        PLOIDY_FILENAMES,
    )

    for name in BOOTSTRAP_SUPPORT_SENTINELS:
        path = root / name
        if not _candidate(path) and name.endswith(".chain.gz"):
            legacy_path = root / name[:-3]
            if _candidate(legacy_path):
                path = legacy_path
        yield from _recorded_verification_paths(path)
    for name in PLOIDY_FILENAMES:
        path = root / name
        yield path
        yield manifest_path(path)
    for chain, _ in bootstrap_raw_verification_chains():
        path = root / chain.name
        if not _candidate(path) and chain.legacy_name:
            legacy_path = root / chain.legacy_name
            if _candidate(legacy_path):
                path = legacy_path
        if _candidate(path):
            yield path
            yield manifest_path(path)
    try:
        manifest = bootstrap_manifest_path(root)
        if manifest is None:
            return
        yield manifest
        for path, record in bootstrap_manifest_records(root, manifest):
            if isinstance(record.get("fingerprint"), str):
                yield path
    except OnlineOnlyError:
        # An unreadable manifest can list files from anywhere under the
        # library. Disclose individual candidates using metadata only.
        yield from _bootstrap_manifest_asset_candidates(root, report_unconfirmed)
    except (WGSExtractError, OSError, ValueError):
        return  # Verification reports malformed or out-of-scope records.


def _ybrowse_snapshot_resource_paths(root: Path) -> Iterator[Path]:
    from wgsextract_cli.core import ybrowse

    for entry in _directory_entries(root):
        if (
            re.fullmatch(r"[a-f0-9]{64}", entry.name)
            and read_scope.may_follow(entry)
            and entry.is_dir()
        ):
            yield from (path for path in ybrowse.resource_paths(entry) if path != entry)


def _ybrowse_verification_paths(root: Path) -> Iterator[Path]:
    from wgsextract_cli.core import ybrowse

    pointer = root / "current.json"
    if not _candidate(pointer):
        return
    yield pointer
    try:
        version = ybrowse.current_version(root, guard_reads=True)
    except OnlineOnlyError:
        # The pointer is unknown. Disclose candidate snapshots without opening it.
        yield from _ybrowse_snapshot_resource_paths(root)
        return
    if version:
        directory = root / version
        yield from (
            path for path in ybrowse.resource_paths(directory) if path != directory
        )


def _y_input_build(path: Path) -> str | None:
    """Return hg19, hg38 or t2t from a local input's Y contig length, or None."""
    from wgsextract_cli.commands._extract_poz import y_build
    from wgsextract_cli.core.alignment.cram_header import read_cram_header
    from wgsextract_cli.core.artifact_facts import header_lengths, read_header
    from wgsextract_cli.core.y_contigs import primary_y

    if not (_candidate(path) and online_only.may_read(path)):
        return None
    suffix = path.suffix.casefold()
    if suffix in {".bam", ".cram", ".bcf"}:
        kind = suffix[1:]
    elif is_vcf_path(path) or path.name.casefold().endswith(
        (".gvcf", ".gvcf.gz", ".gvcf.bgz")
    ):
        kind = "vcf"
    else:
        return None
    try:
        with without_dataless_materialization(), sample_workspace.recording_paused():
            if kind == "cram":
                header = read_cram_header(path)
            elif kind == "vcf":
                probe = probe_vcf_header(path)
                header = probe.text if probe else read_header(path, kind)
            else:
                header = read_header(path, kind, bam_sequences=kind == "bam")
    except (OSError, OnlineOnlyError):
        return None
    if not header:
        return None
    lengths = header_lengths(header)
    chr_y = primary_y(list(lengths))
    if chr_y is None:
        return None
    return y_build(lengths, chr_y)


def _ybrowse_install_paths(params: RefYbrowseParams) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core import ybrowse_grch37
    from wgsextract_cli.core.paths import append_suffix
    from wgsextract_cli.core.ref_library.assets import (
        reference_fasta_candidates,
        reference_genomes_dir,
    )

    if params.delete:
        return
    library = params.library()
    if params.snapshot is not None:
        yield "snapshot", params.snapshot
    hg38 = library / "ybrowse" / "hg38"
    if not params.grch37:
        yield from (("ref", path) for path in _ybrowse_snapshot_resource_paths(hg38))
        return
    if params.snapshot is None:
        yield from (("ref", path) for path in _ybrowse_verification_paths(hg38))
    else:
        yield from (("ref", path) for path in _ybrowse_snapshot_resource_paths(hg38))
    yield from (
        ("ref", path)
        for path in _ybrowse_snapshot_resource_paths(library / "ybrowse" / "hg19")
    )
    yield "chain", params.chain or ybrowse_grch37.library_chain(library)
    ref_file = params.ref if params.ref is not None and _candidate(params.ref) else None
    if ref_file is not None:
        yield from (("ref", path) for path in ybrowse_grch37.fasta_paths(ref_file))
        if ybrowse_grch37.is_grch37(ref_file):
            return
    for directory in dict.fromkeys((library, Path(reference_genomes_dir(library)))):
        if not _metadata_directory(directory):
            continue
        with without_dataless_materialization():
            try:
                candidates = reference_fasta_candidates(directory)
            except OSError:
                continue
        for candidate_str in candidates:
            candidate = Path(candidate_str)
            fai = append_suffix(candidate, ".fai")
            yield "ref", fai
            if ybrowse_grch37.is_grch37(candidate) or not online_only.may_read(fai):
                yield from (
                    ("ref", path) for path in ybrowse_grch37.fasta_paths(candidate)
                )


def _y_private_ybrowse_paths(params: YPrivateParams) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core.ref_library.assets import resolve_reference_library

    if params.build == "t2t":
        return
    build = _y_input_build(params.input)
    if build is not None and build != "hg38":
        return
    roots = library_roots(params.ref)
    folders = [roots.beside_fasta, roots.root, resolve_reference_library()]
    found = next(
        (
            folder
            for folder in folders
            if folder and _candidate(Path(folder, "ybrowse", "hg38", "current.json"))
        ),
        None,
    )
    library = Path(resolve_reference_library(found or roots.root))
    yield from (
        ("ref", path)
        for path in _ybrowse_verification_paths(library / "ybrowse" / "hg38")
    )


def _call_ybrowse_paths(
    params: CallYParams | ExtractRegionParams,
) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core.ref_library.assets import resolve_reference_library

    if not params.ybrowse:
        return
    library = Path(resolve_reference_library())
    build = _y_input_build(params.input)
    if build == "hg38":
        yield from (
            ("ref", path)
            for path in _ybrowse_verification_paths(library / "ybrowse" / "hg38")
        )
    elif build == "hg19":
        if _candidate(library / "ybrowse" / "hg19" / "current.json"):
            yield "ref", library / "ybrowse" / "hg38" / "current.json"
            yield from (
                ("ref", path)
                for path in _ybrowse_verification_paths(library / "ybrowse" / "hg19")
            )
    elif build is None:
        for assembly in ("hg38", "hg19"):
            yield from (
                ("ref", path)
                for path in _ybrowse_verification_paths(library / "ybrowse" / assembly)
            )


def _status_checksum_paths(
    params: RefStatusParams, report_unconfirmed: Callable[[Path], None]
) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.commands.ref.managed_resources import (
        BUILDS,
        annotation_verification_files,
    )
    from wgsextract_cli.core import ancestry_reference, dbsnp
    from wgsextract_cli.core.aadr_resources import (
        aadr_2m_path,
        aadr_ho_1240k_path,
        aadr_legacy_2m_path,
    )
    from wgsextract_cli.core.gene_map import gene_map_path
    from wgsextract_cli.core.microarray.targets import genome_wide_target_path
    from wgsextract_cli.core.ref_library.assets import resolve_status_library

    kind, build, release = (
        params.verify_resource,
        params.resource_build,
        params.resource_release,
    )
    if (not kind and params.inventory_only) or (
        kind and release is not None and kind != "gnomad"
    ):
        return
    library = resolve_status_library(params.ref)
    if not kind:
        from wgsextract_cli.core import acmg_data
        from wgsextract_cli.core.acmg_manifest import MANIFEST as ACMG_MANIFEST

        for assembly in BUILDS:
            if database := dbsnp.find_dbsnp_sqlite(library, assembly):
                yield "ref", database
            yield "ref", Path(library, "ybrowse", assembly, "current.json")
        configured_sa = settings.get("acmg_sa_dir")
        sa_dir = acmg_data.acmg_sa_dir(
            library,
            configured_sa if isinstance(configured_sa, str) and configured_sa else None,
        )
        if sa_dir is not None:
            yield "ref", sa_dir / ACMG_MANIFEST
    elif kind == "gene-map":
        if path := gene_map_path(library, build):
            yield "ref", path
            yield "ref", manifest_path(path)
    elif kind == "dbsnp":
        if database := dbsnp.find_dbsnp_sqlite(library, build):
            yield "ref", database
        if path := dbsnp.find_dbsnp_vcf(library, build):
            yield from _indexed_verification_paths("ref", path)
    elif kind == "microarray-targets":
        yield from _indexed_verification_paths(
            "ref", Path(genome_wide_target_path(library, build))
        )
    elif kind == "bootstrap":
        yield from (
            ("ref", path)
            for path in _bootstrap_verification_paths(Path(library), report_unconfirmed)
        )
    elif kind == "ybrowse":
        if build == "hg19":  # Provenance reads only the source snapshot pointer.
            yield "ref", Path(library, "ybrowse", "hg38", "current.json")
        paths = _ybrowse_verification_paths(Path(library, "ybrowse", build))
        yield from (("ref", path) for path in paths)
    elif kind == "aadr":
        yield "ref", aadr_ho_1240k_path(library)
        two_m = aadr_2m_path(library)
        if two_m.is_file() or not aadr_legacy_2m_path(library).is_file():
            yield "ref", two_m
        else:
            yield "ref", aadr_legacy_2m_path(library)
    elif kind == "ancestry":
        yield "ref", ancestry_reference.path(library)
        yield "ref", ancestry_reference.regions_path(library)
        yield "ref", ancestry_reference.painting_path(library)
    else:
        try:
            for track, _ in annotation_verification_files(
                library, kind, build, release=release
            ):
                if track.name.endswith(".bw"):
                    yield "ref", track
                    yield "ref", manifest_path(track)
                else:
                    yield from _indexed_verification_paths("ref", track)
        except WGSExtractError:
            return  # Verification reports invalid selections and missing tracks.


def _acmg_paths(params: RefAcmgDataParams) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core import _acmg_data_plan as plan
    from wgsextract_cli.core.acmg_manifest import MANIFEST as ACMG_MANIFEST
    from wgsextract_cli.core.acmg_regions import REGION_FLAGS, region_name

    library, databases = params.library(), params.databases()
    yield "sa_dir", databases / ACMG_MANIFEST
    for flag in REGION_FLAGS:
        yield "sa_dir", databases / region_name(flag)
    if params.dry_run:
        return
    root = plan.folder(library)
    gff3 = root / plan.GFF3_NAME.format(release=params.ensembl_release)
    yield from (("ref", path) for path in _download_paths(gff3))
    sources = root / "sources"
    targets = {
        sources / Path(plan.source_url(key)).name
        for key in (
            "clinvar_protein",
            "gnomad_genes",
            "repeatmasker",
            "revel",
            *REGION_FLAGS,
        )
    }
    targets.add(sources / "clingen_gene_validity.csv")
    # The publisher's metadata supplies the dated ClinVar filename. Resolve
    # existing candidates from names, not by contacting the publisher in review.
    for member in _directory_entries(sources):
        name = member.name.split(".vcf.gz", 1)[0]
        if name.startswith("clinvar") and ".vcf.gz" in member.name:
            targets.add(sources / f"{name}.vcf.gz")
    for target in sorted(targets):
        yield from (("ref", path) for path in _download_paths(target))
    for chrom in plan.parse_chromosomes(params.chromosomes):
        target = databases / ".building" / Path(plan.source_url("phylop", chrom)).name
        yield from (("sa_dir", path) for path in _download_paths(target))
    spliceai = params.spliceai_file or plan.library_spliceai_path(library)
    field = "spliceai_file" if params.spliceai_file else "ref"
    for target in (spliceai, Path(f"{spliceai}.tbi"), Path(f"{spliceai}.csi")):
        yield from ((field, path) for path in _download_paths(target))


def _health_acmg_paths(params: HealthAcmgParams) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core import acmg_data
    from wgsextract_cli.core.acmg_data import DB_SUFFIXES as _DB_SUFFIXES
    from wgsextract_cli.core.acmg_manifest import MANIFEST as ACMG_MANIFEST
    from wgsextract_cli.core.acmg_regions import REGION_FLAGS, region_name
    from wgsextract_cli.core.paths import expand_path

    filled = with_config_defaults(params)
    root = library_roots(filled.ref).root
    sa_dir = acmg_data.acmg_sa_dir(root, filled.sa_dir)
    manifest_unreadable = False
    manifest: dict[str, object] = {}
    if sa_dir is not None:
        yield "sa_dir", sa_dir / ACMG_MANIFEST
        for entry in sorted(_directory_entries(sa_dir)):
            if entry.suffix in _DB_SUFFIXES and _candidate(entry):
                yield "sa_dir", entry
                if entry.suffix == ".osa":
                    yield "sa_dir", Path(f"{entry}.idx")
        for flag in REGION_FLAGS:
            yield "sa_dir", sa_dir / region_name(flag)
        try:
            manifest = acmg_data.load_manifest(sa_dir)
        except OnlineOnlyError:
            manifest_unreadable = True
        except WGSExtractError:
            manifest = {}
    if filled.gff3 is not None:
        yield "gff3", Path(expand_path(filled.gff3))
    elif sa_dir is not None:
        gff3_entry = manifest.get("gff3")
        recorded = gff3_entry.get("file") if isinstance(gff3_entry, dict) else None
        if isinstance(recorded, str) and recorded:
            yield "gff3", Path(recorded)
        elif manifest_unreadable:
            gff3_dirs = [sa_dir.parent]
            if root:
                acmg_folder = acmg_data.folder(root)
                if acmg_folder != sa_dir.parent:
                    gff3_dirs.append(acmg_folder)
            for folder in gff3_dirs:
                for entry in sorted(_directory_entries(folder)):
                    if entry.name.endswith((".gff3", ".gff3.gz")) and _candidate(entry):
                        yield "gff3", entry
    if filled.site_data == "per-run":
        chosen = manifest.get("spliceai_file")
        if isinstance(chosen, str) and chosen:
            yield from _indexed_verification_paths("site_data", Path(chosen))
        elif root:
            yield from _indexed_verification_paths(
                "site_data", acmg_data.library_spliceai_path(root)
            )


def _somalier_ancestry_paths(base: Path) -> Iterator[Path]:
    from wgsextract_cli.core import somalier_resources

    yield base / somalier_resources.LABELS.name
    sketches = base / somalier_resources.SKETCH_DIR
    yield sketches / somalier_resources.SKETCH_MARKER
    for entry in sorted(_directory_entries(sketches)):
        if entry.name.endswith(".somalier") and _candidate(entry):
            yield entry


def _somalier_input_sites_key(path: Path) -> tuple[str, bool] | None:
    from wgsextract_cli.core.alignment.cram_header import read_cram_header
    from wgsextract_cli.core.artifact_facts import read_header
    from wgsextract_cli.core.builds import build_from_chr1_length
    from wgsextract_cli.core.raw.reader import is_dfasta_path
    from wgsextract_cli.core.ref_library.resolver import header_contig_lengths

    if not (_candidate(path) and online_only.may_read(path)) or is_dfasta_path(path):
        return None
    suffix = path.suffix.casefold()
    if suffix in {".bam", ".cram", ".bcf"}:
        kind = suffix[1:]
    elif is_vcf_path(path):
        kind = "vcf"
    else:
        return None
    try:
        with without_dataless_materialization(), sample_workspace.recording_paused():
            if kind == "cram":
                header = read_cram_header(path)
            elif kind == "vcf":
                probe = probe_vcf_header(path)
                header = probe.text if probe else read_header(path, kind)
            else:
                header = read_header(path, kind, bam_sequences=kind == "bam")
    except (OSError, OnlineOnlyError):
        return None
    if not header:
        return None
    lengths = header_contig_lengths(header)
    build = canonical_build(build_from_chr1_length(lengths))
    return (build, "chr1" in lengths) if build else None


def _ancestry_relate_paths(params: AncestryRelateParams) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core import somalier_resources
    from wgsextract_cli.core.paths import expand_path
    from wgsextract_cli.core.ref_library.assets import resolve_reference_library

    filled = with_config_defaults(params)
    root = library_roots(expand_path(filled.ref) if filled.ref else None)
    reflib = resolve_reference_library(root.resource_root(somalier_resources.FOLDER))
    base = somalier_resources.folder(reflib)
    if filled.sites is None:
        needed: dict[str, Path] = {
            somalier_resources.SITES["hg38", True].name: (
                base / somalier_resources.SITES["hg38", True].name
            )
        }
        all_sites = False
        for item in filled.inputs:
            if item.suffix.casefold() == ".somalier":
                continue
            key = _somalier_input_sites_key(item)
            if key is None:
                all_sites = True
                break
            if resource := somalier_resources.SITES.get(key):
                needed[resource.name] = base / resource.name
        if all_sites:
            for resource in somalier_resources.SITES.values():
                needed[resource.name] = base / resource.name
        for name in sorted(needed):
            yield "ref", needed[name]
    else:
        yield "sites", Path(expand_path(filled.sites))
    ancestry = filled.ancestry
    if ancestry is None:
        ancestry = (
            filled.sites is None
            and read_scope.may_follow(base)
            and somalier_resources.installed(reflib)
        )
    if ancestry and filled.sites is None:
        yield from (("ref", path) for path in _somalier_ancestry_paths(base))


def _ref_somalier_paths(params: RefSomalierParams) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core import somalier_resources

    if params.delete:
        return
    base = somalier_resources.folder(str(params.library()))
    for resource in (*somalier_resources.SITES.values(), somalier_resources.LABELS):
        yield from (
            ("ref", path)
            for path in _download_paths(base / resource.name, resource.url)
        )
    yield from (("ref", path) for path in _somalier_ancestry_paths(base))
    yield from (
        ("ref", path)
        for path in _download_paths(
            base / somalier_resources.SKETCHES.name, somalier_resources.SKETCHES.url
        )
    )


def _vep_checksum_paths(version: Path) -> Iterator[Path]:
    from wgsextract_cli.core.vep_rs_sources import checksum_entries

    manifest = version / "CHECKSUMS.sha256"
    yield version / "info.json"
    yield manifest
    if not _candidate(manifest):
        return
    try:
        entries = checksum_entries(manifest, max_bytes=1024 * 1024)
    except OnlineOnlyError:
        # Without the manifest, any existing cache file could be listed in it.
        # Walk directory metadata only; don't follow symlinked directories.
        if _metadata_directory(version):
            with without_dataless_materialization():
                for root, dirs, files in os.walk(version):
                    base = Path(root)
                    dirs[:] = [
                        name for name in dirs if _metadata_directory(base / name)
                    ]
                    yield from (base / name for name in files)
    except (WGSExtractError, OSError, ValueError):
        return  # Verification itself diagnoses an unreadable or malformed manifest.
    else:
        yield from (version / name for _, name in entries)


_ChecksumPathHandler = Callable[
    [Params, Callable[[Path], None], Callable[[Path], None]],
    Iterator[tuple[str, Path]],
]


def _catalog_installer_checksum_paths(
    params: Params,
    _report_unconfirmed: Callable[[Path], None],
    _report_unconfirmed_annotation: Callable[[Path], None],
) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core.annotation_resources import annotation_source_key

    cmd = params.COMMAND
    for url, path in resource_download_files(params):
        yield from (("ref", item) for item in _download_paths(path, url))
        if cmd in _STAGED_ANNOTATION_INSTALLER_COMMANDS:
            yield "ref", manifest_path(annotation_source_key(path))
        if (
            cmd in {"ref cadd", "ref dbsnp"}
            and _candidate(path)
            and _candidate(Path(f"{path}.tbi"))
        ):
            yield from _indexed_verification_paths("ref", path)
    if cmd == "ref spliceai" and not getattr(params, "delete", False):
        # The hg19 track is installed from a manual copy, not a download.
        from wgsextract_cli.core.ref_library.layout import download_path

        sp_params = cast("RefSpliceaiParams", params)
        manual = download_path(sp_params.library(), "spliceai_hg19.vcf.gz")
        if _candidate(manual):
            yield "ref", manual
            yield "ref", manifest_path(manual)


def _ref_gnomad_checksum_paths(
    params: Params,
    _report_unconfirmed: Callable[[Path], None],
    _report_unconfirmed_annotation: Callable[[Path], None],
) -> Iterator[tuple[str, Path]]:
    if getattr(params, "delete", False):
        return
    gn_params = cast("RefGnomadParams", params)
    if gn_params.release == "2.1.1":
        from wgsextract_cli.core.annotation_resources import GNOMAD_URLS
        from wgsextract_cli.core.ref_library.layout import download_path

        for assembly, url in GNOMAD_URLS.items():
            target = download_path(gn_params.library(), f"gnomad_{assembly}.vcf.bgz")
            if gn_params.download:
                yield from (("ref", path) for path in _download_paths(target, url))
            elif _candidate(target) and _candidate(Path(f"{target}.tbi")):
                yield from _indexed_verification_paths("ref", target)
    elif gn_params.download:
        yield from gn_params.implied_paths()
    else:
        from wgsextract_cli.core.gnomad_af import GNOMAD_AF_TABLE
        from wgsextract_cli.core.ref_library.layout import download_path

        target = download_path(gn_params.library(), GNOMAD_AF_TABLE)
        if _candidate(target):
            yield "ref", target


def _library_examples_checksum_paths(
    params: Params,
    _report_unconfirmed: Callable[[Path], None],
    _report_unconfirmed_annotation: Callable[[Path], None],
) -> Iterator[tuple[str, Path]]:
    if not getattr(params, "test_genome", False) or getattr(params, "delete", False):
        return
    from wgsextract_cli.core import mini_genome

    tg_params = cast("LibraryExamplesParams", params)
    datasets = _mygenomes_library_for(tg_params.mygenomes_library)
    yield "mygenomes_library", mini_genome.folder(datasets) / "manifest.json"
    if tg_params.install:
        yield from (
            ("mygenomes_library", path)
            for path in _download_paths(mini_genome.archive(datasets), mini_genome.URL)
        )


def _health_pgs_checksum_paths(
    params: Params,
    _report_unconfirmed: Callable[[Path], None],
    _report_unconfirmed_annotation: Callable[[Path], None],
) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core.pgs_reference import select_pgs_ids

    filled = with_config_defaults(cast("HealthPgsParams", params))
    if not filled.scoring_file and not filled.download:
        pgs_dir = (filled.outdir or filled.input.parent) / "pgs_catalog"
        for pgs_id in select_pgs_ids(
            pgs_id=filled.pgs_id,
            pgs_ids=filled.pgs_ids,
            trait=filled.trait,
            strict=False,
        ):
            yield "outdir", pgs_dir / f"{pgs_id}.json"
            yield "outdir", pgs_dir / f"{pgs_id}_{filled.build}.txt.gz"


def _health_target_cnv_checksum_paths(
    params: Params,
    _report_unconfirmed: Callable[[Path], None],
    _report_unconfirmed_annotation: Callable[[Path], None],
) -> Iterator[tuple[str, Path]]:
    if not getattr(params, "download", False):
        return
    from wgsextract_cli.api._specs._target_cnv_data import (
        ASSEMBLIES,
        giab_tracks,
        mask_cache,
    )

    cnv_params = cast("HealthTargetCnvParams", params)
    build = canonical_build(input_header_build(cnv_params.input))
    cache = mask_cache()
    for candidate in (build,) if build in ASSEMBLIES else ASSEMBLIES:
        assert candidate is not None
        for name, _, _ in giab_tracks(candidate):
            path = cache / name
            yield "ref", path
            yield "ref", manifest_path(path)
            yield from (("ref", staged) for staged in partial_paths(path))


def _health_pgx_checksum_paths(
    params: Params,
    _report_unconfirmed: Callable[[Path], None],
    _report_unconfirmed_annotation: Callable[[Path], None],
) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core.pharmcat_resources import (
        REFERENCE_ARCHIVE,
        REFERENCE_FILES,
    )

    pgx_params = cast("HealthPgxParams", params)
    directory = pgx_params.pharmcat_dir
    if directory is None and (
        root := library_roots(pgx_params.ref).resource_root("pharmcat")
    ):
        directory = Path(root, "pharmcat")
    if directory is not None:
        files = [directory / name for name in REFERENCE_FILES]
        if all(path.is_file() for path in files):
            yield from (("pharmcat_dir", path) for path in files)
        # An incomplete (including a damaged) index set can fall back to
        # the retained archive. Planning does not read the indexes.
        archive = directory / REFERENCE_ARCHIVE
        yield "pharmcat_dir", archive
        yield "pharmcat_dir", manifest_path(archive)
        yield from (("pharmcat_dir", staged) for staged in partial_paths(archive))


def _call_small_checksum_paths(
    params: Params,
    _report_unconfirmed: Callable[[Path], None],
    _report_unconfirmed_annotation: Callable[[Path], None],
) -> Iterator[tuple[str, Path]]:
    params_cls = type(params).__name__
    if params_cls == "VcfClair3Params":
        yield from (
            ("model", path) for path in _clair3_paths(cast("VcfClair3Params", params))
        )
        return
    if params_cls == "VcfDeepvariantParams" and not getattr(params, "checkpoint", None):
        from wgsextract_cli.commands.vcf.deepvariant_pipeline.models import (
            explicit_model_type,
        )
        from wgsextract_cli.core import native_deepvariant

        dv_params = cast("VcfDeepvariantParams", params)
        folder = settings.get(native_deepvariant.WEIGHTS_SETTING)
        try:
            selection = explicit_model_type(dv_params)
            installed = (
                native_deepvariant.installed() if isinstance(folder, str) else None
            )
        except WGSExtractError:
            return  # Caller readiness reports invalid backend settings.
        if isinstance(folder, str) and installed:
            for model in native_deepvariant.models():
                if selection is None or selection == model:
                    for filename in native_deepvariant.WEIGHTS_SHA256[model]:
                        yield "model", Path(folder).expanduser() / filename


def _gnomad_sv_checksum_paths(
    params: Params,
    _report_unconfirmed: Callable[[Path], None],
    _report_unconfirmed_annotation: Callable[[Path], None],
) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core import gnomad_sv

    cmd = params.COMMAND
    if cmd == "ref gnomad-sv":
        ref_sv = cast("RefGnomadSvParams", params)
        if ref_sv.delete:
            return
        build = ref_sv.build
        source = ref_sv.source
        ref_path = ref_sv.ref
    else:
        ann_sv = cast("AnnotateGnomadSvParams", params)
        for field, table in (
            ("gnomad_sv_file", ann_sv.gnomad_sv_file),
            ("gnomad_lr_file", ann_sv.gnomad_lr_file),
        ):
            if table is not None:
                yield from _annotation_paths(field, table)
        sample = ann_sv.vcf_input or ann_sv.input
        build = canonical_build(input_header_build(sample)) if sample else None
        source = None
        ref_path = ann_sv.ref
    directory = gnomad_sv.folder(library_roots(ref_path).root)
    for catalogue in gnomad_sv.CATALOGUES.values():
        if (build and catalogue.build != build) or (
            source and catalogue.source != source
        ):
            continue
        table = directory / catalogue.table
        yield "ref", table
        yield "ref", gnomad_sv.receipt_path(table)
        yield from (("ref", index) for index in annotation_index_paths(table))
        if cmd == "ref gnomad-sv":
            for pinned, part, stamp, download in gnomad_sv.part_paths(
                directory, catalogue
            ):
                yield "ref", part
                yield "ref", stamp
                yield from (
                    ("ref", item) for item in _download_paths(download, pinned.url)
                )


def _vep_download_checksum_paths(
    params: Params,
    _report_unconfirmed: Callable[[Path], None],
    _report_unconfirmed_annotation: Callable[[Path], None],
) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core.vep_engines import VEP_MIRRORS
    from wgsextract_cli.core.vep_rs_sources import staged_verification_paths_for

    vep_dl = cast("VepDownloadParams", params)
    engine = vep_dl.resolved_engine()
    if vep_dl.assembly not in engine.assemblies:
        return
    if engine.name == "vep-rs":
        yield from (
            ("vep_cache", path)
            for path in staged_verification_paths_for(
                species=vep_dl.species,
                vep_version=vep_dl.vep_version,
                assembly=vep_dl.assembly,
                variations=vep_dl.variations,
                version_dir=vep_dl.version_dir(),
                mirror=VEP_MIRRORS[vep_dl.mirror],
            )
        )
    else:
        for _, destination in resource_download_files(vep_dl):
            yield "vep_cache", manifest_path(destination)
            yield from (("vep_cache", staged) for staged in partial_paths(destination))


def _vep_verify_checksum_paths(
    params: Params,
    _report_unconfirmed: Callable[[Path], None],
    _report_unconfirmed_annotation: Callable[[Path], None],
) -> Iterator[tuple[str, Path]]:
    vep_ver = cast("VepVerifyParams", params)
    if vep_ver.resolved_engine().name == "vep-rs":
        yield from (
            ("vep_cache", path) for path in _vep_checksum_paths(vep_ver.version_dir())
        )


def _indexed_annotation_handler(
    params: Params,
    _report_unconfirmed: Callable[[Path], None],
    _report_unconfirmed_annotation: Callable[[Path], None],
) -> Iterator[tuple[str, Path]]:
    if hasattr(params, "vcf_input"):
        yield from _indexed_annotation_paths(cast("_VcfFileParams", params))


def _annotate_chain_handler(
    params: Params,
    _report_unconfirmed: Callable[[Path], None],
    _report_unconfirmed_annotation: Callable[[Path], None],
) -> Iterator[tuple[str, Path]]:
    yield from _indexed_annotation_paths(cast("_VcfFileParams", params))
    yield from params.implied_paths()


def _managed_track_handler(
    params: Params,
    _report_unconfirmed: Callable[[Path], None],
    _report_unconfirmed_annotation: Callable[[Path], None],
) -> Iterator[tuple[str, Path]]:
    yield from params.implied_paths()


def _call_ybrowse_handler(
    params: Params,
    _report_unconfirmed: Callable[[Path], None],
    _report_unconfirmed_annotation: Callable[[Path], None],
) -> Iterator[tuple[str, Path]]:
    if getattr(params, "ybrowse", False):
        yield from _call_ybrowse_paths(
            cast("CallYParams | ExtractRegionParams", params)
        )


def _build_command_checksum_handlers() -> dict[str, _ChecksumPathHandler]:
    handlers: dict[str, _ChecksumPathHandler] = {
        "workflow run": lambda p, _r, _ra: _analyze_annotation_paths(
            cast("WorkflowRunParams", p)
        ),
        "annotate custom": lambda p, _r, ra: _custom_annotation_paths(
            cast("AnnotateCustomParams", p), ra
        ),
        "annotate chain": _annotate_chain_handler,
        "methylation regions": lambda p, _r, _ra: (
            entry for entry in p.implied_paths() if entry[0] == "annotation"
        ),
        "ref get": lambda p, _r, _ra: (
            ("ref", path) for path in _genome_checksum_paths(cast("RefGetParams", p))
        ),
        "ref gene-map": lambda p, _r, _ra: (
            iter(())
            if getattr(p, "delete", False)
            else (
                ("ref", path)
                for path in _gene_map_checksum_paths(cast("RefGeneMapParams", p))
            )
        ),
        "ref status": lambda p, r, _ra: _status_checksum_paths(
            cast("RefStatusParams", p), r
        ),
        "ref ybrowse": lambda p, _r, _ra: _ybrowse_install_paths(
            cast("RefYbrowseParams", p)
        ),
        "lineage y-private": lambda p, _r, _ra: _y_private_ybrowse_paths(
            cast("YPrivateParams", p)
        ),
        "call y": _call_ybrowse_handler,
        "extract region": _call_ybrowse_handler,
        "ref gnomad": _ref_gnomad_checksum_paths,
        "library examples": _library_examples_checksum_paths,
        "health pgs": _health_pgs_checksum_paths,
        "ref acmg-data": lambda p, _r, _ra: _acmg_paths(cast("RefAcmgDataParams", p)),
        "health acmg": lambda p, _r, _ra: _health_acmg_paths(
            cast("HealthAcmgParams", p)
        ),
        "ancestry relate": lambda p, _r, _ra: _ancestry_relate_paths(
            cast("AncestryRelateParams", p)
        ),
        "ref somalier": lambda p, _r, _ra: _ref_somalier_paths(
            cast("RefSomalierParams", p)
        ),
        "health target-cnv": _health_target_cnv_checksum_paths,
        "health pgx": _health_pgx_checksum_paths,
        "call small": _call_small_checksum_paths,
        "ref gnomad-sv": _gnomad_sv_checksum_paths,
        "annotate gnomad-sv": _gnomad_sv_checksum_paths,
        "vep download": _vep_download_checksum_paths,
        "vep verify": _vep_verify_checksum_paths,
        "lookup gene": lambda p, _r, _ra: _info_gene_transcript_paths(
            cast("LookupGeneParams", p)
        ),
    }
    for cmd in _INDEXED_ANNOTATION_COMMANDS:
        handlers.setdefault(cmd, _indexed_annotation_handler)
    for cmd in _MANAGED_TRACK_COMMANDS:
        handlers.setdefault(cmd, _managed_track_handler)
    for cmd in _CATALOG_INSTALLER_COMMANDS:
        handlers.setdefault(cmd, _catalog_installer_checksum_paths)
    for cmd in _GENE_LOOKUP_COMMANDS:
        handlers.setdefault(cmd, lambda p, _r, _ra: _gene_lookup_paths(p))
    return handlers


_COMMAND_CHECKSUM_HANDLERS: dict[str, _ChecksumPathHandler] = (
    _build_command_checksum_handlers()
)


def reference_checksum_paths(
    params: Params,
    *,
    report_unconfirmed: Callable[[Path], None],
    report_unconfirmed_annotation: Callable[[Path], None],
) -> Iterator[tuple[str, Path]]:
    """Pairs of approval field and exact path; callers still apply path scope."""
    if params.COMMAND == "call small" and hasattr(params, "backend_params"):
        params = cast(Any, params).backend_params()
    handler = _COMMAND_CHECKSUM_HANDLERS.get(params.COMMAND)
    if handler is not None:
        yield from handler(params, report_unconfirmed, report_unconfirmed_annotation)
