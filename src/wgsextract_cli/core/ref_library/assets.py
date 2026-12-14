import errno
import hashlib
import io
import json
import os
import re
import stat
import sys
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from fnmatch import fnmatch
from glob import escape
from itertools import islice
from os import fspath
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple

from wgsextract_cli.core import execution_context, online_only, read_scope
from wgsextract_cli.core.builds import (
    BUILD_PATH_TOKENS,
    build_from_chr1_length,
    build_from_path,
    canonical_build,
)
from wgsextract_cli.core.constants import REFERENCE_MODELS
from wgsextract_cli.core.dataless_io import (
    with_dataless_materialization,
    without_dataless_materialization,
)
from wgsextract_cli.core.file_lock import shared_file_lock
from wgsextract_cli.core.paths import (
    PathInput,
    absolute_path,
    append_suffix,
    dataless_read_refused,
    expand_path,
    is_cloud_offline,
)
from wgsextract_cli.core.ref_library.layout import download_dirs

if sys.platform == "win32":
    from wgsextract_cli.core import windows_no_reparse as _windows_no_reparse
else:
    _windows_no_reparse = None

FASTA_EXTENSIONS = (
    ".fa", ".fasta", ".fna", ".fa.gz", ".fasta.gz", ".fna.gz",
    ".fa.bgz", ".fasta.bgz", ".fna.bgz",
)  # fmt: skip
FASTA_SUFFIX_RE = re.compile(r"\.(fa|fasta|fna)(\.gz)?$", re.IGNORECASE)
# Genome-wide SNP targets. Not the bootstrap's snps_<build>.vcf.gz: it holds only
# Y-chromosome SNPs (for Y-DNA work), so a microarray kit made from it is empty.
TARGET_PATTERNS = (
    "All_SNPs*.tab.gz",
    "All_SNPs*.vcf.gz",
    "common_all.vcf.gz",
)


def build_hint(*values: PathInput | None) -> str:
    """Infer a build from file/folder names, never their ancestor directories."""
    for value in values:
        if not value:
            continue
        build = build_from_path(Path(value).name)
        if build:
            return build
    return ""


def is_fasta_path(path: PathInput) -> bool:
    return fspath(path).lower().endswith(FASTA_EXTENSIONS)


def fasta_prefix(fasta: PathInput) -> str:
    """Strip the FASTA extension: ref/hg38.fa.gz -> ref/hg38."""
    return FASTA_SUFFIX_RE.sub("", fspath(fasta))


# A genome's download state beside its FASTA, which no tool reads.
DOWNLOAD_STATE_SIDECARS = (".partial", ".partial.source", ".partial.segments")
# Files made from a genome's FASTA beside it: download state, indexes, aligner indexes.
GENOME_SIDECARS = (
    *DOWNLOAD_STATE_SIDECARS,
    ".fai", ".gzi", ".dict", ".alt",
    ".amb", ".ann", ".bwt", ".pac", ".sa", ".bwa.pending", ".bwa.complete",
    ".0123", ".bwt.2bit.64", ".bwa-mem2.pending", ".bwa-mem2.complete",
)  # fmt: skip


MAX_INDEX_BYTES = 8 << 20


class ReferenceProbe(NamedTuple):
    """Metadata bounds: open no oversized or nonregular index or manifest,
    and select only from complete listings of up to ``max_entries`` entries.
    Raise :class:`ReferenceProbeLimit` rather than skipping a candidate.
    ``max_index_bytes=None`` keeps execution's streaming metadata reads."""

    max_index_bytes: int | None = MAX_INDEX_BYTES
    max_entries: int = 256


# Retry entry-limited searches with a complete listing (islice takes one more
# than the bound), while still bounding metadata reads.
DISCLOSURE_PROBE = ReferenceProbe(max_entries=sys.maxsize - 1)


class ReferenceProbeLimit(Exception):
    """A reference index or folder ``path`` beyond the probe's bounds, or an
    input VCF whose build only its records tell."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"{path} is beyond the reference probe's bounds")
        self.path = path


def _raise_if_metadata_refused(
    error: OSError, path: Path, probe: ReferenceProbe | None
) -> None:
    if probe is not None and dataless_read_refused(error):
        raise ReferenceProbeLimit(path) from error


@contextmanager
def _open_pinned_regular_binary(
    path: Path,
    probe: ReferenceProbe | None,
    *,
    allow_online_only: bool = False,
) -> Iterator[BinaryIO]:
    """Open an authorized reference metadata file through a pinned parent without
    following symlinks, verifying the opened FD is a local regular file and holding
    the no-materialization guard active through resolution and unapproved reads."""
    max_bytes = probe.max_index_bytes if probe is not None else None
    with without_dataless_materialization():
        resolved = read_scope.resolve_allowed(path)
        if (
            resolved is None
            or not online_only.may_read(path)
            or not online_only.may_read(resolved)
        ):
            raise OSError(
                errno.EACCES, "reference metadata path not allowed", str(path)
            )
        approved = (not online_only.is_local_reads_only()) and (
            allow_online_only
            or execution_context.has_online_only_approval(path)
            or execution_context.has_online_only_approval(resolved)
        )
        if not approved and execution_context.is_unapproved_online_only(resolved):
            raise OSError(errno.EACCES, "reference metadata is online-only", str(path))

        read_guard = with_dataless_materialization() if approved else nullcontext()
        with read_guard:
            if _windows_no_reparse is not None:
                if not _windows_no_reparse.on_local_drive(resolved):
                    raise OSError(
                        errno.EACCES,
                        "non-local reference metadata path refused",
                        str(path),
                    )
                anchor = Path(f"{resolved.drive}\\")
                parts = tuple(resolved.parts[1:])
                with _windows_no_reparse.open_windows_viewer(
                    anchor,
                    parts,
                    share_write=True,
                    share_delete=True,
                    check_offline=not approved,
                ) as stream:
                    fd_info = os.fstat(stream.fileno())
                    if stat.S_ISDIR(fd_info.st_mode):
                        raise IsADirectoryError(path)
                    if not stat.S_ISREG(fd_info.st_mode):
                        if max_bytes is not None:
                            raise ReferenceProbeLimit(path)
                        raise OSError(errno.EINVAL, "not a regular file", str(path))
                    if not approved and is_cloud_offline(fd_info):
                        raise OSError(errno.EACCES, "online-only file", str(path))
                    if max_bytes is not None and fd_info.st_size > max_bytes:
                        raise ReferenceProbeLimit(path)
                    yield stream
                return

            cloexec = getattr(os, "O_CLOEXEC", 0)
            o_directory = getattr(os, "O_DIRECTORY", 0)
            o_nofollow = getattr(os, "O_NOFOLLOW", 0)
            o_nonblock = getattr(os, "O_NONBLOCK", 0)
            # Conda-forge Python on macOS may omit os.O_SEARCH even though XNU supports it
            # (O_EXEC | O_DIRECTORY = 0x40100000); use it so 0o111 ancestor dirs open safely.
            dir_search = getattr(
                os,
                "O_SEARCH",
                0x40100000
                if sys.platform == "darwin"
                else getattr(os, "O_PATH", os.O_RDONLY),
            )
            if not (os.open in os.supports_dir_fd and o_directory and o_nofollow):
                raise OSError(
                    errno.ENOSYS, "pinned directory open unavailable", str(path)
                )

            segments = [seg for seg in resolved.parts if seg not in ("", "/")]
            if not segments:
                raise OSError(
                    errno.ENOENT, "invalid reference metadata path", str(path)
                )

            dir_fd = -1
            file_fd = -1
            stream_out: BinaryIO | None = None
            try:
                dir_fd = os.open("/", dir_search | o_directory | cloexec)
                for seg in segments[:-1]:
                    if seg in (".", ".."):
                        raise OSError(errno.ELOOP, "invalid path segment", str(path))
                    next_fd = os.open(
                        seg,
                        dir_search | o_directory | o_nofollow | cloexec,
                        dir_fd=dir_fd,
                    )
                    os.close(dir_fd)
                    dir_fd = next_fd
                leaf = segments[-1]
                pre_info = os.stat(leaf, dir_fd=dir_fd, follow_symlinks=False)
                if stat.S_ISLNK(pre_info.st_mode):
                    raise OSError(errno.ELOOP, "symlink refused", str(path))
                if stat.S_ISDIR(pre_info.st_mode):
                    raise IsADirectoryError(path)
                if not stat.S_ISREG(pre_info.st_mode):
                    if max_bytes is not None:
                        raise ReferenceProbeLimit(path)
                    raise OSError(errno.EINVAL, "not a regular file", str(path))
                if not approved and is_cloud_offline(pre_info):
                    raise OSError(errno.EACCES, "online-only file", str(path))
                if max_bytes is not None and pre_info.st_size > max_bytes:
                    raise ReferenceProbeLimit(path)

                file_fd = os.open(
                    leaf,
                    os.O_RDONLY | o_nofollow | o_nonblock | cloexec,
                    dir_fd=dir_fd,
                )
                os.close(dir_fd)
                dir_fd = -1

                fd_info = os.fstat(file_fd)
                if not stat.S_ISREG(fd_info.st_mode):
                    if max_bytes is not None:
                        raise ReferenceProbeLimit(path)
                    raise OSError(errno.EINVAL, "not a regular file", str(path))
                if (
                    fd_info.st_dev != pre_info.st_dev
                    or fd_info.st_ino != pre_info.st_ino
                ):
                    raise OSError(errno.ELOOP, "file replaced during open", str(path))
                if not approved and is_cloud_offline(fd_info):
                    raise OSError(errno.EACCES, "online-only file", str(path))
                if max_bytes is not None and fd_info.st_size > max_bytes:
                    raise ReferenceProbeLimit(path)

                stream_out = os.fdopen(file_fd, "rb")
                file_fd = -1
                yield stream_out
            finally:
                if stream_out is not None:
                    stream_out.close()
                if file_fd >= 0:
                    os.close(file_fd)
                if dir_fd >= 0:
                    os.close(dir_fd)


@contextmanager
def _open_reference_metadata(
    path: Path,
    probe: ReferenceProbe | None,
    *,
    allow_online_only: bool = False,
) -> Iterator[io.TextIOBase]:
    max_bytes = probe.max_index_bytes if probe is not None else None
    with _open_pinned_regular_binary(
        path, probe, allow_online_only=allow_online_only
    ) as stream:
        if max_bytes is None:
            with io.TextIOWrapper(stream, encoding="utf-8") as text_stream:
                yield text_stream
            return
        # The file may grow after stat(); bound the actual read too.
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ReferenceProbeLimit(path)
    with io.StringIO(raw.decode("utf-8"), newline=None) as text:
        yield text


def genome_restart_dir(fasta: Path) -> Path:
    return fasta.with_name(f".{fasta.name}.restart")


def genome_restart_target(fasta: Path, url: str) -> Path:
    source = hashlib.sha256(url.encode()).hexdigest()
    return genome_restart_dir(fasta) / source / fasta.name


@contextmanager
def reference_work_lock(fasta: Path, timeout: float = 1800) -> Iterator[None]:
    with shared_file_lock(
        genome_restart_dir(fasta),
        timeout=timeout,
        follow_symlinks=False,
        busy_with=f"installing, indexing, verifying or removing {fasta.name}",
    ):
        yield


def genome_index_locks(fasta: Path) -> tuple[Path, ...]:
    return tuple(
        Path(f"{fasta}{suffix}") for suffix in (".bwa-index.lock", ".dense-sa.lock")
    )


def reference_dict_path(fasta: PathInput) -> str:
    """Sequence dictionary path GATK/Picard expect: hg38.fa.gz -> hg38.dict."""
    return fasta_prefix(fasta) + ".dict"


def genome_asset_bytes(fasta: Path) -> int:
    """Local regular files for the FASTA, partial download and indexes."""
    from wgsextract_cli.core import read_scope

    if not read_scope.may_follow(fasta.parent):
        return 0
    files = {
        fasta,
        Path(reference_dict_path(fasta)),
        *(Path(f"{fasta}{suffix}") for suffix in GENOME_SIDECARS),
        *fasta.parent.glob(f"{escape(fasta.name)}.wgse-sa[0-9]*"),
    }
    sizes = 0
    for path in files:
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(metadata.st_mode):
            sizes += metadata.st_size
    return sizes


def _parse_sq_line(line: str) -> dict[str, str] | None:
    if not line.startswith("@SQ"):
        return None
    return dict(
        field.split(":", 1)
        for field in line.rstrip("\r\n").split("\t")[1:]
        if ":" in field
    )


def header_sequences(header: str) -> list[dict[str, str]]:
    """The tags (SN, LN, M5, ...) of each @SQ line in a SAM header or .dict."""
    rows: list[dict[str, str]] = []
    for line in header.splitlines():
        if (row := _parse_sq_line(line)) is not None:
            rows.append(row)
    return rows


def sequence_dictionary(fasta: PathInput) -> list[dict[str, str]] | None:
    """A FASTA's @SQ tags from its .dict, else from samtools dict (which reads
    the whole FASTA to compute each sequence's M5); None if neither works."""
    import subprocess

    from wgsextract_cli.core.utils import run_command

    dict_path = Path(reference_dict_path(fasta))
    try:
        if dict_path.is_file():
            with online_only.reference_read(dict_path):
                text = dict_path.read_text(encoding="utf-8")
        else:
            with online_only.reference_read(fasta):
                cmd = ["samtools", "dict", fspath(fasta)]
                text = run_command(cmd, capture_output=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return header_sequences(text) or None


def n_count_paths(fasta: PathInput, outdir: PathInput | None = None) -> tuple[str, str]:
    """Return the (_ncnt.csv, _nbin.csv) sidecar paths for a FASTA."""
    prefix = fasta_prefix(fasta)
    if outdir:
        prefix = str(Path(outdir, Path(prefix).name))
    return prefix + "_ncnt.csv", prefix + "_nbin.csv"


def default_reference_library() -> str:
    from wgsextract_cli.core.runtime import shared_data_root

    return str(shared_data_root() / "reference")


def _path_key(path: PathInput) -> str:
    return os.path.normcase(str(absolute_path(expand_path(fspath(path)))))


def _same_reference_file(left: Path, right: Path) -> bool:
    if left.resolve() == right.resolve():
        return True
    try:
        return left.samefile(right)
    except FileNotFoundError:
        return False


def is_configured_reference(
    fasta: Path, configured: object, *, include_dictionary: bool = False
) -> bool:
    """Whether the selected reference FASTA would be affected by removal."""
    if not isinstance(configured, str) or not configured:
        return False
    active = Path(expand_path(configured))
    return _same_reference_file(active, fasta) or (
        include_dictionary
        and _same_reference_file(
            Path(reference_dict_path(active)), Path(reference_dict_path(fasta))
        )
    )


def configured_reference_library(config: Mapping[str, object]) -> str:
    """The active reference library, using the same fallback as inventory."""
    library = config.get("reference_library", config.get("reflib"))
    if isinstance(library, str) and library:
        return str(absolute_path(expand_path(library)))
    fasta = config.get("reference_fasta", config.get("ref"))
    if isinstance(fasta, str) and fasta:
        path = absolute_path(expand_path(fasta))
        if path.is_dir():
            return str(path)
        if path.is_file():
            separate = config.get("reference_genome_library")
            if isinstance(separate, str) and _path_key(path.parent) == _path_key(
                separate
            ):
                return default_reference_library()
            return _default_library_of_genomes_dir(path.parent) or str(path.parent)
    return default_reference_library()


# A workspace's standard reference data folder, whose genomes go beside it.
STANDARD_LIBRARY_NAME = "reference"
GENOMES_DIR_NAME = "genomes"


def _has_entries(folder: Path) -> bool:
    try:
        if not read_scope.may_follow(folder) or not online_only.may_read(folder):
            return False
        with os.scandir(folder) as listing:
            return next(listing, None) is not None
    except OSError:
        return False


def default_genomes_dir(reflib: PathInput) -> str:
    """Where a library keeps its genomes without reference_genome_library: a
    workspace's reference/ keeps them in the genomes/ folder beside it, so the
    reference data and the genomes are sized and moved apart. Any other library,
    or one still holding genomes in the WGSE v4 layout (<reflib>/genomes),
    keeps them in <reflib>/genomes."""
    library = absolute_path(expand_path(fspath(reflib)))
    nested = library / GENOMES_DIR_NAME
    if library.name.lower() != STANDARD_LIBRARY_NAME or _has_entries(nested):
        return str(nested)
    return str(library.parent / GENOMES_DIR_NAME)


def reference_genomes_dir(
    reflib: PathInput, *, config: Mapping[str, object] | None = None
) -> str:
    """The folder holding a reference library's genomes and the files made from
    them: the configured reference_genome_library for the configured library
    (or for any library when reference_library is unset), else
    default_genomes_dir. Only reference genomes are ever written there."""
    from wgsextract_cli.core.config import settings

    values = settings if config is None else config
    configured = values.get("reference_genome_library")
    if isinstance(configured, str) and configured:
        library = values.get("reference_library", values.get("reflib"))
        if not library or _path_key(str(library)) == _path_key(reflib):
            return str(absolute_path(expand_path(configured)))
    return default_genomes_dir(reflib)


def library_of_genomes_dir(folder: PathInput) -> str | None:
    """The library whose genomes ``folder`` holds: the configured library for the
    configured reference_genome_library, the reference/ beside a ``genomes``
    folder that keeps its genomes there, the parent of any other ``genomes``
    folder, else None."""
    from wgsextract_cli.core.config import settings

    configured = settings.get("reference_genome_library")
    if (
        isinstance(configured, str)
        and configured
        and _path_key(folder) == _path_key(configured)
    ):
        return resolve_reference_library()
    return _default_library_of_genomes_dir(absolute_path(expand_path(fspath(folder))))


def _default_library_of_genomes_dir(path: Path) -> str | None:
    if path.name.lower() != GENOMES_DIR_NAME:
        return None
    sibling = path.parent / STANDARD_LIBRARY_NAME
    if (
        read_scope.may_follow(sibling)
        and sibling.is_dir()
        and _path_key(default_genomes_dir(sibling)) == _path_key(path)
    ):
        return str(sibling)
    return str(path.parent)


def reference_library_of(path: PathInput) -> str:
    """The library a ``--ref`` names: a FASTA's folder (the library whose
    genomes folder holds it), else ``path`` itself."""
    absolute = absolute_path(expand_path(fspath(path)))
    if not absolute.is_file():
        return str(absolute)
    folder = absolute.parent
    return library_of_genomes_dir(folder) or str(folder)


def resolve_reference_library(explicit: PathInput | None = None) -> str:
    """Explicit path, else configured reference_library, else <repo>/reference."""
    from wgsextract_cli.core.config import settings

    configured = settings.get("reference_library")
    reflib = explicit or (str(configured) if configured else None)
    return str(absolute_path(expand_path(reflib or default_reference_library())))


def resolve_status_library(ref: Path | None) -> str:
    """``ref``, else config reference_library, else reference_fasta's library,
    else the default library."""
    from wgsextract_cli.core.config import settings

    if ref:
        return reference_library_of(ref)
    return configured_reference_library(settings)


def read_fai_lengths(
    fasta: PathInput,
    *,
    allow_online_only: bool = False,
    probe: ReferenceProbe | None = None,
) -> dict[str, int]:
    """Contig lengths from the FASTA's .fai index; empty if it is missing,
    unreadable, or online-only without this job's approval (unless
    ``allow_online_only``, a caller's own consent for this index)."""
    lengths: dict[str, int] = {}
    index = append_suffix(fasta, ".fai")
    if (
        not read_scope.may_follow(index)
        or not online_only.may_read(index)
        or (
            not allow_online_only and execution_context.is_unapproved_online_only(index)
        )
    ):
        return lengths
    try:
        with _open_reference_metadata(
            Path(index), probe, allow_online_only=allow_online_only
        ) as fai:
            for line in fai:
                cols = line.split("\t")
                if len(cols) >= 2:
                    lengths[cols[0]] = int(cols[1])
    except OSError as error:
        _raise_if_metadata_refused(error, Path(index), probe)
        return {}
    except ValueError:
        return {}
    return lengths


def online_only_fasta_candidates(
    fasta: Path, *, include_gzi: bool = False
) -> tuple[Path, ...]:
    """Files admission discloses and FASTA readers check, excluding aligner indexes."""
    from .download_manifest import manifest_path

    candidates = [
        fasta,
        Path(f"{fasta}.fai"),
        Path(reference_dict_path(fasta)),
        manifest_path(fasta),
    ]
    if include_gzi or fasta.name.casefold().endswith((".gz", ".bgz", ".bgzf")):
        candidates.extend(online_only.fasta_index_candidates(fasta)[1:])
    return tuple(candidates)


def reference_files(fasta: PathInput) -> tuple[Path, ...]:
    """``fasta`` and the files made from it beside it that tools read: its
    indexes, sequence dictionary, aligner indexes and wgse-bwa's dense
    suffix-array files (whose capability probe checksums them), by the names
    wgse-bwa reads for a BWA index, without listing the folder."""
    from wgsextract_cli.core.dense_suffix_array import INTERVALS, side_file

    indexes = online_only.fasta_index_candidates(Path(fasta))
    return (
        Path(fasta),
        Path(reference_dict_path(fasta)),
        *indexes,
        *(
            Path(f"{fasta}{suffix}")
            for suffix in GENOME_SIDECARS
            if suffix not in (*DOWNLOAD_STATE_SIDECARS, ".fai", ".gzi")
        ),
        *(side_file(fspath(fasta), interval) for interval in INTERVALS),
    )


def refuse_unapproved_online_only_reference(fasta: PathInput) -> None:
    """Stop a tool before it reads an unapproved online-only FASTA or sidecar."""
    context = execution_context.current()
    if context.cli_run:
        online_only.refuse_cli_reference_reads(reference_files(fasta))
    if not context.server_job:
        return
    for path in reference_files(fasta):
        if execution_context.is_unapproved_online_only(path):
            from wgsextract_cli.core.utils import UsageError

            # Only a server job gets here: name its ref field, not --ref.
            raise UsageError(
                f"{path.name} is online-only, and this job wasn't allowed to "
                f"download it. Make it available on this device, or choose "
                f"{Path(fasta).name} as ref so the job can ask first."
            )


def fasta_build(fasta: PathInput, *, probe: ReferenceProbe | None = None) -> str | None:
    """The build a FASTA declares itself to be ("hg19", "hg38" or "t2t"), from
    its indexes (``fasta_index_build``), the description on its first header
    line, then its name; None when nothing names one. Nothing here reads the
    sequence."""
    return (
        fasta_index_build(fasta, probe=probe)
        or build_from_path(_fasta_description(fasta, probe=probe))
        or build_from_path(Path(fasta).name)
    )


def read_dict_sequences(
    fasta: PathInput, *, probe: ReferenceProbe | None = None
) -> list[dict[str, str]]:
    """@SQ tag rows from a FASTA's local .dict, respecting probe/online-only bounds."""
    dict_path = Path(reference_dict_path(fasta))
    try:
        readable = (
            read_scope.may_follow(dict_path)
            and online_only.may_read(dict_path)
            and not execution_context.is_unapproved_online_only(dict_path)
            and dict_path.is_file()
        )
        if not readable:
            return []
        with _open_reference_metadata(dict_path, probe) as stream:
            rows: list[dict[str, str]] = []
            for line in stream:
                if (row := _parse_sq_line(line)) is not None:
                    rows.append(row)
            return rows
    except OSError as error:
        _raise_if_metadata_refused(error, dict_path, probe)
        return []
    except UnicodeDecodeError:
        return []


def fasta_index_build(
    fasta: PathInput,
    *,
    lengths: dict[str, int] | None = None,
    probe: ReferenceProbe | None = None,
) -> str | None:
    """Identify a FASTA from indexed contig lengths, a catalog signature or
    a .dict assembly tag; never from its name or description."""
    lengths = lengths or read_fai_lengths(fasta, probe=probe)
    if build := build_from_chr1_length(lengths):
        return build
    dictionary = read_dict_sequences(fasta, probe=probe)
    lengths = lengths or {
        row["SN"]: int(row["LN"])
        for row in dictionary
        if "SN" in row and row.get("LN", "").isdigit()
    }
    if build := build_from_chr1_length(lengths):
        return build
    if lengths and (model := REFERENCE_MODELS.get(sequence_signature(lengths))):
        if build := canonical_build(model[0]):
            return build
    assemblies = {
        canonical_build(row["AS"]) or build_from_path(row["AS"])
        for row in dictionary
        if "AS" in row
    } - {None}
    return next(iter(assemblies)) if len(assemblies) == 1 else None


def _fasta_description(fasta: PathInput, *, probe: ReferenceProbe | None = None) -> str:
    """The text after the name on a FASTA's first header line, such as
    Ensembl's "dna:chromosome chromosome:GRCh38:1:..." or NCBI's
    "Homo sapiens chromosome 1, GRCh38.p14 Primary Assembly". A probe reads
    only a regular file: opening a FIFO would block."""
    import gzip
    import zlib

    path = fspath(fasta)
    if (
        not read_scope.may_follow(path)
        or not online_only.may_read(path)
        or execution_context.is_unapproved_online_only(path)
    ):
        return ""
    if probe is not None and not Path(path).is_file():
        return ""
    target = Path(path)
    try:
        with (
            gzip.open(target, "rb")
            if path.lower().endswith(".gz")
            else target.open("rb")
        ) as handle:
            line = handle.readline(4096)
    except OSError as error:
        _raise_if_metadata_refused(error, Path(path), probe)
        return ""
    except (EOFError, zlib.error):
        return ""
    parts = line[1:].decode("utf-8", "replace").split(None, 1)
    return parts[1].strip() if line.startswith(b">") and len(parts) == 2 else ""


def sequence_signature(contig_lengths: dict[str, int]) -> str:
    """WGS Extract SN/LN signature, the same value calculate_bam_md5 gives a BAM header."""
    from wgsextract_cli.core.variant_files import calculate_bam_md5

    header = "".join(
        f"@SQ\tSN:{name}\tLN:{length}\n" for name, length in contig_lengths.items()
    )
    return calculate_bam_md5("", header=header)


def verify_sequence_signature(
    filename: str, lengths: dict[str, int], expected: str
) -> str:
    """Check the catalog's SN/LN signature (not a checksum of FASTA bytes)."""
    from wgsextract_cli.core.utils import WGSExtractError

    signature = sequence_signature(lengths)
    if signature != expected:
        raise WGSExtractError(
            f"{filename} does not match the catalog sequence dictionary "
            f"(expected signature {expected}, found {signature}). The file is "
            "a different build or patch level than the catalog entry."
        )
    return signature


def fasta_signature(
    fasta: PathInput, *, probe: ReferenceProbe | None = None
) -> str | None:
    lengths = read_fai_lengths(fasta, probe=probe)
    return sequence_signature(lengths) if lengths else None


def _candidate_confirms_chry_m5(
    candidate: str, expected_chry_m5: str, probe: ReferenceProbe | None
) -> bool:
    """Whether a differently-named FASTA's local .dict confirms chrY M5."""
    from wgsextract_cli.core.ref_library.mitochondrial import header_md5

    dict_path = Path(reference_dict_path(candidate))
    if (
        not read_scope.may_follow(dict_path)
        or not online_only.may_read(dict_path)
        or execution_context.is_unapproved_online_only(dict_path)
        or not dict_path.is_file()
    ):
        return False
    try:
        with _open_reference_metadata(dict_path, probe) as handle:
            text = handle.read(256 * 1024)
    except OSError:
        return False
    return header_md5(text, "chrY") == expected_chry_m5


def find_fasta_by_signature(
    directories: Iterable[PathInput],
    signature: str,
    *,
    header: str = "",
    probe: ReferenceProbe | None = None,
) -> str | None:
    """Find an indexed FASTA whose sequence dictionary matches a BAM/CRAM
    signature. When ``header`` disambiguates a shared CHM13 v2.0 signature
    (masked vs unmasked via chrY M5 or explicit filename), prefer the matching
    filename and reject the conflicting variant. When CHM13 v2.0 is ambiguous
    and multiple variants are installed, return ``None`` rather than guessing."""
    preferred = ""
    expected_chry_m5: str | None = None
    chm13_sig = "ed9f80c8e04c461cba35dd1b85a2e2e8"
    chm13_variants = frozenset({"chm13v2.0_maskedY.fa.gz", "chm13v2.0.fa.gz"})
    from wgsextract_cli.core.ref_library.models import (
        CHM13_CHRY_MASKED_MD5,
        CHM13_CHRY_UNMASKED_MD5,
        _chm13_v2_variant_for_name,
        identify_reference,
    )

    if header:
        from wgsextract_cli.core.ref_library.mitochondrial import header_md5

        identified = identify_reference(header, signature)
        if identified and identified.fasta:
            preferred = identified.fasta
        chry_m5 = header_md5(header, "chrY")
        if chry_m5 in {CHM13_CHRY_MASKED_MD5, CHM13_CHRY_UNMASKED_MD5}:
            expected_chry_m5 = chry_m5
    strict_chm13 = preferred in chm13_variants
    if signature == chm13_sig and not strict_chm13:
        # Masked and unmasked CHM13 v2.0 share this signature; without chrY M5
        # or an explicit filename, require an explicit --ref rather than guessing.
        return None
    first_match: str | None = None
    for directory in directories:
        for candidate in reference_fasta_candidates(directory, probe=probe):
            if fasta_signature(candidate, probe=probe) != signature:
                continue
            cand_name = Path(candidate).name
            cand_variant = _chm13_v2_variant_for_name(cand_name)
            cand_canonical = cand_variant[1] if cand_variant else cand_name
            if not preferred or cand_name == preferred or cand_canonical == preferred:
                return candidate
            if strict_chm13:
                if cand_canonical in chm13_variants:
                    continue  # Never return the opposite masked/unmasked CHM13 variant.
                if expected_chry_m5 and _candidate_confirms_chry_m5(
                    candidate, expected_chry_m5, probe
                ):
                    return candidate
                continue
            if first_match is None:
                first_match = candidate
    return first_match


def library_fasta_by_signature(
    signature: str, *, header: str = "", probe: ReferenceProbe | None = None
) -> str | None:
    """The FASTA ``find_fasta_by_signature`` finds in the configured reference
    library, else the built-in default one (``resolve_reference_library``)."""
    reflib = resolve_reference_library()
    return find_fasta_by_signature(
        [reflib, reference_genomes_dir(reflib)], signature, header=header, probe=probe
    )


def find_reference_fasta(
    root: PathInput, *hints: PathInput | None, probe: ReferenceProbe | None = None
) -> str:
    candidates = []
    for directory in [Path(root), Path(reference_genomes_dir(root))]:
        candidates.extend(reference_fasta_candidates(directory, probe=probe))
    return select_reference_fasta(candidates, *hints)


def resolve_input_reference_fasta(
    input_path: PathInput | None, *, probe: ReferenceProbe | None = None
) -> str:
    if not input_path:
        return ""
    directory = Path(input_path).parent
    if not directory.is_dir():
        return ""
    manifest_path = directory / "manifest.json"
    if (
        read_scope.may_follow(manifest_path)
        and online_only.may_read(manifest_path)
        and manifest_path.is_file()
        and not execution_context.is_unapproved_online_only(manifest_path)
    ):
        try:
            with _open_reference_metadata(manifest_path, probe) as manifest_file:
                manifest: dict[str, Any] = json.load(manifest_file)
            ref_file = manifest.get("files", {}).get("ref")
            if ref_file:
                candidate = directory / ref_file
                if read_scope.may_follow(candidate) and candidate.is_file():
                    return str(candidate)
        except OSError as error:
            _raise_if_metadata_refused(error, manifest_path, probe)
        except (json.JSONDecodeError, TypeError, AttributeError):
            pass
    return select_reference_fasta(
        reference_fasta_candidates(directory, probe=probe), input_path
    )


def reference_fasta_candidates(
    directory: PathInput, *, probe: ReferenceProbe | None = None
) -> list[str]:
    return [
        str(file)
        for file in sorted(reference_directory_entries(Path(directory), probe))
        if is_fasta_path(file) and read_scope.may_follow(file) and file.is_file()
    ]


def reference_directory_entries(root: Path, probe: ReferenceProbe | None) -> list[Path]:
    if not read_scope.may_follow(root) or not root.is_dir():
        return []
    if not online_only.may_read(root):
        raise ReferenceProbeLimit(root)
    if probe is None:
        return list(root.iterdir())
    # Path.iterdir() lists the whole folder before yielding its first entry.
    with os.scandir(root) as listing:
        entries = [Path(entry.path) for entry in islice(listing, probe.max_entries + 1)]
    if len(entries) > probe.max_entries:
        raise ReferenceProbeLimit(root)
    return entries


def select_reference_fasta(candidates: list[str], *hints: PathInput | None) -> str:
    if not candidates:
        return ""
    build = build_hint(*hints)
    if build:
        for alias in BUILD_PATH_TOKENS.get(build, (build,)):
            for candidate in candidates:
                name = Path(candidate).name.lower()
                if alias in name and build_from_path(name) == build:
                    return candidate
    if len(candidates) == 1:
        return candidates[0]
    return ""


def find_annotation_vcf(reflib: PathInput, build: str) -> str:
    directories = [
        reflib,
        *map(str, download_dirs(reflib)),
        str(Path(reflib, "microarray")),
        str(Path(reflib, "genomes", "microarray")),
    ]
    names = annotation_vcf_names(build)
    return first_existing_named_file(directories, names)


def annotation_vcf_names(build: str) -> list[str]:
    """Candidate SNP target file names; with a known build, only that build's files."""
    generic = ["All_SNPs.vcf.gz", "common_all.vcf.gz"]
    build_specific = [
        "All_SNPs_hg19_ref.tab.gz",
        "All_SNPs_hg38_ref.tab.gz",
        "All_SNPs_HG19_ref.tab.gz",
        "All_SNPs_HG38_ref.tab.gz",
        "All_SNPs_GRCh37_ref.tab.gz",
        "All_SNPs_GRCh38_ref.tab.gz",
        "All_SNPs_grch37_ref.tab.gz",
        "All_SNPs_grch38_ref.tab.gz",
    ]
    if not build:
        return generic + build_specific
    # A file for another build would silently give wrong-build coordinates.
    tokens = {"hg19": ("hg19", "grch37"), "hg38": ("hg38", "grch38")}.get(
        canonical_build(build) or "", ()
    )
    matching = [n for n in build_specific if any(t in n.lower() for t in tokens)]
    return matching + generic


def find_annotation_resource(
    reflib: PathInput, prefix: str, build: str, extensions: list[str]
) -> str:
    directories = [reflib, *map(str, download_dirs(reflib))]
    patterns: list[str] = []
    if build:
        patterns.extend(f"{prefix}*{build}*{extension}" for extension in extensions)
    patterns.extend(f"{prefix}*{extension}" for extension in extensions)
    return first_matching_file(directories, patterns)


def resolve_input_target_tab(
    input_path: PathInput | None, *, probe: ReferenceProbe | None = None
) -> str:
    if not input_path:
        return ""
    directory = Path(input_path).parent
    if not read_scope.may_follow(directory) or not directory.is_dir():
        return ""
    stem = input_stem(input_path)
    exact = first_existing_file(
        [
            directory / f"{stem}.targets.tab.gz",
            directory / f"{stem}.target.tab.gz",
            directory / f"{stem}.snps.tab.gz",
        ]
    )
    if exact:
        return exact
    return first_matching_file(
        [directory],
        ["*.targets.tab.gz", "*.target.tab.gz", "*.snps.tab.gz", *TARGET_PATTERNS],
        probe=probe,
    )


def find_reference_target_tab(
    reflib: PathInput, build: str, *, probe: ReferenceProbe | None = None
) -> str:
    directories = [
        reflib,
        *map(str, download_dirs(reflib)),
        str(Path(reflib, "microarray")),
        str(Path(reflib, "genomes", "microarray")),
    ]
    names = annotation_vcf_names(build)
    names.sort(key=lambda name: not name.endswith("_ref.tab.gz"))
    named = first_existing_named_file(directories, names)
    if named or build:
        return named
    return first_matching_file(directories, list(TARGET_PATTERNS), probe=probe)


def input_stem(path: PathInput) -> str:
    name = Path(path).name
    for extension in (
        ".vcf.gz",
        ".vcf.bgz",
        ".dfna.gz",
        ".dfna.bgz",
        ".fasta.gz",
        ".fna.gz",
        ".fa.gz",
        ".tsv.gz",
        ".tab.gz",
        ".bam",
        ".cram",
        ".vcf",
        ".bcf",
        ".dfna",
    ):
        if name.lower().endswith(extension):
            return name[: -len(extension)]
    return Path(name).stem


def first_existing_file(paths: Iterable[PathInput]) -> str:
    for path in paths:
        if read_scope.may_follow(path) and Path(path).is_file():
            return fspath(path)
    return ""


def first_existing_named_file(
    directories: Iterable[PathInput], names: list[str]
) -> str:
    for directory in directories:
        if not read_scope.may_follow(directory) or not Path(directory).is_dir():
            continue
        found = first_existing_file(Path(directory, name) for name in names)
        if found:
            return found
    return ""


def first_matching_file(
    directories: Iterable[PathInput],
    patterns: list[str],
    *,
    probe: ReferenceProbe | None = None,
) -> str:
    for directory in directories:
        for path in sorted(reference_directory_entries(Path(directory), probe)):
            if any(fnmatch(path.name.lower(), pattern.lower()) for pattern in patterns):
                if read_scope.may_follow(path) and path.is_file():
                    return str(path)
    return ""
