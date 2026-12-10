"""Local inventory and targeted verification for reference library resources."""

import json
import stat
import subprocess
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
from wgsextract_cli.core.annotation_resources import _check_indexed
from wgsextract_cli.core.bigwig_resources import open_bigwig, verify_library_bigwig
from wgsextract_cli.core.constants import BOOTSTRAP_FILENAME
from wgsextract_cli.core.cytobands import cytoband_path
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.execution_context import current
from wgsextract_cli.core.gene_map import GeneMap, gene_map_path
from wgsextract_cli.core.microarray import raw_liftover_chains
from wgsextract_cli.core.microarray import targets as microarray_targets
from wgsextract_cli.core.microarray.targets import genome_wide_target_path
from wgsextract_cli.core.ref_library.assets import first_existing_file
from wgsextract_cli.core.ref_library.bootstrap_scope import (
    LEGACY_BOOTSTRAP_SENTINELS,
    PLOIDY_FILENAMES,
)
from wgsextract_cli.core.ref_library.download_manifest import (
    file_digest,
    manifest_path,
    verify_if_recorded,
)
from wgsextract_cli.core.ref_library.layout import download_dirs
from wgsextract_cli.core.result_files import fingerprint
from wgsextract_cli.core.results import manifest_path_for
from wgsextract_cli.core.utils import UsageError, WGSExtractError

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
GNOMAD_RELEASE_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "2.1.1": (".vcf.bgz", ".vcf.gz"),
    "4.1": (".tsv.gz",),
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
    library: str,
    key: str,
    build: str,
    *,
    stem: str | None = None,
    release: str | None = None,
) -> Path | None:
    prefix = stem or key
    if key == "gnomad" and release is not None:
        extensions = GNOMAD_RELEASE_EXTENSIONS.get(release)
        if extensions is None:
            raise UsageError(f"Unsupported gnomAD release: {release!r}.")
    else:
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
    record(
        "ancestry",
        _file_bytes(ancestry_reference.path(library))
        + _file_bytes(ancestry_reference.regions_path(library))
        + _file_bytes(ancestry_reference.painting_regions_path(library))
        + _file_bytes(ancestry_reference.painting_path(library)),
    )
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
    indexes: list[Path] = []
    for ext in (".tbi", ".csi"):
        index = Path(f"{target}{ext}")
        if not read_scope.may_follow(index):
            raise WGSExtractError(f"{label} index is outside the allowed folders.")
        if index.is_file():
            indexes.append(index)
    if not indexes:
        raise WGSExtractError(f"{label} is missing its tabix index.")
    verify_if_recorded(target)
    for index in indexes:
        verify_if_recorded(index)
    try:
        _check_indexed(str(target))
    except OnlineOnlyError:
        raise
    except (OSError, subprocess.SubprocessError, WGSExtractError) as exc:
        raise WGSExtractError(f"{label} failed verification: {exc}") from exc


def _verify_chain_digest(path: Path, expected_sha256: str, label: str) -> None:
    if not read_scope.may_follow(path):
        raise WGSExtractError(f"{label} is outside the allowed folders.")
    if not path.is_file():
        raise WGSExtractError(f"{label} is missing.")
    actual, _ = file_digest(path, current().cancel)
    if actual != expected_sha256:
        raise WGSExtractError(f"{label} ({path}) does not match its expected SHA-256.")
    verify_if_recorded(path)


def _verify_bootstrap_manifest(root: Path) -> None:
    manifest = manifest_path_for(root / "bootstrap")
    legacy = root / manifest.name
    if not read_scope.may_follow(manifest):
        raise WGSExtractError(
            f"Bootstrap manifest {manifest} is outside the allowed folders."
        )
    if not manifest.is_file():
        if not read_scope.may_follow(legacy):
            raise WGSExtractError(
                f"Bootstrap manifest {legacy} is outside the allowed folders."
            )
        manifest = legacy
    if not manifest.is_file():
        return
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WGSExtractError(
            f"Bootstrap manifest {manifest} is unreadable: {exc}"
        ) from exc
    outputs = data.get("outputs") if isinstance(data, dict) else None
    if not isinstance(outputs, list):
        raise WGSExtractError(f"Bootstrap manifest {manifest} is invalid.")
    resolved_root = root.resolve()
    for record in outputs:
        if (
            not isinstance(record, dict)
            or record.get("role") != "reference_resource"
            or record.get("exists") is not True
            or not isinstance(record.get("path"), str)
        ):
            continue
        raw_path = Path(record["path"])
        try:
            in_root = raw_path.is_relative_to(root) or raw_path.is_relative_to(
                resolved_root
            )
        except ValueError:
            in_root = False
        if not in_root:
            continue
        if not read_scope.may_follow(raw_path):
            raise WGSExtractError(
                f"Bootstrap asset {raw_path} is outside the allowed folders."
            )
        if not raw_path.is_file():
            raise WGSExtractError(f"Bootstrap asset {raw_path} is missing.")
        expected_size = record.get("size_bytes")
        if (
            isinstance(expected_size, int)
            and not isinstance(expected_size, bool)
            and raw_path.stat().st_size != expected_size
        ):
            raise WGSExtractError(
                f"Bootstrap asset {raw_path} size does not match {manifest}."
            )
        expected_fp = record.get("fingerprint")
        if isinstance(expected_fp, str) and fingerprint(raw_path) != expected_fp:
            raise WGSExtractError(
                f"Bootstrap asset {raw_path} does not match the digest recorded in {manifest}."
            )


def _verify_bootstrap(library: str) -> None:
    root = Path(library)
    if not read_scope.may_follow(root) or not root.is_dir():
        raise WGSExtractError(
            "The reference library bootstrap is missing or outside the allowed folders."
        )
    archive = root / BOOTSTRAP_FILENAME
    for suffix in ("", ".partial", ".partial.segments", ".partial.source"):
        leftover = Path(f"{archive}{suffix}")
        if not read_scope.may_follow(leftover):
            raise WGSExtractError(
                f"Bootstrap path {leftover} is outside the allowed folders."
            )
        if leftover.exists() or leftover.is_symlink():
            raise WGSExtractError(
                "The reference library bootstrap is incomplete (interrupted archive remains)."
            )
    for name in LEGACY_BOOTSTRAP_SENTINELS:
        path = root / name
        if not read_scope.may_follow(path):
            raise WGSExtractError(
                f"Bootstrap support file {name} is outside the allowed folders."
            )
        if not path.is_file() or path.stat().st_size == 0:
            raise WGSExtractError(
                f"The reference library bootstrap is missing required file {name}."
            )
        verify_if_recorded(path)
    for name in PLOIDY_FILENAMES:
        path = root / name
        if not read_scope.may_follow(path):
            raise WGSExtractError(
                f"Bootstrap ploidy file {name} is outside the allowed folders."
            )
        if not path.is_file():
            raise WGSExtractError(
                f"The reference library bootstrap is missing required file {name}."
            )
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise WGSExtractError(
                f"Bootstrap ploidy file {name} is unreadable: {exc}"
            ) from exc
        if not text.strip():
            raise WGSExtractError(f"Bootstrap ploidy file {name} is empty.")
        verify_if_recorded(path)
    for chain in (
        raw_liftover_chains.HG19_TO_CHM13_CHAIN,
        raw_liftover_chains.CHM13_TO_GRCH38_CHAIN,
    ):
        _verify_chain_digest(root / chain.name, chain.sha256, chain.name)
    for chain in (
        raw_liftover_chains.CHM13_TO_HG19_CHAIN,
        raw_liftover_chains.GRCH38_TO_CHM13_CHAIN,
    ):
        optional = root / chain.name
        if not read_scope.may_follow(optional):
            raise WGSExtractError(
                f"Bootstrap chain {chain.name} is outside the allowed folders."
            )
        if optional.is_file():
            _verify_chain_digest(optional, chain.sha256, chain.name)
    forward = microarray_targets.HG19_TO_HG38_CHAIN
    installed = microarray_targets.installed_chain_copy(forward, [library])
    if installed is None:
        raise WGSExtractError(
            f"The reference library bootstrap is missing required file {forward.name}."
        )
    _verify_chain_digest(installed, forward.sha256, forward.name)
    _verify_bootstrap_manifest(root)


def _verify_annotation(
    library: str, kind: str, build: str, *, release: str | None = None
) -> None:
    if kind == "pharmgkb" and build != "hg38":
        raise WGSExtractError("PharmGKB is available for GRCh38 (hg38) only.")
    if kind == "gnomad" and release == "4.1" and build != "hg38":
        raise WGSExtractError("gnomAD v4.1 is available for GRCh38 (hg38) only.")
    target = _annotation_file(library, kind, build, release=release)
    label = f"{kind} v{release} ({build})" if release else f"{kind} ({build})"
    if not _file(target) or target is None:
        raise WGSExtractError(
            f"{label} is missing or outside the library's allowed folders."
        )
    if target.name.endswith(".bw"):
        verify_if_recorded(target)
        verify_library_bigwig(str(target), kind)
        open_bigwig(str(target)).close()
        return
    _verify_tabix(target, label)
    if kind == "cadd":
        indel = _annotation_file(library, kind, build, stem="cadd_indel")
        if _file(indel) and indel is not None:
            _verify_tabix(indel, f"cadd indel ({build})")


def verify_resource(
    library: str, kind: str, build: str, *, release: str | None = None
) -> dict[str, str]:
    if release is not None and kind != "gnomad":
        raise UsageError(
            f"--resource-release is only supported for gnomad, not {kind!r}."
        )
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
        if ancestry_reference.regions_installed(library):
            # Optional; when present it must match its pin and the base file.
            if not _file(ancestry_reference.regions_path(library)):
                raise WGSExtractError(
                    "The regional ancestry reference is outside the library's "
                    "allowed folders."
                )
            if ancestry_reference.load_regions(library) is None:
                raise WGSExtractError(
                    "The regional ancestry reference was built for another "
                    f"version of {ancestry_reference.NAME}."
                )
        if ancestry_reference.painting_regions_installed(library):
            if not _file(ancestry_reference.painting_regions_path(library)):
                raise WGSExtractError(
                    "The chromosome painting regions reference is outside the "
                    "library's allowed folders."
                )
            if ancestry_reference.load_painting_regions(library) is None:
                raise WGSExtractError(
                    "The chromosome painting regions reference was built for "
                    f"another version of {ancestry_reference.NAME}."
                )
        if ancestry_reference.painting_installed(library):
            if not _file(ancestry_reference.painting_path(library)):
                raise WGSExtractError(
                    "The chromosome painting reference is outside the library's "
                    "allowed folders."
                )
            if ancestry_reference.load_painting(library) is None:
                raise WGSExtractError(
                    "The chromosome painting reference was built for another "
                    f"version of {ancestry_reference.PAINTING_REGIONS_NAME}."
                )
    elif kind == "bootstrap":
        _verify_bootstrap(library)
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
        _verify_annotation(library, kind, build, release=release)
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
            if not target:
                raise WGSExtractError(f"{kind} ({build}) is missing.")
            _verify_tabix(target, f"{kind} ({build})")
    result = {"resource": kind, "build": build, "status": "verified"}
    if release is not None:
        result["release"] = release
    return result
