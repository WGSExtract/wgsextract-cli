"""``data get|check|remove acmg-data``: the sources and fastVEP databases ``health acmg`` reads."""

import logging
from pathlib import Path

from wgsextract_cli.api._runtime import cancel_event
from wgsextract_cli.api._specs.data import (
    DataCheckParams,
    DataGetParams,
    DataRemoveParams,
)
from wgsextract_cli.core import acmg_data, read_scope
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


def remove_acmg_data(params: DataRemoveParams) -> None:
    reflib = params.library()
    sa_dir = params.databases()
    folders, files = acmg_data.destinations(reflib, sa_dir, "116")
    for path in (*folders, *files):
        if not read_scope.may_follow(path):
            raise UsageError(f"{path} is outside the folders this run may use.")
    targets = [acmg_data.folder(reflib)]
    if sa_dir != acmg_data.default_sa_dir(reflib):
        targets.append(sa_dir)
    if library_removal.remove(targets):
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
    _, sa_dir, _, plan = _plan_acmg_data(params, download=False)
    if not plan.steps:
        acmg_data.record_site_data(sa_dir, plan.site_data, plan.spliceai)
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
