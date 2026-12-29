from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, NamedTuple

from wgsextract_cli.core import execution_context, read_scope
from wgsextract_cli.core.annotation_resources import (
    GNOMAD_URLS,
    CancelEvent,
    ProgressCallback,
)
from wgsextract_cli.core.atomic_output import atomic_write, publish_output_set
from wgsextract_cli.core.bgzf import (
    RegularFileIdentity,
    VerifiedInputChangedError,
    ensure_bgzf,
    fd_regular_file_identity,
    is_bgzf,
    is_bgzf_stream,
    is_intact_bgzf,
    open_regular_nofollow,
    regular_file_identity,
)
from wgsextract_cli.core.chromosomes import chromosome_name
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.download_progress import DownloadCancelled
from wgsextract_cli.core.execution_context import current
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.par_regions import (
    PAR_REGIONS,
    bcftools_ploidy_x_haploid_bounds,
)
from wgsextract_cli.core.paths import dataless_read_refused, is_cloud_offline_path
from wgsextract_cli.core.prebuilt_indexes import (
    SidecarBundlePin,
    lookup_genome_sidecars,
)
from wgsextract_cli.core.ref_library.assets import (
    fasta_prefix,
    genome_restart_dir,
    genome_restart_target,
    has_ploidy_content,
    managed_genome_files,
    n_count_paths,
    read_fai_lengths,
    reference_dict_path,
    reference_genomes_dir,
    reference_work_lock,
    sequence_signature,
    verified_indexes,
    verify_sequence_signature,
)
from wgsextract_cli.core.ref_library.bootstrap_scope import (
    BOOTSTRAP_MARKER_PREFIX as BOOTSTRAP_MARKER_PREFIX,
)
from wgsextract_cli.core.ref_library.bootstrap_scope import (
    BOOTSTRAP_SUPPORT_SENTINELS,
    LEGACY_BOOTSTRAP_SENTINELS,
    require_bootstrap_scope,
)
from wgsextract_cli.core.ref_library.bootstrap_scope import (
    _merge_directory as _merge_directory,
)
from wgsextract_cli.core.ref_library.bootstrap_scope import (
    _remove_empty_directories as _remove_empty_directories,
)
from wgsextract_cli.core.ref_library.bootstrap_scope import (
    _remove_macos_metadata as _remove_macos_metadata,
)
from wgsextract_cli.core.ref_library.bootstrap_scope import (
    _remove_path as _remove_path,
)
from wgsextract_cli.core.ref_library.bootstrap_scope import (
    normalize_bootstrap_layout as normalize_bootstrap_layout,
)
from wgsextract_cli.core.ref_library.catalog import get_genome_status
from wgsextract_cli.core.ref_library.download_manifest import (
    genome_source_manifest_key,
    manifest_path,
    record_recompressed_download,
    recorded_recompression_sha256,
    recorded_sha256,
    stream_digest,
    verify_if_recorded,
    warn_unpinned,
)
from wgsextract_cli.core.ref_library.download_sha256 import verify_sha256
from wgsextract_cli.core.ref_library.downloads import (
    download_file,
    verify_download_sha256,
)
from wgsextract_cli.core.ref_library.index_retirement import remove_verified_indexes
from wgsextract_cli.core.ref_library.layout import (
    download_path,
    downloads_dir,
)
from wgsextract_cli.core.ref_library.sidecars import install_prebuilt_sidecars
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    popen,
    run_command,
    wait_with_cancel,
)


def _ploidy_template(x_par: tuple[int, int, int], y_len: int) -> str:
    """bcftools' own GRCh37/GRCh38 definitions (`bcftools call --ploidy X?`),
    for both contig namings: male chrX haploid outside the PARs."""
    par1_end, x_start, x_end = x_par
    lines = []
    for prefixed in (False, True):
        x, y, mt = (chromosome_name(c, prefixed=prefixed) for c in ("X", "Y", "MT"))
        lines += [
            f"{x} 1 {par1_end} M 1", f"{x} {x_start} {x_end} M 1",
            f"{y} 1 {y_len} M 1", f"{y} 1 {y_len} F 0",
            f"{mt} 1 16569 M 1", f"{mt} 1 16569 F 1",
        ]  # fmt: skip
    return "\n".join([*lines, "* * * M 2", "* * * F 2", ""])


_PLOIDY_TEMPLATES = {
    build: _ploidy_template(
        bcftools_ploidy_x_haploid_bounds(build),
        PAR_REGIONS[build].y_length,
    )
    for build in ("GRCh37", "GRCh38")
}
# What versions before 0.6 wrote when bcftools' definition wasn't read: no chr
# lines, so male chrX/chrY were diploid on chr-named references.
_OLD_PLOIDY_TEMPLATES = {
    "GRCh37": "X 1 60000 M 1\nX 2699521 154931043 M 1\nY 1 59373566 M 1\n"
    "Y 1 59373566 F 0\nMT 1 16569 M 1\nMT 1 16569 F 1\n* * * M 2\n* * * F 2\n",
    "GRCh38": "X 1 10000 M 1\nX 2781480 155701383 M 1\nY 1 57227415 M 1\n"
    "Y 1 57227415 F 0\nMT 1 16569 M 1\nMT 1 16569 F 1\n* * * M 2\n* * * F 2\n",
}


def download_gnomad(
    reflib_dir: str,
    cancel_event: CancelEvent | None = None,
    progress_callback: ProgressCallback | None = None,
) -> bool:
    """Downloads and indexes gnomAD sites VCFs for hg19 and hg38."""
    downloads_dir(reflib_dir).mkdir(parents=True, exist_ok=True)
    if cancel_event is None:
        cancel_event = current().cancel

    def checkpoint() -> None:
        if cancel_event and cancel_event.is_set():
            raise DownloadCancelled("gnomAD installation cancelled.")

    success = True
    for build, url in GNOMAD_URLS.items():
        dest = download_path(reflib_dir, f"gnomad_{build}.vcf.bgz")
        try:
            lock = dest.with_name(f".{dest.name}.download")
            with (
                exclusive_lock(lock, checkpoint=checkpoint),
                tempfile.TemporaryDirectory(dir=dest.parent, prefix=".gnomad-") as work,
            ):
                staged = Path(work, dest.name)
                logging.info(f"Downloading gnomAD {build} from Google Storage...")
                if not download_file(
                    url, str(staged), progress_callback, cancel_event, stage_for=dest
                ):
                    success = False
                    continue
                checkpoint()
                logging.info(f"Indexing gnomAD {build}...")
                if not _run_reference_tool(
                    ["tabix", "-p", "vcf", "-f", str(staged)], cancel_event
                ):
                    return False

                from wgsextract_cli.core.sidecar_permissions import (
                    apply_source_read_mode,
                )

                apply_source_read_mode(
                    f"{staged}.tbi", dest if dest.exists() else staged
                )
                outputs = {Path(f"{staged}.tbi"): Path(f"{dest}.tbi")}
                digest = recorded_sha256(staged, url=url)
                if digest is not None:
                    outputs[manifest_path(staged)] = manifest_path(dest)
                outputs[staged] = dest
                publish_output_set(
                    outputs,
                    retire=(
                        Path(f"{dest}.csi"),
                        manifest_path(Path(f"{dest}.csi")),
                        manifest_path(Path(f"{dest}.tbi")),
                    ),
                    checkpoint=checkpoint,
                    finalize=checkpoint,
                )
                if digest is not None:
                    warn_unpinned(dest, digest)
        except DownloadCancelled:
            return False
        except OnlineOnlyError:
            raise
        except (OSError, WGSExtractError) as e:
            logging.error(f"Failed to install gnomAD {build}: {e}")
            success = False

    return success


def _remove_genome_files(base_path: str) -> None:
    """The FASTA, everything made from it, and its sequence dictionary."""
    remove_verified_indexes(verified_indexes(Path(base_path)))
    for path in [
        Path(base_path),
        *managed_genome_files(Path(base_path)),
        Path(reference_dict_path(base_path)),
    ]:
        path.unlink(missing_ok=True)
        manifest_path(path).unlink(missing_ok=True)


def has_ref_ns(final_name: str, reflib_dir: str) -> bool:
    """Whether a genome's N counts are known: in the release's or the library's
    N-count table, or in N-count files beside it."""
    from wgsextract_cli.core.ref_library.ncount_table import load_table

    genomes_dir = reference_genomes_dir(reflib_dir) if reflib_dir else None
    if any(
        e.reference == final_name
        for e in load_table([genomes_dir] if genomes_dir else [])
    ):
        return True
    if not genomes_dir:
        return False
    base_path = str(Path(genomes_dir, final_name))
    return any(Path(path).exists() for path in n_count_paths(base_path))


def _run_reference_tool(cmd: list[str], cancel_event: CancelEvent | None) -> bool:
    """Run an indexing tool; False if cancelled, WGSExtractError with stderr on failure."""
    with tempfile.TemporaryFile() as stderr_file:
        process = popen(cmd, stdout=subprocess.DEVNULL, stderr=stderr_file)
        if wait_with_cancel(process, cancel_event):
            return True
        if cancel_event and cancel_event.is_set():
            return False
        stderr_file.seek(0)
        stderr = stderr_file.read().decode(errors="replace").strip()
    raise WGSExtractError(
        f"{' '.join(cmd[:2])} failed with exit code {process.returncode}: "
        f"{stderr[-2000:] or 'no error output'}"
    )


def _require_reuse_identity(path: str, expected: RegularFileIdentity | None) -> None:
    if expected is None:
        return
    file_path = Path(path)
    with reference_read(file_path):
        if regular_file_identity(file_path) != expected:
            raise VerifiedInputChangedError(f"Reference file identity changed: {path}")


def _remove_genome_indexes(base_path: str) -> None:
    """Remove generated index sidecars without touching the FASTA itself."""
    remove_verified_indexes(verified_indexes(Path(base_path)))
    for path in [
        *managed_genome_files(Path(base_path)),
        Path(reference_dict_path(base_path)),
    ]:
        path.unlink(missing_ok=True)


def process_reference_file(
    fasta_path: str,
    status_callback: Callable[[str], None] | None = None,
    cancel_event: CancelEvent | None = None,
    *,
    reference_uri: str | None = None,
    expected_identity: RegularFileIdentity | None = None,
    after_recompress: Callable[[str, RegularFileIdentity], None] | None = None,
    sidecar_pin: SidecarBundlePin | None = None,
    expected_signature: str | None = None,
    expected_sn_count: int | None = None,
    progress_callback: ProgressCallback | None = None,
) -> bool:
    """Recompress ``fasta_path`` to BGZF if needed, then index it.

    With ``expected_identity``, ``after_recompress`` gets the BGZF path and the
    identity it was published with once recompression has replaced the input,
    before indexing starts. When ``sidecar_pin`` is provided for an already-BGZF
    file that was not recompressed locally, tries downloading and validating the
    pinned prebuilt sidecar bundle before falling back to local indexing.
    """
    from wgsextract_cli.core.fasta_index import build_fasta_indexes

    logging.info(f"Processing reference: {fasta_path}")

    active_identity: RegularFileIdentity | None = None
    was_recompressed = False
    try:
        if expected_identity is not None:
            with reference_read(fasta_path):
                opened = open_regular_nofollow(Path(fasta_path))
                if opened is None:
                    raise VerifiedInputChangedError(
                        f"Reference unavailable: {fasta_path}"
                    )
                stream, ident = opened
                with stream:
                    if ident != expected_identity:
                        raise VerifiedInputChangedError(
                            f"Reference file identity changed: {fasta_path}"
                        )
                    try:
                        already_bgzf = is_bgzf_stream(stream)
                    except OSError as e:
                        if dataless_read_refused(e):
                            raise
                        raise WGSExtractError(
                            f"Failed to inspect gzip header for {fasta_path}: {e}"
                        ) from e
            if already_bgzf:
                bgzf_path = ensure_bgzf(
                    fasta_path,
                    status_callback,
                    cancel_event,
                    expected_identity=expected_identity,
                )
                if bgzf_path:
                    _require_reuse_identity(bgzf_path, expected_identity)
                    active_identity = expected_identity
            else:
                was_recompressed = True
                replaced = False
                published_identity: RegularFileIdentity | None = None

                def _confirm_replace() -> None:
                    nonlocal replaced
                    _require_reuse_identity(fasta_path, expected_identity)
                    replaced = True

                def _record_published_identity(
                    identity: RegularFileIdentity,
                ) -> None:
                    nonlocal published_identity
                    published_identity = identity

                bgzf_path = ensure_bgzf(
                    fasta_path,
                    status_callback,
                    cancel_event,
                    before_replace=_confirm_replace,
                    expected_identity=expected_identity,
                    require_recompress=True,
                    on_published_identity=_record_published_identity,
                )
                if bgzf_path:
                    if not replaced or published_identity is None:
                        raise VerifiedInputChangedError(
                            f"Reference was not recompressed as expected: {fasta_path}"
                        )
                    _require_reuse_identity(bgzf_path, published_identity)
                    active_identity = published_identity
                    if after_recompress is not None:
                        after_recompress(bgzf_path, published_identity)
        else:
            already_bgzf = is_bgzf(fasta_path)
            was_recompressed = not already_bgzf
            bgzf_path = ensure_bgzf(fasta_path, status_callback, cancel_event)
    except (OnlineOnlyError, VerifiedInputChangedError):
        raise
    except WGSExtractError as e:
        # A corrupt download: False lets the caller try the next mirror.
        logging.error(str(e))
        return False
    if not bgzf_path:
        return False

    if cancel_event and cancel_event.is_set():
        return False

    if sidecar_pin is not None and not was_recompressed:
        if install_prebuilt_sidecars(
            bgzf_path,
            sidecar_pin,
            expected_signature=expected_signature,
            expected_sn_count=expected_sn_count,
            expected_identity=active_identity,
            progress_callback=progress_callback,
            cancel_event=cancel_event,
            status_callback=status_callback,
            downloader=download_file,
        ):
            return True
        if cancel_event and cancel_event.is_set():
            return False

    dict_path = fasta_prefix(bgzf_path) + ".dict"
    try:
        _require_reuse_identity(bgzf_path, active_identity)
        logging.info("Generating sequence dictionary...")
        if status_callback:
            status_callback("Processing: Generating Dictionary...")
        args = ["-u", reference_uri] if reference_uri is not None else []
        if not _run_reference_tool(
            ["samtools", "dict", *args, bgzf_path, "-o", dict_path], cancel_event
        ):
            return False
        _require_reuse_identity(bgzf_path, active_identity)

        logging.info("Indexing FASTA...")
        if status_callback:
            status_callback("Processing: Indexing FASTA...")
        if not build_fasta_indexes(
            bgzf_path, run=lambda command: _run_reference_tool(command, cancel_event)
        ):
            return False
        _require_reuse_identity(bgzf_path, active_identity)

    except (OnlineOnlyError, VerifiedInputChangedError):
        raise
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        logging.error(f"Indexing failed: {e}")
        return False

    return True


def download_and_process_genome(
    genome_data: Mapping[str, Any],
    reflib_dir: str,
    progress_callback: ProgressCallback | None = None,
    cancel_event: CancelEvent | None = None,
    restart: bool = False,
    status_callback: Callable[[str], None] | None = None,
) -> bool:
    """Download (resuming a .partial) and index a genome.

    A restart stages a replacement without touching the installed FASTA.
    """
    if cancel_event is None:
        cancel_event = current().cancel
    verify_dependencies(["samtools", "bgzip"])
    target_dir = reference_genomes_dir(reflib_dir)
    Path(target_dir).mkdir(parents=True, exist_ok=True)
    final_path = str(Path(target_dir, genome_data["final"]))

    with reference_work_lock(Path(final_path)):
        return _prepare_genome(
            genome_data, reflib_dir, final_path, progress_callback,
            cancel_event, restart, status_callback
        )  # fmt: skip


def _prepare_genome(
    genome_data: Mapping[str, Any],
    reflib_dir: str,
    final_path: str,
    progress_callback: ProgressCallback | None,
    cancel_event: CancelEvent | None,
    restart: bool,
    status_callback: Callable[[str], None] | None,
) -> bool:
    try:
        with contextlib.ExitStack() as cleanup:
            return _prepare_genome_checked(
                genome_data, reflib_dir, final_path, progress_callback,
                cancel_event, restart, status_callback, cleanup
            )  # fmt: skip
    except DownloadCancelled:
        return False


class _RecompressionRecord:
    """The record beside a FASTA of the BGZF this program made from it in place.

    It names the source URL and the SHA-256 its download was verified against
    before recompression, so a resumed install trusts it only while that is
    still the source's checksum. ``owned`` is set once this install wrote or
    matched it.
    """

    def __init__(
        self, final_path: str, url: str, source_sha256: str, cancel: CancelEvent | None
    ) -> None:
        self.path = Path(final_path)
        self.url = url
        self.source_sha256 = source_sha256
        self.cancel = cancel
        self.owned = False

    def matches(self, stream: BinaryIO) -> bool:
        """Whether ``stream``, opened from the FASTA, holds the recorded BGZF."""
        try:
            recorded = recorded_recompression_sha256(
                self.path, self.url, self.source_sha256
            )
        except WGSExtractError:
            # An unreadable record proves nothing; the source checksum decides.
            return False
        if recorded is None:
            return False
        try:
            actual, _ = stream_digest(stream, self.cancel, name=self.path.name)
        except OSError as e:
            if dataless_read_refused(e):
                raise
            return False
        self.owned = actual == recorded
        return self.owned

    def write(self, bgzf_path: str, published: RegularFileIdentity) -> None:
        """Record the BGZF published as ``published``, unless the FASTA has been
        replaced since or already has a record this install doesn't own."""
        path = Path(bgzf_path)
        if path != self.path or manifest_path(path).exists():
            return
        try:
            with reference_read(path):
                opened = open_regular_nofollow(path)
                if opened is None:
                    return
                stream, ident = opened
                with stream:
                    if ident != published:
                        return
                    digest = stream_digest(stream, self.cancel, name=path.name)
                    if fd_regular_file_identity(stream.fileno()) != published:
                        return
                if regular_file_identity(path) != published:
                    return
            record_recompressed_download(path, self.url, self.source_sha256, digest)
            self.owned = True
        except OSError as e:
            if dataless_read_refused(e):
                raise
            # Without the record an interrupted install downloads again.
            logging.warning(f"Could not record the recompressed {path.name}: {e}")

    def remove_owned(self) -> None:
        if self.owned:
            manifest_path(self.path).unlink(missing_ok=True)


class _ReusableFasta(NamedTuple):
    identity: RegularFileIdentity
    # The pinned or recorded SHA-256 the FASTA, or the file it was recompressed
    # from, was verified against; None when only checked as intact BGZF.
    source_sha256: str | None
    # Whether the FASTA matched this program's record of recompressing it.
    recompressed: bool


def _verified_download_identity(
    final_path: str, source_sha256: str
) -> RegularFileIdentity | None:
    """The identity of a just-downloaded FASTA that recompression will replace,
    once its bytes are verified again as ``source_sha256``; None if it is
    already BGZF or its identity can't be taken."""
    path = Path(final_path)
    with reference_read(path):
        opened = open_regular_nofollow(path)
        if opened is None:
            return None
        stream, ident = opened
        with stream:
            try:
                if is_bgzf_stream(stream):
                    return None
            except OSError as e:
                if dataless_read_refused(e):
                    raise
                return None
            if not verify_sha256(final_path, source_sha256, opened=stream):
                raise VerifiedInputChangedError(
                    f"Downloaded reference changed before processing: {final_path}"
                )
            if fd_regular_file_identity(stream.fileno()) != ident:
                raise VerifiedInputChangedError(
                    f"Downloaded reference changed before processing: {final_path}"
                )
        if regular_file_identity(path) != ident:
            raise VerifiedInputChangedError(
                f"Downloaded reference changed before processing: {final_path}"
            )
        return ident


def _can_reuse_unindexed_fasta(
    final_path: str,
    expected_sha256: str | None,
    manifest_for: Path | None,
    url: str,
    cancel_event: CancelEvent | None,
) -> _ReusableFasta | None:
    """Validate an unindexed regular FASTA on disk and return its stable identity.

    Returns None when the file is missing, a symlink/reparse link, unverified,
    or changes identity during verification. A FASTA this program recompressed
    matches its record only while the pinned or recorded SHA-256 it was made
    under is still the source's; anything else faces that SHA-256. Never falls
    through to BGZF checks when a pinned or recorded SHA-256 exists and
    mismatches.
    """
    path = Path(final_path)
    source = expected_sha256
    if source is None and manifest_for is not None:
        source = recorded_sha256(manifest_for, url=url)
    recompressed = False
    with reference_read(path):
        opened = open_regular_nofollow(path)
        if opened is None:
            return None
        stream, ident = opened
        with stream:
            if source is not None:
                record = _RecompressionRecord(final_path, url, source, cancel_event)
                recompressed = record.matches(stream)
                if recompressed:
                    logging.info(f"{path.name} matches its recompression record.")
                elif not verify_sha256(final_path, source, opened=stream):
                    return None
            elif not is_intact_bgzf(final_path, cancel_event, opened=stream):
                return None
            if fd_regular_file_identity(stream.fileno()) != ident:
                return None
        if regular_file_identity(path) != ident:
            return None
        return _ReusableFasta(ident, source, recompressed)


def _prepare_genome_checked(
    genome_data: Mapping[str, Any],
    reflib_dir: str,
    final_path: str,
    progress_callback: ProgressCallback | None,
    cancel_event: CancelEvent | None,
    restart: bool,
    status_callback: Callable[[str], None] | None,
    cleanup: contextlib.ExitStack,
) -> bool:
    target = final_path
    staging = genome_restart_dir(Path(final_path)) if restart else None
    uri = Path(os.path.abspath(final_path)).as_uri() if staging is not None else None
    status = get_genome_status(genome_data["final"], reflib_dir)
    processed = False
    fasta_verified_for_sidecars = False
    # The recompressed FASTA no longer matches the download's checksum.
    record: _RecompressionRecord | None = None
    expected_signature = str(genome_data.get("md5") or "") or None
    sidecar_pin = lookup_genome_sidecars(
        source=genome_data.get("source"),
        fasta_sha256=genome_data.get("sha256"),
        final=str(genome_data.get("final") or ""),
        fasta_url=str(genome_data.get("url") or ""),
        genome_data=genome_data,
        reflib_dir=reflib_dir,
    )
    if restart or status != "installed":
        url = genome_data["url"]
        expected = genome_data.get("sha256") or None
        manifest_for = (
            genome_source_manifest_key(Path(reflib_dir), Path(final_path).name, url)
            if expected is None
            else None
        )
        reused: _ReusableFasta | None = None
        if not restart and status == "unindexed":
            reused = _can_reuse_unindexed_fasta(
                final_path, expected, manifest_for, url, cancel_event
            )
            if cancel_event and cancel_event.is_set():
                return False
        if reused is not None:
            if reused.source_sha256 is not None:
                record = _RecompressionRecord(
                    final_path, url, reused.source_sha256, cancel_event
                )
                record.owned = reused.recompressed
            try:
                logging.info(
                    "Reusing verified unindexed reference %s; resuming indexing.",
                    genome_data["final"],
                )
                _require_reuse_identity(final_path, reused.identity)
                if not reused.recompressed:
                    verify_if_recorded(Path(final_path))
                    _require_reuse_identity(final_path, reused.identity)
                if not process_reference_file(
                    target,
                    status_callback,
                    cancel_event,
                    reference_uri=uri,
                    expected_identity=reused.identity,
                    after_recompress=record.write if record else None,
                    sidecar_pin=None if reused.recompressed else sidecar_pin,
                    expected_signature=expected_signature,
                    progress_callback=progress_callback,
                ):
                    return False
                processed = True
            except VerifiedInputChangedError:
                logging.warning(
                    "Unindexed reference %s changed after verification; re-downloading.",
                    genome_data["final"],
                )
                _remove_genome_indexes(target)
                record = None
        if not processed:
            if staging is not None:
                replacement = genome_restart_target(Path(final_path), url)
                source_dir = replacement.parent
                if (
                    staging.is_symlink()
                    or source_dir.is_symlink()
                    or not read_scope.may_follow(source_dir)
                ):
                    raise WGSExtractError(
                        f"Cannot use restart staging folder: {source_dir}"
                    )
                staging.mkdir(exist_ok=True, mode=0o700)
                source_dir.mkdir(exist_ok=True, mode=0o700)
                target = str(replacement)
                if replacement.is_symlink():
                    raise WGSExtractError(
                        f"Cannot use a symlink as restart staging: {target}"
                    )
            logging.info(
                f"Downloading {genome_data['label']} from {genome_data['source']}..."
            )
            ready = bool(
                staging
                and expected
                and Path(target).is_file()
                and verify_download_sha256(target, expected)
            )
            receipt_kept = False
            if manifest_for is not None:
                path = manifest_path(manifest_for)
                receipt_kept = path.exists()
                if not receipt_kept:
                    cleanup.callback(path.unlink, missing_ok=True)
            if not ready and not download_file(
                url,
                target,
                progress_callback,
                cancel_event,
                expected_sha256=expected,
                manifest_for=manifest_for,
            ):
                return False
            fasta_verified_for_sidecars = bool(expected)
            if staging is None:
                manifest_path(Path(final_path)).unlink(missing_ok=True)
            if cancel_event and cancel_event.is_set():
                return False
            # A receipt first written now is removed if this install fails, so
            # it can't vouch for a recompressed FASTA on resume.
            source = expected
            if manifest_for is not None and receipt_kept:
                source = recorded_sha256(manifest_for, url=url)
            record = None
            if staging is None and source is not None:
                record = _RecompressionRecord(final_path, url, source, cancel_event)
    else:
        verify_if_recorded(Path(final_path))
    if not processed:
        try:
            download_identity = (
                _verified_download_identity(final_path, record.source_sha256)
                if record is not None
                else None
            )
            if not process_reference_file(
                target,
                status_callback,
                cancel_event,
                reference_uri=uri,
                expected_identity=download_identity,
                after_recompress=record.write if record else None,
                sidecar_pin=sidecar_pin if fasta_verified_for_sidecars else None,
                expected_signature=expected_signature,
                progress_callback=progress_callback,
            ):
                return False
        except VerifiedInputChangedError as e:
            logging.error(f"{e}; download it again.")
            _remove_genome_indexes(target)
            return False
    if record is not None:
        # Indexed: an installed FASTA isn't checksummed on every use.
        record.remove_owned()
    expected = genome_data.get("md5")
    if expected:
        try:
            verify_sequence_signature(
                genome_data["final"], read_fai_lengths(target), expected
            )
        except WGSExtractError as error:
            logging.error(str(error))
            # Do not advertise a rejected mirror as installed or trust it on retry.
            _remove_genome_files(target)
            return False
    if staging is not None:
        _publish_genome_replacement(Path(target), Path(final_path), cancel_event)
    cleanup.pop_all()
    if staging is not None:
        shutil.rmtree(staging, ignore_errors=True)
    _record_n_counts(
        final_path,
        genome_data["final"],
        str(Path(final_path).parent),
        status_callback,
        cancel_event,
    )
    return True


def _publish_genome_replacement(
    staged: Path, dest: Path, cancel: CancelEvent | None
) -> None:
    def checkpoint() -> None:
        if cancel and cancel.is_set():
            raise DownloadCancelled(f"{dest.name} installation cancelled.")

    pairs = verified_indexes(dest)
    retired = list(managed_genome_files(dest))
    retired.append(Path(reference_dict_path(dest)))
    outputs = {Path(reference_dict_path(staged)): Path(fasta_prefix(dest) + ".dict")}
    for suffix in (".fai", ".gzi"):
        index = Path(f"{staged}{suffix}")
        if index.is_file():
            outputs[index] = Path(f"{dest}{suffix}")
    outputs[staged] = dest
    publish_output_set(
        outputs,
        retire=(*retired, *(manifest_path(path) for path in (*retired, dest))),
        checkpoint=checkpoint,
        finalize=checkpoint,
    )
    remove_verified_indexes(pairs)


def _record_n_counts(
    fasta: str,
    name: str,
    genomes_dir: str,
    status_callback: Callable[[str], None] | None,
    cancel_event: CancelEvent | None,
) -> None:
    """Measure a genome's N bases into its library's table, unless the release's
    table or the library's already has them. A cancelled count records none,
    so the next processing counts again."""
    from wgsextract_cli.core.ref_library import ncount_table
    from wgsextract_cli.core.ref_library.ncount import count_sequence_ns

    signature = sequence_signature(read_fai_lengths(fasta))
    if any(e.key == (name, signature) for e in ncount_table.load_table([genomes_dir])):
        return
    logging.info(f"Counting the N bases of {name}...")
    if status_callback:
        status_callback("Processing: Counting N bases...")
    try:
        counts = count_sequence_ns(
            fasta, lambda: cancel_event is not None and cancel_event.is_set()
        )
    except (OSError, EOFError, ValueError) as e:
        logging.warning(f"Could not count the N bases of {name}: {e}")
        return
    if counts is None:
        return
    entry = ncount_table.measured_entry(name, signature, counts)
    try:
        ncount_table.add_to_library(genomes_dir, entry)
    except (OSError, WGSExtractError) as e:
        # The genome is installed; only its N counts go unrecorded.
        logging.warning(f"Could not record the N bases of {name}: {e}")


def effective_bootstrap_release(
    reflib_dir: str | Path | None = None,
) -> tuple[str, str, str, int | None]:
    """Return ``(version, url, sha256, size)`` for bootstrap, preferring a newer
    compatible same-major remote catalog entry when cached."""
    from wgsextract_cli.core.constants import (
        BOOTSTRAP_MAJOR,
        BOOTSTRAP_SHA256,
        BOOTSTRAP_URL,
        BOOTSTRAP_VERSION,
    )
    from wgsextract_cli.core.data_catalog import data_pack_update, parse_version

    info = data_pack_update(
        "bootstrap",
        None,
        bundled_version=BOOTSTRAP_VERSION,
        reflib_dir=reflib_dir,
    )
    if (
        info.get("catalogSource") == "remote"
        and isinstance(info.get("availableVersion"), str)
        and isinstance(info.get("url"), str)
        and isinstance(info.get("sha256"), str)
    ):
        parsed = parse_version(info["availableVersion"])
        if parsed is not None and parsed[0] == BOOTSTRAP_MAJOR:
            size = info.get("downloadBytes")
            return (
                info["availableVersion"],
                info["url"],
                info["sha256"],
                size if isinstance(size, int) and not isinstance(size, bool) else None,
            )
    return (BOOTSTRAP_VERSION, BOOTSTRAP_URL, BOOTSTRAP_SHA256, None)


def download_bootstrap(
    reflib_dir: str,
    cancel_event: CancelEvent | None = None,
    progress_callback: ProgressCallback | None = None,
) -> bool:
    """Downloads and extracts the reference library bootstrap."""
    from wgsextract_cli.core.constants import BOOTSTRAP_FILENAME

    bootstrap_version, bootstrap_url, bootstrap_sha256, _ = effective_bootstrap_release(
        reflib_dir
    )
    require_bootstrap_scope(reflib_dir)
    if not Path(reflib_dir).exists():
        Path(reflib_dir).mkdir(parents=True, exist_ok=True)

    normalize_bootstrap_layout(reflib_dir)
    if bootstrap_is_current(reflib_dir):
        if not (missing := missing_shipped_resources(reflib_dir)):
            logging.info("Reference bootstrap assets are already installed.")
            return install_bootstrap_support_files(reflib_dir)
        # The marker stays: only the missing files are restored (#2609).
        logging.info(
            "Reinstalling the reference bootstrap to restore: " + ", ".join(missing)
        )

    dest_path = str(Path(reflib_dir, BOOTSTRAP_FILENAME))
    # An archive left by an interrupted run is re-extracted if it still verifies.
    reuse = Path(dest_path).is_file() and verify_download_sha256(
        dest_path, bootstrap_sha256
    )
    if not reuse and not _download_bootstrap_archive(
        bootstrap_url, dest_path, bootstrap_sha256, progress_callback, cancel_event
    ):
        return False
    if cancel_event and cancel_event.is_set():
        return False

    logging.info(f"Extracting bootstrap to {reflib_dir}...")
    try:
        from wgsextract_cli.core.ref_library.bootstrap_scope import (
            BOOTSTRAP_REPLACE_FILES,
            BOOTSTRAP_REPLACE_PREFIXES,
        )

        extract_archive_keep_existing(
            dest_path,
            reflib_dir,
            replace_files=BOOTSTRAP_REPLACE_FILES,
            replace_prefixes=BOOTSTRAP_REPLACE_PREFIXES,
        )
        normalize_bootstrap_layout(reflib_dir)
        if not install_bootstrap_support_files(reflib_dir):
            return False
        marker = Path(reflib_dir, BOOTSTRAP_MARKER_PREFIX + bootstrap_version)
        if not read_scope.may_follow(marker):
            raise WGSExtractError(
                f"Bootstrap marker {marker} is outside the allowed folders."
            )
        marker.write_text(bootstrap_sha256 + "\n", encoding="utf-8", newline="\n")
        Path(dest_path).unlink()
        manifest_path(Path(dest_path)).unlink(missing_ok=True)
        logging.info("Bootstrap extraction complete.")
        return True
    except (OSError, tarfile.TarError, WGSExtractError) as e:
        logging.error(f"Failed to extract bootstrap: {e}")
        return False


_MICROARRAY_PACK_MARKER = ".pack-complete"


def microarray_pack_installed(reflib_dir: str) -> bool:
    """Return True when the microarray templates and all-sites pack is completely installed."""
    root = Path(reflib_dir, "microarray")
    marker = root / _MICROARRAY_PACK_MARKER
    if (
        read_scope.may_follow(marker)
        and read_scope.may_follow(root / "raw_file_templates")
        and read_scope.may_follow(root / "all_sites")
        and marker.is_file()
        and (root / "raw_file_templates").is_dir()
        and (root / "all_sites").is_dir()
    ):
        return True
    return _microarray_pack_files_present(reflib_dir)


def _microarray_pack_files_present(reflib_dir: str) -> bool:
    from wgsextract_cli.core.microarray.all_sites import BUILD_TAGS, all_sites_name

    root = Path(reflib_dir, "microarray")
    templates_dir = root / "raw_file_templates"
    all_sites_dir = root / "all_sites"
    if not (
        read_scope.may_follow(reflib_dir)
        and read_scope.may_follow(root)
        and read_scope.may_follow(templates_dir)
        and read_scope.may_follow(all_sites_dir)
    ):
        return False
    if not (templates_dir.is_dir() and all_sites_dir.is_dir()):
        return False
    # Validate extracted contents independently of any shipped completion marker.
    has_template = any(
        read_scope.may_follow(p) and p.is_file() for p in templates_dir.rglob("*.csv")
    )
    if not has_template:
        return False
    required_targets = (
        all_sites_dir / all_sites_name(tag, prefixed)
        for tag in BUILD_TAGS.values()
        for prefixed in (True, False)
    )
    return all(
        read_scope.may_follow(t)
        and t.is_file()
        and read_scope.may_follow(Path(f"{t}.tbi"))
        and Path(f"{t}.tbi").is_file()
        for t in required_targets
    )


def install_microarray_pack(
    reflib_dir: str,
    cancel_event: CancelEvent | None = None,
    progress_callback: ProgressCallback | None = None,
) -> bool:
    """Download and extract only the ``microarray/`` subtree from the bootstrap archive."""
    from wgsextract_cli.core.constants import (
        BOOTSTRAP_FILENAME,
        BOOTSTRAP_SHA256,
        BOOTSTRAP_URL,
    )

    require_bootstrap_scope(reflib_dir)
    Path(reflib_dir).mkdir(parents=True, exist_ok=True)
    dest_path = str(Path(reflib_dir, BOOTSTRAP_FILENAME))
    reuse = Path(dest_path).is_file() and verify_download_sha256(
        dest_path, BOOTSTRAP_SHA256
    )
    if not reuse and not _download_bootstrap_archive(
        BOOTSTRAP_URL, dest_path, BOOTSTRAP_SHA256, progress_callback, cancel_event
    ):
        return False
    if cancel_event and cancel_event.is_set():
        return False
    logging.info("Extracting microarray templates and targets to %s...", reflib_dir)
    try:
        with tarfile.open(dest_path, "r:*") as tar:
            root = Path(reflib_dir).resolve()
            for member in tar.getmembers():
                if cancel_event and cancel_event.is_set():
                    return False
                rel = member.name.lstrip("./")
                if rel.startswith("reference/"):
                    rel = rel[len("reference/") :]
                if not (rel == "microarray" or rel.startswith("microarray/")):
                    continue
                if member.issym() or member.islnk() or ".." in Path(rel).parts:
                    continue
                if _has_symlink_ancestor_or_self(root, PurePosixPath(rel)):
                    continue
                raw_target = root / rel
                target = raw_target.resolve()
                if not target.is_relative_to(root) or raw_target.is_symlink():
                    continue
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    extracted = tar.extractfile(member)
                    if extracted is not None:
                        with extracted, target.open("wb") as out:
                            shutil.copyfileobj(extracted, out)
        if not _microarray_pack_files_present(reflib_dir):
            raise WGSExtractError(
                "Microarray pack is missing required templates or targets"
            )
        marker_rel = PurePosixPath("microarray", _MICROARRAY_PACK_MARKER)
        marker = root / marker_rel
        if _has_symlink_ancestor_or_self(root, marker_rel):
            raise WGSExtractError(f"Refusing to write marker through symlink: {marker}")
        marker.parent.mkdir(parents=True, exist_ok=True)
        resolved_marker = marker.resolve()
        if not resolved_marker.is_relative_to(root) or marker.is_symlink():
            raise WGSExtractError(f"Marker path escapes reference library: {marker}")
        marker.write_text("complete\n", encoding="utf-8", newline="\n")
        Path(dest_path).unlink(missing_ok=True)
        manifest_path(Path(dest_path)).unlink(missing_ok=True)
        logging.info("Microarray templates and targets installed.")
        return True
    except (OSError, tarfile.TarError, WGSExtractError) as exc:
        logging.error("Failed to extract microarray pack: %s", exc)
        return False


def _download_bootstrap_archive(
    url: str,
    dest_path: str,
    sha256: str,
    progress_callback: ProgressCallback | None,
    cancel_event: CancelEvent | None,
) -> bool:
    logging.info(f"Downloading bootstrap from {url}...")
    for attempt in range(1, 4):
        if cancel_event and cancel_event.is_set():
            return False
        if download_file(
            url,
            dest_path,
            progress_callback,
            cancel_event,
            expected_sha256=sha256,
            resolve_release_digest=False,
        ):
            return cancel_event is None or not cancel_event.is_set()
        if cancel_event and cancel_event.is_set():
            return False
        if attempt < 3:
            logging.warning(
                "Bootstrap download failed; retrying (%s/3)...", attempt + 1
            )
    return False


def _has_symlink_ancestor_or_self(dest_root: Path, name: PurePosixPath) -> bool:
    current = dest_root
    for part in name.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _should_replace_bootstrap_member(
    name: PurePosixPath,
    replace_files: frozenset[str],
    replace_prefixes: tuple[str, ...],
) -> bool:
    rel = name.as_posix().removeprefix("reference/")
    return rel in replace_files or any(
        rel.startswith(prefix) for prefix in replace_prefixes
    )


def extract_archive_keep_existing(
    archive_path: str,
    dest_dir: str,
    *,
    replace_files: frozenset[str] = frozenset(),
    replace_prefixes: tuple[str, ...] = (),
) -> None:
    """Extract regular files and directories from a tar archive.

    Never overwrites existing files by default (equivalent to `tar -xkf` on
    every platform). When ``replace_files`` or ``replace_prefixes`` are passed,
    only matching regular bootstrap-managed files may be replaced while user
    files and symlinks are preserved. Members that would land outside dest_dir
    are rejected; links and special files are skipped, as is macOS
    AppleDouble/Finder metadata.
    """
    if not read_scope.may_follow(archive_path) or not read_scope.may_follow(dest_dir):
        raise WGSExtractError(
            "Bootstrap archive or destination is outside the allowed folders."
        )
    dest_root = Path(dest_dir).resolve()
    with tarfile.open(archive_path, "r:*") as archive:
        for member in archive:
            name = PurePosixPath(member.name)
            if (
                name.name.startswith("._")
                or name.name == ".DS_Store"
                or "__MACOSX" in name.parts
            ):
                continue
            if name.is_absolute() or ".." in name.parts:
                raise WGSExtractError(f"Unsafe path in archive: {member.name}")
            if (replace_files or replace_prefixes) and _has_symlink_ancestor_or_self(
                dest_root, name
            ):
                continue
            raw_target = dest_root / name
            target = raw_target.resolve()
            if (
                not target.is_relative_to(dest_root)
                or not read_scope.may_follow(raw_target)
                or not read_scope.may_follow(target)
            ):
                raise WGSExtractError(f"Unsafe path in archive: {member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                logging.warning("Skipping non-regular archive member: %s", member.name)
                continue
            if raw_target.is_symlink():
                continue
            if target.exists():
                if (
                    target.is_symlink()
                    or not target.is_file()
                    or not _should_replace_bootstrap_member(
                        name, replace_files, replace_prefixes
                    )
                ):
                    continue
            source = archive.extractfile(member)
            if source is None:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(target.name + ".partial")
            with source:
                if (
                    partial.is_symlink()
                    or not partial.resolve().is_relative_to(dest_root)
                    or not read_scope.may_follow(partial)
                    or not read_scope.may_follow(partial.resolve())
                ):
                    raise WGSExtractError(
                        f"Unsafe extraction partial path: {member.name}"
                    )
                opened = False

                def _open_partial(path: str, flags: int) -> int:
                    nonlocal opened
                    fd = os.open(
                        path,
                        flags | getattr(os, "O_NOFOLLOW", 0),
                        0o666,
                    )
                    opened = True
                    return fd

                try:
                    with open(partial, "wb", opener=_open_partial) as out:
                        shutil.copyfileobj(source, out, 1024 * 1024)
                    partial.replace(target)
                except OSError as exc:
                    if not opened and exc.errno == errno.ELOOP:
                        raise WGSExtractError(
                            f"Unsafe extraction partial path: {member.name}"
                        ) from exc
                    raise
                finally:
                    if opened:
                        partial.unlink(missing_ok=True)


_LEGACY_BOOTSTRAP_SENTINELS = LEGACY_BOOTSTRAP_SENTINELS


def _bootstrap_has_leftover_archive(root: Path) -> bool:
    """Whether an interrupted bootstrap download/extraction left an archive behind."""
    from wgsextract_cli.core.constants import BOOTSTRAP_FILENAME

    archive = root / BOOTSTRAP_FILENAME
    leftovers = ("", ".partial", ".partial.segments", ".partial.source")
    return any(Path(f"{archive}{suffix}").exists() for suffix in leftovers)


def missing_shipped_resources(reflib_dir: str) -> list[str]:
    """The liftOver chains the installed bootstrap's manifest lists that
    ``reflib_dir`` lacks (#2609). Microarray templates/targets are managed as a
    separate removable pack."""
    root = Path(reflib_dir)
    manifest = root / "bootstrap_manifest.json"
    if not (read_scope.may_follow(manifest) and manifest.is_file()):
        return []
    try:
        # An online-only manifest is refused, not recalled (#2609).
        with reference_read(manifest):
            shipped = json.loads(manifest.read_text(encoding="utf-8"))["files"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    if not isinstance(shipped, (list, dict)) or not all(
        isinstance(name, str) for name in shipped
    ):
        return []
    missing = []
    for name in shipped:
        relative = name.removeprefix("reference/")
        if not ("/" not in relative and ".chain" in relative):
            continue
        path = root / relative
        if read_scope.may_follow(path) and not path.is_file():
            missing.append(relative)
    return missing


def bootstrap_is_current(reflib_dir: str) -> bool:
    """Whether the effective bootstrap release is completely installed."""
    bootstrap_version, _, _, _ = effective_bootstrap_release(reflib_dir)
    root = Path(reflib_dir)
    if not root.is_dir() or _bootstrap_has_leftover_archive(root):
        return False
    return (root / (BOOTSTRAP_MARKER_PREFIX + bootstrap_version)).is_file()


def bootstrap_has_support_assets(reflib_dir: str) -> bool:
    """Whether any complete bootstrap release is installed in ``reflib_dir``."""
    root = Path(reflib_dir)
    if not root.is_dir() or _bootstrap_has_leftover_archive(root):
        return False
    if any(root.glob(BOOTSTRAP_MARKER_PREFIX + "*")):
        return True
    return all((root / name).is_file() for name in BOOTSTRAP_SUPPORT_SENTINELS) or all(
        (root / name).is_file() for name in _LEGACY_BOOTSTRAP_SENTINELS
    )


def require_bootstrap_major(reflib_dir: str | None, purpose: str) -> None:
    """Refuse ``purpose`` unless ``reflib_dir`` has a bootstrap of this release's
    major version: a different major is incompatible (#2609)."""
    from wgsextract_cli.core.constants import BOOTSTRAP_MAJOR

    installed = (
        bootstrap_installed_version(reflib_dir)
        if reflib_dir
        and read_scope.may_follow(reflib_dir)
        and Path(reflib_dir).is_dir()
        else None
    )
    if installed and int(installed.split(".", 1)[0]) == BOOTSTRAP_MAJOR:
        return
    found = f"bootstrap v{installed}" if installed else "no reference bootstrap"
    raise UsageError(
        f"{purpose} needs reference bootstrap v{BOOTSTRAP_MAJOR}. The reference "
        f"library {reflib_dir} has {found}. Run 'wgsextract data get bootstrap' (Reference page) to update it."
        if reflib_dir
        else f"{purpose} needs reference bootstrap v{BOOTSTRAP_MAJOR}. No reference "
        "library is set; run 'wgsextract data get bootstrap' (Reference page)."
    )


def bootstrap_installed_version(reflib_dir: str) -> str | None:
    """Return the highest completed release marker, if the library has one."""
    versions = (
        marker.name.removeprefix(BOOTSTRAP_MARKER_PREFIX)
        for marker in Path(reflib_dir).glob(BOOTSTRAP_MARKER_PREFIX + "*")
        if marker.is_file()
    )
    return max(
        (
            version
            for version in versions
            if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
        ),
        key=lambda version: tuple(map(int, version.split("."))),
        default=None,
    )


def install_bootstrap_support_files(reflib_dir: str) -> bool:
    ok = install_ploidy_files(reflib_dir)
    if ok:
        logging.info("Reference bootstrap support files are ready.")
    return ok


def _read_installed_ploidy(path: Path) -> str | None:
    """Return existing valid ploidy text, or ``None`` if missing or proven invalid.

    Raises ``OnlineOnlyError`` or ``OSError`` when an existing file cannot be
    inspected or read, so callers never overwrite an unreadable custom file.
    """
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise IsADirectoryError(errno.EISDIR, "Not a regular file", str(path))
    if is_cloud_offline_path(path) and not execution_context.has_online_only_approval(
        path
    ):
        raise OnlineOnlyError(path)
    if info.st_size <= 0:
        return None
    try:
        with reference_read(path):
            text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None
    return text if has_ploidy_content(text) else None


def install_ploidy_files(reflib_dir: str) -> bool:
    outputs = {
        "GRCh37": Path(reflib_dir, "ploidy_hg19.txt"),
        "GRCh38": Path(reflib_dir, "ploidy_hg38.txt"),
    }
    for output in outputs.values():
        if not read_scope.may_follow(output):
            raise WGSExtractError(
                f"Ploidy file {output} is outside the allowed folders."
            )
    ok = True
    for alias, output in outputs.items():
        try:
            existing = _read_installed_ploidy(output)
        except OnlineOnlyError:
            raise
        except OSError as e:
            logging.error("Failed to read existing ploidy file %s: %s", output, e)
            ok = False
            continue
        if existing is not None and existing != _OLD_PLOIDY_TEMPLATES[alias]:
            logging.info("Ploidy file already installed: %s", output)
            continue
        logging.info("Installing ploidy file for %s: %s", alias, output)
        try:
            content = _ploidy_content(alias).replace("\r\n", "\n")
            if not has_ploidy_content(content):
                raise WGSExtractError(
                    f"Generated ploidy file for {alias} is empty or invalid."
                )
            atomic_write(output, content.encode("utf-8"), new_mode=0o666)
        except (OSError, WGSExtractError) as e:
            logging.error("Failed to install ploidy file %s: %s", output, e)
            ok = False
    return ok


def _ploidy_content(alias: str) -> str:
    try:
        result = run_command(
            ["bcftools", "call", "--ploidy", f"{alias}?"],
            capture_output=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        # bcftools prints the definition on stderr (and exits 255).
        text = f"{getattr(result, 'stdout', '') or ''}{getattr(result, 'stderr', '') or ''}"
        if "chrX" in text and "*" in text:
            return text
    except (OSError, subprocess.SubprocessError):
        logging.debug("Could not query bcftools built-in ploidy for %s.", alias)
    return _PLOIDY_TEMPLATES[alias]
