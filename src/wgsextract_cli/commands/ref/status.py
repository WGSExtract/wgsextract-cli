import argparse
import contextlib
import json
import os
import re
from os import fspath
from pathlib import Path
from typing import Any

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._params import with_config_defaults
from wgsextract_cli.api._ref_genomes import RefStatusParams, resolve_mygenomes_library
from wgsextract_cli.api._specs.data import DataCheckParams, DataStatusParams
from wgsextract_cli.core import (
    acmg_data,
    ancestry_reference,
    bwa_mem2,
    dbsnp,
    gnomad_sv,
    gtex_data,
    read_scope,
    regulatory_data,
    sample_workspace,
    somalier_resources,
)
from wgsextract_cli.core.aadr_resources import (
    aadr_2m_path,
    aadr_dir,
    aadr_ho_1240k_path,
    aadr_installed,
    aadr_legacy_2m_path,
)
from wgsextract_cli.core.builds import display_build
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.constants import BOOTSTRAP_URL, BOOTSTRAP_VERSION
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.file_lock import held
from wgsextract_cli.core.gene_map import are_gene_maps_installed
from wgsextract_cli.core.mini_genome import status as test_genome_status
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.ref_library.assets import (
    build_hint,
    find_annotation_resource,
    find_annotation_vcf,
    first_existing_file,
    first_installed_ploidy_file,
    genome_asset_bytes,
    genome_index_locks,
    is_configured_reference,
    is_fasta_path,
    reference_dict_path,
    reference_genomes_dir,
)
from wgsextract_cli.core.ref_library.assets import (
    resolve_status_library as resolve_status_library,
)
from wgsextract_cli.core.ref_library.layout import download_dirs
from wgsextract_cli.core.ref_library.processing import bootstrap_installed_version
from wgsextract_cli.core.reference_processing import bootstrap_has_support_assets
from wgsextract_cli.core.reference_resolver import ReferenceLibrary
from wgsextract_cli.core.resource_mirrors import resources as mirror_catalog
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.utils import WGSExtractError

from .managed_resources import (
    GNOMAD_RELEASE_EXTENSIONS,
    managed_inventory,
    resource_disk_sizes,
    test_genome_inventory,
)

# Annotation data the ref commands download into <library>/ref, as
# (key, label, file extensions, builds): <key>_<build><ext>, tabix-indexed
# (bigWig files are self-indexed).
ANNOTATION_DATA = [
    ("clinvar", "ClinVar", (".vcf.gz",), ("hg19", "hg38")),
    ("gnomad", "gnomAD", (".tsv.gz", ".vcf.bgz", ".vcf.gz"), ("hg19", "hg38")),
    ("revel", "REVEL", (".tsv.gz",), ("hg19", "hg38")),
    ("phylop", "PhyloP", (".bw", ".tsv.gz"), ("hg19", "hg38")),
    ("cadd", "CADD", (".tsv.gz",), ("hg19", "hg38")),
    ("gerp", "GERP", (".bw",), ("hg19", "hg38")),
    ("spliceai", "SpliceAI", (".vcf.gz", ".vcf.bgz"), ("hg19", "hg38")),
    ("alphamissense", "AlphaMissense", (".tsv.gz",), ("hg19", "hg38")),
    ("pharmgkb", "PharmGKB", (".tsv.gz", ".vcf.gz"), ("hg38",)),
]


def run_status(params: RefStatusParams, values: bool = False) -> None:
    """``values``: print the CLI's compact JSON for GUI data sources."""
    status = build_ref_status(params)
    current_result().set_details(status)
    if params.inventory_only:
        return
    if values:
        human_output(json.dumps({"values": ref_status_values(status)}, sort_keys=True))
        return
    print_ref_status(status)


def build_data_status(params: DataStatusParams) -> dict[str, Any]:
    """Build status for managed annotation and analysis datasets."""
    ref_params = RefStatusParams(
        ref=params.ref,
        input=params.input,
        annotation_vcf=params.annotation_vcf,
        inventory_only=params.inventory_only,
    )
    status = build_ref_status(ref_params)
    if params.vep_cache is not None:
        reflib = status["referenceLibrary"]["path"]
        status["vepCache"] = _vep_cache_status(fspath(params.vep_cache), reflib)
    return status


def cmd_ref_status(args: argparse.Namespace) -> None:
    # Only an explicit --ref outranks config reference_library.
    if "ref" not in getattr(args, "_explicit_dests", set()):
        args.ref = None
    _cli_status(args)


def build_ref_status(params: RefStatusParams) -> dict[str, Any]:
    with sample_workspace.recording_paused():
        return _build_ref_status(params)


def _build_ref_status(params: RefStatusParams) -> dict[str, Any]:
    reflib = resolve_status_library(params.ref)
    if params.inventory_only:
        genomes_dir = Path(reference_genomes_dir(reflib))
        annotations_allowed = read_scope.may_follow(reflib)
        genomes_allowed = read_scope.may_follow(genomes_dir)
        available = annotations_allowed and Path(reflib).is_dir()
        genomes_exists = genomes_allowed and genomes_dir.is_dir()
        genomes_available = genomes_allowed and (
            genomes_exists
            or (
                available
                and genomes_dir == Path(reflib, "genomes")
                and not genomes_dir.exists()
            )
        )
        payload: dict[str, Any] = {
            "referenceLibrary": {
                "path": reflib,
                "exists": available,
                "allowed": annotations_allowed,
            },
            "referenceGenomeLibrary": {
                "path": str(genomes_dir),
                "exists": genomes_exists,
                "allowed": genomes_allowed,
                "available": genomes_available,
            },
            "annotations": _annotation_status(reflib) if available else {},
            "gnomadReleases": _gnomad_release_status(reflib) if available else {},
            "managedResources": managed_inventory(reflib) if available else {},
            "resourceSizes": resource_disk_sizes(reflib) if available else {},
            "bootstrap": _bootstrap_status(reflib) if available else {},
            "testGenome": test_genome_inventory(
                Path(resolve_mygenomes_library(params.mygenomes_library))
            ),
            "genomes": _genome_status(reflib) if genomes_available else [],
            "vepCache": _vep_cache_status(settings.get("vep_cache_directory"), reflib)
            if available
            else {"versions": []},
        }
        if available:
            payload["ancestry"] = _ancestry_status(reflib)
        return payload
    datasets = resolve_mygenomes_library(params.mygenomes_library)
    input_path = fspath(params.input) if params.input else None
    annotation_vcf = fspath(params.annotation_vcf) if params.annotation_vcf else ""
    lib = ReferenceLibrary(reflib, input_path=input_path)
    build = build_hint(lib.build, input_path, reflib)
    annotation_file = lib.ref_vcf_tab or find_annotation_vcf(reflib, build)
    spliceai_file = lib.spliceai_vcf or find_annotation_resource(
        reflib, "spliceai", build, [".vcf.gz", ".vcf.bgz"]
    )
    alphamissense_file = lib.alphamissense_vcf or find_annotation_resource(
        reflib, "alphamissense", build, [".tsv.gz", ".vcf.gz", ".vcf.bgz"]
    )
    pharmgkb_file = lib.pharmgkb_vcf or find_annotation_resource(
        reflib, "pharmgkb", build, [".vcf.gz", ".vcf.bgz", ".tsv.gz"]
    )
    annotation_argument = annotation_vcf or annotation_file
    test_genome = test_genome_status(Path(datasets))
    aadr_ho_file = aadr_ho_1240k_path(reflib)
    aadr_2m_file = (
        aadr_2m_path(reflib)
        if aadr_2m_path(reflib).is_file() or not aadr_legacy_2m_path(reflib).is_file()
        else aadr_legacy_2m_path(reflib)
    )
    aadr = {
        "installed": aadr_installed(reflib),
        "file": str(aadr_dir(reflib)),
        "files": [str(aadr_ho_file), str(aadr_2m_file)],
    }
    screen = regulatory_data.path(reflib)
    gtex_params = with_config_defaults(
        DataCheckParams(dataset="gtex", ref=params.ref), only={"ref"}
    )
    gtex = gtex_data.path(
        str(gtex_params.library())
        if gtex_params.ref is None or read_scope.may_follow(gtex_params.ref)
        else reflib
    )

    return {
        "referenceLibrary": {
            "path": reflib,
            "exists": Path(reflib).is_dir(),
        },
        "referenceGenomeLibrary": {
            "path": reference_genomes_dir(reflib),
            "exists": Path(reference_genomes_dir(reflib)).is_dir(),
        },
        "mygenomesLibrary": {
            "path": datasets,
            "exists": Path(datasets).is_dir(),
        },
        "build": build,
        # The AADR 2M panel is an optional download, not part of the bootstrap.
        "bootstrap": _bootstrap_status(reflib),
        "aadr": aadr,
        "somalier": {
            "installed": somalier_resources.installed(reflib),
            "file": str(somalier_resources.folder(reflib)),
        },
        "ancestry": _ancestry_status(reflib),
        "yleaf": _yleaf_status(reflib),
        "haplogrep": _haplogrep_status(reflib),
        "mitoleaf": _mitoleaf_status(reflib),
        "gnomadSv": {
            f"{source}_{build}": gnomad_sv.installed(reflib, source, build)
            for source, build in gnomad_sv.CATALOGUES
        },
        "regulatory": {
            "installed": regulatory_data.provenance(screen) is not None,
            "file": str(screen),
        },
        "gtex": {"installed": gtex_data.installed(gtex), "file": str(gtex)},
        "ybrowse": _ybrowse_status(reflib),
        "ybrowseGrch37": _ybrowse_status(reflib, "hg19"),
        "geneMap": {
            "installed": are_gene_maps_installed(reflib),
        },
        "dbsnp": dbsnp.dbsnp_status(reflib),
        "annotationVcf": {
            "installed": bool(annotation_file),
            "file": annotation_file,
            "argument": annotation_argument,
            "ready": bool(annotation_argument),
        },
        "spliceai": {
            "installed": bool(spliceai_file),
            "file": spliceai_file,
        },
        "alphamissense": {
            "installed": bool(alphamissense_file),
            "file": alphamissense_file,
        },
        "pharmgkb": {
            "installed": bool(pharmgkb_file),
            "file": pharmgkb_file,
        },
        "annotations": _annotation_status(reflib),
        "acmgData": _acmg_status(reflib),
        "vepCache": _vep_cache_status(lib.vep_cache, reflib),
        "pharmcat": _pharmcat_status(reflib),
        "genomes": _genome_status(reflib),
        "ploidy": _ploidy_status(reflib),
        "mappabilityMaps": _mappability_map_status(reflib),
        "testGenome": test_genome,
    }


def _ancestry_status(reflib: str) -> dict[str, Any]:
    path = ancestry_reference.path(reflib)
    regions = ancestry_reference.regions_path(reflib)
    painting = ancestry_reference.painting_path(reflib)
    return {
        "installed": read_scope.may_follow(path)
        and ancestry_reference.installed(reflib),
        "file": str(path),
        # The optional regional view (#2349), installed beside the base file.
        "regions": {
            "installed": read_scope.may_follow(regions)
            and ancestry_reference.regions_installed(reflib),
            "file": str(regions),
        },
        # The chromosome painting reference (#2353), which --paint needs.
        "painting": {
            "installed": read_scope.may_follow(painting)
            and ancestry_reference.painting_installed(reflib),
            "file": str(painting),
        },
    }


def _cached_files(root: Path, files: dict[str, Any]) -> bool:
    for name, meta in files.items():
        path = root / name
        try:
            if (
                not read_scope.may_follow(path)
                or not path.is_file()
                or path.is_symlink()
                or path.stat().st_size != meta["size"]
            ):
                return False
        except OSError:
            return False
    return True


def _yleaf_status(reflib: str) -> dict[str, Any]:
    """``installed`` once every built-in tree is ready for every build, as
    ``data get yleaf`` leaves it; ``installedTrees`` lists the trees
    ready for at least one build."""
    from wgsextract_cli.ydna.yleaf_native import trees

    base = Path(reflib)
    installed_trees: list[str] = []
    complete = True
    for tree_id in trees.TREE_IDS:
        ready = [
            build
            for build in trees.BUILDS
            if all(
                trees.asset_cached(asset)
                for asset in trees.tree_download_assets(tree_id, build, base)
            )
        ]
        if ready:
            installed_trees.append(tree_id)
        complete = complete and len(ready) == len(trees.BUILDS)
    return {
        "installed": complete,
        "installedTrees": installed_trees,
        "file": str(base / "yleaf"),
    }


def _mitoleaf_status(reflib: str) -> dict[str, Any]:
    from wgsextract_cli.core import mitoleaf

    path = mitoleaf.table_path(Path(reflib))
    return {
        "installed": _cached_files(path.parent, {path.name: {"size": mitoleaf.SIZE}}),
        "file": str(path),
        "version": mitoleaf.VERSION,
    }


def _haplogrep_status(reflib: str) -> dict[str, Any]:
    """``installed`` once every pinned tree is, as ``data get haplogrep``
    leaves it; ``installedTrees`` lists those present."""
    from wgsextract_cli.core import haplogrep_trees

    base = Path(reflib)
    installed_trees = [
        tree_id
        for tree_id in haplogrep_trees.TREE_IDS
        if _cached_files(
            haplogrep_trees.tree_location(tree_id, base).path.parent,
            haplogrep_trees.MANIFEST["trees"][tree_id]["files"],
        )
    ]
    return {
        "installed": len(installed_trees) == len(haplogrep_trees.TREE_IDS),
        "installedTrees": installed_trees,
        "file": str(base / "haplogrep3"),
    }


def _bootstrap_status(reflib: str) -> dict[str, Any]:
    installed = bootstrap_has_support_assets(reflib)
    version = bootstrap_installed_version(reflib) if installed else None
    release = mirror_catalog().get(BOOTSTRAP_URL, {})
    return {
        "installed": installed,
        "installedVersion": version,
        "availableVersion": BOOTSTRAP_VERSION,
        "downloadBytes": release.get("upstream_size_at_audit"),
        "updateAvailable": version is not None
        and tuple(map(int, version.split(".")))
        < tuple(map(int, BOOTSTRAP_VERSION.split("."))),
    }


def ref_status_values(status: dict[str, Any]) -> dict[str, str]:
    return {
        "library.geneMapInstalled": _json_bool(status["geneMap"]["installed"]),
        "library.dbsnpInstalled": _json_bool(
            any(entry["installed"] for entry in status["dbsnp"].values())
        ),
        "library.dbsnpHg19Installed": _json_bool(status["dbsnp"]["hg19"]["installed"]),
        "library.dbsnpHg38Installed": _json_bool(status["dbsnp"]["hg38"]["installed"]),
        "library.isBootstrapped": _json_bool(status["bootstrap"]["installed"]),
        "library.annotationVcfInstalled": _json_bool(
            status["annotationVcf"]["installed"]
        ),
        "library.annotationVcfFile": status["annotationVcf"]["file"],
        "library.annotationVcfArgument": status["annotationVcf"]["argument"],
        "library.annotationVcfReady": _json_bool(status["annotationVcf"]["ready"]),
        "library.spliceaiInstalled": _json_bool(status["spliceai"]["installed"]),
        "library.spliceaiFile": status["spliceai"]["file"],
        "library.alphamissenseInstalled": _json_bool(
            status["alphamissense"]["installed"]
        ),
        "library.alphamissenseFile": status["alphamissense"]["file"],
        "library.pharmgkbInstalled": _json_bool(status["pharmgkb"]["installed"]),
        "library.pharmgkbFile": status["pharmgkb"]["file"],
        "library.aadrInstalled": _json_bool(status["aadr"]["installed"]),
        "library.somalierInstalled": _json_bool(status["somalier"]["installed"]),
        "library.ancestryInstalled": _json_bool(status["ancestry"]["installed"]),
        "library.ancestryRegionsInstalled": _json_bool(
            status["ancestry"]["regions"]["installed"]
        ),
        "library.yleafInstalled": _json_bool(status["yleaf"]["installed"]),
        "library.haplogrepInstalled": _json_bool(status["haplogrep"]["installed"]),
        "library.regulatoryInstalled": _json_bool(status["regulatory"]["installed"]),
        "library.gtexInstalled": _json_bool(status["gtex"]["installed"]),
        **{
            f"library.gnomadSv_{key}Installed": _json_bool(value)
            for key, value in status["gnomadSv"].items()
        },
        "library.ybrowseInstalled": _json_bool(status["ybrowse"]["installed"]),
        "library.ybrowseGrch37Installed": _json_bool(
            status["ybrowseGrch37"]["installed"]
        ),
        **{
            f"library.{key}Installed": _json_bool(
                any(entry["installed"] for entry in builds.values())
            )
            for key, builds in status["annotations"].items()
            if key not in ("spliceai", "alphamissense", "pharmgkb")
        },
        "library.acmgDataInstalled": _json_bool(status["acmgData"]["installed"]),
        "library.vepCacheInstalled": _json_bool(bool(status["vepCache"]["versions"])),
        "library.pharmcatInstalled": _json_bool(status["pharmcat"]["installed"]),
        "library.testGenomeInstalled": _json_bool(status["testGenome"]["installed"]),
        "library.testGenomeStatus": status["testGenome"]["status"],
        "library.testGenomePath": status["testGenome"]["path"],
    }


def print_ref_status(status: dict[str, Any]) -> None:
    library = status["referenceLibrary"]
    human_output(f"Reference library: {library['path']}")
    if not library["exists"]:
        human_output(
            "  (this folder does not exist; set reference_library or pass --ref)"
        )
    human_output(f"Bootstrap assets: {_status_label(status['bootstrap']['installed'])}")
    human_output(f"Gene maps: {_status_label(status['geneMap']['installed'])}")
    dbsnp_builds = [
        display_build(b) or b
        for b, entry in status["dbsnp"].items()
        if entry["installed"]
    ]
    human_output(f"dbSNP common rsIDs: {', '.join(dbsnp_builds) or 'not installed'}")
    human_output(f"AADR panels (HO/1240K/2M): {_path_status(status['aadr'])}")
    human_output(f"somalier sites/1KG: {_path_status(status['somalier'])}")
    human_output(f"Ancestry reference: {_path_status(status['ancestry'])}")
    human_output(f"Ancestry regions: {_path_status(status['ancestry']['regions'])}")
    human_output(
        f"Yleaf Y-DNA tables: {', '.join(status['yleaf']['installedTrees']) or 'not installed'}"
    )
    human_output(
        f"Haplogrep mito trees: {', '.join(status['haplogrep']['installedTrees']) or 'not installed'}"
    )
    human_output(f"mitoLEAF Table S4: {_path_status(status['mitoleaf'])}")
    sv_tables = [
        f"{k.rsplit('_', 1)[0]} ({display_build(k.rsplit('_', 1)[1]) or k.rsplit('_', 1)[1]})"
        if "_" in k
        else k
        for k, v in status["gnomadSv"].items()
        if v
    ]
    human_output(f"gnomAD SV tables: {', '.join(sv_tables) or 'not installed'}")
    human_output(f"SCREEN cCRE Registry v4: {_path_status(status['regulatory'])}")
    human_output(f"{gtex_data.LABEL}: {_path_status(status['gtex'])}")
    human_output(f"yBrowse GRCh38: {_path_status(status['ybrowse'])}")
    human_output(f"yBrowse GRCh37 (lifted): {_path_status(status['ybrowseGrch37'])}")
    human_output(f"Microarray targets: {_path_status(status['annotationVcf'])}")
    human_output(f"Test genome: {status['testGenome']['status']}")
    human_output()
    human_output(f"{'Annotation data':<16}{'GRCh37':<14}GRCh38")
    labels = {key: label for key, label, _exts, _builds in ANNOTATION_DATA}
    for key, builds in status["annotations"].items():
        cells = [
            _annotation_label(builds[build]) if build in builds else "-"
            for build in ("hg19", "hg38")
        ]
        human_output(f"  {labels[key]:<14}{cells[0]:<14}{cells[1]}")
    acmg = status["acmgData"]
    human_output(
        "ACMG data (health acmg): "
        + (
            f"installed for {_chromosome_span(acmg['chromosomes'])}"
            + (
                ", gnomAD and SpliceAI read per run"
                if acmg["siteData"] == "per-run"
                else ""
            )
            + f" ({acmg['folder']})"
            if acmg["installed"]
            else f"unusable: {acmg['problem']}"
            if acmg.get("problem")
            else "not installed ('wgsextract data get acmg-data')"
        )
    )
    if "repeatMasker" in acmg:
        human_output(
            "  RepeatMasker (BP3): "
            + ("built" if acmg["repeatMasker"] else "not built")
        )
        tracks = ", ".join(acmg["gnomadRegionTracks"]) or "none"
        flagged = _chromosome_span(acmg["gnomadRegionFlagChromosomes"])
        human_output(
            f"  gnomAD region tracks: {tracks}; flagged library coverage: {flagged}"
        )
    vep = status["vepCache"]
    versions = ", ".join(vep["versions"]) or "missing"
    human_output(
        f"\nVEP cache: {versions}" + (f" ({vep['path']})" if vep["versions"] else "")
    )
    pharmcat = status["pharmcat"]
    human_output(
        f"PharmCAT: {pharmcat['version']} ({pharmcat['path']})"
        if pharmcat["installed"]
        else "PharmCAT: missing"
    )
    human_output("\nGenomes:" if status["genomes"] else "\nGenomes: none")
    width = max((len(genome["name"]) for genome in status["genomes"]), default=0) + 2
    for genome in status["genomes"]:
        aligners = [
            name
            for name, key in (("bwa", "bwaIndex"), ("bwa-mem2", "bwaMem2Index"))
            if genome[key]
        ]
        if genome["bwaMem3Index"] and not genome["bwaMem2Index"]:
            aligners.append("bwa-mem3 and wgse-bwa-mem2 0.5.0+; bwa-mem2 needs .0123")
        ready = (
            f"aligner index ({', '.join(aligners)})"
            if aligners
            else "FASTA index"
            if genome["faiIndex"]
            else "not indexed"
        )
        human_output(f"  {genome['name']:<{width}}{ready}")


def _annotation_label(entry: dict[str, Any]) -> str:
    if entry["installed"]:
        return "installed"
    return "not indexed" if entry["file"] else "missing"


def _annotation_status(reflib: str) -> dict[str, dict[str, dict[str, Any]]]:
    return {
        key: {
            build: _annotation_build_status(reflib, key, build, extensions)
            for build in builds
        }
        for key, _label, extensions, builds in ANNOTATION_DATA
    }


def _gnomad_release_status(reflib: str) -> dict[str, dict[str, dict[str, Any]]]:
    """gnomAD state per release: 2.1.1 VCFs, or the v4.1 table (hg38 only)."""
    return {
        release: {
            build: _annotation_build_status(reflib, "gnomad", build, extensions)
            for build in (("hg38",) if release == "4.1" else ("hg19", "hg38"))
        }
        for release, extensions in GNOMAD_RELEASE_EXTENSIONS.items()
    }


def _annotation_build_status(
    reflib: str, key: str, build: str, extensions: tuple[str, ...]
) -> dict[str, Any]:
    # downloads/ and ref/ as one place, ranked by extension, then the root.
    candidates = [
        *(
            str(Path(directory, f"{key}_{build}{extension}"))
            for extension in extensions
            for directory in download_dirs(reflib)
        ),
        *(str(Path(reflib, f"{key}_{build}{e}")) for e in extensions),
    ]
    path = first_existing_file(p for p in candidates if read_scope.may_follow(p))
    # bigWig files carry their own index; the rest need a tabix sidecar.
    indexed = bool(path) and (
        path.endswith(".bw")
        or any(
            read_scope.may_follow(path + index) and Path(path + index).is_file()
            for index in (".tbi", ".csi")
        )
    )
    return {"file": path, "installed": indexed}


def _acmg_status(reflib: str) -> dict[str, Any]:
    configured = settings.get("acmg_sa_dir")
    sa_dir = (
        expand_path(configured)
        if isinstance(configured, str) and configured
        else str(acmg_data.default_sa_dir(reflib))
    )
    try:
        return acmg_data.installed(sa_dir)
    except OnlineOnlyError:
        raise
    except (
        WGSExtractError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
    ) as e:
        # An unreadable or damaged acmg_data.json is a finding, not a crash.
        return {
            "installed": False,
            "folder": sa_dir,
            "gff3": "",
            "chromosomes": [],
            "releases": {},
            "problem": str(e),
        }


def _chromosome_span(chromosomes: list[str]) -> str:
    if chromosomes == list(acmg_data.CHROMOSOMES):
        return "all chromosomes"
    return ", ".join(chromosomes) or "no chromosome"


def _ybrowse_status(reflib: str, build: str = "hg38") -> dict[str, Any]:
    """The snapshot ``current.json`` points at, unverified (``data get ybrowse``
    and the commands that read it check its hashes)."""
    from wgsextract_cli.core.ybrowse import current_version

    root = Path(reflib, "ybrowse", build)
    version = current_version(root, guard_reads=True)
    if version and (root / version / "manifest.json").is_file():
        return {"installed": True, "file": str(root / version)}
    return {"installed": False, "file": ""}


def _vep_cache_status(cache: str | None, reflib: str) -> dict[str, Any]:
    from wgsextract_cli.core.vep_engines import configured_engine

    path = cache or str(Path(reflib, "vep"))
    # The cache of the engine `annotate vep`, `verify` and `delete` would use.
    engine = configured_engine([Path(path)], to_run=False)
    species = str(Path(engine.cache_root(Path(path)), "homo_sapiens"))
    states = {}
    if read_scope.may_follow(species) and Path(species).is_dir():
        for version in sorted(Path(species).iterdir()):
            if not read_scope.may_follow(version) or not version.is_dir():
                continue
            metadata = version / (
                "info.json" if engine.name == "vep-rs" else "info.txt"
            )
            ready = read_scope.may_follow(metadata) and metadata.is_file()
            states[version.name] = "installed" if ready else "unindexed"
    return {
        "path": path,
        "engine": engine.name,
        "versions": list(states),
        "states": states,
    }


def _pharmcat_status(reflib: str) -> dict[str, Any]:
    from wgsextract_cli.core.pharmcat_resources import PIPELINE_FILES

    path = str(settings.get("pharmcat_directory") or str(Path(reflib, "pharmcat")))
    installed = all(Path(path, n).is_file() for n in PIPELINE_FILES)
    version = ""
    if installed:
        common = str(Path(path, "pcat", "common.py"))
        with contextlib.suppress(OSError):
            with open(common, encoding="utf-8") as f:
                match = re.search(r"PHARMCAT_VERSION = '([^']+)'", f.read())
            version = match.group(1) if match else ""
    return {"installed": installed, "path": path, "version": version or "installed"}


def _genome_status(reflib: str) -> list[dict[str, Any]]:
    genomes_dir = reference_genomes_dir(reflib)
    if not read_scope.may_follow(genomes_dir) or not Path(genomes_dir).is_dir():
        return []
    genomes = []
    for name in sorted(os.listdir(genomes_dir)):
        path = str(Path(genomes_dir, name))
        if (
            not is_fasta_path(name)
            or not read_scope.may_follow(path)
            or not Path(path).is_file()
        ):
            continue
        genomes.append(
            {
                "name": name,
                "path": path,
                "sizeBytes": genome_asset_bytes(Path(path)),
                "configured": is_configured_reference(
                    Path(path), settings.get("reference_fasta"), include_dictionary=True
                ),
                "indexing": any(
                    _index_build_active(lock) for lock in genome_index_locks(Path(path))
                ),
                "faiIndex": _local_index_file(path + ".fai"),
                "gziIndex": _local_index_file(path + ".gzi"),
                "dictionary": _local_index_file(reference_dict_path(path)),
                "bwaIndex": all(
                    _local_index_file(path + ext)
                    for ext in (".amb", ".ann", ".bwt", ".pac", ".sa")
                ),
                "bwaMem2Index": bwa_mem2.has_index(path),
                # bwa-mem2's index without its .0123 file, which bwa-mem3 and
                # wgse-bwa-mem2 0.5.0 and later map with.
                "bwaMem3Index": bwa_mem2.has_bwa_mem3_index(path),
            }
        )
    return genomes


def _local_index_file(path: str) -> bool:
    return read_scope.may_follow(path) and Path(path).is_file()


def _index_build_active(lock: Path) -> bool:
    # A status snapshot can race with the builder releasing its lock.
    try:
        return read_scope.may_follow(lock) and held(str(lock))
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _ploidy_status(reflib: str) -> dict[str, Any]:
    files = {
        "hg19": first_installed_ploidy_file(
            [
                str(Path(reflib, "ploidy_hg19.txt")),
                *(str(Path(d, "ploidy_hg19.txt")) for d in download_dirs(reflib)),
                str(Path(reflib, "microarray", "ploidy_hg19.txt")),
            ]
        ),
        "hg38": first_installed_ploidy_file(
            [
                str(Path(reflib, "ploidy_hg38.txt")),
                *(str(Path(d, "ploidy_hg38.txt")) for d in download_dirs(reflib)),
                str(Path(reflib, "microarray", "ploidy_hg38.txt")),
            ]
        ),
    }
    return {
        "installed": all(files.values()),
        "files": files,
    }


def _mappability_map_status(reflib: str) -> dict[str, Any]:
    from wgsextract_cli.core.constants import MAPPABILITY_MAP_FILES

    maps_dir = str(Path(reflib, "maps"))
    files = {
        file_name: str(Path(maps_dir, file_name)) for file_name in MAPPABILITY_MAP_FILES
    }
    return {
        "installed": all(Path(path).is_file() for path in files.values()),
        "files": files,
    }


def _path_status(status: dict[str, Any]) -> str:
    if status["installed"]:
        return f"installed ({status['file']})"
    return "missing"


def _status_label(installed: bool) -> str:
    return "installed" if installed else "missing"


def _json_bool(value: bool) -> str:
    return "true" if value else "false"


_cli_status = cli_handler(RefStatusParams, run_status, values="values")
