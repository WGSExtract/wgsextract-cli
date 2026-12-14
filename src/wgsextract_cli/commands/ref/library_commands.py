import argparse
import logging
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._ref_genomes import (
    RefLibraryDeleteParams,
    RefLibraryParams,
)
from wgsextract_cli.api._ref_resources import (
    RefAlphamissenseParams,
    RefCaddParams,
    RefClinvarParams,
    RefDbsnpParams,
    RefGerpParams,
    RefGnomadParams,
    RefPharmgkbParams,
    RefPhylopParams,
    RefRevelParams,
    RefSpliceaiParams,
    _Resource,
)
from wgsextract_cli.api._ref_ybrowse import RefYbrowseParams
from wgsextract_cli.api._runtime import cancel_event
from wgsextract_cli.api._specs.ref import (
    RefAadrParams,
    RefAncestryParams,
    RefBootstrapParams,
    RefGeneMapParams,
    RefGnomadSvParams,
    RefHaplogrepParams,
    RefImputationParams,
    RefMicroarrayTargetsParams,
    RefSomalierParams,
    RefYleafParams,
)
from wgsextract_cli.commands._messages.ref import LOG_MESSAGES
from wgsextract_cli.core import (
    ancestry_reference,
    dbsnp,
    gnomad_sv,
    read_scope,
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
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.download_progress import format_bytes
from wgsextract_cli.core.gene_map import (
    are_gene_maps_installed,
    delete_gene_maps,
    download_gene_maps,
)

# Module level so the per-command dependency scan sees the chain download
# that `ref bootstrap` and `ref aadr` make.
from wgsextract_cli.core.ref_library import removal as library_removal
from wgsextract_cli.core.ref_library.assets import (
    reference_genomes_dir,
    reference_library_of,
    resolve_reference_library,
)
from wgsextract_cli.core.ref_library.catalog import (
    get_available_genomes,
    get_genome_status,
)
from wgsextract_cli.core.ref_library.catalog import (
    library_mirrors as library_mirrors,
)
from wgsextract_cli.core.ref_library.layout import download_path
from wgsextract_cli.core.reference_processing import (
    download_and_process_genome,
    download_gnomad,
)
from wgsextract_cli.core.results import (
    MANIFEST_SUFFIX,
    current_result,
    file_snapshot,
    human_output,
    manifest_path_for,
    record_changed_files,
)
from wgsextract_cli.core.utils import UsageError, WGSExtractError, get_resource_threads

from .core_commands import (
    cmd_library_list,
)

_MENU_DOWNLOADS: dict[str, tuple[str, Callable[[str], bool]]] = {
    "C": ("ClinVar", download_clinvar),
    "R": ("REVEL", download_revel),
    "P": ("PhyloP GRCh38 (~9.9 GB)", download_phylop),
    "N": ("gnomAD", download_gnomad),
    "S": ("SpliceAI", download_spliceai),
    "A": ("AlphaMissense", download_alphamissense),
    "K": ("PharmGKB", download_pharmgkb),
    "D": ("CADD GRCh38 (~88 GB)", download_cadd),
    "E": ("GERP GRCh38 (~9.6 GB)", download_gerp),
    "F": (
        "gnomAD v4.1 frequencies GRCh38 (streams ~900 GB)",
        lambda reflib: build_gnomad_af(reflib, download=True),
    ),
}


def _library(ref: Path | None) -> str:
    return resolve_reference_library(reference_library_of(ref) if ref else None)


def run_aadr(params: RefAadrParams) -> None:
    from wgsextract_cli.core.aadr_resources import aadr_dir, aadr_install_lock_path
    from wgsextract_cli.core.file_lock import exclusive_lock

    reflib = _library(params.ref)
    if params.delete:
        paths = library_removal.aadr_paths(reflib)
        lock_path = aadr_install_lock_path(reflib)
        guard_path = lock_path.with_name(f"{lock_path.name}.guard")
        if (
            aadr_dir(reflib).exists()
            or guard_path.exists()
            or any(p.exists() or p.is_symlink() for p in paths)
        ):
            with exclusive_lock(lock_path):
                _delete(
                    "AADR SNP panels (HO, 1240K, 2M)",
                    paths,
                    [Path(reflib, "aadr")],
                )
        else:
            _delete(
                "AADR SNP panels (HO, 1240K, 2M)",
                paths,
                [Path(reflib, "aadr")],
            )
        return
    # The GRCh37_to_GRCh38 chain that places it on GRCh38 ships with the bootstrap.
    for installed in install_aadr_panels(reflib):
        current_result().add_output(installed, "reference_resource")
    logging.info(
        "Installed CC0 AADR v66.p1 SNP panels (HO, 1240K, 2M) in %s",
        Path(reflib, "aadr"),
    )


def run_somalier(params: RefSomalierParams) -> None:
    reflib = _library(params.ref)
    name = "somalier sites and 1000 Genomes sketches"
    if params.delete:
        _delete(name, [somalier_resources.folder(reflib)])
        return
    for path in somalier_resources.install(reflib, cancel=cancel_event()):
        current_result().add_output(path, "reference_resource")
    logging.info(f"Installed the {name} in {somalier_resources.folder(reflib)}")


def run_ancestry_reference(params: RefAncestryParams) -> None:
    reflib = _library(params.ref)
    name = "ancestry reference (HGDP+1KG)"
    if params.delete:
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


def run_yleaf_reference(params: RefYleafParams) -> None:
    from wgsextract_cli.core.ref_library.resolver import library_roots
    from wgsextract_cli.ydna.yleaf_native import trees

    reflib = Path(resolve_reference_library(library_roots(params.ref).root))
    name = "Yleaf Y-DNA trees and tables"
    if params.delete:
        _delete(name, [reflib / "yleaf"])
        return
    builds = (params.build,) if params.build else trees.BUILDS
    for tree_id in trees.TREE_IDS:
        # Each build archive carries its regular and ancient marker panels.
        for build in builds:
            resolved = trees.ensure_tree(tree_id, build, reflib)
        current_result().add_output(resolved.tree_file, "reference_resource")
    logging.info(f"Installed {name}: {', '.join(trees.TREE_IDS)}")


def run_haplogrep_reference(params: RefHaplogrepParams) -> None:
    from wgsextract_cli.core import haplogrep_trees

    reflib = Path(haplogrep_trees.reference_library_for(params.ref))
    name = "Haplogrep mtDNA trees"
    if params.delete:
        _delete(name, [reflib / "haplogrep3"])
        return
    for tree_id in haplogrep_trees.TREE_IDS:
        installed = haplogrep_trees.ensure_tree(tree_id, reflib)
        current_result().add_output(installed.path, "reference_resource")
    logging.info(f"Installed {name}: {', '.join(haplogrep_trees.TREE_IDS)}")


def run_gnomad_sv(params: RefGnomadSvParams) -> None:
    reflib = _library(params.ref)
    builds = [params.build] if params.build else ["hg38", "hg19"]
    catalogues = [cat for b in builds if (cat := gnomad_sv.catalogue(params.source, b))]
    if not catalogues:
        raise UsageError(
            f"gnomAD has no {params.source} SV catalogue for {params.build}; "
            "gnomAD-LR (--source lr) is GRCh38 only."
        )
    name = ", ".join(f"{c.label} ({c.build})" for c in catalogues)
    if params.delete:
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


def run_imputation(params: RefImputationParams) -> None:
    from wgsextract_cli.core import imputation_panel

    imputation_panel.require_supported_platform()
    reflib = _library(params.ref)
    base = imputation_panel.folder(reflib)
    if params.delete:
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
    threads = get_resource_threads(params.threads)
    for chrom in chroms:
        path = imputation_panel.install_chromosome(
            chrom, reflib, int(threads), cancel=cancel_event()
        )
        current_result().add_output(path, "reference_resource")
        logging.info(f"Installed the {chrom} imputation panel in {path}")


def run_ybrowse(params: RefYbrowseParams) -> None:
    from wgsextract_cli.core.ybrowse import install_snapshot, require_allowed_paths

    library = Path(_library(params.ref))
    if params.delete:
        paths = library_removal.ybrowse_paths(str(library))
        require_allowed_paths([library / "ybrowse", *paths])
        _delete(
            "yBrowse snapshots",
            paths,
            [library / "ybrowse"],
        )
        return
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


def _record_genome(final_path: str, before: dict[str, tuple[int, int]]) -> None:
    """The installed FASTA and the indexes and sidecars written beside it."""
    record_changed_files(Path(final_path).parent, before, "reference_sidecar")
    result = current_result()
    result.add_output(final_path, "reference")
    result.set_reference(final_path)
    name = manifest_path_for(final_path).name.removesuffix(MANIFEST_SUFFIX)
    result.set_manifest_stem(Path(final_path).parent / name)


_LIBRARY_DEPS = ["samtools", "bcftools", "tabix", "bgzip", "htsfile"]


def run_library(params: RefLibraryParams) -> None:
    """Install ``params.install`` from the first of its mirrors that works."""
    verify_dependencies(_LIBRARY_DEPS)
    log_dependency_info(_LIBRARY_DEPS)
    if not params.install:
        raise UsageError("--install is required.")
    _install_from_mirrors(library_mirrors(params.install), _library(params.ref))


def run_library_delete(params: RefLibraryDeleteParams) -> None:
    """Delete a catalog genome and what it left beside it in the genomes folder."""
    genome = _catalog_genome(str(params.genome))
    reflib = str(params.library())
    _delete_genome(genome, reflib, expected=params.expected)


def _catalog_genome(name: str) -> Mapping[str, str]:
    """The catalog genome a code (any case) or file name names."""
    for genome in get_available_genomes():
        if name.upper() == genome["code"].upper() or name == genome["final"]:
            return genome
    raise UsageError(
        f"{name!r} is not a catalog genome's code or file name; "
        "`wgsextract ref library --list` lists them."
    )


def _delete_genome(
    genome: Mapping[str, str], reflib: str, *, expected: str | None = None
) -> None:
    folder = Path(reference_genomes_dir(reflib))
    if not read_scope.may_follow(folder):
        raise WGSExtractError(
            f"{folder} leads outside the folders this server may use; not deleting there."
        )
    deleted = library_removal.remove_genome(
        folder, genome["final"], library=Path(reflib), expected=expected
    )
    freed = sum(deleted.values())
    current_result().set_details(
        {
            "library": reflib,
            "genomes_dir": str(folder),
            "code": genome["code"],
            "file": genome["final"],
            "deleted": [str(path) for path in deleted],
            "bytes_freed": freed,
        }
    )
    human_output(
        f"Deleted {genome['final']} ({len(deleted)} files, {format_bytes(freed)}) "
        f"from {folder}."
        if deleted
        else f"{genome['final']} isn't in {folder}; nothing to delete."
    )


def cmd_library(args: argparse.Namespace) -> None:
    """Interactive or non-interactive library manager."""
    modes = {
        "--list": args.list,
        "--install": getattr(args, "install", None),
        "--delete": getattr(args, "delete", None),
    }
    if len(chosen := [flag for flag, value in modes.items() if value]) > 1:
        raise UsageError(f"{' and '.join(chosen)} can't be used together.")
    if args.list:
        return cmd_library_list(args)
    if getattr(args, "remote_sizes", False):
        raise UsageError("--remote-sizes goes with --list.")
    if modes["--install"]:
        return _cli_library(args)
    if modes["--delete"]:
        return _cli_library_delete(args)

    verify_dependencies(_LIBRARY_DEPS)
    log_dependency_info(_LIBRARY_DEPS)
    genomes = get_available_genomes()
    reflib_dir = _library(args.ref)

    # Interactive menu
    print("\n" + "=" * 80)
    print("WGS Extract Reference Library Manager")
    print(f"Library Path: {reflib_dir}")
    print("=" * 80)
    print("Choose a genome or resource to download:")
    print(" 0) Exit")
    print(" G) Gene Map (GRCh37/GRCh38; delete prompt if installed)")
    for key, (name, _) in _MENU_DOWNLOADS.items():
        suffix = "" if key == "K" or "GRCh38" in name else " (GRCh37/GRCh38)"
        print(f" {key}) {name}{suffix}")

    for i, g in enumerate(genomes, 1):
        s = get_genome_status(g["final"], reflib_dir)
        status = {"installed": " [Installed]", "incomplete": " [Incomplete]"}.get(s, "")
        print(f" {i:2}) {g['label']}{status}")
    print("=" * 80)

    from wgsextract_cli.core._interruptible_pipe import Prompt

    try:
        with Prompt() as prompt:
            _choose_library_item(genomes, reflib_dir, prompt)
    except (ValueError, EOFError, KeyboardInterrupt):
        print("\nExiting library manager.")


def _choose_library_item(
    genomes: Sequence[dict[str, str]], reflib_dir: str, prompt: Callable[[str], str]
) -> None:
    choice = prompt("\nEnter choice (number or G): ").strip().upper()
    if not choice or choice == "0":
        print("Exiting library manager.")
        return

    if choice == "G":
        if are_gene_maps_installed(reflib_dir):
            confirm = prompt("Gene maps already installed. Delete? (y/n): ").lower()
            if confirm == "y":
                _delete_gene_maps(reflib_dir)
        else:
            _download_gene_maps(reflib_dir)
        return

    if choice in _MENU_DOWNLOADS:
        name, downloader = _MENU_DOWNLOADS[choice]
        _run_downloader(reflib_dir, name, downloader)
        return

    idx = int(choice) - 1
    if not 0 <= idx < len(genomes):
        print("Invalid choice.")
        return
    genome = genomes[idx]
    status = get_genome_status(genome["final"], reflib_dir)
    restart = False
    if status == "installed":
        print(f"\n{genome['final']} is already installed.")
        if prompt("Re-download anyway? [y/N]: ").strip().lower() != "y":
            return
        restart = True
    elif status == "incomplete":
        print(f"\n{genome['final']} is incomplete.")
        action = prompt("[R]esume, [D]elete, or [C]ancel? ").strip().lower()
        if action == "d":
            _delete_genome(genome, reflib_dir)
            return
        if action not in ("r", "resume"):
            return
    _install_genome(genome, reflib_dir, restart=restart)


def _install_from_mirrors(
    mirrors: Sequence[Mapping[str, str]], reflib_dir: str
) -> None:
    """Install from the first mirror that works, keeping each mirror's partial
    separate: its bytes may differ (NIH's hs38DH is uncompressed)."""
    for i, genome in enumerate(mirrors):
        if i:
            logging.warning(
                f"Trying the next mirror: {genome.get('description', genome['url'])}"
            )
        Path(reflib_dir).mkdir(parents=True, exist_ok=True)
        genomes_dir = reference_genomes_dir(reflib_dir)
        before = file_snapshot(Path(genomes_dir))
        if download_and_process_genome(genome, reflib_dir, restart=i > 0):
            _record_genome(str(Path(genomes_dir, genome["final"])), before)
            return
    tried = f" from any of its {len(mirrors)} mirrors" if len(mirrors) > 1 else ""
    raise WGSExtractError(f"Failed to install genome {mirrors[0]['final']}{tried}.")


def _install_genome(
    genome: Mapping[str, str], reflib_dir: str, restart: bool = False
) -> None:
    Path(reflib_dir).mkdir(parents=True, exist_ok=True)
    genomes_dir = reference_genomes_dir(reflib_dir)
    before = file_snapshot(Path(genomes_dir))
    if not download_and_process_genome(genome, reflib_dir, restart=restart):
        raise WGSExtractError(f"Failed to install genome {genome['final']}.")
    _record_genome(str(Path(genomes_dir, genome["final"])), before)


def run_gene_map(params: RefGeneMapParams) -> None:
    reflib = _library(params.ref)
    if params.delete:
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


def run_clinvar(params: RefClinvarParams) -> None:
    if params.delete:
        _delete_resource(_library(params.ref), "clinvar", "ClinVar")
        return
    _run_downloader(_library(params.ref), "ClinVar", download_clinvar)


def run_dbsnp(params: RefDbsnpParams) -> None:
    reflib = _library(params.ref)
    builds = (params.build,) if params.build else ("hg38", "hg19")
    label = f"dbSNP common rsIDs ({', '.join(builds)})"
    if params.delete:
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


def run_revel(params: RefRevelParams) -> None:
    if params.delete:
        _delete_resource(_library(params.ref), "revel", "REVEL")
        return
    _run_downloader(_library(params.ref), "REVEL", download_revel)


def run_phylop(params: RefPhylopParams) -> None:
    build = params.build
    if params.delete:
        _delete_resource(_library(params.ref), "phylop", f"PhyloP {build}", build=build)
        return
    _run_downloader(
        _library(params.ref),
        f"PhyloP {build}",
        lambda lib: download_phylop(lib, build),
        "download",
    )


def run_gnomad(params: RefGnomadParams) -> None:
    reflib = _library(params.ref)
    if params.delete:
        _delete(
            f"gnomAD v{params.release} files",
            library_removal.gnomad_release_paths(reflib, params.release),
        )
        return
    if params.release == "4.1":
        workers = int(params.threads) if params.threads else 6
        _run_downloader(
            reflib,
            "gnomAD v4.1",
            lambda lib: build_gnomad_af(
                lib, workers, cancel_event=cancel_event(), download=params.download
            ),
            "build",
        )
    elif params.download:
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
                "To install the public VCFs, run: wgsextract ref gnomad --download"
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


def run_spliceai(params: RefSpliceaiParams) -> None:
    if params.delete:
        _delete_resource(_library(params.ref), "spliceai", "SpliceAI")
        return
    _run_downloader(_library(params.ref), "SpliceAI", download_spliceai)


def run_alphamissense(params: RefAlphamissenseParams) -> None:
    if params.delete:
        _delete_resource(_library(params.ref), "alphamissense", "AlphaMissense")
        return
    _run_downloader(_library(params.ref), "AlphaMissense", download_alphamissense)


def run_pharmgkb(params: RefPharmgkbParams) -> None:
    reflib = _library(params.ref)
    if params.delete:
        if library_removal.remove_pharmgkb(reflib):
            human_output("Deleted PharmGKB.")
        else:
            human_output("No PharmGKB installed; nothing to delete.")
        return
    _run_downloader(reflib, "PharmGKB", download_pharmgkb, "download")


def run_cadd(params: RefCaddParams) -> None:
    build = params.build
    if params.delete:
        _delete_resource(_library(params.ref), "cadd", f"CADD {build}", build=build)
        return
    _run_downloader(
        _library(params.ref),
        f"CADD {build}",
        lambda lib: download_cadd(lib, build),
        "download",
    )


def run_gerp(params: RefGerpParams) -> None:
    build = params.build
    if params.delete:
        _delete_resource(_library(params.ref), "gerp", f"GERP {build}", build=build)
        return
    _run_downloader(
        _library(params.ref),
        f"GERP {build}",
        lambda lib: download_gerp(lib, build),
        "download",
    )


def run_bootstrap(params: RefBootstrapParams) -> None:
    from wgsextract_cli.core.config import save_config, settings
    from wgsextract_cli.core.execution_context import current
    from wgsextract_cli.core.reference_processing import download_bootstrap

    should_save_reflib = not current().server_job and not settings.get(
        "reference_library"
    )
    reflib = _library(params.ref)

    logging.info("Starting reference library bootstrap...")
    before = file_snapshot(reflib)
    if not download_bootstrap(reflib, cancel_event=cancel_event()):
        raise WGSExtractError("Reference library bootstrap failed.")
    # The bootstrap carries every liftOver chain. The AADR 2M panel is not part
    # of it: its server is slow, so it is an explicit 'ref aadr --install'.
    record_changed_files(reflib, before, "reference_resource")
    current_result().set_manifest_stem(Path(reflib, "bootstrap"))
    if should_save_reflib:
        save_config({"reference_library": reflib})
        logging.info(f"Saved reference library path to config.toml: {reflib}")
    logging.info(
        "Bootstrap complete. You can now install genomes via 'wgsextract ref library'."
    )


def run_microarray_targets(params: RefMicroarrayTargetsParams) -> None:
    from wgsextract_cli.core.microarray.all_sites import all_sites_target

    reflib = _library(params.ref)
    if params.delete:
        # Bootstrap v1 ships the targets; only ones older releases built go.
        _delete("microarray targets", library_removal.microarray_target_paths(reflib))
        return
    for build in ("GRCh37", "GRCh38", "CHM13v2"):
        for prefixed in (True, False):
            target = all_sites_target(reflib, build, None, prefixed=prefixed)
            current_result().add_output(target, "reference_resource")
            current_result().add_output(target + ".tbi", "reference_resource")


cmd_aadr = cli_handler(RefAadrParams, run_aadr)
cmd_ybrowse = cli_handler(RefYbrowseParams, run_ybrowse)
cmd_somalier = cli_handler(RefSomalierParams, run_somalier)
cmd_ancestry_reference = cli_handler(RefAncestryParams, run_ancestry_reference)
cmd_yleaf_reference = cli_handler(RefYleafParams, run_yleaf_reference)
cmd_haplogrep_reference = cli_handler(RefHaplogrepParams, run_haplogrep_reference)
cmd_gnomad_sv = cli_handler(RefGnomadSvParams, run_gnomad_sv)
cmd_imputation = cli_handler(RefImputationParams, run_imputation)
_cli_library = cli_handler(RefLibraryParams, run_library)
_cli_library_delete = cli_handler(RefLibraryDeleteParams, run_library_delete)
cmd_gene_map = cli_handler(RefGeneMapParams, run_gene_map)
cmd_bootstrap = cli_handler(RefBootstrapParams, run_bootstrap)
cmd_microarray_targets = cli_handler(RefMicroarrayTargetsParams, run_microarray_targets)
RESOURCE_COMMANDS: tuple[tuple[type[_Resource], Callable[..., None]], ...] = (
    (RefClinvarParams, run_clinvar),
    (RefDbsnpParams, run_dbsnp),
    (RefRevelParams, run_revel),
    (RefPhylopParams, run_phylop),
    (RefGnomadParams, run_gnomad),
    (RefSpliceaiParams, run_spliceai),
    (RefAlphamissenseParams, run_alphamissense),
    (RefPharmgkbParams, run_pharmgkb),
    (RefCaddParams, run_cadd),
    (RefGerpParams, run_gerp),
)
