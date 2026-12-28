"""DeepVariant resumable stages, launchers and result publication."""

import contextlib
import glob
import hashlib
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from wgsextract_cli.api._specs.call_variants import (
    DEEPVARIANT_STEPS,
    VcfDeepvariantParams,
)
from wgsextract_cli.commands.vcf.caller_ploidy import PloidyInterval, write_intervals
from wgsextract_cli.commands.vcf.reference_evidence import publish_callset, publish_gvcf
from wgsextract_cli.core import native_deepvariant
from wgsextract_cli.core.alignment.cram_reference import (
    clear_cram_reference_caches,
    cram_reference_cache,
)
from wgsextract_cli.core.alignment.cram_staging import (
    cram_version,
    needs_cram30,
    region_intervals,
    stage_cram30,
)
from wgsextract_cli.core.atomic_output import output_publication_scope
from wgsextract_cli.core.containers import (
    host_path,
    run_container,
)
from wgsextract_cli.core.ref_library.assets import read_fai_lengths
from wgsextract_cli.core.reference_evidence import POLICY_HEADER_KEY, Provenance
from wgsextract_cli.core.resource_estimates import (
    PostprocessPlan,
)
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.steps import Decision, Step, StepJournal
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command
from wgsextract_cli.core.variant_files import ensure_vcf_indexed
from wgsextract_cli.core.vcf_output import publish_called_vcf

from .models import _container_regions, _dv_env
from .resources import _postprocess_args

_OOM_ERROR = (
    "DeepVariant ran out of memory: a process in its container was OOM-killed, "
    "so the run was stopped rather than left waiting on the killed worker. "
    "Free memory (close other jobs) or lower --threads, then rerun."
)


def compatibility_staging(
    params: VcfDeepvariantParams,
    input_file: str,
    ref: str,
    directory: Path,
    threads: str,
    region: str | None,
    *,
    native: bool,
) -> Callable[[], str] | None:
    """Validate direct mode or provide the compatibility stage for these reads."""
    if params.direct_cram31:
        if "stage_reads" in (params.force_steps or ()):
            raise UsageError(
                "--direct-cram31 has no stage_reads step; force make_examples "
                "to reread the original CRAM, or omit --direct-cram31 to stage it."
            )
        if native:
            raise UsageError(
                "wgse-deepvariant already reads CRAM 3.1 directly. "
                'Omit --direct-cram31, or set deepvariant_native = "off" '
                "to test a non-native caller."
            )
        if cram_version(input_file) != (3, 1):
            raise UsageError("--direct-cram31 requires a CRAM 3.1 input.")
        warn(
            "deepvariant_direct_cram31",
            "--direct-cram31 bypasses the CRAM 3.0 compatibility copy. "
            "The default x86-64 DeepVariant 1.10.0 and gh1100-ultima images "
            "can drop CRAM 3.1 auxiliary tags such as tp:B. Verify your "
            "caller's own decoder or rerun without this flag to use staging.",
        )
        return None
    if native or not needs_cram30(input_file):
        return None
    return partial(
        stage_cram30, input_file, ref, str(directory), threads, region,
        tool="DeepVariant",
        why="DeepVariant's x86-64 images (htslib 1.18 / htscodecs 1.5.1) "
        "have an SSE4 rANS decoder bug that can fail on valid CRAM 3.1 blocks",
    )  # fmt: skip


def _calling_region(
    region: str | None, ploidy: list[PloidyInterval], work: Path, native: bool
) -> tuple[str | None, str | None]:
    """Keep ploidy exclusions off the command line, including on decoy-rich references."""
    included = [interval for interval in ploidy if interval.ploidy]
    if not included:
        raise WGSExtractError("The sex/ploidy policy excludes every requested base.")
    if len(included) == len(ploidy):
        return region, None
    bed = write_intervals(work.parent / ".deepvariant.policy" / "regions.bed", included)
    # Google's caller splits --regions on whitespace even when the shell
    # argument is quoted. A relative path keeps whitespace out of the value.
    directory = (
        str(Path(bed).parent) if not native and any(c.isspace() for c in bed) else None
    )
    return bed, directory


def _docker_args(
    model_type: str,
    ref: str,
    reads: str,
    vcf: str,
    shards: int,
    work: Path,
    region: str | None,
    checkpoint: str | None,
    batch_size: int | None,
    postprocess: PostprocessPlan | None,
    threads: int,
    gvcf: str | None = None,
    region_directory: str | None = None,
) -> list[str]:
    """run_deepvariant's options, with the paths an image sees."""
    if region:
        region = Path(region).name if region_directory else _container_regions(region)
    args = [
        "--model_type", model_type,
        "--ref", host_path(ref),
        "--reads", host_path(reads),
        "--output_vcf", host_path(vcf),
        *(["--output_gvcf", host_path(gvcf)] if gvcf else []),
        "--num_shards", str(shards),
        "--intermediate_results_dir", host_path(str(work)),
        *(["--regions", region] if region else []),
    ]  # fmt: skip
    if checkpoint:
        args += ["--customized_model", host_path(checkpoint)]
    if batch_size is not None:
        args += ["--call_variants_extra_args", f"batch_size={batch_size}"]
    return args + _postprocess_args(postprocess, threads)


def _native_path(path: str | Path) -> str:
    """``path`` as wgse-deepvariant takes it. Its Windows build was qualified
    with forward slashes, which it also puts in the names it derives."""
    return Path(path).as_posix() if sys.platform == "win32" else str(path)


def native_directory(work: Path) -> str | None:
    """Where wgse-deepvariant runs when its selection's BED needs a relative
    path: it splits --regions on whitespace, wherever that comes from."""
    return str(work) if any(c.isspace() for c in str(work)) else None


def _native_args(
    native: native_deepvariant.NativeDeepVariant,
    ref: str,
    reads: str,
    vcf: str,
    shards: int,
    work: Path,
    region: str | None,
    batch_size: int | None,
    gpu: bool,
    threads: int,
    gvcf: str | None = None,
    regions_directory: Path | None = None,
) -> list[str]:
    """wgse-deepvariant run's options. On Linux call_variants runs on the CPU,
    or with ``gpu`` (--gpu) on an NVIDIA GPU, never silently on the CPU
    instead. A selection goes to it as one BED of
    the intervals it covers, in reference order (BED files, literals or
    both, of any size: a command line holds at most 1 MiB on macOS), named
    by its content so a changed selection reruns the stages."""
    args = [
        "run",
        f"--model_type={native.model_type}",
        f"--ref={_native_path(ref)}",
        f"--reads={_native_path(reads)}",
        f"--output_vcf={_native_path(vcf)}",
        *([f"--output_gvcf={_native_path(gvcf)}"] if gvcf else []),
        f"--num_shards={shards}",
        f"--intermediate_results_dir={_native_path(work)}",
        f"--checkpoint={_native_path(native.checkpoint.resolve())}",
        f"--small_model_path={_native_path(native.small_model.resolve())}",
    ]
    if region:
        lengths = read_fai_lengths(ref)
        intervals = region_intervals(region, lengths, "DeepVariant")
        bed = "".join(
            f"{chrom}\t{start}\t{end}\n"
            for chrom in lengths
            for start, end in intervals.get(chrom, ())
        )
        path = (
            regions_directory or work / _REGIONS
        ) / f"{hashlib.sha256(bed.encode()).hexdigest()[:16]}.bed"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(bed, encoding="utf-8", newline="\n")
        bed_path = _native_path(path)
        if native_directory(work):
            bed_path = path.relative_to(work).as_posix()
        args.append(f"--regions={bed_path}")
    if batch_size is not None:
        args.append(f"--batch_size={batch_size}")
    if sys.platform != "darwin":
        # This run's threads: the shard count a resumed run keeps may differ.
        args += [
            f"--inference_backend={'cuda' if gpu else 'cpu'}",
            f"--cpu_threads={threads}",
        ]
    return args


STEPS = DEEPVARIANT_STEPS
WORK_DIRECTORY = ".deepvariant.work"
# --reference-evidence gvcf: DeepVariant's gVCF, written by the same run.
GVCF_NAME = "deepvariant.g.vcf.gz"
_COMMAND_MARK = "***** Running the command:*****"
# Google's stage tools (/opt/deepvariant/bin/make_examples) or wgse-deepvariant's
# stage subcommands (wgse-deepvariant make_examples).
_STAGE_BINARY = re.compile(r"[/ ](make_examples|call_variants|postprocess_variants)\s")
# Settings that bound a stage's memory or CPU use but not what it writes.
_RESOURCE_FLAGS = re.compile(
    r'\s--(?:cpus|num_partitions|batch_size|cpu_threads)[= ]"?\d+"?'
)
_JOBLOG = ".make_examples.joblog"
# wgse-deepvariant's hidden record count beside each intermediate it writes
# (.cvo.tfrecord.wgse-count). It refuses an intermediate without one.
_RECORD_COUNT = ".wgse-count"
# wgse-deepvariant's selection BED, beside (not among) the stage outputs.
_REGIONS = "regions"
_DV_BIN = "/opt/deepvariant/bin"


def _migrate_image(
    journal: StepJournal, image: str, recorded: dict[str, str | None]
) -> None:
    """Read records of ``image`` from v0.8.5 to the release before #601, which
    appended Docker's image ID to it (``image@sha256:ID``), as ``recorded``,
    so their finished stages are kept. A tag whose ID has since changed was
    replaced, so its stages still rerun; a digest pin names its build (#597)."""
    legacy = re.compile(re.escape(image) + r"@(sha256:[0-9a-f]{64})")
    current_id = recorded.get("image_id")

    def migrate(params: dict[str, Any]) -> dict[str, Any]:
        match = legacy.fullmatch(str(params.get("image", "")))
        if match and "image_id" not in params:
            if current_id is None and "@" not in image:
                return params
            if current_id is None or match.group(1) == current_id:
                params.update(recorded)
        return params

    for stage in STEPS:
        journal.migrate_params(stage, migrate)


def _shard_count(journal: StepJournal, threads: int) -> int:
    """make_examples' shard count: an earlier run's, so a rerun with other
    --threads keeps its finished shards and stages (--threads then sets only
    how many run at once), unless steps are forced to rerun."""
    shards = journal.recorded_params("make_examples").get("shards")
    if not isinstance(shards, int) or any(journal.policy.forced(s) for s in STEPS):
        return threads
    if shards != threads:
        logging.info(
            f"Keeping the {shards} make_examples shards of the earlier run; "
            f"{threads} run at once."
        )
    return shards


def _checkpoint_files(checkpoint: str | None) -> dict[str, str]:
    """The files of a --checkpoint (a model directory, or a checkpoint prefix
    and the files beside it), by input role."""
    if not checkpoint:
        return {}
    path = Path(checkpoint)
    if path.is_dir():
        files = [p for p in path.rglob("*") if p.is_file()]
    else:
        files = list(path.parent.glob(glob.escape(path.name) + "*"))
        files.append(path.parent / "example_info.json")
    return {
        f"checkpoint:{p.relative_to(path if path.is_dir() else path.parent)}": str(p)
        for p in sorted(set(files))
        if p.is_file()
    }


class _Launcher:
    """Runs DeepVariant's run_deepvariant, or one of the stage commands it
    prints, on this machine or in its image."""

    def __init__(
        self,
        local: str | None,
        image: str | None,
        arm64: bool,
        paths: list[str | None],
        work: Path,
        gpu_check: Callable[[], None] | None = None,
        preflight: Callable[[], None] | None = None,
        cram_reference: tuple[str, str] | None = None,
        working_directory: str | None = None,
    ):
        self.local = local
        self.image = image
        self.arm64 = arm64
        self.paths = paths
        self.work = work
        # A GPU image's check of the GPU, before the first stage that uses it.
        self.gpu_check = gpu_check
        # A check before the first stage that runs.
        self.preflight = preflight
        self.cram_reference = cram_reference
        self.working_directory = working_directory

    def ready(self) -> None:
        """Run the preflight check once, before a stage runs."""
        if self.preflight is not None:
            check, self.preflight = self.preflight, None
            check()

    def launcher(self) -> str:
        if self.cram_reference and self.local:
            return str(Path(self.local).resolve())
        if self.working_directory and self.local and Path(self.local).is_file():
            return host_path(self.local)
        return str(self.local) if not self.image else f"{_DV_BIN}/run_deepvariant"

    def __call__(
        self,
        argv: list[str],
        *,
        capture: bool = False,
        gpu: bool = False,
        reads: bool = False,
    ) -> str:
        """Run ``argv``; ``gpu`` gives a GPU image's container the GPUs."""
        gpu = gpu and self.gpu_check is not None
        if gpu:
            assert self.gpu_check is not None
            self.gpu_check()
            self.gpu_check = lambda: None
        if not self.image:
            # stdin closed: DeepVariant's GNU parallel would read it otherwise.
            reference = (
                cram_reference_cache(*self.cram_reference, self.work)
                if reads and self.cram_reference
                else contextlib.nullcontext(None)
            )
            with reference as cache:
                env = _dv_env()
                if self.working_directory and "PATH" in env:
                    env["PATH"] = os.pathsep.join(
                        host_path(p) for p in env["PATH"].split(os.pathsep)
                    )
                if cache is not None:
                    # The native reader ignores --ref for decoding (#1061).
                    # A relative cache path avoids interpreting ':' and '%s'
                    # in the user's output directory as htslib search syntax.
                    env.update(REF_PATH=f"{cache.name}/%s", REF_CACHE="")
                result = run_command(
                    argv,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=capture,
                    cwd=self.work if cache is not None else self.working_directory,
                )
            return (result.stdout or "") if capture else ""
        if not capture:
            # Its temporary files stay out of the stage outputs beside them.
            return self._in_image(argv, self.work / ".tmp", capture, gpu)
        # Planning (also in --dry-run, which takes no lock) gets its own
        # temporary folder, away from a running stage's.
        self.work.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=".plan-", dir=self.work))
        try:
            return self._in_image(argv, tmp, capture)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _in_image(
        self, argv: list[str], tmp: Path, capture: bool, gpu: bool = False
    ) -> str:
        assert self.image is not None
        tmp.mkdir(parents=True, exist_ok=True)
        options: dict[str, Any] = {
            "gpus": gpu,
            "temporary_directory": str(tmp),
            "oom_error": None if capture else _OOM_ERROR,
            "capture_output": capture,
        }
        if self.working_directory:
            options["working_directory"] = self.working_directory
        if self.arm64:
            # Bypass community entrypoints that auto-select INT8/BF16.
            result = run_container(
                self.image, argv[1:], self.paths,
                entrypoint=argv[0], **options,
            )  # fmt: skip
        else:
            result = run_container(self.image, argv, self.paths, **options)
        return (result.stdout or "") if capture else ""


def _stage_argv(command: str, *, image: bool) -> list[str]:
    """What runs a planned stage command: bash, or on Windows, which has none,
    wgse-deepvariant itself (its commands only quote their arguments)."""
    if sys.platform == "win32" and not image:
        return shlex.split(command)
    return ["/bin/bash", "-c", command]


def _stage_commands(plan: str) -> dict[str, list[str]]:
    """The shell commands run_deepvariant --dry_run=true printed, by stage.
    Commands after postprocess_variants (reports) belong to it."""
    stages: dict[str, list[str]] = {}
    stage = None
    for chunk in plan.split(_COMMAND_MARK)[1:]:
        command = chunk.strip().split("\n\n", 1)[0].strip()
        if match := _STAGE_BINARY.search(command):
            stage = match.group(1)
        if stage is None:
            break
        stages.setdefault(stage, []).append(command)
    if list(stages) != list(STEPS[1:]):
        raise WGSExtractError(
            "Couldn't read DeepVariant's make_examples, call_variants and "
            "postprocess_variants commands from run_deepvariant --dry_run=true "
            f"(found: {', '.join(stages) or 'none'})."
        )
    return stages


def _stage_files(work: Path, claimed: set[Path]) -> list[Path]:
    """The stage outputs in ``work`` that no earlier stage wrote, with their
    record counts: a resume then reruns a stage whose counts are gone."""
    if not work.is_dir():
        return []
    return sorted(
        path
        for path in work.iterdir()
        if path.is_file()
        and (not path.name.startswith(".") or path.name.endswith(_RECORD_COUNT))
        and path not in claimed
    )


def _run_stages(
    journal: StepJournal,
    run: _Launcher,
    dv_args: list[str],
    *,
    inputs: dict[str, str | None],
    params: dict[str, Any],
    region: str | None,
    jobs: int,
    staging: Callable[[], str] | None,
    out_vcf: str,
    evidence: tuple[str, Provenance] | None = None,
    provenance: Provenance | None = None,
    preflight: Callable[[bool], None] | None = None,
    postprocess_preflight: Callable[[], object] | None = None,
    regions_directory: Path | None = None,
) -> bool:
    """Run DeepVariant stage by stage, skipping the ones an earlier run
    finished. A killed make_examples keeps its finished shards, and runs
    ``jobs`` of them at once. ``evidence``: the gVCF postprocess_variants
    also publishes, and its provenance. ``preflight`` is called once the
    stages are known, with whether none of them is kept. Returns whether
    the VCF was made or kept (not in --dry-run)."""
    work = run.work
    work.mkdir(parents=True, exist_ok=True)
    if not journal.dry_run:
        # The journal lock/orphan check precedes this; reclaim SIGKILL leftovers
        # before either the host preflight or the cache's own space check.
        clear_cram_reference_caches(work)
    try:
        plan = run([run.launcher(), *dv_args, "--dry_run=true"], capture=True)
    finally:
        if journal.dry_run:
            with contextlib.suppress(OSError):
                work.rmdir()
    if regions_directory is not None:
        # The planner reads a private BED, but journal identity uses the same
        # canonical path as an executing run (including space-free relative paths).
        private = _native_path(regions_directory)
        canonical = _native_path(work / _REGIONS)
        if native_directory(work):
            private = regions_directory.relative_to(work).as_posix()
            canonical = _REGIONS
        plan = plan.replace(private + "/", canonical + "/")
    commands = _stage_commands(plan)
    staged_vcf = work / Path(out_vcf).name
    # The gVCF and its index are outputs too, so a missing one reruns the stage.
    final_outputs = [out_vcf]
    final_params: dict[str, Any] = {"allele_case": "uppercase"}
    if provenance:
        final_params["ploidy_policy"] = hashlib.sha256(
            provenance.header().encode()
        ).hexdigest()
    if evidence:
        final_outputs += [evidence[0], evidence[0] + ".tbi"]
        # The provenance (region, ploidy exclusions) can change while the
        # stage commands don't (a woman's chrY is never called).
        header = evidence[1].header().encode()
        final_params["reference_evidence"] = hashlib.sha256(header).hexdigest()

    def step(name: str) -> Step:
        # A stage's key holds its own and every earlier stage's commands, so
        # even the final VCF, kept after the others are deleted, is redone
        # when an earlier stage's settings (such as the model) change.
        upto = STEPS[1 : STEPS.index(name) + 1]
        text = "\n".join(c for stage in upto for c in commands[stage])
        last = name == "postprocess_variants"
        return Step(
            name,
            inputs=inputs,
            outputs=final_outputs if last else (),
            params={
                **params,
                "commands": _RESOURCE_FLAGS.sub("", text),
                **(final_params if last else {}),
            },
        )

    staging_step = Step(
        "stage_reads",
        inputs={
            role: path
            for role, path in inputs.items()
            if role in ("alignment", "reference") or role.startswith("regions:")
        },
        outputs=[work / "reads" / "reads.cram", work / "reads" / "reads.cram.crai"],
        params={"region": region},
        tools=["samtools"],
    )
    stages = [
        staging_step if name == "stage_reads" else step(name)
        for name in STEPS
        if name != "stage_reads" or staging is not None
    ]
    if preflight is not None:
        checked: list[Decision] = []
        for current in stages:
            checked.append(journal.check(current, after=checked))
        preflight(all(d.run and not d.partial for d in checked))
    final = stages[-1]
    if not any(journal.policy.forced(s) for s in STEPS[:-1]):
        if not journal.check(final).run:
            journal.decide(final)
            if not journal.dry_run:
                ensure_vcf_indexed(out_vcf)
            return not journal.dry_run

    if not journal.dry_run and postprocess_preflight is not None:
        postprocess_preflight()
    decisions: list[Decision] = []
    claimed: set[Path] = set()
    for current in stages:
        name = current.name
        decision = journal.decide(current, after=decisions)
        decisions.append(decision)
        if journal.dry_run:
            continue
        if not decision.run:
            claimed |= {journal.resolve(item["path"]) for item in decision.outputs}
            continue
        # A make_examples killed with the same inputs and settings keeps the
        # shards it finished (GNU parallel's job log); anything else restarts.
        resume = name == "make_examples" and decision.partial
        if resume and not any("parallel " in c for c in commands[name]):
            # wgse-deepvariant's make_examples is one process: no shard log.
            logging.info(
                "Rerunning make_examples in full: wgse-deepvariant can't keep "
                "the shards an interrupted run finished."
            )
            resume = False
        if not resume:
            for stale in _stage_files(work, claimed):
                stale.unlink()
            with contextlib.suppress(FileNotFoundError):
                (work / _JOBLOG).unlink()
        run.ready()
        with journal.running(decision, keep_partial=resume) as handle:
            if name == "stage_reads":
                assert staging is not None
                (work / "reads").mkdir(exist_ok=True)
                staging()
                continue
            for command in commands[name]:
                if name == "make_examples":
                    # GNU parallel logs each finished shard; --resume-failed
                    # then runs only the shards a killed run didn't finish.
                    joblog = (
                        f'--jobs {jobs} --joblog "{host_path(str(work / _JOBLOG))}"'
                    )
                    if resume:
                        logging.info(
                            "Resuming make_examples: keeping the shards an "
                            "interrupted run finished."
                        )
                        joblog += " --resume-failed"
                    command = command.replace("parallel ", f"parallel {joblog} ", 1)
                run(
                    _stage_argv(command, image=bool(run.image)),
                    gpu=name == "call_variants",
                    reads=name == "make_examples",
                )
            if name == "postprocess_variants":
                _publish_variants(staged_vcf, Path(out_vcf), evidence, provenance)
                continue
            outputs = _stage_files(work, claimed)
            for path in outputs:
                handle.add_output(path)
            claimed |= set(outputs)
    if journal.dry_run:
        return False
    for name in STEPS[:-1]:
        journal.retire(name)
    shutil.rmtree(work, ignore_errors=True)
    return True


def _publish_variants(
    raw: Path,
    output: Path,
    evidence: tuple[str, Provenance] | None,
    provenance: Provenance | None,
) -> None:
    if not raw.is_file():
        raise WGSExtractError("DeepVariant failed to produce output VCF.")

    def publish_calls(target: Path) -> None:
        if provenance:
            publish_gvcf(
                str(raw), str(target), provenance, header_key=POLICY_HEADER_KEY
            )
        else:
            publish_called_vcf(str(target), source=str(raw))

    if evidence is None:
        publish_calls(output)
        return
    raw_gvcf = raw.with_name(GVCF_NAME)
    if not raw_gvcf.is_file():
        raise WGSExtractError("DeepVariant didn't write its gVCF.")
    gvcf = Path(evidence[0])
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".wgse_calls_") as work:
        staged = Path(work)
        with output_publication_scope():
            publish_calls(staged / output.name)
            publish_gvcf(str(raw_gvcf), str(staged / gvcf.name), evidence[1])
        publish_callset(staged, output, gvcf)
