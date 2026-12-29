import logging
import os
import subprocess
import tempfile
from itertools import islice
from pathlib import Path
from typing import BinaryIO

from wgsextract_cli.api._runtime import checkpoint
from wgsextract_cli.api._specs.consensus import ConsensusApplyParams
from wgsextract_cli.commands.vcf.inputs import require_vcf_input, vcf_input_handler
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.chromosomes import match_chromosome_name
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.messages import LOG_MESSAGES
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.process_registry import terminate_trees
from wgsextract_cli.core.raw.reader import FaiEntry, parse_fai
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.ref_library.resolver import (
    ReferenceLibrary,
    header_contig_lengths,
)
from wgsextract_cli.core.resource_policy import (
    bcftools_thread_args,
    split_pipeline_threads,
)
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import (
    WGSExtractError,
    get_resource_threads,
    popen,
    run_command,
    run_pipeline,
)
from wgsextract_cli.core.variant_files import (
    check_header_build,
    chromosome_rename_mapping,
    ensure_vcf_prepared,
    vcf_index_chromosomes,
    verify_paths_exist,
)
from wgsextract_cli.core.vcf_input import is_gvcf
from wgsextract_cli.core.vcf_samples import (
    list_samples,
    sample_file_args,
    vcf_sample_index,
)

# --haplotype choice -> bcftools consensus genotype option.
HAPLOTYPE_OPTIONS = {
    "iupac": ["--iupac-codes"],
    "alt": ["--haplotype", "A"],
    "1": ["--haplotype", "1"],
    "2": ["--haplotype", "2"],
}
_PASSING = 'FILTER="PASS" || FILTER="."'
_IUPAC_BASES = {
    "R": "AG",
    "Y": "CT",
    "S": "CG",
    "W": "AT",
    "K": "GT",
    "M": "AC",
    "B": "CGT",
    "D": "AGT",
    "H": "ACT",
    "V": "ACG",
}


def _reference_lengths(ref: str) -> dict[str, int]:
    fai = ref + ".fai"
    if not Path(fai).is_file():
        from wgsextract_cli.core.fasta_index import build_fasta_indexes

        build_fasta_indexes(ref)
    with open(fai, encoding="utf-8") as f:
        rows = (line.split("\t", 2) for line in f if line.strip())
        return {name: int(length) for name, length, _ in rows}


def _reference_region(region: str, lengths: dict[str, int]) -> str:
    """Rewrite a region's contig (e.g. 21 or MT) to the reference's naming and
    its span to an explicit ``beg-end`` without thousands separators, the one
    form samtools faidx, bcftools --regions and FASTA headers all agree on."""
    from wgsextract_cli.core.region_selection import normalized_region

    try:
        return normalized_region(region, lengths)
    except ValueError as exc:
        raise WGSExtractError(f"Invalid region: {exc}") from exc


def _prepare_vcf(
    vcf: str,
    lengths: dict[str, int],
    region: str | None,
    sample: str | None,
    gvcf: bool,
    threads: str,
    workdir: str,
) -> str:
    """One streaming pass that subsets to the region/sample, drops contigs the
    reference lacks, trims unused ALT alleles and renames contigs to the
    reference's naming, as needed.

    Trimming turns gVCF reference blocks (ALT ``<NON_REF>``/``<*>``) into ALT
    ``.``, the only form ``bcftools consensus`` accepts, and drops the unused
    symbolic allele from variant records.
    """
    header = get_bam_header(vcf)
    vcf_contigs = vcf_index_chromosomes(vcf)
    declared = header_contig_lengths(header)
    contigs = list(lengths)
    mapping = chromosome_rename_mapping(
        vcf_contigs,
        contigs,
        source_lengths=declared,
        target_lengths=lengths,
    )
    renames = dict(mapping)
    declared_only = {
        chrom: alias
        for chrom in declared.keys() - set(vcf_contigs)
        if (alias := match_chromosome_name(chrom, lengths))
    }
    check_header_build(header, lengths, "--ref", renames=renames | declared_only)
    sources: dict[str, str] = {}
    for chrom in vcf_contigs:
        target = renames.get(chrom, chrom)
        if target in lengths:
            if target in sources:
                raise WGSExtractError(
                    f"VCF contig aliases {sources[target]} and {chrom} both map to {target}."
                )
            sources[target] = chrom

    view = ["bcftools", "view"]
    if region:
        from wgsextract_cli.core.region_selection import (
            format_region,
            region_coordinates,
        )

        contig, start, end = (
            (region, 1, None) if region in contigs else region_coordinates(region)
        )
        vcf_contig = sources.get(contig, contig)
        view += ["--regions", format_region(vcf_contig, start, end, brace_contigs=True)]
    else:
        shared = [
            chrom for chrom in vcf_contigs if renames.get(chrom, chrom) in lengths
        ]
        if not shared:
            raise WGSExtractError("None of the VCF's contigs are in the reference.")
        if len(shared) < len(vcf_contigs):
            skipped = sorted(set(vcf_contigs) - set(shared))
            warn(
                "contigs_skipped",
                f"Skipping {len(skipped)} VCF contig(s) not in the reference: "
                + ", ".join(skipped[:10])
                + (" ..." if len(skipped) > 10 else ""),
                count=len(skipped),
            )
            # A file, as names like HLA-A*01:01:01:01 break comma region lists.
            regions_file = str(Path(workdir, "contigs.tsv"))
            with open(regions_file, "w", encoding="utf-8", newline="\n") as f:
                f.write("".join(f"{c}\t1\t{2**31 - 1}\n" for c in shared))
            view += ["--regions-file", regions_file]
    if not (
        mapping or gvcf or sample or "--regions" in view or "--regions-file" in view
    ):
        return vcf
    if sample:
        view += sample_file_args(workdir, sample)
    if gvcf:
        view.append("--trim-alt-alleles")
    prepared = str(Path(workdir, "prepared.bcf"))
    if mapping:
        view_t, rename_t = split_pipeline_threads(threads, (1, 3))
        map_file = str(Path(workdir, "contigs.txt"))
        with open(map_file, "w", encoding="utf-8", newline="\n") as f:
            f.write("".join(f"{src} {dst}\n" for src, dst in mapping))
        rename = [
            "bcftools",
            "annotate",
            "--rename-chrs",
            map_file,
            *bcftools_thread_args(rename_t),
            "-Ob",
            "-o",
            prepared,
            "--write-index",
            "-",
        ]
        stages = [view + [*bcftools_thread_args(view_t), "-Ou", vcf], rename]
    else:
        stages = [
            view
            + [
                *bcftools_thread_args(threads),
                "-Ob",
                "-o",
                prepared,
                "--write-index",
                vcf,
            ]
        ]
    logging.info("Preparing VCF records for consensus...")
    run_pipeline(stages, description="VCF preparation")
    return prepared


def _fixed_ref_record(line: str, fasta_ref: str) -> str | None:
    """Restore compatible FASTA ambiguities only for consensus's exact REF check."""
    fields = line.rstrip("\n").split("\t")
    old = fields[3].upper()
    new = fasta_ref.upper()
    if old == new or len(old) != len(new):
        return None
    if any(
        o not in ("N", f) and o not in _IUPAC_BASES.get(f, "")
        for o, f in zip(old, new, strict=True)
    ):
        return None
    fields[3] = fasta_ref
    fields[4] = ",".join(
        fasta_ref[0] + alt[1:] if old[0] == "N" and alt[:1].upper() == "N" else alt
        for alt in fields[4].split(",")
    )
    return "\t".join(fields) + "\n"


_FAIDX_BATCH_SIZE = 65_536


def _fai_read_slice(fh: BinaryIO, entry: FaiEntry, start1: int, length: int) -> str:
    start0 = start1 - 1
    end0 = min(entry.length, start0 + length)
    if start0 < 0 or end0 <= start0:
        return ""
    b0 = entry.byte_offset(start0)
    b1 = entry.byte_offset(end0 - 1) + 1
    fh.seek(b0)
    return fh.read(b1 - b0).replace(b"\r", b"").replace(b"\n", b"").decode("ascii")


def _match_ambiguous_ref_bases(vcf: str, ref: str, threads: str, workdir: str) -> str:
    """Temporarily match compatible REF ambiguities without changing called ALTs.

    Callers write ``N`` where the reference has an ambiguity code (e.g. ``R``
    at hs38 chr7:154575459), but ``bcftools consensus`` requires an exact REF
    match. Normalized indels can instead contain a compatible concrete base
    (R -> A), so also check indels. Reads plain FASTA directly through its
    ``.fai`` index (or large ``samtools faidx -r`` batches for BGZF) and only
    rewrites the specific positions that need an ambiguity fix.
    """
    candidates = '(REF~"[^ACGTacgt]" || TYPE="indel") && ALT!="."'
    fai_path = Path(ref + ".fai")
    fai: dict[str, FaiEntry] | None = (
        parse_fai(fai_path) if fai_path.is_file() and not is_bgzf(ref) else None
    )
    fixed_by_pos: dict[tuple[str, int], dict[str, str]] = {}
    regions_file = Path(workdir, "candidate_regions.txt")
    cmd = [
        "bcftools",
        "view",
        *bcftools_thread_args(threads),
        "-H",
        "--include",
        candidates,
        vcf,
    ]
    with tempfile.TemporaryFile() as err:
        proc = popen(cmd, stdout=subprocess.PIPE, stderr=err, text=True)
        assert proc.stdout is not None
        try:
            if fai is not None:
                with open(ref, "rb") as ref_fh:
                    for line in proc.stdout:
                        chrom, pos_s, _, ref_allele = line.split("\t", 4)[:4]
                        entry = fai.get(chrom)
                        if entry is None:
                            continue
                        pos = int(pos_s)
                        seq = _fai_read_slice(ref_fh, entry, pos, len(ref_allele))
                        fix = _fixed_ref_record(line, seq)
                        if fix is not None:
                            fixed_by_pos.setdefault((chrom, pos), {})[line] = fix
            else:
                while batch := list(islice(proc.stdout, _FAIDX_BATCH_SIZE)):
                    regions = []
                    for line in batch:
                        chrom, pos_s, _, ref_allele = line.split("\t", 4)[:4]
                        regions.append(
                            f"{{{chrom}}}:{pos_s}-{int(pos_s) + len(ref_allele) - 1}\n"
                        )
                    regions_file.write_text(
                        "".join(regions), encoding="utf-8", newline="\n"
                    )
                    fasta = run_command(
                        ["samtools", "faidx", "-r", str(regions_file), ref],
                        capture_output=True,
                    )
                    bases = [
                        "".join(s.splitlines()[1:]) for s in fasta.stdout.split(">")[1:]
                    ]
                    for line, seq in zip(batch, bases, strict=True):
                        fix = _fixed_ref_record(line, seq)
                        if fix is not None:
                            chrom, pos_s = line.split("\t", 2)[:2]
                            fixed_by_pos.setdefault((chrom, int(pos_s)), {})[line] = fix
        except BaseException:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            raise
        if proc.wait() != 0:
            err.seek(0)
            detail = err.read().decode(errors="replace").strip()[-2000:]
            raise WGSExtractError(
                f"Scanning ambiguous reference sites failed: {detail}"
            )
    if not fixed_by_pos:
        return vcf
    fixed_count = sum(len(entries) for entries in fixed_by_pos.values())
    logging.info("Matching FASTA ambiguity codes at %d site(s).", fixed_count)
    fixed_regions = Path(workdir, "fixed_regions.tsv")
    fixed_regions.write_text(
        "".join(f"{chrom}\t{pos}\t{pos}\n" for chrom, pos in fixed_by_pos),
        encoding="utf-8",
        newline="\n",
    )
    header = run_command(["bcftools", "view", "-h", vcf], capture_output=True).stdout
    # Stream with -T (matching the complementary -T ^fixed_regions pass below)
    # so a stale or mismatched sidecar index can never omit records.
    at_fixed = run_command(
        [
            "bcftools",
            "view",
            *bcftools_thread_args(threads),
            "-H",
            "-T",
            str(fixed_regions),
            "--targets-overlap",
            "0",
            vcf,
        ],
        capture_output=True,
    ).stdout
    fixed_vcf = str(Path(workdir, "ambiguous.vcf"))
    with open(fixed_vcf, "w", encoding="utf-8", newline="\n") as dest:
        dest.write(header)
        for line in at_fixed.splitlines(keepends=True):
            chrom, pos_s = line.split("\t", 2)[:2]
            replacements = fixed_by_pos.get((chrom, int(pos_s)))
            dest.write(replacements.get(line, line) if replacements else line)
    fixed_bcf = str(Path(workdir, "ambiguous.bcf"))
    rest = str(Path(workdir, "unambiguous.bcf"))
    out = str(Path(workdir, "prepared_fixed.bcf"))
    write = [*bcftools_thread_args(threads), "-Ob", "--write-index", "-o"]
    for cmd in (
        ["bcftools", "view", *write, fixed_bcf, fixed_vcf],
        [
            "bcftools",
            "view",
            "-T",
            f"^{fixed_regions}",
            "--targets-overlap",
            "0",
            *write,
            rest,
            vcf,
        ],
        ["bcftools", "concat", "--allow-overlaps", *write, out, rest, fixed_bcf],
    ):
        run_command(cmd, capture_output=True)
    return out


def _region_bounds(region: str, lengths: dict[str, int]) -> tuple[str, int, int]:
    from wgsextract_cli.core.region_selection import literal_region

    return literal_region(region, lengths)


def write_uncalled_mask(
    vcf: str,
    lengths: dict[str, int],
    out_bed: str,
    region: str | None = None,
    include: str | None = None,
) -> None:
    """BED of reference positions no (included) VCF record covers.

    Used instead of ``bcftools consensus --absent``, which is quadratic in the
    length of uncalled stretches and stalls for hours on centromeres.
    """
    if region:
        contig, lo, hi = _region_bounds(region, lengths)
        bounds = {contig: (lo, hi)}
    else:
        bounds = {name: (0, length) for name, length in lengths.items()}
    cmd = ["bcftools", "query", "-f", "%CHROM\t%POS0\t%END\n"]
    if region:
        from wgsextract_cli.core.region_selection import format_region

        cmd += [
            "--regions", format_region(contig, lo + 1, hi, brace_contigs=True),
            "--regions-overlap", "1",
        ]  # fmt: skip
    cmd += (["--include", include] if include else []) + [vcf]

    seen: set[str] = set()
    with (
        tempfile.TemporaryFile() as err,
        open(out_bed, "w", encoding="utf-8", newline="\n") as bed,
    ):

        def gap(chrom: str, beg: int, end: int) -> None:
            lo, hi = bounds[chrom]
            beg, end = max(beg, lo), min(end, hi)
            if beg < end:
                bed.write(f"{chrom}\t{beg}\t{end}\n")

        proc = popen(cmd, stdout=subprocess.PIPE, stderr=err, text=True)
        assert proc.stdout is not None
        try:
            chrom, covered = "", 0
            for line in proc.stdout:
                name, beg, end = line.split("\t")
                if name != chrom:
                    if chrom in bounds:
                        gap(chrom, covered, bounds[chrom][1])
                    chrom, covered = name, bounds.get(name, (0, 0))[0]
                    seen.add(name)
                if chrom in bounds:
                    gap(chrom, covered, int(beg))
                    covered = max(covered, int(end))
            if chrom in bounds:
                gap(chrom, covered, bounds[chrom][1])
        except BaseException:
            terminate_trees([proc])
            proc.wait()
            raise
        finally:
            proc.stdout.close()
        if proc.wait() != 0:
            err.seek(0)
            raise WGSExtractError(
                "Listing called positions failed: "
                + err.read().decode(errors="replace").strip()[-2000:]
            )
        # Contigs with no records at all are wholly uncalled.
        for name, (lo, hi) in bounds.items():
            if name not in seen and lo < hi:
                bed.write(f"{name}\t{lo}\t{hi}\n")


def run_to_fasta(params: ConsensusApplyParams) -> None:
    tools = ["bcftools", "samtools", "bgzip", "tabix"]
    verify_dependencies(tools)
    log_dependency_info(tools)

    input_vcf = require_vcf_input(params)
    verify_paths_exist({"--input": input_vcf})
    mask = os.fspath(params.mask) if params.mask else None
    if mask:
        verify_paths_exist({"--mask": mask})
    threads = get_resource_threads(params.threads)
    outdir = os.fspath(params.outdir or absolute_path(input_vcf).parent)
    Path(outdir).mkdir(parents=True, exist_ok=True)

    ref = ReferenceLibrary(params.ref, None, input_path=input_vcf).fasta
    if not ref or not Path(ref).is_file():
        from wgsextract_cli.core.ref_library.needs import missing_reference_error

        raise missing_reference_error(
            "consensus generation",
            input_path=input_vcf,
            ref=params.ref,
        )
    verify_paths_exist({"--ref": ref})

    stem = input_stem(input_vcf)
    out_fasta = Path(outdir, f"{stem}_consensus.fa.gz")
    out_chain = Path(outdir, f"{stem}_consensus.chain") if params.chain else None
    source = input_vcf
    input_vcf = ensure_vcf_prepared(source)
    samples = list_samples(input_vcf)
    sample = samples[vcf_sample_index(samples, params.sample, path=source)]

    gvcf = is_gvcf(input_vcf)
    uncalled = params.uncalled
    if uncalled == "auto":
        uncalled = "n" if gvcf else "ref"
        logging.info(
            "Uncalled positions will be %s (%s).",
            "masked with N" if uncalled == "n" else "left as the reference base",
            "gVCF input" if uncalled == "n" else "variant-only VCF input",
        )

    lengths = _reference_lengths(ref)
    region = _reference_region(params.region, lengths) if params.region else None
    include = None if params.include_filtered else _PASSING
    consensus_cmd = ["bcftools", "consensus", *HAPLOTYPE_OPTIONS[params.haplotype]]
    if uncalled == "n":
        consensus_cmd += ["--missing", "N"]
    if mask:
        consensus_cmd += ["--mask", mask]
    logging.info(
        LOG_MESSAGES["generating_consensus"].format(output=out_fasta)
        + (f" (region {region})" if region else "")
    )
    try:
        with tempfile.TemporaryDirectory(
            dir=outdir, prefix=".wgse_publish_", ignore_cleanup_errors=True
        ) as staging:
            fasta = Path(staging, "consensus.fa.gz")
            outputs = {
                Path(f"{fasta}{ext}"): Path(f"{out_fasta}{ext}")
                for ext in (".fai", ".gzi")
            }
            if out_chain:
                chain = Path(staging, "consensus.chain")
                consensus_cmd += ["--chain", str(chain)]
                outputs[chain] = out_chain
            outputs[fasta] = out_fasta
            with tempfile.TemporaryDirectory(
                dir=scratch_parent(outdir), prefix=".wgse_consensus_"
            ) as w:
                vcf = _prepare_vcf(
                    input_vcf,
                    lengths,
                    region,
                    sample if len(samples) > 1 else None,
                    gvcf,
                    threads,
                    w,
                )
                vcf = _match_ambiguous_ref_bases(vcf, ref, threads, w)
                if uncalled == "n":
                    uncalled_bed = str(Path(w, "uncalled.bed"))
                    logging.info("Finding positions the VCF does not cover...")
                    write_uncalled_mask(vcf, lengths, uncalled_bed, region, include)
                    consensus_cmd += ["--mask", uncalled_bed]
                consensus_include = include
                if params.haplotype == "iupac":
                    # IUPAC codes can't express a heterozygous indel, which
                    # bcftools would apply in full; apply homozygous indels only.
                    het_indel = '(TYPE!~"indel" || GT[0]!="het")'
                    consensus_include = (
                        f"({include}) && {het_indel}" if include else het_indel
                    )
                if consensus_include:
                    consensus_cmd += ["--include", consensus_include]
                stages = [consensus_cmd + ["--fasta-ref", ref, vcf]]
                if region:
                    stages = [
                        ["samtools", "faidx", ref, region],
                        consensus_cmd + ["--fasta-ref", "-", vcf],
                    ]
                stages.append(["bgzip", "--threads", threads, "-c"])
                with fasta.open("wb") as f:
                    run_pipeline(stages, stdout=f, description="Consensus generation")
            run_command(["samtools", "faidx", str(fasta)], capture_output=True)
            publish_output_set(outputs, checkpoint=checkpoint)
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        raise WGSExtractError(f"Consensus generation failed: {e}") from e

    logging.info(f"Consensus FASTA written to {out_fasta}")
    result = current_result()
    result.set_reference(ref)
    result.add_output(out_fasta, "consensus_fasta")
    result.add_metrics(sample=sample, haplotype=params.haplotype, uncalled=uncalled)
    if out_chain:
        logging.info(f"Liftover chain (reference -> consensus) written to {out_chain}")
        result.add_output(out_chain, "liftover_chain", kind="chain")


cmd_to_fasta = vcf_input_handler(ConsensusApplyParams, run_to_fasta)
