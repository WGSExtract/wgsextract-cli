import csv
import io
import json
import logging
import sys
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.lineage import LineageYParams
from wgsextract_cli.core.alignment.metadata import (
    get_bam_header,
    get_vcf_build,
    vcf_detection_header,
)
from wgsextract_cli.core.builds import (
    build_from_contig_lengths,
    build_from_path,
    contig_build_conflict,
    detect_build,
    resolve_build,
)
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.genotype_qc import CHR_Y, warn_low_depth
from wgsextract_cli.core.input_kinds import detect_input_kind
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.raw.reader import ConsensusFastaReader, is_cfasta_path
from wgsextract_cli.core.ref_library.assets import input_stem, read_fai_lengths
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.results import current_result, human_output, warn
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    UsageError,
    WGSExtractError,
    run_command,
)
from wgsextract_cli.core.variant_files import (
    chromosome_accessions,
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
        region_args = [
            "-t",
            ",".join(
                (*chromosome_aliases(target_chr), *chromosome_accessions(target_chr))
            ),
        ]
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


_YLEAF_BUILDS = ("hg19", "hg38", "t2t")


def _selected_trees(params: LineageYParams) -> list[str]:
    from wgsextract_cli.ydna.yleaf_native.custom_trees import check_tree_id
    from wgsextract_cli.ydna.yleaf_native.trees import DEFAULT_TREE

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
    return tree_ids


def _report_clade_finder(prediction: Path, *, tree_links: bool) -> None:
    from wgsextract_cli.ydna.clade_finder import CREDIT as CLADE_CREDIT

    report = json.loads(prediction.read_text(encoding="utf-8"))
    result = current_result()
    result.add_output(prediction, "haplogroup_report")
    result.set_details(report)
    primary = report["tree_calls"][0]
    if primary["status"] == "called":
        result.add_metrics(haplogroup=primary["haplogroup"])
    human_output(CLADE_CREDIT)
    if microarray := report.get("microarray"):
        positions = microarray["y_positions"]
        human_output(
            f"{microarray['format']}; build {report['build']} "
            f"({microarray['build_evidence']}); {positions['called']:,} of "
            f"{positions['total']:,} chrY positions usable"
        )
    for entry in report["tree_calls"]:
        names = (
            ", ".join(candidate["haplogroup"] for candidate in entry["candidates"])
            or "none"
        )
        within = (
            f"; all within {entry['common_ancestor']}"
            if entry["status"] == "tie"
            else ""
        )
        human_output(
            f"{entry['id']}: {entry['status']}; score={entry['score']}; "
            f"candidates={names}{within}"
        )
        if entry["alternatives"]:
            human_output(
                "  best on another branch: "
                + ", ".join(
                    f"{item['haplogroup']} (score={item['score']})"
                    for item in entry["alternatives"]
                )
            )
    human_output(f"Report: {prediction}")
    if tree_links:
        from wgsextract_cli.core.lineage_links import candidate_link_target

        from .links import print_tree_links

        for entry in report["tree_calls"]:
            for candidate in entry["candidates"]:
                print_tree_links(
                    candidate_link_target(candidate, tree_id=entry["id"]),
                    tree_id=entry["id"],
                )


def _report_callysnps(prediction: Path, *, tree_links: bool) -> None:
    from wgsextract_cli.ydna.callysnps import CREDIT as CALLYSNPS_CREDIT

    report = json.loads(prediction.read_text(encoding="utf-8"))
    result = current_result()
    result.add_output(prediction, "haplogroup_report")
    result.set_details(report)
    primary = report["tree_calls"][0]
    if primary["status"] == "called":
        result.add_metrics(
            haplogroup=primary["haplogroup"],
            score=primary["score"],
        )
    elif primary["score"] is not None:
        result.add_metrics(score=primary["score"])
    human_output(f"\n🧬 {CALLYSNPS_CREDIT}")
    age_note = (
        f"; sample_age={report['sample_age']} BP" if report.get("sample_age") else ""
    )
    human_output(f"Build {report['build']}; min_reads={report['min_reads']}{age_note}")
    for entry in report["tree_calls"]:
        names = (
            ", ".join(candidate["haplogroup"] for candidate in entry["candidates"])
            or "none"
        )
        dmg = (
            f"; potential_aDNA_damage={entry['potential_adna_damage']}"
            if entry.get("potential_adna_damage") is not None
            else ""
        )
        tmrca_note = "" if entry.get("tmrca_available") else "; no TMRCA table"
        human_output(
            f"{entry['id']}: {entry['status']}; haplogroup={names}; "
            f"score={entry['score']}; snps={entry['derived_snps']}/{entry['total_snps']}"
            f"{dmg}{tmrca_note}"
        )
        if entry.get("path"):
            human_output(f"  path: {entry['path']}")
    human_output(f"Report: {prediction}")
    if tree_links:
        from wgsextract_cli.core.lineage_links import candidate_link_target

        from .links import print_tree_links

        for entry in report["tree_calls"]:
            for candidate in entry["candidates"]:
                print_tree_links(
                    candidate_link_target(candidate, tree_id=entry["id"]),
                    tree_id=entry["id"],
                )


def _run_microarray(params: LineageYParams, *, tree_links: bool) -> None:
    """Score a microarray file's chrY calls; needs no reference FASTA or tools."""
    from wgsextract_cli.commands.microarray.compare import _template_roots
    from wgsextract_cli.core.ref_library.resolver import library_roots
    from wgsextract_cli.mtdna.microarray_calls import MICROARRAY_LINEAGE_WARNING
    from wgsextract_cli.ydna.microarray_calls import read_microarray_y
    from wgsextract_cli.ydna.yleaf_native.analysis import analyze
    from wgsextract_cli.ydna.yleaf_native.custom_trees import file_tree

    if params.engine in ("yleaf", "callysnps") or params.cross_check:
        raise UsageError(
            "Yleaf and callYsnps need sequencing data, so --engine yleaf, "
            "--engine callysnps, and --cross-check do not apply to a microarray file."
        )
    check_y_lineage(params.input, ref=None, force=params.force, outdir=params.outdir)
    tree_ids = _selected_trees(params)
    ref = str(params.ref) if params.ref else None
    calls = read_microarray_y(
        params.input, build=params.build, template_roots=_template_roots(ref)
    )
    warn("y_microarray_limited_data", MICROARRAY_LINEAGE_WARNING)
    outdir = absolute_path(params.outdir or params.input.absolute().parent)
    library = library_roots(ref).root
    prediction = analyze(
        params.input,
        Path(outdir) / "clade_finder",
        build=calls.build,
        tree=(
            file_tree(params.tree_file, params.pos_file, calls.build)
            if params.tree_file and params.pos_file
            else tree_ids[0]
        ),
        extra_trees=[] if params.tree_file else tree_ids[1:],
        library=Path(library) if library else None,
        pos_file=params.pos_file,
        ancient=params.ancient,
        assume_reference=params.assume_reference,
        vcf_sample=params.sample,
        engine="clade-finder",
        microarray=calls,
    )
    _report_clade_finder(prediction, tree_links=tree_links)


def run_y_haplogroup(params: LineageYParams, *, tree_links: bool = False) -> None:
    """``lineage y``; ``tree_links`` prints tree links (CLI only)."""
    from wgsextract_cli.ydna.yleaf_native.analysis import CREDIT, analyze
    from wgsextract_cli.ydna.yleaf_native.custom_trees import file_tree
    from wgsextract_cli.ydna.yleaf_native.trees import YleafTree, tree_label

    input_file = str(params.input)
    outdir_arg = str(params.outdir) if params.outdir else None
    verify_paths_exist({"--input": input_file})

    input_lower = input_file.lower()
    is_vcf = is_vcf_path(input_file)
    is_cfasta = is_cfasta_path(input_file)
    if (
        not is_vcf
        and not is_cfasta
        and not input_lower.endswith((".bam", ".cram"))
        and detect_input_kind(input_file) == "microarray"
    ):
        _run_microarray(params, tree_links=tree_links)
        return
    if not is_vcf and not is_cfasta and not input_lower.endswith((".bam", ".cram")):
        raise WGSExtractError(
            "Y haplogroups need BAM, CRAM, cFASTA, single-sample VCF/BCF, or a "
            "microarray file. Align FASTQ with `wgsextract reads align` first."
        )
    engine = params.engine or "yleaf"
    if params.cross_check and engine != "yleaf":
        raise UsageError("--cross-check compares Yleaf's result; use --engine yleaf.")
    if (
        params.sample_age is not None or params.tmrca_file is not None
    ) and engine != "callysnps":
        raise UsageError("--sample-age and --tmrca-file require --engine callysnps.")
    if params.sample_age is not None and params.sample_age < 0:
        raise UsageError("--sample-age must be a non-negative integer (years BP).")
    if engine == "callysnps" and params.ancient:
        raise UsageError(
            "--ancient drops C>T and G>A sites upfront and cannot be combined with "
            "--engine callysnps (callYsnps retains those sites for its own aDNA damage heuristics)."
        )
    if is_cfasta and engine == "callysnps":
        raise UsageError(
            "cFASTA input does not carry measured read depths needed by "
            "--engine callysnps; use --engine yleaf or --engine clade-finder."
        )
    if params.cross_check and params.assume_reference:
        raise UsageError(
            "--cross-check needs measured calls; it cannot be combined with "
            "--assume-reference."
        )
    lib = resolve_y_lineage_reference(params.input, params.ref)
    check_y_lineage(
        params.input,
        ref=lib.fasta,
        force=params.force,
        outdir=params.outdir,
        sample=params.sample,
    )
    tree_ids = _selected_trees(params)
    tools = [] if is_cfasta else (["samtools", "bcftools"] if is_vcf else ["samtools"])
    if tools:
        verify_dependencies(tools)
        log_dependency_info(tools)

    outdir = str(absolute_path(outdir_arg or str(Path(input_file).absolute().parent)))
    engine_dir = (
        "yleaf"
        if engine == "yleaf"
        else "callysnps"
        if engine == "callysnps"
        else "clade_finder"
    )
    yleaf_outdir = str(Path(outdir, engine_dir))
    logging.debug(f"Input file: {str(absolute_path(input_file))}")
    logging.debug(f"Output directory: {yleaf_outdir}")

    if not is_cfasta:
        lib.verify_fasta()
    if is_cfasta:
        with ConsensusFastaReader(input_file) as reader:
            cfasta_build = reader.build
            cfasta_lengths = reader.known_contig_lengths or None
        yleaf_build = resolve_build(
            params.build,
            cfasta_lengths,
            metadata_build=cfasta_build,
            allowed=_YLEAF_BUILDS,
            source=Path(input_file).name,
            require=True,
        )
    elif is_vcf:
        vcf_header = vcf_detection_header(input_file)
        vcf_lengths = sequence_lengths(vcf_header)
        vcf_meta = (
            None
            if detect_build(vcf_lengths, header=vcf_header) is not None
            else get_vcf_build(
                input_file,
                header=vcf_header,
                ref_lib_dir=lib.root,
                require_ref_competitor=True,
            )
        )
        yleaf_build = resolve_build(
            params.build,
            vcf_lengths,
            header=vcf_header,
            metadata_build=vcf_meta,
            allowed=_YLEAF_BUILDS,
            source=Path(input_file).name,
            require=True,
        )
    else:
        aln_header = get_bam_header(input_file, lib.fasta)
        aln_lengths = sequence_lengths(aln_header)
        yleaf_build = resolve_build(
            params.build,
            aln_lengths,
            signature=getattr(lib, "md5", None),
            header=aln_header,
            allowed=_YLEAF_BUILDS,
            source=Path(input_file).name,
            require=True,
        )
    assert yleaf_build is not None
    if not is_vcf and not is_cfasta:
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
    if lib.fasta:
        fai_lengths = read_fai_lengths(lib.fasta)
        if conflict := contig_build_conflict(fai_lengths):
            raise UsageError(
                f"The selected reference FASTA {Path(lib.fasta).name} has "
                f"inconsistent contigs (they indicate both "
                f"{conflict[0]} and {conflict[1]}). Pass a consistent --ref FASTA."
            )
        if needs_reference:
            reference_build = build_from_contig_lengths(
                fai_lengths, allowed=_YLEAF_BUILDS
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
        engine=engine,
        cross_check=params.cross_check,
        sample_age=params.sample_age,
        tmrca_file=params.tmrca_file,
    )

    if engine == "clade-finder":
        current_result().set_reference(lib.fasta, lib.build)
        _report_clade_finder(prediction, tree_links=tree_links)
        return

    if engine == "callysnps":
        current_result().set_reference(lib.fasta, lib.build)
        _report_callysnps(prediction, tree_links=tree_links)
        return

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
    agreement = run.get("engine_agreement")
    if agreement:
        result.add_output(
            Path(yleaf_outdir) / "clade_finder.json", "haplogroup_cross_check"
        )
        result.add_metrics(engine_agreement=agreement[0]["status"])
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
            **({"engine_agreement": agreement} if agreement else {}),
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
    for entry in agreement or []:
        names = (
            ", ".join(item["haplogroup"] for item in entry["clade_finder"]) or "none"
        )
        human_output(
            f"Cross-check ({entry['id']}): {entry['status']}; "
            f"Clade Finder-style candidates={names}"
        )
    if tree_links:
        from wgsextract_cli.core.lineage_links import link_target

        from .links import print_tree_links

        primary_tree_id = str(provenance.get("id") or "") or None
        for row in rows:
            # YFull and TheYtree resolve canonical haplogroup/clade node names,
            # while FTDNA/ISOGG link by terminal SNP marker.
            print_tree_links(
                link_target(
                    row.get("Hg"),
                    marker=row.get("Hg_marker"),
                    tree_id=primary_tree_id,
                ),
                tree_id=primary_tree_id,
            )
    human_output("-" * 30 + "\n")


cmd_ydna = cli_handler(LineageYParams, run_y_haplogroup, tree_links="tree_links")
