from __future__ import annotations

import errno
import logging
import os
import shlex
import shutil
import subprocess
import tempfile
from contextlib import ExitStack, suppress
from http.client import HTTPException
from pathlib import Path
from typing import IO

from wgsextract_cli.api._runtime import cancel_event, checkpoint
from wgsextract_cli.api._specs.data import (
    DataCheckParams,
    DataGetParams,
    DataRemoveParams,
)
from wgsextract_cli.commands._messages.vep import LOG_MESSAGES
from wgsextract_cli.commands.data_resources.vep_rs_cache import (
    build_vep_rs_cache,
    verify_vep_rs_cache,
)
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.cancellable_http import http_response
from wgsextract_cli.core.chromosomes import (
    MITOCHONDRIAL_ALIASES,
    chromosome_name,
    strip_chr_prefix,
)
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.download_progress import redact_url
from wgsextract_cli.core.errors import CodedError
from wgsextract_cli.core.network_policy import require_download, require_network
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.process_registry import terminate_trees
from wgsextract_cli.core.ref_library import download_file
from wgsextract_cli.core.results import current_result, human_output, warn
from wgsextract_cli.core.utils import (
    WGSExtractError,
    popen,
    run_command,
)
from wgsextract_cli.core.vep_engines import (
    VEP_MIRRORS as VEP_MIRRORS,
)
from wgsextract_cli.core.vep_engines import (
    require_assembly,
)


def _python_bsd_sum(file_path: str) -> int:
    checksum = 0
    with reference_read(file_path), open(file_path, "rb") as f:
        while chunk := f.read(1 << 20):
            checkpoint()
            for byte in chunk:
                checksum = (((checksum >> 1) | ((checksum & 1) << 15)) + byte) & 0xFFFF
    return checksum


def _native_bsd_sum(file_path: str) -> tuple[int, int] | None:
    """BSD sum via the system tool (macOS `cksum -o 1`, GNU `sum -r`), if present."""
    for cmd in (["cksum", "-o", "1"], ["sum", "-r"]):
        if shutil.which(cmd[0]) is None:
            continue
        try:
            res = run_command([*cmd, file_path], capture_output=True, check=False)
            if res.returncode == 0:
                fields = res.stdout.split()
                return int(fields[0]), int(fields[1])
        except (
            WGSExtractError,  # Windows ARM64 refuses Git's x64 cksum and sum
            OSError,
            subprocess.SubprocessError,
            ValueError,
            IndexError,
        ) as e:
            logging.debug(f"{cmd[0]} BSD checksum failed: {e}")
    return None


def calculate_bsd_sum(file_path: str) -> tuple[int, int]:
    """
    BSD `sum` checksum and 1 KiB block count, as listed in Ensembl CHECKSUMS.

    The checksum is an inherently sequential rotate-and-add over every byte, so
    the native tool (~GB/s) is preferred; pure Python manages ~10 MB/s.
    """
    with reference_read(file_path):
        native = _native_bsd_sum(file_path)
    if native is not None:
        return native
    checkpoint()  # a cancelled sum fails as a missing one
    size = Path(file_path).stat().st_size
    if size > 512 * 1024 * 1024:
        logging.warning(
            "No native BSD sum tool found; computing the checksum in Python. "
            "This can take a long time for large files."
        )
    return _python_bsd_sum(file_path), -(-size // 1024)


def _expected_bsd_sum(listing: str, filename: str) -> tuple[int, int] | None:
    """Find `<sum> <blocks> <filename>` in an Ensembl CHECKSUMS file."""
    for line in listing.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[-1] == filename:
            checksum, blocks = int(parts[0]), int(parts[1])
            if not 0 <= checksum <= 0xFFFF or blocks < 0:
                raise ValueError("Invalid BSD checksum or block count.")
            return checksum, blocks
    return None


def _read_vep_tarball_checksum(base_url: str, filename: str) -> tuple[int, int]:
    checksum_url = f"{base_url}/CHECKSUMS"
    location = redact_url(checksum_url)
    try:
        limit = 4 << 20
        with http_response(checksum_url, timeout=60, total_timeout=60) as response:
            listing = response.read(limit + 1)
            if len(listing) > limit or response.length:
                raise ValueError("VEP checksum listing too large or truncated.")
        expected = _expected_bsd_sum(listing.decode(), filename)
    except (OSError, HTTPException, ValueError) as e:
        raise WGSExtractError(
            f"VEP checksum verification could not be completed at {location}. "
            "Retry the download or select another Ensembl mirror."
        ) from e

    if expected is None:
        raise WGSExtractError(
            f"VEP checksum missing: {filename} is not listed in {location}. "
            "Check the release and assembly or select another Ensembl mirror."
        )
    return expected


def _verify_vep_tarball(target_path: str, expected: tuple[int, int]) -> None:
    logging.info(LOG_MESSAGES["vep_verifying_checksums"])
    actual = calculate_bsd_sum(target_path)
    if actual != expected:
        raise WGSExtractError(
            LOG_MESSAGES["vep_checksum_failed"].format(
                expected_sum=expected[0],
                expected_blocks=expected[1],
                actual_sum=actual[0],
                actual_blocks=actual[1],
            )
        )
    logging.info(
        LOG_MESSAGES["vep_checksum_ok"].format(sum=actual[0], blocks=actual[1])
    )


def run_vep_download(params: DataGetParams) -> None:
    engine = params.resolved_engine()
    require_assembly(engine, params.assembly)
    if engine.name == "vep-rs":
        build_vep_rs_cache(params, VEP_MIRRORS[params.mirror])
        return
    verify_dependencies(["tar"])

    species, vep_version = params.species, params.vep_version
    base_url = (
        f"{VEP_MIRRORS[params.mirror]}/release-{vep_version}/variation/"
        "indexed_vep_cache"
    )
    cache_root = params.cache_root()
    cache_root.mkdir(parents=True, exist_ok=True)

    filename = f"{species}_vep_{vep_version}_{params.assembly}.tar.gz"
    target_path = str(cache_root / filename)
    from wgsextract_cli.core.ref_library.download_manifest import manifest_path

    archive_record = manifest_path(Path(target_path))
    cancel = cancel_event()

    for path in (target_path, target_path + ".partial"):
        _require_in_scope(path)

    require_download(filename)
    require_network(filename)
    expected = _read_vep_tarball_checksum(base_url, filename)
    checkpoint()
    logging.info(LOG_MESSAGES["vep_downloading"].format(host=base_url))
    try:
        if not download_file(
            f"{base_url}/{filename}",
            target_path,
            cancel_event=cancel,
            verify_checksum=lambda path: _verify_vep_tarball(str(path), expected),
        ):
            checkpoint()
            raise WGSExtractError(f"VEP cache download failed: {base_url}/{filename}")
        checkpoint()
        logging.info(LOG_MESSAGES["vep_extracting"].format(filename=filename))
        _extract_cache(target_path, cache_root)
    except BaseException:
        # A cancelled tool fails as any other; the token tells them apart. An
        # unfinished download's .partial stays, so the next run resumes it.
        if cancel is not None and cancel.is_set():
            Path(target_path).unlink(missing_ok=True)
            archive_record.unlink(missing_ok=True)
        raise
    logging.info(LOG_MESSAGES["vep_extraction_complete"])
    logging.info(LOG_MESSAGES["vep_ready"].format(path=f"{cache_root}/{species}"))
    Path(target_path).unlink()
    archive_record.unlink(missing_ok=True)
    version_dir = params.version_dir()
    current_result().add_output(version_dir, "vep_cache", kind="directory")
    current_result().set_manifest_stem(version_dir)


def run_vep_delete(params: DataRemoveParams) -> None:
    from wgsextract_cli.core.ref_library import removal as library_removal

    cache_root = params.engine_cache_root()
    paths = library_removal.vep_release_paths(
        cache_root, params.species, params.vep_version, params.assembly
    )
    # vep-rs's resumable downloads of the release.
    paths.append(
        cache_root
        / f".download-{params.species}-{params.vep_version}_{params.assembly}"
    )
    for path in paths:
        _require_in_scope(path)
    release = f"{params.species} {params.vep_version}_{params.assembly}"
    if library_removal.remove(paths, [cache_root / params.species]):
        human_output(f"Deleted the {release} VEP cache from {cache_root}.")
    else:
        human_output(f"No {release} VEP cache in {cache_root}; nothing to delete.")


def _require_in_scope(path: PathInput) -> None:
    """Refuse a cache path a server job may not use: a link inside the cache
    to a folder elsewhere. On the command line every path may be used."""
    if not read_scope.may_follow(path):
        raise WGSExtractError(
            f"{path} leads outside the folders this server may use; not writing there."
        )


def _extract_cache(tarball: str, cache_root: Path) -> None:
    """Unpack ``tarball`` (``<species>/<release>_<assembly>/...``) into
    ``cache_root``. It is unpacked beside, then each release folder replaces
    the old one, which is kept aside until all are in place and put back if
    any fails, so a failed or cancelled run leaves the cache as it was."""
    staging = Path(tempfile.mkdtemp(prefix=".vep-unpack-", dir=cache_root))
    backup = Path(tempfile.mkdtemp(prefix=".vep-old-", dir=cache_root))
    saved: list[tuple[Path, Path]] = []
    placed: list[Path] = []
    restored = True

    def place(item: Path, dest: Path) -> None:
        _require_in_scope(dest)
        if dest.exists() or dest.is_symlink():
            aside = backup / str(len(saved))
            os.replace(dest, aside)
            saved.append((dest, aside))
        os.replace(item, dest)
        placed.append(dest)

    try:
        try:
            run_command(["tar", "-xzf", tarball, "-C", str(staging)])
        except (OSError, subprocess.SubprocessError) as e:
            raise WGSExtractError(f"Failed to extract {tarball}: {e}") from e
        checkpoint()
        for top in sorted(staging.iterdir()):
            dest_top = cache_root / top.name
            if not top.is_dir() or top.is_symlink():
                place(top, dest_top)
                continue
            _require_in_scope(dest_top)
            dest_top.mkdir(exist_ok=True)
            for item in sorted(top.iterdir()):
                place(item, dest_top / item.name)
    except BaseException:
        restored = _restore(placed, saved)
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        if restored:
            shutil.rmtree(backup, ignore_errors=True)
        else:
            logging.error(f"The previous VEP cache folders are kept in {backup}.")


def _restore(placed: list[Path], saved: list[tuple[Path, Path]]) -> bool:
    """Remove what was put in place and move the old folders back; whether
    every one went back."""
    try:
        for dest in reversed(placed):
            if dest.is_dir() and not dest.is_symlink():
                shutil.rmtree(dest)
            else:
                dest.unlink()
        for dest, aside in reversed(saved):
            os.replace(aside, dest)
    except OSError as e:
        logging.error(f"Could not restore the previous VEP cache: {e}")
        return False
    return True


def _chr_prefixed_standard_chrom(chrom: str) -> str | None:
    if chrom in MITOCHONDRIAL_ALIASES:
        return chromosome_name(chrom, prefixed=True)
    bare = strip_chr_prefix(chrom)
    if bare.isdigit() or bare in {"X", "Y"}:
        return f"chr{bare}"
    return None


def _prefix_contig_header_line(line: str) -> str:
    prefix = "##contig=<ID="
    rest = line[len(prefix) :]
    for sep in (",", ">"):
        sep_idx = rest.find(sep)
        if sep_idx != -1:
            chrom = rest[:sep_idx]
            suffix = rest[sep_idx:]
            break
    else:
        return line

    prefixed = _chr_prefixed_standard_chrom(chrom)
    if prefixed:
        return f"{prefix}{prefixed}{suffix}"
    return line


def run_vep_verify(params: DataCheckParams) -> None:
    if params.resolved_engine().name == "vep-rs":
        verify_vep_rs_cache(params)
        return
    vep_version, species, assembly = (
        params.vep_version,
        params.species,
        params.assembly,
    )
    version_dir = str(params.version_dir())

    logging.info(
        LOG_MESSAGES["vep_verifying"].format(
            species=species, version=vep_version, assembly=assembly
        )
    )
    logging.info(LOG_MESSAGES["vep_location"].format(path=version_dir))

    if not Path(version_dir).exists():
        destination = ""
        if params.vep_cache is not None:
            destination = f" --vep-cache {shlex.quote(str(params.vep_cache))}"
        elif params.ref is not None:
            destination = f" --ref {shlex.quote(str(params.ref))}"
        raise CodedError(
            "vep_cache_missing",
            LOG_MESSAGES["vep_cache_missing"].format(path=version_dir)
            + "\nTo fix this, run: wgsextract data get vep --engine ensembl "
            f"--vep-version {vep_version} --species {species} --assembly {assembly}"
            f"{destination}",
        )

    # Check for basic files
    info_file = str(Path(version_dir, "info.txt"))
    if Path(info_file).exists():
        logging.info(LOG_MESSAGES["vep_info_found"])
    else:
        warn("vep_info_missing", LOG_MESSAGES["vep_info_missing"], path=info_file)

    # Check for chromosomal directories
    missing_chrs = []
    for c in list(range(1, 23)) + ["X", "Y", "MT"]:
        chr_dir = str(Path(version_dir, str(c)))
        if not Path(chr_dir).exists():
            missing_chrs.append(str(c))

    current_result().add_metrics(missing_chromosomes=len(missing_chrs))
    if missing_chrs:
        warn(
            "chromosomes_missing",
            LOG_MESSAGES["vep_chrs_missing"].format(chrs=", ".join(missing_chrs)),
            chromosomes=",".join(missing_chrs),
        )
    else:
        logging.info(LOG_MESSAGES["vep_chrs_ok"])

    # A cache without its info.txt or any chromosome isn't usable.
    if not Path(info_file).exists() or len(missing_chrs) == 25:
        raise WGSExtractError(
            f"{version_dir} is incomplete; download it again with "
            f"'wgsextract data get vep --vep-version {vep_version} --assembly "
            f"{assembly}'."
        )
    logging.info(LOG_MESSAGES["vep_verification_complete"])


def preprocess_vcf_chr_prefix(
    input_path: str, output_path: str, threads: str = "1"
) -> None:
    """
    Adds 'chr' prefix to numeric chromosomes if missing.
    Writes BGZF for a .gz destination; retains plain output for path-only readers.
    """
    import gzip

    logging.info(
        LOG_MESSAGES["vep_preprocessing_chr"].format(
            input=input_path, output=output_path
        )
    )

    open_func = gzip.open if input_path.endswith(".gz") else open
    with ExitStack() as stack:
        f_in = stack.enter_context(open_func(input_path, "rt", encoding="utf-8"))
        f_out = stack.enter_context(open(output_path, "wb"))
        proc = None
        writer: IO[bytes] = f_out
        if output_path.endswith(".gz"):
            error = stack.enter_context(tempfile.TemporaryFile())
            proc = popen(
                ["bgzip", "-c", "-@", threads],
                stdin=subprocess.PIPE,
                stdout=f_out,
                stderr=error,
            )
            assert proc.stdin is not None
            writer = proc.stdin
        try:
            for line in f_in:
                checkpoint()
                if line.startswith("##contig=<ID="):
                    line = _prefix_contig_header_line(line)
                elif not line.startswith("#"):
                    parts = line.split("\t", 1)
                    new_chrom = _chr_prefixed_standard_chrom(parts[0])
                    if len(parts) > 1 and new_chrom:
                        line = f"{new_chrom}\t{parts[1]}"
                writer.write(line.encode("utf-8"))
            if proc is not None:
                writer.close()
                if proc.wait() != 0:
                    error.seek(0)
                    detail = error.read(4096).decode(errors="replace")
                    raise WGSExtractError(
                        f"bgzip failed writing {output_path}: {detail}"
                    )
        except BaseException as exc:
            if proc is not None:
                terminate_trees([proc])
                proc.wait()
                # A closed pipe is EPIPE on POSIX; Windows reports EINVAL.
                closed_pipe = isinstance(exc, OSError) and exc.errno in (
                    errno.EPIPE,
                    errno.EINVAL,
                )
                if closed_pipe and proc.poll() != 0:
                    error.seek(0)
                    detail = error.read(4096).decode(errors="replace")
                    raise WGSExtractError(
                        f"bgzip failed writing {output_path}: {detail}"
                    ) from exc
            raise
        finally:
            if proc is not None and proc.stdin is not None:
                with suppress(OSError):
                    proc.stdin.close()
