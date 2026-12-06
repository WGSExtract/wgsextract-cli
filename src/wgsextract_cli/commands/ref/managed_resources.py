"""Local inventory and targeted verification for reference library resources."""

from pathlib import Path
from typing import Any

from wgsextract_cli.core import dbsnp, mini_genome, read_scope, ybrowse, ybrowse_grch37
from wgsextract_cli.core.aadr_resources import aadr_2m_path, require_aadr_2m
from wgsextract_cli.core.cytobands import cytoband_path
from wgsextract_cli.core.gene_map import GeneMap, gene_map_path
from wgsextract_cli.core.microarray.targets import genome_wide_target_path
from wgsextract_cli.core.ref_library.download_manifest import manifest_path
from wgsextract_cli.core.utils import WGSExtractError, run_command

BUILDS = ("hg19", "hg38")


def _file(path: Path | None) -> bool:
    return path is not None and read_scope.may_follow(path) and path.is_file()


def _state(installed: bool, present: bool = False) -> str:
    return "installed" if installed else "unindexed" if present else "missing"


def managed_inventory(library: str) -> dict[str, dict[str, str]]:
    states = {}
    for build in BUILDS:
        marker_path = Path(genome_wide_target_path(library, build))
        marker = _file(marker_path)
        vcf = dbsnp.find_dbsnp_vcf(library, build)
        sqlite = dbsnp.find_dbsnp_sqlite(library, build)
        indexed = vcf is not None and any(
            _file(Path(f"{vcf}{ext}")) for ext in (".tbi", ".csi")
        )
        rsid = (
            sqlite is not None
            and _file(sqlite)
            and dbsnp.validate_rsid_sqlite(sqlite, build)
        )
        states[build] = {
            "gene-map": _state(_file(gene_map_path(library, build))),
            "dbsnp": _state(
                _file(vcf) and indexed and rsid, _file(vcf) or _file(sqlite)
            ),
            "cytobands": _state(_file(cytoband_path(library, build))),
            "microarray-targets": _state(
                marker and _file(Path(f"{marker_path}.tbi")), marker
            ),
        }
    for build in BUILDS:
        root = Path(library, "ybrowse", build)
        version = (
            ybrowse.current_version(root)
            if read_scope.may_follow(root / "current.json")
            else None
        )
        states[build]["ybrowse"] = _state(
            bool(version and _file(root / version / "manifest.json"))
        )
    states["shared"] = {"aadr": _state(_file(aadr_2m_path(library)))}
    return states


def test_genome_inventory(datasets: Path) -> dict[str, Any]:
    target = mini_genome.folder(datasets)
    if all(
        read_scope.may_follow(path)
        for path in (
            target / "genome-config.toml",
            Path(f"{mini_genome.archive(datasets)}.partial"),
        )
    ):
        return mini_genome.status(datasets)
    return {"path": str(target), "installed": False, "status": "unavailable"}


def verify_resource(library: str, kind: str, build: str) -> dict[str, str]:
    if kind == "aadr":
        path = aadr_2m_path(library)
        if not _file(path):
            raise WGSExtractError(
                "The AADR panel is missing or outside the library's allowed folders."
            )
        require_aadr_2m(library)
    elif kind == "ybrowse":
        ybrowse.require_allowed_paths(
            [Path(library, "ybrowse", "hg38", "current.json")]
        )
        if build == "hg19":
            ybrowse.require_allowed_paths(
                [Path(library, "ybrowse", "hg19", "current.json")]
            )
            ybrowse_grch37.installed_grch37(Path(library))
        else:
            ybrowse.installed_snapshot(Path(library))
    else:
        if managed_inventory(library)[build][kind] != "installed":
            raise WGSExtractError(f"{kind} ({build}) is missing or incomplete.")
        if kind == "gene-map":
            genes = GeneMap(library)
            found = gene_map_path(library, build)
            if not found or not read_scope.may_follow(manifest_path(found)):
                raise WGSExtractError(
                    "The gene map manifest is outside the allowed folders."
                )
            if not genes.load(build) or not genes.maps[build]:
                raise WGSExtractError(f"The {build} gene map is empty or unreadable.")
        if kind in {"dbsnp", "microarray-targets"}:
            target = (
                dbsnp.find_dbsnp_vcf(library, build)
                if kind == "dbsnp"
                else Path(genome_wide_target_path(library, build))
            )
            if not target or not read_scope.may_follow(target):
                raise WGSExtractError("The table is outside the allowed folders.")
            result = run_command(["tabix", "-l", str(target)], capture_output=True)
            if not result.stdout.strip():
                raise WGSExtractError(f"The {build} table index has no sequences.")
    return {"resource": kind, "build": build, "status": "verified"}
