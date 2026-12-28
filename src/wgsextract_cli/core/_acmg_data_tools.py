"""Cancellable tool execution and staging for ACMG data preparation."""

import gzip
import hashlib
import logging
import re
import shutil
import subprocess
import tempfile
import time
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

from wgsextract_cli.core.acmg_regions import flags_at_sites, region_name
from wgsextract_cli.core.bgzf import _BGZF_EOF_MARKER
from wgsextract_cli.core.cancellable_http import http_response
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.download_progress import (
    CancelEvent,
    DownloadCancelled,
    format_bytes,
    redact_url,
    redact_urls,
)
from wgsextract_cli.core.network_policy import require_network
from wgsextract_cli.core.process_registry import close_pipes
from wgsextract_cli.core.ref_library.segmented import user_agent
from wgsextract_cli.core.utils import WGSExtractError, popen, wait_with_cancel

from ._acmg_data_plan import GNOMAD_KEEP, PHYLOP_FILE


def tidy_staging(staging: Path, *, keep_downloads: bool) -> None:
    """Remove staging except for the resumable phyloP downloads after failure."""
    if not keep_downloads:
        shutil.rmtree(staging, ignore_errors=True)
        return
    for path in staging.iterdir() if staging.is_dir() else ():
        if PHYLOP_FILE.format(chrom="") in path.name:
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)


def run_tool(command: list[str], cancel: CancelEvent | None) -> str:
    """Run a tool, cancellably: its output, or its failure."""
    with tempfile.TemporaryFile() as log:
        process = popen(command, stdout=log, stderr=subprocess.STDOUT)
        ok = wait_with_cancel(process, cancel)
        log.seek(0)
        output = log.read().decode(errors="replace")
    if not ok:
        raise WGSExtractError(
            "Cancelled."
            if cancel and cancel.is_set()
            else f"{Path(command[0]).name} {command[1]} failed "
            f"(exit {process.returncode}): {output.strip()[-1500:]}"
        )
    return output


def add_region_flags(
    vcf: Path,
    folder: Path,
    tracks: dict[str, str],
    chromosome: str,
    cancel: CancelEvent | None,
) -> Path:
    """Mark gnomAD loci (the VCF POS, not the span of REF)."""
    regions = {}
    for flag in tracks:
        text = run_tool(
            [
                get_tool_path("tabix") or "tabix",
                str(folder / region_name(flag)),
                chromosome,
            ],
            cancel,
        )
        regions[flag] = [
            (int(start), int(end))
            for _, start, end in (line.split("\t") for line in text.splitlines())
        ]
    annotated = vcf.with_name(f"{vcf.name.removesuffix('.vcf.gz')}.regions.vcf.gz")
    with (
        gzip.open(vcf, "rb") as source,
        gzip.open(annotated, "wb", compresslevel=3) as out,
    ):
        out.writelines(flags_at_sites(source, regions, cancel))
    vcf.unlink()
    return annotated


def stream_reduced(
    url: str,
    size: int | None,
    dest: Path,
    cancel: CancelEvent | None,
    attempts: int = 6,
    *,
    expected_md5: str | None = None,
) -> tuple[str, int]:
    """Stream a gnomAD VCF through bcftools into ``dest``, keeping only
    ``GNOMAD_KEEP``. A dropped connection resumes at the byte it stopped at, so
    bcftools reads the file whole; returns its MD5 and actual byte count."""
    require_network("gnomAD ACMG VCF")
    location = redact_url(url)
    partial = dest.with_name(dest.name + ".partial")
    command = [
        "bcftools", "annotate", "--no-version", "-x", f"^{GNOMAD_KEEP}",
        "-Oz", "-o", str(partial), "-",
    ]  # fmt: skip
    digest = hashlib.md5(usedforsecurity=False)
    done = failures = 0
    complete = False
    tail = b""
    with tempfile.TemporaryFile() as err:
        process = popen(command, stdin=subprocess.PIPE, stderr=err)
        assert process.stdin is not None
        sink = process.stdin
        try:
            while True:
                headers = {"User-Agent": user_agent(url)}
                if done:
                    headers["Range"] = f"bytes={done}-"
                try:
                    with http_response(
                        Request(url, headers=headers), timeout=120, cancel=cancel
                    ) as r:
                        if done and r.status != 206:
                            raise WGSExtractError(
                                f"{location} ignored a byte-range request, so its "
                                "stream can't resume."
                            )
                        if size is None:
                            if done:
                                content_range = (
                                    r.headers.get("Content-Range", "").strip().lower()
                                )
                                match = re.fullmatch(
                                    r"bytes \d+-\d+/(\d+)", content_range
                                )
                                if match:
                                    size = int(match[1])
                            elif length := r.headers.get("Content-Length"):
                                size = int(length)
                        if done and (
                            size is None
                            or r.headers.get("Content-Range", "").strip().lower()
                            != f"bytes {done}-{size - 1}/{size}"
                        ):
                            raise WGSExtractError(
                                f"{location} returned an unexpected Content-Range "
                                f"when resuming at byte {done}."
                            )
                        while chunk := r.read(1 << 20):
                            if cancel and cancel.is_set():
                                raise WGSExtractError("Cancelled.")
                            sink.write(chunk)
                            digest.update(chunk)
                            tail = (tail + chunk)[-len(_BGZF_EOF_MARKER) :]
                            done += len(chunk)
                    if cancel and cancel.is_set():
                        raise WGSExtractError("Cancelled.")
                    if size is not None and done < size:
                        raise ConnectionError(f"the server sent {done} of {size} bytes")
                    if size is None and not (
                        (
                            expected_md5 is not None
                            and digest.hexdigest() == expected_md5
                        )
                        or tail == _BGZF_EOF_MARKER
                    ):
                        raise ConnectionError(
                            "stream ended without a matching published checksum "
                            "or BGZF end-of-file block"
                        )
                    complete = True
                    break
                except DownloadCancelled as e:
                    raise WGSExtractError("Cancelled.") from e
                except BrokenPipeError:
                    break  # bcftools stopped: its exit status and stderr say why
                except HTTPError as e:
                    if e.code != 429 and e.code < 500:
                        raise WGSExtractError(
                            f"Streaming {location} failed: HTTP {e.code}"
                        ) from e
                    failures = _retry(url, done, size, e, failures, attempts)
                except (OSError, HTTPException) as e:
                    failures = _retry(url, done, size, e, failures, attempts)
        except BaseException:
            try:
                process.kill()
                process.wait()
            finally:
                close_pipes(process)
            partial.unlink(missing_ok=True)
            raise
        try:
            sink.close()
        except BrokenPipeError:
            pass
        ok = wait_with_cancel(process, cancel)
        err.seek(0)
        detail = err.read().decode(errors="replace").strip()
    if not ok or not complete or not done or (size is not None and done != size):
        partial.unlink(missing_ok=True)
        raise WGSExtractError(
            f"Reducing {Path(url).name} failed after {done} of {size} bytes: "
            f"{detail[-800:] or f'bcftools exited with {process.returncode}'}"
        )
    partial.replace(dest)
    return digest.hexdigest(), done


def _retry(
    url: str,
    done: int,
    size: int | None,
    error: Exception,
    failures: int,
    attempts: int,
) -> int:
    failures += 1
    location = redact_url(url)
    detail = redact_urls(str(error), sources=(url,))
    if failures >= attempts:
        raise WGSExtractError(
            f"Streaming {location} failed at byte {done} of {size}: {detail}"
        ) from error
    logging.warning(
        "Streaming %s stopped at %s (%s); resuming...",
        Path(location).name,
        format_bytes(done),
        detail,
    )
    time.sleep(min(30, 2**failures))
    return failures
