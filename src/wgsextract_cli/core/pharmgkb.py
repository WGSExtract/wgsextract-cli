"""PharmGKB (now ClinPGx) clinical annotations as an hg38 table by allele.

ClinPGx publishes its clinical annotations by rsID, with no coordinates, and
each variant's GRCh38 location and alleles (as HGVS synonyms) in a separate
file. `data get pharmgkb` joins the two into downloads/pharmgkb_hg38.tsv.gz (#CHROM, POS,
REF, ALT, PHARMGKB; bgzipped and tabix-indexed) for `annotate pharmgkb`, which
annotates the records carrying one of those alleles; matching by allele keeps a
gVCF reference block that merely spans a site from being labelled with it.
Left out: star alleles and haplotypes (CYP2D6*4, HLA-B*15:02), which have no
single position, and the few indels, whose HGVS doesn't give VCF alleles.

ClinPGx data is CC BY-SA 4.0 with its own data usage policy (research use, no
sale of the data). The table's ``##`` header keeps each download's URL and
creation date, the retrieval date, the licence, attribution, the changes made
and ClinPGx's LICENSE.txt; `annotate pharmgkb` copies all but the licence text into
the annotated VCF's header and its result manifest.
"""

from __future__ import annotations

import csv
import gzip
import io
import logging
import re
import tempfile
import zipfile
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path

from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.bgzf import bgzip_command
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.download_progress import (
    CancelEvent,
    DownloadCancelled,
    ProgressCallback,
)
from wgsextract_cli.core.execution_context import current
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.ref_library.download_manifest import (
    manifest_path,
    recorded_sha256,
    stage_derived_manifest,
    warn_unpinned,
)
from wgsextract_cli.core.ref_library.layout import download_dirs, downloads_dir
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.policy import require_allowed_use, resource_license

from .ref_library import download_file

CLINICAL_URL = "https://api.clinpgx.org/v1/download/file/data/clinicalAnnotations.zip"
VARIANTS_URL = "https://api.clinpgx.org/v1/download/file/data/variants.zip"
DEST_NAME = "pharmgkb_hg38.tsv.gz"
_PHARMGKB_LICENSE = resource_license("pharmgkb")
POLICY_URL = _PHARMGKB_LICENSE.license_url
LICENSE = f"{_PHARMGKB_LICENSE.license} ({POLICY_URL})"
ATTRIBUTION = _PHARMGKB_LICENSE.attribution
CHANGES = (
    "WGS Extract placed each clinical annotation's rsID on its GRCh38 SNV "
    "alleles from variants.tsv, keeping rsID, gene, level of evidence, "
    "phenotype category and drugs"
)
_LICENSE_TEXT = "license_text"
INFO_HEADER = (
    '##INFO=<ID=PHARMGKB,Number=.,Type=String,Description="ClinPGx (PharmGKB) '
    'clinical annotations: rsID|gene|level of evidence|phenotype category|drugs">'
)

# GRCh38's RefSeq accessions (a location on any other version is another build).
_GRCH38_VERSIONS = "11 12 12 12 10 12 14 11 12 11 10 12 11 9 10 10 11 10 10 11 9 11"
_GRCH38_ACCESSIONS = {
    **{
        f"NC_{n:06d}.{version}": f"chr{n}"
        for n, version in enumerate(_GRCH38_VERSIONS.split(), start=1)
    },
    "NC_000023.11": "chrX",
    "NC_000024.10": "chrY",
    "NC_012920.1": "chrM",
}
_CHROM_ORDER = {chrom: i for i, chrom in enumerate(_GRCH38_ACCESSIONS.values())}
_RSID = re.compile(r"^rs\d+$")
# INFO values can't hold whitespace, ';', '=' or ',' (the value separator).
_UNSAFE = str.maketrans({" ": "_", ";": "/", ",": "/", "=": ":", "\t": "_"})


def _rows(text: str, required: tuple[str, ...]) -> Iterator[dict[str, str]]:
    reader = csv.DictReader(io.StringIO(text), delimiter="\t")
    if not set(required).issubset(reader.fieldnames or []):
        raise ValueError("PharmGKB TSV is missing required columns.")
    for row in reader:
        if any(row.get(name) is None for name in required):
            raise ValueError(
                f"PharmGKB TSV has an incomplete row at line {reader.line_num}."
            )
        yield row


def _snv_alleles(
    row: dict[str, str], accession: str, pos: str
) -> list[tuple[str, str]]:
    """(REF, ALT) pairs from the variant's HGVS synonyms at its location."""
    snv = re.compile(rf"^{re.escape(accession)}:g\.{pos}([ACGT])>([ACGT])$")
    return sorted(
        {
            (match[1], match[2])
            for synonym in (row.get("Synonyms") or "").split(",")
            if (match := snv.match(synonym.strip()))
        }
    )


def build_table(
    clinical_tsv: str, variants_tsv: str
) -> list[tuple[str, int, str, str, str]]:
    """(chrom, pos, ref, alt, PHARMGKB value) per hg38 SNV allele, sorted for tabix."""
    alleles: dict[str, tuple[str, int, list[tuple[str, str]]]] = {}
    other_build = 0
    for row in _rows(variants_tsv, ("Variant Name", "Location", "Synonyms")):
        accession, _, pos = (row.get("Location") or "").partition(":")
        if not pos.isdigit():
            continue
        chrom = _GRCH38_ACCESSIONS.get(accession)
        if chrom is None:
            other_build += 1
            continue
        snvs = _snv_alleles(row, accession, pos)
        if snvs:
            alleles[row["Variant Name"]] = (chrom, int(pos), snvs)
    if other_build:
        logging.info(f"PharmGKB: skipped {other_build} variants not on GRCh38.")

    by_site: dict[str, list[str]] = defaultdict(list)
    unplaced = 0
    for row in _rows(
        clinical_tsv,
        (
            "Variant/Haplotypes",
            "Gene",
            "Level of Evidence",
            "Phenotype Category",
            "Drug(s)",
        ),
    ):
        rsid = row["Variant/Haplotypes"].strip()
        if not _RSID.match(rsid) or rsid not in alleles:
            unplaced += 1
            continue
        fields = (rsid, row["Gene"], row["Level of Evidence"],
                  row["Phenotype Category"], row["Drug(s)"])  # fmt: skip
        by_site[rsid].append("|".join(f.strip().translate(_UNSAFE) for f in fields))
    logging.info(
        f"PharmGKB: {sum(map(len, by_site.values()))} clinical annotations at "
        f"{len(by_site)} sites; {unplaced} on haplotypes, indels or unplaced "
        "variants skipped."
    )
    return sorted(
        (
            (chrom, pos, ref, alt, ",".join(values))
            for rsid, values in by_site.items()
            for chrom, pos, snvs in [alleles[rsid]]
            for ref, alt in snvs
        ),
        key=lambda row: (_CHROM_ORDER[row[0]], row[1], row[3]),
    )


def _member(zip_path: str, suffix: str) -> str:
    with zipfile.ZipFile(zip_path) as archive:
        (name,) = [n for n in archive.namelist() if n.endswith(suffix)]
        return archive.read(name).decode("utf-8")


def source_header(archives: dict[str, tuple[str, str]], retrieved: str) -> list[str]:
    """The table's ``##key=value`` provenance lines. ``archives`` maps each
    download's name to its URL and ClinPGx archive path."""
    lines = [f"##source={ATTRIBUTION}"]
    texts: list[str] = []
    for name, (url, path) in archives.items():
        with zipfile.ZipFile(path) as archive:
            members = archive.namelist()
            created = next(
                (
                    m.removeprefix("CREATED_").removesuffix(".txt")
                    for m in members
                    if m.startswith("CREATED_")
                ),
                "not stated",
            )
            if "LICENSE.txt" in members:
                text = archive.read("LICENSE.txt").decode("utf-8")
                if text not in texts:
                    texts.append(text)
        lines.append(f"##{name}={url} (created {created})")
    lines += [
        f"##retrieved={retrieved}",
        f"##license={LICENSE}",
        f"##attribution={ATTRIBUTION}",
        f"##changes={CHANGES}",
    ]
    lines += [
        f"##{_LICENSE_TEXT}={line}".rstrip()
        for text in texts
        for line in text.splitlines()
    ]
    return lines


def table_provenance(path: str) -> dict[str, str]:
    """The provenance a table's header records (empty for a table without one,
    such as one built before the header existed), less the licence text."""
    record: dict[str, str] = {}
    try:
        with gzip.open(path, "rt", encoding="utf-8") as table:
            for line in table:
                if not line.startswith("##"):
                    break
                key, _, value = line[2:].rstrip("\n").partition("=")
                if key != _LICENSE_TEXT:
                    record[key] = value
    except (OSError, UnicodeDecodeError, EOFError):
        return {}
    return record


def write_table(
    rows: Iterable[tuple[str, int, str, str, str]],
    dest: str,
    header: Sequence[str] = (),
) -> None:
    """Write, bgzip and tabix-index the table at dest (a .tsv.gz path), after
    the ``##`` provenance ``header`` lines."""
    plain = dest[: -len(".gz")]
    with open(plain, "w", encoding="utf-8", newline="\n") as out:
        out.writelines(line + "\n" for line in header)
        out.write("#CHROM\tPOS\tREF\tALT\tPHARMGKB\n")
        out.writelines("\t".join(map(str, row)) + "\n" for row in rows)
    run_command(bgzip_command("-f", plain), capture_output=True)
    run_command(["tabix", "-f", "-s", "1", "-b", "2", "-e", "2", dest],
                capture_output=True)  # fmt: skip


def download_lock_path(directory: Path) -> Path:
    return directory / ".pharmgkb-download"


def source_manifest_keys(directory: Path) -> dict[str, Path]:
    return {
        name: directory / f"{DEST_NAME}.{name}.zip" for name in ("clinical", "variants")
    }


def download_pharmgkb(
    reflib_dir: str,
    cancel_event: CancelEvent | None = None,
    progress_callback: ProgressCallback | None = None,
) -> bool:
    """Download ClinPGx's clinical annotations and variant locations and build
    downloads/pharmgkb_hg38.tsv.gz from them."""
    require_allowed_use("pharmgkb", label="PharmGKB")
    target_dir = downloads_dir(reflib_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / DEST_NAME
    manifest_keys = source_manifest_keys(target_dir)
    if cancel_event is None:
        cancel_event = current().cancel

    def checkpoint() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelled("PharmGKB installation cancelled.")

    try:
        with (
            exclusive_lock(download_lock_path(target_dir), checkpoint=checkpoint),
            tempfile.TemporaryDirectory(dir=target_dir, prefix=".pharmgkb_") as work,
        ):
            downloads: dict[str, str] = {}
            records: dict[Path, str] = {}
            outputs: dict[Path, Path] = {}
            for name, url in (("clinical", CLINICAL_URL), ("variants", VARIANTS_URL)):
                logging.info(f"Downloading PharmGKB {name} from ClinPGx...")
                key = manifest_keys[name]
                source = Path(work, key.name)
                if not download_file(
                    url, str(source), progress_callback, cancel_event, stage_for=key
                ):
                    return False
                downloads[name] = str(source)
                digest = recorded_sha256(source, url=url)
                if digest is not None:
                    records[key] = digest
                    outputs[manifest_path(source)] = manifest_path(key)

            sites = build_table(
                _member(downloads["clinical"], "clinical_annotations.tsv"),
                _member(downloads["variants"], "variants.tsv"),
            )
            if not sites:
                logging.error(
                    "PharmGKB: no clinical annotation could be placed on hg38."
                )
                return False
            header = source_header(
                {
                    "clinical_annotations": (CLINICAL_URL, downloads["clinical"]),
                    "variants": (VARIANTS_URL, downloads["variants"]),
                },
                datetime.now(timezone.utc).date().isoformat(),
            )
            checkpoint()
            staged = Path(work, DEST_NAME)
            write_table(sites, str(staged), header)
            staged_index, index = Path(f"{staged}.tbi"), Path(f"{dest}.tbi")
            for path, final in ((staged, dest), (staged_index, index)):
                stage_derived_manifest(path, (CLINICAL_URL, VARIANTS_URL), cancel_event)
                outputs[manifest_path(path)] = manifest_path(final)
            outputs[staged_index] = index
            outputs[staged] = dest
            publish_output_set(
                outputs,
                retire=(
                    Path(f"{dest}.csi"),
                    manifest_path(Path(f"{dest}.csi")),
                ),
                checkpoint=checkpoint,
                finalize=checkpoint,
            )
            for key, digest in records.items():
                warn_unpinned(key, digest)
    except DownloadCancelled:
        return False
    except OnlineOnlyError:
        raise
    except (OSError, ValueError, WGSExtractError, zipfile.BadZipFile) as exc:
        logging.error("PharmGKB: could not install source archives: %s", exc)
        return False
    # Earlier versions saved ClinPGx's archive unconverted; nothing reads it.
    for folder in download_dirs(reflib_dir):
        try:
            Path(folder, "pharmgkb_hg38.zip").unlink(missing_ok=True)
        except OSError as exc:
            logging.warning("Could not remove obsolete PharmGKB archive: %s", exc)
    logging.info(f"PharmGKB table ready: {dest}")
    return True
