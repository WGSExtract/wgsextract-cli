"""Local inventory and targeted verification for reference library resources."""

import stat
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from wgsextract_cli.core import (
    ancestry_reference,
    dbsnp,
    mini_genome,
    read_scope,
    ybrowse,
    ybrowse_grch37,
)
from wgsextract_cli.core.aadr_resources import aadr_2m_path, require_aadr_2m
from wgsextract_cli.core.bigwig_resources import open_bigwig, verify_library_bigwig
from wgsextract_cli.core.cytobands import cytoband_path
from wgsextract_cli.core.gene_map import GeneMap, gene_map_path
from wgsextract_cli.core.microarray.targets import genome_wide_target_path
from wgsextract_cli.core.ref_library.assets import first_existing_file
from wgsextract_cli.core.ref_library.download_manifest import (
    manifest_path,
    verify_if_recorded,
)
from wgsextract_cli.core.ref_library.layout import download_dirs
from wgsextract_cli.core.reference_processing import bootstrap_has_support_assets
from wgsextract_cli.core.utils import WGSExtractError, run_command

BUILDS = ("hg19", "hg38")
_ANNOTATION_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "clinvar": (".vcf.gz",),
    "gnomad": (".tsv.gz", ".vcf.bgz", ".vcf.gz"),
    "revel": (".tsv.gz",),
    "phylop": (".bw", ".tsv.gz"),
    "cadd": (".tsv.gz",),
    "gerp": (".bw",),
    "spliceai": (".vcf.gz", ".vcf.bgz"),
    "alphamissense": (".tsv.gz",),
    "pharmgkb": (".tsv.gz", ".vcf.gz"),
}
_PER_BUILD_ANNOTATIONS = frozenset({"cadd", "gerp", "phylop"})


def _file(path: Path | None) -> bool:
    return path is not None and read_scope.may_follow(path) and path.is_file()


def _file_bytes(path: Path | None) -> int:
    if path is None or not read_scope.may_follow(path):
        return 0
    try:
        info = path.stat()
        return info.st_size if stat.S_ISREG(info.st_mode) else 0
    except OSError:
        return 0


def _with_index_bytes(path: Path | None) -> int:
    if path is None:
        return 0
    return (
        _file_bytes(path)
        + _file_bytes(Path(f"{path}.tbi"))
        + _file_bytes(Path(f"{path}.csi"))
    )


def _annotation_file(
    library: str, key: str, build: str, *, stem: str | None = None
) -> Path | None:
    prefix = stem or key
    extensions = _ANNOTATION_EXTENSIONS[key]
    candidates = [
        *(
            str(Path(directory, f"{prefix}_{build}{extension}"))
            for extension in extensions
            for directory in download_dirs(library)
        ),
        *(str(Path(library, f"{prefix}_{build}{e}")) for e in extensions),
    ]
    found = first_existing_file(p for p in candidates if read_scope.may_follow(p))
    return Path(found) if found else None


def _dir_file_bytes(folder: Path) -> int:
    if not read_scope.may_follow(folder) or not folder.is_dir():
        return 0
    total = 0
    try:
        for entry in folder.iterdir():
            total += _file_bytes(entry)
    except OSError:
        return 0
    return total


def resource_disk_sizes(library: str) -> dict[str, int]:
    """On-disk byte sizes of installed reference data, respecting read_scope."""
    sizes: dict[str, int] = {}

    def record(key: str, total: int) -> None:
        if total > 0:
            sizes[key] = total

    record("gene-map", sum(_file_bytes(gene_map_path(library, b)) for b in BUILDS))
    for build in BUILDS:
        vcf = dbsnp.find_dbsnp_vcf(library, build)
        sqlite = dbsnp.find_dbsnp_sqlite(library, build)
        record(f"dbsnp-{build}", _with_index_bytes(vcf) + _file_bytes(sqlite))
        record(f"cytobands-{build}", _file_bytes(cytoband_path(library, build)))
    record(
        "microarray-targets",
        sum(
            _with_index_bytes(Path(genome_wide_target_path(library, b))) for b in BUILDS
        ),
    )
    record("aadr", _file_bytes(aadr_2m_path(library)))
    record("ancestry", _file_bytes(ancestry_reference.path(library)))
    ybrowse_total = 0
    for build in BUILDS:
        root = Path(library, "ybrowse", build)
        version = (
            ybrowse.current_version(root)
            if read_scope.may_follow(root / "current.json")
            else None
        )
        if version:
            ybrowse_total += _dir_file_bytes(root / version)
    record("ybrowse", ybrowse_total)
    for key in _ANNOTATION_EXTENSIONS:
        builds: Iterable[str] = ("hg38",) if key == "pharmgkb" else BUILDS
        total = 0
        for build in builds:
            primary = _annotation_file(library, key, build)
            build_bytes = _with_index_bytes(primary)
            if key == "cadd":
                build_bytes += _with_index_bytes(
                    _annotation_file(library, key, build, stem="cadd_indel")
                )
            if key in _PER_BUILD_ANNOTATIONS:
                record(f"{key}-{build}", build_bytes)
            total += build_bytes
        record(key, total)
    return sizes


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


def _verify_tabix(target: Path, label: str) -> None:
    if not read_scope.may_follow(target):
        raise WGSExtractError(f"{label} is outside the allowed folders.")
    if not any(_file(Path(f"{target}{ext}")) for ext in (".tbi", ".csi")):
        raise WGSExtractError(f"{label} is missing its tabix index.")
    manifest = manifest_path(target)
    if read_scope.may_follow(manifest):
        verify_if_recorded(target)
    result = run_command(["tabix", "-l", str(target)], capture_output=True)
    if not result.stdout.strip():
        raise WGSExtractError(f"{label} index has no sequences.")


def _verify_annotation(library: str, kind: str, build: str) -> None:
    if kind == "pharmgkb" and build != "hg38":
        raise WGSExtractError("PharmGKB is available for GRCh38 (hg38) only.")
    target = _annotation_file(library, kind, build)
    if not _file(target) or target is None:
        raise WGSExtractError(
            f"{kind} ({build}) is missing or outside the library's allowed folders."
        )
    if target.name.endswith(".bw"):
        manifest = manifest_path(target)
        if read_scope.may_follow(manifest):
            verify_if_recorded(target)
        verify_library_bigwig(str(target), kind)
        open_bigwig(str(target)).close()
        return
    _verify_tabix(target, f"{kind} ({build})")
    if kind == "cadd":
        indel = _annotation_file(library, kind, build, stem="cadd_indel")
        if _file(indel) and indel is not None:
            _verify_tabix(indel, f"cadd indel ({build})")


def verify_resource(library: str, kind: str, build: str) -> dict[str, str]:
    if kind == "aadr":
        path = aadr_2m_path(library)
        if not _file(path):
            raise WGSExtractError(
                "The AADR panel is missing or outside the library's allowed folders."
            )
        require_aadr_2m(library)
    elif kind == "ancestry":
        path = ancestry_reference.path(library)
        if not _file(path):
            raise WGSExtractError(
                "The ancestry reference is missing or outside the library's allowed folders."
            )
        ancestry_reference.load(library, fetch=False)
    elif kind == "bootstrap":
        if not bootstrap_has_support_assets(library):
            raise WGSExtractError("The reference library bootstrap is missing.")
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
    elif kind in _ANNOTATION_EXTENSIONS:
        _verify_annotation(library, kind, build)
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
