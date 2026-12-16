import csv
import io
import json
import logging
import sys
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.lineage import LineageYParams
from wgsextract_cli.core.alignment.metadata import get_vcf_build
from wgsextract_cli.core.builds import (
    build_from_chr1_length,
    build_from_path,
    is_hg18_build,
    is_hg37_build,
    is_hg38_build,
    is_t2t_build,
)
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.genotype_qc import CHR_Y, warn_low_depth
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.raw.reader import DiploidFastaReader, is_dfasta_path
from wgsextract_cli.core.ref_library.assets import input_stem, read_fai_lengths
from wgsextract_cli.core.results import current_result, human_output, warn
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    UsageError,
    WGSExtractError,
    run_command,
)
from wgsextract_cli.core.variant_files import (
    chromosome_aliases,
    ensure_vcf_indexed,
    get_vcf_chr_name,
    is_vcf_path,
    verify_paths_exist,
)
from wgsextract_cli.core.y_lineage_gate import (
    check_y_lineage,
    resolve_y_lineage_reference,
)


def _number(text: str | None) -> float | None:
    try:
        return float(text) if text else None
    except ValueError:
        return None


def resolve_lineage_tool(explicit_path: str | None, tool: str, flag: str) -> str:
    """Resolve a lineage tool from its CLI flag/setting or the installed tool."""
    if not explicit_path:
        verify_dependencies([tool])
    path = explicit_path or get_tool_path(tool)
    # A bare command name (no directory part) is resolved like any other tool.
    if path and not Path(path).is_absolute() and Path(path).name == path:
        path = get_tool_path(path) or path
    if not path:
        raise MissingDependencyError(f"{tool} path missing.")
    # Only a path the user gave can be missing; a resolved tool may be a
    # `pixi run ...` wrapper command (Haplogrep's jar on Windows), not a file.
    if path == explicit_path:
        verify_paths_exist({flag: path})
    return path


def tool_command(path: str) -> list[str]:
    """Return argv for a tool path; run_command expands `pixi run` wrappers."""
    if path.endswith(".py"):
        return [sys.executable, path]
    return [path]


def extract_vcf_chromosome(
    input_vcf: str, target_chr: str, out_vcf: str, *, sample: str | None = None
) -> str:
    """Write the records of one chromosome (e.g. MT, Y) of ``input_vcf`` to ``out_vcf``."""
    ensure_vcf_indexed(input_vcf)
    indexed = any(Path(input_vcf + ext).exists() for ext in (".tbi", ".csi"))
    if indexed:
        chrom = get_vcf_chr_name(input_vcf, target_chr)
        region_args = ["-r", chrom]
    else:
        # A plain .vcf can't be indexed; stream it and accept any naming of the contig.
        chrom = target_chr
        region_args = ["-t", ",".join(chromosome_aliases(target_chr))]
    logging.info(f"Filtering VCF to {chrom}...")
    from wgsextract_cli.core.vcf_samples import sample_file_args

    sample_args = (
        sample_file_args(Path(out_vcf).parent, sample) if sample is not None else []
    )
    run_command(
        [
            "bcftools",
            "view",
            *region_args,
            *sample_args,
            "-Oz",
            "-o",
            out_vcf,
            input_vcf,
        ]
    )
    records = run_command(["bcftools", "view", "-H", out_vcf], capture_output=True)
    if not records.stdout.strip():
        raise WGSExtractError(f"{input_vcf} has no variants on chromosome {chrom}.")
    return chrom


def _alignment_header_build(input_file: str) -> str | None:
    """Detect an alignment's own build from its exact header signature or
    explicit chr1/chrY contig lengths before falling back to weaker
    contig-count evidence, without requiring a configured reference library."""
    from wgsextract_cli.core._header_parsing import sequence_lengths
    from wgsextract_cli.core.alignment.metadata import get_bam_header
    from wgsextract_cli.core.builds import canonical_build
    from wgsextract_cli.core.ref_library.assets import sequence_signature
    from wgsextract_cli.core.ref_library.models import identify_reference
    from wgsextract_cli.ydna.ystr.analysis import header_build

    try:
        header = get_bam_header(input_file) or ""
    except (OSError, RuntimeError, ValueError, TypeError):
        return None
    lengths = sequence_lengths(header)
    if not lengths:
        return None
    model = identify_reference(header, sequence_signature(lengths))
    if (
        model
        and model.evidence in {"signature", "chr1 length"}
        and (detected := canonical_build(model.name))
    ):
        return detected
    if detected := header_build(lengths):
        return detected
    if model and (detected := canonical_build(model.name)):
        return detected
    return None


def _yleaf_build(build: str | None) -> str:
    if build and is_hg38_build(build):
        return "hg38"
    if build and is_hg37_build(build):
        return "hg19"
    if build and is_t2t_build(build):
        return "t2t"
    if build and is_hg18_build(build):
        raise UsageError(
            "Y-DNA and Y-STR calling require GRCh37, GRCh38, or CHM13v2.0 "
            "(NCBI Build 36 / hg18 is not supported). Realign to a supported "
            "reference genome first."
        )
    warn(
        "build_unsupported",
        f"Build {build} not supported by Yleaf, defaulting to hg38",
        build=build,
        used="hg38",
    )
    return "hg38"


def run_y_haplogroup(params: LineageYParams, *, tree_links: bool = False) -> None:
    """``lineage y``; ``tree_links`` prints tree links (CLI only)."""
    from wgsextract_cli.ydna.yleaf_native.analysis import CREDIT, analyze
    from wgsextract_cli.ydna.yleaf_native.custom_trees import check_tree_id, file_tree
    from wgsextract_cli.ydna.yleaf_native.trees import (
        DEFAULT_TREE,
        YleafTree,
        tree_label,
    )

    input_file = str(params.input)
    outdir_arg = str(params.outdir) if params.outdir else None
    verify_paths_exist({"--input": input_file})

    input_lower = input_file.lower()
    is_vcf = is_vcf_path(input_file)
    is_dfasta = is_dfasta_path(input_file)
    if not is_vcf and not is_dfasta and not input_lower.endswith((".bam", ".cram")):
        raise WGSExtractError(
            "Native Yleaf accepts BAM, CRAM, dFASTA, or single-sample VCF/BCF. "
            "Align FASTQ with `wgsextract reads align` first."
        )
    lib = resolve_y_lineage_reference(params.input, params.ref)
    check_y_lineage(
        params.input,
        ref=lib.fasta,
        force=params.force,
        outdir=params.outdir,
        sample=params.sample,
    )
    if params.tree_file and not params.pos_file:
        raise WGSExtractError(
            "--tree-file needs --pos-file, the marker table for that tree."
        )
    verify_paths_exist(
        {
            flag: path
            for flag, path in (
                ("--tree-file", params.tree_file),
                ("--pos-file", params.pos_file),
            )
            if path
        }
    )
    tree_ids = list(
        dict.fromkeys(
            part.strip()
            for part in (params.tree or DEFAULT_TREE).split(",")
            if part.strip()
        )
    ) or [DEFAULT_TREE]
    # Keep DEFAULT_TREE primary even when multi-select UI sorts options alphabetically.
    if DEFAULT_TREE in tree_ids and tree_ids[0] != DEFAULT_TREE:
        tree_ids = [DEFAULT_TREE, *[tid for tid in tree_ids if tid != DEFAULT_TREE]]
    if not params.tree_file:
        for tid in tree_ids:
            check_tree_id(tid)
    tools = [] if is_dfasta else (["samtools", "bcftools"] if is_vcf else ["samtools"])
    if tools:
        verify_dependencies(tools)
        log_dependency_info(tools)

    outdir = str(absolute_path(outdir_arg or str(Path(input_file).absolute().parent)))
    yleaf_outdir = str(Path(outdir, "yleaf"))
    logging.debug(f"Input file: {str(absolute_path(input_file))}")
    logging.debug(f"Output directory: {yleaf_outdir}")

    if not is_dfasta:
        lib.verify_fasta()
    dfasta_build: str | None = None
    if is_dfasta:
        with DiploidFastaReader(input_file) as reader:
            dfasta_build = reader.build
    build = (
        params.build
        or (get_vcf_build(input_file) if is_vcf else None)
        or dfasta_build
        or (
            _alignment_header_build(input_file)
            if not is_vcf and not is_dfasta
            else None
        )
        or lib.build
    )
    yleaf_build = _yleaf_build(build)
    if not is_vcf and not is_dfasta:
        warn_low_depth(
            input_file,
            {CHR_Y},
            outdir=outdir_arg,
            ref=lib.fasta,
            min_depth=params.qc_min_depth,
        )
    needs_reference = (is_vcf and not params.no_ref_inference) or input_lower.endswith(
        ".cram"
    )
    if needs_reference and lib.fasta:
        reference_build = build_from_chr1_length(
            read_fai_lengths(lib.fasta)
        ) or build_from_path(Path(lib.fasta).name)
        if reference_build and reference_build != yleaf_build:
            raise WGSExtractError(
                f"The selected reference FASTA is {reference_build}, but the "
                f"Yleaf marker build is {yleaf_build}. Pass a matching --ref "
                "FASTA, or use --no-ref-inference for a targeted VCF panel."
            )

    tree: str | YleafTree = tree_ids[0]
    extra_trees: list[str] = [] if params.tree_file else tree_ids[1:]
    if params.tree_file:
        assert params.pos_file is not None
        tree = file_tree(params.tree_file, params.pos_file, yleaf_build)
    prediction = analyze(
        Path(input_file),
        Path(yleaf_outdir),
        build=yleaf_build,
        tree=tree,
        extra_trees=extra_trees,
        reference=Path(lib.fasta) if lib.fasta else None,
        library=Path(lib.root) if lib.root else None,
        pos_file=params.pos_file,
        min_reads=params.min_reads,
        quality=params.base_quality,
        majority=params.base_majority,
        min_score=params.min_score,
        ancient=params.ancient,
        no_ref_inference=params.no_ref_inference,
        assume_reference=params.assume_reference,
        vcf_sample=params.sample,
    )

    try:
        with open(prediction, encoding="utf-8") as f:
            content = f.read().strip()
    except OSError as e:
        raise WGSExtractError(f"Yleaf did not write {prediction}: {e}") from e
    rows = list(csv.DictReader(io.StringIO(content), delimiter="\t"))
    called = next(
        (row for row in rows if (row.get("Hg") or "").strip() not in ("", "NA")),
        None,
    )
    run_record = Path(yleaf_outdir) / "run.json"
    if called is None and not run_record.is_file():
        raise WGSExtractError(
            "Yleaf could not predict a Y haplogroup: no Y-chromosome markers "
            "matched or passed QC. Check that the input has chrY reads and that its reference "
            f"build is correct; details are in {yleaf_outdir}."
        )
    from wgsextract_cli.ydna.yleaf_native.data import manifest

    version = manifest()["upstream"]["tag"]
    try:
        run = json.loads(run_record.read_text(encoding="utf-8"))
        provenance = run["tree"]
    except (OSError, ValueError, KeyError) as e:
        raise WGSExtractError(
            f"Yleaf did not record its tree in {run_record}: {e}"
        ) from e
    tree_calls = run.get("tree_calls") or []
    called_secondary = (
        None
        if called is not None
        else next(
            (
                entry
                for entry in tree_calls
                if (entry.get("haplogroup") or "").strip() not in ("", "NA")
            ),
            None,
        )
    )
    # Newer Yleaf writes an NA row instead of a header alone when no call is possible.
    if called is None and called_secondary is None:
        raise WGSExtractError(
            "Yleaf could not predict a Y haplogroup: no Y-chromosome markers "
            "matched or passed QC. Check that the input has chrY reads and that its reference "
            f"build is correct; details are in {yleaf_outdir}."
        )
    if called is not None:
        reported_tree = provenance
        reported_path = prediction
    else:
        assert called_secondary is not None
        reported_tree = called_secondary
        reported_path = Path(str(called_secondary.get("report") or prediction))
    result = current_result()
    result.set_reference(lib.fasta, lib.build)
    result.add_output(reported_path, "haplogroup_report")
    result.set_details(
        {
            "build": yleaf_build,
            "tree": {
                key: reported_tree[key]
                for key in ("id", "name", "version", "date", "license", "terms")
                if key in reported_tree
            },
            "tables": version,
            "predictions": rows,
            **({"tree_calls": tree_calls} if tree_calls else {}),
        }
    )
    if called is not None:
        result.add_metrics(
            haplogroup=called.get("Hg"),
            haplogroup_marker=called.get("Hg_marker"),
            qc_score=_number(called.get("QC-score")),
            qc1_score=_number(called.get("QC-1")),
            qc2_score=_number(called.get("QC-2")),
            qc3_score=_number(called.get("QC-3")),
        )
        if marker_counts := run.get("prediction_marker_counts"):
            result.add_metrics(**marker_counts)
    elif called_secondary is not None:
        result.add_metrics(
            haplogroup=called_secondary.get("haplogroup"),
            haplogroup_marker=called_secondary.get("haplogroup_marker"),
            qc_score=_number(called_secondary.get("qc_score")),
            qc1_score=_number(called_secondary.get("qc1_score")),
            qc2_score=_number(called_secondary.get("qc2_score")),
            qc3_score=_number(called_secondary.get("qc3_score")),
        )
    human_output(
        f"\n🧬 {CREDIT}\nTables {version}; build {yleaf_build}; "
        f"tree {tree_label(provenance)}\n"
        f"Lineage Result ({input_stem(input_file)}):"
    )
    human_output("-" * 30)
    human_output(content)
    if len(tree_calls) > 1:
        human_output("Additional tree calls:")
        for entry in tree_calls[1:]:
            hg = entry.get("haplogroup") or "NA"
            marker = entry.get("haplogroup_marker") or ""
            score = entry.get("qc_score") or ""
            label = f"{entry.get('name', entry.get('id', ''))}"
            marker_note = f" ({marker})" if marker and marker != "NA" else ""
            score_note = f" [QC {score}]" if score and score != "NA" else ""
            human_output(f"  {label}: {hg}{marker_note}{score_note}")
    if tree_links:
        from wgsextract_cli.core.lineage_links import link_target

        from .links import print_tree_links

        for row in rows:
            # The terminal SNP, rather than the long-form lineage, identifies
            # branches in the public trees.
            print_tree_links(link_target(row.get("Hg"), marker=row.get("Hg_marker")))
    human_output("-" * 30 + "\n")


cmd_ydna = cli_handler(LineageYParams, run_y_haplogroup, tree_links="tree_links")
