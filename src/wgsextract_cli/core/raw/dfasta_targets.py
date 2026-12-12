"""Direct target-site VCF extraction from diploid consensus FASTA (``.dfna``).

Extracts exact diploid genotype records at a set of target coordinates (such as
microarray SNP targets or AADR panels) straight from an indexed (or streaming)
``.dfna`` / ``.dfna.gz`` file into a bgzipped, tabix-indexed single-sample gVCF
without materializing a whole-genome gVCF.
"""

from __future__ import annotations

import contextlib
import gzip
import io
import os
import re
import subprocess
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import IO, TypeVar

from wgsextract_cli.core.fasta_index import build_fasta_indexes
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.ref_library.assets import ReferenceProbe
from wgsextract_cli.core.region_selection import comma_region_items
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import WGSExtractError, popen, run_command
from wgsextract_cli.core.variant_files import match_chromosome_name

from ._io import (
    parse_region_spec,
    reference_contig_lengths,
    resolve_ref_for_dfna,
    sanitize_vcf_header_value,
    sanitize_vcf_sample,
)
from .diploid_codes import (
    DIPLOID_FASTA_FORMAT_VERSION,
    HET_DELETION_CODES,
    INSERTION_FLAG_LOWER,
    decode_diploid_base,
)
from .fasta_to_gvcf import diploid_fasta_to_gvcf
from .reader import DiploidFastaReader

_SNV_CODES = frozenset({"A", "C", "G", "T", "U", "R", "Y", "S", "W", "K", "M"})
_DELETION_CHARS = frozenset({"-", *HET_DELETION_CODES})
_MERGE_GAP = 65_536
_MAX_SPAN = 1_048_576


def _normalized_sample_name(raw: str) -> str:
    cleaned = re.sub(r"\s+", "_", raw.strip()) or "sample"
    return sanitize_vcf_sample(cleaned)


@contextlib.contextmanager
def _bgzip_writer(dest: Path, threads: str | None) -> Iterator[IO[str]]:
    cmd = ["bgzip", "-c"]
    if threads:
        cmd = ["bgzip", "--threads", str(threads), "-c"]
    with dest.open("wb") as raw_out, tempfile.TemporaryFile() as err:
        proc = popen(cmd, stdin=subprocess.PIPE, stdout=raw_out, stderr=err)
        assert proc.stdin is not None
        wrapper = io.TextIOWrapper(proc.stdin, encoding="utf-8", newline="\n")
        failed = False
        try:
            yield wrapper
        except BaseException:
            failed = True
            raise
        finally:
            try:
                wrapper.close()
            except BrokenPipeError:
                pass
            finally:
                rc = proc.wait()
        if not failed and rc != 0:
            err.seek(0)
            raise WGSExtractError(
                "bgzip compression failed: "
                + err.read().decode(errors="replace").strip()[-1000:]
            )


def _open_tab(path: str | Path) -> IO[str]:
    target = str(path)
    if target.lower().endswith((".gz", ".bgz")):
        return gzip.open(target, "rt", encoding="utf-8")
    return open(target, encoding="utf-8")


def _write_target_vcf_header(
    out_stream: IO[str],
    dfna_path: str | Path,
    contig_lengths: Mapping[str, int],
    sample_name: str,
) -> None:
    safe_source = sanitize_vcf_header_value(Path(dfna_path).name)
    out_stream.write("##fileformat=VCFv4.2\n")
    out_stream.write("##source=wgsextract-dfasta-targets\n")
    out_stream.write(
        f"##wgseDiploidConsensusFasta=<version={DIPLOID_FASTA_FORMAT_VERSION},"
        f"source={safe_source}>\n"
    )
    out_stream.write(
        '##ALT=<ID=NON_REF,Description="Represents any possible alternative allele at this location">\n'
    )
    out_stream.write('##FILTER=<ID=PASS,Description="All filters passed">\n')
    out_stream.write('##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n')
    for contig, length in contig_lengths.items():
        out_stream.write(f"##contig=<ID={contig},length={length}>\n")
    out_stream.write(
        f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample_name}\n"
    )


def _format_site_record(
    contig: str,
    pos1: int,
    dfna_char: str,
    ref_char: str,
    next_dfna_char: str | None = None,
) -> str | None:
    """Format one VCF site record from a ``.dfna`` character and reference base."""
    u = dfna_char.upper()
    if u == "N":
        if dfna_char != "N":
            raise WGSExtractError(
                f"Invalid lowercase 'n' at {contig}:{pos1}; only insertion anchors may be lowercase."
            )
        return None
    ref_b = ref_char.upper()
    if ref_b not in ("A", "C", "G", "T"):
        return None

    # A lowercase anchor signals an insertion immediately after this position,
    # matching a multi-base ALT indel record in a VCF (non-SNV for SNP chips).
    if dfna_char in INSERTION_FLAG_LOWER:
        return (
            f"{contig}\t{pos1}\t.\t{ref_b}\t{ref_b}N,<NON_REF>\t.\tPASS\t.\tGT\t0/1\n"
        )

    if u in _SNV_CODES:
        # Left-anchor immediately preceding a deletion signals a spanning indel.
        if next_dfna_char is not None and next_dfna_char.upper() in _DELETION_CHARS:
            return f"{contig}\t{pos1}\t.\t{ref_b}N\t{ref_b},<NON_REF>\t.\tPASS\t.\tGT\t0/1\n"
        a1, a2 = decode_diploid_base(u)
        if a1 == ref_b and a2 == ref_b:
            alt = "<NON_REF>"
            gt = "0/0"
        elif a1 == a2:
            alt = f"{a1},<NON_REF>"
            gt = "1/1"
        elif a1 == ref_b:
            alt = f"{a2},<NON_REF>"
            gt = "0/1"
        elif a2 == ref_b:
            alt = f"{a1},<NON_REF>"
            gt = "0/1"
        else:
            ordered = sorted((a1, a2))
            alt = f"{ordered[0]},{ordered[1]},<NON_REF>"
            gt = "1/2"
        return f"{contig}\t{pos1}\t.\t{ref_b}\t{alt}\t.\tPASS\t.\tGT\t{gt}\n"

    if u == "-":
        return f"{contig}\t{pos1}\t.\t{ref_b}\t*,<NON_REF>\t.\tPASS\t.\tGT\t1/1\n"

    if u in HET_DELETION_CODES:
        base, _ = decode_diploid_base(u)
        if base == ref_b:
            return f"{contig}\t{pos1}\t.\t{ref_b}\t*,<NON_REF>\t.\tPASS\t.\tGT\t0/1\n"
        return (
            f"{contig}\t{pos1}\t.\t{ref_b}\t{base},*,<NON_REF>\t.\tPASS\t.\tGT\t1/2\n"
        )

    raise WGSExtractError(
        f"Unsupported dFASTA base code {dfna_char!r} at {contig}:{pos1}."
    )


def _collect_targets(
    target_tabs: Iterable[str | Path],
    contig_names: list[str],
    contig_lengths: Mapping[str, int],
    *,
    region: str | None = None,
) -> dict[str, list[int]]:
    """Load unique, sorted 1-based target positions grouped by resolved contig."""
    region_filters: dict[str, list[tuple[int, int | None]]] | None = None
    if region:
        region_filters = {}
        known_set = set(contig_names)
        for item in comma_region_items(region, strict=True):
            raw_chrom, start1, end1 = parse_region_spec(item, known_contigs=known_set)
            matched = match_chromosome_name(raw_chrom, contig_names)
            if matched is None:
                continue
            region_filters.setdefault(matched, []).append((start1, end1))
        if not region_filters:
            return {}

    alias_cache: dict[str, str | None] = {}
    by_contig: dict[str, set[int]] = {}

    for tab_path in target_tabs:
        with _open_tab(tab_path) as handle:
            for line in handle:
                if not line or line.startswith("#"):
                    continue
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 2:
                    continue
                raw_c = parts[0]
                if raw_c not in alias_cache:
                    alias_cache[raw_c] = match_chromosome_name(raw_c, contig_names)
                resolved = alias_cache[raw_c]
                if resolved is None:
                    continue
                if region_filters is not None and resolved not in region_filters:
                    continue
                try:
                    pos1 = int(parts[1])
                except ValueError:
                    continue
                if pos1 < 1 or pos1 > contig_lengths[resolved]:
                    continue
                if region_filters is not None:
                    spans = region_filters[resolved]
                    if not any(
                        s <= pos1 and (e is None or pos1 <= e) for s, e in spans
                    ):
                        continue
                by_contig.setdefault(resolved, set()).add(pos1)

    return {
        contig: sorted(by_contig[contig])
        for contig in contig_names
        if contig in by_contig
    }


def _iter_windows(positions: list[int]) -> Iterator[tuple[int, int, list[int]]]:
    """Group sorted 1-based positions into merged fetch windows."""
    if not positions:
        return
    win_start = positions[0]
    win_end = win_start
    bucket: list[int] = []
    for pos1 in positions:
        if bucket and (pos1 - win_end > _MERGE_GAP or pos1 - win_start >= _MAX_SPAN):
            yield win_start, win_end, bucket
            win_start = pos1
            bucket = []
        win_end = pos1
        bucket.append(pos1)
    if bucket:
        yield win_start, win_end, bucket


def _ensure_ref_indexed(ref_fasta: str | Path) -> Path:
    ref_path = Path(ref_fasta)
    fai = Path(f"{ref_path}.fai")
    compressed = ref_path.name.lower().endswith((".gz", ".bgz"))
    gzi = Path(f"{ref_path}.gzi")
    if not fai.is_file() or (compressed and not gzi.is_file()):
        with reference_read(ref_path):
            build_fasta_indexes(str(ref_path))
    return ref_path


def _validate_dfna_vs_ref_length(
    header_name: str,
    dfna_len: int,
    ref_contig: str,
    ref_len: int,
    start1: int,
    end1: int | None,
) -> None:
    if start1 == 1 and end1 is None:
        if dfna_len != ref_len:
            raise WGSExtractError(
                f"Contig length mismatch for '{header_name}' vs reference '{ref_contig}': "
                f"dFASTA is {dfna_len:,} bp, reference is {ref_len:,} bp. "
                "Pass a matching --ref genome build."
            )
    else:
        expected = (end1 - start1 + 1) if end1 is not None else (ref_len - start1 + 1)
        if dfna_len != expected or (start1 - 1 + dfna_len) > ref_len:
            raise WGSExtractError(
                f"Region slice '{header_name}' length mismatch vs reference '{ref_contig}' "
                f"({ref_len:,} bp): dFASTA is {dfna_len:,} bp (expected {expected:,} bp)."
            )


def extract_dfasta_target_vcf(
    dfna_path: str | Path,
    ref_fasta: str | Path,
    target_tabs: Iterable[str | Path],
    out_vcf_gz: str | Path,
    *,
    region: str | None = None,
    threads: str | None = None,
) -> Path:
    """Extract target sites from ``dfna_path`` into a bgzipped + tabix-indexed VCF."""
    ref_path = _ensure_ref_indexed(ref_fasta)
    out_path = Path(out_vcf_gz)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with (
        DiploidFastaReader(dfna_path) as dfna_reader,
        DiploidFastaReader(ref_path, reference=True) as ref_reader,
    ):
        sample_name = _normalized_sample_name(dfna_reader.sample)
        ref_lengths = ref_reader.contig_lengths or reference_contig_lengths(
            str(ref_path)
        )
        ref_names = list(ref_lengths)
        ref_set = set(ref_names)
        targets = _collect_targets(target_tabs, ref_names, ref_lengths, region=region)

        with tempfile.TemporaryDirectory(
            dir=out_path.parent, prefix=".wgse_dfasta_vcf_"
        ) as workdir:
            staged = Path(workdir, out_path.name)
            with _bgzip_writer(staged, threads) as out_stream:
                _write_target_vcf_header(
                    out_stream, dfna_path, ref_lengths, sample_name
                )
                if dfna_reader.indexed:
                    for raw_contig, dfna_entry in dfna_reader.main_contigs.items():
                        base_chrom, seq_start1, seq_end1 = parse_region_spec(
                            raw_contig, known_contigs=ref_set, strict=False
                        )
                        ref_contig = match_chromosome_name(base_chrom, ref_names)
                        if ref_contig is None:
                            continue
                        ref_entry = ref_reader.main_contigs[ref_contig]
                        _validate_dfna_vs_ref_length(
                            raw_contig,
                            dfna_entry.length,
                            ref_contig,
                            ref_entry.length,
                            seq_start1,
                            seq_end1,
                        )
                        contig_positions = targets.get(ref_contig)
                        if not contig_positions:
                            continue
                        seq_end_bound = seq_start1 + dfna_entry.length - 1
                        scoped = [
                            p
                            for p in contig_positions
                            if seq_start1 <= p <= seq_end_bound
                        ]
                        for win_start, win_end, bucket in _iter_windows(scoped):
                            rel_start0 = win_start - seq_start1
                            rel_end0 = min(win_end - seq_start1 + 2, dfna_entry.length)
                            dfna_seq = dfna_reader.fetch_raw_slice(
                                dfna_entry, rel_start0, rel_end0
                            )
                            ref_seq = ref_reader.fetch_raw_slice(
                                ref_entry, win_start - 1, win_end
                            )
                            for pos1 in bucket:
                                off = pos1 - win_start
                                next_ch = (
                                    dfna_seq[off + 1]
                                    if off + 1 < len(dfna_seq)
                                    else None
                                )
                                rec = _format_site_record(
                                    ref_contig,
                                    pos1,
                                    dfna_seq[off],
                                    ref_seq[off],
                                    next_ch,
                                )
                                if rec is not None:
                                    out_stream.write(rec)
                else:
                    # Unindexed streaming fallback: stream the .dfna once contig-by-contig.
                    for header, seq, _ins in dfna_reader.iter_contigs():
                        base_chrom, seq_start1, seq_end1 = parse_region_spec(
                            header.name, known_contigs=ref_set, strict=False
                        )
                        ref_contig = match_chromosome_name(base_chrom, ref_names)
                        if ref_contig is None:
                            continue
                        stream_ref_entry = ref_reader.main_contigs.get(ref_contig)
                        if stream_ref_entry is None:
                            continue
                        _validate_dfna_vs_ref_length(
                            header.name,
                            len(seq),
                            ref_contig,
                            stream_ref_entry.length,
                            seq_start1,
                            seq_end1,
                        )
                        contig_positions = targets.get(ref_contig)
                        if not contig_positions:
                            continue
                        seq_end_bound = seq_start1 + len(seq) - 1
                        scoped = [
                            p
                            for p in contig_positions
                            if seq_start1 <= p <= seq_end_bound
                        ]
                        for win_start, win_end, bucket in _iter_windows(scoped):
                            ref_seq = ref_reader.fetch_raw_slice(
                                stream_ref_entry, win_start - 1, win_end
                            )
                            for pos1 in bucket:
                                seq_idx = pos1 - seq_start1
                                next_ch = (
                                    seq[seq_idx + 1] if seq_idx + 1 < len(seq) else None
                                )
                                rec = _format_site_record(
                                    ref_contig,
                                    pos1,
                                    seq[seq_idx],
                                    ref_seq[pos1 - win_start],
                                    next_ch,
                                )
                                if rec is not None:
                                    out_stream.write(rec)
            run_command(["tabix", "-f", "-p", "vcf", str(staged)], capture_output=True)
            os.replace(staged, out_path)
            os.replace(f"{staged}.tbi", f"{out_path}.tbi")
    return out_path


def dfasta_to_temp_gvcf(
    dfna_path: str | Path,
    ref_fasta: str | Path,
    workdir: str | Path,
    *,
    region: str | None = None,
    threads: str | None = None,
) -> Path:
    """Materialize a bgzipped + tabix-indexed gVCF from ``.dfna`` in ``workdir``."""
    out_gvcf = Path(workdir, "dfasta_input.g.vcf.gz")
    with DiploidFastaReader(dfna_path) as dfna_reader:
        safe_sample = _normalized_sample_name(dfna_reader.sample)
    # Multi-region comma lists are filtered downstream by CHM13 / indel callers.
    single_region = None if (region and "," in region) else region
    with _bgzip_writer(out_gvcf, threads) as out_stream:
        diploid_fasta_to_gvcf(
            str(dfna_path),
            str(ref_fasta),
            out_stream,
            sample=safe_sample,
            region=single_region,
            verify_md5=True,
        )
    run_command(["tabix", "-f", "-p", "vcf", str(out_gvcf)], capture_output=True)
    return out_gvcf


def dfasta_temp_gvcf_in_scratch(
    cleanup: contextlib.ExitStack,
    dfna_path: str | Path,
    ref_fasta: str | Path,
    outdir: str | Path,
    *,
    region: str | None = None,
    threads: str | None = None,
    prefix: str = "wgse_dfasta_",
) -> Path:
    """Create a scratch tempdir beside ``outdir`` and materialize a temp gVCF."""
    workdir = cleanup.enter_context(
        tempfile.TemporaryDirectory(dir=scratch_parent(outdir), prefix=prefix)
    )
    return dfasta_to_temp_gvcf(
        dfna_path, ref_fasta, workdir, region=region, threads=threads
    )


def resolve_dfasta_library_args(
    ref: Path | None, input_path: str, *, probe: ReferenceProbe | None = None
) -> tuple[str | None, None]:
    """Return ``(ref_hint, md5_sig)`` for ``ReferenceLibrary`` from a ``.dfna`` header."""
    dfna_ref = resolve_ref_for_dfna(ref, input_path, probe=probe)
    return dfna_ref or (str(ref) if ref else None), None


def validate_dfasta_microarray_params(
    *,
    sample: str | None,
    min_dp: int | None,
    min_gq: int | None,
) -> None:
    """Reject flags incompatible with pre-filtered single-sample ``.dfna`` inputs."""
    from wgsextract_cli.core.utils import UsageError

    if sample:
        raise UsageError(
            "--sample picks one sample of a multi-sample VCF; dFASTA (.dfna) "
            "files contain a single sample."
        )
    if (min_dp is not None and min_dp > 0) or (min_gq is not None and min_gq > 0):
        raise UsageError(
            "dFASTA (.dfna) stores pre-filtered genotypes without per-site "
            "DP/GQ; apply --min-dp/--min-gq when running 'consensus dfasta', "
            "or omit them here."
        )


_ParamsT = TypeVar("_ParamsT")


def prepare_dfasta_microarray_params(params: _ParamsT) -> _ParamsT:
    """Validate dFASTA options and default ``assume_hom_ref`` to ``False``."""
    validate_dfasta_microarray_params(
        sample=getattr(params, "sample", None),
        min_dp=getattr(params, "min_dp", None),
        min_gq=getattr(params, "min_gq", None),
    )
    assume = getattr(params, "assume_hom_ref", None)
    return replace(  # type: ignore[type-var]
        params,
        min_dp=0,
        min_gq=0,
        assume_hom_ref=False if assume is None else assume,
    )


def dfasta_contig_lengths(dfna_path: str | Path) -> dict[str, int]:
    """Return main-contig lengths from a ``.dfna`` file's ``.fai`` index if present."""
    with DiploidFastaReader(dfna_path) as reader:
        return dict(reader.contig_lengths)
