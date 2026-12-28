# SPDX-License-Identifier: GPL-3.0-or-later
# Derived from genid/Yleaf v4.1.9, yleaf/Yleaf.py and predict_haplogroup.py.
# Copyright Diego Montiel Gonzalez and Bram van Wersch, Erasmus MC.
# Modified 2026-11-01 by WGS Extract contributors: native API, argv subprocesses only
# for existing HTS tools; versioned result provenance. See provenance.json.
# Modified 2026-11-05: versioned trees (trees.py) and their provenance.
# Modified 2026-11-06: trees come from the registry, including custom trees.
# Modified 2026-11-21: .vcf.bgz and upper-case VCF names are accepted as VCF input.
# Modified 2026-12-26: microarray calls and the optional second-engine check.
"""Run native Yleaf analysis on a single-sample VCF or indexed BAM/CRAM."""

import csv
import json
import logging
import subprocess
import tempfile
from collections import Counter
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING, Any

from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.chromosomes import match_chromosome_name
from wgsextract_cli.core.raw.consensus_codes import INSERTION_FLAG_LOWER
from wgsextract_cli.core.raw.reader import (
    CFASTA_SUFFIXES,
    ConsensusFastaReader,
    is_cfasta_path,
)
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.core.variant_files import VCF_SUFFIXES, is_vcf_path
from wgsextract_cli.core.working_copies import (
    min_max_regions,
    working_alignment_slice,
)

from .data import file_sha256, manifest
from .markers import (
    Call,
    Marker,
    match_markers,
    order_markers,
    pileup_call,
    read_markers,
    write_marker_tables,
)
from .predict import (
    PREDICTION_HEADER,
    Predictor,
    link_markers,
    prediction_marker_counts,
    prediction_row,
)
from .tree import Tree
from .trees import YleafTree, ensure_tree
from .vcf_calls import query_vcf as _query_vcf

if TYPE_CHECKING:
    from wgsextract_cli.ydna.microarray_calls import MicroarrayYCalls

CREDIT = (
    "Native Yleaf (Erasmus MC; Ralf et al., Mol Biol Evol 2018, "
    "doi:10.1093/molbev/msy032)"
)
LOW_PASS_Y_MARKER_READS = 4


def _reference_sequence(reference: Path) -> str:
    if not Path(str(reference) + ".fai").exists():
        from wgsextract_cli.core.fasta_index import build_fasta_indexes

        build_fasta_indexes(reference)
    contigs = {
        line.split("\t")[0]
        for line in Path(str(reference) + ".fai")
        .read_text(encoding="utf-8")
        .splitlines()
    }
    name = match_chromosome_name("Y", contigs)
    if not name:
        raise WGSExtractError("The reference FASTA has no Y chromosome.")
    text = run_command(
        ["samtools", "faidx", str(reference), name], capture_output=True
    ).stdout
    return "".join(text.splitlines()[1:]).upper()


def _alignment_calls(
    path: Path,
    positions: set[int],
    work: Path,
    reference: Path | None,
    quality: int,
) -> tuple[dict[int, Call], str]:
    lengths = sequence_lengths(
        get_bam_header(str(path), str(reference) if reference else None)
    )
    name = match_chromosome_name("Y", lengths)
    if not name:
        raise WGSExtractError("Input alignment has no Y chromosome.")
    total_reads = "not assessed (regional Y query)"
    bed = work / "positions.txt"
    bed.write_text(
        "".join(f"{name}\t{pos}\n" for pos in sorted(positions)),
        encoding="utf-8",
        newline="\n",
    )
    pileup = work / "chrY.pileup"
    slice_regions = (
        min_max_regions(
            [(name, pos) for pos in positions], padding=1000, lengths=lengths
        )
        if positions
        else [name]
    )
    with ExitStack() as copies:
        staged_reads = Path(
            working_alignment_slice(
                copies,
                str(path),
                slice_regions,
                reference=str(reference) if reference else None,
                access="sampled",
                lengths=lengths,
                disk=[(str(work), 32 * 1024 * 1024)],
                indexed=True,
            )
        )
        command = [
            "samtools",
            "mpileup",
            "-l",
            str(bed),
            "-r",
            name,
            f"-ABQ{quality}q1",
            "-B",
        ]
        if reference and staged_reads.suffix.lower() == ".cram":
            command += ["-f", str(reference)]
        command.append(str(staged_reads))
        with pileup.open("w", encoding="utf-8", newline="\n") as stream:
            run_command(command, stdout=stream)
    calls = {}
    with pileup.open(encoding="utf-8") as stream:
        for line in stream:
            _, pos, ref, reads, sequence, *_ = line.rstrip("\n").split("\t")
            calls[int(pos)] = pileup_call(ref, int(reads), sequence)
    return calls, total_reads


def _cfasta_calls(
    path: Path, positions: set[int], *, min_reads: int
) -> tuple[dict[int, Call], str]:
    """Read haploid Y marker calls directly from a consensus FASTA."""
    if not positions:
        raise WGSExtractError("The Y marker panel contains no positions.")
    calls: dict[int, Call] = {}
    nominal_reads = max(min_reads, 1)
    with ConsensusFastaReader(path) as reader:
        if reader.indexed:
            name = reader.resolve_contig("Y")
            if not name:
                raise WGSExtractError("Input cFASTA has no Y chromosome.")
            contig_len = reader.contig_lengths[name]
            site_keys = [
                (name, pos) for pos in sorted(positions) if 1 <= pos <= contig_len
            ]
            fetched = reader.fetch_sites(site_keys, include_insertions=False)
            for (_, pos), site_call in fetched.items():
                ch = site_call.code
                if ch.upper() == "N":
                    continue
                if ch in INSERTION_FLAG_LOWER or ch not in ("A", "C", "G", "T"):
                    calls[pos] = Call(
                        "NA", 0, 100.0, "Ambiguous or unsupported Y genotype"
                    )
                else:
                    calls[pos] = Call(ch, nominal_reads, 100.0)
        else:
            found_y = False
            for header, seq, _ins in reader.iter_contigs():
                if not match_chromosome_name("Y", [header.name]):
                    continue
                found_y = True
                seq_len = len(seq)
                for pos in sorted(positions):
                    if pos < 1 or pos > seq_len:
                        continue
                    ch = seq[pos - 1]
                    if ch.upper() == "N":
                        continue
                    if ch in INSERTION_FLAG_LOWER or ch not in ("A", "C", "G", "T"):
                        calls[pos] = Call(
                            "NA", 0, 100.0, "Ambiguous or unsupported Y genotype"
                        )
                    else:
                        calls[pos] = Call(ch, nominal_reads, 100.0)
                break
            if not found_y:
                raise WGSExtractError("Input cFASTA has no Y chromosome.")
    return calls, "cFASTA"


def _load_tree_markers(
    selected: YleafTree,
    build: str,
    ancient: bool,
    pos_file: Path | None,
) -> tuple[list[Marker], Path, str, dict[str, Any] | None]:
    marker_file = pos_file or selected.positions(build, ancient)
    panel_source = "custom" if pos_file else selected.origin
    polarity: dict[str, Any] | None = None
    if not pos_file and selected.polarity_file is not None:
        from .polarity import correct_polarity

        regular_file = selected.positions(build)
        filter_damage = ancient and marker_file != regular_file
        marker_file = regular_file
        markers = read_markers(marker_file)
        markers, polarity = correct_polarity(
            markers,
            marker_file,
            selected.polarity_file,
            selected.id,
            build,
            ancient=filter_damage,
        )
        logging.info(
            "Y marker polarity (%s): %s independently verified reversals corrected",
            selected.id,
            polarity["corrected"],
        )
    else:
        markers = read_markers(marker_file)
    return markers, marker_file, panel_source, polarity


def _tree_call_record(
    selected: YleafTree,
    row: list[str],
    *,
    report: Path | None = None,
) -> dict[str, Any]:
    """Summarize one tree's prediction row for ``run.json`` and result cards."""
    by_col = dict(zip(PREDICTION_HEADER, row, strict=False))
    provenance = selected.provenance()
    record: dict[str, Any] = {
        "id": selected.id,
        "name": selected.name,
        "version": selected.version,
        **{
            key: provenance[key]
            for key in ("date", "license", "terms")
            if key in provenance
        },
        "haplogroup": by_col.get("Hg", ""),
        "haplogroup_marker": by_col.get("Hg_marker", ""),
        "qc_score": by_col.get("QC-score", ""),
        "qc1_score": by_col.get("QC-1", ""),
        "qc2_score": by_col.get("QC-2", ""),
        "qc3_score": by_col.get("QC-3", ""),
    }
    if report is not None:
        record["report"] = str(report)
    return record


def _clade_finder_report(
    output: Path,
    selected: YleafTree,
    loaded: list[tuple[YleafTree, list[Marker]]],
    calls: dict[int, Call],
    *,
    build: str,
    marker_file: Path,
    panel_source: str,
    polarity: dict[str, Any] | None,
    min_reads: int,
    majority: int,
    quality: int,
    ancient: bool,
    reference_inference: bool,
    assume_reference: bool,
    microarray: "MicroarrayYCalls | None" = None,
) -> Path:
    from wgsextract_cli.ydna.clade_finder import CREDIT as CLADE_CREDIT
    from wgsextract_cli.ydna.clade_finder import linked_evidence
    from wgsextract_cli.ydna.clade_finder import prediction as clade_prediction

    # Assumed reference calls remain in the native evidence tables for Yleaf
    # compatibility, but missing sites contribute zero to this independent score.
    calls = {pos: call for pos, call in calls.items() if not call.assumed_reference}
    tree_calls = []
    for tree, markers in loaded:
        native_tree = Tree(tree.tree_file)
        masked = microarray.for_markers(markers) if microarray else None
        passing, _ = match_markers(
            markers,
            masked.calls if masked else calls,
            min_reads=min_reads,
            majority=majority,
        )
        tree_calls.append(
            {
                **tree.provenance(),
                "tree_sha256": file_sha256(tree.tree_file),
                **clade_prediction(
                    native_tree, linked_evidence(native_tree, markers, passing)
                ),
                **(
                    {"strand_ambiguous_markers": masked.strand_ambiguous_markers}
                    if masked
                    else {}
                ),
            }
        )
    report = output / "clade_finder.json"
    report.write_text(
        json.dumps(
            {
                "algorithm": "clade-finder",
                "citation": CLADE_CREDIT,
                "formula": "path_positives - path_negatives",
                "build": build,
                # A microarray file has no reads for these thresholds to test.
                "min_reads": None if microarray else min_reads,
                "base_quality": None if microarray else quality,
                "base_majority": None if microarray else majority,
                "ancient": ancient,
                "reference_inference": reference_inference,
                "assume_reference": assume_reference,
                **({"microarray": microarray.record()} if microarray else {}),
                "tree_calls": tree_calls,
                "marker_panel": {
                    "source": panel_source,
                    "identifier": marker_file.name
                    if panel_source == "custom"
                    else selected.identifier(marker_file),
                    "sha256": file_sha256(marker_file),
                    **({"polarity": polarity} if polarity is not None else {}),
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return report


def _callysnps_report(
    output: Path,
    selected: YleafTree,
    loaded: list[tuple[YleafTree, list[Marker]]],
    calls: dict[int, Call],
    *,
    build: str,
    marker_file: Path,
    panel_source: str,
    polarity: dict[str, Any] | None,
    min_reads: int,
    quality: int,
    ancient: bool,
    reference_inference: bool,
    assume_reference: bool,
    sample_age: int | None = None,
    tmrca_file: Path | None = None,
) -> Path:
    from wgsextract_cli.ydna.callysnps import CREDIT as CALLYSNPS_CREDIT
    from wgsextract_cli.ydna.callysnps import ScoringConfig, load_tmrca_table
    from wgsextract_cli.ydna.callysnps import prediction as callysnps_prediction

    calls = {pos: call for pos, call in calls.items() if not call.assumed_reference}
    cfg = ScoringConfig(sample_age=sample_age or 0)
    tree_calls = []
    for tree, markers in loaded:
        native_tree = Tree(tree.tree_file)
        tmrca, tmrca_source = load_tmrca_table(
            tree_id=tree.id,
            tree_dir=tree.tree_file.parent,
            tmrca_file=tmrca_file,
        )
        if sample_age and not tmrca:
            warn(
                "y_callysnps_no_tmrca",
                f"--sample-age {sample_age} has no effect on tree '{tree.id}' "
                "because no TMRCA table is available (use --tree yfull or pass --tmrca-file).",
            )
        tree_calls.append(
            {
                **tree.provenance(),
                "tree_sha256": file_sha256(tree.tree_file),
                **callysnps_prediction(
                    native_tree,
                    markers,
                    calls,
                    tmrca=tmrca,
                    tmrca_source=tmrca_source,
                    config=cfg,
                    min_reads=min_reads,
                ),
            }
        )
    report = output / "callysnps.json"
    report.write_text(
        json.dumps(
            {
                "algorithm": "callysnps",
                "citation": CALLYSNPS_CREDIT,
                "build": build,
                "min_reads": min_reads,
                "base_quality": quality,
                "ancient": ancient,
                "sample_age": sample_age,
                "reference_inference": reference_inference,
                "assume_reference": assume_reference,
                "tree_calls": tree_calls,
                "marker_panel": {
                    "source": panel_source,
                    "identifier": marker_file.name
                    if panel_source == "custom"
                    else selected.identifier(marker_file),
                    "sha256": file_sha256(marker_file),
                    **({"polarity": polarity} if polarity is not None else {}),
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return report


def _engine_agreement(
    report: Path, called: list[tuple[YleafTree, Tree, str]]
) -> list[dict[str, Any]]:
    from wgsextract_cli.ydna.clade_finder import agreement

    results = json.loads(report.read_text(encoding="utf-8"))["tree_calls"]
    return [
        {"id": selected.id, **agreement(tree, haplogroup, result)}
        for (selected, tree, haplogroup), result in zip(called, results, strict=True)
    ]


def analyze(
    input_path: Path,
    output: Path,
    *,
    build: str,
    tree: str | YleafTree = "yfull",
    extra_trees: Sequence[str | YleafTree] = (),
    reference: Path | None = None,
    library: Path | None = None,
    pos_file: Path | None = None,
    min_reads: int | None = None,
    quality: int = 20,
    majority: int = 90,
    min_score: float = 0.95,
    ancient: bool = False,
    no_ref_inference: bool = False,
    assume_reference: bool = False,
    vcf_sample: str | None = None,
    engine: str = "yleaf",
    cross_check: bool = False,
    sample_age: int | None = None,
    tmrca_file: Path | None = None,
    microarray: "MicroarrayYCalls | None" = None,
) -> Path:
    """Write native evidence and Yleaf predictions or Clade Finder / callYsnps JSON.

    ``cross_check`` keeps Yleaf's result and also writes the Clade Finder-style
    report, with their agreement per tree in ``run.json``. ``microarray`` holds
    the calls already read from a microarray ``input_path``.

    ``tree`` is a registry id (built-in or config.toml ``[y_trees]``) or an
    already resolved tree, such as a ``--tree-file`` one.
    """
    if engine not in ("yleaf", "callysnps", "clade-finder"):
        raise WGSExtractError(f"Unknown Y scoring engine: {engine}.")
    if microarray and engine != "clade-finder":
        raise WGSExtractError("Microarray files need the clade-finder engine.")
    if cross_check and (engine != "yleaf" or assume_reference):
        raise WGSExtractError(
            "The engine cross-check needs the yleaf engine and measured calls."
        )
    if (sample_age is not None or tmrca_file is not None) and engine != "callysnps":
        raise WGSExtractError(
            "--sample-age and --tmrca-file require --engine callysnps."
        )
    if sample_age is not None and sample_age < 0:
        raise WGSExtractError("--sample-age must be a non-negative integer (years BP).")
    if engine == "callysnps" and ancient:
        raise WGSExtractError(
            "--ancient drops C>T and G>A sites upfront and cannot be combined with "
            "--engine callysnps (callYsnps retains those sites for its own aDNA damage heuristics)."
        )
    resolved_min_reads = (
        min_reads if min_reads is not None else (1 if engine == "callysnps" else 10)
    )
    if (
        resolved_min_reads < 1
        or not 10 <= quality <= 40
        or not 50 <= majority <= 99
        or not 0 <= min_score <= 1
    ):
        raise WGSExtractError(
            "Invalid Yleaf read/quality/majority/prediction threshold."
        )
    min_reads = resolved_min_reads
    is_vcf = microarray is None and is_vcf_path(input_path)
    is_cfasta = microarray is None and is_cfasta_path(input_path)
    if is_cfasta and engine == "callysnps":
        raise WGSExtractError(
            "cFASTA input does not carry measured read depths needed by "
            "--engine callysnps; use --engine yleaf or --engine clade-finder."
        )
    if vcf_sample is not None and not is_vcf:
        raise WGSExtractError("--sample requires VCF input.")
    if assume_reference and (no_ref_inference or not is_vcf):
        raise WGSExtractError(
            "--assume-reference requires VCF input and cannot be combined with "
            "--no-ref-inference."
        )
    if (
        microarray is None
        and not is_vcf
        and not is_cfasta
        and input_path.suffix.lower() not in (".bam", ".cram")
    ):
        raise WGSExtractError(
            "Y haplogroups need BAM, CRAM, cFASTA, single-sample VCF/BCF, or a "
            "microarray file."
        )
    if (
        is_vcf and not no_ref_inference or input_path.suffix.lower() == ".cram"
    ) and not reference:
        raise WGSExtractError(
            "A reference FASTA (--ref) is required for CRAM decoding and VCF "
            "reference inference. For targeted VCF panels use --no-ref-inference."
        )
    output.mkdir(parents=True, exist_ok=True)
    prediction = output / (
        "hg_prediction.hg"
        if engine == "yleaf"
        else "callysnps.json"
        if engine == "callysnps"
        else "clade_finder.json"
    )
    clade_report = output / "clade_finder.json"
    prediction.unlink(missing_ok=True)
    clade_report.unlink(missing_ok=True)
    metadata = manifest()
    version = metadata["upstream"]["tag"]
    selected = (
        tree
        if isinstance(tree, YleafTree)
        else ensure_tree(
            tree,
            build,
            library,
            None if pos_file else ("ancient" if ancient else "regular"),
        )
    )
    logging.info(
        "%s; tables %s; build %s; tree %s", CREDIT, version, build, selected.label
    )
    markers, marker_file, panel_source, polarity = _load_tree_markers(
        selected, build, ancient, pos_file
    )
    suggest_ancient = (
        engine != "callysnps"
        and not ancient
        and pos_file is None
        and selected.has_distinct_ancient_panel(build)
    )
    extra_loaded: list[tuple[YleafTree, list[Marker]]] = []
    for extra in extra_trees:
        resolved_extra = (
            extra
            if isinstance(extra, YleafTree)
            else ensure_tree(
                extra,
                build,
                library,
                "ancient" if ancient else "regular",
            )
        )
        extra_markers, _, _, _ = _load_tree_markers(
            resolved_extra, build, ancient, None
        )
        extra_loaded.append((resolved_extra, extra_markers))
    all_positions = {m.pos for m in markers}
    for _, extra_markers in extra_loaded:
        all_positions.update(m.pos for m in extra_markers)
    predictor = Predictor(
        selected.tree_file, selected.qc if engine == "yleaf" else None
    )
    sample = input_path.name
    for suffix in (*VCF_SUFFIXES, ".bcf", ".bam", ".cram", *CFASTA_SUFFIXES):
        if sample.lower().endswith(suffix):
            sample = sample[: -len(suffix)]
            break
    if microarray:
        sample = microarray.sample
        # One probe stands for one read, so read-count thresholds don't apply.
        min_reads = 1
    folder = output / sample
    folder.mkdir(exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="work-", dir=output) as temp:
            reference_sequence = None
            if is_vcf:
                if not no_ref_inference:
                    assert reference is not None
                    reference_sequence = _reference_sequence(reference)
                calls, has_reference_evidence, marker_depths = _query_vcf(
                    input_path,
                    positions=all_positions,
                    reference_sequence=reference_sequence,
                    min_quality=quality,
                    min_reads=1 if engine == "callysnps" else min_reads,
                    majority=50 if engine == "callysnps" else majority,
                    work=Path(temp),
                    measure_marker_depth=suggest_ancient,
                    sample=vcf_sample,
                )
                if not has_reference_evidence:
                    warn(
                        "y_reference_evidence_missing",
                        "No callable reference evidence was found at the Y markers. Results may be "
                        "incomplete; use a gVCF or all-sites VCF. Missing sites "
                        "are not confirmed callable.",
                    )
                if assume_reference:
                    assert reference_sequence is not None
                    warn(
                        "y_reference_assumed",
                        "Assuming the reference at absent Y markers for upstream "
                        "Yleaf compatibility; this can bias the haplogroup.",
                    )
                    for pos in all_positions:
                        if pos <= len(reference_sequence):
                            calls.setdefault(
                                pos,
                                Call(
                                    reference_sequence[pos - 1],
                                    0,
                                    100.0,
                                    assumed_reference=True,
                                ),
                            )
                total_reads = "VCF"
            elif microarray:
                calls = microarray.for_markers(markers).calls
                total_reads = "microarray"
                marker_depths = {}
            elif is_cfasta:
                calls, total_reads = _cfasta_calls(
                    input_path, all_positions, min_reads=min_reads
                )
                marker_depths = {}
            else:
                calls, total_reads = _alignment_calls(
                    input_path, all_positions, Path(temp), reference, quality
                )
                marker_depths = (
                    {pos: call.reads for pos, call in calls.items() if call.reads > 0}
                    if suggest_ancient
                    else {}
                )
            if (
                marker_depths
                and (depth := median(marker_depths.values())) < LOW_PASS_Y_MARKER_READS
            ):
                warn(
                    "y_low_pass",
                    f"Low Y marker depth (median {depth:g} reads at covered markers). "
                    "For placement on the current tree, try --ancient and review --min-reads. "
                    "Low-pass Y calls are not suitable for finding new branches.",
                    median_marker_reads=depth,
                )
            if engine == "callysnps":
                _callysnps_report(
                    output,
                    selected,
                    [(selected, markers), *extra_loaded],
                    calls,
                    build=build,
                    marker_file=marker_file,
                    panel_source=panel_source,
                    polarity=polarity,
                    min_reads=min_reads,
                    quality=quality,
                    ancient=ancient,
                    reference_inference=is_vcf and not no_ref_inference,
                    assume_reference=assume_reference,
                    sample_age=sample_age,
                    tmrca_file=tmrca_file,
                )
                return prediction
            passing, failed = match_markers(
                markers,
                calls,
                min_reads=min_reads,
                majority=majority,
                report_absence=is_vcf or is_cfasta,
            )
        ordered = write_marker_tables(folder, sample, predictor.tree, passing, failed)
        haplotypes = link_markers(
            (str(o.marker.pos), o.marker.name, o.marker.haplogroup, o.state)
            for o in ordered
        )
        counts = Counter(o.description for o in failed)
        if is_vcf and failed:
            warn(
                "y_evidence_rejected",
                f"{len(failed)} Y markers are unknown or failed evidence QC; see {folder / (sample + '.fmf')}.",
                counts=json.dumps(counts, sort_keys=True),
            )
        (folder / f"{sample}.info").write_text(
            f"Total of mapped reads: {total_reads}\n"
            f"Markers with haplogroup information: {len(passing)}\n"
            f"Markers without haplogroup information: {len(failed)}\n"
            + "".join(f"{key}: {value}\n" for key, value in counts.items()),
            encoding="utf-8",
            newline="\n",
        )
        if engine == "clade-finder" or cross_check:
            _clade_finder_report(
                output,
                selected,
                [(selected, markers), *extra_loaded],
                calls,
                build=build,
                marker_file=marker_file,
                panel_source=panel_source,
                polarity=polarity,
                min_reads=min_reads,
                majority=majority,
                quality=quality,
                ancient=ancient,
                reference_inference=is_vcf and not no_ref_inference,
                assume_reference=assume_reference,
                microarray=microarray,
            )
        if engine == "clade-finder":
            return prediction
        scores = predictor.predict(haplotypes, min_score)
        primary_row = prediction_row(sample, haplotypes, scores, total_reads)
        tree_calls = [_tree_call_record(selected, primary_row, report=prediction)]
        called = [(selected, predictor.tree, scores.haplogroup)]
        for extra_tree, extra_markers in extra_loaded:
            extra_passing, _ = match_markers(
                extra_markers,
                calls,
                min_reads=min_reads,
                majority=majority,
                report_absence=is_vcf or is_cfasta,
            )
            extra_predictor = Predictor(extra_tree.tree_file, extra_tree.qc)
            extra_ordered = order_markers(extra_predictor.tree, extra_passing)
            extra_haplotypes = link_markers(
                (str(o.marker.pos), o.marker.name, o.marker.haplogroup, o.state)
                for o in extra_ordered
            )
            extra_scores = extra_predictor.predict(extra_haplotypes, min_score)
            extra_row = prediction_row(
                sample, extra_haplotypes, extra_scores, total_reads
            )
            extra_prediction = output / f"out.{extra_tree.id}.hg"
            with extra_prediction.open("w", encoding="utf-8", newline="") as stream:
                extra_writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
                extra_writer.writerow(PREDICTION_HEADER)
                extra_writer.writerow(extra_row)
            tree_calls.append(
                _tree_call_record(extra_tree, extra_row, report=extra_prediction)
            )
            called.append((extra_tree, extra_predictor.tree, extra_scores.haplogroup))
        with prediction.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
            writer.writerow(PREDICTION_HEADER)
            writer.writerow(primary_row)
        (output / "run.json").write_text(
            json.dumps(
                {
                    "algorithm": "Yleaf",
                    "upstream": metadata["upstream"],
                    "data_release": metadata["release_tag"],
                    "build": build,
                    "tree": selected.provenance(),
                    "tree_calls": tree_calls,
                    **(
                        {"engine_agreement": _engine_agreement(clade_report, called)}
                        if cross_check
                        else {}
                    ),
                    "prediction_marker_counts": prediction_marker_counts(
                        predictor.tree, haplotypes, scores.haplogroup
                    ),
                    "ancient": ancient,
                    "marker_panel": {
                        "source": panel_source,
                        "identifier": marker_file.name
                        if pos_file
                        else selected.identifier(marker_file),
                        "sha256": file_sha256(marker_file),
                        **({"polarity": polarity} if polarity is not None else {}),
                    },
                    "citation": CREDIT,
                    "min_reads": min_reads,
                    "base_quality": quality,
                    "base_majority": majority,
                    "min_score": min_score,
                    "reference_inference": is_vcf and not no_ref_inference,
                    "assume_reference": assume_reference,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        prediction.unlink(missing_ok=True)
        clade_report.unlink(missing_ok=True)
        raise WGSExtractError(f"Native Yleaf analysis failed: {error}") from error
    return prediction
