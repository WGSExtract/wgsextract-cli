"""Pure artifact and run-lineage record types plus htslib index path discovery.

Kept free of header inspection and reference-library resolution so low-level
modules (result files, working copies, configuration) do not pull in the
reference-library resolver or alignment-metadata layers.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Annotated, Literal

from wgsextract_cli.core.output_schema import Constraints

GENOMIC_KINDS = frozenset({"bam", "cram", "vcf", "bcf"})
IndexState = Literal["ready", "missing", "stale", "mismatched"]
Lifecycle = Literal["final", "intermediate", "cache", "temp"]
Origin = Literal["this_run", "recorded", "external"]
RunId = Annotated[str, Constraints(pattern="^[0-9a-f]{32}$")]
ArtifactFingerprint = Annotated[
    str | None,
    Constraints(description="wgse-fp1 fingerprint, as a file record's."),
]
_RUN_ID = re.compile("[0-9a-f]{32}")
_LIFECYCLES = ("final", "intermediate", "cache", "temp")


def new_run_id() -> str:
    return uuid.uuid4().hex


@dataclass
class ArtifactIndex:
    path: str | None
    state: Annotated[
        IndexState,
        Constraints(
            description="ready; missing; stale (older than the file and pointing "
            "at blocks it no longer has); mismatched (another file's index)."
        ),
    ]


def candidate_index_paths(path: str | os.PathLike[str], kind: str) -> tuple[Path, ...]:
    """Candidate index paths a reader may probe, in htslib's order."""
    file = Path(path)
    if kind in ("dfasta", "hfasta"):
        candidates = [Path(f"{file}.fai")]
        if file.name.lower().endswith((".gz", ".bgz")):
            candidates.append(Path(f"{file}.gzi"))
        return tuple(candidates)
    own = {"bam": ".bai", "cram": ".crai", "vcf": ".tbi"}.get(kind)
    found: list[Path] = []
    seen: set[str] = set()
    for suffix in (".csi", *([own] if own else [])):
        for candidate in (Path(f"{file}{suffix}"), file.with_suffix(suffix)):
            key = str(candidate)
            if candidate != file and key not in seen:
                seen.add(key)
                found.append(candidate)
    return tuple(found)


def index_paths(path: str | os.PathLike[str], kind: str) -> list[str]:
    """Every index a reader may use, in htslib's order: a CSI before the
    format's own (.bai, .crai or .tbi), each as ``<file><ext>`` or with the
    file's extension replaced. One this run may not read (a link out of a
    server job's folders, see :mod:`read_scope`) is neither inspected nor
    listed."""
    from wgsextract_cli.core import read_scope

    file = Path(path)
    if kind in ("dfasta", "hfasta"):
        candidate = Path(f"{file}.fai")
        if read_scope.may_follow(candidate) and candidate.is_file():
            return [str(candidate)]
        return []
    found: list[str] = []
    for candidate in candidate_index_paths(file, kind):
        if read_scope.may_follow(candidate) and candidate.is_file():
            found.append(str(candidate))
    return found


@dataclass
class ChildRun:
    """A step of this workflow and the run that did its work."""

    step: str
    run: Annotated[
        RunId | None,
        Constraints(description="The step's command run; null when it left no result."),
    ] = None
    command: str | None = None
    status: Literal["ok", "failed", "cancelled", "reused"] = "ok"
    reason: Annotated[
        str, Constraints(description="Why the step ran or was reused.")
    ] = ""


@dataclass
class RunRecord:
    """This run's identity in its workflow."""

    id: RunId = field(default_factory=new_run_id)
    root: Annotated[
        RunId | None,
        Constraints(description="The workflow's first run; this run's id at the top."),
    ] = None
    parent: Annotated[
        RunId | None, Constraints(description="The run that started this one.")
    ] = None
    step: Annotated[
        str | None, Constraints(description="This run's step in its parent.")
    ] = None
    children: list[ChildRun] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.root = self.root or self.id

    def this_run(self, command: str) -> dict[str, str]:
        return {"run": self.id, "command": command}

    def record_step(
        self,
        step: str,
        metrics: Mapping[str, object],
        reason: str,
        outcome: Literal["ok", "failed", "cancelled", "reused"],
    ) -> None:
        """List the command runs that did workflow ``step``'s work (in
        ``metrics["result_runs"]``), now or, ``reused``, in an earlier run."""
        runs = metrics.get("result_runs")
        items = (
            [r for r in runs if isinstance(r, dict)] if isinstance(runs, list) else []
        )
        for item in items or [{}]:
            status = item.get("status") if outcome != "reused" else None
            self.children.append(
                ChildRun(
                    step=step,
                    run=item.get("run"),
                    command=item.get("command"),
                    status=status
                    if status in ("ok", "failed", "cancelled")
                    else outcome,
                    reason=reason,
                )
            )

    def add_child(
        self,
        step: str,
        document: object,
        *,
        command: str,
        reason: str,
        outcome: Literal["ok", "failed", "cancelled"],
    ) -> ChildRun:
        """List the run that did ``step`` from its result ``document``; one
        that left none (it never started, or was killed) by ``outcome``."""
        document = document if isinstance(document, dict) else {}
        run = document.get("run")
        child = run.get("id") if isinstance(run, dict) else None
        status = document.get("status")
        record = ChildRun(
            step=step,
            run=child if isinstance(child, str) and _RUN_ID.fullmatch(child) else None,
            command=str(document.get("command") or command),
            status=status if status in ("ok", "failed", "cancelled") else outcome,
            reason=reason,
        )
        self.children.append(record)
        return record

    def join(self, parent: str | None, root: str | None, step: str | None) -> None:
        """Make this run the ``step`` of ``parent`` in the workflow ``root``
        (malformed ids are ignored)."""
        if not parent or not _RUN_ID.fullmatch(parent):
            return
        self.parent = parent
        self.root = root if root and _RUN_ID.fullmatch(root) else parent
        self.step = step or None


def ended_as(error: BaseException) -> Literal["failed", "cancelled"]:
    """How a step that raised ``error`` ended: ``cancelled`` with its run
    (its cancel token, an interrupt or a stop signal), else ``failed``."""
    from wgsextract_cli.core import execution_context

    token = execution_context.current().cancel
    stopped = (
        (token is not None and token.cancelled)
        or isinstance(error, KeyboardInterrupt)
        or (
            isinstance(error, SystemExit)
            and isinstance(error.code, int)
            and error.code > 128
        )
    )
    return "cancelled" if stopped else "failed"


def started_step(metrics: dict[str, object], command: str) -> None:
    """List a workflow step's ``command`` as it starts, with no run until
    its result names one (``finished_step``): one that never starts, or
    leaves no result, isn't credited to the workflow's own run."""
    runs = metrics.setdefault("result_runs", [])
    if isinstance(runs, list):
        runs.append({"run": None, "command": command})


def finished_step(
    metrics: dict[str, object], run: object, command: str, status: object
) -> None:
    """Name the run, command and status of a step's command from its result."""
    runs = metrics.setdefault("result_runs", [])
    assert isinstance(runs, list)
    entry = {"run": run, "command": command, "status": status}
    started = [r for r in runs if r.get("run") is None and "status" not in r]
    if started:
        started[-1].update(entry)
    else:
        runs.append(entry)


def lineage_args(run: RunRecord, step: str | None = None) -> list[str]:
    """The hidden global options that make a wgsextract subprocess ``step``
    of ``run``."""
    args = ["--parent-run", run.id, "--root-run", run.root or run.id]
    return args + (["--run-step", step] if step else [])


@dataclass
class Producer:
    """The run that wrote an artifact."""

    run: RunId | None
    root: RunId | None
    command: str
    step: str | None = None


@dataclass
class SourceEdge:
    """A file an artifact was made from."""

    path: str
    role: str
    fingerprint: ArtifactFingerprint = None
    producer: Annotated[
        RunId | None,
        Constraints(description="The run that wrote the source, when recorded."),
    ] = None
    lifecycle: Lifecycle | None = None
    retained: bool = True


@dataclass
class ArtifactRecord:
    """What a BAM, CRAM, VCF or BCF is, and where it came from."""

    origin: Annotated[
        Origin,
        Constraints(
            description="this_run (written by this run or one of its steps), "
            "recorded (written by the earlier run named in producer) or "
            "external (nothing is known)."
        ),
    ]
    lifecycle: Annotated[
        Lifecycle | None,
        Constraints(description="final, intermediate, cache or temp; null if unknown."),
    ] = None
    retained: Annotated[
        bool, Constraints(description="False when the run deleted it on purpose.")
    ] = True
    digest_kind: Annotated[
        Literal["full", "sampled"] | None,
        Constraints(description="Whether the fingerprint read the whole file."),
    ] = None
    assembly: Annotated[
        str | None,
        Constraints(description="hg19, hg38 or t2t from the header's chr1 length."),
    ] = None
    reference: Annotated[
        ArtifactFingerprint,
        Constraints(description="Fingerprint of the FASTA it was made with."),
    ] = None
    samples: list[str] = field(default_factory=list)
    index: ArtifactIndex | None = None
    producer: Producer | None = None
    sources: list[SourceEdge] = field(default_factory=list)
    called_from: Annotated[
        list[SourceEdge],
        Constraints(
            description="For a VCF or BCF: the reads wgsextract called it from, "
            "directly or through filters and annotations that kept their "
            "samples, so its samples are those reads' @RG SM; empty when unknown."
        ),
    ] = field(default_factory=list)


_SOURCE_EDGE_FIELDS = frozenset(f.name for f in fields(SourceEdge))


def _run_id(value: object) -> bool:
    return value is None or (isinstance(value, str) and bool(_RUN_ID.fullmatch(value)))


def producer_from_dict(value: object) -> Producer | None:
    """A producer read back from a document; None for a malformed one."""
    if not (
        isinstance(value, dict)
        and set(value) <= {"run", "root", "command", "step"}
        and _run_id(value.get("run"))
        and _run_id(value.get("root"))
        and isinstance(value.get("command"), str)
        and isinstance(value.get("step"), str | None)
    ):
        return None
    return Producer(
        value.get("run"),
        value.get("root"),
        value["command"],
        value.get("step"),
    )


def _edges(value: object) -> list[SourceEdge]:
    """Edges read back from a document: none if any is malformed, since
    ancestry is trusted whole or not at all."""
    edges: list[SourceEdge] = []
    for item in value if isinstance(value, list) else []:
        if not (
            isinstance(item, dict)
            and item.keys() <= _SOURCE_EDGE_FIELDS
            and isinstance(item.get("path"), str)
            and isinstance(item.get("role"), str)
            and isinstance(item.get("fingerprint"), str | None)
            and _run_id(item.get("producer"))
            and item.get("lifecycle") in (*_LIFECYCLES, None)
            and isinstance(item.get("retained", True), bool)
        ):
            return []
        edges.append(SourceEdge(**item))
    return edges


def artifact_from_dict(value: object) -> ArtifactRecord | None:
    """An artifact record read back from a result document or step journal."""
    if not isinstance(value, dict):
        return None
    try:
        index = value.get("index")
        producer = value.get("producer")
        return ArtifactRecord(
            origin=value["origin"],
            lifecycle=value.get("lifecycle"),
            retained=bool(value.get("retained", True)),
            digest_kind=value.get("digest_kind"),
            assembly=value.get("assembly"),
            reference=value.get("reference"),
            samples=[str(s) for s in value.get("samples") or []],
            index=ArtifactIndex(**index) if isinstance(index, dict) else None,
            producer=Producer(**producer) if isinstance(producer, dict) else None,
            sources=[SourceEdge(**e) for e in value.get("sources") or []],
            called_from=_edges(value.get("called_from")),
        )
    except (KeyError, TypeError):
        return None
