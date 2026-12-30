import contextlib
import logging
import os
import re
import stat
import sys
from argparse import Namespace
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from uuid import uuid4

import tomli_w

from wgsextract_cli.core.config import mygenomes_library, read_toml
from wgsextract_cli.core.dataless_io import without_dataless_materialization
from wgsextract_cli.core.file_lock import shared_file_lock_at
from wgsextract_cli.core.paths import (
    is_cloud_offline,
    is_reparse_link,
    online_only_message,
    retry_windows_file_in_use,
    same_stat_file,
)
from wgsextract_cli.core.pinned_folder import PinnedFolder, StagedPathError
from wgsextract_cli.core.read_inventory import (
    observe_read,
    resolve_library_reads,
    saved_read_choice,
)
from wgsextract_cli.core.read_names import read_mate_positions, read_name
from wgsextract_cli.core.read_pair_inputs import SAME_READ_FILE_MESSAGE
from wgsextract_cli.core.read_set import (
    ReadCandidate,
    ReadChoice,
    ReadSetRequest,
    ReadSetResolution,
    resolve_read_set,
)
from wgsextract_cli.core.utils import UsageError, WGSExtractError

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

ALIGNMENT_SUFFIXES = (".cram", ".bam")
VCF_SUFFIXES = (".vcf.gz", ".vcf.bgz", ".vcf")
FASTQ_SUFFIXES = (".fastq.gz", ".fq.gz", ".fastq", ".fq")
GENOME_CONFIG_NAME = "genome-config.toml"
GENOME_CONFIG_KEYS = (
    "alignment",
    "alignment_chry",
    "alignment_chrm",
    "vcf",
    "vcf_snp",
    "vcf_indel",
    "vcf_cnv",
    "vcf_sv",
    "vcf_chry",
    "vcf_chrm",
    "vcf_chry_annotated",
    "fasta_mtdna",
    "fasta_cfasta",
    "microarray",
    "fastq_r1",
    "fastq_r2",
)
# Commands that take their default VCF from the genome instead of global config.
ANNOTATORS_WITH_GENOME_VCF = {
    "custom",
    "clinvar",
    "revel",
    "phylop",
    "cadd",
    "gerp",
    "gnomad",
    "spliceai",
    "alphamissense",
    "pharmgkb",
    "chain",
}


def apply_genome_selection(
    args: Namespace, explicit_dests: set[str], *, persist: bool = True
) -> None:
    """Resolve --genome to configured or discovered inputs. With ``persist``,
    the files it discovers are saved in the
    genome's configuration (not when only inspecting a command line)."""
    genome_id = getattr(args, "genome", None)
    if genome_id is None:
        return

    root_dir = Path(mygenomes_library()).expanduser()
    genome_dir = _genome_folder(root_dir, str(genome_id))
    if not genome_dir.is_dir():
        raise WGSExtractError(
            f"Genome '{genome_id}' not found in the My Genomes library: {genome_dir}"
        )
    _check_inside_library(root_dir, genome_dir, str(genome_id))

    single_vcf_override = (
        getattr(args, "_one_vcf_input", False)
        and getattr(args, "vcf_cmd", None) != "trio"
        and bool({"input", "vcf_input"} & explicit_dests)
    )
    config, read_choice = _load_or_create_genome_config(
        genome_dir,
        discover_vcf=not single_vcf_override,
        persist=persist,
        discover_reads=(
            (
                (
                    getattr(args, "command", None) == "reads"
                    and getattr(args, "reads_cmd", None) == "align"
                )
                or getattr(args, "qc_cmd", None) == "fastp"
            )
            and not ({"r1", "r2"} & explicit_dests)
        ),
    )
    args.genome_dir = str(genome_dir)

    command = getattr(args, "command", None)
    if (command == "library" and getattr(args, "library_cmd", None) == "facts") or (
        command == "report" and getattr(args, "report_cmd", None) == "make"
    ):
        # The genome folder is the workspace (and the folder reported on);
        # its alignment, if there is just one, is the file whose facts are shown.
        if "workspace" not in explicit_dests:
            args.workspace = str(genome_dir)
        if "input" not in explicit_dests:
            with contextlib.suppress(WGSExtractError):
                args.input = str(_resolve_alignment(genome_dir, config))
    elif single_vcf_override or (
        command == "reads" and getattr(args, "reads_cmd", None) == "archive"
    ):
        pass
    elif command in {"annotate", "call", "consensus", "vcf"} or (
        getattr(args, "qc_cmd", None) == "vcf"
    ):
        _set_vcf_input(args, genome_dir, config, explicit_dests)
    elif (
        command == "reads" and getattr(args, "reads_cmd", None) == "align"
    ) or getattr(args, "qc_cmd", None) == "fastp":
        _set_fastq_inputs(args, genome_dir, config, explicit_dests, read_choice)
    else:
        _set_alignment_input(args, genome_dir, config, explicit_dests)

    if getattr(args, "input", None):
        logging.debug(f"Resolved --genome {genome_id} input: {args.input}")
    if getattr(args, "vcf_input", None):
        logging.debug(f"Resolved --genome {genome_id} VCF input: {args.vcf_input}")


def genome_folder(root_dir: Path, genome_id: str) -> Path:
    """The folder of a genome ID in the library at ``root_dir``, refusing an
    ID or a link that leaves the library."""
    folder = _genome_folder(root_dir, genome_id)
    _check_inside_library(root_dir, folder, genome_id)
    return folder


def _genome_folder(root_dir: Path, genome_id: str) -> Path:
    """The folder of a genome ID: a relative, '/'-separated path inside the
    library, such as ``joe`` or ``test-1000genomes/na12878-lowcov-bam``."""
    if not genome_id.strip():
        raise WGSExtractError("Genome ID cannot be empty.")
    if "\0" in genome_id:
        raise WGSExtractError(f"Genome ID contains a NUL character: {genome_id!r}")
    if "\\" in genome_id:
        raise WGSExtractError(
            f"Genome ID must use '/' to separate folders: {genome_id!r}"
        )
    if PurePosixPath(genome_id).is_absolute() or PureWindowsPath(genome_id).anchor:
        raise WGSExtractError(
            f"Genome ID must be relative to the My Genomes library, not absolute: {genome_id}"
        )
    # A trailing '/' (from shell completion) is fine; '.', '..' and '//' are not.
    parts = genome_id.rstrip("/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise WGSExtractError(
            f"Genome ID cannot escape the My Genomes library: {genome_id}"
        )
    return root_dir.joinpath(*parts)


def _check_inside_library(root_dir: Path, genome_dir: Path, genome_id: str) -> None:
    """Refuse a genome reached through a link that leaves the library.

    The genome folder itself may link elsewhere (a NAS), but the folders
    leading to it must resolve inside the library, and the genome can't
    resolve to the library or one of its parents.
    """
    root = root_dir.resolve()
    parent = genome_dir.parent.resolve()
    target = genome_dir.resolve()
    if not parent.is_relative_to(root) or root.is_relative_to(target):
        raise WGSExtractError(
            f"Genome ID cannot escape the My Genomes library: {genome_id} "
            f"(resolves to {target})"
        )


def _load_or_create_genome_config(
    genome_dir: Path,
    *,
    discover_vcf: bool = True,
    persist: bool = True,
    discover_reads: bool = False,
) -> tuple[dict[str, Any], str]:
    config_path = genome_dir / GENOME_CONFIG_NAME
    # Taken before reading: a catalog another run saves meanwhile is kept.
    stamp = genome_config_stamp(config_path)
    raw = read_genome_config(config_path)
    existing = {key: value for key, value in raw.items() if isinstance(value, str)}
    discovered, read_choice = _discover_genome_files(
        genome_dir, raw, discover_vcf=discover_vcf, discover_reads=discover_reads
    )
    additions = {
        key: value
        for key, value in discovered.items()
        if value and key not in raw and key not in {"fastq_r1", "fastq_r2"}
    }
    # A discovered read choice replaces both slots together, including blank
    # or excluded saved slots. Unchanged saved spellings are left alone.
    if "fastq_r1" in discovered:
        proposed: dict[str, str] = {
            key: discovered[key]
            for key in ("fastq_r1", "fastq_r2")
            if key in discovered
        }
        if any(raw.get(key) != proposed.get(key) for key in ("fastq_r1", "fastq_r2")):
            raw = {
                key: value
                for key, value in raw.items()
                if key not in {"fastq_r1", "fastq_r2"}
            }
            existing = {
                key: value
                for key, value in existing.items()
                if key not in {"fastq_r1", "fastq_r2"}
            }
            additions.update(proposed)

    if persist and (additions or not config_path.exists()):
        try:
            write_genome_config(
                config_path,
                {**raw, **additions},
                expected_stamp=stamp,
                check_stamp=True,
            )
        except GenomeConfigChanged:
            logging.warning(
                f"Didn't save the files found to {config_path}: another run "
                "changed it meanwhile."
            )
        # A read-only genome folder, or a catalog lock left behind, still works.
        except (OSError, WGSExtractError) as e:
            logging.warning(f"Couldn't save {config_path}: {e}")

    return {
        **existing,
        **additions,
        **{key: raw[key] for key in ("entry", "files") if key in raw},
    }, read_choice


def read_genome_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists() and not config_path.is_symlink():
        return {}
    try:
        return read_toml(config_path)
    except UnicodeDecodeError as e:
        raise WGSExtractError(
            f"Failed to read {config_path}: invalid UTF-8 at byte {e.start + 1}"
        ) from e
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise WGSExtractError(f"Failed to read {config_path}: {e}") from e


GenomeConfigStamp = tuple[int, int, int, int]


def _stamp_from_stat(info: os.stat_result) -> GenomeConfigStamp:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def read_genome_config_confined(
    folder: PinnedFolder, config_name: str = GENOME_CONFIG_NAME
) -> tuple[dict[str, Any], GenomeConfigStamp | None, bool]:
    """Read ``genome-config.toml`` inside a pinned folder without following links
    or recalling online-only files.

    Returns ``(raw, stamp, config_online_only)``. Raises ``StagedPathError`` when
    the config path is a symlink or non-regular file.
    """
    config_path = folder.path / config_name
    with without_dataless_materialization():
        try:
            info = folder.lstat(config_name)
        except FileNotFoundError:
            return {}, None, False
        except OSError as e:
            raise WGSExtractError(f"Failed to read {config_path}: {e}") from e
        if is_reparse_link(info) or not stat.S_ISREG(info.st_mode):
            raise StagedPathError(
                f"{config_path} must not be a symbolic link or non-regular file"
            )
        stamp = _stamp_from_stat(info)
        if is_cloud_offline(info):
            return {}, stamp, True
        nonblock = getattr(os, "O_NONBLOCK", 0)
        try:
            fd = folder.open(config_name, os.O_RDONLY | nonblock)
        except StagedPathError:
            raise
        except OSError as e:
            raise WGSExtractError(f"Failed to read {config_path}: {e}") from e
        try:
            try:
                stream = os.fdopen(fd, "rb")
            except BaseException:
                os.close(fd)
                raise
            with stream:
                opened = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(opened.st_mode)
                    or not same_stat_file(info, opened)
                    or is_cloud_offline(opened)
                ):
                    if is_cloud_offline(opened):
                        return {}, stamp, True
                    raise StagedPathError(f"{config_path} changed while reading")
                raw_bytes = stream.read()
        except StagedPathError:
            raise
        except (OSError, tomllib.TOMLDecodeError) as e:
            raise WGSExtractError(f"Failed to read {config_path}: {e}") from e
        try:
            parsed = tomllib.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
            raise WGSExtractError(f"Failed to read {config_path}: {e}") from e
        return dict(parsed), stamp, False


def _discover_genome_files(
    genome_dir: Path,
    config: dict[str, Any],
    *,
    discover_vcf: bool,
    discover_reads: bool = False,
) -> tuple[dict[str, str], str]:
    alignments = _alignment_candidates(genome_dir, config)
    vcfs = _find_files(genome_dir, VCF_SUFFIXES) if discover_vcf else []

    discovered: dict[str, str] = {}
    read_choice = "default"
    if len(alignments) == 1:
        discovered["alignment"] = _relative(alignments[0], genome_dir)
    if len(vcfs) == 1:
        discovered["vcf"] = _relative(vcfs[0], genome_dir)
    if discover_reads:
        resolution = _library_read_resolution(genome_dir, config)
        if resolution.status in {"complete_pair", "single_end"}:
            assert resolution.selected is not None
            # Capture provenance before discovery can save the inferred paths.
            if resolution.selected.origin == "inferred":
                read_choice = "automatic"
            for slot, file in (
                ("fastq_r1", resolution.selected.r1),
                ("fastq_r2", resolution.selected.r2),
            ):
                if file is not None:
                    discovered[slot] = (
                        config[slot]
                        if isinstance(config.get(slot), str)
                        and config[slot]
                        and _configured_path(genome_dir, config[slot])
                        == Path(file.path)
                        else _relative(Path(file.path), genome_dir)
                    )

    return discovered, read_choice


def format_genome_config(config: dict[str, Any]) -> str:
    """Format the known path keys (or commented placeholders), keeping any other keys."""
    lines = [
        "# WGS Extract per-genome configuration",
        "# Paths are relative to this genome folder unless absolute.",
        "# Edit these values to resolve ambiguity when multiple files exist.",
        "",
    ]
    for key in GENOME_CONFIG_KEYS:
        if key in config:
            lines.append(tomli_w.dumps({key: config[key]}).rstrip("\n"))
        else:
            lines.append(f'# {key} = "relative/path/to/file"')
    extra = {k: v for k, v in config.items() if k not in GENOME_CONFIG_KEYS}
    text = "\n".join(lines) + "\n"
    if extra:
        text += "\n" + tomli_w.dumps(extra)
    return text


# A catalog save holds its lock for one stamp check and rename, so a wait
# longer than this means another writer stopped while holding it.
# Its owner may still be alive (on another computer, say), so the wait ends
# by telling the person when the lock is safe to delete, never by taking it.
GENOME_CONFIG_LOCK_TIMEOUT_SECONDS = 15


class GenomeConfigChanged(WGSExtractError):
    """``genome-config.toml`` changed on disk since it was read."""


@contextlib.contextmanager
def genome_config_lock(
    config_path: Path, *, verified_parent: int | Path | None = None
) -> Iterator[Callable[[], None]]:
    """Hold the interprocess lock every ``genome-config.toml`` writer, CLI and
    server, takes across its stamp check and rename, so two saves of one
    catalog can't both pass the check before either replaces the file.
    Yields a check to call just before the rename; it raises WGSExtractError
    if the lock was deleted meanwhile.

    The lock is ``.genome-config.toml.lock`` in the catalog's real folder.
    A writer that has opened and checked that folder passes it as
    ``verified_parent`` (a descriptor, or a path it keeps from being renamed),
    so the lock is made in that folder and never anywhere else.
    """
    options: dict[str, Any] = {
        "timeout": GENOME_CONFIG_LOCK_TIMEOUT_SECONDS,
        "busy_with": f"saving this person's {config_path.name}",
    }
    if verified_parent is None:
        lock_path = config_path.parent.resolve() / config_path.name
        with shared_file_lock_at(lock_path, **options) as confirm_held:
            yield confirm_held
    elif isinstance(verified_parent, int):
        with shared_file_lock_at(
            config_path, dir_fd=verified_parent, **options
        ) as confirm_held:
            yield confirm_held
    else:
        lock_path = verified_parent / config_path.name
        with shared_file_lock_at(lock_path, **options) as confirm_held:
            yield confirm_held


def genome_config_stamp(config_path: Path) -> GenomeConfigStamp | None:
    """The identity of ``config_path`` as last written, or None when missing."""
    try:
        info = config_path.stat()
    except OSError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def write_genome_config(
    config_path: Path,
    config: dict[str, Any],
    *,
    expected_stamp: GenomeConfigStamp | None = None,
    check_stamp: bool = False,
) -> GenomeConfigStamp | None:
    """Write the known path keys (or commented placeholders), keeping any other keys.

    The file is replaced atomically, so a crash or a concurrent reader never
    sees it half written, and the staged copy is never readable more widely
    than the file it replaces. With ``check_stamp`` the write is refused with
    ``GenomeConfigChanged`` when the file's ``genome_config_stamp`` is no
    longer ``expected_stamp``; ``genome_config_lock`` makes that check and the
    rename one step for every writer.

    Returns the stamp of the file as written, taken while the lock is still
    held: a stamp taken after the lock is released could be another writer's,
    and saving again with it would overwrite that writer's change.
    """
    target = config_path.resolve() if config_path.is_symlink() else config_path
    payload = format_genome_config(config).encode("utf-8")
    try:
        mode: int | None = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        mode = None
    temp = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    # O_BINARY keeps Windows from writing the LF line endings as CRLF.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    # Created with the existing file's mode (the umask can only narrow it).
    descriptor = os.open(temp, flags, 0o666 if mode is None else mode & 0o777)
    committed = False
    written: GenomeConfigStamp | None = None
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            os.chmod(temp, mode)

        def publish() -> None:
            nonlocal committed, written
            if committed:
                return
            with genome_config_lock(target) as confirm_held:
                if check_stamp and genome_config_stamp(target) != expected_stamp:
                    raise GenomeConfigChanged(
                        f"{config_path} changed on disk while saving; reload and try again."
                    )
                confirm_held()
                os.replace(temp, target)
                committed = True
                written = genome_config_stamp(target)

        # The staged file is closed above: Windows refuses to rename an open
        # file. Each try takes the lock afresh, so none is held while waiting.
        retry_windows_file_in_use(publish)
    except BaseException as error:
        if not committed:
            _discard_staged_config(temp)
            raise
        if not isinstance(error, Exception):
            raise
        # Saved: only removing the lock failed, which the next save reclaims.
        # Reporting a failure would leave the caller's stamp stale.
        logging.warning(f"Saved {config_path}, but couldn't remove its lock: {error}")
    return written


def write_genome_config_confined(
    folder: PinnedFolder,
    config_name: str,
    config: dict[str, Any],
    *,
    expected_stamp: GenomeConfigStamp | None = None,
    check_stamp: bool = False,
) -> GenomeConfigStamp | None:
    """Write ``genome-config.toml`` inside a pinned folder without following links.

    Refuses symbolic links, non-regular files, and online-only catalogs, and
    confines the staged temp file, interprocess lock, and atomic rename to
    ``folder``.
    """
    config_path = folder.path / config_name
    payload = format_genome_config(config).encode("utf-8")
    mode: int | None = None
    with without_dataless_materialization():
        try:
            existing = folder.lstat(config_name)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if is_reparse_link(existing) or not stat.S_ISREG(existing.st_mode):
                raise StagedPathError(
                    f"{config_path} must not be a symbolic link or non-regular file"
                )
            if is_cloud_offline(existing):
                raise UsageError(online_only_message(config_path))
            mode = stat.S_IMODE(existing.st_mode)

        temp_name = f".{config_name}.{uuid4().hex}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        descriptor = folder.open(
            temp_name, flags, 0o666 if mode is None else mode & 0o777
        )
        committed = False
        written: GenomeConfigStamp | None = None
        verified_parent: int | Path = (
            folder.fd if folder.fd is not None else folder.path
        )
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            if mode is not None:
                if folder.fd is not None and os.chmod in os.supports_dir_fd:
                    os.chmod(temp_name, mode, dir_fd=folder.fd)
                else:
                    os.chmod(folder.path / temp_name, mode)

            def publish() -> None:
                nonlocal committed, written
                if committed:
                    return
                with genome_config_lock(
                    config_path, verified_parent=verified_parent
                ) as confirm_held:
                    try:
                        cur = folder.lstat(config_name)
                    except FileNotFoundError:
                        cur = None
                    if cur is not None:
                        if is_reparse_link(cur) or not stat.S_ISREG(cur.st_mode):
                            raise StagedPathError(
                                f"{config_path} must not be a symbolic link or non-regular file"
                            )
                        if is_cloud_offline(cur):
                            raise UsageError(online_only_message(config_path))
                    cur_stamp = _stamp_from_stat(cur) if cur is not None else None
                    if check_stamp and cur_stamp != expected_stamp:
                        raise GenomeConfigChanged(
                            f"{config_path} changed on disk while saving; reload and try again."
                        )
                    confirm_held()
                    folder.replace(temp_name, config_name)
                    committed = True
                    try:
                        written = _stamp_from_stat(folder.lstat(config_name))
                    except OSError:
                        written = None

            retry_windows_file_in_use(publish)
        except BaseException as error:
            if not committed:
                try:
                    folder.unlink(temp_name)
                except PermissionError:
                    with contextlib.suppress(OSError):
                        os.chmod(folder.path / temp_name, stat.S_IREAD | stat.S_IWRITE)
                        folder.unlink(temp_name)
                except OSError:
                    pass
                raise
            if not isinstance(error, Exception):
                raise
            logging.warning(
                f"Saved {config_path}, but couldn't remove its lock: {error}"
            )
    return written


def _discard_staged_config(temp: Path) -> None:
    """Delete a staged copy that wasn't published. It has the catalog's mode,
    and Windows refuses to delete a read-only file, so that is cleared first."""
    try:
        temp.unlink(missing_ok=True)
    except PermissionError:
        with contextlib.suppress(OSError):
            os.chmod(temp, stat.S_IREAD | stat.S_IWRITE)
            temp.unlink()
    except OSError:
        pass


def _set_alignment_input(
    args: Namespace,
    genome_dir: Path,
    config: dict[str, Any],
    explicit_dests: set[str],
) -> None:
    if (
        "input" in explicit_dests
        or ("inputs" in explicit_dests and bool(getattr(args, "inputs", None)))
        or not hasattr(args, "input")
    ):
        return
    args.input = str(_resolve_alignment(genome_dir, config))


def _set_vcf_input(
    args: Namespace,
    genome_dir: Path,
    config: dict[str, Any],
    explicit_dests: set[str],
) -> None:
    vcf_cmd = getattr(args, "vcf_cmd", None)
    if vcf_cmd == "trio":
        if "proband" in explicit_dests and getattr(args, "proband", None):
            return
        if "vcf_input" in explicit_dests and getattr(args, "vcf_input", None):
            return
        resolved_vcf = str(_resolve_category(genome_dir, config, "vcf", VCF_SUFFIXES))
        if hasattr(args, "proband"):
            args.proband = resolved_vcf
        if "vcf_input" not in explicit_dests and hasattr(args, "vcf_input"):
            args.vcf_input = resolved_vcf
        if "input" not in explicit_dests and hasattr(args, "input"):
            args.input = None
        return
    if getattr(args, "call_cmd", None) == "phase":
        # Two inputs: the genome's calls and its reads, each unless given.
        if not ("vcf_input" in explicit_dests and getattr(args, "vcf_input", None)):
            args.vcf_input = str(
                _resolve_category(genome_dir, config, "vcf", VCF_SUFFIXES)
            )
        _set_alignment_input(args, genome_dir, config, explicit_dests)
        return
    if "vcf_input" in explicit_dests and getattr(args, "vcf_input", None):
        return
    genome_vcf_default = (
        vcf_cmd == "filter"
        or getattr(args, "annotate_cmd", None) in ANNOTATORS_WITH_GENOME_VCF
    )
    should_resolve_vcf = getattr(args, "qc_cmd", None) == "vcf" or (
        genome_vcf_default and "vcf_input" not in explicit_dests
    )
    if should_resolve_vcf and hasattr(args, "vcf_input"):
        args.vcf_input = str(_resolve_category(genome_dir, config, "vcf", VCF_SUFFIXES))
        if "input" not in explicit_dests and hasattr(args, "input"):
            args.input = None
        return
    _set_alignment_input(args, genome_dir, config, explicit_dests)


def _read_inventory(
    genome_dir: Path, config: dict[str, Any]
) -> tuple[tuple[ReadCandidate, ...], dict[str, Path]]:
    from wgsextract_cli.core.mygenomes.catalog import entry_from_raw
    from wgsextract_cli.core.mygenomes.library import entry_files

    entry = entry_from_raw(genome_dir, genome_dir.name, config)
    candidates = tuple(
        observe_read(view.file.path, view.file.origin)
        for view in entry_files(entry)
        if not view.file.hidden
        and not view.file.archive
        and (view.file.role == "fastq" or _is_pacbio_reads_bam(view.file.path))
        and not entry.is_excluded(view.file.path)
    )
    existing = {
        key: path
        for key, path in entry.primary.items()
        if key in {"fastq_r1", "fastq_r2"} and not entry.is_excluded(path)
    }
    return candidates, existing


def _library_read_resolution(
    genome_dir: Path, config: dict[str, Any]
) -> ReadSetResolution:
    candidates, existing = _read_inventory(genome_dir, config)
    return resolve_library_reads(candidates, existing)


def _set_fastq_inputs(
    args: Namespace,
    genome_dir: Path,
    config: dict[str, Any],
    explicit_dests: set[str],
    read_choice: str,
) -> None:
    candidates, existing = _read_inventory(genome_dir, config)
    r1 = getattr(args, "r1", None) if "r1" in explicit_dests else None
    r2 = getattr(args, "r2", None) if "r2" in explicit_dests else None
    explicit = None
    if r1 or r2:
        explicit = ReadChoice(
            observe_read(Path(r1).expanduser()) if r1 else None,
            observe_read(Path(r2).expanduser()) if r2 else None,
            "explicit_run",
        )
    resolution = resolve_read_set(
        ReadSetRequest(candidates, saved=saved_read_choice(existing), explicit=explicit)
    )
    if resolution.status == "none":
        return
    if resolution.status not in {"complete_pair", "single_end"}:
        if resolution.reason == "same_file":
            raise UsageError(SAME_READ_FILE_MESSAGE)
        if resolution.status == "ambiguous":
            pacbio = all(
                c.r1 and c.r1.role == "pacbio_reads" for c in resolution.candidates
            )
            raise _ambiguous_error(
                genome_dir,
                "PacBio read BAM" if pacbio else "FASTQ set",
                "fastq_r1" if pacbio else "fastq_r1 and fastq_r2",
                [
                    (Path(choice.r1.path), Path(choice.r2.path) if choice.r2 else None)
                    if choice.r1
                    else Path(choice.r2.path if choice.r2 else "")
                    for choice in resolution.candidates
                    if choice.r1 or choice.r2
                ],
            )
        raise WGSExtractError(
            f"Read inputs under {genome_dir} are {resolution.status.replace('_', ' ')}. "
            "Choose --r1 and --r2 together, or update the library read defaults."
        )
    assert resolution.selected is not None
    from wgsextract_cli.core.read_diagnostics import read_diagnostics, read_warnings
    from wgsextract_cli.core.results import warn

    if explicit is None:
        diagnostic = read_diagnostics(candidates, resolution, read_choice)
        for warning in read_warnings(diagnostic):
            warn(
                warning.code, warning.message, entry=str(genome_dir), **warning.details
            )
    for field, file in (("r1", resolution.selected.r1), ("r2", resolution.selected.r2)):
        if file is not None and field not in explicit_dests and hasattr(args, field):
            setattr(args, field, file.path)


def _resolve_category(
    genome_dir: Path,
    config: dict[str, Any],
    config_key: str,
    suffixes: tuple[str, ...],
) -> Path:
    configured = config.get(config_key)
    if configured:
        return _resolve_config_path(genome_dir, configured, config_key)

    candidates = _find_files(genome_dir, suffixes)
    if not candidates:
        raise WGSExtractError(
            f"No {config_key} file found under {genome_dir}. Add {config_key} to {genome_dir / GENOME_CONFIG_NAME}."
        )
    if len(candidates) > 1:
        raise _ambiguous_error(genome_dir, config_key, config_key, candidates)
    return candidates[0]


def _resolve_alignment(genome_dir: Path, config: dict[str, Any]) -> Path:
    configured = config.get("alignment")
    if configured:
        return _resolve_config_path(genome_dir, configured, "alignment")

    candidates = _alignment_candidates(genome_dir, config)
    if not candidates:
        raise WGSExtractError(
            f"No alignment file found under {genome_dir}. Add alignment to {genome_dir / GENOME_CONFIG_NAME}."
        )
    if len(candidates) > 1:
        raise _ambiguous_error(genome_dir, "alignment", "alignment", candidates)
    return candidates[0]


def _alignment_candidates(genome_dir: Path, config: dict[str, Any]) -> list[Path]:
    fastq_r1 = config.get("fastq_r1")
    fastq_path = None
    if fastq_r1:
        try:
            fastq_path = _resolve_config_path(genome_dir, fastq_r1, "fastq_r1")
        except WGSExtractError:
            fastq_path = None
    return [
        path
        for path in _find_files(genome_dir, ALIGNMENT_SUFFIXES)
        if path != fastq_path and not _is_pacbio_reads_bam(path)
    ]


def _resolve_config_path(genome_dir: Path, configured: str, config_key: str) -> Path:
    path = Path(configured).expanduser()
    if not path.is_absolute():
        path = genome_dir / path
    if not path.is_file():
        raise WGSExtractError(
            f"Configured {config_key} does not exist: {path}. Edit {genome_dir / GENOME_CONFIG_NAME}."
        )
    return path


def _find_files(folder: Path, suffixes: tuple[str, ...]) -> list[Path]:
    candidates = [
        p for p in folder.rglob("*") if _is_data_file(p) and _has_suffix(p, suffixes)
    ]
    candidates.sort(
        key=lambda p: (_suffix_rank(p, suffixes), str(p.relative_to(folder)).lower())
    )
    return candidates


def _is_pacbio_reads_bam(path: Path) -> bool:
    return path.name.lower().endswith((".ccs.bam", ".subreads.bam"))


_LEGACY_EXPLICIT_MATE_RE = re.compile(
    r"(?<![^._-])(?:r|read)([12])(?![^._-])", re.IGNORECASE
)
_LEGACY_TRAILING_MATE_RE = re.compile(r"(?<![^._-])([12])((?:[._-]\d{3})?)$")


def _legacy_pair_stem(stem: str) -> str:
    """Shipped naming for unverified pairs and BAM headers pending #3208."""
    explicit = list(_LEGACY_EXPLICIT_MATE_RE.finditer(stem))
    match = explicit[-1] if explicit else _LEGACY_TRAILING_MATE_RE.search(stem)
    if not match:
        return stem
    start, end = match.span()
    # A trailing match also covers the Illumina segment (_001), which stays.
    kept = "" if explicit else match.group(2)
    if start > 0 and stem[start - 1] in "._-":
        start -= 1
    elif end < len(stem) and stem[end] in "._-":
        end += 1
    return stem[:start] + kept + stem[end:] or stem


def pair_stem(
    stem: str,
    r1: str | None = None,
    r2: str | None = None,
    *,
    explicit_read_pair: bool = False,
    saved_read_pair: bool = False,
) -> str:
    """Output stem with matching-family precedence and CLI naming exceptions.

    With both --r1 and --r2 present (explicit_read_pair=True), matching numeric
    Trim Galore repeats use an R1-derived stem despite different primary families,
    for .fastq, .fq and their .gz forms. Other mismatches retain the caller's
    suffix-stripped, shipped naming. Saved CLI fastp pairs may use the same
    correction only when legacy naming removes an earlier R1/R2 run token.
    This neither infers pairs nor validates reads.
    """
    if not r1 or not r2:
        return _legacy_pair_stem(stem)
    role1, family1, extension1 = read_name(Path(r1))
    role2, family2, extension2 = read_name(Path(r2))
    markers = list(_LEGACY_EXPLICIT_MATE_RE.finditer(stem)) if saved_read_pair else []
    loses_run_token = bool(markers and markers[-1].group().lower() in {"r1", "r2"})
    if (
        (explicit_read_pair or loses_run_token)
        and family1 != family2
        and {role1, role2} == {"r1", "r2"}
        and extension1 == extension2
        and extension1 in {".fastq", ".fq", ".fastq.gz", ".fq.gz"}
    ):
        corrected = _numeric_trim_galore_stem(
            Path(r1).name[: -len(extension1)], Path(r2).name[: -len(extension2)]
        )
        if corrected is not None:
            return corrected
    if (
        not extension1
        or {role1, role2} != {"r1", "r2"}
        or family1 != family2
        or extension1 != extension2
    ):
        return _legacy_pair_stem(stem)
    # reads_stem deliberately retains shipped suffix handling for output names
    # and BAM headers. Inspect the full FASTQ stem here, but rename only where
    # run-token precedence actually needs correcting. Compressed Trim Galore
    # names retain their shipped stems, as do all read-group fields.
    full_stem = Path(r1).name[: -len(extension1)]
    corrected = _matched_pair_stem(full_stem)
    if len(read_mate_positions(full_stem)) == 1 and corrected != _legacy_pair_stem(
        full_stem
    ):
        return corrected + stem[len(full_stem) :]
    return _matched_pair_stem(stem)


_NUMERIC_TRIM_GALORE_OUTPUT = re.compile(
    r"(?P<prefix>.+)[._-](?P<mate>[12])(?:[._-][0-9]{3})?_val_(?P=mate)",
    re.IGNORECASE,
)


def _numeric_trim_galore_stem(first: str, second: str) -> str | None:
    """Numeric repeats are naming hints only for the approved CLI pair contexts."""
    matches = [_NUMERIC_TRIM_GALORE_OUTPUT.fullmatch(stem) for stem in (first, second)]
    if any(match is None for match in matches):
        return None
    families = []
    r1_stem = None
    for stem, match in zip((first, second), matches, strict=True):
        assert match is not None
        prefix = match["prefix"]
        # A number directly after an explicit mate token is a chunk.
        if any(
            marker.end() == len(prefix)
            for marker in _LEGACY_EXPLICIT_MATE_RE.finditer(prefix)
        ):
            return None
        start, end = match.span("mate")
        families.append((stem[:start] + "#" + stem[end:-1] + "#").lower())
        if match["mate"] == "1":
            r1_stem = stem[: start - 1] + stem[end:]
    return r1_stem if families[0] == families[1] else None


def _matched_pair_stem(stem: str) -> str:
    """Remove the observed mate token, keeping the R1 Trim Galore spelling."""
    positions = read_mate_positions(stem)
    if not positions:
        return stem
    digit = positions[0]
    start, end = digit, digit + 1
    token_start = max(stem.rfind(sep, 0, digit) for sep in "._-") + 1
    if stem[token_start:digit].lower() in {"r", "read"}:
        start = token_start
    # Preserve shipped R1-derived Trim Galore output names for both mates.
    if len(positions) == 2:
        repeat = positions[1]
        stem = stem[:repeat] + "1" + stem[repeat + 1 :]
    if start > 0 and stem[start - 1] in "._-":
        start -= 1
    elif start < digit and end < len(stem) and stem[end] in "._-":
        end += 1
    return stem[:start] + stem[end:] or stem


def _is_data_file(path: Path) -> bool:
    return (
        path.is_file()
        and path.name != GENOME_CONFIG_NAME
        and not path.name.startswith(".")
    )


def _has_suffix(path: Path, suffixes: tuple[str, ...]) -> bool:
    name = path.name.lower()
    return any(name.endswith(suffix) for suffix in suffixes)


def _suffix_rank(path: Path, suffixes: tuple[str, ...]) -> int:
    name = path.name.lower()
    for index, suffix in enumerate(suffixes):
        if name.endswith(suffix):
            return index
    return len(suffixes)


def _relative(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.absolute().as_posix()


def _configured_path(root: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else root / path


def _ambiguous_error(
    genome_dir: Path,
    label: str,
    config_key: str,
    candidates: Sequence[Path | tuple[Path, Path | None]],
) -> WGSExtractError:
    config_path = genome_dir / GENOME_CONFIG_NAME
    rendered = []
    for candidate in candidates:
        if isinstance(candidate, tuple):
            parts = [_relative(path, genome_dir) for path in candidate if path]
            rendered.append(" + ".join(parts))
        else:
            rendered.append(_relative(candidate, genome_dir))
    return WGSExtractError(
        f"Ambiguous {label} files under {genome_dir}: {', '.join(rendered)}. "
        f"Edit {config_path} and set {config_key} to the intended relative path."
        + (
            " Or choose a pair with 'wgsextract library set ENTRY --r1 PATH --r2 PATH'."
            if config_key == "fastq_r1 and fastq_r2"
            else ""
        )
    )
