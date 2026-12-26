"""Write a long TSV of GRCh38 GTEx variant–gene–tissue associations."""

__lazy_modules__ = ["sqlite3"]

import csv
import os
import shutil
import sqlite3
import subprocess
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import BinaryIO

from wgsextract_cli.core import read_scope, stop
from wgsextract_cli.core.bgzf import is_bgzf_stream
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_probes import ProbeError, checking
from wgsextract_cli.core.gtex_data import SEQUENCE
from wgsextract_cli.core.gtex_pairs import TSV_COLUMNS
from wgsextract_cli.core.online_only import indexed_fasta_read, reference_read
from wgsextract_cli.core.utils import WGSExtractError, popen, run_command
from wgsextract_cli.core.vcf_build import primary_grch38_aliases

_COLUMNS = (
    "chrom", "pos", "ref", "alt", "alt_index", "tissue", "gene_id", "gene_name",
)  # fmt: skip
_PLAIN_BACK = 1024
_PLAIN_FORWARD = 3072
_COMPRESSED_BACK = 4096
_COMPRESSED_FORWARD = 61440


class GtexQueryError(WGSExtractError):
    def __init__(self, returncode: int) -> None:
        self.returncode = returncode
        super().__init__("bcftools could not read the VCF for GTEx annotation.")


@dataclass(frozen=True)
class _FaiEntry:
    name: str
    length: int
    offset: int
    line_bases: int
    line_bytes: int


class _ReferenceSequence:
    """Cached upstream/forward base lookups for left-aligning indels against a FASTA."""

    def __init__(
        self,
        reference: Path,
        entries: dict[str, _FaiEntry],
        *,
        compressed: bool,
        handle: BinaryIO | None,
        samtools: str | None,
    ) -> None:
        self._reference = reference
        self._entries = entries
        self._compressed = compressed
        self._handle = handle
        self._samtools = samtools
        self._cache: tuple[str, int, str] | None = None

    @classmethod
    def open(
        cls, reference: str | Path | None
    ) -> AbstractContextManager["_ReferenceSequence | None"]:
        if not reference:
            return nullcontext(None)
        path = Path(reference)
        fai = Path(f"{path}.fai")
        if not (
            read_scope.may_follow(path)
            and read_scope.may_follow(fai)
            and path.is_file()
            and fai.is_file()
        ):
            return nullcontext(None)
        try:
            with reference_read(path), path.open("rb") as source:
                gzipped = source.read(2) == b"\x1f\x8b"
                if gzipped:
                    source.seek(0)
                    bgzf = is_bgzf_stream(source)
                else:
                    bgzf = False
        except OSError:
            return nullcontext(None)
        if gzipped and not bgzf:
            return nullcontext(None)
        samtools: str | None = None
        if bgzf:
            gzi = Path(f"{path}.gzi")
            samtools = get_tool_path("samtools")
            if not (read_scope.may_follow(gzi) and gzi.is_file() and samtools):
                return nullcontext(None)
        aliases = primary_grch38_aliases()
        entries: dict[str, _FaiEntry] = {}
        try:
            with indexed_fasta_read(path):
                for line in fai.read_text(encoding="utf-8").splitlines():
                    parts = line.split("\t")
                    if len(parts) < 5:
                        continue
                    entry = _FaiEntry(
                        name=parts[0],
                        length=int(parts[1]),
                        offset=int(parts[2]),
                        line_bases=int(parts[3]),
                        line_bytes=int(parts[4]),
                    )
                    entries[entry.name] = entry
                    alias = aliases.get(entry.name.upper())
                    if alias and alias.name not in entries:
                        entries[alias.name] = entry
                if not entries:
                    return nullcontext(None)
                handle = None if bgzf else path.open("rb")
        except (OSError, ValueError):
            return nullcontext(None)
        return cls(path, entries, compressed=bgzf, handle=handle, samtools=samtools)

    def __enter__(self) -> "_ReferenceSequence":
        return self

    def __exit__(self, *_: object) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def _read_plain(self, entry: _FaiEntry, start: int, end: int) -> str | None:
        if self._handle is None or entry.line_bases <= 0 or entry.line_bytes <= 0:
            return None
        start_line, start_col = divmod(start - 1, entry.line_bases)
        end_line, end_col = divmod(end - 1, entry.line_bases)
        byte_start = entry.offset + start_line * entry.line_bytes + start_col
        byte_end = entry.offset + end_line * entry.line_bytes + end_col + 1
        with indexed_fasta_read(self._reference):
            self._handle.seek(byte_start)
            raw = self._handle.read(byte_end - byte_start)
        seq = raw.replace(b"\r", b"").replace(b"\n", b"").decode("ascii", "ignore")
        return seq.upper() if len(seq) == end - start + 1 else None

    def _read_compressed(self, entry: _FaiEntry, start: int, end: int) -> str | None:
        if not self._samtools:
            return None
        try:
            with (
                checking("reference bases", self._reference),
                indexed_fasta_read(self._reference),
            ):
                result = run_command(
                    [
                        self._samtools,
                        "faidx",
                        str(self._reference),
                        f"{entry.name}:{start}-{end}",
                    ],
                    capture_output=True,
                )
        except ProbeError as error:
            error.warn()
            return None
        seq = "".join(
            line.strip()
            for line in result.stdout.splitlines()
            if line and not line.startswith(">")
        ).upper()
        return seq if len(seq) == end - start + 1 else None

    def slice(self, contig: str, start: int, end: int) -> str | None:
        entry = self._entries.get(contig)
        if entry is None or start < 1 or end > entry.length or start > end:
            return None
        if self._cache is not None:
            cached_name, cached_start, cached_seq = self._cache
            if (
                cached_name == entry.name
                and cached_start <= start
                and end < cached_start + len(cached_seq)
            ):
                offset = start - cached_start
                return cached_seq[offset : offset + (end - start + 1)]
        back, forward = (
            (_COMPRESSED_BACK, _COMPRESSED_FORWARD)
            if self._compressed
            else (_PLAIN_BACK, _PLAIN_FORWARD)
        )
        win_start = max(1, start - back)
        win_end = min(entry.length, end + forward)
        seq = (
            self._read_compressed(entry, win_start, win_end)
            if self._compressed
            else self._read_plain(entry, win_start, win_end)
        )
        if seq is None:
            return None
        self._cache = (entry.name, win_start, seq)
        offset = start - win_start
        return seq[offset : offset + (end - start + 1)]

    def base_at(self, contig: str, pos: int) -> str | None:
        return self.slice(contig, pos, pos)


def normalize_allele(
    pos: int,
    ref: str,
    alt: str,
    fetch_base: Callable[[int], str | None] | None = None,
) -> tuple[int, str, str]:
    """Return the parsimonious minimal representation of ``(pos, ref, alt)``,
    left-aligned when ``fetch_base`` supplies preceding reference bases."""
    while len(ref) > 1 and len(alt) > 1 and ref[-1] == alt[-1]:
        ref, alt = ref[:-1], alt[:-1]
    while len(ref) > 1 and len(alt) > 1 and ref[0] == alt[0]:
        ref, alt, pos = ref[1:], alt[1:], pos + 1
    if fetch_base is not None and len(ref) != len(alt):
        while pos > 1 and ref[-1] == alt[-1]:
            if len(ref) == 1 or len(alt) == 1:
                base = fetch_base(pos - 1)
                if not base or base not in "ACGT":
                    break
                pos -= 1
                ref = base + ref
                alt = base + alt
            ref, alt = ref[:-1], alt[:-1]
        while len(ref) > 1 and len(alt) > 1 and ref[0] == alt[0]:
            ref, alt, pos = ref[1:], alt[1:], pos + 1
    return pos, ref, alt


def write_matches(
    vcf: str,
    output: Path,
    destination: Path,
    db: sqlite3.Connection,
    *,
    pairs: bool = False,
    reference: str | Path | None = None,
) -> dict[str, int]:
    aliases = primary_grch38_aliases()
    contigs: dict[str, bool] = {}
    records = matched_records = matched_alts = associations = 0
    replacing = destination.is_file()
    fields = ", ".join(TSV_COLUMNS) if pairs else "cs, pip, afc"
    extra_columns = TSV_COLUMNS if pairs else ("credible_set", "pip", "afc")

    def open_staged(path: str, flags: int) -> int:
        return os.open(path, flags, 0o600 if replacing else 0o666)

    with (
        open(output, "x", encoding="utf-8", newline="", opener=open_staged) as stream,
        _ReferenceSequence.open(reference) as ref_seq,
        popen(
            ["bcftools", "query", "-f", r"%CHROM\t%POS\t%REF\t%ALT\n", vcf],
            stdout=subprocess.PIPE,
            text=True,
        ) as query,
    ):
        if replacing:
            shutil.copymode(destination, output)
        writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
        writer.writerow((*_COLUMNS, *extra_columns))
        assert query.stdout is not None
        try:
            for line in query.stdout:
                records += 1
                chrom, pos_text, ref, alts = line.rstrip("\n").split("\t")
                alias = aliases.get(chrom.upper())
                contig = alias.name if alias else chrom
                if contig not in contigs:
                    contigs[contig] = (
                        db.execute(
                            "SELECT 1 FROM association WHERE chrom=? LIMIT 1", (contig,)
                        ).fetchone()
                        is not None
                    )
                if not contigs[contig] or not SEQUENCE.fullmatch(ref):
                    continue
                pos, ref = int(pos_text), ref.upper()
                before = matched_alts
                for index, alt in enumerate(alts.split(","), start=1):
                    if not SEQUENCE.fullmatch(alt):
                        continue
                    alt = alt.upper()
                    if ref == alt:
                        continue
                    trim_pos, trim_ref, trim_alt = normalize_allele(pos, ref, alt)
                    norm_pos, norm_ref, norm_alt = trim_pos, trim_ref, trim_alt
                    if (
                        ref_seq is not None
                        and len(norm_ref) != len(norm_alt)
                        and norm_ref[-1] == norm_alt[-1]
                        and norm_pos > 1
                        and ref_seq.slice(
                            contig, norm_pos, norm_pos + len(norm_ref) - 1
                        )
                        == norm_ref
                    ):
                        norm_pos, norm_ref, norm_alt = normalize_allele(
                            norm_pos,
                            norm_ref,
                            norm_alt,
                            partial(ref_seq.base_at, contig),
                        )
                    keys = tuple(
                        dict.fromkeys(
                            (
                                (pos, ref, alt),
                                (trim_pos, trim_ref, trim_alt),
                                (norm_pos, norm_ref, norm_alt),
                            )
                        )
                    )
                    found = False
                    if len(keys) == 1:
                        hits = db.execute(
                            f"SELECT tissue, gene, gene_name, {fields} "
                            "FROM association "
                            "WHERE chrom=? AND pos=? AND ref=? AND alt=? "
                            "ORDER BY ordinal",
                            (contig, pos, ref, alt),
                        )
                        for hit in hits:
                            writer.writerow((chrom, pos, ref, alt, index, *hit))
                            found = True
                            associations += 1
                    else:
                        combined: list[tuple[int, tuple[object, ...]]] = []
                        for qpos, qref, qalt in keys:
                            for ordinal, *hit_fields in db.execute(
                                f"SELECT ordinal, tissue, gene, gene_name, {fields} "
                                "FROM association "
                                "WHERE chrom=? AND pos=? AND ref=? AND alt=? "
                                "ORDER BY ordinal",
                                (contig, qpos, qref, qalt),
                            ):
                                combined.append((ordinal, tuple(hit_fields)))
                        combined.sort(key=lambda item: item[0])
                        seen_hits: set[tuple[object, ...]] = set()
                        for _, hit in combined:
                            if hit in seen_hits:
                                continue
                            seen_hits.add(hit)
                            writer.writerow((chrom, pos, ref, alt, index, *hit))
                            found = True
                            associations += 1
                    matched_alts += found
                matched_records += matched_alts > before
            if returncode := query.wait():
                raise GtexQueryError(returncode)
        except ValueError:
            try:
                returncode = query.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            else:
                if stop.child_exit_code(returncode):
                    raise GtexQueryError(returncode) from None
            raise
        finally:
            if query.poll() is None:
                query.terminate()
    return {
        "gtex_records": records,
        "gtex_matched_records": matched_records,
        "gtex_matched_alts": matched_alts,
        "gtex_associations": associations,
    }
