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
from wgsextract_cli.core import acmg_data, read_scope
from wgsextract_cli.core.acmg_regions import REGION_FLAGS, region_name
from wgsextract_cli.core.acmg_sites import META as SITE_CACHE_META
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.ref_library import removal as library_removal
from wgsextract_cli.core.results import current_result, human_output, warn
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.policy import require_allowed_use_if_listed

TOOLS = ["fastvep", "bcftools", "bgzip", "tabix"]
_GFF3_ASSET_RX = re.compile(
    r"^Homo_sapiens\.GRCh38\.\d+\.gff3\.gz(?:\.(?:partial|download\.json|sha256|tbi|csi))?$"
)


def _is_simple_filename(name: object) -> bool:
    return (
        isinstance(name, str)
        and bool(name)
        and name not in (".", "..")
        and "/" not in name
        and "\\" not in name
        and Path(name).name == name
    )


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
        else:
            for chrom in acmg_data.CHROMOSOMES:
                for suffix in acmg_data.DB_SUFFIXES:
                    names.add(f"{source.key}_{chrom}{suffix}")
    return names


def _owned_sa_targets(sa_dir: Path) -> tuple[list[Path], list[Path]]:
    """Collect only ACMG-owned assets inside ``sa_dir`` so sibling files survive."""
    if not sa_dir.is_dir() or sa_dir.is_symlink():
        return [], []
    targets: list[Path] = []
    empty_folders: list[Path] = []
    seen: set[Path] = set()

    def add_target(path: Path) -> None:
        if path not in seen and (path.exists() or path.is_symlink()):
            seen.add(path)
            targets.append(path)

    manifest_file = sa_dir / acmg_data.MANIFEST
    if manifest_file.is_file() and not manifest_file.is_symlink():
        try:
            manifest = acmg_data.load_manifest(sa_dir)
        except WGSExtractError:
            manifest = {}
        databases = manifest.get("databases")
        if isinstance(databases, dict):
            for entry in databases.values():
                if not isinstance(entry, dict):
                    continue
                candidates: list[object] = [entry.get("file")]
                files = entry.get("files")
                if isinstance(files, list):
                    candidates.extend(files)
                for name in candidates:
                    if _is_simple_filename(name):
                        assert isinstance(name, str)
                        add_target(sa_dir / name)
    add_target(manifest_file)

    for name in sorted(_known_sa_filenames()):
        add_target(sa_dir / name)

    add_target(sa_dir / ".building")

    sites_dir = sa_dir / acmg_data.SITES_CACHE
    if sites_dir.is_dir() and not sites_dir.is_symlink():
        site_entries = [
            entry
            for entry in sorted(sites_dir.iterdir())
            if entry.is_dir()
            and not entry.is_symlink()
            and (entry / SITE_CACHE_META).is_file()
        ]
        for entry in site_entries:
            add_target(entry)
        if site_entries:
            empty_folders.append(sites_dir)

    if targets:
        empty_folders.append(sa_dir)
    return targets, empty_folders


def _owned_acmg_folder_targets(reflib: Path) -> tuple[list[Path], list[Path]]:
    """Collect ACMG-owned assets inside the library's ``downloads/acmg`` folder."""
    acmg_dir = acmg_data.folder(reflib)
    if not acmg_dir.is_dir() or acmg_dir.is_symlink():
        return [], []
    targets: list[Path] = []
    empty_folders: list[Path] = []

    for candidate in (acmg_dir / "sources", acmg_dir / "acmg_data.manifest.json"):
        if candidate.exists() or candidate.is_symlink():
            targets.append(candidate)

    for entry in sorted(acmg_dir.iterdir()):
        if _GFF3_ASSET_RX.fullmatch(entry.name):
            targets.append(entry)

    default_sa = acmg_data.default_sa_dir(reflib)
    sa_targets, sa_empty = _owned_sa_targets(default_sa)
    targets.extend(sa_targets)
    empty_folders.extend(sa_empty)

    if targets:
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
