"""``data get|check vep`` for vep-rs: its JSON transcript cache, built from
Ensembl's files by vep-rs's own ``vep-cache-builder``."""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import tempfile
import threading
import time
from contextlib import ExitStack
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError

from wgsextract_cli.api._runtime import cancel_event, checkpoint
from wgsextract_cli.api._specs.data import (
    DataCheckParams,
    DataGetParams,
)
from wgsextract_cli.core.atomic_output import atomic_write
from wgsextract_cli.core.cancellable_http import http_response
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.download_progress import (
    redact_url,
    redact_urls,
    retryable_http_status,
)
from wgsextract_cli.core.errors import CodedError
from wgsextract_cli.core.execution_context import ContextThreadPoolExecutor
from wgsextract_cli.core.online_only import reference_read, reference_sha256
from wgsextract_cli.core.ref_library import download_file
from wgsextract_cli.core.ref_library.download_manifest import file_digest
from wgsextract_cli.core.ref_library.download_resume import partial_paths
from wgsextract_cli.core.resource_estimates import (
    GIB,
    estimate_vep_download,
    preflight_resources,
)
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.core.vep_rs_sources import (
    _CHM13_GENESET as _CHM13_GENESET,
)
from wgsextract_cli.core.vep_rs_sources import (
    _CHM13_ROOT as _CHM13_ROOT,
)
from wgsextract_cli.core.vep_rs_sources import (
    _CHM13_STEM as _CHM13_STEM,
)
from wgsextract_cli.core.vep_rs_sources import (
    _CHROMOSOMES as _CHROMOSOMES,
)
from wgsextract_cli.core.vep_rs_sources import (
    _CORE_TABLES as _CORE_TABLES,
)
from wgsextract_cli.core.vep_rs_sources import (
    _GENOME_WIDE_VCFS as _GENOME_WIDE_VCFS,
)
from wgsextract_cli.core.vep_rs_sources import (
    _VARIATION_TABLES as _VARIATION_TABLES,
)
from wgsextract_cli.core.vep_rs_sources import (
    _chromosomes as _chromosomes,
)
from wgsextract_cli.core.vep_rs_sources import (
    _Source as _Source,
)
from wgsextract_cli.core.vep_rs_sources import (
    _staged_candidates as _staged_candidates,
)
from wgsextract_cli.core.vep_rs_sources import (
    _staged_marker as _staged_marker,
)
from wgsextract_cli.core.vep_rs_sources import (
    checksum_entries as checksum_entries,
)
from wgsextract_cli.core.vep_rs_sources import (
    staged_verification_paths_for,
    staging_dir_for,
    vep_rs_sources,
)


def _sources(
    mirror_root: str, params: DataGetParams, work: Path
) -> tuple[dict[str, Path], list[_Source]]:
    return vep_rs_sources(
        mirror_root,
        species=params.species,
        vep_version=params.vep_version,
        assembly=params.assembly,
        variations=params.variations,
        work=work,
    )


# Files fetched at once: Ensembl's FTP serves each connection at about
# 0.5 MB/s, and download_file splits only files over 1 GiB into ranges.
_PARALLEL_DOWNLOADS = 6


def _fetch(sources: list[_Source]) -> None:
    """Download each file not already complete, several at a time, resuming a
    partial one, and check each against its folder's Ensembl CHECKSUMS."""
    from wgsextract_cli.commands.data_resources.vep import _require_in_scope

    checksums: dict[str, dict[str, _Sum]] = {}
    cancel = cancel_event()
    todo: list[tuple[str, Path, _Sum]] = []
    for source in sources:
        checkpoint()
        candidates = _staged_candidates(source)
        for candidate in candidates:
            for path in (
                candidate,
                _staged_marker(candidate),
                *partial_paths(candidate),
            ):
                _require_in_scope(path)
        if any(_reuse_staged(dest) for dest in candidates):
            continue
        folder, filename = source.url.rsplit("/", 1)
        listing = _expected_sums(f"{folder}/{source.listing}", checksums)
        url, dest = source.url, source.dest
        if filename not in listing and source.table and filename[:-3] in listing:
            url, dest = url[:-3], dest.with_suffix("")
            filename = filename[:-3]
        expected = listing.get(filename)
        if expected is None:
            if source.optional:
                warn(
                    "vep_source_missing",
                    f"{url} isn't published; the cache is built without it.",
                    url=url,
                )
                continue
            raise WGSExtractError(
                f"{filename} is not listed in {folder}/{source.listing}; Ensembl "
                f"doesn't publish it for this release and assembly."
            )
        dest.parent.mkdir(parents=True, exist_ok=True)
        todo.append((url, dest, expected))

    failed = threading.Event()
    lock = threading.Lock()
    first_error: list[BaseException] = []

    class _Stop:
        """Stops the other downloads when the run is cancelled or one fails."""

        def is_set(self) -> bool:
            return failed.is_set() or bool(cancel and cancel.is_set())

    def fetch(url: str, dest: Path, expected: _Sum) -> None:
        if failed.is_set():
            return
        logging.info(f"Downloading {url}")
        try:
            if not download_file(
                url,
                str(dest),
                None,
                _Stop(),
                verify_checksum=lambda path: _check_download(path, expected, dest.name),
            ):
                raise WGSExtractError(f"Download failed: {url}")
            atomic_write(
                _staged_marker(dest), (file_digest(dest, _Stop())[0] + "\n").encode()
            )
        except BaseException as e:
            # A download stopped because another failed fails too; only the
            # first failure is the one to report.
            with lock:
                if not failed.is_set():
                    first_error.append(e)
                    failed.set()
            raise

    with ContextThreadPoolExecutor(max_workers=_PARALLEL_DOWNLOADS) as pool:
        futures = [pool.submit(fetch, *item) for item in todo]
    checkpoint()
    if first_error:
        raise first_error[0]
    for future in futures:
        future.result()


def _reuse_staged(dest: Path) -> bool:
    marker = _staged_marker(dest)
    if not (dest.is_file() and marker.is_file()):
        return False
    with reference_read(marker):
        expected = marker.read_text(encoding="ascii").strip()
    actual, _ = file_digest(dest, cancel_event())
    if not expected:
        # Older releases wrote an empty marker after checking the publisher sum.
        warn(
            "download_trust_on_first_use",
            f"{dest.name}: legacy VEP staging marker has no digest; recording "
            f"SHA-256 {actual} on trust-on-first-use for offline resume.",
            sha256=actual,
            manifest=str(marker),
        )
        atomic_write(marker, (actual + "\n").encode())
    elif not re.fullmatch(r"[a-f0-9]{64}", expected) or expected != actual:
        raise WGSExtractError(
            f"{dest.name} differs from its recorded VEP staging checksum. "
            f"Remove {dest} and {marker} and rerun the download."
        )
    return True


# A file's checksum as its folder lists it: a BSD sum and 1 KiB block count
# (Ensembl's CHECKSUMS), or an MD5 digest (md5sum.txt).
_Sum = tuple[int, int] | str


def _check_download(path: Path, expected: _Sum, filename: str) -> None:
    from wgsextract_cli.commands.data_resources.vep import calculate_bsd_sum

    actual: _Sum
    if isinstance(expected, str):
        digest = hashlib.md5(usedforsecurity=False)
        with reference_read(path), path.open("rb") as f:
            while chunk := f.read(16 << 20):
                checkpoint()
                digest.update(chunk)
        actual = digest.hexdigest()
    else:
        actual = calculate_bsd_sum(str(path))
    if actual != expected:
        raise WGSExtractError(
            f"{filename} failed its checksum (expected {expected}, got "
            f"{actual}); run the download again."
        )


# The first retry's wait; each later retry waits twice as long.
CHECKSUM_RETRY_DELAY_SECONDS = 1.0


def _read_checksum_listing(url: str) -> str:
    from wgsextract_cli.core.network_policy import require_network

    require_network("Ensembl VEP checksum lookup", large=False)
    attempts = 3
    for attempt in range(1, attempts + 1):
        checkpoint()
        try:
            with http_response(url, timeout=60) as response:
                data: bytes = response.read()
            return data.decode()
        except (URLError, ConnectionError, TimeoutError, IncompleteRead) as error:
            if isinstance(error, HTTPError):
                error.close()
                if not retryable_http_status(error.code):
                    raise
            if attempt == attempts:
                raise
            time.sleep(CHECKSUM_RETRY_DELAY_SECONDS * 2 ** (attempt - 1))
    raise AssertionError("Checksum listing retry loop did not run")


def _expected_sums(
    listing_url: str, cache: dict[str, dict[str, _Sum]]
) -> dict[str, _Sum]:
    """A folder's checksum listing by file name: Ensembl's CHECKSUMS (BSD sum
    and blocks) or an md5sum.txt. An unreadable listing fails: it can't tell
    a missing file from a lost one."""
    if listing_url not in cache:
        location = redact_url(listing_url)
        md5 = listing_url.endswith("md5sum.txt")
        sums: dict[str, _Sum] = {}
        try:
            for line in _read_checksum_listing(listing_url).splitlines():
                parts = line.split()
                if md5 and len(parts) == 2 and len(parts[0]) == 32:
                    sums[parts[1].lstrip("*")] = parts[0].lower()
                elif not md5 and len(parts) >= 3:
                    sums[parts[-1]] = (int(parts[0]), int(parts[1]))
        except (OSError, ValueError, IncompleteRead) as error:
            detail = (
                f"HTTP {error.code}"
                if isinstance(error, HTTPError)
                else redact_urls(str(error), sources=(listing_url,))
            )
            raise WGSExtractError(
                f"Could not read {location} ({detail}); try again, or use "
                "the other --mirror."
            ) from None
        if not sums:
            raise WGSExtractError(f"{location} lists no files.")
        cache[listing_url] = sums
    return cache[listing_url]


def _gunzip(src: Path, dest: Path) -> None:
    with reference_read(src), gzip.open(src, "rb") as f_in, open(dest, "wb") as f_out:
        while chunk := f_in.read(16 << 20):
            checkpoint()
            f_out.write(chunk)


def staging_dir(params: DataGetParams) -> Path:
    return staging_dir_for(params.species, params.version_dir())


def staged_verification_paths(params: DataGetParams, mirror: str) -> list[Path]:
    """The installer's completed files and possible resume files."""
    return staged_verification_paths_for(
        species=params.species,
        vep_version=params.vep_version,
        assembly=params.assembly,
        variations=params.variations,
        version_dir=params.version_dir(),
        mirror=mirror,
    )


def _split_gff3(source: Path, work: Path) -> list[Path]:
    """Keep whole chromosomes together, in the builder's contig order.

    A transcript can span several output regions. X and Y also share
    pseudoautosomal identifiers, so keep them and the other contigs together.
    """
    autosomes = (range(1, 5), range(5, 10), range(10, 16), range(16, 21))
    groups = {
        str(chrom).encode(): group
        for group, chromosomes in enumerate(autosomes)
        for chrom in chromosomes
    }
    paths = [work / f"genes-{i}.gff3.gz" for i in range(len(autosomes) + 1)]
    used: set[int] = set()
    with reference_read(source), gzip.open(source, "rb") as src, ExitStack() as stack:
        streams = [
            stack.enter_context(gzip.open(path, "wb", compresslevel=1))
            for path in paths
        ]
        for i, line in enumerate(src):
            if i % 8192 == 0:
                checkpoint()
            if line.startswith(b"#") or not line.strip():
                continue
            chrom = line.partition(b"\t")[0].removeprefix(b"chr")
            group = groups.get(chrom, len(autosomes))
            streams[group].write(line)
            used.add(group)
    if not used:
        raise WGSExtractError(f"No features in {source}.")
    return [paths[i] for i in sorted(used)]


def _build_in_batches(
    common: list[str],
    gff3: Path,
    genes: list[str],
    variations: list[str],
    cache: Path,
) -> None:
    """Release the GFF3, core tables and proteins before loading ClinVar.

    vep-cache-builder 0.5 keeps the parsed inputs until exit. Each invocation
    writes its own shards and reindexes the entire output in CHECKSUMS.sha256,
    but info.json describes only that invocation.
    """
    info_path = cache / "info.json"
    contigs: list[str] = []
    for part in _split_gff3(gff3, cache.parent):
        checkpoint()
        run_command([*common, "--gff3", str(part), *genes])
        info = json.loads(info_path.read_text(encoding="utf-8"))
        contigs.extend(info["contig_order"])
        part.unlink()

    # The builder requires local gene and protein inputs even when only
    # writing variations. Empty files leave the transcript shards untouched.
    empty = cache.parent / "empty"
    empty.touch()
    run_command([*common, "--gff3", str(empty), "--fasta", str(empty), *variations])
    combined = json.loads(info_path.read_text(encoding="utf-8"))
    combined["contig_order"] = contigs
    combined["source_versions"] = info["source_versions"]
    data = json.dumps(combined, ensure_ascii=False, indent=2).encode()
    info_path.write_bytes(data)
    manifest = cache / "CHECKSUMS.sha256"
    entries = checksum_entries(manifest)
    digest = hashlib.sha256(data).hexdigest()
    manifest.write_bytes(
        "".join(
            f"{digest if name == 'info.json' else expected}  {name}\n"
            for expected, name in entries
        ).encode()
    )


def build_vep_rs_cache(params: DataGetParams, mirror_root: str) -> None:
    """Build the vep-rs cache of ``params``'s species, release and assembly.

    Ensembl's GFF3, protein and genome FASTA, table dumps and, with
    ``variations``, variation VCFs are downloaded (resumably, checksummed)
    into a work folder kept until the build succeeds; vep-cache-builder then
    builds the cache beside the old one, which it replaces once complete."""
    from wgsextract_cli.commands.data_resources.vep import _require_in_scope

    verify_dependencies(["vep-cache-builder", "samtools"])
    version_dir = params.version_dir()
    engine_root = version_dir.parent.parent
    work = staging_dir(params)
    for path in (engine_root, work, version_dir):
        _require_in_scope(path)
    work.mkdir(parents=True, exist_ok=True)

    inputs, sources = _sources(mirror_root, params, work)
    estimate = estimate_vep_download(
        str(engine_root), params.variations and "vcfs" in inputs, params.assembly
    )
    preflight_resources(lambda: estimate)
    disk = estimate.resources[0]
    if disk.status == "LOW" and not (version_dir.exists() or any(work.iterdir())):
        smaller = " or use --no-variations" if "vcfs" in inputs else ""
        raise WGSExtractError(
            f"Building the vep-rs cache needs about "
            f"{(disk.estimated_bytes or 0) / GIB:.0f} GiB free in {engine_root} "
            f"(downloads, genome and cache), but only "
            f"{(disk.available_bytes or 0) / GIB:.0f} GiB is free. Free some "
            f"space, choose another --vep-cache{smaller}."
        )
    _fetch(sources)
    genome = work / "genome.fa"
    for path in (genome, Path(f"{genome}.fai")):
        _require_in_scope(path)
    if not Path(f"{genome}.fai").exists():
        _gunzip(inputs["genome"], genome)
        run_command(["samtools", "faidx", str(genome)])

    built = Path(tempfile.mkdtemp(prefix=".vep-rs-build-", dir=engine_root))
    try:
        cache = built / "cache"
        common = [
            get_tool_path("vep-cache-builder") or "vep-cache-builder",
            "--species", params.species,
            "--release", params.vep_version,
            "--assembly", params.assembly,
            "--output-dir", str(cache),
        ]  # fmt: skip
        genes = [
            "--fasta", str(inputs["pep"]),
            "--genome-fasta", str(genome),
        ]  # fmt: skip
        if "core" in inputs:
            genes += ["--core-dumps", str(inputs["core"])]
        if "gtf" in inputs:
            genes += ["--gtf", str(inputs["gtf"])]
        variations = []
        if "vcfs" in inputs:
            variations = [
                "--include-variations",
                "--variation-vcf-dir", str(inputs["vcfs"]),
                "--variation-dumps", str(inputs["variation"]),
            ]  # fmt: skip
        logging.info("Building the vep-rs cache (vep-cache-builder)")
        if (
            variations
            and params.species == "homo_sapiens"
            and params.assembly == "GRCh38"
            and estimate.resources[1].status == "LOW"
        ):
            logging.info(
                "Building transcripts in chromosome groups before known variants"
            )
            _build_in_batches(common, inputs["gff3"], genes, variations, cache)
        else:
            run_command([*common, "--gff3", str(inputs["gff3"]), *genes, *variations])
        checkpoint()
        _replace_dir(cache, version_dir)
    finally:
        shutil.rmtree(built, ignore_errors=True)
    shutil.rmtree(work, ignore_errors=True)
    logging.info(f"vep-rs cache ready in {version_dir}")
    current_result().add_output(version_dir, "vep_cache", kind="directory")
    current_result().set_manifest_stem(version_dir)


def _replace_dir(new: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    old = None
    if dest.exists():
        old = Path(tempfile.mkdtemp(prefix=".vep-rs-old-", dir=dest.parent)) / "old"
        os.replace(dest, old)
    try:
        os.replace(new, dest)
    except OSError:
        if old is not None:
            os.replace(old, dest)
        raise
    if old is not None:
        shutil.rmtree(old.parent, ignore_errors=True)


def verify_vep_rs_cache(params: DataCheckParams) -> None:
    """Check a vep-rs cache: its info.json names the species and assembly,
    each main chromosome has transcripts, and every file the builder listed
    in CHECKSUMS.sha256 is present and unchanged."""
    version_dir = params.version_dir()
    logging.info(f"Verifying the vep-rs cache in {version_dir}")
    if not version_dir.is_dir():
        destination = ""
        if params.vep_cache is not None:
            destination = f" --vep-cache {shlex.quote(str(params.vep_cache))}"
        elif params.ref is not None:
            destination = f" --ref {shlex.quote(str(params.ref))}"
        raise CodedError(
            "vep_cache_missing",
            f"No vep-rs cache in {version_dir}.\nTo fix this, run: wgsextract data get "
            f"vep --engine vep-rs --vep-version {params.vep_version} "
            f"--assembly {params.assembly}{destination}",
        )
    try:
        info_path = version_dir / "info.json"
        with reference_read(info_path):
            info = json.loads(info_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise WGSExtractError(f"{version_dir}/info.json is unreadable: {e}") from e
    if info.get("assembly") != params.assembly or info.get("species") != params.species:
        raise WGSExtractError(
            f"{version_dir} holds {info.get('species')} {info.get('assembly')}, "
            f"not {params.species} {params.assembly}."
        )

    transcripts = version_dir / "transcripts"
    expected = _chromosomes(params.assembly)
    missing = [c for c in expected if not (transcripts / c).is_dir()]
    current_result().add_metrics(missing_chromosomes=len(missing))
    if missing:
        warn(
            "chromosomes_missing",
            f"No transcripts for chromosome(s) {', '.join(missing)}.",
            chromosomes=",".join(missing),
        )
    if len(missing) == len(expected):
        raise WGSExtractError(f"{version_dir} has no transcripts; build it again.")

    bad = _checksum_failures(version_dir)
    current_result().add_metrics(damaged_files=len(bad))
    if bad:
        raise WGSExtractError(
            f"{len(bad)} file(s) of {version_dir} are missing or changed (first: "
            f"{bad[0]}); build the cache again with 'wgsextract data get vep "
            "--engine vep-rs'."
        )
    logging.info("vep-rs cache verification complete.")


def _checksum_failures(version_dir: Path) -> list[str]:
    """Files of the builder's manifest that are missing or changed. A
    manifest naming nothing, or a file outside the cache, fails."""
    from wgsextract_cli.core import read_scope

    manifest = version_dir / "CHECKSUMS.sha256"
    if not manifest.is_file():
        warn(
            "vep_checksums_missing",
            f"{manifest} is missing, so the cache's files weren't checked.",
            path=str(manifest),
        )
        return []
    bad = []
    for expected, name in checksum_entries(manifest):
        checkpoint()
        path = version_dir / name
        if not read_scope.may_follow(path):
            raise WGSExtractError(
                f"{path} leads outside the folders this server may use."
            )
        try:
            if reference_sha256(path) == expected:
                continue
        except OSError:
            pass
        bad.append(name)
    return bad
