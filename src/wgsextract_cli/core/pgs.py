"""Local, additive, autosomal PGS sums; missing calls are never imputed.

Only scored loci and relevant overlaps are retained from the input.
Catalog harmonization supplies coordinates, not proof
of allele orientation; we do not guess strand flips or normalize indels.
"""

from __future__ import annotations

__lazy_modules__ = ["sqlite3"]

import bisect
import csv
import gzip
import hashlib
import json
import math
import re
import sqlite3
import subprocess
import time
import zlib
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from wgsextract_cli.core import execution_context, pgs_sites
from wgsextract_cli.core import reference_evidence as evidence
from wgsextract_cli.core.atomic_output import atomic_output
from wgsextract_cli.core.cancellable_http import http_response
from wgsextract_cli.core.chromosomes import strip_chr_prefix
from wgsextract_cli.core.download_progress import redact_urls
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.operation_signals import checkpoint
from wgsextract_cli.core.pgs_inputs import Reference as Reference
from wgsextract_cli.core.pgs_inputs import check_accessions, check_build
from wgsextract_cli.core.raw.cfasta_evidence import load_cfasta_pgs_calls
from wgsextract_cli.core.raw.reader import is_cfasta_path
from wgsextract_cli.core.reference_resolver import header_contig_lengths
from wgsextract_cli.core.utils import UsageError, WGSExtractError, popen, run_command
from wgsextract_cli.core.variant_confidence import SYMBOLIC_REFERENCE_ALTS, Thresholds
from wgsextract_cli.core.variant_files import vcf_header_chromosomes
from wgsextract_cli.policy import (
    default_clinical_disclaimer,
    is_pgs_author_license,
    pgs_attribution_license_pattern,
    pgs_catalog_policy,
    require_allowed_pgs_license_text,
    require_allowed_pgs_score,
)

if TYPE_CHECKING:
    from wgsextract_cli.core.pgs_reference import Accumulator

# Reasons a variant's genotype was observed (the rest leave it missing).
MATCHED = ("called", "confident_reference", "callable_reference")
REFERENCE_ALTS = {".", *SYMBOLIC_REFERENCE_ALTS}
AUTOSOMES = frozenset(str(n) for n in range(1, 23))
DISCLAIMER = default_clinical_disclaimer("pgs")
_PGS_CATALOG = pgs_catalog_policy()
# The PGS Catalog's licence for a score whose authors set no terms of their own.
CATALOG_DEFAULT_LICENSE = _PGS_CATALOG.default_license
CATALOG_ORIGIN = _PGS_CATALOG.catalog_origin
WEIGHTS_ROOT = _PGS_CATALOG.weights_root
# An authors' licence that is CC BY 4.0 alone, however it is spelled, only
# asks for attribution (the citation `health pgs` reports), so it restricts no
# use. Licences with NC, ND or SA terms, or any further text, don't match.
ATTRIBUTION_LICENSE = pgs_attribution_license_pattern()
# IDs and trait labels only: scoring files are never redistributed. `bmi` is
# PGS005198 (Smit et al. 2025, CC BY 4.0), not PGS000027, which only academic
# research may use (#1165).
CURATED: dict[str, str] = dict(_PGS_CATALOG.curated_scores)


def author_license(license: str | None) -> bool:
    """Whether a Catalog score's licence is its authors' own terms, other than
    attribution, rather than the Catalog's default."""
    return is_pgs_author_license(license)


def text_file(path: Path) -> TextIO:
    return (
        gzip.open(path, "rt", encoding="utf-8-sig")
        if path.suffix == ".gz"
        else path.open(encoding="utf-8-sig")
    )


def catalog_file(pgs_id: str, build: str, folder: Path) -> Path:
    """Download metadata and harmonized weights, retrying transient failures."""
    from wgsextract_cli.core.execution_context import current
    from wgsextract_cli.core.network_policy import require_download

    if not re.fullmatch(r"PGS[0-9]{6}", pgs_id):
        raise UsageError("A PGS ID has the form PGS000018.")
    require_allowed_pgs_score(pgs_id)
    folder.mkdir(parents=True, exist_ok=True)
    metadata = folder / f"{pgs_id}.json"
    refresh = current().allow_downloads is True
    if refresh or not metadata.is_file():
        require_download(f"PGS Catalog metadata for {pgs_id}")
        _download(f"{CATALOG_ORIGIN}/rest/score/{pgs_id}/", metadata, large=False)
    try:
        with reference_read(metadata):
            info = json.loads(metadata.read_text(encoding="utf-8"))
        url = info["ftp_harmonized_scoring_files"][build]["positions"]
        expected = f"{WEIGHTS_ROOT}/{pgs_id}/"
        if not isinstance(url, str) or not url.startswith(expected):
            raise ValueError("unexpected scoring-file host")
    except (ValueError, KeyError, TypeError) as exc:
        raise WGSExtractError(
            f"The Catalog has no harmonized {build} scoring file for {pgs_id}."
        ) from exc
    meta_license = info.get("license")
    require_allowed_pgs_license_text(
        meta_license if isinstance(meta_license, str) else None,
        score_id=pgs_id,
        license_url=f"{CATALOG_ORIGIN}/score/{pgs_id}/",
    )
    path = folder / f"{pgs_id}_{build}.txt.gz"
    if refresh or not path.is_file():
        require_download(f"PGS Catalog scoring file for {pgs_id} ({build})")
        _download(url, path)
    return path


def _download(url: str, path: Path, *, large: bool = True) -> None:
    from wgsextract_cli.core.network_policy import require_network

    require_network(path.name, large=large)
    for attempt in range(3):
        checkpoint()
        try:
            with atomic_output(path, retire_indexes=False) as staged:
                with http_response(url, timeout=60) as response:
                    content_length = response.headers.get("Content-Length")
                    try:
                        expected = (
                            int(content_length) if content_length is not None else None
                        )
                    except ValueError as exc:
                        raise OSError("Invalid PGS download Content-Length.") from exc
                    received = 0
                    with open(staged, "wb") as target:
                        while data := response.read(1024 * 1024):
                            checkpoint()
                            target.write(data)
                            received += len(data)
                    if received == 0:
                        raise EOFError("Empty PGS download.")
                    if expected is not None and received != expected:
                        raise OSError(
                            f"Incomplete PGS download: received {received} bytes, expected {expected}."
                        )
                if path.suffix == ".gz":
                    with gzip.open(staged, "rb") as compressed:
                        while compressed.read(1024 * 1024):
                            checkpoint()
                elif path.suffix == ".json":
                    json.loads(Path(staged).read_text(encoding="utf-8"))
            return
        except (
            OSError,
            HTTPException,
            EOFError,
            zlib.error,
            json.JSONDecodeError,
            UnicodeDecodeError,
        ) as exc:
            if attempt == 2:
                message = redact_urls(f"{url}: {exc}", sources=(url,))
                raise WGSExtractError(f"PGS download failed: {message}") from exc
            time.sleep(2**attempt)


@dataclass(frozen=True)
class Variant:
    chrom: str
    pos: int
    effect: str
    other: str
    weight: float
    supported: bool


class ScoringFile:
    def __init__(
        self, path: Path, build: str, *, catalog_metadata: Path | None = None
    ) -> None:
        self.path = path
        self.catalog_metadata = catalog_metadata
        self.metadata: dict[str, str] = {}
        with self._scoring_read(), text_file(path) as source:
            for line in source:
                if not line.startswith("#"):
                    self.columns = line.rstrip("\n").split("\t")
                    break
                key, sep, value = line.lstrip("#").strip().partition("=")
                if sep:
                    self.metadata[key] = value
            else:
                raise WGSExtractError(f"Empty scoring file: {path}")
        if "pgs_id" in self.metadata and not re.fullmatch(
            r"PGS[0-9]{6}", self.metadata["pgs_id"]
        ):
            raise UsageError("The scoring file has an invalid pgs_id header.")
        harmonized = "hm_chr" in self.columns and "hm_pos" in self.columns
        actual = self.metadata.get("HmPOS_build" if harmonized else "genome_build")
        if actual != build:
            raise UsageError(
                f"{path.name}: scoring build {actual!r} is not {build}. "
                "Supply a scoring file with matching coordinates and build metadata."
            )
        self.chrom_column = "hm_chr" if harmonized else "chr_name"
        self.pos_column = "hm_pos" if harmonized else "chr_position"
        required = {
            self.chrom_column,
            self.pos_column,
            "effect_allele",
            "effect_weight",
        }
        missing = required.difference(self.columns)
        if missing:
            raise WGSExtractError(
                f"{path.name}: missing scoring columns: {', '.join(sorted(missing))}"
            )
        if any(
            c in self.columns
            for c in (
                "is_dominant",
                "is_recessive",
                "is_haplotype",
                "is_diplotype",
                "dosage_0_weight",
                "dosage_1_weight",
                "dosage_2_weight",
            )
        ):
            raise UsageError(
                "Only additive, single-variant scoring files are supported."
            )

    def _scoring_read(self) -> AbstractContextManager[None]:
        if self.catalog_metadata is not None or execution_context.current().server_job:
            return reference_read(self.path)
        return nullcontext()

    def variants(self) -> Iterator[Variant]:
        with self._scoring_read(), text_file(self.path) as source:
            reader = csv.DictReader(
                (line for line in source if not line.startswith("#")), delimiter="\t"
            )
            for number, row in enumerate(reader, 1):
                if number % 10000 == 0:
                    checkpoint()
                try:
                    chrom = strip_chr_prefix(row[self.chrom_column])
                    position = row[self.pos_column]
                    pos = int(position) if position and position != "NA" else 0
                    weight = float(row["effect_weight"])
                    effect = row["effect_allele"].upper()
                    other = (
                        row.get("other_allele") or row.get("hm_inferOtherAllele") or ""
                    ).upper()
                except (ValueError, TypeError, KeyError, AttributeError) as exc:
                    raise WGSExtractError(
                        f"{self.path.name}: invalid scoring row {number}."
                    ) from exc
                if not math.isfinite(weight):
                    raise WGSExtractError(
                        f"{self.path.name}: non-finite weight at row {number}."
                    )
                supported = (
                    chrom in AUTOSOMES
                    and pos > 0
                    and effect in {"A", "C", "G", "T"}
                    and other in {"A", "C", "G", "T"}
                    and effect != other
                )
                yield Variant(chrom, pos, effect, other, weight, supported)

    def provenance(self) -> dict[str, Any]:
        with self._scoring_read(), self.path.open("rb") as stream:
            sha = hashlib.sha256()
            for data in iter(lambda: stream.read(1024 * 1024), b""):
                sha.update(data)
        if self.catalog_metadata is not None:
            with reference_read(self.catalog_metadata):
                info = json.loads(self.catalog_metadata.read_text(encoding="utf-8"))
        else:
            info = {}
        return {
            "pgs_id": self.metadata.get("pgs_id", "custom"),
            "trait": self.metadata.get("trait_reported", "custom"),
            "citation": self.metadata.get("citation", "Not supplied"),
            "license": info.get("license")
            or self.metadata.get(
                "license", "Not supplied; consult the score author before use"
            ),
            "sha256": sha.hexdigest(),
            "scoring_file": str(self.path.resolve()),
        }

    def sites(self) -> Iterator[tuple[str, int]]:
        return ((v.chrom, v.pos) for v in self.variants() if v.supported)


class IntervalIndex:
    """Merged zero-based, half-open BED intervals, queried with one-based positions."""

    def __init__(self, intervals: dict[str, list[tuple[int, int]]]) -> None:
        self.intervals: dict[str, list[tuple[int, int]]] = {}
        self.starts: dict[str, list[int]] = {}
        for chrom, values in intervals.items():
            merged: list[tuple[int, int]] = []
            for start, end in sorted(values):
                if merged and start <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
                else:
                    merged.append((start, end))
            self.intervals[chrom] = merged
            self.starts[chrom] = [v[0] for v in merged]

    def contains(self, chrom: str, pos: int) -> bool:
        """Test one-based VCF ``pos``: start < pos <= end for BED [start, end)."""
        index = bisect.bisect_right(self.starts.get(chrom, []), pos - 1) - 1
        return index >= 0 and pos <= self.intervals[chrom][index][1]


class ConfidentBed(IntervalIndex):
    def __init__(self, path: Path, build: str) -> None:
        intervals: dict[str, list[tuple[int, int]]] = {}
        with text_file(path) as source:
            for line in source:
                if line.startswith(("#", "track", "browser")) or not line.strip():
                    continue
                fields = line.split()
                try:
                    start, end = int(fields[1]), int(fields[2])
                    if start < 0 or end <= start:
                        raise ValueError
                except (IndexError, ValueError) as exc:
                    raise UsageError(
                        f"Invalid confident BED interval: {line.strip()}"
                    ) from exc
                check_accessions(fields[:1], build, "Confident BED")
                intervals.setdefault(strip_chr_prefix(fields[0]), []).append(
                    (start, end)
                )
        super().__init__(intervals)


def _carries_variant(alt: str, gt: str) -> bool:
    alts = alt.split(",")
    return any(
        a.isdigit()
        and 0 < int(a) <= len(alts)
        and alts[int(a) - 1] not in REFERENCE_ALTS
        for a in re.split(r"[/|]", gt)
    )


def _reference_only(gt: str) -> bool:
    alleles = re.split(r"[/|]", gt)
    return bool(alleles) and all(a == "0" for a in alleles)


class EvidenceStates:
    """The reference-evidence state (core/reference_evidence) of every scored
    position, read from an indexed gVCF and kept in the genotype database,
    so memory stays bounded by neither the gVCF nor the scoring file."""

    CHUNK = 100_000

    def __init__(
        self,
        gvcf: str,
        db: sqlite3.Connection,
        thresholds: Thresholds,
        reference: Reference | None = None,
        *,
        build: str,
    ) -> None:
        self.path = gvcf
        self.db = db
        known = {
            name: entry[0]
            for chrom, entry in (reference.entries if reference else {}).items()
            for name in (chrom, f"chr{chrom}")
        }
        source = evidence.ReferenceEvidence(gvcf, known, required_reference_ploidy=2)
        check_build(source.lengths, build, "Reference evidence gVCF")
        self.quality_model = source.quality_model
        self.provenance = source.provenance
        names = {strip_chr_prefix(name): name for name in source.lengths}
        db.execute(
            "CREATE TABLE evidence (chrom TEXT, pos INTEGER, state TEXT, "
            "PRIMARY KEY (chrom, pos)) WITHOUT ROWID"
        )
        db.execute(
            "INSERT INTO evidence SELECT DISTINCT chrom,pos,NULL FROM score_sites"
        )
        last = ("", 0)
        while chunk := db.execute(
            "SELECT chrom,pos FROM evidence WHERE (chrom,pos) > (?,?) "
            "ORDER BY chrom,pos LIMIT ?",
            (*last, self.CHUNK),
        ).fetchall():
            last = chunk[-1]
            spans = source.spans(
                thresholds, ((names[c], p, p) for c, p in chunk if c in names)
            )
            db.executemany(
                "UPDATE evidence SET state=? WHERE chrom=? AND pos BETWEEN ? AND ?",
                (
                    (s.state.value, strip_chr_prefix(s.contig), s.start, s.end)
                    for s in spans
                ),
            )
            checkpoint()
        db.commit()
        self.site_states: dict[int, Counter[str]] = {}
        for score_index, state, n in db.execute(
            "SELECT score, state, count(*) FROM score_sites JOIN evidence USING (chrom, pos) "
            "GROUP BY score, state"
        ):
            self.site_states.setdefault(score_index, Counter())[
                state or evidence.State.NOT_ASSESSED.value
            ] += n

    def state(self, chrom: str, pos: int) -> evidence.State:
        row = self.db.execute(
            "SELECT state FROM evidence WHERE chrom=? AND pos=?", (chrom, pos)
        ).fetchone()
        return evidence.State(row[0]) if row and row[0] else evidence.State.NOT_ASSESSED

    def describe(self, origin: str, score_index: int) -> dict[str, Any]:
        """Where the evidence came from, and the states of the scored sites."""
        provenance = self.provenance
        return {
            "file": self.path,
            "origin": origin,
            "engine": provenance.engine if provenance else None,
            "quality_model": self.quality_model,
            "site_states": dict(self.site_states.get(score_index, {})),
        }


class Genotypes:
    def __init__(
        self,
        vcf: Path,
        database: Path,
        sample: str | None,
        build: str,
        scores: Iterable[ScoringFile],
    ) -> None:
        self.db = sqlite3.connect(database)
        self._indexed = False
        try:
            self.db.execute("PRAGMA journal_mode=OFF")
            self.db.execute("PRAGMA synchronous=OFF")
            self._load(vcf, sample, build, database.parent, scores)
        except BaseException:
            self.db.close()
            raise

    def _load(
        self,
        vcf: Path,
        sample: str | None,
        build: str,
        work: Path,
        scores: Iterable[ScoringFile],
    ) -> None:
        from wgsextract_cli.core.vcf_samples import (
            header_samples,
            sample_file_args,
            vcf_sample_index,
        )

        self.db.execute(
            "CREATE TABLE calls (chrom TEXT, pos INTEGER, ref TEXT, alt TEXT, gt TEXT, filter TEXT)"
        )
        self.is_cfasta = is_cfasta_path(vcf)
        if self.is_cfasta:
            if sample is not None:
                raise UsageError("--sample requires VCF input.")
            positions = pgs_sites.load(self.db, (scoring.sites() for scoring in scores))
            self.is_gvcf = False
            self.sample, self.blocked, self.spanning_variants = load_cfasta_pgs_calls(
                vcf, self.db, build, positions
            )
            return
        read = run_command(
            ["bcftools", "view", "-h", str(vcf)], capture_output=True, check=False
        )
        if read.returncode:
            raise WGSExtractError(
                f"Cannot read the VCF header (bcftools view exit {read.returncode}): "
                f"{read.stderr[-500:]}"
            )
        header = read.stdout
        samples = header_samples(header)
        self.sample = samples[vcf_sample_index(samples, sample, path=vcf)]
        check_build(header_contig_lengths(header), build, "VCF")
        check_accessions(vcf_header_chromosomes(header), build, "VCF")
        positions = pgs_sites.load(self.db, (scoring.sites() for scoring in scores))
        # A gVCF of only single-base reference records (ALT ".") is known by
        # its header: WGS Extract's reference-evidence line or GATK's bands.
        self.is_gvcf = evidence.header_declares_gvcf(header)
        blocked: dict[str, list[tuple[int, int]]] = {}
        variants: dict[str, list[tuple[int, int]]] = {}
        if self.is_gvcf and not positions:
            self.blocked = self.spanning_variants = IntervalIndex({})
            return
        command = [
            "bcftools",
            "query",
            "--allow-undef-tags",
            *sample_file_args(work, self.sample),
            *pgs_sites.region_args(
                vcf, work, positions, header, declared_gvcf=self.is_gvcf
            ),
            "-f",
            "%CHROM\t%POS\t%INFO/END\t%REF\t%ALT\t[%GT\t%FT]\t%FILTER\n",
            str(vcf),
        ]
        with popen(command, stdout=subprocess.PIPE, text=True) as process:
            assert process.stdout is not None
            batch = []
            previous = ""
            for n, line in enumerate(process.stdout):
                if n % 10000 == 0:
                    checkpoint()
                chrom, raw_pos, end, ref, alt, gt, sample_filter, filt = line.rstrip(
                    "\n"
                ).split("\t")
                # The header need not declare the contigs its records use.
                if chrom != previous:
                    check_accessions([chrom], build, "VCF")
                    previous = chrom
                pos = int(raw_pos)
                end_pos = max(int(end) if end != "." else pos, pos + len(ref) - 1)
                if not self.is_gvcf and (
                    (alt == "." and end_pos > pos)
                    or (
                        "<" in alt
                        and any(a in SYMBOLIC_REFERENCE_ALTS for a in alt.split(","))
                    )
                ):
                    self.is_gvcf = True
                chrom = strip_chr_prefix(chrom)
                sites = positions.get(chrom)
                if sites is None:
                    continue
                i = bisect.bisect_left(sites, pos)
                if i == len(sites) or sites[i] > end_pos:
                    continue
                if sample_filter not in (".", "PASS"):
                    filt = sample_filter
                if end_pos > pos:
                    interval = (pos - 1, end_pos)
                    if not (gt in ("0/0", "0|0") and filt in (".", "PASS")):
                        blocked.setdefault(chrom, []).append(interval)
                    if _carries_variant(alt, gt):
                        variants.setdefault(chrom, []).append(interval)
                if sites[i] == pos:
                    batch.append((chrom, pos, ref, alt, gt, filt))
                if len(batch) == 10000:
                    self.db.executemany("INSERT INTO calls VALUES (?,?,?,?,?,?)", batch)
                    batch.clear()
            self.db.executemany("INSERT INTO calls VALUES (?,?,?,?,?,?)", batch)
        if process.returncode:
            raise WGSExtractError(
                f"bcftools query failed (exit {process.returncode}); no score was produced."
            )
        self.db.commit()
        self.blocked = IntervalIndex(blocked)
        # With reference evidence, only a called variant spanning a site
        # blocks it; the classifier judges reference, no-call and filtered
        # blocks (a haploid "0" block is reference, not a conflict).
        self.spanning_variants = IntervalIndex(variants)

    def close(self) -> None:
        self.db.close()

    def dosage(
        self,
        variant: Variant,
        confident: ConfidentBed | None,
        reference: Reference | None,
        keep_ambiguous: bool = False,
        states: EvidenceStates | None = None,
    ) -> tuple[int | None, str]:
        """The effect-allele dosage at ``variant`` and why. With ``states``
        (a gVCF's reference evidence), a site is homozygous reference only
        where the classifier calls it callable reference; otherwise the
        state's name is the reason it stays missing."""
        if not variant.supported:
            return None, "unsupported"
        if not keep_ambiguous and variant.effect + variant.other in (
            "AT",
            "TA",
            "CG",
            "GC",
        ):
            return None, "strand_ambiguous"
        chrom, pos = variant.chrom, variant.pos
        if confident is not None and not confident.contains(chrom, pos):
            return None, "outside_confident"
        blocking = self.blocked if states is None else self.spanning_variants
        if blocking.contains(chrom, pos):
            return None, "overlapping_nonreference"
        if not self._indexed:
            self.db.execute("CREATE INDEX locus ON calls(chrom,pos)")
            self._indexed = True
        rows = self.db.execute(
            "SELECT ref,alt,gt,filter FROM calls WHERE chrom=? AND pos=?", (chrom, pos)
        ).fetchall()
        if states is not None and len(rows) == 1 and rows[0][3] in (".", "PASS"):
            ref, _, gt, _ = rows[0]
            if _reference_only(gt):
                if gt not in ("0/0", "0|0"):
                    return None, "no_call"
                dosage, reason = self._evidence_reference(
                    variant, states, reference, ref[0]
                )
                return dosage, "called" if dosage is not None else reason
        if rows:
            if len(rows) != 1:
                return None, "ambiguous"
            ref, alt, gt, filt = rows[0]
            if filt not in (".", "PASS"):
                return None, "filtered"
            ref = ref.upper()
            alleles = [ref, *alt.upper().split(",")]
            if not {variant.effect, variant.other}.issubset(alleles):
                # Explicit reference calls often have ALT='.' or '<NON_REF>'.
                if not (
                    gt in ("0/0", "0|0")
                    and ref in {variant.effect, variant.other}
                    and alt in (".", "<NON_REF>", "<*>")
                ):
                    return None, "allele_mismatch"
            try:
                indices = re.split(r"[/|]", gt)
                if len(indices) != 2 or "." in indices:
                    return None, "no_call"
                called = [alleles[int(i)] for i in indices]
                if any(a not in {variant.effect, variant.other} for a in called):
                    return None, "allele_mismatch"
                return called.count(variant.effect), "called"
            except (ValueError, IndexError):
                return None, "no_call"
        if states is not None:
            return self._evidence_reference(variant, states, reference, None)
        if self.is_cfasta:
            return None, "missing"
        reason = "confident_reference" if confident is not None else ""
        if reason and reference is not None:
            base = reference.base(chrom, pos)
            if base in {variant.effect, variant.other}:
                return 2 * (base == variant.effect), reason
            return None, "allele_mismatch"
        return None, "missing"

    def _evidence_reference(
        self,
        variant: Variant,
        states: EvidenceStates,
        reference: Reference | None,
        ref_base: str | None,
    ) -> tuple[int | None, str]:
        state = states.state(variant.chrom, variant.pos)
        if state is not evidence.State.CALLABLE_REFERENCE:
            return None, state.value
        base = ref_base.upper() if ref_base else None
        if base is None and reference is not None:
            base = reference.base(variant.chrom, variant.pos)
        if not base:
            return None, "missing"
        if base in {variant.effect, variant.other}:
            return 2 * (base == variant.effect), "callable_reference"
        return None, "allele_mismatch"


def score(
    scoring: ScoringFile,
    genotypes: Genotypes,
    *,
    confident: ConfidentBed | None = None,
    reference: Reference | None = None,
    min_match: float = 0.75,
    matched_file: Path | None = None,
    keep_ambiguous: bool = False,
    calibration: Accumulator | None = None,
    states: EvidenceStates | None = None,
) -> dict[str, Any]:
    """Sum observed effect-allele dosages; count every source row in coverage.
    ``calibration`` also accumulates the reference-calibrated score."""
    import numpy as np

    counts: Counter[str] = Counter()
    sums: list[float] = []
    weights: list[float] = []
    dosages: list[int] = []
    target = (
        matched_file.open("w", encoding="utf-8", newline="\n") if matched_file else None
    )
    try:
        if target:
            target.write("id\tchrom\tpos\teffect\tother\tweight\tdosage\n")
        for number, variant in enumerate(scoring.variants(), 1):
            dosage, reason = genotypes.dosage(
                variant, confident, reference, keep_ambiguous, states
            )
            counts[reason] += 1
            if calibration is not None:
                calibration.add(number - 1, variant.weight, dosage)
            if dosage is None:
                continue
            weights.append(variant.weight)
            dosages.append(dosage)
            if target:
                target.write(
                    f"v{number}\t{variant.chrom}\t{variant.pos}\t{variant.effect}\t{variant.other}\t{variant.weight:.17g}\t{dosage}\n"
                )
            if len(weights) == 10000:
                sums.append(float(np.dot(np.array(weights), np.array(dosages))))
                weights.clear()
                dosages.clear()
        sums.append(float(np.dot(np.array(weights), np.array(dosages))))
    finally:
        if target:
            target.close()
    total = sum(counts.values())
    matched = sum(counts[k] for k in MATCHED)
    rate = matched / total if total else 0.0
    if total == 0:
        raise WGSExtractError("The scoring file contains no variants.")
    try:
        total_score = math.fsum(sums)
    except (OverflowError, ValueError) as exc:
        raise WGSExtractError(
            "The weighted score sum is non-finite; check the scoring weights."
        ) from exc
    if not math.isfinite(total_score):
        raise WGSExtractError(
            "The weighted score sum is non-finite; check the scoring weights."
        )
    return {
        **scoring.provenance(),
        "sample": genotypes.sample,
        "score_sum": total_score if matched else None,
        "keep_ambiguous": keep_ambiguous,
        "variants_total": total,
        "variants_matched": matched,
        "match_rate": rate,
        "match_counts": dict(counts),
        "confidence": "low" if rate < min_match else "uncalibrated",
        "percentile": None,
        "percentile_unavailable_reason": "Needs a score-specific reference distribution.",
        "percentile_status": "below_match_threshold"
        if rate < min_match
        else "reference_calibration_unavailable",
        "minimum_match_rate": min_match,
        "disclaimer": DISCLAIMER,
    }
