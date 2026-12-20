import csv
import gzip
import hashlib
import logging
import tempfile
import zlib
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

from wgsextract_cli.core.annotation_resources import CancelEvent
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.download_progress import DownloadCancelled
from wgsextract_cli.core.execution_context import current
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.gene_models import (
    TRANSCRIPTS_NAME,
    Transcript,
    delete_transcripts,
    from_refgene,
    write_transcripts,
)
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.ref_library.assets import library_of_genomes_dir
from wgsextract_cli.core.ref_library.download_manifest import (
    manifest_path,
    recorded_sha256,
    verify_if_recorded,
    warn_unpinned,
)
from wgsextract_cli.core.ref_library.downloads import download_file
from wgsextract_cli.core.ref_library.layout import (
    download_dirs,
    download_path,
    downloads_dir,
)
from wgsextract_cli.core.utils import WGSExtractError

# Official UCSC RefGene database URLs
# These files are approx 4-5MB compressed and contain all RefSeq gene models.
GENE_MAP_URLS = {
    "hg38": "https://hgdownload.soe.ucsc.edu/goldenPath/hg38/database/refGene.txt.gz",
    "hg19": "https://hgdownload.soe.ucsc.edu/goldenPath/hg19/database/refGene.txt.gz",
}


# Gene maps built by older versions merged a symbol's transcripts across contigs
# into one bogus span. No human gene spans more than ~2.5 Mb, so longer rows are
# ignored.
_MAX_GENE_SPAN = 3_000_000


def _is_primary_contig(chrom: str) -> bool:
    return "_" not in chrom


def gene_map_build(build: str | None) -> str:
    """Map a reference build to the gene-map build key, refusing unsupported builds."""
    key = canonical_build(build)
    if key in GENE_MAP_URLS:
        return key
    raise WGSExtractError(
        f"Gene name lookup is only available for hg19/hg38 references; "
        f"no gene map exists for build {build or 'unknown'}. Pass --region instead."
    )


class GeneMap:
    def __init__(self, reflib_dir: str) -> None:
        self.reflib_dir = reflib_dir
        self.maps: dict[str, dict[str, str]] = {}

    def load(self, build: str = "hg38", *, guard_reads: bool = True) -> bool:
        build_key = gene_map_build(build)
        if build_key in self.maps:
            return True

        found = gene_map_path(self.reflib_dir, build_key)
        if found is None:
            logging.debug(f"GeneMap: No genes_{build_key}.tsv in {self.reflib_dir}.")
            return False
        map_file = str(found)

        verify_if_recorded(Path(map_file))
        try:
            ranges: dict[str, tuple[str, int, int]] = {}
            stale_rows = 0
            guard = reference_read(found) if guard_reads else nullcontext()
            with guard, found.open(encoding="utf-8") as f:
                for row in csv.DictReader(f, delimiter="\t"):
                    symbol = (row.get("symbol") or "").upper()
                    chrom = row.get("chrom") or ""
                    if not (symbol and chrom and row.get("start") and row.get("end")):
                        continue
                    start, end = int(row["start"]), int(row["end"])
                    if end - start > _MAX_GENE_SPAN:
                        stale_rows += 1
                        continue
                    ranges[symbol] = _merge_gene_range(
                        ranges.get(symbol), chrom, start, end
                    )
            if stale_rows:
                logging.warning(
                    f"Ignored {stale_rows} gene map rows spanning more than "
                    f"{_MAX_GENE_SPAN:,} bp in {map_file}; "
                    "run 'wgsextract data get gene-map' to rebuild the gene maps."
                )
            self.maps[build_key] = {
                symbol: f"{chrom}:{start}-{end}"
                for symbol, (chrom, start, end) in ranges.items()
            }
            return True
        except (OSError, csv.Error, ValueError) as e:
            logging.error(f"Failed to load gene map {map_file}: {e}")
            return False

    def get_coords(self, gene_symbol: str, build: str = "hg38") -> str | None:
        build_key = gene_map_build(build)
        if build_key not in self.maps:
            if not self.load(build):
                return None
        return self.maps[build_key].get(gene_symbol.upper())


def gene_coords(reflib_dir: str, gene_symbol: str, build: str = "hg38") -> str:
    """A gene's chrom:start-end, or WGSExtractError saying why it can't be found."""
    build_key = gene_map_build(build)
    if not gene_map_exists(reflib_dir, build_key):
        raise WGSExtractError(
            f"No {build_key} gene map in {reflib_dir}, so --gene {gene_symbol} can't "
            "be resolved. "
            "Run 'wgsextract data get gene-map' to download it, or pass --region."
        )
    coords = GeneMap(reflib_dir).get_coords(gene_symbol, build_key)
    if not coords:
        raise WGSExtractError(
            f"Gene {gene_symbol} isn't in the {build_key} gene map (RefSeq symbols, "
            "e.g. BRCA1); pass --region instead."
        )
    return coords


def are_gene_maps_installed(reflib_dir: str) -> bool:
    """Checks if gene mapping files for both hg19 and hg38 are installed."""
    if not reflib_dir:
        return False
    return all(
        download_path(reflib_dir, f"genes_{build}.tsv").exists()
        for build in GENE_MAP_URLS
    )


def gene_map_exists(reflib_dir: str | None, build: str = "hg38") -> bool:
    """Return True when a gene map for the requested build exists in a reflib."""
    build_key = canonical_build(build)
    if not reflib_dir or build_key not in GENE_MAP_URLS:
        return False
    return gene_map_path(reflib_dir, build_key) is not None


def gene_map_path(reflib_dir: str, build_key: str) -> Path | None:
    """The library's genes_<build>.tsv: downloaded, else in microarray/."""
    name = f"genes_{build_key}.tsv"
    candidates = [*download_dirs(reflib_dir), Path(reflib_dir, "microarray")]
    return next((d / name for d in candidates if (d / name).exists()), None)


def resolve_gene_map_reflib(
    resolved_ref: str | None, configured_reflib: str | None, build: str = "hg38"
) -> str | None:
    """Choose the reflib that should be used for resolving gene names."""
    ref_candidates: list[str] = []
    inferred_reflib = None
    if resolved_ref:
        ref_parent = Path(resolved_ref).parent
        ref_grandparent = ref_parent.parent
        inferred_reflib = library_of_genomes_dir(ref_parent) or (
            str(ref_grandparent)
            if ref_parent.name in {"ref", "microarray"}
            else str(ref_parent)
        )
        for ref_candidate in (ref_parent, ref_grandparent):
            candidate_str = str(ref_candidate)
            if candidate_str and candidate_str not in ref_candidates:
                ref_candidates.append(candidate_str)

    for reflib_candidate in ref_candidates:
        if gene_map_exists(reflib_candidate, build):
            return reflib_candidate
    if gene_map_exists(configured_reflib, build):
        return configured_reflib
    return inferred_reflib or configured_reflib


def gene_map_source(folder: Path, build: str) -> Path:
    return folder / f"refGene_{build}.txt.gz"


def delete_gene_maps(reflib_dir: str) -> bool:
    """Deletes gene mapping files from the reference library."""
    if not reflib_dir:
        return False
    success = True
    for build in GENE_MAP_URLS.keys():
        for folder in download_dirs(reflib_dir):
            tsv_path = Path(folder, f"genes_{build}.tsv")
            source = gene_map_source(folder, build)
            for path in (
                tsv_path,
                source,
                manifest_path(tsv_path),
                manifest_path(source),
                *(
                    Path(f"{source}{s}")
                    for s in (".partial", ".partial.source", ".partial.segments")
                ),
            ):
                try:
                    path.unlink(missing_ok=True)
                except OSError as e:
                    logging.error(f"Failed to delete {path}: {e}")
                    success = False
        for left in delete_transcripts(reflib_dir, build):
            logging.error(f"Failed to delete {left}.")
            success = False
    return success


def _transcripts_header(build: str, url: str, download: str) -> list[str]:
    digest = hashlib.sha256()
    with open(download, "rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    day = datetime.now(timezone.utc).date().isoformat()
    return [
        f"Transcripts of UCSC refGene ({build}), NCBI RefSeq transcripts on "
        f"primary contigs; public domain. Source: {url} (sha256 "
        f"{digest.hexdigest()}), downloaded {day}.",
        'BED12, 0-based and half-open; the name is "SYMBOL|ACCESSION"; '
        "thickStart/thickEnd mark the CDS. Built by wgsextract data get gene-map.",
    ]


def download_gene_maps(
    reflib_dir: str, cancel_event: CancelEvent | None = None
) -> bool:
    """Downloads and processes official UCSC RefGene maps."""
    target_dir = downloads_dir(reflib_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    if cancel_event is None:
        cancel_event = current().cancel

    def checkpoint() -> None:
        if cancel_event and cancel_event.is_set():
            raise DownloadCancelled("Gene map installation cancelled.")

    success = True
    for build, url in GENE_MAP_URLS.items():
        logging.info(f"Downloading {build} gene database from UCSC...")
        try:
            checkpoint()
            source_key = gene_map_source(target_dir, build)
            with (
                exclusive_lock(
                    target_dir / f".gene-map-{build}", checkpoint=checkpoint
                ),
                tempfile.TemporaryDirectory(
                    dir=target_dir, prefix=".gene-map-"
                ) as work,
            ):
                source = Path(work) / source_key.name
                if not download_file(
                    url, str(source), cancel_event=cancel_event,
                    refresh_mutable=True, stage_for=source_key,
                ):  # fmt: skip
                    success = False
                    continue
                checkpoint()
                _publish_gene_map(build, url, source, source_key, checkpoint)
        except DownloadCancelled:
            return False
        except OnlineOnlyError:
            raise
        except (EOFError, OSError, ValueError, WGSExtractError, zlib.error) as e:
            logging.error(f"Failed to setup {build} gene map: {e}")
            success = False

    return success


def _publish_gene_map(
    build: str, url: str, source: Path, source_key: Path, checkpoint: Callable[[], None]
) -> None:
    gene_data: dict[str, tuple[str, int, int]] = {}
    transcripts: list[Transcript] = []
    with gzip.open(source, "rt", encoding="utf-8") as f_in:
        for i, line in enumerate(f_in):
            if i % 1000 == 0:
                checkpoint()
            cols = line.rstrip("\n").split("\t")
            if len(cols) < 13:
                continue
            symbol = cols[12].upper()
            gene_data[symbol] = _merge_gene_range(
                gene_data.get(symbol), cols[2], int(cols[4]), int(cols[5])
            )
            transcript = from_refgene(cols)
            if transcript and _is_primary_contig(transcript.chrom):
                transcripts.append(transcript)
    if not gene_data:
        raise WGSExtractError(f"{build} refGene source held no gene records.")
    table = source.with_name(f"genes_{build}.tsv")
    bed = source.with_name(TRANSCRIPTS_NAME.format(build=build))
    with table.open("w", encoding="utf-8", newline="\n") as f_out:
        f_out.write("symbol\tchrom\tstart\tend\n")
        for symbol, (chrom, start, end) in sorted(gene_data.items()):
            f_out.write(f"{symbol}\t{chrom}\t{start + 1}\t{end}\n")
    write_transcripts(transcripts, bed, _transcripts_header(build, url, str(source)))

    dest_dir = source_key.parent
    outputs = {path: dest_dir / path.name for path in (bed, Path(f"{bed}.tbi"))}
    retire = [
        source_key,
        *(manifest_path(p) for p in (*outputs.values(), dest_dir / table.name)),
    ]
    digest = recorded_sha256(source, url=url)
    if digest:
        outputs[manifest_path(source)] = manifest_path(source_key)
    else:
        from wgsextract_cli.core.resource_mirrors import mirror_for

        if (entry := mirror_for(url)) and entry.get("upstream_mutable"):
            retire.append(manifest_path(source_key))
    outputs[table] = dest_dir / table.name
    publish_output_set(
        outputs, retire=retire, checkpoint=checkpoint, finalize=checkpoint
    )
    if digest:
        warn_unpinned(source_key, digest)
    logging.info(
        "Processed %d genes and %d transcripts for %s",
        len(gene_data),
        len(transcripts),
        build,
    )


def _merge_gene_range(
    current: tuple[str, int, int] | None, chrom: str, start: int, end: int
) -> tuple[str, int, int]:
    """Extend a gene's span with one transcript, never across contigs or loci.

    Primary-assembly placements win over alt/fix/random contigs; otherwise the
    first contig seen keeps the gene (e.g. PAR genes placed on both chrX and chrY).
    """
    if current is None:
        return chrom, start, end
    cur_chrom, cur_start, cur_end = current
    if chrom == cur_chrom:
        merged = (chrom, min(cur_start, start), max(cur_end, end))
        # A second copy far along the same chromosome is a duplication, not an isoform.
        return merged if merged[2] - merged[1] <= _MAX_GENE_SPAN else current
    if _is_primary_contig(chrom) and not _is_primary_contig(cur_chrom):
        return chrom, start, end
    return current
