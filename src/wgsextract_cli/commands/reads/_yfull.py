"""A Y and mtDNA BAM on T2T CHM13 v2.0, as yFull asks for, from any BAM/CRAM.

An alignment already on T2T has its chrY and chrM reads extracted. Any other
has its Y (and Y-associated) and mitochondrial reads extracted, realigned to
the reference library's T2T CHM13 v2.0 with ``reads realign``, and the chrY and chrM
reads of that alignment kept. Reads from other build's Y that map elsewhere on
T2T (the X-transposed region, for one) are left out, as they would be from a
whole-genome T2T alignment."""

import logging
import subprocess
from pathlib import Path
from typing import Any

from wgsextract_cli.commands._extract_helpers import BaseArgs, derive_output_path
from wgsextract_cli.core import execution_context
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.results import CommandResult, current_result
from wgsextract_cli.core.temp_directory import scratch_directory
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.y_contigs import select_contigs
from wgsextract_cli.core.yfull_realign import (
    T2T_CODE as T2T_CODE,
)
from wgsextract_cli.core.yfull_realign import (
    T2T_FALLBACK_FASTAS as T2T_FALLBACK_FASTAS,
)
from wgsextract_cli.core.yfull_realign import (
    T2T_FASTA as T2T_FASTA,
)
from wgsextract_cli.core.yfull_realign import (
    find_t2t_reference as find_t2t_reference,
)
from wgsextract_cli.core.yfull_realign import is_t2t_y_mt

SUFFIX = "_Y_MT_T2T.bam"


def t2t_reference(ref: PathInput | None) -> str:
    """The installed T2T CHM13 v2.0 FASTA: in the genomes folder of the
    reference library (--ref's, when it names one), else a UsageError."""
    fasta = find_t2t_reference(ref)
    if fasta is not None:
        return str(fasta)
    raise UsageError(
        f"--t2t realigns to T2T CHM13 v2.0 ({T2T_FASTA}), which is not installed. "
        f"Install it from Reference Data (wgsextract ref get "
        f"{T2T_CODE})."
    )


def _realigned(reads: str, target: str, work: Path, threads: int | None) -> str:
    """Realign ``reads`` to ``target`` in ``work``; the aligned BAM. Its
    intermediate outputs stay out of this command's result."""
    from wgsextract_cli.api._specs.reads import ReadsRealignParams
    from wgsextract_cli.commands.reads.realign import run_realign

    outdir = work / "realign"
    params = ReadsRealignParams(
        input=Path(reads),
        ref=Path(target),
        outdir=outdir,
        threads=threads,
        format="BAM",
    )
    with execution_context.bound(result=CommandResult(command="reads realign")):
        run_realign(params)
    aligned = sorted(outdir.glob("*_aligned.bam"))
    if not aligned:
        raise WGSExtractError("Realignment to T2T wrote no BAM.")
    return str(aligned[0])


def y_mt_t2t(
    base: BaseArgs,
    input_path: str,
    threads: int | None,
    *,
    ref: PathInput | None = None,
) -> None:
    """Write ``<input>_Y_MT_T2T.bam``: the input's chrY and chrM reads on T2T
    CHM13 v2.0, realigned there unless the input already is."""
    from wgsextract_cli.commands._extract_common import _extract_regions, y_selection

    header = get_bam_header(input_path, base.cram_opt) or ""
    out_bam = derive_output_path(input_path, base.outdir, SUFFIX)
    if is_t2t_y_mt(sequence_lengths(header), header):
        logging.info(f"{Path(input_path).name} is already on T2T: extracting.")
        selection = y_selection(input_path, base, "primary", mt=True)
        contigs = selection.contigs
        _extract_regions(
            base,
            input_path,
            out_bam,
            contigs,
            contents=f"{' or '.join(contigs)} reads",
        )
        current_result().add_output(out_bam, "y_mt_t2t_bam")
        return

    target = t2t_reference(ref if ref is not None else base.ref)
    try:
        with scratch_directory(base.outdir, prefix=".yfull_") as folder:
            work = Path(folder)
            # Every Y-like contig the source has: T2T's Y covers them all.
            selection = y_selection(input_path, base, "associated", mt=True)
            reads = str(work / "Y_MT.bam")
            logging.info(
                f"Extracting {', '.join(selection.contigs)} reads to realign to T2T..."
            )
            _extract_regions(base, input_path, reads, selection.contigs, temporary=True)
            logging.info(f"Realigning the Y and MT reads to {Path(target).name}...")
            aligned = _realigned(reads, target, work, threads)
            kept = select_contigs(
                get_bam_header(aligned) or "", "primary", mt=True, source=aligned
            ).contigs
            _extract_regions(
                base._replace(cram_opt=[]),
                aligned,
                out_bam,
                kept,
                contents=f"{' or '.join(kept)} reads",
            )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Y+MT T2T extraction failed: {e}") from e
    current_result().set_reference(target, "t2t")
    current_result().add_output(out_bam, "y_mt_t2t_bam")


_HAPLOID_CFASTA_TABLE = str.maketrans(
    {
        "R": "A",
        "Y": "C",
        "S": "C",
        "W": "A",
        "K": "G",
        "M": "A",
        "B": "A",
        "D": "C",
        "H": "G",
        "V": "T",
        "r": "a",
        "y": "c",
        "s": "c",
        "w": "a",
        "k": "g",
        "m": "a",
        "b": "a",
        "d": "c",
        "h": "g",
        "v": "t",
    }
)


def _mask_y_par_haploid(
    seq: str,
    insertions: list[tuple[int, str]],
    *,
    contig_lengths: dict[str, int],
    reference_code: str | None = None,
) -> tuple[str, list[tuple[int, str]]]:
    """Mask chrY PAR1/PAR2 intervals to ``N`` and drop insertions anchored inside them."""
    from wgsextract_cli.core.par_regions import y_par_mask_intervals_0based

    par_masks = y_par_mask_intervals_0based(
        len(seq),
        contig_lengths=contig_lengths,
        reference_code=reference_code,
    )
    if not par_masks:
        return seq, insertions
    buf = bytearray(seq.encode("ascii"))
    for start0, end0 in par_masks:
        buf[start0:end0] = b"N" * (end0 - start0)
    filtered_ins = [
        (pos1, ins_seq)
        for pos1, ins_seq in insertions
        if not any(start0 <= pos1 - 1 < end0 for start0, end0 in par_masks)
    ]
    return buf.decode("ascii"), filtered_ins


def _haploidize_cfasta_seq(seq: str) -> str:
    """Collapse any diploid IUPAC/hemizygous consensus codes to haploid bases,
    preserving lowercase insertion-anchor flags (including '=')."""
    return seq.translate(_HAPLOID_CFASTA_TABLE)


def y_mt_from_cfasta(
    input_path: str,
    outdir: str,
    *,
    ref: PathInput | None = None,
    t2t: bool = False,
) -> None:
    """Extract haploid Y (when available with calls) and mtDNA contigs from a
    consensus FASTA (``.cfa``/``.cfa.gz``/``.bfa``/``.bfa.gz``) into a BGZF
    ``.cfa.gz`` (indexed with ``.fai`` and ``.gzi``) for yFull."""
    _ = ref  # Reference FASTA is not required when subsetting a cFASTA.
    from wgsextract_cli.commands.consensus.cfasta import (
        _bgzip_text_writer,
        _strip_raw_suffixes,
    )
    from wgsextract_cli.core.atomic_output import publish_output_set
    from wgsextract_cli.core.dependency_checks import verify_dependencies
    from wgsextract_cli.core.raw._io import write_wrapped_sequence
    from wgsextract_cli.core.raw.consensus_codes import (
        CONSENSUS_FASTA_FORMAT_VERSION,
        decode_insertion_seq,
        format_insertion_header,
        format_ref_header,
        strip_insertion_flag,
    )
    from wgsextract_cli.core.raw.reader import ConsensusFastaReader
    from wgsextract_cli.core.utils import get_resource_threads, run_command
    from wgsextract_cli.core.variant_files import match_chromosome_name
    from wgsextract_cli.core.y_contigs import primary_y

    verify_dependencies(["bgzip", "samtools"])
    out_dir = Path(outdir)
    out_dir.mkdir(parents=True, exist_ok=True)

    with ConsensusFastaReader(input_path) as reader:
        lengths = dict(reader.known_contig_lengths)
        first_meta = dict(reader.metadata)
        contigs = list(lengths)
        scanned: list[tuple[Any, str, dict[int, Any]]] = []
        if not contigs:
            for header, seq, ins_map in reader.iter_contigs():
                lengths[header.name] = len(seq)
                scanned.append((header, seq, dict(ins_map)))
            contigs = list(lengths)

        y_contig = primary_y(contigs)
        mt_contig = match_chromosome_name("MT", contigs)
        wanted = [c for c in (y_contig, mt_contig) if c]
        if not wanted:
            raise WGSExtractError(
                f"{input_path} has no Y or mitochondrial contigs (chrY/Y, chrM/MT)."
            )

        selected_data: list[tuple[str, dict[str, str], str, list[tuple[int, str]]]] = []
        wanted_set = set(wanted)
        if scanned:
            contig_records = [
                (hdr, seq, ins_map)
                for hdr, seq, ins_map in scanned
                if hdr.name in wanted_set
            ]
        elif reader.indexed:
            contig_records = []
            for name in wanted:
                entry = reader.main_contigs[name]
                hdr = reader.fetch_header_for_entry(entry)
                seq = reader.fetch_raw_slice(entry, 0, entry.length)
                ins_positions = sorted(
                    pos1 for chrom_k, pos1 in reader.insertion_index if chrom_k == name
                )
                fetched_ins: dict[int, Any] = {}
                for pos1 in ins_positions:
                    ins = reader.fetch_insertion(name, pos1)
                    if ins is not None:
                        fetched_ins[pos1] = ins
                contig_records.append((hdr, seq, fetched_ins))
        else:
            contig_records = [
                (hdr, seq, dict(ins_map))
                for hdr, seq, ins_map in reader.iter_contigs()
                if hdr.name in wanted_set
            ]

        for hdr, raw_seq, ins_map in contig_records:
            hap_seq = _haploidize_cfasta_seq(raw_seq)
            hap_ins: list[tuple[int, str]] = []
            seq_chars: list[str] | None = None
            for pos1, ins in sorted(ins_map.items()):
                ins1, _ins2 = decode_insertion_seq(ins.seq)
                if ins1:
                    hap_ins.append((pos1, ins1))
                elif 1 <= pos1 <= len(hap_seq):
                    if seq_chars is None:
                        seq_chars = list(hap_seq)
                    seq_chars[pos1 - 1] = strip_insertion_flag(seq_chars[pos1 - 1])
            if seq_chars is not None:
                hap_seq = "".join(seq_chars)
            if hdr.name == y_contig:
                hap_seq, hap_ins = _mask_y_par_haploid(
                    hap_seq,
                    hap_ins,
                    contig_lengths=lengths,
                    reference_code=first_meta.get("reference"),
                )
                # Omit Y if it has no called bases outside PAR (e.g. female sample).
                if not any(ch not in ("N", "n") for ch in hap_seq):
                    logging.info(
                        "Omitting %s from yFull cFASTA because it has no called bases.",
                        hdr.name,
                    )
                    continue
            selected_data.append((hdr.name, dict(hdr.modifiers), hap_seq, hap_ins))

    if not selected_data:
        raise WGSExtractError(
            f"{input_path} has no called Y or mitochondrial sequence to export for yFull."
        )

    included_names = [name for name, _mods, _seq, _ins in selected_data]
    has_y = y_contig in included_names
    has_mt = mt_contig in included_names
    tag = "Y_MT" if (has_y and has_mt) else "Y" if has_y else "MT"
    md5s = {name: mods.get("M5", "") for name, mods, _, _ in selected_data}
    t2t_tag = "_T2T" if t2t and is_t2t_y_mt(lengths, md5s=md5s) else ""
    out_cfa = out_dir / f"{_strip_raw_suffixes(input_path)}_{tag}{t2t_tag}.cfa.gz"

    logging.info(
        "Writing haploid %s consensus FASTA for yFull into %s...",
        ", ".join(included_names),
        out_cfa,
    )
    threads = str(get_resource_threads())
    with scratch_directory(out_dir, prefix=".yfull_cfa_") as stage_dir:
        staged_cfa = Path(stage_dir) / out_cfa.name
        all_insertions: list[tuple[str, int, str]] = []
        base_meta = {k: v for k, v in first_meta.items() if k not in ("LN", "M5") and v}
        base_meta.setdefault("format", CONSENSUS_FASTA_FORMAT_VERSION)
        base_meta["assembly_type"] = "haploid"
        base_meta["ploidy"] = "haploid"
        with _bgzip_text_writer(staged_cfa, threads) as text_out:
            for idx, (chrom, mods, hap_seq, hap_ins) in enumerate(selected_data):
                md5 = mods.get("M5", "")
                header_line = format_ref_header(
                    chrom,
                    len(hap_seq),
                    md5,
                    metadata=base_meta if idx == 0 else None,
                )
                text_out.write(header_line + "\n")
                write_wrapped_sequence(text_out, hap_seq)
                for pos1, ins1 in hap_ins:
                    all_insertions.append((chrom, pos1, ins1))
            for chrom, pos1, ins1 in all_insertions:
                text_out.write(format_insertion_header(chrom, pos1, len(ins1)) + "\n")
                write_wrapped_sequence(text_out, ins1)
        run_command(["samtools", "faidx", str(staged_cfa)], capture_output=True)
        staged_fai = Path(f"{staged_cfa}.fai")
        staged_gzi = Path(f"{staged_cfa}.gzi")
        publish_map: dict[Path, Path] = {staged_cfa: out_cfa}
        if staged_fai.is_file():
            publish_map[staged_fai] = Path(f"{out_cfa}.fai")
        if staged_gzi.is_file():
            publish_map[staged_gzi] = Path(f"{out_cfa}.gzi")
        publish_output_set(publish_map)

    current_result().add_output(out_cfa, "y_mt_cfasta")


def y_mt_from_gvcf(
    input_path: str,
    outdir: str,
    *,
    ref: PathInput | None = None,
    t2t: bool = False,
) -> None:
    """Build a coordinate-accurate haploid Y (if available with calls) and mtDNA
    consensus FASTA (``.cfa.gz``, indexed with ``.fai`` and ``.gzi``) from a gVCF
    for yFull. Uncalled and missing sites are always filled with ``N`` (never the
    reference base) to preserve exact reference coordinates."""
    import hashlib

    from wgsextract_cli.commands.consensus.cfasta import (
        _bgzip_text_writer,
        _prepare_variant_input,
        _strip_raw_suffixes,
    )
    from wgsextract_cli.core.atomic_output import publish_output_set
    from wgsextract_cli.core.dependency_checks import verify_dependencies
    from wgsextract_cli.core.raw._io import (
        default_fasta_metadata,
        detect_format_tags,
        fetch_reference_region,
        format_bcftools_region,
        query_vcf_records,
        reference_contig_lengths,
        write_wrapped_sequence,
    )
    from wgsextract_cli.core.raw.consensus_codes import (
        decode_insertion_seq,
        format_insertion_header,
        format_ref_header,
        strip_insertion_flag,
    )
    from wgsextract_cli.core.raw.gvcf_to_fasta import (
        GvcfToFastaStats,
        _apply_records_to_contig,
    )
    from wgsextract_cli.core.ref_library.assets import input_stem, sequence_signature
    from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
    from wgsextract_cli.core.utils import get_resource_threads, run_command
    from wgsextract_cli.core.variant_files import match_chromosome_name
    from wgsextract_cli.core.vcf_samples import list_samples
    from wgsextract_cli.core.y_contigs import primary_y

    verify_dependencies(["bcftools", "bgzip", "samtools", "tabix"])
    out_dir = Path(outdir)
    out_dir.mkdir(parents=True, exist_ok=True)
    threads = str(get_resource_threads())

    with scratch_directory(out_dir, prefix=".yfull_gvcf_") as stage_dir:
        stage_path = Path(stage_dir)
        prepared_vcf = _prepare_variant_input(input_path, stage_path, threads)
        header = run_command(
            ["bcftools", "view", "-h", prepared_vcf], capture_output=True
        ).stdout
        vcf_lengths = sequence_lengths(header)
        vcf_contigs = list(vcf_lengths)
        if not vcf_contigs:
            # Fallback to indexed contig list when header lacks ##contig lines.
            idx_out = run_command(
                ["bcftools", "index", "-s", prepared_vcf], capture_output=True
            ).stdout
            vcf_contigs = [
                line.split("\t")[0] for line in idx_out.splitlines() if line.strip()
            ]
        if not vcf_contigs:
            raise WGSExtractError(f"{input_path} contains no contigs.")

        ref_lib = ReferenceLibrary(
            ref,
            md5_sig=sequence_signature(vcf_lengths) if vcf_lengths else None,
            input_path=input_path,
            skip_full_search=ref is not None,
        )
        ref_fasta = ref_lib.fasta
        if not ref_fasta or not Path(ref_fasta).is_file():
            raise UsageError(
                "Generating a coordinate-accurate Y+MT cFASTA from a gVCF requires "
                "its matching reference genome FASTA installed in Reference Data "
                "(or passed via --ref)."
            )

        ref_lengths = reference_contig_lengths(ref_fasta)
        ref_contigs = list(ref_lengths)

        y_ref = primary_y(ref_contigs)
        mt_ref = match_chromosome_name("MT", ref_contigs)
        ref_to_vcf: dict[str, str] = {}
        for vc in vcf_contigs:
            matched = match_chromosome_name(vc, ref_lengths)
            if matched and matched not in ref_to_vcf:
                ref_to_vcf[matched] = vc

        wanted_ref = [c for c in (y_ref, mt_ref) if c and c in ref_to_vcf]
        if not wanted_ref:
            raise WGSExtractError(
                f"{input_path} has no Y or mitochondrial contigs (chrY/Y, chrM/MT) "
                "matching the reference genome."
            )

        samples = list_samples(prepared_vcf)
        sample = samples[0] if samples else "SAMPLE"
        format_tags = detect_format_tags(prepared_vcf)
        stats = GvcfToFastaStats()

        from wgsextract_cli.core.par_regions import y_par_mask_intervals_0based

        selected_data: list[tuple[str, str, str, list[tuple[int, str]]]] = []
        ref_code = input_stem(ref_fasta)
        for ref_chrom in wanted_ref:
            vcf_chrom = ref_to_vcf[ref_chrom]
            _name, ref_bytes = fetch_reference_region(ref_fasta, ref_chrom)
            records = query_vcf_records(
                prepared_vcf,
                sample,
                format_tags,
                region=format_bcftools_region(vcf_chrom),
            )
            y_masks = (
                y_par_mask_intervals_0based(
                    len(ref_bytes),
                    contig_lengths=ref_lengths,
                    reference_code=ref_code,
                )
                if ref_chrom == y_ref
                else None
            )
            buf, ins_map = _apply_records_to_contig(
                ref_chrom,
                ref_bytes,
                records,
                region_start0=0,
                uncalled="N",
                include_filtered=False,
                min_dp=0,
                min_gq=0,
                mask_intervals=y_masks,
                stats=stats,
                haploid_intervals=[(0, len(ref_bytes))],
            )
            raw_seq = buf.decode("ascii")
            if ref_chrom == y_ref and not any(ch not in ("N", "n") for ch in raw_seq):
                logging.info(
                    "Omitting %s from yFull cFASTA because it has no called bases.",
                    ref_chrom,
                )
                continue
            hap_seq = _haploidize_cfasta_seq(raw_seq)
            hap_ins: list[tuple[int, str]] = []
            seq_chars: list[str] | None = None
            for pos1, (ins_seq, _alleles_meta, _anchor_meta) in sorted(ins_map.items()):
                ins1, _ins2 = decode_insertion_seq(ins_seq)
                if ins1:
                    hap_ins.append((pos1, ins1))
                elif 1 <= pos1 <= len(hap_seq):
                    if seq_chars is None:
                        seq_chars = list(hap_seq)
                    seq_chars[pos1 - 1] = strip_insertion_flag(seq_chars[pos1 - 1])
            if seq_chars is not None:
                hap_seq = "".join(seq_chars)
            md5 = hashlib.md5(ref_bytes).hexdigest()
            selected_data.append((ref_chrom, md5, hap_seq, hap_ins))

        if not selected_data:
            raise WGSExtractError(
                f"{input_path} has no called Y or mitochondrial sequence to export for yFull."
            )

        included_names = [name for name, _md5, _seq, _ins in selected_data]
        has_y = y_ref in included_names
        has_mt = mt_ref in included_names
        tag = "Y_MT" if (has_y and has_mt) else "Y" if has_y else "MT"
        md5s = {name: md5 for name, md5, _, _ in selected_data}
        t2t_tag = (
            "_T2T"
            if t2t and is_t2t_y_mt({**ref_lengths, **vcf_lengths}, header, md5s=md5s)
            else ""
        )
        out_cfa = out_dir / f"{_strip_raw_suffixes(input_path)}_{tag}{t2t_tag}.cfa.gz"

        logging.info(
            "Writing coordinate-accurate haploid %s consensus FASTA from gVCF into %s...",
            ", ".join(included_names),
            out_cfa,
        )
        staged_cfa = stage_path / out_cfa.name
        base_meta = default_fasta_metadata(
            sample,
            input_stem(ref_fasta),
            extra={"assembly_type": "haploid", "ploidy": "haploid", "uncalled": "N"},
        )
        all_insertions: list[tuple[str, int, str]] = []
        with _bgzip_text_writer(staged_cfa, threads) as text_out:
            for idx, (chrom, md5, hap_seq, hap_ins) in enumerate(selected_data):
                header_line = format_ref_header(
                    chrom,
                    len(hap_seq),
                    md5,
                    metadata=base_meta if idx == 0 else None,
                )
                text_out.write(header_line + "\n")
                write_wrapped_sequence(text_out, hap_seq)
                for pos1, ins1 in hap_ins:
                    all_insertions.append((chrom, pos1, ins1))
            for chrom, pos1, ins1 in all_insertions:
                text_out.write(format_insertion_header(chrom, pos1, len(ins1)) + "\n")
                write_wrapped_sequence(text_out, ins1)
        run_command(["samtools", "faidx", str(staged_cfa)], capture_output=True)
        staged_fai = Path(f"{staged_cfa}.fai")
        staged_gzi = Path(f"{staged_cfa}.gzi")
        publish_map: dict[Path, Path] = {staged_cfa: out_cfa}
        if staged_fai.is_file():
            publish_map[staged_fai] = Path(f"{out_cfa}.fai")
        if staged_gzi.is_file():
            publish_map[staged_gzi] = Path(f"{out_cfa}.gzi")
        publish_output_set(publish_map)

    current_result().add_output(out_cfa, "y_mt_cfasta")
