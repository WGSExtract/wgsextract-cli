"""Compare repeat analysis requests without disclosing their saved values."""

import hashlib
import json

from .job_paths import display_inputs
from .operation_lookup import (
    find,
    params_from_json,
)
from .request_validation import RequestError

_ATTEMPT_OPTIONS = {
    "network",
    "download",
    "allow_large_download",
    "outdir",
    "tempdir",
    "restart",
    "force_steps",
}


def analysis_key(op: str, values: dict[str, object]) -> str | None:
    if not display_inputs(op, values) or values.get("dry_run"):
        return None
    try:
        operation = find(op)
        normalized = operation.request_values(params_from_json(operation, values))
    except RequestError:
        return None
    inputs = {
        key: value for key, value in normalized.items() if key not in _ATTEMPT_OPTIONS
    }
    encoded = json.dumps([op, inputs], sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()
