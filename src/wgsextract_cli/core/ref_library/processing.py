from __future__ import annotations

import contextlib
import filecmp
import hashlib
import logging
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.annotation_resources import (
    GNOMAD_URLS,
    CancelEvent,
    ProgressCallback,
)
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.bgzf import ensure_bgzf
from wgsextract_cli.core.chromosomes import chromosome_name
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.download_progress import DownloadCancelled
from wgsextract_cli.core.execution_context import current
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.ref_library.assets import (
    GENOME_SIDECARS,
    genome_restart_dir,
    n_count_paths,
    read_fai_lengths,
    reference_dict_path,
    reference_genomes_dir,
    reference_work_lock,
    sequence_signature,
    verify_sequence_signature,
)
from wgsextract_cli.core.ref_library.catalog import get_genome_status
from wgsextract_cli.core.ref_library.download_manifest import (
    genome_source_manifest_folder,
    manifest_path,
    recorded_sha256,
    verify_if_recorded,
    warn_unpinned,
)
from wgsextract_cli.core.ref_library.downloads import (
    download_file,
    verify_download_sha256,
)
from wgsextract_cli.core.ref_library.layout import (
    LEGACY_DOWNLOADS_DIR,
    download_path,
    downloads_dir,
)
from wgsextract_cli.core.utils import (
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
    "GRCh37": _ploidy_template((60000, 2699521, 154931043), 59373566),
    "GRCh38": _ploidy_template((9999, 2781480, 155701381), 57227415),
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
        except (OSError, WGSExtractError) as e:
            logging.error(f"Failed to install gnomAD {build}: {e}")
            success = False

    return success


def _remove_genome_files(base_path: str) -> None:
    """The FASTA, everything made from it, and its sequence dictionary."""
    for path in [
        Path(base_path),
        *(Path(base_path + ext) for ext in GENOME_SIDECARS),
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


def process_reference_file(
    fasta_path: str,
    status_callback: Callable[[str], None] | None = None,
    cancel_event: CancelEvent | None = None,
    *,
    reference_uri: str | None = None,
) -> bool:
    from wgsextract_cli.core.fasta_index import build_fasta_indexes

    logging.info(f"Processing reference: {fasta_path}")

    try:
        bgzf_path = ensure_bgzf(fasta_path, status_callback, cancel_event)
    except WGSExtractError as e:
        # A corrupt download: False lets the caller try the next mirror.
        logging.error(str(e))
        return False
    if not bgzf_path:
        return False

    if cancel_event and cancel_event.is_set():
        return False

    dict_path = reference_dict_path(bgzf_path)
    try:
        logging.info("Generating sequence dictionary...")
        if status_callback:
            status_callback("Processing: Generating Dictionary...")
        args = ["-u", reference_uri] if reference_uri is not None else []
        if not _run_reference_tool(
            ["samtools", "dict", *args, bgzf_path, "-o", dict_path], cancel_event
        ):
            return False

        logging.info("Indexing FASTA...")
        if status_callback:
            status_callback("Processing: Indexing FASTA...")
        if not build_fasta_indexes(
            bgzf_path, run=lambda command: _run_reference_tool(command, cancel_event)
        ):
            return False

    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        logging.error(f"Indexing failed: {e}")
        return False

    return True


def download_and_process_genome(
    genome_data: Mapping[str, str],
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
    genome_data: Mapping[str, str],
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


def _prepare_genome_checked(
    genome_data: Mapping[str, str],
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
    if restart or get_genome_status(genome_data["final"], reflib_dir) != "installed":
        url = genome_data["url"]
        expected = genome_data.get("sha256") or None
        if staging is not None:
            source_dir = staging / hashlib.sha256(url.encode()).hexdigest()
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
            target = str(source_dir / Path(final_path).name)
            if Path(target).is_symlink():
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
        manifest_for = (
            genome_source_manifest_folder(Path(reflib_dir), Path(final_path).name)
            / hashlib.sha256(url.encode()).hexdigest()
            / Path(final_path).name
            if expected is None
            else None
        )
        if manifest_for is not None:
            path = manifest_path(manifest_for)
            if not path.exists():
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
        if staging is None:
            manifest_path(Path(final_path)).unlink(missing_ok=True)
        if cancel_event and cancel_event.is_set():
            return False
    else:
        verify_if_recorded(Path(final_path))
    uri = Path(os.path.abspath(final_path)).as_uri() if staging is not None else None
    if not process_reference_file(
        target, status_callback, cancel_event, reference_uri=uri
    ):
        return False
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

    retired = [Path(f"{dest}{suffix}") for suffix in GENOME_SIDECARS]
    retired.append(Path(reference_dict_path(dest)))
    outputs = {Path(reference_dict_path(staged)): retired[-1]}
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


def download_bootstrap(
    reflib_dir: str,
    cancel_event: CancelEvent | None = None,
    progress_callback: ProgressCallback | None = None,
) -> bool:
    """Downloads and extracts the reference library bootstrap."""
    from wgsextract_cli.core.constants import (
        BOOTSTRAP_FILENAME,
        BOOTSTRAP_SHA256,
        BOOTSTRAP_URL,
        BOOTSTRAP_VERSION,
    )

    if not Path(reflib_dir).exists():
        Path(reflib_dir).mkdir(parents=True, exist_ok=True)

    normalize_bootstrap_layout(reflib_dir)
    if bootstrap_is_current(reflib_dir):
        logging.info("Reference bootstrap assets are already installed.")
        return install_bootstrap_support_files(reflib_dir)

    dest_path = str(Path(reflib_dir, BOOTSTRAP_FILENAME))
    # An archive left by an interrupted run is re-extracted if it still verifies.
    reuse = Path(dest_path).is_file() and verify_download_sha256(
        dest_path, BOOTSTRAP_SHA256
    )
    if not reuse and not _download_bootstrap_archive(
        BOOTSTRAP_URL, dest_path, BOOTSTRAP_SHA256, progress_callback, cancel_event
    ):
        return False
    if cancel_event and cancel_event.is_set():
        return False

    logging.info(f"Extracting bootstrap to {reflib_dir}...")
    try:
        extract_archive_keep_existing(dest_path, reflib_dir)
        normalize_bootstrap_layout(reflib_dir)
        if not install_bootstrap_support_files(reflib_dir):
            return False
        Path(reflib_dir, BOOTSTRAP_MARKER_PREFIX + BOOTSTRAP_VERSION).write_text(
            BOOTSTRAP_SHA256 + "\n", encoding="utf-8", newline="\n"
        )
        Path(dest_path).unlink()
        manifest_path(Path(dest_path)).unlink(missing_ok=True)
        logging.info("Bootstrap extraction complete.")
        return True
    except (OSError, tarfile.TarError, WGSExtractError) as e:
        logging.error(f"Failed to extract bootstrap: {e}")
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


def extract_archive_keep_existing(archive_path: str, dest_dir: str) -> None:
    """Extract regular files and directories from a tar archive, never overwriting.

    Equivalent to `tar -xkf` on every platform. Members that would land outside
    dest_dir are rejected; links and special files are skipped, as is macOS
    AppleDouble/Finder metadata.
    """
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
            target = (dest_root / name).resolve()
            if (
                name.is_absolute()
                or ".." in name.parts
                or not target.is_relative_to(dest_root)
            ):
                raise WGSExtractError(f"Unsafe path in archive: {member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                logging.warning("Skipping non-regular archive member: %s", member.name)
                continue
            if target.exists():
                continue
            source = archive.extractfile(member)
            if source is None:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(target.name + ".partial")
            try:
                with source, open(partial, "wb") as out:
                    shutil.copyfileobj(source, out, 1024 * 1024)
                partial.replace(target)
            finally:
                partial.unlink(missing_ok=True)


# Written once a bootstrap is fully extracted, e.g. ``.bootstrap-0.2.0``.
BOOTSTRAP_MARKER_PREFIX = ".bootstrap-"
# Libraries extracted before the marker existed: files spread across the
# archive, so an interrupted extraction is not taken for a finished one, and
# that no command deletes (unlike genomes/*_ncnt.csv, removed with a genome).
_LEGACY_BOOTSTRAP_SENTINELS = (
    "chm13v2-grch38.chain",
    "hg19-chm13v2.chain",
    "microarray/raw_file_templates/head/MyHeritage_V2.csv",
    "xgen_plus_spikein.GRCh38num.bed",
)


def _bootstrap_has_leftover_archive(root: Path) -> bool:
    """Whether an interrupted bootstrap download/extraction left an archive behind."""
    from wgsextract_cli.core.constants import BOOTSTRAP_FILENAME

    archive = root / BOOTSTRAP_FILENAME
    leftovers = ("", ".partial", ".partial.segments", ".partial.source")
    return any(Path(f"{archive}{suffix}").exists() for suffix in leftovers)


def bootstrap_is_current(reflib_dir: str) -> bool:
    """Whether the current ``BOOTSTRAP_VERSION`` is completely installed."""
    from wgsextract_cli.core.constants import BOOTSTRAP_VERSION

    root = Path(reflib_dir)
    if not root.is_dir() or _bootstrap_has_leftover_archive(root):
        return False
    return (root / (BOOTSTRAP_MARKER_PREFIX + BOOTSTRAP_VERSION)).is_file()


def bootstrap_has_support_assets(reflib_dir: str) -> bool:
    """Whether any complete bootstrap release is installed in ``reflib_dir``."""
    root = Path(reflib_dir)
    if not root.is_dir() or _bootstrap_has_leftover_archive(root):
        return False
    if any(root.glob(BOOTSTRAP_MARKER_PREFIX + "*")):
        return True
    return all((root / name).is_file() for name in _LEGACY_BOOTSTRAP_SENTINELS)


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


# Bootstrap files and subtrees whose content legitimately updates between
# bootstrap releases (e.g. v0.2.0/v0.3.0 -> v0.4.0) and should replace the
# older copy on flatten.
_BOOTSTRAP_REPLACE_FILES = frozenset({"00README.txt"})
_BOOTSTRAP_REPLACE_PREFIXES = ("microarray/raw_file_templates/",)


def normalize_bootstrap_layout(reflib_dir: str) -> None:
    nested = str(Path(reflib_dir, "reference"))
    if Path(nested).is_dir():
        _merge_directory(
            nested,
            reflib_dir,
            replace_files=_BOOTSTRAP_REPLACE_FILES,
            replace_prefixes=_BOOTSTRAP_REPLACE_PREFIXES,
        )
        _remove_empty_directories(nested)
        if Path(nested).is_dir() and not os.listdir(nested):
            Path(nested).rmdir()
    _remove_macos_metadata(reflib_dir)
    # The archive still carries an empty ref/; downloads now go in downloads/.
    legacy = Path(reflib_dir, LEGACY_DOWNLOADS_DIR)
    if legacy.is_dir() and not legacy.is_symlink() and not os.listdir(legacy):
        with contextlib.suppress(OSError):  # something was just written there
            legacy.rmdir()


def install_bootstrap_support_files(reflib_dir: str) -> bool:
    ok = install_ploidy_files(reflib_dir)
    if ok:
        logging.info("Reference bootstrap support files are ready.")
    return ok


def install_ploidy_files(reflib_dir: str) -> bool:
    outputs = {
        "GRCh37": str(Path(reflib_dir, "ploidy_hg19.txt")),
        "GRCh38": str(Path(reflib_dir, "ploidy_hg38.txt")),
    }
    ok = True
    for alias, output in outputs.items():
        existing = (
            Path(output).read_text(encoding="utf-8") if Path(output).is_file() else None
        )
        if existing is not None and existing != _OLD_PLOIDY_TEMPLATES[alias]:
            logging.info("Ploidy file already installed: %s", output)
            continue
        logging.info("Installing ploidy file for %s: %s", alias, output)
        try:
            content = _ploidy_content(alias)
            with open(output, "w", encoding="utf-8", newline="\n") as ploidy_file:
                ploidy_file.write(content)
        except OSError as e:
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


def _merge_directory(
    src: str,
    dst: str,
    *,
    replace_files: frozenset[str] = frozenset(),
    replace_prefixes: tuple[str, ...] = (),
    _rel: str = "",
) -> None:
    Path(dst).mkdir(parents=True, exist_ok=True)
    for name in os.listdir(src):
        source = str(Path(src, name))
        if name.startswith("._") or name == ".DS_Store":
            _remove_path(source)
            continue
        rel_path = f"{_rel}/{name}" if _rel else name
        target = str(Path(dst, name))
        if Path(source).is_dir() and not Path(source).is_symlink():
            if Path(target).is_symlink():
                logging.warning(
                    "Leaving bootstrap directory in place; target is a symlink: %s",
                    target,
                )
                continue
            _merge_directory(
                source,
                target,
                replace_files=replace_files,
                replace_prefixes=replace_prefixes,
                _rel=rel_path,
            )
            if not os.listdir(source):
                Path(source).rmdir()
        elif not Path(target).exists() and not Path(target).is_symlink():
            shutil.move(source, target)
        elif (
            (
                rel_path in replace_files
                or any(rel_path.startswith(prefix) for prefix in replace_prefixes)
            )
            and Path(source).is_file()
            and not Path(source).is_symlink()
            and Path(target).is_file()
            and not Path(target).is_symlink()
        ):
            Path(source).replace(target)
        elif (
            Path(source).is_file()
            and Path(target).is_file()
            and filecmp.cmp(source, target, shallow=False)
        ):
            Path(source).unlink()
        else:
            logging.warning("Leaving duplicate bootstrap file in place: %s", source)


def _remove_macos_metadata(root: str) -> None:
    if not Path(root).is_dir():
        return
    for current_dir, dirs, files in os.walk(root):
        for file_name in files:
            if file_name.startswith("._") or file_name == ".DS_Store":
                _remove_path(str(Path(current_dir, file_name)))
        for directory in list(dirs):
            if directory == "__MACOSX":
                _remove_path(str(Path(current_dir, directory)))
                dirs.remove(directory)


def _remove_empty_directories(root: str) -> None:
    if not Path(root).is_dir():
        return
    for current_dir, _, _ in os.walk(root, topdown=False):
        if current_dir != root and not os.listdir(current_dir):
            Path(current_dir).rmdir()


def _remove_path(path: str) -> None:
    if Path(path).is_dir() and not Path(path).is_symlink():
        shutil.rmtree(path)
    elif Path(path).exists():
        Path(path).unlink()
