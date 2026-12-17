"""``data get|check|remove acmg-data``: the sources and fastVEP databases ``health acmg`` reads."""

import logging
import re
from pathlib import Path

from wgsextract_cli.api._runtime import cancel_event
from wgsextract_cli.api._specs.data import (
    DataCheckParams,
    DataGetParams,
    DataRemoveParams,
)
from wgsextract_cli.core import acmg_data, acmg_sites, read_scope
from wgsextract_cli.core.acmg_regions import REGION_FLAGS, region_name
from wgsextract_cli.core.acmg_sites import META as SITE_CACHE_META
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.ref_library import removal as library_removal
from wgsextract_cli.core.results import current_result, human_output, warn
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.policy import require_allowed_use_if_listed

TOOLS = ["fastvep", "bcftools", "bgzip", "tabix"]
_GFF3_ASSET_RX = re.compile(
    r"^Homo_sapiens\.GRCh38\.\d+\.gff3\.gz"
    r"(?:\.(?:partial(?:\.segments(?:\.tmp)?|\.source)?|download\.json|sha256|tbi|csi))?$"
)
_CLINVAR_SOURCE_RX = re.compile(r"^clinvar(?:_\d{8})?\.vcf\.gz$")
_DOWNLOAD_SIDECARS = (
    ".partial.segments.tmp",
    ".partial.segments",
    ".partial.source",
    ".partial",
    ".download.json",
    ".sha256",
    ".tbi",
    ".csi",
)


def _is_owned_regular_file(path: Path) -> bool:
    return not path.is_symlink() and path.is_file()


def _strip_download_sidecar(name: str) -> str:
    for suffix in _DOWNLOAD_SIDECARS:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _known_sa_filenames() -> set[str]:
    names: set[str] = set()
    for source in acmg_data.SOURCES:
        if source.key in REGION_FLAGS:
            bed = region_name(source.key)
            names.add(bed)
            names.add(f"{bed}.tbi")
        elif not source.per_chromosome:
            for suffix in acmg_data.DB_SUFFIXES:
                names.add(f"{source.key}{suffix}")
            names.add(f"{source.key}.osa.idx")
        else:
            for chrom in acmg_data.CHROMOSOMES:
                for suffix in acmg_data.DB_SUFFIXES:
                    names.add(f"{source.key}_{chrom}{suffix}")
                names.add(f"{source.key}_{chrom}.osa.idx")
    return names


def _known_step_names() -> set[str]:
    names: set[str] = set()
    for source in acmg_data.SOURCES:
        if not source.per_chromosome:
            names.add(source.key)
        else:
            for chrom in acmg_data.CHROMOSOMES:
                names.add(f"{source.key}_{chrom}")
    return names


def _known_staging_base_names() -> set[str]:
    names = {"clingen_gdv.tsv"}
    for chrom in acmg_data.CHROMOSOMES:
        names.add(f"revel_{chrom}.csv")
        names.add(f"gnomad_{chrom}.vcf.gz")
        names.add(f"gnomad_{chrom}.regions.vcf.gz")
        names.add(f"spliceai_{chrom}.vcf.gz")
        names.add(acmg_data.PHYLOP_FILE.format(chrom=chrom))
    return names


def _known_site_cache_filenames() -> set[str]:
    names = {SITE_CACHE_META}
    for source in acmg_sites.SOURCES:
        for suffix in acmg_data.DB_SUFFIXES:
            names.add(f"{source}{suffix}")
        names.add(f"{source}.osa.idx")
        for chrom in acmg_data.CHROMOSOMES:
            for suffix in acmg_data.DB_SUFFIXES:
                names.add(f"{source}_{chrom}{suffix}")
            names.add(f"{source}_{chrom}.osa.idx")
    return names


def _known_source_base_names() -> set[str]:
    names = {"clingen_gene_validity.csv"}
    for key in (
        "clinvar",
        "clinvar_protein",
        "gnomad_genes",
        "revel",
        "repeatmasker",
        "lcr",
        "segdup",
    ):
        names.add(Path(acmg_data.source_url(key)).name)
    return names


def _is_known_source_filename(name: str, known_bases: set[str]) -> bool:
    base = _strip_download_sidecar(name)
    return base in known_bases or bool(_CLINVAR_SOURCE_RX.fullmatch(base))


def _owned_sa_targets(sa_dir: Path) -> tuple[list[Path], list[Path]]:
    """Collect only recognized, regular, non-symlink ACMG files inside ``sa_dir``."""
    if not sa_dir.is_dir() or sa_dir.is_symlink():
        return [], []
    targets: list[Path] = []
    empty_folders: list[Path] = []
    seen: set[Path] = set()

    def add_file(path: Path) -> None:
        if path not in seen and _is_owned_regular_file(path):
            seen.add(path)
            targets.append(path)

    known_sa = _known_sa_filenames()
    add_file(sa_dir / acmg_data.MANIFEST)
    for name in sorted(known_sa):
        add_file(sa_dir / name)

    staging = sa_dir / ".building"
    staging_is_empty_dir = False
    if staging.is_dir() and not staging.is_symlink():
        known_staging = _known_staging_base_names()
        known_steps = _known_step_names()
        staging_found = False
        for entry in sorted(staging.iterdir()):
            if (
                _is_owned_regular_file(entry)
                and _strip_download_sidecar(entry.name) in known_staging
            ):
                add_file(entry)
                staging_found = True
            elif (
                entry.is_dir() and not entry.is_symlink() and entry.name in known_steps
            ):
                step_found = False
                for child in sorted(entry.iterdir()):
                    if _is_owned_regular_file(child) and child.name in known_sa:
                        add_file(child)
                        step_found = True
                if step_found:
                    empty_folders.append(entry)
                    staging_found = True
        if staging_found:
            empty_folders.append(staging)
        else:
            staging_is_empty_dir = not any(staging.iterdir())

    sites_dir = sa_dir / acmg_data.SITES_CACHE
    if sites_dir.is_dir() and not sites_dir.is_symlink():
        known_site_files = _known_site_cache_filenames()
        sites_found = False
        for entry in sorted(sites_dir.iterdir()):
            if not entry.is_dir() or entry.is_symlink():
                continue
            if not _is_owned_regular_file(entry / SITE_CACHE_META):
                continue
            for child in sorted(entry.iterdir()):
                if _is_owned_regular_file(child) and child.name in known_site_files:
                    add_file(child)
            empty_folders.append(entry)
            sites_found = True
        if sites_found:
            empty_folders.append(sites_dir)

    if not targets:
        return [], []
    if staging_is_empty_dir:
        empty_folders.append(staging)
    empty_folders.append(sa_dir)
    return targets, empty_folders


def _owned_acmg_folder_targets(reflib: Path) -> tuple[list[Path], list[Path]]:
    """Collect recognized, regular, non-symlink ACMG files inside ``downloads/acmg``."""
    acmg_dir = acmg_data.folder(reflib)
    if not acmg_dir.is_dir() or acmg_dir.is_symlink():
        return [], []
    targets: list[Path] = []
    empty_folders: list[Path] = []

    manifest_json = acmg_dir / "acmg_data.manifest.json"
    if _is_owned_regular_file(manifest_json):
        targets.append(manifest_json)

    sources_dir = acmg_dir / "sources"
    sources_found = False
    sources_is_empty_dir = False
    if sources_dir.is_dir() and not sources_dir.is_symlink():
        known_sources = _known_source_base_names()
        for entry in sorted(sources_dir.iterdir()):
            if _is_owned_regular_file(entry) and _is_known_source_filename(
                entry.name, known_sources
            ):
                targets.append(entry)
                sources_found = True
        if sources_found:
            empty_folders.append(sources_dir)
        else:
            sources_is_empty_dir = not any(sources_dir.iterdir())

    for entry in sorted(acmg_dir.iterdir()):
        if _is_owned_regular_file(entry) and _GFF3_ASSET_RX.fullmatch(entry.name):
            targets.append(entry)

    default_sa = acmg_data.default_sa_dir(reflib)
    sa_targets, sa_empty = _owned_sa_targets(default_sa)
    targets.extend(sa_targets)
    empty_folders.extend(sa_empty)

    if not targets:
        return [], []
    if sources_is_empty_dir:
        empty_folders.append(sources_dir)
    empty_folders.append(acmg_dir)
    return targets, empty_folders


def remove_acmg_data(params: DataRemoveParams) -> None:
    reflib = params.library()
    sa_dir = params.databases()
    folders, files = acmg_data.destinations(reflib, sa_dir, "116")
    for path in (*folders, *files):
        if not read_scope.may_follow(path):
            raise UsageError(f"{path} is outside the folders this run may use.")

    targets: list[Path] = []
    empty_folders: list[Path] = []
    seen_targets: set[Path] = set()
    seen_folders: set[Path] = set()

    def extend_unique(new_targets: list[Path], new_folders: list[Path]) -> None:
        for path in new_targets:
            if path not in seen_targets:
                seen_targets.add(path)
                targets.append(path)
        for folder_path in new_folders:
            if folder_path not in seen_folders:
                seen_folders.add(folder_path)
                empty_folders.append(folder_path)

    if sa_dir != acmg_data.default_sa_dir(reflib):
        extend_unique(*_owned_sa_targets(sa_dir))
    extend_unique(*_owned_acmg_folder_targets(reflib))

    for path in (*targets, *empty_folders):
        if not read_scope.may_follow(path):
            raise UsageError(f"{path} is outside the folders this run may use.")

    if library_removal.remove(targets, empty_folders):
        human_output("Deleted ACMG databases and downloads.")
    else:
        human_output("No ACMG databases installed; nothing to delete.")


def _plan_acmg_data(
    params: DataGetParams | DataCheckParams, *, download: bool
) -> tuple[Path, Path, int, acmg_data.Plan]:
    reflib = params.library()
    sa_dir = params.databases()
    ensembl_release = params.ensembl_release
    folders, files = acmg_data.destinations(reflib, sa_dir, ensembl_release)
    for path in (*folders, *files):
        if not read_scope.may_follow(path):
            raise UsageError(f"{path} is outside the folders this run may use.")
    dry_run = params.dry_run if isinstance(params, DataGetParams) else False
    threads = params.threads if isinstance(params, DataGetParams) else None
    spliceai = None
    if params.spliceai_file:
        spliceai = Path(expand_path(params.spliceai_file))
        if not spliceai.is_file():
            raise UsageError(f"--spliceai-file {spliceai} doesn't exist.")
    workers = int(threads) if threads else 4
    chromosomes = acmg_data.parse_chromosomes(params.chromosomes)
    plan = acmg_data.make_plan(
        reflib,
        sa_dir,
        chromosomes,
        ensembl_release,
        spliceai,
        site_data=params.site_data,
        probe=False,
    )
    if not dry_run:
        needed_sources = {step.source for step in plan.steps}
        for source in acmg_data.SOURCES:
            if source.key in needed_sources:
                require_allowed_use_if_listed(source.key, label=source.label)
    if download and not dry_run and plan.steps:
        plan = acmg_data.make_plan(
            reflib,
            sa_dir,
            chromosomes,
            ensembl_release,
            spliceai,
            site_data=params.site_data,
            probe=True,
        )
    for line in acmg_data.describe(plan, workers):
        human_output(line)
    restricted = [
        s
        for s in acmg_data.SOURCES
        if s.restricted
        and not (plan.site_data == "per-run" and s.key in acmg_data.PER_RUN)
    ]
    warn(
        "acmg_data_terms",
        "You download these sources yourself, under their publishers' terms; "
        + " ".join(s.terms for s in restricted)
        + " Don't share the databases built from them.",
        sources=",".join(s.key for s in restricted),
    )
    result = current_result()
    result.set_details(
        {
            "sa_dir": str(sa_dir),
            "gff3": str(plan.gff3),
            "chromosomes": plan.chromosomes,
            "site_data": plan.site_data,
            "built": plan.done,
            "to_build": [
                {
                    "name": s.name,
                    "source": s.source,
                    "chromosome": s.chromosome,
                    "download_bytes": s.download,
                    "stream_bytes": s.stream,
                    "database_bytes": s.database,
                }
                for s in plan.steps
            ],
            "downloads": plan.downloads,
            "needed_bytes": plan.need_bytes(workers),
            "terms": {s.key: s.terms for s in acmg_data.SOURCES},
        }
    )
    return reflib, sa_dir, workers, plan


def check_acmg_data(params: DataCheckParams) -> None:
    _, _, _, plan = _plan_acmg_data(params, download=False)
    if not plan.steps:
        human_output("Everything is built; nothing to do.")
        return
    missing = {step.source for step in plan.steps}
    names = [source.label for source in acmg_data.SOURCES if source.key in missing]
    if "gff3" in missing:
        names.insert(0, "Ensembl GFF3")
    raise UsageError(
        "ACMG reference data missing or out of date: "
        + ", ".join(names)
        + ". Run `wgsextract data get acmg-data` to fetch it."
    )


def run_acmg_data(params: DataGetParams) -> None:
    reflib, sa_dir, workers, plan = _plan_acmg_data(params, download=True)
    if params.dry_run:
        return
    if not plan.steps:
        acmg_data.record_site_data(sa_dir, plan.site_data, plan.spliceai)
        human_output("Everything is built; nothing to do.")
        return
    result = current_result()
    result.set_manifest_stem(acmg_data.folder(reflib) / "acmg_data")
    verify_dependencies(TOOLS)
    log_dependency_info(TOOLS)
    acmg_data.fastvep_version()
    acmg_data.check_disk(plan, workers)
    acmg_data.build(
        plan,
        workers,
        cancel_event(),
        lambda path: result.add_output(path, "reference_resource"),
    )
    result.add_output(sa_dir / acmg_data.MANIFEST, "reference_resource")
    logging.info("The ACMG databases are built in %s.", sa_dir)
