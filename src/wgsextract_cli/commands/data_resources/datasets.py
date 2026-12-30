"""Managed annotation and analysis dataset runners."""

import logging
from collections.abc import Callable, Sequence
from pathlib import Path

from wgsextract_cli.api._runtime import cancel_event
from wgsextract_cli.api._specs.data import (
    DataCheckParams,
    DataGetParams,
    DataRemoveParams,
)
from wgsextract_cli.commands._messages.ref import LOG_MESSAGES
from wgsextract_cli.commands.ref.genomes import _library
from wgsextract_cli.core import (
    ancestry_reference,
    dbsnp,
    gnomad_sv,
    somalier_resources,
)
from wgsextract_cli.core.aadr_resources import install_aadr_panels
from wgsextract_cli.core.annotation_resources import (
    GNOMAD_URLS,
    build_gnomad_af,
    download_alphamissense,
    download_cadd,
    download_clinvar,
    download_gerp,
    download_pharmgkb,
    download_phylop,
    download_revel,
    download_spliceai,
)
from wgsextract_cli.core.dependency_checks import (
    verify_dependencies,
)
from wgsextract_cli.core.gene_map import (
    delete_gene_maps,
    download_gene_maps,
)

# Module level so the per-command dependency scan sees the chain download
# that `data get bootstrap` and `data get aadr` make.
from wgsextract_cli.core.ref_library import removal as library_removal
from wgsextract_cli.core.ref_library.assets import resolve_reference_library
from wgsextract_cli.core.ref_library.layout import download_path
from wgsextract_cli.core.reference_processing import (
    download_gnomad,
)
from wgsextract_cli.core.results import (
    current_result,
    file_snapshot,
    human_output,
    record_changed_files,
)
from wgsextract_cli.core.utils import UsageError, WGSExtractError, get_resource_threads

_DataOp = DataGetParams | DataCheckParams | DataRemoveParams


def _remove_aadr(reflib: str, *, include_microarray: bool = False) -> None:
    from wgsextract_cli.core.aadr_resources import aadr_dir, aadr_install_lock_path
    from wgsextract_cli.core.file_lock import LockTimeoutError, exclusive_lock

    name = "AADR SNP panels (HO, 1240K, 2M)"
    pack_name = "microarray templates and targets"
    targets = (
        library_removal.microarray_target_paths(reflib) if include_microarray else []
    )
    lock_path = aadr_install_lock_path(reflib)
    folder = aadr_dir(reflib)
    if (
        not folder.exists()
        and not Path(f"{lock_path}.guard").exists()
        and not any(path.exists() or path.is_symlink() for path in targets)
    ):
        # Leave an empty library untouched, including any later installer’s files.
        if include_microarray:
            _delete(pack_name, [])
        _delete(name, [])
        return
    try:
        with exclusive_lock(lock_path):
            if include_microarray:
                _delete(pack_name, targets)
            _delete(name, library_removal.aadr_paths(reflib), [folder])
    except LockTimeoutError as exc:
        raise WGSExtractError(
            "An AADR installation or removal is in progress. Try again when it finishes."
        ) from exc


def run_aadr(params: _DataOp, *, delete: bool = False) -> None:
    reflib = _library(params.ref)
    if delete:
        _remove_aadr(reflib)
        return
    # The GRCh37_to_GRCh38 chain that places it on GRCh38 ships with the bootstrap.
    for installed in install_aadr_panels(reflib):
        current_result().add_output(installed, "reference_resource")
    logging.info(
        "Installed CC0 AADR v66.p1 SNP panels (HO, 1240K, 2M) in %s",
        Path(reflib, "aadr"),
    )


def run_somalier(params: _DataOp, *, delete: bool = False) -> None:
    reflib = _library(params.ref)
    name = "somalier sites and 1000 Genomes sketches"
    if delete:
        _delete(name, [somalier_resources.folder(reflib)])
        return
    for path in somalier_resources.install(reflib, cancel=cancel_event()):
        current_result().add_output(path, "reference_resource")
    logging.info(f"Installed the {name} in {somalier_resources.folder(reflib)}")


def run_ancestry_reference(params: _DataOp, *, delete: bool = False) -> None:
    reflib = _library(params.ref)
    name = "ancestry reference (HGDP+1KG)"
    if delete:
        _delete(name, [ancestry_reference.folder(reflib)])
        return
    path = ancestry_reference.install(reflib, cancel=cancel_event())
    current_result().add_output(path, "reference_resource")
    regions = ancestry_reference.install_regions(reflib, cancel=cancel_event())
    current_result().add_output(regions, "reference_resource")
    painting = ancestry_reference.install_painting(reflib, cancel=cancel_event())
    current_result().add_output(painting, "reference_resource")
    # Development builds' painting files; painting now has a file of its own.
    library_removal.remove(ancestry_reference.obsolete_paths(reflib))
    logging.info(f"Installed the {name}: {path}, {regions.name}, {painting.name}")


def run_pgs_reference(params: _DataOp, *, delete: bool = False) -> None:
    from wgsextract_cli.core import pgs_reference

    reflib = _library(params.ref)
    name = "polygenic score calibration reference and curated trait weights"
    if delete:
        _delete(name, [pgs_reference.folder(reflib)])
        return
    cal_path = pgs_reference.install(reflib, cancel=cancel_event())
    current_result().add_output(cal_path, "reference_resource")
    weight_paths = pgs_reference.install_curated_catalog(reflib, cancel=cancel_event())
    for weight_path in weight_paths:
        current_result().add_output(weight_path, "reference_resource")
    logging.info(
        f"Installed the {name}: {cal_path.name} and {len(weight_paths)} curated trait files."
    )


def run_yleaf_reference(params: _DataOp, *, delete: bool = False) -> None:
    from wgsextract_cli.core.ref_library.resolver import library_roots
    from wgsextract_cli.ydna.yleaf_native import trees

    reflib = Path(resolve_reference_library(library_roots(params.ref).root))
    name = "Yleaf Y-DNA trees and tables"
    if delete:
        _delete(name, [reflib / "yleaf"])
        return
    builds = (params.build,) if params.build else trees.BUILDS
    for tree_id in trees.TREE_IDS:
        # Each build archive carries its regular and ancient marker panels.
        for build in builds:
            resolved = trees.ensure_tree(tree_id, build, reflib)
        current_result().add_output(resolved.tree_file, "reference_resource")
    logging.info(f"Installed {name}: {', '.join(trees.TREE_IDS)}")


def run_haplogrep_reference(params: _DataOp, *, delete: bool = False) -> None:
    from wgsextract_cli.core import haplogrep_trees

    reflib = Path(haplogrep_trees.reference_library_for(params.ref))
    name = "Haplogrep mtDNA trees"
    if delete:
        _delete(name, [reflib / "haplogrep3"])
        return
    for installed in haplogrep_trees.ensure_trees(haplogrep_trees.TREE_IDS, reflib):
        current_result().add_output(installed.path, "reference_resource")
    logging.info(f"Installed {name}: {', '.join(haplogrep_trees.TREE_IDS)}")


def run_gnomad_sv(params: _DataOp, *, delete: bool = False) -> None:
    reflib = _library(params.ref)
    source = params.effective_source()
    builds = [params.build] if params.build else ["hg38", "hg19"]
    catalogues = [cat for b in builds if (cat := gnomad_sv.catalogue(source, b))]
    if not catalogues:
        raise UsageError(
            f"gnomAD has no {source} SV catalogue for {params.build}; "
            "gnomAD-LR (--source lr) is GRCh38 only."
        )
    name = ", ".join(f"{c.label} ({c.build})" for c in catalogues)
    if delete:
        _delete(
            f"{name} tables",
            [p for c in catalogues for p in gnomad_sv.delete(reflib, c)],
        )
        return
    verify_dependencies(["bcftools", "bgzip", "tabix"])
    for cat in catalogues:
        logging.info(f"{cat.label}: {cat.licence}.")
        table = gnomad_sv.install(reflib, cat, cancel=cancel_event())
        current_result().add_output(table, "reference_resource")
    logging.info(f"Installed {name} in {gnomad_sv.folder(reflib)}")


def _delete(
    resource_name: str, paths: Sequence[Path], made_folders: Sequence[Path] = ()
) -> None:
    """Delete an installed resource; one that isn't installed is no error."""
    if library_removal.remove(paths, made_folders):
        human_output(f"Deleted {resource_name}.")
    else:
        human_output(f"No {resource_name} installed; nothing to delete.")


def run_imputation(params: _DataOp, *, delete: bool = False) -> None:
    from wgsextract_cli.core import imputation_panel

    imputation_panel.require_supported_platform()
    reflib = _library(params.ref)
    base = imputation_panel.folder(reflib)
    if delete:
        chroms = (
            imputation_panel.chromosomes(params.chromosomes)
            if params.chromosomes
            else list(imputation_panel.AUTOSOMES)
        )
        _delete(
            f"imputation panel ({', '.join(chroms)})",
            [base / c for c in chroms if (base / c).exists()],
            [base, base.parent],
        )
        return
    chroms = imputation_panel.chromosomes(params.chromosomes)
    verify_dependencies(["bcftools", "tabix", "GLIMPSE2_chunk",
                         "GLIMPSE2_split_reference", "GLIMPSE2_phase"])  # fmt: skip
    imputation_panel.check_disk(chroms, reflib)
    raw_threads = params.threads if isinstance(params, DataGetParams) else None
    threads = get_resource_threads(raw_threads)
    for chrom in chroms:
        path = imputation_panel.install_chromosome(
            chrom, reflib, int(threads), cancel=cancel_event()
        )
        current_result().add_output(path, "reference_resource")
        logging.info(f"Installed the {chrom} imputation panel in {path}")


def run_ybrowse(params: _DataOp, *, delete: bool = False) -> None:
    from wgsextract_cli.core.ybrowse import install_snapshot, require_allowed_paths

    library = Path(_library(params.ref))
    if delete:
        paths = library_removal.ybrowse_paths(str(library))
        require_allowed_paths([library / "ybrowse", *paths])
        _delete(
            "yBrowse snapshots",
            paths,
            [library / "ybrowse"],
        )
        return
    assert isinstance(params, DataGetParams)
    if params.chain and not params.grch37:
        raise UsageError("--chain applies only with --grch37.")
    if not params.grch37:
        verify_dependencies(["bgzip", "tabix"])
        installed = install_snapshot(library, params.snapshot)
        _record_ybrowse_snapshot(installed)
        logging.info("Installed sites-only GRCh38 yBrowse resource: %s", installed)
        return
    from wgsextract_cli.core import ybrowse_grch37

    verify_dependencies(["bgzip", "tabix", "bcftools", "samtools"])
    chain, provenance = ybrowse_grch37.lift_chain(library, params.chain)
    ref = params.ref if params.ref and params.ref.is_file() else None
    fasta = ybrowse_grch37.grch37_fasta(library, ref)
    if params.snapshot:
        installed = install_snapshot(library, params.snapshot)
        _record_ybrowse_snapshot(installed)
    derived = ybrowse_grch37.derive(library, fasta, chain, provenance)
    _record_ybrowse_snapshot(derived)
    logging.info(
        "Installed sites-only GRCh37 yBrowse resource, lifted with %s and checked "
        "against %s: %s",
        chain.name,
        fasta,
        derived,
    )


def _record_ybrowse_snapshot(path: Path) -> None:
    from wgsextract_cli.core.ybrowse import RESOURCE_FILES

    for name in ("manifest.json", *RESOURCE_FILES):
        current_result().add_output(path / name, "reference_resource")
    current_result().set_manifest_stem(path)


def run_gene_map(params: _DataOp, *, delete: bool = False) -> None:
    reflib = _library(params.ref)
    if delete:
        _delete_gene_maps(reflib)
    else:
        _download_gene_maps(reflib)


def _download_gene_maps(reflib: str) -> None:
    before = file_snapshot(reflib)
    if not download_gene_maps(reflib):
        raise WGSExtractError(LOG_MESSAGES["dl_genemap_failed"])
    record_changed_files(reflib, before, "reference_resource")
    human_output(LOG_MESSAGES["dl_genemap_success"])


def _delete_gene_maps(reflib: str) -> None:
    if not delete_gene_maps(reflib):
        raise WGSExtractError(LOG_MESSAGES["del_genemap_failed"])
    human_output(LOG_MESSAGES["del_genemap_success"])


def _run_downloader(
    reflib: str,
    resource_name: str,
    downloader: Callable[[str], bool],
    action: str = "download and indexing",
) -> None:
    if not Path(reflib).is_dir():
        logging.info("Creating a new reference library at %s.", reflib)
    logging.info("Starting %s %s...", resource_name, action)
    before = file_snapshot(reflib)
    if not downloader(reflib):
        raise WGSExtractError(f"{resource_name} setup failed.")
    record_changed_files(reflib, before, "reference_resource")
    logging.info("%s setup complete.", resource_name)


def run_clinvar(params: _DataOp, *, delete: bool = False) -> None:
    if delete:
        _delete_resource(_library(params.ref), "clinvar", "ClinVar")
        return
    _run_downloader(_library(params.ref), "ClinVar", download_clinvar)


def run_dbsnp(params: _DataOp, *, delete: bool = False) -> None:
    reflib = _library(params.ref)
    builds = (params.build,) if params.build else dbsnp.DBSNP_BUILDS
    label = f"dbSNP common rsIDs ({', '.join(builds)})"
    if delete:
        removed = library_removal.remove_dbsnp(reflib, builds)
        current_result().add_metrics(deleted=len(removed))
        if removed:
            human_output(f"Deleted {label} ({len(removed)} item(s)).")
        else:
            human_output(f"No {label} installed to delete.")
        return
    if not Path(reflib).is_dir():
        logging.info("Creating a new reference library at %s.", reflib)
    for path in dbsnp.install_dbsnp(reflib, builds, cancel_event=cancel_event()):
        current_result().add_output(path, "reference_resource")
    logging.info("Installed %s.", label)


def run_revel(params: _DataOp, *, delete: bool = False) -> None:
    if delete:
        _delete_resource(_library(params.ref), "revel", "REVEL")
        return
    _run_downloader(_library(params.ref), "REVEL", download_revel)


def run_phylop(params: _DataOp, *, delete: bool = False) -> None:
    build = params.effective_build("hg38")
    if delete:
        _delete_resource(_library(params.ref), "phylop", f"PhyloP {build}", build=build)
        return
    _run_downloader(
        _library(params.ref),
        f"PhyloP {build}",
        lambda lib: download_phylop(lib, build),
        "download",
    )


def run_gnomad(
    params: _DataOp, *, download: bool = False, delete: bool = False
) -> None:
    reflib = _library(params.ref)
    release = params.effective_release()
    if delete:
        _delete(
            f"gnomAD v{release} files",
            library_removal.gnomad_release_paths(reflib, release),
        )
        return
    if release == "4.1":
        raw_threads = params.threads if isinstance(params, DataGetParams) else None
        workers = int(raw_threads) if raw_threads else 6
        _run_downloader(
            reflib,
            "gnomAD v4.1",
            lambda lib: build_gnomad_af(
                lib, workers, cancel_event=cancel_event(), download=download
            ),
            "build",
        )
    elif download:
        verify_dependencies(["tabix"])
        _run_downloader(reflib, "gnomAD", download_gnomad)
    else:
        paths = [download_path(reflib, f"gnomad_{b}.vcf.bgz") for b in GNOMAD_URLS]
        missing = [
            str(p) for p in paths if not (p.is_file() and Path(f"{p}.tbi").is_file())
        ]
        if missing:
            raise WGSExtractError(
                f"gnomAD v2.1.1 VCF or index missing: {', '.join(missing)}. "
                "To install the public VCFs, run: wgsextract data get gnomad"
            )
        from wgsextract_cli.core.ref_library.download_manifest import (
            verify_indexed_download,
        )

        for path in paths:
            verify_indexed_download(path)
        logging.info("gnomAD v2.1.1 is already installed.")


def _delete_resource(
    reflib: str, key: str, resource_name: str, *, build: str | None = None
) -> None:
    _delete(
        f"{resource_name} files",
        library_removal.annotation_resource_paths(reflib, key, build=build),
    )


def run_spliceai(params: _DataOp, *, delete: bool = False) -> None:
    if delete:
        _delete_resource(_library(params.ref), "spliceai", "SpliceAI")
        return
    _run_downloader(_library(params.ref), "SpliceAI", download_spliceai)


def run_alphamissense(params: _DataOp, *, delete: bool = False) -> None:
    if delete:
        _delete_resource(_library(params.ref), "alphamissense", "AlphaMissense")
        return
    _run_downloader(_library(params.ref), "AlphaMissense", download_alphamissense)


def run_pharmgkb(params: _DataOp, *, delete: bool = False) -> None:
    reflib = _library(params.ref)
    if delete:
        if library_removal.remove_pharmgkb(reflib):
            human_output("Deleted PharmGKB.")
        else:
            human_output("No PharmGKB installed; nothing to delete.")
        return
    _run_downloader(reflib, "PharmGKB", download_pharmgkb, "download")


def run_cadd(params: _DataOp, *, delete: bool = False) -> None:
    build = params.effective_build("hg38")
    if delete:
        _delete_resource(_library(params.ref), "cadd", f"CADD {build}", build=build)
        return
    _run_downloader(
        _library(params.ref),
        f"CADD {build}",
        lambda lib: download_cadd(lib, build),
        "download",
    )


def run_gerp(params: _DataOp, *, delete: bool = False) -> None:
    build = params.effective_build("hg38")
    if delete:
        _delete_resource(_library(params.ref), "gerp", f"GERP {build}", build=build)
        return
    _run_downloader(
        _library(params.ref),
        f"GERP {build}",
        lambda lib: download_gerp(lib, build),
        "download",
    )


def _install_bootstrap_companions(reflib: str) -> None:
    """Install lightweight starter companions bundled with ``data get bootstrap``.

    Installs UCSC cytobands (hg38, hg19), RefSeq gene maps (hg38, hg19), and the
    Ancestral Roots reference pack (HGDP+1KG) when not already present locally.
    Individual network/offline failures log a warning rather than aborting an
    otherwise complete bootstrap so offline setups and tests remain resilient.
    """
    from wgsextract_cli.core.cytobands import cytoband_path, install_cytobands
    from wgsextract_cli.core.gene_map import are_gene_maps_installed
    from wgsextract_cli.core.network_policy import DownloadRequired

    cancel = cancel_event()
    lib_path = Path(reflib)

    for build in ("hg38", "hg19"):
        if cancel and cancel.is_set():
            return
        if cytoband_path(lib_path, build).is_file():
            continue
        try:
            install_cytobands(lib_path, build, download=True, cancel_event=cancel)
        except (DownloadRequired, WGSExtractError, OSError) as exc:
            logging.warning(
                "Could not install bootstrap cytobands (%s): %s", build, exc
            )

    if cancel and cancel.is_set():
        return
    if not are_gene_maps_installed(reflib):
        try:
            if not download_gene_maps(reflib):
                logging.warning("Could not install bootstrap gene maps.")
        except (DownloadRequired, WGSExtractError, OSError) as exc:
            logging.warning("Could not install bootstrap gene maps: %s", exc)

    if cancel and cancel.is_set():
        return
    if not ancestry_reference.installed(reflib):
        try:
            ancestry_reference.install(reflib, cancel=cancel)
            ancestry_reference.install_regions(reflib, cancel=cancel)
            ancestry_reference.install_painting(reflib, cancel=cancel)
            library_removal.remove(ancestry_reference.obsolete_paths(reflib))
        except (DownloadRequired, WGSExtractError, OSError) as exc:
            logging.warning(
                "Could not install bootstrap Ancestral Roots reference: %s", exc
            )

    if cancel and cancel.is_set():
        return
    from wgsextract_cli.core.aadr_resources import aadr_2m_path, aadr_ho_1240k_path

    if not (aadr_ho_1240k_path(reflib).is_file() and aadr_2m_path(reflib).is_file()):
        try:
            install_aadr_panels(reflib)
        except (DownloadRequired, WGSExtractError, OSError) as exc:
            logging.warning("Could not install bootstrap AADR panels: %s", exc)


def run_bootstrap(params: DataGetParams) -> None:
    from wgsextract_cli.core.config import save_config
    from wgsextract_cli.core.execution_context import current
    from wgsextract_cli.core.reference_processing import download_bootstrap

    should_save_reflib = params.save_config and not current().server_job
    reflib = _library(params.ref)

    logging.info("Starting reference library bootstrap...")
    before = file_snapshot(reflib)
    if not download_bootstrap(reflib, cancel_event=cancel_event()):
        raise WGSExtractError("Reference library bootstrap failed.")
    # Also install lightweight starter companions (cytobands, gene maps, and
    # Ancestral Roots reference). The AADR 2M panel stays an explicit 'data get aadr'.
    _install_bootstrap_companions(reflib)
    record_changed_files(reflib, before, "reference_resource")
    current_result().set_manifest_stem(Path(reflib, "bootstrap"))
    if should_save_reflib:
        save_config({"reference_library": reflib})
        logging.info(f"Saved reference library path to config.toml: {reflib}")
    logging.info(
        "Bootstrap complete. You can now install genomes via 'wgsextract ref get'."
    )


def run_microarray_targets(params: _DataOp, *, delete: bool = False) -> None:
    from wgsextract_cli.core.aadr_resources import aadr_2m_path, aadr_ho_1240k_path
    from wgsextract_cli.core.microarray.all_sites import all_sites_target
    from wgsextract_cli.core.ref_library.processing import (
        install_microarray_pack,
        microarray_pack_installed,
    )

    reflib = _library(params.ref)
    if delete:
        _remove_aadr(reflib, include_microarray=True)
        return
    if not microarray_pack_installed(reflib):
        if not install_microarray_pack(reflib, cancel_event=cancel_event()):
            raise WGSExtractError("Could not install microarray templates and targets.")
    if not (aadr_ho_1240k_path(reflib).is_file() and aadr_2m_path(reflib).is_file()):
        for installed in install_aadr_panels(reflib):
            current_result().add_output(installed, "reference_resource")
    for build in ("GRCh37", "GRCh38", "CHM13v2"):
        for prefixed in (True, False):
            target = all_sites_target(reflib, build, None, prefixed=prefixed)
            current_result().add_output(target, "reference_resource")
            current_result().add_output(target + ".tbi", "reference_resource")


def check_gnomad(params: DataCheckParams) -> None:
    reflib = _library(params.ref)
    release = params.effective_release()
    if release == "4.1":
        _run_downloader(
            reflib,
            "gnomAD v4.1",
            lambda lib: build_gnomad_af(
                lib, 6, cancel_event=cancel_event(), download=False
            ),
            "build",
        )
        return
    paths = [download_path(reflib, f"gnomad_{b}.vcf.bgz") for b in GNOMAD_URLS]
    missing = [
        str(p) for p in paths if not (p.is_file() and Path(f"{p}.tbi").is_file())
    ]
    if missing:
        raise WGSExtractError(
            f"gnomAD v2.1.1 VCF or index missing: {', '.join(missing)}. "
            "To install the public VCFs, run: wgsextract data get gnomad"
        )
    from wgsextract_cli.core.ref_library.download_manifest import (
        verify_indexed_download,
    )

    for path in paths:
        verify_indexed_download(path)
    logging.info("gnomAD v2.1.1 is already installed.")


def remove_library_dataset(params: DataRemoveParams) -> None:
    ds = params.dataset
    reflib = _library(params.ref)
    if ds == "aadr":
        run_aadr(params, delete=True)
    elif ds == "somalier":
        _delete(
            "somalier sites and 1000 Genomes sketches",
            [somalier_resources.folder(reflib)],
        )
    elif ds == "ancestry":
        _delete(
            "ancestry reference (HGDP+1KG)",
            [ancestry_reference.folder(reflib)],
        )
    elif ds == "pgs":
        run_pgs_reference(params, delete=True)
    elif ds == "yleaf":
        from wgsextract_cli.core.ref_library.resolver import library_roots

        yl_lib = Path(resolve_reference_library(library_roots(params.ref).root))
        _delete("Yleaf Y-DNA trees and tables", [yl_lib / "yleaf"])
    elif ds == "haplogrep":
        from wgsextract_cli.core import haplogrep_trees

        hg_lib = Path(haplogrep_trees.reference_library_for(params.ref))
        _delete("Haplogrep mtDNA trees", [hg_lib / "haplogrep3"])
    elif ds == "mitoleaf":
        from wgsextract_cli.core import mitoleaf

        if mitoleaf.remove_table(params.library()):
            human_output("Deleted mitoLEAF Table S4.")
        else:
            human_output("No mitoLEAF Table S4 installed; nothing to delete.")
    elif ds == "gnomad-sv":
        source = params.effective_source()
        builds = [params.build] if params.build else ["hg38", "hg19"]
        catalogues = [cat for b in builds if (cat := gnomad_sv.catalogue(source, b))]
        if not catalogues:
            raise UsageError(
                f"gnomAD has no {source} SV catalogue for {params.build}; "
                "gnomAD-LR (--source lr) is GRCh38 only."
            )
        name = ", ".join(f"{c.label} ({c.build})" for c in catalogues)
        _delete(
            f"{name} tables",
            [p for c in catalogues for p in gnomad_sv.delete(reflib, c)],
        )
    elif ds == "imputation":
        from wgsextract_cli.core import imputation_panel

        imputation_panel.require_supported_platform()
        base = imputation_panel.folder(reflib)
        chroms = (
            imputation_panel.chromosomes(params.chromosomes)
            if params.chromosomes
            else list(imputation_panel.AUTOSOMES)
        )
        _delete(
            f"imputation panel ({', '.join(chroms)})",
            [base / c for c in chroms if (base / c).exists()],
            [base, base.parent],
        )
    elif ds == "ybrowse":
        from wgsextract_cli.core.ybrowse import require_allowed_paths

        library = Path(reflib)
        paths = library_removal.ybrowse_paths(str(library))
        require_allowed_paths([library / "ybrowse", *paths])
        _delete("yBrowse snapshots", paths, [library / "ybrowse"])
    elif ds == "gene-map":
        _delete_gene_maps(reflib)
    elif ds == "clinvar":
        _delete_resource(reflib, "clinvar", "ClinVar")
    elif ds == "dbsnp":
        dbsnp_builds = (params.build,) if params.build else dbsnp.DBSNP_BUILDS
        label = f"dbSNP common rsIDs ({', '.join(dbsnp_builds)})"
        removed = library_removal.remove_dbsnp(reflib, dbsnp_builds)
        current_result().add_metrics(deleted=len(removed))
        if removed:
            human_output(f"Deleted {label} ({len(removed)} item(s)).")
        else:
            human_output(f"No {label} installed to delete.")
    elif ds == "revel":
        _delete_resource(reflib, "revel", "REVEL")
    elif ds == "phylop":
        build = params.effective_build("hg38")
        _delete_resource(reflib, "phylop", f"PhyloP {build}", build=build)
    elif ds == "gnomad":
        release = params.effective_release()
        _delete(
            f"gnomAD v{release} files",
            library_removal.gnomad_release_paths(reflib, release),
        )
    elif ds == "spliceai":
        _delete_resource(reflib, "spliceai", "SpliceAI")
    elif ds == "alphamissense":
        _delete_resource(reflib, "alphamissense", "AlphaMissense")
    elif ds == "pharmgkb":
        if library_removal.remove_pharmgkb(reflib):
            human_output("Deleted PharmGKB.")
        else:
            human_output("No PharmGKB installed; nothing to delete.")
    elif ds == "cadd":
        build = params.effective_build("hg38")
        _delete_resource(reflib, "cadd", f"CADD {build}", build=build)
    elif ds == "gerp":
        build = params.effective_build("hg38")
        _delete_resource(reflib, "gerp", f"GERP {build}", build=build)
    elif ds == "microarray-targets":
        run_microarray_targets(params, delete=True)
    else:
        raise UsageError(f"Dataset {ds!r} cannot be removed.")
