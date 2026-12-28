"""``lineage y-private``: candidate private (novel) Y SNVs.

A candidate is a called chrY SNV inside the bundled Poz callable mask whose
alleles no installed marker set lists (the YBrowse snapshot on GRCh38; the
YFull YTree positions on GRCh38 and T2T), and which passes strict gates. It is
a candidate to confirm, not a proven private SNP: sequencing and mapping
errors pass such filters too.
"""

import csv
import re
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.lineage import YPrivateParams
from wgsextract_cli.commands.reads._poz import poz_intervals, y_build
from wgsextract_cli.core.alignment.metadata import get_bam_header, read_group_samples
from wgsextract_cli.core.builds import resolve_build
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.genotype_qc import CHR_Y, warn_low_depth
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.raw.reader import ConsensusFastaReader, is_cfasta_path
from wgsextract_cli.core.ref_library.assets import (
    input_stem,
    read_fai_lengths,
    resolve_reference_library,
)
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.ref_library.resolver import library_roots
from wgsextract_cli.core.results import current_result, human_output, warn
from wgsextract_cli.core.space_free_paths import restore_paths
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    run_command,
    run_pipeline,
)
from wgsextract_cli.core.variant_files import publish_indexed_vcf, verify_paths_exist
from wgsextract_cli.core.vcf_samples import (
    header_samples,
    sample_file_args,
    vcf_sample_index,
)
from wgsextract_cli.core.working_copies import (
    min_max_regions,
    working_alignment_slice,
)
from wgsextract_cli.core.y_contigs import primary_y
from wgsextract_cli.core.y_lineage_gate import (
    check_y_lineage,
    resolve_y_lineage_reference,
)

from .cfasta_yprivate import (
    ensure_cfasta_reference_indexes,
    resolve_cfasta_y_reference,
    select_cfasta_y_calls,
)

VCF_SUFFIXES = (".vcf", ".vcf.gz", ".bcf")
EXCESS_CANDIDATES = 50
"""More candidates than this in the ~11.6 Mb mask suggests a problem: a male
line usually has a few to a few dozen SNPs below its youngest named branch."""
BUILD_NAMES = {"hg38": "GRCh38", "t2t": "T2T-CHM13v2.0"}
DEFINITION = (
    "Candidate private (novel) Y SNVs: called SNVs whose alleles are in no "
    "installed marker set, inside the callable mask, passing every filter. "
    "Candidates to confirm (for example by Sanger sequencing or a second "
    "test), not proven private SNPs."
)
MASK = {
    "name": "CombBED/McDonald/Poznik union (bundled Poz regions)",
    "scope": "chrY regions used for phylogenetic and dating analyses: mostly "
    "unique X-degenerate sequence. It leaves out both pseudoautosomal regions "
    "(PAR1, PAR2) and the Yq12 heterochromatin, and most ampliconic, "
    "palindromic and other low-mappability sequence; calls outside it are not "
    "made. Per-site structural classes are not labelled.",
}
_BASES = frozenset("ACGT")
_COLUMNS = ("chrom", "pos", "ref", "alt", "qual", "depth", "alt_reads", "af", "note")
OTHER_ALLELE = "known site, other allele"


@dataclass(frozen=True)
class _Call:
    """One called ALT allele; ``depth`` counts the reads of every allele at the
    site, so competing ALT alleles lower the allele fraction."""

    chrom: str
    pos: int
    ref: str
    alt: str
    qual: float | None
    filter: str
    alt_reads: int | None
    depth: int | None
    line: str
    record: int
    alt_index: int

    @property
    def af(self) -> float:
        if not self.depth or self.alt_reads is None:
            return 0.0
        return self.alt_reads / self.depth


def _y_contig(names: list[str], *, vcf: str | None = None) -> str:
    found = primary_y(names)
    if found is None and vcf is not None:
        names = _vcf_y_names(vcf)
        found = primary_y(names)
    if found is None or primary_y([name for name in names if name != found]):
        raise WGSExtractError(
            "The input must name exactly one primary Y contig "
            "(chrY, Y or its RefSeq/GenBank accession)."
        )
    return found


def _vcf_header(path: str) -> str:
    return run_command(["bcftools", "view", "-h", path], capture_output=True).stdout


def _vcf_y_names(path: str) -> list[str]:
    """chrY or Y, from the records of a VCF whose header lists no contigs."""
    return run_command(
        ["bcftools", "query", "-t", "chrY,Y", "-f", "%CHROM\n", path],
        capture_output=True,
    ).stdout.splitlines()


def _resolve_build(
    contigs: dict[str, int],
    chr_y: str,
    override: str | None,
    *,
    header: str | None = None,
    metadata_build: str | None = None,
) -> str:
    known = y_build(contigs, chr_y) if chr_y in contigs else None
    if chr_y in contigs and known is None:
        raise UsageError(
            f"Unknown or inconsistent Y assembly ({chr_y} length "
            f"{contigs[chr_y]:,}); lineage y-private supports GRCh38 and "
            "T2T-CHM13v2.0."
        )
    build = resolve_build(
        override,
        contigs if known is None else None,
        header=header if known is None else None,
        detected=known,
        metadata_build=metadata_build if known is None else None,
        source=f"the input ({chr_y})",
        require=True,
    )
    assert build is not None
    if build not in BUILD_NAMES:
        raise UsageError(
            "lineage y-private supports GRCh38 (primary) and T2T-CHM13v2.0; "
            "GRCh37/hg19 has no installed marker set or callable mask here. "
            "Realign to GRCh38 or T2T first (wgsextract reads realign)."
        )
    return build


def _marker_library(ref: Path | None, build: str) -> Path:
    """The library holding the build's marker sets: the one ``--ref`` names (or
    holds its FASTA), else the configured one, else where downloads go. GRCh38
    needs the YBrowse snapshot, which is never downloaded; T2T the YFull module."""
    from wgsextract_cli.ydna.yleaf_native.trees import module_root

    def holds(folder: str) -> bool:
        if build == "hg38":
            return Path(folder, "ybrowse", "hg38", "current.json").is_file()
        return module_root("yfull", "positions", Path(folder)).is_dir()

    roots = library_roots(ref)
    folders = [roots.beside_fasta, roots.root, resolve_reference_library()]
    found = next((f for f in folders if f and holds(f)), None)
    return Path(resolve_reference_library(found or roots.root))


def _ybrowse_set(library: Path) -> tuple[Path, dict[str, Any]]:
    from wgsextract_cli.core.dataless_io import OnlineOnlyError
    from wgsextract_cli.core.ybrowse import installed_snapshot

    try:
        directory, manifest = installed_snapshot(library)
    except OnlineOnlyError:
        raise
    except WGSExtractError as error:
        raise WGSExtractError(
            "lineage y-private on GRCh38 needs the YBrowse SNP snapshot as its "
            f"known-marker set. {error}"
        ) from error
    record = {
        "name": "YBrowse SNP snapshot",
        "assembly": "GRCh38",
        "snapshot_sha256": manifest["source_sha256"],
        "snp_alleles": manifest["snp_alleles"],
        "attribution": manifest["attribution"],
    }
    return directory / "sites.vcf.gz", record


def _yfull_set(build: str, library: Path) -> tuple[Path, dict[str, Any]]:
    from wgsextract_cli.ydna.yleaf_native.trees import ensure_module, tree_metadata

    meta = tree_metadata("yfull")
    root = ensure_module("yfull", "positions", library)
    record = {
        "name": f"{meta['name']} positions",
        "version": meta["version"],
        "assembly": BUILD_NAMES[build],
        "license": meta["modules"]["positions"]["license"],
    }
    return root / meta["positions"].format(build=build), record


def _call_alignment(
    params: YPrivateParams, alignment: str, ref: str, bed: Path, out: Path, work: Path
) -> None:
    """Haploid SNV calls inside the mask; MAPQ and base quality gate the reads.
    ``-A`` keeps ungenotyped ALT alleles, so their reads stay in FORMAT/AD."""
    run_pipeline(
        [
            [
                "bcftools",
                "mpileup",
                "-Ou",
                "-f",
                ref,
                "-R",
                str(bed),
                "-q",
                str(params.min_mapq),
                "-Q",
                str(params.base_quality),
                "-a",
                "FORMAT/AD,FORMAT/DP",
                alignment,
            ],
            [
                "bcftools",
                "call",
                "-m",
                "-A",
                "-v",
                "-V",
                "indels",
                "--ploidy",
                "1",
                "-Ov",
                "-o",
                str(out),
            ],
        ],  # fmt: skip
        description="Haploid chrY SNV calling in the callable mask",
        stderr_dir=work,
    )


def _select_vcf(vcf: str, bed: Path, out: Path, sample: str) -> None:
    """The VCF's SNV records in the mask, unsplit: AD keeps every allele."""
    indexed = any(Path(vcf + ext).exists() for ext in (".tbi", ".csi"))
    region = "-R" if indexed else "-T"
    run_command(
        [
            "bcftools",
            "view",
            region,
            str(bed),
            *sample_file_args(out.parent, sample),
            "-v",
            "snps",
            "-Ov",
            "-o",
            str(out),
            vcf,
        ]  # fmt: skip
    )


def _number(text: str) -> int | None:
    return int(text) if text.isdigit() else None


def _read_calls(path: Path) -> tuple[list[str], list[_Call]]:
    """Header lines and each SNV ALT allele the sample's GT carries."""
    header: list[str] = []
    calls: list[_Call] = []
    with path.open(encoding="utf-8") as stream:
        for record, line in enumerate(stream):
            if line.startswith("#"):
                if line.startswith("#CHROM") and len(line.split("\t")) != 10:
                    raise WGSExtractError(
                        "lineage y-private needs one sample's calls; the calls "
                        f"have {len(line.split(chr(9))) - 9} samples."
                    )
                header.append(line)
                continue
            cols = line.rstrip("\n").split("\t")
            ref, alts = cols[3].upper(), cols[4].upper().split(",")
            fields = dict(zip(cols[8].split(":"), cols[9].split(":"), strict=False))
            depths = [_number(d) for d in fields.get("AD", ".").split(",")]
            complete = len(depths) == len(alts) + 1 and None not in depths
            total = sum(d for d in depths if d is not None) if complete else None
            qual = None if cols[5] == "." else float(cols[5])
            called = {
                a for a in re.split(r"[/|]", fields.get("GT", ".")) if a.isdigit()
            }
            for index in sorted(int(a) for a in called if a != "0"):
                if index > len(alts) or ref not in _BASES:
                    continue
                alt = alts[index - 1]
                if alt not in _BASES:
                    continue
                calls.append(
                    _Call(
                        chrom=cols[0],
                        pos=int(cols[1]),
                        ref=ref,
                        alt=alt,
                        qual=qual,
                        filter=cols[6],
                        alt_reads=depths[index] if index < len(depths) else None,
                        depth=total,
                        line=line,
                        record=record,
                        alt_index=index,
                    )
                )
    return header, calls


def _ybrowse_alleles(
    sites: Path, positions: set[int], work: Path
) -> dict[int, set[frozenset[str]]]:
    from wgsextract_cli.core.online_only import reference_read

    regions = work / "positions.tsv"
    regions.write_text(
        "".join(f"chrY\t{pos}\t{pos}\n" for pos in sorted(positions)),
        encoding="utf-8",
        newline="\n",
    )
    with reference_read(sites), reference_read(Path(f"{sites}.tbi")):
        rows = run_command(
            [
                "bcftools",
                "query",
                "-R",
                str(regions),
                "-f",
                "%POS\t%REF\t%ALT\n",
                sites,
            ],
            capture_output=True,
        ).stdout.splitlines()
    known: dict[int, set[frozenset[str]]] = {}
    for row in rows:
        pos, ref, alts = row.split("\t")
        for alt in alts.split(","):
            known.setdefault(int(pos), set()).add(frozenset((ref, alt)))
    return known


def _yfull_alleles(
    table: Path, positions: set[int], known: dict[int, set[frozenset[str]]]
) -> None:
    """Add the YFull marker alleles at ``positions`` (chr, name, hg, pos, mutation,
    ancestral, derived per row)."""
    with table.open(encoding="utf-8") as stream:
        for row in csv.reader(stream, delimiter="\t"):
            if len(row) >= 7 and row[3].isdigit() and int(row[3]) in positions:
                alleles = frozenset((row[5].upper(), row[6].upper()))
                known.setdefault(int(row[3]), set()).add(alleles)


def _failed_gate(
    call: _Call, params: YPrivateParams, *, skip_depth_gates: bool = False
) -> str | None:
    """The first filter a call fails, in the order the report lists them."""
    if call.filter not in (".", "PASS"):
        return "filter"
    if skip_depth_gates:
        return None
    if call.qual is None or call.qual < params.min_qual:
        return "qual"
    if call.alt_reads is None or call.alt_reads < params.min_alt_reads:
        return "alt_reads"
    if call.af < params.min_af:
        return "af"
    return None


def _write_report(
    path: Path, header: list[str], candidates: list[dict[str, Any]]
) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.writelines(f"# {line}\n" for line in header)
        stream.write("\t".join(_COLUMNS) + "\n")
        for row in candidates:
            stream.write(
                "\t".join("" if row[c] is None else str(row[c]) for c in _COLUMNS)
                + "\n"
            )


def _write_vcf(
    path: Path,
    header: list[str],
    accepted: dict[int, tuple[str, set[int]]],
    work: Path,
) -> None:
    """The candidate alleles alone: records are split, keeping the AD sum (the
    other alleles' reads go to REF, so AD gives the reported AF), and only the
    accepted ALT indices of each source record are kept."""
    plain = work / "candidates.vcf"
    ids: dict[int, str] = {}
    with plain.open("w", encoding="utf-8", newline="\n") as stream:
        stream.writelines(header[:-1])
        stream.write("##wgsextract_y_private=Candidate private Y SNVs; not confirmed\n")
        stream.write(header[-1])
        # Carry a unique row ID through splitting, even for overlapping records.
        for record, (line, _) in accepted.items():
            cols = line.split("\t", 3)
            ids[record], cols[2] = cols[2], str(record)
            stream.write("\t".join(cols))
    split = work / "candidates.split.vcf"
    has_ad = any(line.startswith("##FORMAT=<ID=AD,") for line in header)
    norm_cmd = ["bcftools", "norm", "-m", "-any"]
    if has_ad:
        norm_cmd += ["--keep-sum", "AD"]
    norm_cmd += ["-Ov", "-o", str(split), str(plain)]
    run_command(
        norm_cmd,
        capture_output=True,  # its split/joined summary is noise here
    )
    kept = work / "candidates.kept.vcf"
    split_counts: dict[int, int] = {}
    with (
        split.open(encoding="utf-8") as source,
        kept.open("w", encoding="utf-8", newline="\n") as stream,
    ):
        for line in source:
            if line.startswith("#"):
                stream.write(line)
                continue
            cols = line.split("\t", 5)
            record = int(cols[2])
            split_counts[record] = split_counts.get(record, 0) + 1
            if split_counts[record] in accepted[record][1]:
                cols[2] = ids[record]
                cols[3], cols[4] = cols[3].upper(), cols[4].upper()
                stream.write("\t".join(cols))
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".y-private-") as stage:
        staged = Path(stage, path.name)
        with staged.open("wb") as out:
            run_command(["bgzip", "-c", str(kept)], stdout=out)
        publish_indexed_vcf(staged, path)


def run_y_private(params: YPrivateParams) -> None:
    """``lineage y-private``."""
    input_file = str(params.input)
    verify_paths_exist({"--input": input_file})
    lower = input_file.lower()
    is_vcf = lower.endswith(VCF_SUFFIXES)
    is_cfasta = is_cfasta_path(input_file)
    if not is_vcf and params.sample is not None:
        raise UsageError("--sample requires VCF input.")
    if not is_vcf and not is_cfasta and not lower.endswith((".bam", ".cram")):
        raise WGSExtractError(
            "lineage y-private reads an indexed BAM or CRAM, a cFASTA, or a "
            "single-sample VCF/BCF with FORMAT/AD. Align FASTQ with "
            "`wgsextract reads align` first."
        )
    if not 0 < params.min_af <= 1:
        raise WGSExtractError("--min-af must be above 0 and at most 1.")
    lib = None if is_vcf else resolve_y_lineage_reference(params.input, params.ref)
    check_y_lineage(
        params.input,
        ref=lib.fasta if lib else None,
        force=params.force,
        outdir=params.outdir,
        sample=params.sample,
    )
    tools = [
        "bcftools",
        "bgzip",
        "tabix",
        *([] if is_vcf else ["samtools"]),
    ]
    verify_dependencies(tools)
    log_dependency_info(tools)

    outdir_arg = str(params.outdir) if params.outdir else None
    outdir = absolute_path(outdir_arg or str(Path(input_file).absolute().parent))
    result = current_result()
    ref: str | None = None
    sample = None
    input_header: str | None = None
    cfasta_build: str | None = None
    if is_vcf:
        header_text = _vcf_header(input_file)
        input_header = header_text
        samples = header_samples(header_text)
        sample = samples[vcf_sample_index(samples, params.sample, path=input_file)]
        if not re.search(r"^##FORMAT=<ID=AD,", header_text, re.MULTILINE):
            raise WGSExtractError(
                "The VCF has no FORMAT/AD, so the ALT read count and allele "
                "fraction filters can't be applied."
            )
        contigs = sequence_lengths(header_text)
        chr_y = _y_contig(list(contigs), vcf=input_file)
    elif is_cfasta:
        with ConsensusFastaReader(input_file) as reader:
            cfasta_build = reader.build
            if reader.contig_lengths:
                contigs = dict(reader.contig_lengths)
            else:
                contigs = {
                    h.name: int(h.modifiers["LN"])
                    if h.modifiers.get("LN", "").isdigit()
                    else len(seq)
                    for h, seq, _ins in reader.iter_contigs()
                }
        chr_y = _y_contig(list(contigs))
    else:
        bam_header = get_bam_header(input_file)
        input_header = bam_header
        read_groups = read_group_samples(bam_header)
        if len(read_groups) > 1:
            raise WGSExtractError(
                "lineage y-private needs one sample's reads; this alignment's "
                f"read groups name {len(read_groups)} ({', '.join(sorted(read_groups))})."
            )
        contigs = sequence_lengths(bam_header)
        chr_y = _y_contig(list(contigs))
    build = _resolve_build(
        contigs,
        chr_y,
        params.build,
        header=input_header,
        metadata_build=cfasta_build,
    )

    library = _marker_library(params.ref, build)
    marker_sets: list[dict[str, Any]] = []
    ybrowse_sites: Path | None = None
    if build == "hg38":
        ybrowse_sites, record = _ybrowse_set(library)
        marker_sets.append(record)
    yfull_table, record = _yfull_set(build, library)
    marker_sets.append(record)
    if ybrowse_sites is None:
        warn(
            "known_markers_partial",
            "On T2T only the YFull YTree positions are known markers (the "
            "YBrowse snapshot is GRCh38-only), so SNPs that YBrowse names but "
            "YFull's tree doesn't place can be reported as candidates.",
            build=build,
        )

    if not is_vcf:
        from wgsextract_cli.commands._extract_common import require_reference

        assert lib is not None
        lib.verify_fasta()
        resolved_ref = (
            resolve_cfasta_y_reference(lib.fasta, params.ref, input_file)
            if is_cfasta
            else lib.fasta
        )
        ref = require_reference(
            resolved_ref,
            "Y private-SNP calling",
            None if is_cfasta else input_file,
        )
        if is_cfasta:
            ensure_cfasta_reference_indexes(ref)
        ref_lengths = read_fai_lengths(ref)
        ref_y_len = ref_lengths.get(chr_y) or next(
            (v for k, v in ref_lengths.items() if primary_y([k])), None
        )
        if ref_y_len != contigs[chr_y]:
            raise WGSExtractError(
                f"The reference FASTA's {chr_y} doesn't match the input's "
                f"({contigs[chr_y]:,} bp); pass the FASTA it was aligned to."
            )
        if not is_cfasta:
            warn_low_depth(
                input_file,
                {CHR_Y},
                outdir=outdir_arg,
                ref=ref,
                min_depth=params.qc_min_depth,
            )
        result.set_reference(ref, build)

    if is_cfasta:
        warn(
            "y_private_cfasta_no_depth",
            "cFASTA inputs do not store per-site QUAL or FORMAT/AD read counts; "
            "quality, alt-read, and allele-fraction gates were not re-applied "
            "beyond the thresholds used when the cFASTA was created. Verify "
            "candidates against the source BAM/VCF.",
        )

    intervals = poz_intervals(build)
    mask_bases = sum(end - start for start, end in intervals)
    filters: dict[str, Any] = {
        "variant_types": "SNVs only (indels and MNPs are not reported)",
        "order": ["filter"] if is_cfasta else ["filter", "qual", "alt_reads", "af"],
        "filter": "FILTER is PASS or missing",
        "min_qual": None if is_cfasta else params.min_qual,
        "min_alt_reads": None if is_cfasta else params.min_alt_reads,
        "min_af": None if is_cfasta else params.min_af,
        "af": (
            "not available on cFASTA (pre-filtered at cFASTA creation)"
            if is_cfasta
            else "ALT reads over the reads of every allele in FORMAT/AD; a call "
            "missing any AD value fails"
        ),
        "min_mapq": None if (is_vcf or is_cfasta) else params.min_mapq,
        "base_quality": None if (is_vcf or is_cfasta) else params.base_quality,
        "mapping": (
            "as applied when the cFASTA was created (no per-site QUAL/AD)"
            if is_cfasta
            else "as applied by the VCF's caller (not re-checked)"
            if is_vcf
            else "reads below min_mapq and bases below base_quality are not counted"
        ),
    }

    result_dir = Path(outdir, "y_private")
    result_dir.mkdir(parents=True, exist_ok=True)
    stem = input_stem(input_file)
    report = result_dir / f"{stem}.y_private.tsv"
    candidate_vcf = result_dir / f"{stem}.y_private.vcf.gz"
    with tempfile.TemporaryDirectory(
        prefix=".y_private_", dir=scratch_parent(outdir)
    ) as temporary:
        work = Path(temporary)
        bed = work / "mask.bed"
        bed.write_text(
            "".join(f"{chr_y}\t{start}\t{end}\n" for start, end in intervals),
            encoding="utf-8",
            newline="\n",
        )
        calls_path = work / "calls.vcf"
        staged_reads = input_file
        if is_vcf:
            assert sample is not None
            _select_vcf(input_file, bed, calls_path, sample)
        elif is_cfasta:
            assert ref is not None
            select_cfasta_y_calls(input_file, ref, chr_y, intervals, calls_path)
        else:
            assert ref is not None
            slice_regions = (
                min_max_regions(
                    [
                        *((chr_y, start + 1) for start, _ in intervals),
                        *((chr_y, end) for _, end in intervals),
                    ],
                    padding=1000,
                    lengths=contigs,
                )
                if intervals
                else [chr_y]
            )
            with ExitStack() as copies:
                staged_reads = working_alignment_slice(
                    copies,
                    input_file,
                    slice_regions,
                    reference=ref,
                    access="sampled",
                    lengths=contigs,
                    disk=[
                        (str(work), 32 * 1024 * 1024),
                        (str(result_dir), 8 * 1024 * 1024),
                    ],
                    indexed=True,
                )
                _call_alignment(params, staged_reads, ref, bed, calls_path, work)
        header, calls = _read_calls(calls_path)
        if staged_reads != input_file and header:
            archive_path = str(absolute_path(input_file))
            meta = restore_paths(
                "".join(header[:-1]), {staged_reads: archive_path}, "##"
            ).splitlines(keepends=True)
            columns_line = header[-1]
            if columns_line.startswith("#CHROM\t"):
                cols = columns_line.rstrip("\r\n").split("\t")
                if len(cols) == 10 and cols[9] in {
                    staged_reads,
                    str(absolute_path(staged_reads)),
                }:
                    cols[9] = input_file
                    columns_line = "\t".join(cols) + "\n"
            header = [*meta, columns_line]

        positions = {call.pos for call in calls}
        known = (
            _ybrowse_alleles(ybrowse_sites, positions, work)
            if ybrowse_sites and positions
            else {}
        )
        if positions:
            _yfull_alleles(yfull_table, positions, known)

        counts = {"called": len(calls), "known": 0}
        counts.update({f"failed_{gate}": 0 for gate in filters["order"]})
        candidates: list[dict[str, Any]] = []
        accepted: dict[int, tuple[str, set[int]]] = {}
        for call in calls:
            alleles = known.get(call.pos, set())
            if frozenset((call.ref, call.alt)) in alleles:
                counts["known"] += 1
                continue
            gate = _failed_gate(call, params, skip_depth_gates=is_cfasta)
            if gate:
                counts[f"failed_{gate}"] += 1
                continue
            candidates.append(
                {
                    "chrom": call.chrom,
                    "pos": call.pos,
                    "ref": call.ref,
                    "alt": call.alt,
                    "qual": call.qual,
                    "depth": call.depth,
                    "alt_reads": call.alt_reads,
                    "af": None if is_cfasta else round(call.af, 4),
                    "note": OTHER_ALLELE if alleles else "",
                }
            )
            accepted.setdefault(call.record, (call.line, set()))[1].add(call.alt_index)
        counts["candidates"] = len(candidates)

        sets_text = "; ".join(
            f"{s['name']} {s.get('version') or s['snapshot_sha256'][:12]}"
            for s in marker_sets
        )
        report_header = [
            "WGS Extract lineage y-private: CANDIDATE private (novel) Y SNVs, "
            "not confirmed private SNPs.",
            f"Novel = alleles in no installed marker set: {sets_text}.",
            f"Callable mask: {MASK['name']}, {mask_bases:,} bp of "
            f"{BUILD_NAMES[build]} chrY. {MASK['scope']}",
            (
                "Filters: cFASTA pre-filtered calls (no per-site QUAL/AD); SNVs only."
                if is_cfasta
                else "Filters, in order: FILTER PASS or missing; QUAL >= "
                f"{params.min_qual:g}; ALT reads >= {params.min_alt_reads}; "
                f"ALT fraction >= {params.min_af:g}; SNVs only."
                + (
                    ""
                    if is_vcf
                    else f" Reads with MAPQ < {params.min_mapq} and bases with "
                    f"quality < {params.base_quality} are not counted."
                )
            ),
            f"Called {counts['called']}, known {counts['known']}, "
            f"candidates {counts['candidates']}.",
        ]
        _write_report(report, report_header, candidates)
        _write_vcf(candidate_vcf, header, accepted, work)

    result.add_output(report, "y_private_candidates")
    result.add_output(candidate_vcf, "y_private_vcf")
    result.set_details(
        {
            "build": build,
            "definition": DEFINITION,
            "marker_sets": marker_sets,
            "callable_mask": {**MASK, "bases": mask_bases},
            "filters": filters,
            "counts": counts,
            "candidates": candidates,
        }
    )
    result.add_metrics(
        y_private_candidates=counts["candidates"],
        y_called_snvs=counts["called"],
        y_known_snvs=counts["known"],
    )
    if len(candidates) > EXCESS_CANDIDATES:
        warn(
            "y_private_excess",
            f"{len(candidates)} candidate private Y SNVs is more than the "
            f"{EXCESS_CANDIDATES} expected: check for contamination, a wrong "
            "or mismatched reference, low-quality data, or a marker set that "
            "misses this lineage before trusting them.",
            count=len(candidates),
            threshold=EXCESS_CANDIDATES,
        )
    human_output(f"\n🧬 Candidate private Y SNVs ({stem}, {BUILD_NAMES[build]}):")
    human_output("-" * 30)
    human_output(*report_header, sep="\n")
    for row in candidates:
        note = f" ({row['note']})" if row["note"] else ""
        reads_text = (
            "(cFASTA, no per-site AD)"
            if row["alt_reads"] is None
            else f"reads {row['alt_reads']}/{row['depth']}"
        )
        human_output(
            f"{row['chrom']}:{row['pos']} {row['ref']}>{row['alt']} {reads_text}{note}"
        )
    human_output("-" * 30 + "\n")


cmd_y_private = cli_handler(YPrivateParams, run_y_private)
