"""Deleting what the ``ref`` and ``vep`` installers put in a reference library,
and the test genome ``library examples get --test-genome`` puts in the dataset library.

Each ``*_paths`` function lists what one installer leaves: its files, their
indexes and an interrupted download's leftovers. ``remove`` deletes them, and
then the folders the installer made, once they are empty.
"""

import contextlib
import errno
import hashlib
import json
import logging
import os
import shutil
from collections.abc import Iterable, Iterator
from glob import escape
from pathlib import Path, PureWindowsPath

from wgsextract_cli.core import mini_genome, read_scope
from wgsextract_cli.core.aadr_resources import (
    aadr_2m_path,
    aadr_archive_path,
    aadr_ho_1240k_path,
    aadr_legacy_2m_path,
    aadr_readme_path,
)
from wgsextract_cli.core.config import get_config_path, read_toml, settings
from wgsextract_cli.core.dbsnp_paths import DBSNP_BUILDS
from wgsextract_cli.core.file_lock import exclusive_lock, held, shared_file_lock
from wgsextract_cli.core.ref_library.assets import (
    annotation_vcf_names,
    configured_reference_library,
    genome_index_locks,
    genome_restart_dir,
    is_configured_reference,
    managed_genome_files,
    reference_genomes_dir,
    reference_work_lock,
    verified_indexes,
)
from wgsextract_cli.core.ref_library.download_manifest import (
    genome_source_manifest_folder,
    manifest_path,
)
from wgsextract_cli.core.ref_library.index_retirement import remove_verified_indexes
from wgsextract_cli.core.ref_library.layout import download_dirs, downloads_dir
from wgsextract_cli.core.results import MANIFEST_SUFFIX, manifest_path_for
from wgsextract_cli.core.utils import UsageError, WGSExtractError

_INDEXES = (".tbi", ".csi")
_DOWNLOAD_LEFTOVERS = (".partial", ".partial.segments", ".partial.source")

# The files `ref status` finds for each deletable annotation resource:
# <key>*<extension> in the library or its downloads/ (or older ref/) folder.
_RESOURCE_EXTENSIONS = {
    "clinvar": (".vcf.gz",),
    "revel": (".tsv.gz",),
    "gnomad": (".tsv.gz", ".vcf.bgz", ".vcf.gz"),
    "cadd": (".tsv.gz",),
    "gerp": (".bw",),
    "phylop": (".bw", ".tsv.gz"),
    "spliceai": (".vcf.gz", ".vcf.bgz"),
    "alphamissense": (".tsv.gz", ".vcf.gz", ".vcf.bgz"),
    "pharmgkb": (".tsv.gz", ".vcf.gz", ".vcf.bgz"),
}


def _manifests(path: Path) -> list[Path]:
    """``path``'s run manifest in its folder's ``manifests/`` and, as earlier
    releases wrote it, beside it. A ``manifests/`` that is a link isn't
    followed: deleting through it could reach outside the library."""
    manifest = manifest_path_for(path)
    legacy = path.with_name(manifest.name)
    return [legacy] if manifest.parent.is_symlink() else [manifest, legacy]


def _with_sidecars(path: Path) -> Iterator[Path]:
    """``path``, its indexes, its run manifests and download leftovers."""
    yield path
    yield manifest_path(path)
    for suffix in (*_INDEXES, *_DOWNLOAD_LEFTOVERS):
        yield Path(f"{path}{suffix}")
    for suffix in _INDEXES:
        yield Path(f"{path}.partial{suffix}")
        yield manifest_path(Path(f"{path}{suffix}"))
        for leftover in _DOWNLOAD_LEFTOVERS:
            yield Path(f"{path}{suffix}{leftover}")
    yield from _manifests(path)


def _discovery_dirs(reflib: str) -> list[Path]:
    """Library root and download dirs inside ``read_scope``."""
    return [
        p
        for p in (Path(reflib), *download_dirs(reflib))
        if read_scope.may_follow(p) and p.is_dir()
    ]


def aadr_paths(reflib: str) -> list[Path]:
    paths: list[Path] = []
    for target in (
        aadr_ho_1240k_path(reflib),
        aadr_2m_path(reflib),
        aadr_legacy_2m_path(reflib),
        aadr_archive_path(reflib),
        aadr_readme_path(reflib),
    ):
        paths.extend(_with_sidecars(target))
    return paths


def ybrowse_paths(reflib: str) -> list[Path]:
    """Every installed snapshot, with the pointer to the current one, the
    GRCh37 sites lifted from them and any chain an older release downloaded
    for them (the bootstrap's chain stays)."""
    from wgsextract_cli.core.ybrowse_grch37 import legacy_chain_paths

    root = Path(reflib, "ybrowse")
    return [
        root / "hg38",
        root / "hg19",
        *legacy_chain_paths(Path(reflib)),
    ]


def annotation_resource_paths(
    reflib: str, key: str, build: str | None = None
) -> list[Path]:
    from wgsextract_cli.core.annotation_resources import annotation_source_key

    extensions = _RESOURCE_EXTENSIONS[key]
    stem = f"{key}*_{build}" if build else f"{key}*"
    directories = _discovery_dirs(reflib)
    suffixes = (
        "",
        ".download.json",
        *_DOWNLOAD_LEFTOVERS,
        *(f".partial{index}" for index in _INDEXES),
        *(
            f"{index}{extra}"
            for index in _INDEXES
            for extra in ("", ".download.json", *_DOWNLOAD_LEFTOVERS)
        ),
    )
    found = {
        directory / path.name.removesuffix(suffix)
        for directory in directories
        for extension in extensions
        for suffix in suffixes
        for path in directory.glob(f"{stem}{extension}{suffix}")
        if path.is_file() or path.is_symlink()
    }
    paths = [sidecar for path in sorted(found) for sidecar in _with_sidecars(path)]
    paths.extend(
        path
        for directory in directories
        for extension in extensions
        for path in sorted(
            directory.glob(
                manifest_path(
                    annotation_source_key(directory / f"{stem}{extension}")
                ).name
            )
        )
    )
    if key == "pharmgkb":
        from wgsextract_cli.core.pharmgkb import source_manifest_keys

        paths.extend(
            sidecar
            for directory in directories
            for path in source_manifest_keys(directory).values()
            for sidecar in (
                manifest_path(path),
                *(Path(f"{path}{s}") for s in _DOWNLOAD_LEFTOVERS),
            )
        )
    return [path for path in paths if not path.is_dir() or path.is_symlink()]


def gnomad_staging_dirs(reflib: str) -> list[Path]:
    """Interrupted gnomAD v4.1 per-contig staging folders (never follow symlinks)."""
    directories = _discovery_dirs(reflib)
    return [
        path
        for directory in directories
        for path in sorted(directory.glob(".gnomad_hg38_parts*"))
        if read_scope.may_follow(path) and path.is_dir() and not path.is_symlink()
    ]


def gnomad_release_paths(reflib: str, release: str) -> list[Path]:
    """Installed files and leftovers for one gnomAD release, inside ``read_scope``."""
    from wgsextract_cli.core.annotation_resources import annotation_source_key
    from wgsextract_cli.core.gnomad_af import GNOMAD_AF_TABLE

    patterns: tuple[str, ...]
    if release == "2.1.1":
        patterns = ("gnomad_*.vcf.bgz", "gnomad_*.vcf.gz")
    elif release == "4.1":
        patterns = (GNOMAD_AF_TABLE,)
    else:
        raise UsageError(f"Unsupported gnomAD release: {release!r}.")

    directories = _discovery_dirs(reflib)
    suffixes = (
        "",
        ".download.json",
        *_DOWNLOAD_LEFTOVERS,
        *(f".partial{index}" for index in _INDEXES),
        *(
            f"{index}{extra}"
            for index in _INDEXES
            for extra in ("", ".download.json", *_DOWNLOAD_LEFTOVERS)
        ),
    )
    found = {
        directory / path.name.removesuffix(suffix)
        for directory in directories
        for pattern in patterns
        for suffix in suffixes
        for path in directory.glob(f"{pattern}{suffix}")
        if path.is_file() or path.is_symlink()
    }
    paths = [sidecar for path in sorted(found) for sidecar in _with_sidecars(path)]
    paths.extend(
        path
        for directory in directories
        for pattern in patterns
        for path in sorted(
            directory.glob(
                manifest_path(annotation_source_key(directory / pattern)).name
            )
        )
    )
    file_paths = [path for path in paths if not path.is_dir() or path.is_symlink()]
    if release == "4.1":
        file_paths.extend(gnomad_staging_dirs(reflib))
    return file_paths


def remove_pharmgkb(reflib: str) -> list[Path]:
    from wgsextract_cli.core.pharmgkb import download_lock_path

    directory = downloads_dir(reflib)
    if read_scope.may_follow(directory) and directory.is_dir():
        with exclusive_lock(download_lock_path(directory), timeout=1):
            return remove(annotation_resource_paths(reflib, "pharmgkb"))
    return remove(annotation_resource_paths(reflib, "pharmgkb"))


def dbsnp_paths(reflib: str, builds: Iterable[str] = DBSNP_BUILDS) -> list[Path]:
    """dbSNP common rsID VCFs, tabix indexes, SQLite lookup DBs and leftovers."""
    directories = [
        d for d in (Path(reflib), *download_dirs(reflib)) if read_scope.may_follow(d)
    ]
    paths: list[Path] = []
    for directory in directories:
        for build in builds:
            vcf = directory / f"dbsnp_common_{build}.vcf.gz"
            sqlite_db = directory / f"dbsnp_common_{build}.rsid.sqlite"
            paths.extend(
                (
                    *_with_sidecars(vcf),
                    *_with_sidecars(sqlite_db),
                    Path(f"{sqlite_db}-journal"),
                    Path(f"{sqlite_db}-wal"),
                    Path(f"{sqlite_db}-shm"),
                )
            )
    return paths


def remove_dbsnp(reflib: str, builds: Iterable[str] = DBSNP_BUILDS) -> list[Path]:
    """Delete installed dbSNP resources after coordinating with active installers."""
    build_list = tuple(builds)
    directories = _discovery_dirs(reflib)
    locks = [
        directory / f"dbsnp_common_{build}.vcf.gz.lock"
        for directory in directories
        for build in build_list
    ]
    with contextlib.ExitStack() as stack:
        for lock in locks:
            stack.enter_context(exclusive_lock(lock, timeout=10))
            if held(str(lock)):
                raise WGSExtractError(
                    f"Another run is installing {lock.name.removesuffix('.lock')} "
                    f"({lock}); delete dbSNP once it has finished."
                )
        found = [
            p for p in dbsnp_paths(reflib, build_list) if p.exists() or p.is_symlink()
        ]
        removed = remove([*found, *locks])
    return [path for path in removed if path not in locks]


def microarray_target_paths(reflib: str) -> list[Path]:
    """The removable microarray templates & all-sites targets directory plus any
    legacy All_SNPs_<build>_ref.tab.gz targets built by older releases."""
    names = [n for n in annotation_vcf_names("") if n.startswith("All_SNPs_")]
    directories = tuple(
        d
        for d in (
            Path(reflib),
            *download_dirs(reflib),
            Path(reflib, "microarray"),
            Path(reflib, "genomes", "microarray"),
        )
        if read_scope.may_follow(d)
    )
    paths: list[Path] = []
    microarray_dir = Path(reflib, "microarray")
    if read_scope.may_follow(microarray_dir):
        paths.append(microarray_dir)
    paths.extend(
        sidecar
        for directory in directories
        for name in names
        for sidecar in (
            *_with_sidecars(directory / name),
            directory / f"{name}.lock",
            directory / f"{name}.lock.guard",
        )
    )
    return paths


def vep_release_paths(
    cache_root: Path, species: str, release: str, assembly: str
) -> list[Path]:
    """One release and assembly of the cache, and its tarball if a download
    of it was left in the cache folder."""
    tarball = cache_root / f"{species}_vep_{release}_{assembly}.tar.gz"
    return [
        cache_root / species / f"{release}_{assembly}",
        *_with_sidecars(tarball),
        Path(f"{tarball}.CHECKSUMS"),
    ]


def genome_paths(fasta: Path) -> list[Path]:
    """What a genome leaves beside its FASTA: the FASTA, a partial download,
    its unconditional indexes (saved minimap2 files are checked separately),
    its sequence dictionary and their run manifests, and staging from an
    interrupted replacement or index build. Not its N counts, which the library bootstrap
    ships for every catalog genome."""
    from .index_paths import fasta_prefix

    made = [
        fasta,
        *managed_genome_files(fasta),
        Path(fasta_prefix(fasta) + ".dict"),
    ]
    name = escape(fasta.name)
    arrays = sorted(
        p
        for p in fasta.parent.glob(f"{name}.wgse-sa*")
        if not p.name.endswith(MANIFEST_SUFFIX)
    )
    return list(
        dict.fromkeys(
            [
                *made,
                *(
                    m
                    for target in (*made, *arrays)
                    for m in (manifest_path(target), *_manifests(target))
                ),
                *arrays,
                *sorted(fasta.parent.glob(f"{name}.wgse-sa*")),
                *_staging_folders(fasta),
                genome_restart_dir(fasta),
            ]
        )
    )


def _staging_folders(fasta: Path) -> list[Path]:
    """The folders aligner index builds stage in beside ``fasta``."""
    name = escape(fasta.name)
    return sorted(
        path
        for pattern in (
            f".{name}.mmi-index-*",
            f".{name}.bwa-index-*",
            f".{name}.bwa-mem2-index-*",
            f".{name}.bwa-mem2-download",
        )  # fmt: skip
        for path in fasta.parent.glob(pattern)
        if path.is_dir() and not path.is_symlink()
    )


def _size(path: Path) -> int:
    """The bytes deleting ``path`` frees: a link's are its target's to keep."""
    if path.is_symlink():
        return 0
    if path.is_dir():
        return sum(p.lstat().st_size for p in path.rglob("*") if p.is_file())
    return path.stat().st_size


def genome_removal_token(
    folder: Path,
    name: str,
    *,
    library: Path | None = None,
    active_library: str | None = None,
) -> str | None:
    """Identify the catalog entry as listed and the active library at that time."""
    if not read_scope.may_follow(folder):
        return None
    fasta = folder.resolve() / name
    files = []
    for path in (fasta, Path(f"{fasta}.partial")):
        with contextlib.suppress(FileNotFoundError):
            stat = path.lstat()
            files.append(
                (path.name, stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
            )
    if not files:
        return None
    active = Path(active_library or configured_reference_library(settings)).resolve()
    source_library = (library or folder.parent).resolve()
    payload = (str(active), str(source_library), str(fasta), files)
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


def remove_genome(
    folder: Path, name: str, *, library: Path | None = None, expected: str | None = None
) -> dict[Path, int]:
    """Delete genome file ``name`` and what it left in the genomes ``folder``
    (``genome_paths``); return each deleted path with the bytes it freed.

    Only entries of ``folder`` itself are deleted, a link as the link. A
    folder among them other than recognized staging, or a reference another
    run is replacing or indexing, is refused before anything is deleted."""
    plain = name == Path(name).name == PureWindowsPath(name).name
    if not plain or name in ("", ".", ".."):
        raise UsageError(f"{name!r} is not a genome file name.")
    if not folder.is_dir():
        if expected is not None:
            raise UsageError(
                "The reference entry has changed; refresh the inventory before removing it."
            )
        return {}
    fasta = Path(os.path.realpath(folder), name)
    if not read_scope.may_follow(fasta.parent):
        raise WGSExtractError(
            "The reference genomes folder is outside the allowed folders."
        )
    replacement = genome_restart_dir(fasta)
    if library is None:
        library = folder.parent
    locks = genome_index_locks(fasta)
    guards = [Path(f"{lock}.guard") for lock in locks]
    ours = [guard for guard in guards if not guard.exists()]
    deleted = False
    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(reference_work_lock(fasta, timeout=10))
            # Holding each lock's guard keeps a builder from starting meanwhile.
            for lock in locks:
                stack.enter_context(exclusive_lock(lock, timeout=10))
                if held(str(lock)):
                    raise WGSExtractError(
                        f"Another run is building {lock.name.removesuffix('.lock')}"
                        f" ({lock}); delete {name} once it has finished."
                    )
            # Hash large index pairs before locking settings.
            pairs = verified_indexes(fasta)
            config = get_config_path().resolve()
            try:
                config = stack.enter_context(shared_file_lock(config, timeout=10))
            except OSError as error:
                # Legacy deletes may use an administrator-managed config.
                if (
                    expected is not None
                    or error.errno not in {errno.EACCES, errno.EPERM, errno.EROFS}
                    or os.access(config.parent, os.W_OK)
                ):
                    raise
            try:
                persisted = read_toml(config)
            except FileNotFoundError:
                persisted = {}
            source_library = library.resolve()
            if expected is not None:
                active = configured_reference_library(persisted)
                if (
                    genome_removal_token(
                        fasta.parent,
                        name,
                        library=source_library,
                        active_library=active,
                    )
                    != expected
                    or Path(reference_genomes_dir(library, config=persisted)).resolve()
                    != fasta.parent
                ):
                    raise UsageError(
                        "The reference entry has changed; refresh the inventory before removing it."
                    )
            configured = persisted.get("reference_fasta", persisted.get("ref"))
            if any(
                is_configured_reference(fasta, reference, include_dictionary=True)
                for reference in (configured, settings.get("reference_fasta"))
            ):
                raise UsageError(
                    f"{name} or its dictionary is used by the configured reference_fasta; select another reference first."
                )
            found = [p for p in genome_paths(fasta) if p.exists() or p.is_symlink()]
            staging = {*_staging_folders(fasta), replacement}
            sources = genome_source_manifest_folder(source_library, name)
            if (
                read_scope.may_follow(sources)
                and sources.resolve() == sources
                and sources.is_dir()
            ):
                found.append(sources)
                staging.add(sources)
            for path in found:
                if path.is_dir() and not path.is_symlink() and path not in staging:
                    raise WGSExtractError(f"{path} is a folder; not deleting {name}.")
            sizes = {path: _size(path) for path in found}
            index_sizes = remove_verified_indexes(pairs)
            removed = remove([*found, *locks])
            deleted = True
    finally:
        # Guards outlive their locks, so they go once released: all of them
        # with the genome (a builder starting now has no FASTA to index), else
        # only those this call made.
        for guard in guards if deleted else ours:
            guard.unlink(missing_ok=True)
    return index_sizes | {path: sizes[path] for path in removed if path in sizes}


def remove_test_genome(datasets: Path) -> dict[Path, int]:
    """Delete the test genome's folder, its zip with any partial download of
    it and an interrupted install; then ``.downloads`` if left empty. Return
    each deleted path with the bytes it freed; a link goes as the link."""
    zip_path = mini_genome.archive(datasets)
    found = [
        path
        for path in (
            mini_genome.folder(datasets),
            mini_genome.staging(datasets),
            *_with_sidecars(zip_path),
        )
        if path.exists() or path.is_symlink()
    ]
    sizes = {path: _size(path) for path in found}
    removed = remove(found, [mini_genome.downloads(datasets)])
    return {path: sizes[path] for path in removed}


def remove(paths: Iterable[Path], made_folders: Iterable[Path] = ()) -> list[Path]:
    """Delete each existing file or folder of ``paths``, then each of
    ``made_folders`` that is left empty; return what was deleted."""
    removed = []
    try:
        for path in paths:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            elif path.is_file() or path.is_symlink():
                path.unlink()
            else:
                continue
            logging.info(f"Deleted {path}")
            removed.append(path)
        for folder in made_folders:
            if (
                not folder.is_symlink()
                and folder.is_dir()
                and not any(folder.iterdir())
            ):
                folder.rmdir()
    except OSError as e:
        raise WGSExtractError(f"Could not delete {e.filename}: {e.strerror}") from e
    return removed
