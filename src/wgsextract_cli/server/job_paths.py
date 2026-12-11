"""Resolve the folders a job uses for write conflict checks."""

from __future__ import annotations

import os
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.api._params import Params, with_config_defaults
from wgsextract_cli.api._ref_genomes import RefIndexParams
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.network_options import NETWORK_MODES
from wgsextract_cli.core.network_policy import network_mode
from wgsextract_cli.core.paths import is_cloud_offline_path
from wgsextract_cli.core.ref_library.assets import reference_genomes_dir
from wgsextract_cli.core.utils import UsageError

from . import online_only_approval
from .download_jobs import bind_destination, is_download
from .input_disclosure import OnlineOnlyInputs as OnlineOnlyInputs
from .input_disclosure import online_only_input_entries as online_only_input_entries
from .input_disclosure import online_only_input_paths as online_only_input_paths
from .operation_lookup import (
    Operation,
    expand_paths,
    get_operation,
    params_from_json,
)
from .preflight_sex import sex_diagnostic
from .request_paths import PathGuard
from .request_validation import RequestError
from .transport import Diagnostic, JobInputs

# Guided jobs use private run directories even when Settings chooses the root.
_GUIDED_RUN_PREFIXES = {
    "bam/to-cram": "convert",
    "bam/to-bam": "convert",
    "reads/sort": "convert",
    "bam/unalign": "convert",
    "bam/to-ubam": "convert",
    "reads/subset": "convert",
    "ancestry/admixture": "ancestry",
    "lineage/y": "ancestry",
    "lineage/mt": "ancestry",
    "lineage/y-str": "ancestry",
}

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
        if field.name not in _DISPLAY_INPUTS or not field.spec.path:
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
    online_only: tuple[Path, ...] = ()
    online_only_fields: tuple[tuple[str, Path], ...] = ()
    # Where a worker's FASTA is unknown, so its online-only files can't be
    # disclosed by name: approving runs it anyway.
    unconfirmed_references: tuple[Path, ...] = ()
    unconfirmed_annotations: tuple[Path, ...] = ()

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
            raise RequestError(400, issue["code"], issue["message"])


def prepare_submission(
    op: Operation,
    raw: object,
    guard: PathGuard | None,
    *,
    allowed: list[str] | None,
    network: str | None,
    allow_large_download: bool,
    rerun: bool,
    default_outdir: str | None,
    allow_online_only: bool = False,
    guided_job_id: str | None = None,
) -> Submission:
    """Resolve and check the same request for a job or an offline estimate."""
    from .repair_hints import safe_ref_index_destination

    original = params_from_json(op, raw)
    if guard is not None:
        guard.check_request(original)
    values = op.request_values(original)
    if default_outdir and "outdir" in values and not values["outdir"]:
        values["outdir"] = default_outdir
    filled = with_config_defaults(params_from_json(op, values))
    # Keep host defaults for execution without turning them into requested paths.
    values = op.request_values(filled)
    if guard is not None:
        guard.check_request(params_from_json(op, values))
    if (
        guided_job_id is not None
        and (prefix := _GUIDED_RUN_PREFIXES.get(op.name))
        and not getattr(original, "outdir", None)
        and (root := values.get("outdir"))
    ):
        require_uuid4(guided_job_id)
        values["outdir"] = str(Path(root) / f"{prefix}-{guided_job_id}")
        filled = with_config_defaults(params_from_json(op, values))
    bound = bind_destination(filled) if op.kind != "query" else {}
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
        else PathGuard(allowed)
        if bound and allowed is not None
        else None
    )
    if location_guard is not None:
        location_guard.check_explicit_locations(checked)
    effective = with_config_defaults(checked)
    inputs = online_only_input_entries(op.name, effective, values, guard)
    online_only_entries = inputs.entries
    if location_guard is not None and (allow_online_only or not online_only_entries):
        location_guard.check_implied_locations(checked)
    require_output_folder(op, values, default_outdir)
    try:
        if guard is None:
            effective.preflight()
        else:
            with read_scope.limited_to(guard.allows):
                effective.preflight()
    except UsageError as error:
        raise RequestError(400, "usage", str(error)) from None
    issue = sex_diagnostic(effective, guard) if guard is not None else None
    if (
        guard is not None
        and isinstance(effective, RefIndexParams)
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
    return Submission(
        values,
        effective,
        output_folder(op, values, default_outdir),
        issue,
        online_only=tuple(path for _, path in online_only_entries),
        online_only_fields=online_only_entries,
        unconfirmed_references=inputs.unconfirmed_references,
        unconfirmed_annotations=inputs.unconfirmed_annotations,
    )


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


def output_folder(
    op: Operation, params: Mapping[str, Any], default_outdir: str | None
) -> str:
    """Where the operation writes with or without an explicit outdir."""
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
    if op.params.SAVES_IN_WORKING_FOLDER:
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
    op: Operation, params: Mapping[str, Any], default_outdir: str | None
) -> frozenset[str]:
    """All folders the operation may write to, including beside its inputs."""
    folders = {os.path.normcase(output_folder(op, params, default_outdir))}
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
        if item.spec.may_name_file and os.path.dirname(value):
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
