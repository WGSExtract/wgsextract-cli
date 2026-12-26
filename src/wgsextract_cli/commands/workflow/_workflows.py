import contextlib
import dataclasses
import itertools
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

from wgsextract_cli.commands.workflow._results import _RUNNING as _RUNNING
from wgsextract_cli.commands.workflow._results import (
    CLINVAR_PATHOGENIC_EXPR as CLINVAR_PATHOGENIC_EXPR,
)
from wgsextract_cli.commands.workflow._results import (
    DISCOVERY_COLUMNS as DISCOVERY_COLUMNS,
)
from wgsextract_cli.commands.workflow._results import (
    SPLICEAI_HIGH_EXPR as SPLICEAI_HIGH_EXPR,
)
from wgsextract_cli.commands.workflow._results import _print as _print
from wgsextract_cli.commands.workflow._results import (
    _safe_console_text as _safe_console_text,
)
from wgsextract_cli.commands.workflow._results import _scalars
from wgsextract_cli.commands.workflow._results import (
    record_step_result as record_step_result,
)
from wgsextract_cli.commands.workflow._results import (
    run_discovery_filter as run_discovery_filter,
)
from wgsextract_cli.commands.workflow._sample import (
    filter_structural_discoveries as filter_structural_discoveries,
)
from wgsextract_cli.commands.workflow._sample import selected_annotation_input
from wgsextract_cli.commands.workflow._types import AnalyzeJob as AnalyzeJob
from wgsextract_cli.commands.workflow._types import AnalyzeResult as AnalyzeResult
from wgsextract_cli.core import online_only, reference_evidence
from wgsextract_cli.core import variant_confidence as variant_confidence
from wgsextract_cli.core.artifacts import (
    Producer,
    artifact_from_dict,
    ended_as,
    lineage_args,
    producer_from_dict,
    started_step,
    unrecorded_output,
)
from wgsextract_cli.core.config import config_args
from wgsextract_cli.core.haplogrep_trees import (
    configured_tree_step as configured_mt_tree_step,
)
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.ref_library.annotation_resolver import (
    require_annotation_fingerprint_access,
)
from wgsextract_cli.core.reference_resolver import ReferenceLibrary
from wgsextract_cli.core.results import (
    Scalar,
    current_result,
    warn,
)
from wgsextract_cli.core.results import human_output as human_output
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
)
from wgsextract_cli.core.variant_files import (
    ensure_vcf_indexed as ensure_vcf_indexed,
)
from wgsextract_cli.core.vcf_input import (
    detect_vcf_type as detect_vcf_type,
)
from wgsextract_cli.core.vcf_input import (
    vcf_workflow_annotations as vcf_workflow_annotations,
)
from wgsextract_cli.core.workspace_activity import forward_workspace_admission

# Step names for --force-step. annotate and discovery run once per VCF, as
# "annotate:<type>_<name>"; forcing the family forces each of them.
JOURNAL = "analyze.steps.json"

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


def _vcf_output_tag(vcf_path: str, v_type: str) -> str:
    stem = re.sub(r"\.(vcf(\.b?gz)?|bcf)$", "", Path(vcf_path).name, flags=re.I)
    return f"{v_type}_{stem}"


def _filename_key(name: str) -> str:
    return unicodedata.normalize("NFC", name.casefold())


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

    from wgsextract_cli.commands.annotate._chain_metadata import (
        dataset,
        skip_reason,
        vep_step_engine,
    )

    chain_mod = sys.modules.get("wgsextract_cli.commands.annotate.chain")
    skip_reason_fn = (
        getattr(chain_mod, "skip_reason", skip_reason)
        if chain_mod is not None
        else skip_reason
    )
    dataset_fn = (
        getattr(chain_mod, "dataset", dataset) if chain_mod is not None else dataset
    )
    vep_step_engine_fn = (
        getattr(chain_mod, "vep_step_engine", vep_step_engine)
        if chain_mod is not None
        else vep_step_engine
    )

    lib = ReferenceLibrary(job.ref, None, input_path=vcf_path)
    available = [a for a in annotations if not skip_reason_fn(a, lib)]
    if not available:
        anns = ",".join(annotations)
        # A discovery filter over unannotated variants would report a misleading 0.
        warn(
            "annotation_skipped",
            f"Skipping annotation and discovery for {Path(vcf_path).name}: "
            f"no annotation data is installed for {anns}. Download it with "
            "'wgsextract data get clinvar' (and the other 'ref' annotation commands).",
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
        if path := dataset_fn(ann, lib):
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
            *([vep_step_engine_fn(lib).tool] if "vep" in available else []),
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

    # 1. Inspect (detailed: shows the table and detects the sex)
    info = ["inspect", "--detailed", "--input", input_file, "--outdir", outdir]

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
        if name == "mt-haplogroup":
            from wgsextract_cli.commands.lineage import alignment_mito_problem

            if problem := alignment_mito_problem(input_file, job.ref):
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
            # The configured tree, its pin, and custom bundle files shape the call.
            params["tree"], tree_inputs = configured_mt_tree_step()
        else:
            from wgsextract_cli.ydna.yleaf_native.custom_trees import (
                configured_tree_step,
            )

            params["tree"], tree_inputs = configured_tree_step()
        step = subcommand_step(name, command, params, tools=tools, inputs=tree_inputs)
        try:
            run_step(journal, step, subcommand_action(command, job))
        except WGSExtractError:
            from wgsextract_cli.api._runtime import checkpoint

            checkpoint()  # a cancel that killed the tool is not a step failure
            if name == "mt-haplogroup":
                warn(
                    "mt_haplogroup_failed",
                    "No mtDNA haplogroup could be called (see above); continuing "
                    "the analysis without it.",
                    step=name,
                )
            else:
                # Too few chrY reads (low coverage) mustn't cost the variant
                # calls; the step isn't journalled, so a rerun retries it.
                warn(
                    "y_haplogroup_failed",
                    "No Y haplogroup could be called (see above); continuing "
                    "the analysis without it.",
                    step=name,
                )

    return gender
