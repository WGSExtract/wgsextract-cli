"""Resolve the folders a job uses for write conflict checks."""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.api._params import (
    Params,
    effective_path_kind,
    output_directory_inputs,
    with_config_defaults,
)
from wgsextract_cli.api._ref_genomes import (
    RefIndexParams,
)
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.network_options import NETWORK_MODES
from wgsextract_cli.core.network_policy import network_mode
from wgsextract_cli.core.output_location import (
    OUTPUT_FOLDER,
    primary_input,
    writable_directory,
)
from wgsextract_cli.core.paths import is_cloud_offline_path
from wgsextract_cli.core.ref_library.assets import (
    reference_genomes_dir,
)
from wgsextract_cli.core.utils import UsageError

from . import online_only_approval
from .download_jobs import bind_destination, is_download
from .online_only_inputs import (
    OnlineOnlyInputs as OnlineOnlyInputs,
)
from .online_only_inputs import (
    online_only_input_entries as online_only_input_entries,
)
from .online_only_inputs import (
    online_only_input_paths as online_only_input_paths,
)
from .online_only_inputs import (
    skips_reference_input as skips_reference_input,
)
from .operation_specs import get_operation_spec as get_operation
from .path_guard import (
    Operation,
    PathGuard,
    RequestError,
    expand_paths,
    is_network_path,
    params_from_json,
    resolved_fastq_outputs,
)
from .preflight_sex import sex_diagnostic
from .transport import Diagnostic, JobInputs

DURABLE_BATCH_ANALYSES = ("lineage/mt", "lineage/y", "microarray/make")

# Guided and person-page jobs use private run directories even when Settings chooses the root.
_GUIDED_RUN_PREFIXES = {
    "reads/convert": "convert",
    "reads/sort": "convert",
    "reads/subset": "convert",
    "ancestry/admixture": "ancestry",
    "ancestry/relate": "relate",
    "report/hirisplex-s": "hirisplex",
    "lineage/y": "ancestry",
    "lineage/mt": "ancestry",
    "lineage/y-str": "ancestry",
    "reads/extract": "yfull",
    "consensus/dfasta": "dfasta",
    "consensus/hfasta": "hfasta",
    "microarray/identify": "chip",
}

# Operations that write fixed (non-sample-stemmed) report filenames inside outdir
# (such as haplogrep_results.txt, yleaf/hg_prediction.hg, ystr/run.json, relate.html)
# or produce per-person saved report artifacts whose disk fingerprints are verified by
# /v1/jobs?source=... . Isolate each server run under <prefix>-<job_id> whenever the
# caller omits an explicit outdir, regardless of submission surface.
ALWAYS_ISOLATED_RUN_PREFIXES: dict[str, str] = {
    "ancestry/admixture": "ancestry",
    "ancestry/relate": "relate",
    "report/hirisplex-s": "hirisplex",
    "microarray/identify": "chip",
    "lineage/y": "ancestry",
    "lineage/mt": "ancestry",
    "lineage/y-str": "ancestry",
}


def isolated_outdir_parent_and_prefix(
    op_name: str, outdir: str
) -> tuple[Path, str] | None:
    """Given an ``outdir`` already recorded as server-isolated (``isolated_outdir=True``),
    return ``(root, prefix)`` so a fresh rerun can allocate ``root / f"{prefix}-{new_id}"``
    even when the job being rerun was itself a step-resume of an earlier job ID."""
    if not outdir:
        return None
    prefixes = {
        "batch",
        *(
            p
            for p in (
                _GUIDED_RUN_PREFIXES.get(op_name),
                ALWAYS_ISOLATED_RUN_PREFIXES.get(op_name),
            )
            if p
        ),
    }
    path = Path(outdir)
    name = path.name
    for prefix in sorted(prefixes, key=len, reverse=True):
        if name.startswith(f"{prefix}-") and path.parent != path:
            return path.parent, prefix
    return None


# In precedence order: a trio's proband overrides its other inputs.
INPUT_NAMES = ("proband", "vcf_input", "input", "inputs", "r1")
# Main data inputs, not reference assets, output paths, or auxiliary options.
_DISPLAY_INPUTS = {
    *INPUT_NAMES,
    "alignment",
    "directory",
    "father",
    "gvcf",
    "input2",
    "mother",
    "paths",
    "r2",
    "vcf_inputs",
}


def display_inputs(op: str, params: Mapping[str, Any]) -> JobInputs | None:
    operation = get_operation(op)
    if operation is None:
        return None
    paths: dict[str, None] = {}
    sample_selected = False
    for field in operation.fields():
        value = params.get(field.name)
        if field.spec.sample_role == "input_selector" and value:
            sample_selected = True
        if field.name not in _DISPLAY_INPUTS or not effective_path_kind(
            op, field, params
        ):
            continue
        for path in value if isinstance(value, list) else (value,):
            if (
                isinstance(path, str)
                and os.path.isabs(path)
                and not is_network_path(path)
            ):
                paths[os.path.normpath(path)] = None
    if paths:
        return {"paths": list(paths), "sample_selected": sample_selected}
    return None


@dataclass(frozen=True)
class Submission:
    values: dict[str, Any]
    params: Params
    outdir: str
    diagnostic: Diagnostic | None
    pinned_outputs: tuple[tuple[str, str], ...] = ()
    online_only: tuple[Path, ...] = ()
    online_only_fields: tuple[tuple[str, Path], ...] = ()
    # Where a worker's FASTA is unknown, so its online-only files can't be
    # disclosed by name: approving runs it anyway.
    unconfirmed_references: tuple[Path, ...] = ()
    unconfirmed_annotations: tuple[Path, ...] = ()
    isolated_outdir: bool = False

    @property
    def online_only_digest(self) -> str | None:
        """The digest that approves exactly this submission's online-only
        files and unconfirmed reference."""
        if not self.online_only and not self.unconfirmed_references:
            return None
        return online_only_approval.online_only_digest(
            self.online_only, self.unconfirmed_references
        )

    def require_admissible(
        self,
        *,
        allow_online_only: bool = False,
        online_only_digest: str | None = None,
    ) -> frozenset[str]:
        """Refuse an invalid or unapproved submission; return the
        ``approval_keys`` the request approved."""
        self.require_valid()
        return online_only_approval.require_online_only_approval(
            self.online_only,
            self.unconfirmed_references,
            unconfirmed_annotations=self.unconfirmed_annotations,
            allow_online_only=allow_online_only,
            digest=online_only_digest,
        )

    def require_approved(self, approved: frozenset[str]) -> None:
        """Refuse unless ``approved``, the keys a request's digest approved,
        covers this submission's online-only files and unconfirmed reference."""
        self.require_valid()
        keys = online_only_approval.approval_keys(
            self.online_only, self.unconfirmed_references
        )
        if not keys <= approved:
            raise online_only_approval.OnlineOnlyRefused(
                self.online_only,
                self.unconfirmed_references,
                unconfirmed_annotations=self.unconfirmed_annotations,
                changed=bool(approved),
            )

    def require_valid(self) -> None:
        if (issue := self.diagnostic) and issue["severity"] == "error":
            status = (
                403
                if issue["code"] in {"path_not_allowed", "output_not_writable"}
                else 400
            )
            raise RequestError(status, issue["code"], issue["message"])


def _is_readonly_index_verify(op: Operation, params: Mapping[str, Any]) -> bool:
    return (
        op.name in {"reads/index", "vcf/index"}
        and params.get("verify") is True
        and params.get("touch") is False
    )


def _lab_folder_for(
    op: Operation, values: Mapping[str, Any], resolved_root: Path
) -> Path:
    source = primary_input(output_directory_inputs(op.params, values))
    if source is not None:
        return source.parent
    if resolved_root.name == OUTPUT_FOLDER and resolved_root != resolved_root.parent:
        return resolved_root.parent
    return resolved_root


def prepare_submission(
    op: Operation,
    raw: object,
    guard: PathGuard | None,
    *,
    allowed: list[str] | None,
    allowed_files: Iterable[str] = (),
    network: str | None,
    allow_large_download: bool,
    rerun: bool,
    default_outdir: str | None,
    allow_online_only: bool = False,
    read_only: bool = False,
    guided_job_id: str | None = None,
    batch_job_id: str | None = None,
    isolated_job_id: str | None = None,
) -> Submission:
    """Resolve and check the same request for a job or an offline estimate."""
    from .repair_hints import safe_ref_index_destination

    original = params_from_json(op, raw)
    if guard is not None:
        guard.check_request(original)
    values = op.request_values(original)

    def _scope(
        active_guard: PathGuard | None,
    ) -> contextlib.AbstractContextManager[Any]:
        return (
            read_scope.limited_to(active_guard.allows)
            if active_guard is not None
            else contextlib.nullcontext()
        )

    with _scope(guard):
        if read_only:
            ro_overrides = op.read_only_values(original, allow_io=True)
            if ro_overrides:
                values.update(ro_overrides)
                original = params_from_json(op, values)
        ignored_defaults = set(original.ignored_config_defaults())
        if (
            default_outdir
            and "outdir" in values
            and not values["outdir"]
            and not op.params.WRITES_BESIDE
            and "outdir" not in ignored_defaults
        ):
            values["outdir"] = default_outdir
        inferred_lab_default = (
            "outdir" in values
            and not values["outdir"]
            and not op.params.WRITES_BESIDE
            and "outdir" not in ignored_defaults
            and not settings.get("output_directory")
        )
        filled = with_config_defaults(params_from_json(op, values))
    values = op.request_values(filled)
    if _is_readonly_index_verify(op, values) and inferred_lab_default:
        values["outdir"] = None
    resolved_root = Path(values["outdir"]) if values.get("outdir") else None
    job_id = batch_job_id or guided_job_id or isolated_job_id
    prefix: str | None
    if batch_job_id:
        prefix = "batch"
    elif guided_job_id:
        prefix = _GUIDED_RUN_PREFIXES.get(op.name)
    elif isolated_job_id:
        prefix = ALWAYS_ISOLATED_RUN_PREFIXES.get(op.name)
    else:
        prefix = None
    if op.name == "microarray/identify" and not values.get("detailed"):
        prefix = None
    isolated_outdir = False
    if (
        job_id
        and prefix
        and not getattr(original, "outdir", None)
        and (root := values.get("outdir"))
    ):
        require_uuid4(job_id)
        values["outdir"] = str(Path(root) / f"{prefix}-{job_id}")
        isolated_outdir = True
    output_issue: Diagnostic | None = None
    if (
        inferred_lab_default
        and resolved_root is not None
        and guard is not None
        and not guard.allows_in_roots(resolved_root)
    ):
        lab_folder = _lab_folder_for(op, values, resolved_root)
        output_issue = {
            "code": "path_not_allowed",
            "field": "outdir",
            "severity": "error",
            "path": str(lab_folder),
            "message": (
                f"The lab folder {lab_folder} isn't in your allowed folders. "
                "Allow this folder or choose an output folder in Settings or for this run."
            ),
        }
    request_params = params_from_json(op, values)
    if guard is not None:
        if output_issue is not None:
            guard.check_explicit_locations(
                params_from_json(op, {**values, "outdir": None})
            )
        else:
            guard.check_explicit_locations(request_params)
    if output_issue is None and resolved_root is not None and guard is not None:
        if inferred_lab_default:
            lab_folder = _lab_folder_for(op, values, resolved_root)
            if (
                resolved_root != lab_folder and resolved_root.is_symlink()
            ) or not writable_directory(resolved_root):
                output_issue = {
                    "code": "output_not_writable",
                    "field": "outdir",
                    "severity": "error",
                    "path": str(lab_folder),
                    "message": (
                        f"The lab folder {lab_folder} isn't writable. "
                        "Choose an output folder in Settings or for this run."
                    ),
                }
        elif not writable_directory(resolved_root):
            output_issue = {
                "code": "output_not_writable",
                "field": "outdir",
                "severity": "error",
                "message": (
                    f"The output folder {resolved_root} isn't writable. "
                    "Choose a writable output folder in Settings or for this run."
                ),
            }
    # Binding installers needs host defaults that request_values intentionally
    # left out of the transport, such as a configured FASTA's library.
    with _scope(guard):
        filled = with_config_defaults(request_params)
    bound = (
        bind_destination(filled)
        if op.kind != "query" or is_download(op.name, values) or filled.deletes_data()
        else {}
    )
    values.update(bound)
    ceiling = network or network_mode()
    values["network"] = max(
        ceiling, values.get("network") or ceiling, key=NETWORK_MODES.index
    )
    if allow_large_download and not (rerun and is_download(op.name, values)):
        values["allow_large_download"] = True
    values = expand_paths(op, values)
    checked = params_from_json(op, values)
    location_guard = (
        guard
        if guard is not None
        else PathGuard(allowed, files=allowed_files)
        if bound and allowed is not None
        else None
    )
    unallowed_outdir = (
        output_issue is not None and output_issue["code"] == "path_not_allowed"
    )
    checked_for_guard = (
        params_from_json(op, {**values, "outdir": None})
        if unallowed_outdir
        else checked
    )
    if location_guard is not None:
        location_guard.check_explicit_locations(checked_for_guard)
    with _scope(location_guard):
        effective = with_config_defaults(checked)
    pinned_outputs = []
    if location_guard is not None and not unallowed_outdir:
        output_targets: list[tuple[Path, bool]] = [
            (path, False)
            for item in op.fields()
            if item.spec.writes or item.name == "output"
            if isinstance(path := getattr(checked, item.name), Path)
        ]
        output_targets.extend(
            (Path(path), True) for _, path in resolved_fastq_outputs(checked)
        )
        for path, refuse_symlink in output_targets:
            if refuse_symlink and path.is_symlink():
                raise RequestError(
                    403,
                    "path_not_allowed",
                    f"Output destination is a symbolic link: {path}.",
                )
            try:
                canonical = path.resolve()
            except (OSError, RuntimeError):
                raise RequestError(
                    403,
                    "path_not_allowed",
                    f"Cannot resolve output destination: {path}.",
                ) from None
            if not location_guard.allows_in_roots(canonical):
                raise RequestError(
                    403,
                    "path_not_allowed",
                    f"Output destination is outside the allowed folders: {path}.",
                )
            pinned_outputs.append((str(path), str(canonical)))
    inputs = online_only_input_entries(op.name, effective, values, guard)
    online_only_entries = inputs.entries
    if location_guard is not None and (allow_online_only or not online_only_entries):
        if op.name in {"inspect", "consensus/to-gvcf"}:
            with read_scope.limited_to(location_guard.allows):
                location_guard.check_implied_locations(checked_for_guard)
        else:
            location_guard.check_implied_locations(checked_for_guard)
    require_output_folder(op, values, default_outdir)
    try:
        if guard is None:
            effective.preflight()
        else:
            with read_scope.limited_to(guard.allows):
                effective.preflight()
    except UsageError as error:
        raise RequestError(400, "usage", str(error)) from None
    issue = output_issue or (
        sex_diagnostic(effective, guard) if guard is not None else None
    )
    if (
        issue is None
        and guard is not None
        and isinstance(effective, RefIndexParams)
        and not effective.dense_sa
        and effective.ref is not None
        and effective.ref.is_file()
        and not is_cloud_offline_path(effective.ref)
        and not safe_ref_index_destination(effective.ref, guard, effective.aligner)
    ):
        issue = {
            "code": "index_destination_unavailable",
            "field": "ref",
            "message": "Reference index files must be writable and must not replace links or nonstandard files.",
            "severity": "error",
            "path": str(effective.ref),
        }
    with _scope(location_guard):
        out_dir = output_folder(op, values, default_outdir, read_only=read_only)
    return Submission(
        values,
        effective,
        out_dir,
        issue,
        pinned_outputs=tuple(pinned_outputs),
        online_only=tuple(path for _, path in online_only_entries),
        online_only_fields=online_only_entries,
        unconfirmed_references=inputs.unconfirmed_references,
        unconfirmed_annotations=inputs.unconfirmed_annotations,
        isolated_outdir=isolated_outdir,
    )


def unchanged_destination(path: Path, expected: Path) -> bool:
    try:
        return not is_network_path(str(path)) and path.resolve() == expected
    except (OSError, RuntimeError):
        return False


def require_uuid4(job_id: str) -> None:
    if not re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
        job_id,
    ):
        raise RequestError(400, "invalid_job_id", "Job ID must be a lowercase UUIDv4.")


def _canonical_folder(folder: str) -> str:
    folder = os.path.expanduser(folder)
    # Requests were checked, but never open a network path (see PathGuard).
    if not is_network_path(folder):
        folder = os.path.realpath(folder)
    return folder


def folder_key(folder: str) -> str:
    return os.path.normcase(_canonical_folder(folder))


def folders_overlap(left: Collection[str], right: Collection[str]) -> bool:
    return any(
        a == b
        or (
            a
            and b
            and (
                a.startswith(b.rstrip(os.sep) + os.sep)
                or b.startswith(a.rstrip(os.sep) + os.sep)
            )
        )
        for a in left
        for b in right
    )


def beside_folder(op: Operation, params: Mapping[str, Any]) -> str:
    """The folder an operation writes in beside its ``WRITES_BESIDE`` path:
    the path's own when it is a folder."""
    value = beside_path(op, params)
    return value if is_local_folder(value) else os.path.dirname(value)


def beside_path(op: Operation, params: Mapping[str, Any]) -> str:
    """An operation's ``WRITES_BESIDE`` path: the request's, else the
    configured one."""
    from wgsextract_cli.core.config import settings

    name = op.params.WRITES_BESIDE
    value = params.get(name)
    if not value:
        item = next((f for f in op.fields() if f.name == name), None)
        key = item.spec.config_key if item else None
        value = settings.get(key) if key else None
    return value if isinstance(value, str) else ""


def is_local_folder(value: str) -> bool:
    return (
        bool(value)
        and not is_network_path(value)
        and os.path.isdir(os.path.expanduser(value))
    )


def first_input(params: Mapping[str, Any]) -> str:
    """The input a job's outputs go beside when it names no folder."""
    for name in INPUT_NAMES:
        value = params.get(name)
        if isinstance(value, list) and value:
            value = value[0]
        if isinstance(value, str) and value:
            return value
    return ""


def _inspect_writes_nothing(
    op: Operation, params: Mapping[str, Any], *, read_only: bool = False
) -> bool:
    """Whether an ``inspect`` submission writes no files and needs no output/write folder."""
    if op.name != "inspect":
        return False
    if read_only:
        return True
    raw_input = params.get("input")
    kind = None
    if isinstance(raw_input, str) and raw_input:
        from wgsextract_cli.core.input_kinds import detect_input_kind

        kind = detect_input_kind(raw_input)
    if kind in ("fastq", "vcf"):
        return True
    if kind in ("dfasta", "hfasta"):
        return (
            not params.get("detailed") and not params.get("verify_md5")
        ) or params.get("html") is False
    if params.get("detailed") or params.get("table_format") or params.get("verify_md5"):
        return False
    return params.get("cache") is False


def output_folder(
    op: Operation,
    params: Mapping[str, Any],
    default_outdir: str | None,
    *,
    read_only: bool = False,
) -> str:
    """Where the operation writes with or without an explicit outdir."""
    if _inspect_writes_nothing(op, params, read_only=read_only):
        return ""
    if _is_readonly_index_verify(op, params):
        folder = params.get("outdir") or default_outdir
        return _canonical_folder(folder) if folder else ""
    folder = params.get("outdir")
    if not folder and op.params.WRITES_BESIDE:
        folder = beside_folder(op, params)
    elif not folder:
        if any(f.name == "outdir" for f in op.fields()):
            folder = default_outdir
        folder = folder or os.path.dirname(first_input(params))
    return _canonical_folder(folder) if folder else ""


def require_output_folder(
    op: Operation, params: Mapping[str, Any], default_outdir: str | None
) -> None:
    names = {f.name for f in op.fields()}
    # With no input to save beside, outputs would go to the working folder.
    if op.params.SAVES_IN_WORKING_FOLDER or op.name == "workflow/run":
        in_working_folder = not (params.get("outdir") or default_outdir)
    else:
        in_working_folder = (
            not names & set(INPUT_NAMES)
            and not op.params.WRITES_BESIDE
            and not output_folder(op, params, default_outdir)
        )
    if op.kind != "query" and "outdir" in names and in_working_folder:
        raise RequestError(
            400,
            "usage",
            "'outdir' is required: with no configured output folder, this "
            "job would save into the server's working folder.",
        )


def write_folders(
    op: Operation,
    params: Mapping[str, Any],
    default_outdir: str | None,
    *,
    read_only: bool = False,
) -> frozenset[str]:
    """All folders the operation may write to, including beside its inputs."""
    if _inspect_writes_nothing(op, params, read_only=read_only):
        return frozenset()
    if _is_readonly_index_verify(op, params):
        folder = output_folder(op, params, default_outdir, read_only=read_only)
        return frozenset({os.path.normcase(folder)}) if folder else frozenset()
    out = output_folder(op, params, default_outdir, read_only=read_only)
    folders = {os.path.normcase(out)} if out else set()
    try:
        typed_params = params_from_json(op, params)
    except RequestError:
        typed_params = None
    if typed_params is not None:
        folders.update(folder_key(os.fspath(f)) for f in typed_params.write_folders())
    if op.params.WRITES_BESIDE and not params.get("outdir"):
        # A library folder given as the FASTA resolves to its genomes folder.
        beside = beside_path(op, params)
        if is_local_folder(beside):
            folders.add(folder_key(reference_genomes_dir(beside)))
    for item in op.fields():
        value = params.get(item.name)
        if not isinstance(value, str) or not value:
            continue
        if (
            item.spec.may_name_file
            and not effective_path_kind(op.name, item, params)
            and os.path.dirname(value)
        ):
            folders.add(folder_key(os.path.dirname(value)))
        elif (
            item.name in INPUT_NAMES
            and not is_network_path(value)
            and os.path.isdir(value)
        ):
            folders.add(folder_key(value))
    # Omitted outdir isn't a common destination when the operation reports
    # the folders it actually writes (such as an explicit reference library).
    return frozenset(folders - {""} or folders)
