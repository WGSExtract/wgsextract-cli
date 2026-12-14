import contextlib
import dataclasses
import itertools
import json
import logging
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from wgsextract_cli.commands.lineage import alignment_mito_problem
from wgsextract_cli.core import online_only, reference_evidence, variant_confidence
from wgsextract_cli.core.artifacts import (
    Producer,
    artifact_from_dict,
    ended_as,
    finished_step,
    lineage_args,
    producer_from_dict,
    started_step,
    unrecorded_output,
)
from wgsextract_cli.core.config import config_args
from wgsextract_cli.core.haplogrep_trees import configured_tree_spec
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.ref_library.annotation_resolver import (
    require_annotation_fingerprint_access,
)
from wgsextract_cli.core.reference_resolver import ReferenceLibrary
from wgsextract_cli.core.result_card import CARD_ROLE
from wgsextract_cli.core.results import Scalar, current_result, human_output, warn
from wgsextract_cli.core.steps import Decision, Step, StepJournal, StepRun
from wgsextract_cli.core.temp_directory import (
    configured_temp_directory,
    scratch_parent,
)
from wgsextract_cli.core.utils import (
    WGSExtractError,
    run_command,
)
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    ensure_vcf_indexed,
)
from wgsextract_cli.core.workspace_activity import forward_workspace_admission

from ._analyze_sample import filter_structural_discoveries, selected_annotation_input
from ._analyze_types import AnalyzeJob as AnalyzeJob
from ._analyze_types import AnalyzeResult as AnalyzeResult


def _safe_console_text(value: object) -> str:
    text = str(value)
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"  # None: pythonw
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        return text.encode(encoding, errors="replace").decode(encoding)
    return text


def _print(value: object = "") -> None:
    human_output(_safe_console_text(value))


# Step names for --force-step. annotate and discovery run once per VCF, as
# "annotate:<type>_<name>"; forcing the family forces each of them.
JOURNAL = "analyze.steps.json"

# The step running now: its subcommands' result documents add the files they
# read (annotation data, the reference) to its inputs.
_RUNNING: ContextVar[StepRun | None] = ContextVar("analyze_step", default=None)
_RESOLVED_REF: ContextVar[dict[str | None, str | None] | None] = ContextVar(
    "analyze_resolved_ref", default=None
)


@contextlib.contextmanager
def resolved_reference_scope() -> Iterator[None]:
    """Reuse BAM-derived reference-library lookup across steps of one run."""
    token = _RESOLVED_REF.set({})
    try:
        yield
    finally:
        _RESOLVED_REF.reset(token)


@contextlib.contextmanager
def _captured(handle: StepRun) -> Iterator[None]:
    """Record in ``handle`` the outputs and metrics the step adds to this run's
    result, so a later run that skips the step can report them again."""
    result = current_result()
    before = {record.path for record in result.outputs}
    metrics = dict(result.metrics)
    confidence = (result.details or {}).get("confidence", [])
    assert isinstance(confidence, list)
    confidence_before = len(confidence)
    warnings_before = len(result.warnings)
    inputs_before = {record.path for record in result.inputs}
    token = _RUNNING.set(handle)
    try:
        yield
    finally:
        _RUNNING.reset(token)
    for record in result.outputs:
        if record.path not in before and Path(record.path).exists():
            artifact = result.lineage.carried.get(record.path)
            run = result.run
            handle.add_output(
                record.path,
                role=record.role,
                result_kind=record.kind,
                result_metrics=record.metrics,
                result_artifact=dataclasses.asdict(artifact) if artifact else None,
                # Written in this process: this run is its producer.
                result_producer=dataclasses.asdict(
                    Producer(run.id, run.root, result.command, run.step)
                ),
            )
    handle.metrics["result_metrics"] = {
        name: value for name, value in result.metrics.items()
        if metrics.get(name, object()) != value
    }  # fmt: skip
    confidence = (result.details or {}).get("confidence", [])
    assert isinstance(confidence, list)
    handle.metrics["result_confidence"] = confidence[confidence_before:]
    handle.metrics["result_warnings"] = [
        dataclasses.asdict(warning) for warning in result.warnings[warnings_before:]
    ]
    handle.metrics["result_inputs"] = [
        {"path": record.path, "role": record.role}
        for record in result.inputs
        if record.path not in inputs_before
    ]


def _replay(journal: StepJournal, decision: Decision) -> None:
    """Report a skipped step's outputs and metrics as its run did."""
    result = current_result()
    for item in decision.outputs:
        if item.get("role"):
            path = journal.resolve(item["path"])
            artifact = artifact_from_dict(item.get("result_artifact"))
            producer = producer_from_dict(item.get("result_producer"))
            if artifact is None and producer is None:
                artifact = unrecorded_output(path, item["role"])
            result.add_output(
                path,
                item["role"],
                kind=item.get("result_kind"),
                metrics=_scalars(item.get("result_metrics")),
                artifact=artifact,
                producer=producer,
            )
    result.add_metrics(**_scalars(decision.metrics.get("result_metrics")))
    confidence = decision.metrics.get("result_confidence")
    if confidence:
        details = dict(result.details or {})
        previous = details.get("confidence", [])
        assert isinstance(previous, list)
        details["confidence"] = [*previous, *confidence]
        result.set_details(details)
    for warning in decision.metrics.get("result_warnings", []):
        result.warn(
            warning["code"], warning["message"], **_scalars(warning.get("details"))
        )
    for record in decision.metrics.get("result_inputs", []):
        result.add_input(journal.resolve(record["path"]), record["role"])


def run_step(
    journal: StepJournal,
    step: Step,
    action: Callable[[StepRun], None],
    *,
    after: Sequence[Decision] = (),
    clean: Sequence[Path] = (),
) -> tuple[Decision, dict[str, Any]]:
    """Run ``action`` as ``step`` unless an earlier run completed it; returns
    the decision and the step's metrics (from this run or the recorded one).

    ``clean``: work folders deleted before the step reruns, so a subcommand
    can't reuse what an earlier attempt left there (kept when the same
    attempt is resumed).
    """
    result = current_result()
    decision = journal.decide(step, after=after)
    if not decision.run:
        _replay(journal, decision)
        result.run.record_step(step.name, decision.metrics, decision.reason, "reused")
        return decision, decision.metrics
    if journal.dry_run:
        return decision, decision.metrics
    if not decision.partial:
        for folder in clean:
            shutil.rmtree(folder, ignore_errors=True)
    handle: StepRun | None = None
    try:
        with journal.running(decision) as handle, _captured(handle):
            action(handle)
            if not handle.metrics.get("result_runs"):
                # Done in this process: this run did the step's work.
                handle.metrics["result_runs"] = [result.run.this_run(result.command)]
    except BaseException as error:
        if handle is not None:
            # A step that failed before starting a command failed in this run.
            handle.metrics.setdefault(
                "result_runs", [result.run.this_run(result.command)]
            )
            outcome = ended_as(error)
            result.run.record_step(step.name, handle.metrics, decision.reason, outcome)
        raise
    assert handle is not None
    result.run.record_step(step.name, handle.metrics, decision.reason, "ok")
    return decision, handle.metrics


def subcommand_action(command: list[str], job: AnalyzeJob) -> Callable[[StepRun], None]:
    """A step action that runs the wgsextract subcommand ``command``."""

    def action(handle: StepRun) -> None:
        run_cli_subcommand(command, job)

    return action


def _step_params(job: AnalyzeJob, command: Sequence[str]) -> dict[str, Any]:
    """What shapes a subcommand step's output: its command line and --ref."""
    return {"command": list(command), "ref": job.ref}


_SV_NAME_TOKENS = {"sv", "svs", "pbsv", "sniffles"}


def detect_vcf_type(vcf_path: str) -> str:
    """Guess SNV/InDel, CNV, or SV from file-name tokens (e.g. sample_sv.vcf.gz)."""
    tokens = set(re.split(r"[^a-z0-9]+", Path(vcf_path).name.lower()))
    if "cnv" in tokens:
        return "cnv"
    if tokens & _SV_NAME_TOKENS:
        return "sv"
    return "snp-indel"


def vcf_workflow_annotations(vcf_type: str) -> tuple[str, ...]:
    if vcf_type == "snp-indel":
        return (
            "clinvar", "revel", "phylop", "cadd", "gerp", "gnomad",
            "spliceai", "alphamissense", "pharmgkb", "vep",
        )  # fmt: skip
    return "clinvar", "gnomad"  # CNVs and SVs


def _vcf_output_tag(vcf_path: str, v_type: str) -> str:
    stem = re.sub(r"\.(vcf(\.b?gz)?|bcf)$", "", Path(vcf_path).name, flags=re.I)
    return f"{v_type}_{stem}"


def _filename_key(name: str) -> str:
    return unicodedata.normalize("NFC", name.casefold())


# bcftools `~` uses POSIX basic regex: "|" and "()" are literals, so match each
# SpliceAI delta score >= 0.8 (fields are "|0.85|" or "|1.00|") separately.
# INFO annotations copied into the discovery confidence table, when present.
DISCOVERY_COLUMNS = (
    "CLNSIG", "CLNDN", "GNOMAD_AF", "REVEL", "SpliceAI", "am_pathogenicity",
)  # fmt: skip
CLINVAR_PATHOGENIC_EXPR = (
    'INFO/CLNSIG ~ "Pathogenic" || INFO/CLNSIG ~ "Likely_pathogenic"'
)
SPLICEAI_HIGH_EXPR = 'INFO/SpliceAI ~ "[|]0[.][89]" || INFO/SpliceAI ~ "[|]1[.]0"'


def run_discovery_filter(
    ann_vcf: str,
    v_type: str,
    out_vcf: str,
    thresholds: variant_confidence.Thresholds | None = None,
    samples: Sequence[str | None] = (),
    called: str | None = None,
    clinvar: str | None = None,
    reference: str | None = None,
    sample: str | None = None,
) -> int:
    """Dynamically builds filter based on type and headers."""
    try:
        res_h = run_command(
            ["bcftools", "view", "-h", ann_vcf],
            capture_output=True,
        )
        header = res_h.stdout
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        logging.warning(
            f"Annotation header inspection failed; using baseline filter: {e}"
        )
        header = ""

    # Build Logic: Rare OR Pathogenic OR High Impact
    filters = []

    def has_info(tag: str) -> bool:
        # INFO only: a FORMAT tag of the same name (FORMAT/AF) isn't filterable.
        return f"##INFO=<ID={tag}," in header

    # Rare, by gnomAD's population frequency. (A caller's own INFO/AF is the
    # frequency within its call set, 0.5 or 1 for one person, so it isn't used.)
    if has_info("GNOMAD_AF"):
        filters.append('INFO/GNOMAD_AF < 0.01 || INFO/GNOMAD_AF == "."')

    # Pathogenic
    if has_info("CLNSIG"):
        filters.append(CLINVAR_PATHOGENIC_EXPR)

    if v_type == "snp-indel":
        if has_info("REVEL"):
            filters.append("INFO/REVEL > 0.7")
        if has_info("SpliceAI"):
            filters.append(SPLICEAI_HIGH_EXPR)
        if has_info("am_pathogenicity"):
            filters.append("INFO/am_pathogenicity > 0.7")

    # Combine with OR
    if filters:
        filter_expr = " || ".join(filters)
    else:
        filter_expr = "QUAL > 30"

    _print(f"Applying Discovery Filter: {filter_expr}")

    if v_type != "snp-indel":
        # Structural and copy-number calls carry no per-allele read evidence
        # the confidence rules understand, so they are filtered unlabelled.
        try:
            filter_structural_discoveries(ann_vcf, out_vcf, header, filter_expr, sample)
            ensure_vcf_indexed(out_vcf)
            res = run_command(["bcftools", "view", "-H", out_vcf], capture_output=True)
        except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
            raise WGSExtractError(f"Discovery filter failed for {v_type}: {e}") from e
        count = len(res.stdout.strip().split("\n")) if res.stdout.strip() else 0
        _print(f"Found {count} significant variants.")
        current_result().add_output(
            out_vcf, "significant_variants", metrics={"variants": count}
        )
        return count

    columns = tuple(tag for tag in DISCOVERY_COLUMNS if has_info(tag))
    try:
        summary = variant_confidence.label_vcf(
            ann_vcf,
            out_vcf,
            thresholds or variant_confidence.thresholds_from(),
            include=filter_expr,
            summary_columns=columns,
            samples=samples,
            sample=sample,
        )
        if called is not None:
            # The reference evidence of the caller's VCF: at the significant
            # calls, and at the ClinVar pathogenic sites the filter looked for.
            from wgsextract_cli.commands.annotate.clinvar_revel import pathogenic_sites

            with tempfile.TemporaryDirectory(
                prefix=".wgse_evidence_", dir=Path(out_vcf).parent
            ) as work:
                sites = (
                    pathogenic_sites(clinvar, CLINVAR_PATHOGENIC_EXPR, reference, work)
                    if clinvar and reference and has_info("CLNSIG")
                    else None
                )
                variant_confidence.add_reference_evidence(
                    summary, called, work, clinvar_sites=sites, reference=reference
                )
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        raise WGSExtractError(f"Discovery filter failed for {v_type}: {e}") from e
    count = summary.records
    _print(f"Found {count} significant variants.")
    counts = ", ".join(
        f"{summary.counts[label]} {label}" for label in variant_confidence.LABELS
    )
    _print(f"Confidence of the {summary.carried} carried calls: {counts}.")
    table = re.sub(r"\.vcf\.gz$", ".confidence.tsv", out_vcf)
    variant_confidence.write_table(
        table, summary, columns, f"Significant {v_type} variants"
    )
    variant_confidence.record(
        summary,
        output=out_vcf,
        role="significant_variants",
        what=f"significant {v_type} calls",
        table=table,
        clinical=variant_confidence.clinical_count(summary),
    )
    return count


def run_cli_subcommand(
    cmd_args: list[str], job: AnalyzeJob, *, transient_input: str | None = None
) -> dict[str, Scalar]:
    """Run a wgsextract subcommand and return its reported metrics."""
    cmd = [
        sys.executable,
        "-m",
        "wgsextract_cli.main",
        *config_args(keep_awake=job.keep_awake),
        *online_only.child_args(),
        *cmd_args,
    ]

    # Use explicit ref if provided, otherwise resolve from env/defaults
    ref_path = job.ref
    if not ref_path:
        # Try to resolve for BAM/CRAM inputs
        input_path = job.input
        resolved_cache = _RESOLVED_REF.get()
        if resolved_cache is not None and input_path in resolved_cache:
            ref_path = resolved_cache[input_path]
        else:
            md5_sig = (
                calculate_bam_md5(input_path, None)
                if input_path and input_path.lower().endswith((".bam", ".cram"))
                else None
            )
            lib = ReferenceLibrary(None, md5_sig, input_path=input_path)
            ref_path = lib.root
            if resolved_cache is not None:
                resolved_cache[input_path] = ref_path

    if ref_path:
        cmd.extend(["--ref", ref_path])

    if job.threads:
        cmd.extend(["--threads", str(job.threads)])
    if job.debug:
        cmd.append("--debug")

    # The step writes its result document to a file rather than with --json,
    # which would silence the tables and results it prints for the user.
    outdir = None
    if "--outdir" in cmd_args:
        outdir = Path(cmd_args[cmd_args.index("--outdir") + 1])
        outdir.mkdir(parents=True, exist_ok=True)
    metrics: dict[str, Scalar] = {}
    with _stage_dir(outdir) as stage:
        result_file = Path(stage, "result.json")
        cmd.extend(["--result-file", str(result_file)])
        running = _RUNNING.get()
        step = running.decision.step.name if running else None
        cmd += lineage_args(current_result().run, step)
        if running:
            words = itertools.takewhile(lambda word: word[:1] != "-", cmd_args)
            started_step(running.metrics, " ".join(words))
        try:
            run_command(forward_workspace_admission(cmd))
        except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
            record_step_result(result_file, transient_input=transient_input)
            logging.warning(f"Subcommand failed: {' '.join(cmd)}. Error: {e}")
            raise WGSExtractError("Subcommand failed: " + " ".join(cmd)) from e
        metrics = record_step_result(result_file, transient_input=transient_input)
    return metrics


@contextlib.contextmanager
def _stage_dir(outdir: Path | None) -> Iterator[str]:
    """A folder for a step's result document. Each step has its own, so the
    one a killed run left is removed when that step reruns."""
    running = _RUNNING.get()
    if running is None or outdir is None:
        with tempfile.TemporaryDirectory(
            dir=scratch_parent(outdir) if outdir else configured_temp_directory(),
            prefix=".wgse-step-",
        ) as temp:
            yield temp
        return
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", running.decision.step.name)
    stage = outdir / f".wgse-step-{name}"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir()
    try:
        yield str(stage)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _scalars(values: object) -> dict[str, Scalar]:
    if not isinstance(values, dict):
        return {}
    return {
        str(key): value
        for key, value in values.items()
        if value is None or isinstance(value, str | int | float | bool)
    }


def record_step_result(
    document: Path, *, transient_input: str | None = None
) -> dict[str, Scalar]:
    """Carry a step's result document into this run's: its manifest, its
    outputs with their metrics and its warnings with their details. Return
    the step's top-level metrics separately."""
    try:
        step = json.loads(document.read_text(encoding="utf-8"))
        command = str(step["command"])
        outputs = list(step.get("outputs") or [])
        warnings = list(step.get("warnings") or [])
        inputs = list(step.get("inputs") or [])
        # Callers record their resolved FASTA as provenance, not as an input.
        reference = (step.get("provenance") or {}).get("reference") or {}
        if isinstance(reference, dict) and reference.get("path"):
            inputs.append({"role": "reference", "path": reference["path"]})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}
    if running := _RUNNING.get():
        temporary = Path(transient_input).resolve().parent if transient_input else None
        declared = {
            str(Path(p).absolute()) for p in running.decision.step.inputs.values() if p
        }
        for item in inputs:
            path = item.get("path") if isinstance(item, dict) else None
            if (
                path
                and str(Path(path).absolute()) not in declared
                and (
                    temporary is None
                    or not Path(path).resolve().is_relative_to(temporary)
                )
            ):
                running.add_input(f"{item.get('role') or 'input'}:{path}", path)
    result = current_result()
    child = step.get("run")
    child = child if isinstance(child, dict) else {}
    if running:
        status = step.get("status") or "ok"
        finished_step(running.metrics, child.get("id"), command, status)
    if step.get("manifest"):
        result.add_output(step["manifest"], "step_manifest", kind="json")
    for output in outputs:
        # A step's card describes that step; the analyze run gets its own.
        if (
            isinstance(output, dict)
            and output.get("path")
            and output.get("role")
            and output.get("role") != CARD_ROLE
        ):
            result.add_output(
                output["path"],
                output["role"],
                kind=output.get("kind"),
                metrics=_scalars(output.get("metrics")),
                artifact=artifact_from_dict(output.get("artifact")),
            )
    for item in warnings:
        if isinstance(item, dict) and item.get("code"):
            # The step already logged it; record it without logging it twice.
            details = {**_scalars(item.get("details")), "step": command}
            result.warn(str(item["code"]), str(item.get("message", "")), **details)
    return _scalars(step.get("metrics"))


def run_vcf_workflow(
    job: AnalyzeJob,
    vcf_path: str,
    v_type: str,
    outdir: str,
    journal: StepJournal,
    after: Sequence[Decision] = (),
    *,
    output_tag: str | None = None,
) -> AnalyzeResult | None:
    """Annotates and filters a single VCF file based on its type, as the
    steps annotate and discovery. ``after``: the step that made the VCF."""
    tag = output_tag or _vcf_output_tag(vcf_path, v_type)
    _print(f"\nSub-Stage: Processing {v_type.upper()} ({Path(vcf_path).name})")

    annotations = vcf_workflow_annotations(v_type)

    # Imported here: annotate.chain -> _vep_run imports detect_vcf_type from this module.
    from wgsextract_cli.commands.annotate.chain import (
        dataset,
        skip_reason,
        vep_step_engine,
    )

    lib = ReferenceLibrary(job.ref, None, input_path=vcf_path)
    available = [a for a in annotations if not skip_reason(a, lib)]
    if not available:
        anns = ",".join(annotations)
        # A discovery filter over unannotated variants would report a misleading 0.
        warn(
            "annotation_skipped",
            f"Skipping annotation and discovery for {Path(vcf_path).name}: "
            f"no annotation data is installed for {anns}. Download it with "
            "'wgsextract ref clinvar' (and the other 'ref' annotation commands).",
            annotation=anns,
            reason="no annotation data installed",
            path=str(vcf_path),
        )
        return None
    anns = ",".join(available)
    sample = job.sample_bindings.get(vcf_path)

    work_dir = Path(outdir, f"work_{tag}")
    actual_ann_vcf = str(work_dir / "chain_annotated.vcf.gz")
    command = ["annotate", "chain", "--input", vcf_path,
               "--outdir", str(work_dir), "--annotations", anns]  # fmt: skip

    def annotate(handle: StepRun) -> None:
        work_dir.mkdir(parents=True, exist_ok=True)
        if sample is None:
            run_cli_subcommand(command, job)
        else:
            with selected_annotation_input(vcf_path, work_dir, sample) as selected:
                run_cli_subcommand(
                    [*command[:3], selected, *command[4:]],
                    job,
                    transient_input=selected,
                )
        if Path(actual_ann_vcf).exists():
            handle.add_output(actual_ann_vcf)

    # Updated annotation data (a new ClinVar release, an edited file in VEP's
    # cache directory) must redo the step.
    inputs = {"vcf": vcf_path}
    for ann in available:
        if path := dataset(ann, lib):
            if ann != "vep":
                require_annotation_fingerprint_access(path)
            inputs[f"dataset:{ann}"] = path
    if "cadd" in available and (indel := lib.cadd_indel_file):
        require_annotation_fingerprint_access(indel)
        inputs["dataset:cadd_indel"] = indel
    annotate_step = Step(
        f"annotate:{tag}",
        inputs=inputs,
        params={
            **_step_params(job, command),
            **({"sample": sample} if sample is not None else {}),
        },
        tools=[
            "bcftools",
            *([vep_step_engine(lib).tool] if "vep" in available else []),
        ],
    )
    annotated, _ = run_step(
        journal, annotate_step, annotate, after=after, clean=[work_dir]
    )

    discovery_vcf = str(Path(outdir, f"significant_{tag}.vcf.gz"))
    thresholds = variant_confidence.thresholds_from(job)
    discovery_inputs = {"annotated": actual_ann_vcf}
    # A gVCF published (or replaced) since redoes the step's evidence counts.
    if gvcf := reference_evidence.companion(vcf_path):
        discovery_inputs["reference_evidence"] = gvcf
    discovery_step = Step(
        f"discovery:{tag}",
        inputs=discovery_inputs,
        outputs=[discovery_vcf],
        params={
            "type": v_type,
            "thresholds": dataclasses.asdict(thresholds),
            **({"sample": sample} if sample is not None else {}),
        },
        tools=["bcftools"],
        version=2 if sample is not None and v_type != "snp-indel" else 1,
    )
    if journal.dry_run:
        journal.decide(discovery_step, after=[annotated])
        return None

    # Locate the final annotated file
    if not Path(actual_ann_vcf).exists():
        warn(
            "annotation_failed",
            f"Annotation failed for {vcf_path}",
            path=str(vcf_path),
        )
        return None

    def discover(handle: StepRun) -> None:
        count = run_discovery_filter(
            actual_ann_vcf,
            v_type,
            discovery_vcf,
            thresholds,
            samples=(vcf_path, job.input),
            called=vcf_path,
            clinvar=dataset("clinvar", lib) if "clinvar" in available else None,
            reference=lib.fasta,
            sample=sample,
        )
        handle.metrics["variants"] = count
        for index in (".tbi", ".csi"):
            if Path(discovery_vcf + index).exists():
                handle.add_output(discovery_vcf + index)

    _, metrics = run_step(journal, discovery_step, discover, after=[annotated])
    current_result().add_output(
        discovery_vcf,
        "significant_variants",
        metrics={"source_vcf": str(absolute_path(vcf_path))},
        # Made from these calls alone, not from the analysis' reads.
        sources=[vcf_path],
    )
    count = int(metrics.get("variants") or 0)
    return {"type": v_type, "input": vcf_path, "output": discovery_vcf, "count": count}


def generate_summary_report(results: Sequence[AnalyzeResult], outdir: str) -> None:
    """Prints a nice summary of all findings."""
    _print("\n" + "=" * 60)
    _print("GENOMIC ANALYSIS SUMMARY REPORT")
    _print("=" * 60)

    basenames = Counter(_filename_key(Path(res["input"]).name) for res in results)
    total_sig = 0
    for res in results:
        basename = Path(res["input"]).name
        source = res["input"] if basenames[_filename_key(basename)] > 1 else basename
        _print(f"[{res['type'].upper()}] {source}")
        _print(f"  Significant variants: {res['count']}")
        _print(f"  Results file: {res['output']}")
        total_sig += res["count"]
        _print("-" * 30)

    _print(f"\nTOTAL SIGNIFICANT VARIANTS FOUND: {total_sig}")
    _print("=" * 60 + "\n")


def run_bam_chain(
    job: AnalyzeJob, input_file: str, outdir: str, journal: StepJournal
) -> str:
    """Runs the info and lineage steps. Returns detected gender."""
    _print("\nSTAGE: BAM/CRAM Metrics & Lineage")

    def subcommand_step(
        name: str,
        command: list[str],
        params: dict[str, Any] | None = None,
        inputs: dict[str, str] | None = None,
        **extra: Any,
    ) -> Step:
        return Step(name, inputs={"input": input_file, **(inputs or {})},
                    params=_step_params(job, command) | (params or {}),
                    **extra)  # fmt: skip

    # 1. Info (detailed: shows the table and detects the sex)
    info = ["info", "--detailed", "--input", input_file, "--outdir", outdir]

    def run_info(handle: StepRun) -> None:
        # 2. The detected sex drives the lineage steps.
        handle.metrics["gender"] = run_cli_subcommand(info, job).get("sex", "Unknown")

    _, metrics = run_step(
        journal,
        subcommand_step(
            "info", info, params={"sex_from_result": True}, tools=["samtools"]
        ),
        run_info,
    )
    gender = str(metrics.get("gender") or "Unknown")

    # 3. mt-haplogroup (Haplogrep 3)
    for name, command in (
        ("mt-haplogroup", ["lineage", "mt"]),
        ("y-haplogroup", ["lineage", "y"]),
    ):
        # 4. Y-lineage only if it's NOT female
        if name == "y-haplogroup" and gender == "Female":
            logging.info("Skipping Y-lineage analysis for female genome.")
            continue
        if name == "mt-haplogroup" and (
            problem := alignment_mito_problem(input_file, job.ref)
        ):
            # A chrM mt-haplogroup can't use (hg19's Yoruba, another rotation
            # of the rCRS) has no mt haplogroup, but its variants can still be
            # called.
            warn(
                "mt_haplogroup_skipped",
                f"No mtDNA haplogroup: {problem} Continuing without it.",
                step=name,
            )
            continue
        command = [*command, "--input", input_file, "--outdir", outdir]
        tools = ["samtools", "bcftools"]
        params: dict[str, Any] = {}
        tree_inputs: dict[str, str] = {}
        if name == "mt-haplogroup":
            tools.append("haplogrep3")
            # The configured tree and its pin shape the call, too.
            params["tree"] = configured_tree_spec()
        else:
            from wgsextract_cli.ydna.yleaf_native.custom_trees import (
                configured_tree_step,
            )

            params["tree"], tree_inputs = configured_tree_step()
        step = subcommand_step(name, command, params, tools=tools, inputs=tree_inputs)
        try:
            run_step(journal, step, subcommand_action(command, job))
        except WGSExtractError:
            if name != "y-haplogroup":
                raise
            from wgsextract_cli.api._runtime import checkpoint

            checkpoint()  # a cancel that killed Yleaf is no Y haplogroup failure
            # Too few chrY reads (low coverage) mustn't cost the variant
            # calls; the step isn't journalled, so a rerun retries it.
            warn(
                "y_haplogroup_failed",
                "No Y haplogroup could be called (see above); continuing "
                "the analysis without it.",
                step=name,
            )

    return gender
