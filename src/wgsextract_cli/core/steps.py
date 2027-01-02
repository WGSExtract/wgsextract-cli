"""Step-level resume for long multi-step workflows.

A workflow (realign, DeepVariant, workflow run) runs as named steps.
Each step declares its inputs, outputs, params and tools. When a step
finishes, the step journal (``<output>.steps.json``, beside the workflow's
main output) records:

- a key from the step's params, tool versions and definition version
- each input's identity and, when an earlier step made it, that step's run
- each output's identity (for a directory, its files or declared members)

A file's identity is its size, mtime and a digest: a full SHA-256 up to
``FULL_DIGEST_LIMIT``, recomputed at every check, and above it sampled blocks
trusted only while the mtime is unchanged. A directory's is every file's
relative path, size and mtime. See docs/step-resume.md.

On a later run the step is skipped when its key matches, its inputs are
unchanged, the steps that made them haven't rerun, and every output is still
the one it wrote. Otherwise it reruns, and the log says why. A step is marked
``running`` before it starts and ``complete`` only after its outputs are
written. A run killed mid-step therefore never leaves a step that looks done.

``--force`` reruns every step and ``--force-step NAME`` one step (and so the
steps that use its outputs). ``--dry-run`` prints the plan without running
anything. The journal is held under a lock for the whole run, so two runs
can't write one output at once.

Tools run in their own process groups, so killing only wgsextract leaves
them running. Each running step therefore tags the processes it starts
(``WGSEXTRACT_STEP_RUN`` in their environment, a marker and not a setting)
and the containers (a ``wgsextract.step`` label). A rerun refuses to start
while a killed run's tagged tools or containers are alive.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any

from wgsextract_cli.core import execution_context
from wgsextract_cli.core.operation_signals import report
from wgsextract_cli.core.paths import PathInput, absolute_path
from wgsextract_cli.core.step_documents import SCHEMA as SCHEMA
from wgsextract_cli.core.step_documents import (
    CompleteStepDocument,
    DirectoryOutput,
    FileOutput,
    InputIdentity,
    JournalDocument,
    OutputDocument,
    RunningStepDocument,
    extend_output,
    journal_lock_path,
    step_key,
)
from wgsextract_cli.core.step_hygiene import RUN_TAG as RUN_TAG
from wgsextract_cli.core.step_hygiene import remove_partials, tagged_processes
from wgsextract_cli.core.step_identity import (
    METADATA_DIGEST,
    NotARegularFile,
    directory_drift,
    directory_identity,
    file_drift,
    file_identity,
    input_drift,
    strengths,
)
from wgsextract_cli.core.utils import WGSExtractError

if TYPE_CHECKING:
    from wgsextract_cli.core.remote_input import RemoteFile

JOURNAL_SUFFIX = ".steps.json"


@dataclass(frozen=True)
class ResumePolicy:
    """How a workflow treats the steps an earlier run completed."""

    restart: bool = False
    force_steps: frozenset[str] = frozenset()
    dry_run: bool = False

    def forced(self, step: str) -> str | None:
        if self.restart:
            return "--force reruns every step"
        # A step repeated per file ("annotate:sample") is forced by its family.
        if step in self.force_steps or step.split(":", 1)[0] in self.force_steps:
            return "--force-step"
        return None


RESUME_GROUP = (
    "resuming",
    "Completed steps are recorded in <output>.steps.json and skipped when "
    "a rerun's inputs, settings and tools are unchanged.",
)
RESTART_HELP = "Rerun all steps, ignoring prior completions."
DRY_RUN_HELP = "Print planned/skipped steps and exit."


def force_step_help(steps: Sequence[str]) -> str:
    return (
        "Rerun STEP and the steps that use its outputs (repeatable). "
        f"Steps: {', '.join(steps)}."
    )


def resume_policy(args: object) -> ResumePolicy:
    """The policy of parsed arguments or Params with restart, force_steps and
    dry_run (each optional)."""
    return ResumePolicy(
        restart=bool(getattr(args, "restart", False)),
        force_steps=frozenset(getattr(args, "force_steps", None) or ()),
        dry_run=bool(getattr(args, "dry_run", False)),
    )


@dataclass(frozen=True)
class Step:
    """One step of a workflow.

    ``inputs`` maps a role to the file it reads. ``outputs`` are the files the
    step must write; ``StepJournal.done`` can add outputs only known once
    the step has run. ``params`` and ``tools`` (whose versions are probed)
    shape the result. Leave out settings that don't, such as threads and
    memory. Bump ``version`` when the step's own logic changes its output.
    ``reject`` gets a finished run's metrics and says why its output can't be
    reused, if so; it is asked only when nothing else has changed.
    """

    name: str
    inputs: Mapping[str, PathInput | None] = field(default_factory=dict)
    outputs: Sequence[PathInput] = ()
    params: Mapping[str, object] = field(default_factory=dict)
    tools: Sequence[str] = ()
    version: int = 1
    reject: Callable[[Mapping[str, Any]], str | None] | None = None


@dataclass
class Decision:
    """Whether a step runs and why. ``partial`` says an earlier attempt with
    the same key was interrupted, so the step's own resumable work (such as
    DeepVariant's finished make_examples shards) may be kept."""

    step: Step
    run: bool
    reason: str
    key: str
    record: dict[str, Any] | None = None
    partial: bool = False

    @property
    def metrics(self) -> dict[str, Any]:
        return dict((self.record or {}).get("metrics") or {})

    @property
    def outputs(self) -> list[dict[str, Any]]:
        return list((self.record or {}).get("outputs") or [])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json_mapping(value: Mapping[str, object]) -> dict[str, object]:
    return {str(k): _json_value(v) for k, v in sorted(value.items())}


def _json_value(value: object) -> object:
    if isinstance(value, Mapping):
        return _json_mapping(value)
    if isinstance(value, list | tuple):
        return [_json_value(v) for v in value]
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    if value is None or isinstance(value, str | int | float | bool):
        return value
    return str(value)


def _tool_versions(tools: Sequence[str]) -> dict[str, str | None]:
    from wgsextract_cli.core.tool_versions import tool_version

    return {tool: tool_version(tool) for tool in sorted(set(tools))}


class StepJournal:
    """The step records of one workflow output; see the module docstring.

    Use as a context manager, then for each step::

        decision = journal.decide(Step("align", inputs=..., outputs=[bam]))
        if decision.run and not journal.dry_run:
            with journal.running(decision):
                ...  # write the outputs
    """

    def __init__(self, path: PathInput, workflow: str, policy: ResumePolicy):
        self.path = absolute_path(path)
        self.workflow = workflow
        self.policy = policy
        self.plan: list[dict[str, str]] = []
        self._steps: dict[str, dict[str, Any]] = {}
        self._pending: dict[str, str] = {}  # output path -> step rerunning it
        self._remote: dict[str, RemoteFile] = {}  # URL input -> its HEAD
        self._lock = contextlib.ExitStack()
        self._previous_tag: str | None = None
        self._tag_active = False

    @classmethod
    def for_output(
        cls, output: PathInput, workflow: str, policy: ResumePolicy
    ) -> StepJournal:
        return cls(Path(str(output) + JOURNAL_SUFFIX), workflow, policy)

    @property
    def dry_run(self) -> bool:
        return self.policy.dry_run

    def recorded(self, step: str) -> bool:
        """Whether any run, finished or not, has recorded ``step``."""
        return step in self._steps

    def recorded_params(self, step: str) -> dict[str, Any]:
        """The settings the last run of ``step``, finished or not, used."""
        return dict(self._steps.get(step, {}).get("params") or {})

    def migrate_params(
        self,
        step: str,
        migrate: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        version: int = 1,
        tools: Sequence[str] = (),
    ) -> None:
        """Rewrite an earlier wgsextract's record of ``step`` with
        ``migrate(params)``, re-keyed as if this version had written it, so a
        setting recorded in an older form doesn't force a rerun.

        An interrupted (running) record holds no version or tools, so it is
        keyed with the step's ``version`` and ``tools``; it is re-keyed only
        if they match it, so a resume can keep its partial work."""
        record = self._steps.get(step)
        if record is None:
            return
        old = dict(record.get("params") or {})
        params = _json_mapping(migrate(dict(old)))
        if params == old:
            return
        known = {"version": version, "tools": _tool_versions(tools)}
        keyed = {**known, **{k: record[k] for k in known if k in record}}
        if record.get("key") == self._record_key(step, keyed, old):
            record["key"] = self._record_key(step, keyed, params)
        record["params"] = params

    # --- lifecycle -------------------------------------------------------

    def __enter__(self) -> StepJournal:
        from wgsextract_cli.core.command_migration import migrate_step_journal

        if not self.dry_run:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            migrate_step_journal(self.path)
            from wgsextract_cli.core.file_lock import build_lock

            lock = str(journal_lock_path(self.path))
            try:
                self._lock.enter_context(build_lock(lock, timeout=0))
            except WGSExtractError:
                raise WGSExtractError(
                    f"Another wgsextract run is writing {self.path.parent}: its "
                    f"lock is {lock}. Wait for it to finish, or delete the lock "
                    "file if no such run exists."
                ) from None
        self._steps = self._load()
        if not self.dry_run:
            try:
                self._refuse_orphans()
            except BaseException:
                self._lock.__exit__(*sys.exc_info())
                raise
        return self

    def _refuse_orphans(self) -> None:
        tags = {
            str(record["token"])
            for record in self._steps.values()
            if record.get("status") == "running" and record.get("token")
        }
        if not tags:
            return
        from wgsextract_cli.core.containers import tagged_containers

        live = tagged_processes(tags) + tagged_containers(tags)
        if live:
            shown = ", ".join(live[:5]) + (", ..." if len(live) > 5 else "")
            raise WGSExtractError(
                f"A killed {self.workflow} run's tools are still writing "
                f"{self.path.parent}: {shown}. Wait for them to exit or stop "
                "them (kill PID; docker stop NAME), then rerun."
            )

    def _tag_processes(self, token: str | None) -> None:
        """Tag newly launched processes, or restore the previous tag on None."""
        if token is not None:
            if not self._tag_active:
                self._previous_tag = os.environ.get(RUN_TAG)
                self._tag_active = True
            os.environ[RUN_TAG] = token
        elif self._tag_active:
            if self._previous_tag is None:
                os.environ.pop(RUN_TAG, None)
            else:
                os.environ[RUN_TAG] = self._previous_tag
                if sys.platform == "win32" and self._previous_tag == "":
                    import ctypes
                    from ctypes import wintypes

                    # The Windows CRT deletes variables set to an empty value.
                    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                    set_env = kernel32.SetEnvironmentVariableW
                    set_env.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
                    set_env.restype = wintypes.BOOL
                    if not set_env(RUN_TAG, ""):
                        raise ctypes.WinError(ctypes.get_last_error())
            self._tag_active = False

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            self._tag_processes(None)
            self._summarise()
        finally:
            self._lock.__exit__(kind, error, traceback)

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            logging.warning(f"Ignoring unreadable step journal {self.path}: {error}")
            return {}
        if (
            self.dry_run
            and isinstance(document, dict)
            and document.get("schema") == SCHEMA
        ):
            from wgsextract_cli.core._command_migration_rewrite import (
                _rewrite_step_journal,
                _step_journal_needs_migration,
            )
            from wgsextract_cli.core.command_migration import RENAMED_COMMANDS

            if _step_journal_needs_migration(self.path, RENAMED_COMMANDS):
                _rewrite_step_journal(document, RENAMED_COMMANDS)
        if (
            not isinstance(document, dict)
            or document.get("schema") != SCHEMA
            or document.get("workflow") != self.workflow
            or not isinstance(document.get("steps"), dict)
        ):
            logging.warning(f"Ignoring step journal {self.path}: not a {SCHEMA} file.")
            return {}
        return {
            name: record
            for name, record in document["steps"].items()
            if isinstance(record, dict)
        }

    def _save(self) -> None:
        from wgsextract_cli.core.atomic_output import atomic_write

        document: JournalDocument = {
            "schema": SCHEMA,
            "workflow": self.workflow,
            "steps": dict(self._steps),
        }
        text = json.dumps(document, indent=2, sort_keys=True) + "\n"
        atomic_write(self.path, text.encode("utf-8"))

    def _summarise(self) -> None:
        if not self.plan:
            return
        from wgsextract_cli.core.results import current_result, human_output

        result = current_result()
        ran = sum(1 for item in self.plan if item["action"] == "run")
        result.add_metrics(
            steps_run=ran,
            steps_skipped=len(self.plan) - ran,
        )
        result.set_details(
            {**(result.details or {}), "steps": self.plan, "dry_run": self.dry_run}
        )
        if self.path.is_file() and not self.dry_run:
            if result.manifest_path() is None:
                # Interrupted before any output: name the manifest after the
                # workflow's, not ``<output>.steps.json.manifest.json``.
                result.set_manifest_stem(str(self.path).removesuffix(JOURNAL_SUFFIX))
            result.add_output(self.path, "step_journal", kind="json")
        if self.dry_run:
            width = max(len(item["step"]) for item in self.plan)
            lines = [f"{self.workflow} plan ({self.path.name}):"] + [
                f"  {item['step']:<{width}}  {item['action']:<4}  {item['reason']}"
                for item in self.plan
            ]
            human_output("\n".join(lines))

    # --- identities ------------------------------------------------------

    def _stored_path(self, path: PathInput) -> str:
        resolved = absolute_path(path)
        try:
            return resolved.relative_to(self.path.parent).as_posix()
        except ValueError:
            return str(resolved)

    def resolve(self, stored: str) -> Path:
        """The absolute path of a recorded input or output's ``path``."""
        path = Path(stored)
        return path if path.is_absolute() else self.path.parent / path

    def _producer(self, path: Path) -> str | None:
        """The complete step that wrote ``path``, if any."""
        for name, record in self._steps.items():
            if record.get("status") != "complete":
                continue
            for output in record.get("outputs") or []:
                if self.resolve(output["path"]) == path:
                    return name
        return None

    def _input(self, role: str, path: PathInput) -> InputIdentity:
        from wgsextract_cli.core.remote_input import is_url, remote_file

        if is_url(path):
            # One look per run: a failed HEAD after the step mustn't undo it.
            url = os.fspath(path)
            remote = self._remote.get(url) or self._remote.setdefault(
                url, remote_file(url)
            )
            return {
                "role": role,
                "path": remote.url,
                "size": remote.size,
                "fingerprint": remote.fingerprint,
            }
        resolved = absolute_path(path)
        item: InputIdentity = {"role": role, "path": str(resolved)}
        producer = self._producer(resolved)
        if producer:
            item["from_step"] = producer
            item["from_run"] = self._steps[producer].get("run_id")
        if resolved.is_file():
            file = file_identity(resolved)
            item["size"] = file["size"]
            item["mtime_ns"] = file["mtime_ns"]
            item["fingerprint"] = file["fingerprint"]
            item["digest"] = file["digest"]
        elif resolved.is_dir():
            directory = directory_identity(resolved)
            item["kind"] = "directory"
            item["files"] = directory["files"]
            item["size"] = directory["size"]
            item["fingerprint"] = directory["fingerprint"]
            item["digest"] = METADATA_DIGEST
        else:
            item["missing"] = True
        return item

    def _key(self, step: Step, tools: Mapping[str, str | None]) -> str:
        from wgsextract_cli.core.accession_scope import reads_differently

        workflow = self.workflow
        # Another input's names can change how a step reads its own files.
        if not execution_context.current().share_measurements or reads_differently(
            Path(path) for path in step.inputs.values() if path is not None
        ):
            workflow += " without accessions"
        return step_key(
            workflow, step.name, step.version, _json_mapping(step.params), tools
        )

    def _record_key(
        self, step: str, record: Mapping[str, Any], params: Mapping[str, Any]
    ) -> str:
        return step_key(
            self.workflow,
            step,
            record.get("version"),
            params,
            record.get("tools") or {},
        )

    # --- deciding --------------------------------------------------------

    def check(self, step: Step, *, after: Sequence[Decision] = ()) -> Decision:
        """Whether ``step`` must run, without logging or recording anything."""
        tools = _tool_versions(step.tools)
        key = self._key(step, tools)
        record = self._steps.get(step.name)

        def run(reason: str, partial: bool = False) -> Decision:
            return Decision(step, True, reason, key, record, partial)

        if forced := self.policy.forced(step.name):
            return run(forced)
        if record is None:
            return run("not run before")
        for earlier in after:
            if earlier.run:
                return run(f"step {earlier.step.name} runs before it")
        inputs = {
            role: self._input(role, path)
            for role, path in step.inputs.items()
            if path is not None
        }
        for role, item in inputs.items():
            if item["path"] in self._pending:
                return run(f"step {self._pending[item['path']]} rebuilds its {role}")
        if record.get("status") != "complete":
            same = record.get("key") == key and self._same_inputs(record, inputs)
            return run("an earlier run was interrupted during it", partial=same)
        if record.get("key") != key:
            return run(self._key_change(step, record, tools))
        checked: list[Mapping[str, Any]] = list(inputs.values())
        if changed := self._changed_input(record, inputs, checked):
            return run(changed)
        if stale := self._stale_output(step, record, checked):
            return run(stale)
        if step.reject and (rejected := step.reject(record.get("metrics") or {})):
            return run(rejected)
        finished = record.get("finished", "an earlier run")
        summary = strengths(checked)
        reason = f"complete ({finished}" + (f"; checked {summary})" if summary else ")")
        return Decision(step, False, reason, key, record)

    def _same_inputs(
        self, record: Mapping[str, Any], inputs: Mapping[str, Mapping[str, Any]]
    ) -> bool:
        recorded = {item.get("role"): item for item in record.get("inputs") or []}
        if any(
            recorded[role].get("declared", True)
            for role in recorded.keys() - inputs.keys()
        ):
            return False
        return all(
            role in recorded and input_drift(recorded[role], item) is None
            for role, item in inputs.items()
        )

    def _key_change(
        self, step: Step, record: Mapping[str, Any], tools: Mapping[str, Any]
    ) -> str:
        if record.get("version") != step.version:
            return "the step's definition changed in this wgsextract version"
        old_params = record.get("params") or {}
        params = _json_mapping(step.params)
        changed = sorted(
            name
            for name in set(old_params) | set(params)
            if old_params.get(name) != params.get(name)
        )
        if changed:
            return "settings changed: " + ", ".join(
                f"{name} {old_params.get(name)!r} -> {params.get(name)!r}"
                for name in changed
            )
        old_tools = record.get("tools") or {}
        for tool, version in tools.items():
            if old_tools.get(tool) != version:
                return f"{tool} changed: {old_tools.get(tool)} -> {version}"
        return "its settings changed"

    def _changed_input(
        self,
        record: Mapping[str, Any],
        inputs: Mapping[str, Mapping[str, Any]],
        checked: list[Mapping[str, Any]],
    ) -> str | None:
        recorded = {item.get("role"): item for item in record.get("inputs") or []}
        for role in sorted(set(recorded) - set(inputs)):
            if recorded[role].get("declared", True):
                return f"it no longer reads {role}"
        for role, item in inputs.items():
            old = recorded.get(role)
            if old is None:
                return f"it now reads {role} ({item['path']})"
            if item.get("missing"):
                return f"its {role} {item['path']} is missing"
            if item.get("from_step") and item.get("from_run") != old.get("from_run"):
                return f"step {item['from_step']} rebuilt its {role}"
            if drift := input_drift(old, item):
                return f"its {role} {item['path']} {drift}"
        # Inputs a step reported only once it ran (a child command's data files).
        for role, old in recorded.items():
            if role in inputs or old.get("declared", True):
                continue
            path = Path(old["path"])
            if not (
                path.is_file() or (old.get("kind") == "directory" and path.is_dir())
            ):
                return f"its {role} {path} is missing or changed"
            now = self._input(role, path)
            checked.append(now)
            if drift := input_drift(old, now):
                return f"its {role} {path} {drift}"
        return None

    def _stale_output(
        self,
        step: Step,
        record: Mapping[str, Any],
        checked: list[Mapping[str, Any]],
    ) -> str | None:
        outputs = {
            str(self.resolve(item["path"])): item
            for item in record.get("outputs") or []
        }
        for path in step.outputs:
            if str(absolute_path(path)) not in outputs:
                return f"it didn't record {path}"
        for name, item in outputs.items():
            path = Path(name)
            if item.get("retired"):
                return f"{path.name} was removed after use"
            if not path.exists():
                return f"{path.name} is missing"
            if item.get("kind") == "directory" or path.is_dir():
                stale = directory_drift(path, item, checked)
            else:
                try:
                    identity = file_identity(path)
                except NotARegularFile:
                    return f"{path.name} is no longer a regular file"
                checked.append(identity)
                stale = file_drift(item, identity)
                stale = stale and f"{path.name} {stale} since the step wrote it"
            if stale:
                return stale
        return None

    def decide(self, step: Step, *, after: Sequence[Decision] = ()) -> Decision:
        """``check`` the step, then log and record the decision.

        ``after``: decisions of earlier steps whose rerun reruns this one,
        for inputs not named in ``inputs`` (realign's aligner reads the
        FASTQs it extracted, but records the BAM they came from).
        """
        decision = self.check(step, after=after)
        action = "run" if decision.run else "skip"
        self.plan.append(
            {"step": step.name, "action": action, "reason": decision.reason}
        )
        if decision.run:
            for path in step.outputs:
                self._pending[str(absolute_path(path))] = step.name
            verb = "Would run" if self.dry_run else "Running"
            message = f"{verb} step {step.name}: {decision.reason}."
        else:
            message = f"Skipping step {step.name}: {decision.reason}."
        logging.info(message)
        if self.dry_run or not decision.run:
            report(
                "step",
                message,
                step=step.name,
                step_status="planned" if decision.run else "skipped",
            )
        return decision

    # --- recording -------------------------------------------------------

    @contextlib.contextmanager
    def running(
        self, decision: Decision, *, keep_partial: bool = False
    ) -> Iterator[StepRun]:
        """``start`` the step, yield, then ``finish`` it unless that raised."""
        handle = self.start(decision, keep_partial=keep_partial)
        try:
            yield handle
            self.finish(handle)
        except Exception:
            name = decision.step.name
            report(
                "step", f"Step {name} did not finish.", step=name, step_status="failed"
            )
            raise
        finally:
            self._tag_processes(None)

    def start(
        self,
        decision: Decision,
        *,
        keep_partial: bool = False,
        already_written: bool = False,
        preserve_published: bool = False,
    ) -> StepRun:
        """Mark the step running. Keep partials when the step resumes its own
        work. If another step already wrote the output, omit the running
        progress event: only bookkeeping remains. ``preserve_published`` is
        only for callers that always stage replacements: remove stale partials,
        but retain the published file and its last completed identity."""
        if self.dry_run:
            raise WGSExtractError(f"Step {decision.step.name} can't run in --dry-run.")
        step = decision.step
        interrupted = self._steps.get(step.name, {}).get("status") == "running"
        if not keep_partial:
            inputs = {absolute_path(p) for p in step.inputs.values() if p is not None}
            for path in step.outputs:
                remove_partials(path)
                # A killed attempt's file is never accepted as this run's,
                # even by a tool that skips outputs that already exist.
                resolved = absolute_path(path)
                if (
                    interrupted
                    and not preserve_published
                    and resolved.is_file()
                    and resolved not in inputs
                ):
                    logging.info(
                        f"Removing {resolved.name}, left by an interrupted run."
                    )
                    resolved.unlink()
        token = uuid.uuid4().hex
        record: RunningStepDocument = {
            "status": "running",
            "token": token,
            "key": decision.key,
            "params": _json_mapping(step.params),
            "started": _now(),
            "inputs": [
                {**self._input(role, path), "declared": True}
                for role, path in step.inputs.items()
                if path is not None
            ],
        }
        previous = self._steps.get(step.name, {})
        self._steps[step.name] = dict(record)
        if preserve_published:
            complete = (
                previous
                if previous.get("status") == "complete"
                else previous.get("last_complete")
            )
            if isinstance(complete, dict):
                self._steps[step.name]["last_complete"] = complete
        self._save()
        self._tag_processes(token)
        if not already_written:
            report(
                "step",
                f"Running step {step.name}: {decision.reason}.",
                step=step.name,
                step_status="running",
            )
        return StepRun(decision, time.monotonic())

    def finish(self, handle: StepRun) -> None:
        """Record the step complete, once its outputs are all written."""
        seconds = time.monotonic() - handle.clock
        try:
            self._complete(handle.decision, handle, seconds)
        finally:
            self._tag_processes(None)
        name = handle.decision.step.name
        message = f"Step {name} complete in {seconds:.0f} s."
        logging.info(message)
        report("step", message, step=name, step_status="succeeded")

    def _complete(self, decision: Decision, handle: StepRun, seconds: float) -> None:
        step = decision.step
        extras: dict[Path, dict[str, object]] = {}
        for path, extra in [(p, {}) for p in step.outputs] + handle.outputs:
            extras.setdefault(absolute_path(path), {}).update(extra)
        outputs: list[OutputDocument] = []
        for resolved, extra in extras.items():
            if not resolved.exists():
                raise WGSExtractError(
                    f"Step {step.name} finished without writing {resolved}."
                )
            identity: OutputDocument
            members = extra.pop("members", None)
            if resolved.is_dir():
                identity = self._directory_output(step, resolved, members)
            elif members is not None:
                raise WGSExtractError(
                    f"Step {step.name} declared members of {resolved}, a file."
                )
            else:
                try:
                    file = file_identity(resolved)
                except NotARegularFile:
                    raise WGSExtractError(
                        f"Step {step.name} wrote {resolved}, which isn't a "
                        "regular file, so it can't be recorded for resume."
                    ) from None
                identity = FileOutput(
                    path=self._stored_path(resolved),
                    size=file["size"],
                    mtime_ns=file["mtime_ns"],
                    fingerprint=file["fingerprint"],
                    digest=file["digest"],
                )
            outputs.append(extend_output(identity, extra))
        inputs: list[InputIdentity] = [
            {**self._input(role, path), "declared": True}
            for role, path in step.inputs.items()
            if path is not None
        ]
        inputs.extend(
            {**self._input(role, path), "declared": False}
            for role, path in handle.inputs
        )
        record: CompleteStepDocument = {
            "status": "complete",
            "key": decision.key,
            "version": step.version,
            "params": _json_mapping(step.params),
            "tools": _tool_versions(step.tools),
            "inputs": inputs,
            "outputs": outputs,
            "metrics": _json_mapping(handle.metrics),
            "run_id": uuid.uuid4().hex,
            "started": self._steps.get(step.name, {}).get("started", _now()),
            "finished": _now(),
            "seconds": round(seconds, 1),
        }
        self._steps[step.name] = dict(record)
        self._save()

    def _directory_output(
        self, step: Step, path: Path, members: object
    ) -> DirectoryOutput:
        contents = directory_identity(path)
        identity = DirectoryOutput(
            path=self._stored_path(path),
            kind="directory",
            files=contents["files"],
            size=contents["size"],
            fingerprint=contents["fingerprint"],
            digest=METADATA_DIGEST,
        )
        if members is None:
            return identity
        if not isinstance(members, list) or not all(
            isinstance(m, str) for m in members
        ):
            raise WGSExtractError(
                f"Step {step.name}: members of {path} must be relative paths."
            )
        identity["members"] = {}
        for member in sorted(set(members)):
            file = path / member
            if Path(member).is_absolute() or ".." in Path(member).parts:
                raise WGSExtractError(
                    f"Step {step.name}: member {member} isn't inside {path}."
                )
            if not file.is_file():
                raise WGSExtractError(
                    f"Step {step.name} finished without writing {file}."
                )
            identity["members"][Path(member).as_posix()] = file_identity(file)
        return identity

    def retire(self, step: str, paths: Sequence[PathInput] | None = None) -> None:
        """Note that ``step``'s outputs ``paths`` (default: all of them) were
        deleted on purpose after use, so later steps can still vouch for what
        they read."""
        record = self._steps.get(step)
        if not record or self.dry_run:
            return
        wanted = None if paths is None else {str(absolute_path(p)) for p in paths}
        for output in record.get("outputs") or []:
            if wanted is None or str(self.resolve(output["path"])) in wanted:
                output["retired"] = True
        self._save()


@dataclass
class StepRun:
    """A started step, and what it reports beyond its declared outputs."""

    decision: Decision
    clock: float
    outputs: list[tuple[PathInput, dict[str, object]]] = field(default_factory=list)
    inputs: list[tuple[str, PathInput]] = field(default_factory=list)
    metrics: dict[str, object] = field(default_factory=dict)

    def add_output(self, path: PathInput, **details: object) -> None:
        """Record an output beyond ``Step.outputs``. For a directory,
        ``members=[relative paths]`` declares the files it must keep; the
        rest of it is then disposable (see docs/step-resume.md)."""
        self.outputs.append((path, _json_mapping(details)))

    def add_input(self, role: str, path: PathInput) -> None:
        self.inputs.append((role, path))
