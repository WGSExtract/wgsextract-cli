"""The gnomAD v4.1 allele-frequency table, streamed from its joint VCFs."""

from __future__ import annotations

import gzip
import hashlib
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED
from contextlib import suppress
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import IO
from urllib.request import Request

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.cancellable_http import cancellable_http, open_http
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.download_progress import (
    CancelEvent,
    DownloadCancelled,
    ProgressCallback,
    format_bytes,
)
from wgsextract_cli.core.execution_context import (
    ContextThreadPoolExecutor,
    context_thread,
)
from wgsextract_cli.core.gnomad_fields import GNOMAD_JOINT_FAF95
from wgsextract_cli.core.network_policy import NetworkRestricted, require_network
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.pinned_folder import StagedPathError, open_staged
from wgsextract_cli.core.process_registry import terminate_trees
from wgsextract_cli.core.ref_library.layout import download_path
from wgsextract_cli.core.resource_mirrors import mirror_chunks, mirror_for
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.stop import wait_for_futures
from wgsextract_cli.core.utils import (
    WGSExtractError,
    popen,
    run_command,
    wait_with_cancel,
)

# gnomAD v4.1 joint (exomes + genomes) sites are GRCh38-only and ~900 GB of
# per-chromosome VCFs with ~660 INFO fields, so `ref gnomad --release 4.1`
# streams them into a compact frequency and homozygote table instead of storing them.
GNOMAD_V4_URL = (
    "https://storage.googleapis.com/gcp-public-data--gnomad/release/4.1/vcf/joint/"
    "gnomad.joint.v4.1.sites.{contig}.vcf.bgz"
)
GNOMAD_V4_CONTIGS = [f"chr{c}" for c in (*range(1, 23), "X", "Y")]
GNOMAD_AF_TABLE = "gnomad_hg38.tsv.gz"
GNOMAD_V4_REBUILD = "wgsextract ref gnomad --release 4.1 --download"
_TABLE_SCHEMA = 4
_PRE_FAF_SCHEMA = 3
_JOINT_HEADER = "## gnomAD v4.1 joint exomes+genomes,"
_SCHEMA_MARKER = f"; table schema {_TABLE_SCHEMA}"
_GNOMAD_V4_FIELDS = (
    "AF_joint", "AF_grpmax_joint", "nhomalt_joint", GNOMAD_JOINT_FAF95,
)  # fmt: skip
_GNOMAD_V4_COLUMNS = ("#CHROM", "POS", "REF", "ALT", "AF", *_GNOMAD_V4_FIELDS[1:])
# Sites gnomAD itself filtered out count as absent, so rare-variant filtering
# keeps the user's call rather than trusting an artifact's frequency.
_GNOMAD_V4_QUERY = (
    "-i",
    'FILTER="PASS" && AF_joint>0',
    "-u",  # optional annotations may not be defined in the source VCF
    "-f",
    "%CHROM\t%POS\t%REF\t%ALT\t"
    + "\t".join(f"%INFO/{f}" for f in _GNOMAD_V4_FIELDS)
    + "\n",
)
_GNOMAD_V4_HEADER = (
    f"{_JOINT_HEADER} PASS alleles with AF_joint > 0{_SCHEMA_MARKER}\n"
    + "\t".join(_GNOMAD_V4_COLUMNS)
    + "\n"
)


@dataclass(frozen=True)
class GnomadTableHeader:
    columns: tuple[str, ...]
    joint: bool
    schema: str

    @property
    def is_current(self) -> bool:
        return self.schema == str(_TABLE_SCHEMA) and self.columns == _GNOMAD_V4_COLUMNS

    @property
    def is_pre_faf(self) -> bool:
        return (
            self.schema == str(_PRE_FAF_SCHEMA)
            and self.columns == _GNOMAD_V4_COLUMNS[:-1]
        )


def gnomad_faf95_upgrade_message() -> str:
    return (
        "The installed gnomAD v4.1 table has no ancestry-group maximum FAF95 "
        f"(gnomad_faf95). To add it, run: {GNOMAD_V4_REBUILD} "
        "(streams about 900 GB of public gnomAD data)."
    )


def gnomad_table_header(path: str) -> GnomadTableHeader:
    """Read the column names and joint v4.1 build metadata."""
    joint = False
    schema = ""
    with reference_read(path), gzip.open(path, "rt", encoding="utf-8") as table:
        for line in table:
            line = line.rstrip("\r\n")
            if line.startswith("#CHROM\t"):
                return GnomadTableHeader(tuple(line.split("\t")), joint, schema)
            if not line.startswith("#"):
                break
            if line.startswith(_JOINT_HEADER):
                joint = True
                schema = line.rpartition("; table schema ")[2]
    return GnomadTableHeader((), joint, schema)


def _installed_table_header(path: str) -> GnomadTableHeader:
    try:
        return gnomad_table_header(path)
    except OnlineOnlyError:
        raise
    except (OSError, EOFError, UnicodeError):
        return GnomadTableHeader((), False, "")


def _index_table(path: str) -> None:
    run_command(["tabix", "-f", "-s", "1", "-b", "2", "-e", "2", path])


def _remote_size(url: str, cancel_event: CancelEvent | None) -> int:
    if entry := mirror_for(url):
        return int(entry["size"])
    require_network("gnomAD contig size lookup", large=False)
    request = Request(url, method="HEAD")
    response_cm = (
        cancellable_http(request, 60, cancel_event)
        if cancel_event is not None
        else open_http(request, timeout=60)
    )
    with response_cm as response:
        return int(response.headers.get("Content-Length") or 0)


def _start_stages(
    out: IO[bytes], err: IO[bytes]
) -> tuple[subprocess.Popen[bytes], subprocess.Popen[bytes], subprocess.Popen[bytes]]:
    # Split Number=A INFO values before applying the allele-frequency filter.
    stages = (
        ["bcftools", "norm", "-m", "-any", "-Ou", "-"],
        ["bcftools", "query", *_GNOMAD_V4_QUERY, "-"],
        ["bgzip", "-c"],
    )
    processes: list[subprocess.Popen[bytes]] = []
    try:
        for i, command in enumerate(stages):
            upstream = processes[-1].stdout if processes else None
            try:
                processes.append(
                    popen(
                        command,
                        stdin=upstream if upstream is not None else subprocess.PIPE,
                        stdout=out if i == len(stages) - 1 else subprocess.PIPE,
                        stderr=err,
                    )
                )
            finally:
                if upstream is not None:
                    upstream.close()
    except BaseException:
        if processes and processes[0].stdin is not None:
            processes[0].stdin.close()
        terminate_trees([proc for proc in processes if proc.poll() is None])
        for proc in processes:
            if proc.stdout is not None:
                proc.stdout.close()
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)
        raise
    split, query, compress = processes
    return split, query, compress


def _open_part_nofollow(path: Path, *, write: bool) -> IO[bytes]:
    _require_allowed_path(path, allow_symlink=False)
    flags = (os.O_WRONLY | os.O_CREAT | os.O_TRUNC) if write else os.O_RDONLY
    try:
        return open_staged(
            path, flags, "wb" if write else "rb", label="gnomAD v4.1 path"
        )
    except StagedPathError as exc:
        raise WGSExtractError(str(exc)) from exc


def _stream_gnomad_contig(
    url: str,
    part: str,
    cancel_event: CancelEvent | None,
    on_bytes: Callable[[int], None],
    *,
    use_mirrors: bool = True,
) -> str | None:
    """Write one contig's AF rows to part (BGZF); return an error message or None.

    The download is fed to bcftools here (not opened by htslib) so progress is
    exact, and so a cut-off download fails instead of leaving a short table.
    """
    part_path = Path(part)
    partial_path = Path(part + ".partial")
    staging = Path(part + ".mirror")
    _require_allowed_path(part_path, allow_symlink=False)
    _require_allowed_path(partial_path, allow_symlink=False)
    _require_allowed_path(staging, allow_symlink=False)
    mirror = mirror_for(url) if use_mirrors else None
    if mirror is None:
        require_network("gnomAD allele-frequency contig")
    reported = 0
    download_error: list[str] = []
    restriction: NetworkRestricted | OnlineOnlyError | None = None

    def cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    with (
        _open_part_nofollow(partial_path, write=True) as out,
        tempfile.TemporaryFile(dir=part_path.parent) as err,
    ):
        split, query, compress = _start_stages(out, err)
        assert split.stdin is not None
        sink = split.stdin

        def feed() -> None:
            nonlocal reported, restriction
            try:
                if cancelled():
                    return
                if mirror:
                    for chunk in mirror_chunks(
                        mirror, staging, cancel_event, keep_staged=True
                    ):
                        if cancelled():
                            return
                        sink.write(chunk)
                        on_bytes(len(chunk))
                        reported += len(chunk)
                else:
                    pinned = mirror_for(url)
                    digest = hashlib.sha256()
                    received = 0
                    response_cm = (
                        cancellable_http(url, 120, cancel_event)
                        if cancel_event is not None
                        else open_http(url, timeout=120)
                    )
                    with response_cm as response:
                        while not cancelled() and (chunk := response.read(1 << 20)):
                            if cancelled():
                                return
                            sink.write(chunk)
                            on_bytes(len(chunk))
                            if pinned:
                                digest.update(chunk)
                            received += len(chunk)
                    if cancelled():
                        return
                    if pinned:
                        if (
                            digest.hexdigest() != pinned["sha256"]
                            or received != pinned["size"]
                        ):
                            raise OSError(
                                "upstream differs from the pinned gnomAD snapshot"
                            )
            except BrokenPipeError:
                pass  # bcftools exited; its status says why
            except DownloadCancelled:
                pass
            except (NetworkRestricted, OnlineOnlyError) as error:
                restriction = error
            except (OSError, HTTPException) as e:
                if not cancelled():
                    download_error.append(f"download failed: {e}")
                    split.kill()
            finally:
                try:
                    sink.close()
                except OSError:
                    pass

        feeder = context_thread(target=feed, daemon=True)
        feeder.start()
        normalized = wait_with_cancel(split, cancel_event)
        queried = wait_with_cancel(query, cancel_event)
        while feeder.is_alive() and not cancelled():
            feeder.join(timeout=0.1)
        if cancelled():
            # DNS or connection setup may not yet have a socket to shut down.
            feeder.join(timeout=1)
        compressed = wait_with_cancel(compress, cancel_event)
        ok = (
            normalized
            and queried
            and compressed
            and not download_error
            and restriction is None
            and not cancelled()
        )
        err.seek(0)
        detail = err.read().decode(errors="replace").strip().splitlines()[-3:]
    # Closed first: Windows can't rename or delete an open file.
    if ok:
        _require_allowed_path(part_path, allow_symlink=False)
        _require_allowed_path(partial_path, allow_symlink=False)
        partial_path.replace(part_path)
        if not staging.is_symlink() and staging.is_dir():
            shutil.rmtree(staging)
        return None
    if not partial_path.is_symlink():
        partial_path.unlink(missing_ok=True)
    if restriction is not None:
        raise restriction
    if cancelled():
        return "cancelled"
    if mirror:
        logging.warning(
            "MIRROR_FALLBACK: gnomAD mirror failed; discarding partial AF rows "
            "and restarting %s from upstream.",
            url,
        )
        on_bytes(-reported)
        return _stream_gnomad_contig(
            url, part, cancel_event, on_bytes, use_mirrors=False
        )
    return (
        "; ".join(download_error + detail) or f"bcftools exited with {query.returncode}"
    )


def gnomad_v4_parts_dir(reflib: PathInput) -> Path:
    """Staging folder for per-contig gnomAD v4.1 BGZF parts."""
    return download_path(reflib, f".gnomad_hg38_parts_v{_TABLE_SCHEMA}")


def gnomad_v4_table_path(reflib: PathInput) -> Path:
    """Final path written for the gnomAD v4.1 frequency table."""
    dest = download_path(reflib, GNOMAD_AF_TABLE)
    if dest.exists():
        return dest
    return gnomad_v4_parts_dir(reflib).parent / GNOMAD_AF_TABLE


def gnomad_v4_contig_paths(parts_dir: Path, contig: str) -> tuple[Path, Path, Path]:
    """Completed part, partial write target and mirror staging dir for one contig."""
    part = parts_dir / f"{contig}.tsv.gz"
    return (part, Path(f"{part}.partial"), Path(f"{part}.mirror"))


def gnomad_v4_guarded_paths(reflib: PathInput) -> tuple[Path, ...]:
    """Paths read or written while building the gnomAD v4.1 table."""
    parts_dir = gnomad_v4_parts_dir(reflib)
    tables = dict.fromkeys(
        (download_path(reflib, GNOMAD_AF_TABLE), gnomad_v4_table_path(reflib))
    )
    paths: list[Path] = []
    for table in tables:
        paths.extend(
            (
                table,
                Path(f"{table}.tbi"),
                Path(f"{table}.partial"),
                Path(f"{table}.partial.tbi"),
            )
        )
    paths.append(parts_dir)
    for contig in GNOMAD_V4_CONTIGS:
        part, partial, staging = gnomad_v4_contig_paths(parts_dir, contig)
        paths.extend((part, partial, staging))
        if not parts_dir.is_symlink() and not staging.is_symlink() and staging.is_dir():
            with suppress(OSError):
                paths.extend(sorted(staging.iterdir()))
    return tuple(dict.fromkeys(paths))


def _require_allowed_path(path: Path, *, allow_symlink: bool = True) -> None:
    if not allow_symlink and path.is_symlink():
        raise WGSExtractError(f"gnomAD v4.1 path ({path}) must not be a symbolic link.")
    if not read_scope.may_follow(path):
        raise WGSExtractError(
            f"gnomAD v4.1 path ({path}) is outside the allowed folders."
        )


def _require_gnomad_v4_paths(reflib: PathInput) -> None:
    """Validate every gnomAD v4.1 table, contig part and staging path."""
    parts_dir = gnomad_v4_parts_dir(reflib)
    no_symlink: set[Path] = {parts_dir}
    for contig in GNOMAD_V4_CONTIGS:
        no_symlink.update(gnomad_v4_contig_paths(parts_dir, contig))
    for guarded in gnomad_v4_guarded_paths(reflib):
        is_staging = (
            guarded in no_symlink
            or guarded.parent.parent == parts_dir
            or guarded.name.endswith((".partial", ".partial.tbi"))
        )
        _require_allowed_path(guarded, allow_symlink=not is_staging)


def build_gnomad_af(
    reflib_dir: str,
    workers: int = 6,
    cancel_event: CancelEvent | None = None,
    progress_callback: ProgressCallback | None = None,
    attempts: int = 3,
    *,
    download: bool = False,
) -> bool:
    """
    Build <library>/downloads/gnomad_hg38.tsv.gz from the gnomAD v4.1 joint VCFs.

    Contigs stream in parallel (the build is network-bound) into resumable
    per-contig parts, which are then concatenated (BGZF allows that) and indexed.
    """
    dest_path = download_path(reflib_dir, GNOMAD_AF_TABLE)
    _require_allowed_path(dest_path)
    _require_allowed_path(Path(f"{dest_path}.tbi"))
    dest = str(dest_path)
    installed = _installed_table_header(dest)
    if installed.is_current or (installed.is_pre_faf and not download):
        if not Path(dest + ".tbi").is_file():
            verify_dependencies(["tabix"])
            _index_table(dest)
        if installed.is_pre_faf:
            warn("gnomad_faf95_unavailable", gnomad_faf95_upgrade_message(), path=dest)
        logging.info(f"{GNOMAD_AF_TABLE} is already installed.")
        return True
    if not download:
        problem = (
            "needs rebuilding to use the current per-allele format"
            if Path(dest).is_file()
            else "is not installed"
        )
        raise WGSExtractError(
            f"gnomAD v4.1 table ({dest}) {problem}. "
            f"To stream the public VCFs, run: {GNOMAD_V4_REBUILD}"
        )
    _require_gnomad_v4_paths(reflib_dir)
    verify_dependencies(["bcftools", "bgzip", "tabix"])
    # Older parts don't have the same columns and may have unsplit alleles.
    parts_dir = str(gnomad_v4_parts_dir(reflib_dir))
    dest = str(gnomad_v4_table_path(reflib_dir))
    Path(parts_dir).mkdir(parents=True, exist_ok=True)

    def part_path(contig: str) -> str:
        return str(Path(parts_dir, f"{contig}.tsv.gz"))

    urls = {c: GNOMAD_V4_URL.format(contig=c) for c in GNOMAD_V4_CONTIGS}
    missing = [c for c in urls if not Path(part_path(c)).is_file()]
    try:
        sizes = {c: _remote_size(urls[c], cancel_event) for c in missing}
    except DownloadCancelled:
        return False
    except OSError as e:
        logging.error(f"Could not reach the gnomAD v4.1 bucket: {e}")
        return False
    total = sum(sizes.values())
    todo = sorted(missing, key=sizes.__getitem__, reverse=True)
    logging.info(
        f"Streaming {len(todo)} gnomAD v4.1 contigs ({format_bytes(total)} "
        f"of VCF, {workers} at a time) into an allele-frequency table..."
    )

    progress_lock = threading.Lock()
    streamed = dict.fromkeys(todo, 0)

    def stream(contig: str) -> str | None:
        def count(n: int) -> None:
            with progress_lock:
                streamed[contig] += n

        error = None
        for attempt in range(1, attempts + 1):
            if cancel_event and cancel_event.is_set():
                return "cancelled"
            with progress_lock:
                streamed[contig] = 0
            part = part_path(contig)
            try:
                error = _stream_gnomad_contig(urls[contig], part, cancel_event, count)
            except OSError as e:
                partial_part = Path(part + ".partial")
                if not partial_part.is_symlink():
                    partial_part.unlink(missing_ok=True)
                error = str(e)
            if error is None:
                return None
            logging.warning(f"gnomAD {contig} attempt {attempt} failed: {error}")
        return error

    def report(note: str) -> None:
        with progress_lock:
            done = sum(streamed.values())
        rate = done / max(time.monotonic() - start, 1e-9)
        eta = f", about {(total - done) / rate / 60:.0f} min left" if rate else ""
        logging.info(
            f"gnomAD {note}{format_bytes(done)} of {format_bytes(total)} "
            f"at {format_bytes(rate)}/s{eta}"
        )
        if progress_callback:
            progress_callback(done, total, rate)

    start = time.monotonic()
    failed: list[str] = []
    with ContextThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        pending = {pool.submit(stream, c): c for c in todo}
        while pending:
            finished, _ = wait_for_futures(
                pending, timeout=60, return_when=FIRST_COMPLETED
            )
            if not finished:
                report("")
            for future in finished:
                contig = pending.pop(future)
                if future.result() is None:
                    report(f"{contig} done: ")
                else:
                    failed.append(contig)
    if cancel_event and cancel_event.is_set():
        return False
    if failed:
        logging.error(
            f"gnomAD contigs failed: {', '.join(failed)}. Rerun to resume; "
            "finished contigs are kept."
        )
        return False

    _require_gnomad_v4_paths(reflib_dir)
    partial = dest + ".partial"
    with _open_part_nofollow(Path(partial), write=True) as out:
        header = popen(["bgzip", "-c"], stdin=subprocess.PIPE, stdout=out)
        header.communicate(_GNOMAD_V4_HEADER.encode())
        if header.returncode != 0:
            raise WGSExtractError("bgzip failed to write the gnomAD table header.")
        out.flush()
        for contig in GNOMAD_V4_CONTIGS:
            with _open_part_nofollow(Path(part_path(contig)), write=False) as part:
                shutil.copyfileobj(part, out, 8 << 20)
    logging.info(f"Indexing {GNOMAD_AF_TABLE}...")
    partial_index = Path(partial + ".tbi")
    index = Path(dest + ".tbi")
    try:
        _index_table(partial)
        if cancel_event and cancel_event.is_set():
            return False
        publish_output_set({partial_index: index, Path(partial): Path(dest)})
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        logging.error(f"Preparing or publishing {dest} failed: {e}")
        return False
    finally:
        if not Path(partial).is_symlink():
            Path(partial).unlink(missing_ok=True)
        if not partial_index.is_symlink():
            partial_index.unlink(missing_ok=True)
    _require_allowed_path(Path(parts_dir), allow_symlink=False)
    shutil.rmtree(parts_dir)
    return True
