"""Discover the library files a checksum check can read, without verifying them."""

import sys
from collections.abc import Iterator
from pathlib import Path

from wgsextract_cli.api._params import Params
from wgsextract_cli.api._ref_resources import (
    RefCaddParams,
    RefDbsnpParams,
    RefGerpParams,
    RefGtexParams,
    RefPhylopParams,
)
from wgsextract_cli.api._specs.health import HealthPgxParams, HealthTargetCnvParams
from wgsextract_cli.api._specs.methylation import MethylationRegionsParams
from wgsextract_cli.api._specs.ref import RefBootstrapParams, RefRegulatoryParams
from wgsextract_cli.api._specs.vep import VepDownloadParams, VepVerifyParams
from wgsextract_cli.api.vcf_specs.annotations import (
    VcfChainAnnotateParams,
    VcfGerpParams,
    VcfGtexParams,
    VcfPhylopParams,
    VcfRegulatoryParams,
    VcfSvFreqParams,
)
from wgsextract_cli.api.vcf_specs.calling import VcfClair3Params, VcfDeepvariantParams
from wgsextract_cli.core import online_only, read_scope
from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.ref_library.download_manifest import manifest_path
from wgsextract_cli.core.ref_library.download_resume import partial_paths
from wgsextract_cli.core.ref_library.resolver import library_roots
from wgsextract_cli.core.resource_mirrors import mirror_for, mirror_staging_paths
from wgsextract_cli.core.utils import WGSExtractError

from .analysis_downloads import input_header_build
from .reference_resources import resource_download_files

_MANAGED_TRACKS = (
    RefGtexParams,
    RefRegulatoryParams,
    VcfGtexParams,
    VcfRegulatoryParams,
)
_CATALOG_INSTALLERS = (
    RefBootstrapParams,
    RefCaddParams,
    RefDbsnpParams,
    RefGerpParams,
    RefPhylopParams,
)

CHECKSUM_OPERATIONS = frozenset(
    cls.COMMAND.replace(" ", "/")
    for cls in (
        *_MANAGED_TRACKS, *_CATALOG_INSTALLERS,
        HealthPgxParams, HealthTargetCnvParams, MethylationRegionsParams, VcfChainAnnotateParams,
        VcfClair3Params, VcfDeepvariantParams, VcfGerpParams, VcfPhylopParams,
        VcfSvFreqParams, VepDownloadParams, VepVerifyParams,
    )
)  # fmt: skip


def _candidate(path: Path) -> bool:
    try:
        return read_scope.may_follow(path) and path.is_file()
    except OSError:
        return False


def _bigwig_paths(
    params: VcfPhylopParams | VcfGerpParams | VcfChainAnnotateParams,
) -> Iterator[Path]:
    from wgsextract_cli.core.ref_library.annotation_resolver import (
        resolve_annotation_track,
    )
    from wgsextract_cli.core.ref_library.assets import resolve_reference_library

    if isinstance(params, VcfChainAnnotateParams):
        if params.dry_run:
            return
        tracks = {value.strip().lower() for value in params.annotations.split(",")}
    elif isinstance(params, VcfPhylopParams):
        tracks = {"phylop"} if params.phylop_file is None else set()
    else:
        tracks = {"gerp"} if params.gerp_file is None else set()
    tracks.intersection_update({"phylop", "gerp"})
    if not tracks:
        return
    roots = library_roots(params.ref)
    folders = [
        p for p in (roots.beside_fasta, resolve_reference_library(roots.root)) if p
    ]
    sample = params.vcf_input or params.input
    build = canonical_build(input_header_build(sample)) if sample else None
    # With no decisive header, execution can infer either build from the records.
    for track in sorted(tracks):
        for candidate_build in (build,) if build else ("hg38", "hg19"):
            selected = resolve_annotation_track(
                track, folders, candidate_build, exists=_candidate
            )
            if selected and selected.lower().endswith((".bw", ".bigwig")):
                yield Path(selected)


def _clair3_paths(params: VcfClair3Params) -> Iterator[Path]:
    from wgsextract_cli.commands.vcf.clair3_models import MODEL_FILES, choose_model
    from wgsextract_cli.commands.vcf.clair3_runtime import MPS_CLAIR3
    from wgsextract_cli.core.alignment.cram_header import read_cram_header
    from wgsextract_cli.core.artifact_facts import read_header
    from wgsextract_cli.core.dependencies import get_tool_path

    sample = params.input
    header = ""
    if not params.model and _candidate(sample) and online_only.may_read(sample):
        header = (
            read_cram_header(sample)
            if sample.suffix.casefold() == ".cram"
            else read_header(sample, "bam")
        ) or ""
    launcher = (
        get_tool_path(MPS_CLAIR3) if params.gpu and sys.platform == "darwin" else None
    )
    try:
        model = choose_model(params.model, header, launcher)
    except WGSExtractError:
        return  # Missing or unresolvable models are diagnosed by caller readiness.
    yield from (model / name for name in MODEL_FILES)


def reference_checksum_paths(params: Params) -> Iterator[tuple[str, Path]]:
    """Pairs of approval field and exact path; callers still apply path scope."""
    if isinstance(params, (VcfPhylopParams, VcfGerpParams, VcfChainAnnotateParams)):
        yield from (("ref", path) for path in _bigwig_paths(params))
        if isinstance(params, VcfChainAnnotateParams) and not params.dry_run:
            yield from params.implied_paths()
    elif isinstance(params, _MANAGED_TRACKS):
        yield from params.implied_paths()
    elif isinstance(params, MethylationRegionsParams):
        yield from (
            entry for entry in params.implied_paths() if entry[0] == "annotation"
        )
    elif isinstance(params, _CATALOG_INSTALLERS):
        for url, path in resource_download_files(params):
            yield "ref", path
            yield "ref", manifest_path(path)
            partials = partial_paths(path)
            yield from (("ref", staged) for staged in partials)
            if not partials[0].exists() and (entry := mirror_for(url)):
                work = Path(f"{path}.mirror")
                yield from (
                    ("ref", staged)
                    for staged in mirror_staging_paths(entry, work)
                    if staged != work
                )
    elif isinstance(params, HealthTargetCnvParams) and params.download:
        from wgsextract_cli.api._specs._target_cnv_data import (
            ASSEMBLIES,
            giab_tracks,
            mask_cache,
        )

        build = canonical_build(input_header_build(params.input))
        cache = mask_cache()
        for candidate in (build,) if build in ASSEMBLIES else ASSEMBLIES:
            assert candidate is not None
            for name, _, _ in giab_tracks(candidate):
                path = cache / name
                yield "ref", path
                yield "ref", manifest_path(path)
                yield from (("ref", staged) for staged in partial_paths(path))
    elif isinstance(params, HealthPgxParams):
        from wgsextract_cli.core.pharmcat_resources import (
            REFERENCE_ARCHIVE,
            REFERENCE_FILES,
        )

        directory = params.pharmcat_dir
        if directory is None and (
            root := library_roots(params.ref).resource_root("pharmcat")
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
    elif isinstance(params, VcfClair3Params):
        yield from (("model", path) for path in _clair3_paths(params))
    elif isinstance(params, VcfDeepvariantParams) and not params.checkpoint:
        from wgsextract_cli.core import native_deepvariant
        from wgsextract_cli.core.config import settings

        folder = settings.get(native_deepvariant.WEIGHTS_SETTING)
        try:
            installed = (
                native_deepvariant.installed() if isinstance(folder, str) else None
            )
        except WGSExtractError:
            return  # Caller readiness reports invalid backend settings.
        if isinstance(folder, str) and installed:
            selection = params.model_type or ("ONT_R104" if params.ont else None)
            if params.pacbio or params.wes:
                return
            for model in native_deepvariant.models():
                if selection is None or selection == model:
                    for filename in native_deepvariant.WEIGHTS_SHA256[model]:
                        yield "model", Path(folder).expanduser() / filename
    elif isinstance(params, VcfSvFreqParams):
        from wgsextract_cli.core import gnomad_sv

        sample = params.vcf_input or params.input
        build = canonical_build(input_header_build(sample)) if sample else None
        directory = gnomad_sv.folder(library_roots(params.ref).root)
        for catalogue in gnomad_sv.CATALOGUES.values():
            if not build or catalogue.build == build:
                table = directory / catalogue.table
                yield "ref", table
                yield "ref", gnomad_sv.receipt_path(table)
                yield "ref", Path(f"{table}.tbi")
    elif isinstance(params, VepDownloadParams):
        from wgsextract_cli.commands._vep_resources import VEP_MIRRORS
        from wgsextract_cli.commands._vep_rs_cache import staged_verification_paths

        engine = params.resolved_engine()
        if params.assembly not in engine.assemblies:
            return
        if engine.name == "vep-rs":
            yield from (
                ("vep_cache", path)
                for path in staged_verification_paths(
                    params, VEP_MIRRORS[params.mirror]
                )
            )
        for _, destination in resource_download_files(params):
            yield "vep_cache", manifest_path(destination)
            yield from (("vep_cache", staged) for staged in partial_paths(destination))
    elif (
        isinstance(params, VepVerifyParams)
        and params.resolved_engine().name == "vep-rs"
    ):
        from wgsextract_cli.commands._vep_rs_cache import checksum_entries

        version = params.version_dir()
        manifest = version / "CHECKSUMS.sha256"
        yield "vep_cache", version / "info.json"
        yield "vep_cache", manifest
        if _candidate(manifest) and online_only.may_read(manifest):
            try:
                entries = checksum_entries(manifest, max_bytes=1024 * 1024)
            except (WGSExtractError, OSError, ValueError):
                return  # Verification itself reports an unreadable or malformed manifest.
            yield from (("vep_cache", version / name) for _, name in entries)
