from __future__ import annotations

import hashlib
import logging
import subprocess
import tempfile
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.bgzf import ensure_bgzf, is_bgzf
from wgsextract_cli.core.bigwig_resources import (
    download_gerp,
    download_phylop,
    open_bigwig,
)
from wgsextract_cli.core.cancellable_http import http_response as urlopen
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.download_progress import (
    CancelEvent,
    DownloadCancelled,
    ProgressCallback,
    format_bytes,
)
from wgsextract_cli.core.execution_context import current
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.gnomad_af import build_gnomad_af
from wgsextract_cli.core.network_policy import require_network
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.pharmgkb import download_pharmgkb
from wgsextract_cli.core.ref_library.download_manifest import (
    manifest_path,
    recorded_sha256,
    stage_installed_manifest,
    verify_if_recorded,
    verify_indexed_download,
    warn_unpinned,
)
from wgsextract_cli.core.ref_library.layout import download_path, downloads_dir
from wgsextract_cli.core.utils import (
    WGSExtractError,
    popen,
    run_command,
    wait_with_cancel,
)
from wgsextract_cli.policy import require_allowed_use

from .ref_library import (
    download_file,
)

__all__ = [
    "CancelEvent",
    "ProgressCallback",
    "build_gnomad_af",
    "download_gerp",
    "download_pharmgkb",
    "download_phylop",
    "ensure_bgzf",
    "is_bgzf",
    "open_bigwig",
    "wait_with_cancel",
]


def genome_bytes(final_name: str, reflib_dir: str) -> int:
    """Bytes on disk of a library genome, its partial download and indexes."""
    if not reflib_dir:
        return 0
    from wgsextract_cli.core.ref_library.assets import (
        genome_asset_bytes,
        reference_genomes_dir,
    )

    return genome_asset_bytes(Path(reference_genomes_dir(reflib_dir), final_name))


def get_genome_size(final_name: str, reflib_dir: str) -> str:
    """Returns human-readable local size of the genome and its index files."""
    total_bytes = genome_bytes(final_name, reflib_dir)
    return format_bytes(total_bytes) if total_bytes else ""


CLINVAR_URLS = {
    "hg38": "https://ftp.ncbi.nlm.nih.gov/pub/clinvar/vcf_GRCh38/clinvar.vcf.gz",
    "hg19": "https://ftp.ncbi.nlm.nih.gov/pub/clinvar/vcf_GRCh37/clinvar.vcf.gz",
}


REVEL_URLS = {
    "hg38": "https://www.openbioinformatics.org/annovar/download/hg38_revel.txt.gz",
    "hg19": "https://www.openbioinformatics.org/annovar/download/hg19_revel.txt.gz",
}
# ANNOVAR publishes no checksum for these files (unchanged since 2019-12-05):
# SHA-256 of the bytes served on 2026-11-22. Keyed by URL, so a pin only ever
# applies to the URL it was taken from.
REVEL_SHA256 = {
    REVEL_URLS[build]: digest
    for build, digest in (
        ("hg38", "ab46c0ab51311c3475f6cd71357300c33396776388150b814d5c180cef0bd397"),
        ("hg19", "302fe044e9cc4cefec076cff3fdfd4e809c9cf9f9e488d873dca6bdd1d71a3e5"),
    )
}


GNOMAD_URLS = {
    "hg38": "https://storage.googleapis.com/gcp-public-data--gnomad/release/2.1.1/liftover_grch38/vcf/exomes/gnomad.exomes.r2.1.1.sites.liftover_grch38.vcf.bgz",
    "hg19": "https://storage.googleapis.com/gcp-public-data--gnomad/release/2.1.1/vcf/exomes/gnomad.exomes.r2.1.1.sites.vcf.bgz",
}


# SpliceAI precomputed scores. Illumina's own files sit behind a BaseSpace
# login; Ensembl publishes raw scores for GRCh38 openly, in the same VCF format
# (INFO/SpliceAI), BGZF with a .tbi: every SNV in MANE Select transcripts, no
# indels. There is no open GRCh37 set, so hg19 stays a manual download. The
# scores are free for academic and not-for-profit use only (Illumina's terms).
SPLICEAI_URLS: dict[str, str | None] = {
    "hg38": "https://ftp.ensembl.org/pub/data_files/homo_sapiens/GRCh38/"
    "variation_plugins/spliceai_scores.raw.snv.ensembl_mane_v1.4.grch38.vcf.gz",
    "hg19": None,
}
SPLICEAI_TERMS = (
    "SpliceAI scores are free for academic and not-for-profit use; other use "
    "needs a commercial license from Illumina (https://github.com/Illumina/SpliceAI)."
)
SPLICEAI_MANUAL_HINT = (
    "SpliceAI precomputed scores for {build} require an Illumina BaseSpace login "
    "and cannot be downloaded automatically. Download "
    "spliceai_scores.raw.snv.{build}.vcf.gz via https://github.com/Illumina/SpliceAI "
    "(see 'Precomputed scores'), save it as {dest} (or set spliceai_vcf_path in "
    "config.toml), then rerun 'wgsextract data get spliceai' to index it."
)


ALPHAMISSENSE_URLS = {
    "hg38": "https://storage.googleapis.com/dm_alphamissense/AlphaMissense_hg38.tsv.gz",
    "hg19": "https://storage.googleapis.com/dm_alphamissense/AlphaMissense_hg19.tsv.gz",
}


# CADD v1.7 precomputed scores, BGZF with published .tbi and .md5 files:
# build -> (remote directory, gnomAD indel file). The SNV file covers every
# possible SNV (~85 GB); indels are only those seen in gnomAD.
CADD_BASE_URL = "https://krishna.gs.washington.edu/download/CADD/v1.7"
CADD_FILES = {
    "hg38": ("GRCh38", "gnomad.genomes.r4.0.indel.tsv.gz"),
    "hg19": ("GRCh37", "gnomad.genomes-exomes.r4.0.indel.tsv.gz"),
}
CADD_SNV_FILE = "whole_genome_SNVs.tsv.gz"


# tabix arguments for a VCF and for TSVs keyed on CHROM=col1, POS=col2.
_TABIX_VCF = ("-p", "vcf")
_TABIX_POS_TSV = ("-s", "1", "-b", "2", "-e", "2")


@dataclass(frozen=True)
class _AnnotationResource:
    label: str
    urls: Mapping[str, str | None]
    dest_name: str  # formatted with {build}
    tabix_args: tuple[str, ...] | None  # None: not indexed
    manual_hint: str | None = None  # for resources without a download URL
    # Downloads are BGZF with a <url>.tbi next to them: fetch that index rather
    # than recompressing and indexing tens of GB locally.
    published_index: bool = False
    sha256: Mapping[str, str] = field(default_factory=dict)  # url -> pinned digest


_CLINVAR = _AnnotationResource(
    "ClinVar", CLINVAR_URLS, "clinvar_{build}.vcf.gz", _TABIX_VCF
)
_SPLICEAI = _AnnotationResource(
    "SpliceAI",
    SPLICEAI_URLS,
    "spliceai_{build}.vcf.gz",
    _TABIX_VCF,
    SPLICEAI_MANUAL_HINT,
    published_index=True,
)
_ALPHAMISSENSE = _AnnotationResource(
    "AlphaMissense",
    ALPHAMISSENSE_URLS,
    "alphamissense_{build}.tsv.gz",
    _TABIX_POS_TSV,
)
# Annovar REVEL TSV: #Chr, Start, End, Ref, Alt, REVEL (.tsv.gz for the resolver).
_REVEL = _AnnotationResource(
    "REVEL", REVEL_URLS, "revel_{build}.tsv.gz", _TABIX_POS_TSV, sha256=REVEL_SHA256
)


def annotation_download_urls(dataset: str, library: str) -> list[str] | None:
    """Files an annotation installer can transfer, without validating content."""
    from wgsextract_cli.core import read_scope

    resource = {
        "clinvar": _CLINVAR,
        "revel": _REVEL,
        "alphamissense": _ALPHAMISSENSE,
        "spliceai": _SPLICEAI,
    }.get(dataset)
    if resource is None:
        return None
    result = []
    for build, url in resource.urls.items():
        if not url:
            continue
        dest = Path(download_path(library, resource.dest_name.format(build=build)))
        if not read_scope.may_follow(dest):
            return None
        if resource.published_index and dest.exists():
            continue  # Checks the existing pair or rebuilds the index locally.
        result.append(url)
        if resource.published_index:
            result.append(f"{url}.tbi")
    return result


def _has_gzip_magic(path: str) -> bool:
    with reference_read(path), open(path, "rb") as f:
        return f.read(2) == b"\x1f\x8b"


def annotation_source_key(dest: Path) -> Path:
    return dest.with_name(f".{dest.name}.source")


def _download_and_index(
    resource: _AnnotationResource,
    url: str,
    dest: Path,
    progress: ProgressCallback | None,
    cancel: CancelEvent | None,
) -> bool:
    source_key = annotation_source_key(dest)

    def checkpoint() -> None:
        if cancel and cancel.is_set():
            raise DownloadCancelled(f"{dest.name} installation cancelled.")

    with (
        exclusive_lock(dest.with_name(f".{dest.name}.install"), checkpoint=checkpoint),
        tempfile.TemporaryDirectory(dir=dest.parent, prefix=".annotation-") as work,
    ):
        staged = Path(work, dest.name)
        baseline = (
            dest
            if not manifest_path(source_key).exists() and manifest_path(dest).exists()
            else source_key
        )
        if not download_file(
            url, str(staged), progress, cancel,
            expected_sha256=resource.sha256.get(url),
            refresh_mutable=resource is _CLINVAR,
            manifest_for=baseline,
            stage_for=dest,
        ):  # fmt: skip
            return False
        checkpoint()
        if not _has_gzip_magic(str(staged)):
            raise WGSExtractError(f"{dest.name} is not complete gzip data.")
        bgzf = is_bgzf(str(staged))
        if bgzf and not _has_bgzf_eof(str(staged)):
            raise WGSExtractError(f"{dest.name} is missing the BGZF end-of-file block.")
        changed = not bgzf and resource.tabix_args is not None
        new_record = recorded_sha256(staged, url=url)
        source_record = new_record or recorded_sha256(baseline, url=url)
        if resource is _CLINVAR and new_record is None:
            from wgsextract_cli.core.resource_mirrors import mirror_for

            if (entry := mirror_for(url)) and entry.get("upstream_mutable"):
                source_record = None
        raw_record = manifest_path(staged).with_name("source.download.json")
        if new_record:
            manifest_path(staged).replace(raw_record)
        outputs: dict[Path, Path] = {}
        retire = [manifest_path(dest), Path(f"{dest}.csi")]
        if new_record:
            outputs[raw_record] = manifest_path(source_key)
        elif source_record is None:
            retire.append(manifest_path(source_key))
        elif baseline == dest:
            with reference_read(manifest_path(baseline)):
                raw_record.write_bytes(manifest_path(baseline).read_bytes())
            outputs[raw_record] = manifest_path(source_key)
        if resource.tabix_args is not None:
            if ensure_bgzf(str(staged), None, cancel) is None:
                return False
            run_command(
                ["tabix", "-f", *resource.tabix_args, str(staged)], capture_output=True
            )
            outputs[Path(f"{staged}.tbi")] = Path(f"{dest}.tbi")
            retire.append(manifest_path(Path(f"{dest}.tbi")))
        retire.append(manifest_path(Path(f"{dest}.csi")))
        if source_record:
            donor = staged.with_name("source") if new_record else baseline
            if changed:
                stage_installed_manifest(donor, staged, cancel)
            else:
                with reference_read(manifest_path(donor)):
                    manifest_path(staged).write_bytes(manifest_path(donor).read_bytes())
            outputs[manifest_path(staged)] = manifest_path(dest)
        outputs[staged] = dest
        publish_output_set(
            outputs, retire=retire, checkpoint=checkpoint, finalize=checkpoint
        )
        if new_record:
            warn_unpinned(source_key, new_record)
    return True


def _download_resource(
    resource: _AnnotationResource,
    reflib_dir: str,
    cancel_event: CancelEvent | None,
    progress_callback: ProgressCallback | None,
    builds: Collection[str] | None = None,
) -> bool:
    """Download (or pick up a manual copy of) each build (of ``builds``, else
    all), then BGZF + tabix it."""
    urls = {b: u for b, u in resource.urls.items() if builds is None or b in builds}
    target_dir = str(downloads_dir(reflib_dir))
    Path(target_dir).mkdir(parents=True, exist_ok=True)
    if cancel_event is None:
        cancel_event = current().cancel

    def cancelled() -> bool:
        return bool(cancel_event and cancel_event.is_set())

    success = True
    # Builds with no download URL that the user hasn't supplied: not a failure
    # while another build installs (SpliceAI hg38 downloads, hg19 is manual).
    manual_missing = 0
    for build, url in urls.items():
        if cancelled():
            return False
        label = f"{resource.label} {build}"
        dest_path = str(
            download_path(reflib_dir, resource.dest_name.format(build=build))
        )
        manifest = manifest_path(Path(dest_path))
        had_manifest = manifest.is_file()

        if url is None:
            if not Path(dest_path).exists():
                hint = resource.manual_hint or "{dest} must be downloaded manually."
                logging.warning(hint.format(build=build, dest=dest_path))
                manual_missing += 1
                continue
            logging.info(f"Using manually downloaded {label}: {dest_path}")
        elif (
            resource.published_index
            and Path(dest_path).exists()
            and not Path(dest_path + ".tbi").exists()
        ):
            # Keep a local copy in place; verify it below if it was managed.
            logging.info(f"Rebuilding missing index for {label}: {dest_path}")
        elif resource.published_index:
            if not _download_indexed(
                label, url, dest_path, progress_callback, cancel_event
            ):
                success = False
            if cancelled():
                return False
            continue
        else:
            logging.info(f"Downloading {label}...")
            try:
                if not _download_and_index(
                    resource, url, Path(dest_path), progress_callback, cancel_event
                ):
                    success = False
            except DownloadCancelled:
                return False
            except OnlineOnlyError:
                raise
            except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
                logging.error(f"Failed to prepare {label}: {e}")
                success = False
            if cancelled():
                return False
            continue

        if resource.tabix_args is None:
            continue
        try:
            managed = (url is None or resource.published_index) and verify_if_recorded(
                Path(dest_path)
            )
            malformed = not _has_gzip_magic(dest_path)
            if managed and is_bgzf(dest_path):
                malformed = not _has_bgzf_eof(dest_path)
            if malformed:
                # Managed bytes reached here only if the digest matched.
                Path(dest_path).unlink()
                if managed or not had_manifest:
                    manifest.unlink(missing_ok=True)
                raise WGSExtractError(f"{dest_path} is not complete gzip data.")
            if managed and not is_bgzf(dest_path):
                raise WGSExtractError(
                    f"{dest_path} is a verified gzip file, not BGZF. Keep the "
                    "download and its manifest together, and place a copy "
                    "without the manifest at this path to prepare it manually."
                )
            bgzf_path = (
                dest_path if managed else ensure_bgzf(dest_path, None, cancel_event)
            )
            if bgzf_path is None:
                return False
            logging.info(f"Indexing {label}...")
            run_command(
                ["tabix", "-f", *resource.tabix_args, bgzf_path], capture_output=True
            )
            if resource.published_index:
                # The locally generated index is not the upstream download.
                manifest_path(Path(f"{bgzf_path}.tbi")).unlink(missing_ok=True)
        except OnlineOnlyError:
            raise
        except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
            logging.error(f"Failed to prepare {label}: {e}")
            success = False

    return success and manual_missing < len(urls)


# The empty block every complete BGZF file ends with (SAM spec 4.1.2).
_BGZF_EOF = bytes.fromhex("1f8b08040000000000ff0600424302001b0003000000000000000000")


def _download_indexed(
    label: str,
    url: str,
    dest: str,
    progress_callback: ProgressCallback | None,
    cancel_event: CancelEvent | None,
) -> bool:
    """Download a BGZF file and its published .tbi, then check them; a pair
    already in place is checked too, but never replaced or removed."""
    if not get_tool_path("tabix"):
        logging.error(f"Checking {label} needs tabix, which was not found.")
        return False
    downloaded = not (Path(dest).is_file() and Path(dest + ".tbi").is_file())
    manifests = [manifest_path(Path(dest + suffix)) for suffix in ("", ".tbi")]
    if downloaded:
        # The data before its index, so the index is never older than the data.
        for suffix in ("", ".tbi"):
            logging.info(f"Downloading {label}{suffix and ' index'}...")
            if not download_file(
                url + suffix, dest + suffix, progress_callback, cancel_event
            ):
                return False
            if not suffix and not (is_bgzf(dest) and _has_bgzf_eof(dest)):
                logging.error(f"{label} download is not complete BGZF; removing it.")
                Path(dest).unlink()
                manifests[0].unlink(missing_ok=True)
                return False
    try:
        if not downloaded:
            verify_if_recorded(Path(dest))
            verify_if_recorded(Path(dest + ".tbi"))
        _check_indexed(dest)
    except OnlineOnlyError:
        raise
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        if not downloaded:
            logging.error(f"{label} at {dest} failed its check: {e}")
            return False
        logging.error(f"{label} failed its check ({e}); removing it to re-download.")
        for suffix in ("", ".tbi"):
            Path(dest + suffix).unlink(missing_ok=True)
        for path in manifests:
            path.unlink(missing_ok=True)
        return False
    logging.info(f"{label} is installed: {dest}")
    return True


def _has_bgzf_eof(dest: str) -> bool:
    with reference_read(dest), open(dest, "rb") as f:
        if f.seek(0, 2) < len(_BGZF_EOF):
            return False
        f.seek(-len(_BGZF_EOF), 2)
        return f.read() == _BGZF_EOF


def _check_indexed(dest: str) -> None:
    """A complete BGZF file whose index matches it: the file ends with the BGZF
    EOF block, and the last contig reads through the index to its end."""
    if not _has_bgzf_eof(dest):
        raise WGSExtractError("it is truncated (no BGZF end-of-file block)")
    contigs = run_command(["tabix", "-l", dest], capture_output=True).stdout.split()
    if not contigs:
        raise WGSExtractError("its index lists no contigs")
    # The last contig's data is at the end of the file.
    with tempfile.TemporaryFile() as errors:
        query = popen(
            ["tabix", dest, contigs[-1]],
            stdout=subprocess.PIPE,
            stderr=errors,
            text=True,
        )
        assert query.stdout is not None
        try:
            with query.stdout:
                records = sum(1 for _ in query.stdout)
            status = query.wait()
        finally:
            if query.poll() is None:
                query.kill()
            query.wait()
        if status != 0:
            errors.seek(max(0, errors.seek(0, 2) - 2000))
            error = errors.read().decode(errors="replace").strip()
            raise WGSExtractError(f"reading {contigs[-1]} failed: {error}")
    if not records:
        raise WGSExtractError(f"no records on {contigs[-1]}")


def download_clinvar(
    reflib_dir: str,
    cancel_event: CancelEvent | None = None,
    progress_callback: ProgressCallback | None = None,
) -> bool:
    """Downloads and indexes official ClinVar VCFs for hg19 and hg38."""
    return _download_resource(_CLINVAR, reflib_dir, cancel_event, progress_callback)


def download_spliceai(
    reflib_dir: str,
    cancel_event: CancelEvent | None = None,
    progress_callback: ProgressCallback | None = None,
    builds: Collection[str] | None = None,
) -> bool:
    """Downloads SpliceAI scores for hg38 (Ensembl) and indexes a manually
    downloaded hg19 file; only ``builds`` when given."""
    require_allowed_use("spliceai", label="SpliceAI")
    logging.info(SPLICEAI_TERMS)
    return _download_resource(
        _SPLICEAI, reflib_dir, cancel_event, progress_callback, builds
    )


def download_alphamissense(
    reflib_dir: str,
    cancel_event: CancelEvent | None = None,
    progress_callback: ProgressCallback | None = None,
) -> bool:
    """Downloads and indexes AlphaMissense pathogenicity scores."""
    return _download_resource(
        _ALPHAMISSENSE, reflib_dir, cancel_event, progress_callback
    )


def download_revel(
    reflib_dir: str,
    cancel_event: CancelEvent | None = None,
    progress_callback: ProgressCallback | None = None,
) -> bool:
    """Downloads and indexes REVEL pathogenicity scores for hg19 and hg38."""
    require_allowed_use("revel", label="REVEL")
    return _download_resource(_REVEL, reflib_dir, cancel_event, progress_callback)


def _check_published_md5(path: Path, url: str, filename: str) -> None:
    """Verify against the <url>.md5 file published next to the resource."""
    with reference_read(path):
        require_network("CADD checksum lookup", large=False)
        with urlopen(url + ".md5", timeout=60) as response:
            fields = response.read(4096).decode().split()
    logging.info("Verifying MD5 of %s...", filename)
    digest = hashlib.md5(usedforsecurity=False)
    with reference_read(path), path.open("rb") as f:
        while chunk := f.read(8 << 20):
            digest.update(chunk)
    if not fields or digest.hexdigest() != fields[0].lower():
        raise WGSExtractError(f"{filename} does not match the published MD5.")


def download_cadd(
    reflib_dir: str,
    build: str = "hg38",
    cancel_event: CancelEvent | None = None,
    progress_callback: ProgressCallback | None = None,
) -> bool:
    """Downloads CADD v1.7 SNV and gnomAD-indel scores, with their tabix indexes."""
    require_allowed_use("cadd", label="CADD")
    remote_dir, indel_name = CADD_FILES[build]
    target_dir = str(downloads_dir(reflib_dir))
    Path(target_dir).mkdir(parents=True, exist_ok=True)
    files = [
        (indel_name, f"cadd_indel_{build}.tsv.gz"),
        (CADD_SNV_FILE, f"cadd_{build}.tsv.gz"),
    ]
    for remote_name, local_name in files:
        dest = str(download_path(reflib_dir, local_name))
        if Path(dest).is_file() and Path(dest + ".tbi").is_file():
            verify_indexed_download(Path(dest))
            logging.info(f"{local_name} is already installed.")
            continue
        url = f"{CADD_BASE_URL}/{remote_dir}/{remote_name}"
        # The data before its index, so the index is never older than the data.
        # Data already in place (its index failed or was cancelled last run) is
        # checked and kept rather than fetched again: the SNV table is ~85 GB.
        for suffix in ("", ".tbi"):
            path, label = dest + suffix, f"CADD {build} {remote_name}{suffix}"
            kept = not suffix and Path(dest).is_file()
            source_url = url + suffix

            def verify(
                staged: Path, source: str = source_url, filename: str = Path(path).name
            ) -> None:
                _check_published_md5(staged, source, filename)

            try:
                if kept:
                    verify_if_recorded(Path(path))
                    verify(Path(path))
                else:
                    logging.info(f"Downloading {label}...")
                    if not download_file(
                        source_url,
                        path,
                        progress_callback,
                        cancel_event,
                        verify_checksum=verify,
                    ):
                        return False
            except OnlineOnlyError:
                raise
            except (OSError, ValueError, WGSExtractError) as e:
                logging.error(f"{label}: {e}")
                return False
    return True
