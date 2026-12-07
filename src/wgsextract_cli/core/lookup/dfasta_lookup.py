"""Direct diploid consensus FASTA (``.dfna``) site and region lookup."""

from __future__ import annotations

from pathlib import Path

from wgsextract_cli.core import variant_confidence as vc
from wgsextract_cli.core.chromosomes import match_chromosome_name
from wgsextract_cli.core.raw._io import InsertionContig
from wgsextract_cli.core.raw.diploid_codes import (
    HET_DELETION_CODES,
    INSERTION_FLAG_LOWER,
    decode_diploid_base,
    decode_insertion_seq,
)
from wgsextract_cli.core.raw.reader import DiploidFastaReader, SiteCall
from wgsextract_cli.core.reference_evidence import State
from wgsextract_cli.core.utils import UsageError

from .genotypes import (
    CONFIDENT_CALL,
    CONFIDENT_REFERENCE,
    NO_CALL,
    NOT_ASSESSED,
    variant_type,
)
from .identifiers import Locus, build_name, local_contig

_DFASTA_CONFIDENCE = vc.MODERATE


def open_dfasta_metadata(
    path: Path, sample: str | None, given_build: str | None
) -> tuple[str, dict[str, int], str]:
    """Read ``(sample, contig_lengths, build_name)`` from a ``.dfna`` / ``.dfna.gz``."""
    if sample is not None:
        raise UsageError("--sample requires VCF input.")
    with DiploidFastaReader(path) as reader:
        resolved_sample = reader.sample
        if reader.indexed:
            lengths = dict(reader.contig_lengths)
        else:
            lengths = {h.name: len(seq) for h, seq, _ins in reader.iter_contigs()}
        detected = build_name(reader.build) if reader.build else None
        if detected is None and lengths:
            from wgsextract_cli.core.builds import build_from_chr1_length

            detected = build_name(build_from_chr1_length(lengths))
    stated = build_name(given_build) if given_build else None
    if given_build and stated is None:
        raise UsageError(f"--build {given_build!r} isn't GRCh37, GRCh38 or CHM13v2.0.")
    if stated and detected and stated != detected:
        raise UsageError(
            f"--build {stated} doesn't match {path}, whose header is {detected}; "
            "lookup never converts coordinates between builds."
        )
    build = stated or detected
    if build is None:
        raise UsageError(
            f"Can't tell which build {path} is on (no chr1 length or recognized "
            "reference tag); give --build."
        )
    return resolved_sample, lengths, build


def _decode_alleles(site: SiteCall) -> tuple[str, str]:
    """Return concrete diploid allele strings, expanding anchored insertions."""
    a1, a2 = site.alleles
    if site.has_insertion and site.insertion is not None:
        ins = site.insertion
        if ins.anchor_alleles is not None:
            return ins.anchor_alleles
        if ins.alleles is not None:
            s1, s2 = ins.alleles
        else:
            s1, s2 = decode_insertion_seq(ins.seq)
        return (a1 + s1 if a1 != "-" else s1), (a2 + s2 if a2 != "-" else s2)
    return a1, a2


def _call_doc(
    chrom: str,
    pos: int,
    a1: str,
    a2: str,
    ref: str | None,
) -> dict[str, object]:
    """Build a lookup call record compatible with ``wgsextract.lookup/1``."""
    ref_u = ref.upper() if ref else a1
    if a1 == ref_u and a2 == ref_u:
        alts: list[str] = []
        gt = "0/0"
        state = "reference_call"
    elif a1 == a2:
        alts = [a1]
        gt = "1/1"
        state = "variant"
    elif a1 == ref_u:
        alts = [a2]
        gt = "0/1"
        state = "variant"
    elif a2 == ref_u:
        alts = [a1]
        gt = "0/1"
        state = "variant"
    else:
        ordered = sorted((a1, a2))
        alts = ordered
        gt = "1/2"
        state = "variant"
    return {
        "source": "input",
        "chrom": chrom,
        "pos": pos,
        "end": pos + max(len(ref_u) - 1, 0),
        "ids": [],
        "ref": ref_u,
        "alts": alts,
        "types": [variant_type(ref_u, alt) for alt in alts],
        "genotype": gt,
        "alleles": [a1, a2],
        "phased": False,
        "filter": "PASS",
        "sample_filter": None,
        "depth": None,
        "allele_depths": None,
        "genotype_quality": None,
        "quality": None,
        "mapping_quality": None,
        "phase_set": None,
        "state": state,
        "confidence": _DFASTA_CONFIDENCE,
        "confidence_reasons": ["dfasta_pre_filtered"],
    }


def _fetch_site_and_slice(
    path: Path, chrom: str, start: int, end: int
) -> tuple[str | None, str, dict[int, InsertionContig]]:
    """Fetch ``(local_chrom, raw_seq, insertions)`` for 1-based inclusive ``[start, end]``."""
    with DiploidFastaReader(path) as reader:
        if reader.indexed:
            local = local_contig(chrom, list(reader.contig_lengths))
            if local is None:
                return None, "", {}
            entry = reader.main_contigs[local]
            if start > entry.length:
                return local, "", {}
            hi = min(end, entry.length)
            region = reader.fetch_region(local, start, hi, include_insertions=True)
            return local, region.sequence, region.insertions
        for header, seq, ins_map in reader.iter_contigs():
            if match_chromosome_name(chrom, [header.name]) is not None:
                if start > len(seq):
                    return header.name, "", {}
                hi = min(end, len(seq))
                sub_ins = {
                    pos: ins for pos, ins in ins_map.items() if start <= pos <= hi
                }
                return header.name, seq[start - 1 : hi], sub_ins
    return None, "", {}


def dfasta_site_result(
    path: Path, locus: Locus, ref_fasta: Path | None = None
) -> dict[str, object]:
    """Lookup one site directly from a ``.dfna`` / ``.dfna.gz`` file."""
    local, seq, insertions = _fetch_site_and_slice(
        path, locus.chrom, locus.start, locus.end
    )
    if local is None or not seq:
        return {
            "locus": locus.document(),
            "calls": [],
            "status": NOT_ASSESSED,
            "evidence_state": State.NOT_ASSESSED.value,
            "reason": f"Contig {locus.chrom} or position {locus.start} is absent from {path.name}.",
            "genotype": None,
            "alleles": None,
            "confidence": None,
            "reference_evidence_state": State.NOT_ASSESSED.value,
        }

    ch = seq[0]
    if ch in ("N", "n"):
        result: dict[str, object] = {
            "locus": locus.document(),
            "calls": [],
            "status": NO_CALL,
            "evidence_state": State.NO_CALL.value,
            "reason": "The diploid consensus FASTA records 'N' (unread/uncalled) at this position.",
            "genotype": None,
            "alleles": None,
            "confidence": None,
            "reference_evidence_state": State.NO_CALL.value,
        }
        if locus.ref and locus.alt:
            result["query_allele_copies"] = None
        return result

    site_call = SiteCall(
        chrom=local,
        pos=locus.start,
        code=ch,
        alleles=decode_diploid_base(ch),
        has_insertion=ch in INSERTION_FLAG_LOWER,
        insertion=insertions.get(locus.start),
    )
    a1, a2 = _decode_alleles(site_call)

    # Determine reference base from allele-qualified locus or optional --ref FASTA.
    ref_base = locus.ref.upper() if locus.ref else None
    if ref_base is None and ref_fasta is not None and ref_fasta.is_file():
        with DiploidFastaReader(ref_fasta) as ref_reader:
            if ref_reader.indexed:
                r_contig = ref_reader.resolve_contig(local)
                if r_contig is not None:
                    r_entry = ref_reader.main_contigs[r_contig]
                    if locus.start <= r_entry.length:
                        ref_base = ref_reader.fetch_raw_slice(
                            r_entry, locus.start - 1, locus.start
                        ).upper()

    doc = _call_doc(local, locus.start, a1, a2, ref_base)
    if ref_base is not None and a1 == ref_base and a2 == ref_base:
        status = CONFIDENT_REFERENCE
        ev_state = State.CALLABLE_REFERENCE.value
        reason = "The diploid consensus FASTA calls homozygous reference at this site."
    else:
        status = CONFIDENT_CALL
        ev_state = "variant" if ref_base is not None else "dfasta_call"
        reason = (
            "The diploid consensus FASTA calls a non-reference genotype here."
            if ref_base is not None
            else "The diploid consensus FASTA calls this diploid genotype here (pass --ref or allele-qualified --locus to distinguish reference vs alternate)."
        )

    result = {
        "locus": locus.document(),
        "calls": [doc],
        "status": status,
        "evidence_state": ev_state,
        "reason": reason,
        "genotype": doc["genotype"] if ref_base is not None else f"{a1}/{a2}",
        "alleles": [a1, a2],
        "confidence": _DFASTA_CONFIDENCE,
        "reference_evidence_state": State.CALLABLE_REFERENCE.value,
    }
    if locus.ref and locus.alt:
        alt_u = locus.alt.upper()
        result["query_allele_copies"] = sum(1 for a in (a1, a2) if a == alt_u)
    return result


def dfasta_region_result(
    path: Path,
    locus: Locus,
    *,
    limit: int,
    offset: int,
    ref_fasta: Path | None = None,
) -> dict[str, object]:
    """Lookup a gene or genomic interval directly from a ``.dfna`` / ``.dfna.gz``."""
    length = locus.end - locus.start + 1
    local, seq, insertions = _fetch_site_and_slice(
        path, locus.chrom, locus.start, locus.end
    )
    if local is None or not seq:
        return {
            "locus": locus.document(),
            "evidence": {
                "basis": "dfasta",
                "bases": {State.NOT_ASSESSED.value: length},
                "spans": [],
                "spans_truncated": False,
            },
            "call_count": 0,
            "call_states": {},
            "calls": [],
            "next_cursor": None,
            "phase_sets": [],
        }

    ref_seq: str | None = None
    if ref_fasta is not None and ref_fasta.is_file():
        with DiploidFastaReader(ref_fasta) as ref_reader:
            if ref_reader.indexed:
                r_contig = ref_reader.resolve_contig(local)
                if r_contig is not None:
                    r_entry = ref_reader.main_contigs[r_contig]
                    hi = min(locus.start + len(seq) - 1, r_entry.length)
                    if hi >= locus.start:
                        ref_seq = ref_reader.fetch_raw_slice(
                            r_entry, locus.start - 1, hi
                        ).upper()

    called_bases = 0
    nocall_bases = 0
    weak_spans: list[dict[str, object]] = []
    documents: list[dict[str, object]] = []
    run_start: int | None = None

    for idx, ch in enumerate(seq):
        pos1 = locus.start + idx
        u = ch.upper()
        if u == "N":
            nocall_bases += 1
            if run_start is None:
                run_start = pos1
            continue
        called_bases += 1
        if run_start is not None:
            weak_spans.append(
                {
                    "chrom": local,
                    "start": run_start,
                    "end": pos1 - 1,
                    "state": State.NO_CALL.value,
                }
            )
            run_start = None

        ref_b = ref_seq[idx] if (ref_seq is not None and idx < len(ref_seq)) else None
        is_non_hom_base = (
            ch in INSERTION_FLAG_LOWER
            or u not in ("A", "C", "G", "T")
            or u in HET_DELETION_CODES
            or (ref_b is not None and ref_b in ("A", "C", "G", "T") and u != ref_b)
        )
        if is_non_hom_base:
            site_call = SiteCall(
                chrom=local,
                pos=pos1,
                code=ch,
                alleles=decode_diploid_base(ch),
                has_insertion=ch in INSERTION_FLAG_LOWER,
                insertion=insertions.get(pos1),
            )
            a1, a2 = _decode_alleles(site_call)
            documents.append(_call_doc(local, pos1, a1, a2, ref_b))

    if run_start is not None:
        weak_spans.append(
            {
                "chrom": local,
                "start": run_start,
                "end": locus.start + len(seq) - 1,
                "state": State.NO_CALL.value,
            }
        )

    counts: dict[str, int] = {}
    if called_bases:
        counts[State.CALLABLE_REFERENCE.value] = called_bases
    if nocall_bases:
        counts[State.NO_CALL.value] = nocall_bases
    missing = length - (called_bases + nocall_bases)
    if missing > 0:
        counts[State.NOT_ASSESSED.value] = missing

    page = documents[offset : offset + limit]
    more = offset + limit < len(documents)
    statuses: dict[str, int] = {}
    for doc in documents:
        kind = str(doc["state"])
        statuses[kind] = statuses.get(kind, 0) + 1

    return {
        "locus": locus.document(),
        "evidence": {
            "basis": "dfasta",
            "bases": dict(sorted(counts.items())),
            "spans": weak_spans[:limit],
            "spans_truncated": len(weak_spans) > limit,
        },
        "call_count": len(documents),
        "call_states": statuses,
        "calls": page,
        "next_cursor": str(offset + limit) if more else None,
        "phase_sets": [],
    }
