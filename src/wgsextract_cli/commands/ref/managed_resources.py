"""Local inventory and targeted verification for reference library resources."""

import json
import stat
import subprocess
from collections.abc import Iterable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from wgsextract_cli.core import (
    ancestry_reference,
    dbsnp,
    liftover_chains,
    mini_genome,
    read_scope,
    ybrowse,
    ybrowse_grch37,
)
from wgsextract_cli.core.aadr_resources import (
    aadr_2m_path,
    aadr_ho_1240k_path,
    aadr_legacy_2m_path,
    require_aadr_panels,
)
from wgsextract_cli.core.annotation_resources import _check_indexed
from wgsextract_cli.core.bigwig_resources import open_bigwig, verify_library_bigwig
from wgsextract_cli.core.constants import BOOTSTRAP_FILENAME
from wgsextract_cli.core.cytobands import cytoband_path
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.errors import PUBLIC_DATA_MISSING, CodedError
from wgsextract_cli.core.execution_context import current
from wgsextract_cli.core.gene_map import GeneMap, gene_map_path
from wgsextract_cli.core.microarray.targets import genome_wide_target_path
from wgsextract_cli.core.online_only import local_reads_only, reference_read
from wgsextract_cli.core.pixi_tools import _join_command
from wgsextract_cli.core.ref_library.assets import first_existing_file
from wgsextract_cli.core.ref_library.bootstrap_scope import (
    BOOTSTRAP_SUPPORT_SENTINELS,
    PLOIDY_FILENAMES,
)
from wgsextract_cli.core.ref_library.download_manifest import (
    file_digest,
    indexed_download_files,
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


def annotation_file(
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


def _recursive_dir_bytes(folder: Path) -> int:
    if not read_scope.may_follow(folder) or not folder.is_dir():
        return 0
    total = 0
    try:
        for entry in folder.rglob("*"):
            if entry.is_file() and not entry.is_symlink():
                total += _file_bytes(entry)
    except OSError:
        return total
    return total


def _ybrowse_inventory_version(root: Path) -> tuple[str | None, bool]:
    """Return the local version and whether its pointer is present but unreadable offline."""
    if not _file(root / "current.json"):
        return None, False
    try:
        with local_reads_only():
            return ybrowse.current_version(root, guard_reads=True), False
    except OnlineOnlyError:
        return None, True


def resource_disk_sizes(library: str) -> dict[str, int]:
    """On-disk byte sizes of installed reference data, respecting read_scope."""
    sizes: dict[str, int] = {}

    def record(key: str, total: int) -> None:
        if total > 0:
            sizes[key] = total

    record("gene-map", sum(_file_bytes(gene_map_path(library, b)) for b in BUILDS))
    for build in dbsnp.DBSNP_BUILDS:
        vcf = dbsnp.find_dbsnp_vcf(library, build)
        sqlite = dbsnp.find_dbsnp_sqlite(library, build)
        record(f"dbsnp-{build}", _with_index_bytes(vcf) + _file_bytes(sqlite))
    for build in BUILDS:
        record(f"cytobands-{build}", _file_bytes(cytoband_path(library, build)))
    aadr_bytes = (
        _file_bytes(aadr_ho_1240k_path(library))
        + _file_bytes(aadr_2m_path(library))
        + _file_bytes(aadr_legacy_2m_path(library))
    )
    microarray_bytes = _recursive_dir_bytes(Path(library, "microarray"))
    if microarray_bytes == 0:
        microarray_bytes = sum(
            _with_index_bytes(Path(genome_wide_target_path(library, b))) for b in BUILDS
        )
    record("microarray-targets", microarray_bytes + aadr_bytes)
    record("aadr", aadr_bytes)
    record(
        "ancestry",
        _file_bytes(ancestry_reference.path(library))
        + _file_bytes(ancestry_reference.regions_path(library))
        + _file_bytes(ancestry_reference.painting_path(library)),
    )
    from wgsextract_cli.core import mitoleaf

    record("mitoleaf", _file_bytes(mitoleaf.table_path(Path(library))))
    ybrowse_total = 0
    for build in BUILDS:
        root = Path(library, "ybrowse", build)
        version, _ = _ybrowse_inventory_version(root)
        if version:
            ybrowse_total += _dir_file_bytes(root / version)
    record("ybrowse", ybrowse_total)
    for key in _ANNOTATION_EXTENSIONS:
        builds: Iterable[str] = ("hg38",) if key == "pharmgkb" else BUILDS
        total = 0
        for build in builds:
            primary = annotation_file(library, key, build)
            build_bytes = _with_index_bytes(primary)
            if key == "cadd":
                build_bytes += _with_index_bytes(
                    annotation_file(library, key, build, stem="cadd_indel")
                )
            if key in _PER_BUILD_ANNOTATIONS:
                record(f"{key}-{build}", build_bytes)
            total += build_bytes
        record(key, total)
    return sizes


def _state(installed: bool, present: bool = False) -> str:
    return "installed" if installed else "unindexed" if present else "missing"


def _dbsnp_state(library: str, build: str) -> str:
    vcf = dbsnp.find_dbsnp_vcf(library, build)
    sqlite = dbsnp.find_dbsnp_sqlite(library, build)
    indexed = vcf is not None and any(
        _file(Path(f"{vcf}{ext}")) for ext in (".tbi", ".csi")
    )
    rsid = False
    release = None
    if sqlite is not None and _file(sqlite):
        try:
            with local_reads_only():
                rsid = dbsnp.validate_rsid_sqlite(sqlite, build, guard_reads=True)
                release = dbsnp.rsid_sqlite_release(sqlite, guard_reads=True)
        except OnlineOnlyError:
            pass  # A placeholder is present, but its index cannot be validated.
    installed = _file(vcf) and indexed and rsid
    if installed and dbsnp.update_available(release, vcf, build):
        return "update"
    return _state(installed, _file(vcf) or _file(sqlite))


def dbsnp_releases(library: str) -> dict[str, str]:
    """The dbSNP release of each build's installed common rsID index, where known."""
    releases = {}
    for build in dbsnp.DBSNP_BUILDS:
        sqlite = dbsnp.find_dbsnp_sqlite(library, build)
        if sqlite is None or not _file(sqlite):
            continue
        try:
            with local_reads_only():
                release = dbsnp.rsid_sqlite_release(sqlite, guard_reads=True)
        except OnlineOnlyError:
            continue  # Reading a placeholder would download it.
        if release:
            releases[build] = release
    return releases


def managed_inventory(library: str) -> dict[str, dict[str, str]]:
    states = {}
    microarray_pack_present = (
        Path(library, "microarray", "raw_file_templates").is_dir()
        and Path(library, "microarray", "all_sites").is_dir()
    )
    for build in BUILDS:
        marker_path = Path(genome_wide_target_path(library, build))
        marker = _file(marker_path)
        states[build] = {
            "gene-map": _state(_file(gene_map_path(library, build))),
            "dbsnp": _dbsnp_state(library, build),
            "cytobands": _state(_file(cytoband_path(library, build))),
            "microarray-targets": _state(
                microarray_pack_present
                or (marker and _file(Path(f"{marker_path}.tbi"))),
                marker,
            ),
        }
    for build in BUILDS:
        root = Path(library, "ybrowse", build)
        version, offline = _ybrowse_inventory_version(root)
        states[build]["ybrowse"] = _state(
            bool(version and _file(root / version / "manifest.json")), offline
        )
    states["t2t"] = {"dbsnp": _dbsnp_state(library, "t2t")}
    states["shared"] = {
        "aadr": _state(
            _file(aadr_ho_1240k_path(library))
            and (_file(aadr_2m_path(library)) or _file(aadr_legacy_2m_path(library)))
        )
    }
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

    def allowed_index(index: Path) -> bool:
        if not read_scope.may_follow(index):
            raise WGSExtractError(f"{label} index is outside the allowed folders.")
        return index.is_file()

    files = tuple(indexed_download_files(target, is_file=allowed_index))
    if len(files) == 1:
        raise WGSExtractError(f"{label} is missing its tabix index.")
    for path in files:
        verify_if_recorded(path)
    try:
        # tabix reads an index even when it has no checksum receipt.
        with ExitStack() as guards:
            for index in files[1:]:
                guards.enter_context(reference_read(index))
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


def bootstrap_manifest_path(root: Path) -> Path | None:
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
    return manifest if manifest.is_file() else None


def bootstrap_manifest_records(
    root: Path, manifest: Path
) -> Iterator[tuple[Path, dict[str, Any]]]:
    try:
        with reference_read(manifest):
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
        yield raw_path, record


def _verify_bootstrap_manifest(root: Path) -> None:
    manifest = bootstrap_manifest_path(root)
    if manifest is None:
        return
    for raw_path, record in bootstrap_manifest_records(root, manifest):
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
        if (
            isinstance(expected_fp, str)
            and fingerprint(raw_path, verify_reference=True) != expected_fp
        ):
            raise WGSExtractError(
                f"Bootstrap asset {raw_path} does not match the digest recorded in {manifest}."
            )


def bootstrap_raw_verification_chains() -> Iterator[
    tuple[liftover_chains.ChainSource, bool]
]:
    """Every chain reference bootstrap v1 ships, all required (#2609)."""
    for chain in liftover_chains.CHAINS.values():
        yield chain, True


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
    for name in BOOTSTRAP_SUPPORT_SENTINELS:
        path = root / name
        if not read_scope.may_follow(path):
            raise WGSExtractError(
                f"Bootstrap support file {name} is outside the allowed folders."
            )
        if (not path.is_file() or path.stat().st_size == 0) and name.endswith(
            ".chain.gz"
        ):
            legacy_name = name[:-3]
            legacy_path = root / legacy_name
            if not read_scope.may_follow(legacy_path):
                raise WGSExtractError(
                    f"Bootstrap support file {legacy_name} is outside the allowed folders."
                )
            if legacy_path.is_file() and legacy_path.stat().st_size > 0:
                path = legacy_path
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
            with reference_read(path):
                text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise WGSExtractError(
                f"Bootstrap ploidy file {name} is unreadable: {exc}"
            ) from exc
        if not text.strip():
            raise WGSExtractError(f"Bootstrap ploidy file {name} is empty.")
        verify_if_recorded(path)
    for chain, required in bootstrap_raw_verification_chains():
        path = root / chain.name
        expected_sha256 = chain.sha256
        label = chain.name
        if not path.is_file() and chain.legacy_name:
            legacy_path = root / chain.legacy_name
            if not read_scope.may_follow(legacy_path):
                raise WGSExtractError(
                    f"Bootstrap chain {chain.legacy_name} is outside the allowed folders."
                )
            if legacy_path.is_file():
                path = legacy_path
                expected_sha256 = chain.legacy_sha256
                label = chain.legacy_name
        if not required:
            if not read_scope.may_follow(path):
                raise WGSExtractError(
                    f"Bootstrap chain {label} is outside the allowed folders."
                )
            if not path.is_file():
                continue
        _verify_chain_digest(path, expected_sha256, label)
    _verify_bootstrap_manifest(root)


def annotation_verification_files(
    library: str, kind: str, build: str, *, release: str | None = None
) -> Iterator[tuple[Path, str]]:
    if kind not in _ANNOTATION_EXTENSIONS:
        return
    if kind == "pharmgkb" and build != "hg38":
        raise WGSExtractError("PharmGKB is available for GRCh38 (hg38) only.")
    if kind == "gnomad" and release == "4.1" and build != "hg38":
        raise WGSExtractError("gnomAD v4.1 is available for GRCh38 (hg38) only.")
    target = annotation_file(library, kind, build, release=release)
    label = f"{kind} v{release} ({build})" if release else f"{kind} ({build})"
    if not _file(target) or target is None:
        raise WGSExtractError(
            f"{label} is missing or outside the library's allowed folders."
        )
    yield target, label
    if kind == "cadd":
        indel = annotation_file(library, kind, build, stem="cadd_indel")
        if _file(indel) and indel is not None:
            yield indel, f"cadd indel ({build})"


def _verify_annotation(
    library: str, kind: str, build: str, *, release: str | None = None
) -> None:
    for target, label in annotation_verification_files(
        library, kind, build, release=release
    ):
        if target.name.endswith(".bw"):
            verify_if_recorded(target)
            verify_library_bigwig(str(target), kind)
            open_bigwig(str(target)).close()
        else:
            _verify_tabix(target, label)


def verify_resource(
    library: str,
    kind: str,
    build: str,
    *,
    release: str | None = None,
    source: str | None = None,
    chromosomes: str | None = None,
) -> dict[str, str]:
    if release is not None and kind != "gnomad":
        raise UsageError(f"--release is only supported for gnomad, not {kind!r}.")
    if kind == "aadr":
        ho_path = aadr_ho_1240k_path(library)
        two_m_path = aadr_2m_path(library)
        legacy_two_m = aadr_legacy_2m_path(library)
        if not _file(ho_path) or not (_file(two_m_path) or _file(legacy_two_m)):
            raise WGSExtractError(
                "The AADR panels are missing or outside the library's allowed folders."
            )
        require_aadr_panels(library)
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
        if ancestry_reference.painting_installed(library):
            if not _file(ancestry_reference.painting_path(library)):
                raise WGSExtractError(
                    "The chromosome painting reference is outside the library's "
                    "allowed folders."
                )
            if ancestry_reference.load_painting(library) is None:
                raise WGSExtractError(
                    "The chromosome painting reference was built for another "
                    f"version of {ancestry_reference.NAME}."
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
            ybrowse_grch37.installed_grch37(Path(library), guard_reads=True)
        else:
            ybrowse.installed_snapshot(Path(library), guard_reads=True)
    elif kind in _ANNOTATION_EXTENSIONS:
        _verify_annotation(library, kind, build, release=release)
    elif kind == "gene-map":
        found = gene_map_path(library, build)
        if not _file(found) or found is None:
            raise WGSExtractError(f"{kind} ({build}) is missing or incomplete.")
        if not read_scope.may_follow(manifest_path(found)):
            raise WGSExtractError(
                "The gene map manifest is outside the allowed folders."
            )
        genes = GeneMap(library)
        if not genes.load(build, guard_reads=True) or not genes.maps[build]:
            raise WGSExtractError(f"The {build} gene map is empty or unreadable.")
    elif kind == "dbsnp":
        vcf = dbsnp.find_dbsnp_vcf(library, build)
        sqlite = dbsnp.find_dbsnp_sqlite(library, build)
        if (
            vcf is None
            or not _file(vcf)
            or not any(_file(Path(f"{vcf}{ext}")) for ext in (".tbi", ".csi"))
            or sqlite is None
            or not _file(sqlite)
            or not dbsnp.validate_rsid_sqlite(sqlite, build, guard_reads=True)
        ):
            raise WGSExtractError(f"{kind} ({build}) is missing or incomplete.")
        _verify_tabix(vcf, f"{kind} ({build})")
    elif kind == "microarray-targets":
        target = Path(genome_wide_target_path(library, build))
        if not _file(target) or not _file(Path(f"{target}.tbi")):
            raise WGSExtractError(f"{kind} ({build}) is missing or incomplete.")
        _verify_tabix(target, f"{kind} ({build})")
    elif kind == "somalier":
        from wgsextract_cli.core import somalier_resources

        if not somalier_resources.installed(library):
            raise WGSExtractError(
                "Somalier sites and 1000 Genomes sketches are missing or incomplete."
            )
    elif kind == "yleaf":
        from wgsextract_cli.ydna.yleaf_native import trees

        builds = (build,) if build in trees.BUILDS else trees.BUILDS
        for tree_id in trees.TREE_IDS:
            for b in builds:
                if not all(
                    trees.asset_cached(asset)
                    for asset in trees.tree_download_assets(tree_id, b, Path(library))
                ):
                    raise WGSExtractError(
                        f"Yleaf tree {tree_id} ({b}) is missing or incomplete."
                    )
    elif kind == "mitoleaf":
        from wgsextract_cli.core import mitoleaf

        if not mitoleaf.verified(mitoleaf.table_path(Path(library))):
            raise WGSExtractError(
                "mitoLEAF Table S4 is missing or failed SHA-256 verification."
            )
    elif kind == "haplogrep":
        from wgsextract_cli.core import haplogrep_trees

        for tree_id in haplogrep_trees.TREE_IDS:
            loc = haplogrep_trees.tree_location(tree_id, Path(library))
            root = loc.path.parent
            files = haplogrep_trees.MANIFEST["trees"][tree_id]["files"]
            for name, meta in files.items():
                path = root / name
                if (
                    not _file(path)
                    or path.is_symlink()
                    or path.stat().st_size != meta["size"]
                ):
                    raise WGSExtractError(
                        f"Haplogrep tree {tree_id} is missing or incomplete."
                    )
    elif kind == "gnomad-sv":
        from wgsextract_cli.core import gnomad_sv

        sv_source = source or "sr"
        sv_builds = [build] if build in BUILDS else ["hg38", "hg19"]
        catalogues = [
            cat for b in sv_builds if (cat := gnomad_sv.catalogue(sv_source, b))
        ]
        if not catalogues:
            raise UsageError(
                f"gnomAD has no {sv_source} SV catalogue for {build}; "
                "gnomAD-LR (--source lr) is GRCh38 only."
            )
        for cat in catalogues:
            if not gnomad_sv.installed(library, cat.source, cat.build):
                command = _join_command(
                    [
                        "wgsextract",
                        "data",
                        "get",
                        "gnomad-sv",
                        "--source",
                        cat.source,
                        "--build",
                        cat.build,
                        "--ref",
                        library,
                    ]
                )
                hint = f"\nTo fix this, run: {command}"
                if gnomad_sv.installation_present(library, cat):
                    raise WGSExtractError(
                        f"{cat.label} ({cat.build}) install is damaged or incomplete."
                        f"{hint}"
                    )
                raise CodedError(
                    PUBLIC_DATA_MISSING,
                    f"REQUIRED DATA MISSING: {cat.label} ({cat.build}) is not installed."
                    f"{hint}",
                )
    elif kind == "imputation":
        from wgsextract_cli.core import imputation_panel

        chroms = (
            imputation_panel.chromosomes(chromosomes)
            if chromosomes
            else list(imputation_panel.AUTOSOMES)
        )
        missing = [c for c in chroms if not imputation_panel.installed(c, library)]
        if missing:
            raise WGSExtractError(
                f"Imputation panel chromosomes missing or incomplete: {', '.join(missing)}."
            )
    else:
        raise UsageError(f"Unsupported reference resource: {kind!r}.")
    result = {"resource": kind, "build": build, "status": "verified"}
    if release is not None:
        result["release"] = release
    return result
