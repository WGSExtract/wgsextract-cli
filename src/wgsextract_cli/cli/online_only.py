"""CLI admission for online-only reference files."""

from wgsextract_cli.api._online_only import (
    check_reference_inputs as _check_reference_inputs,
)
from wgsextract_cli.api._params import Params
from wgsextract_cli.core.paths import cloud_placeholders_supported


def check_reference_inputs(params: Params) -> None:
    if not cloud_placeholders_supported():
        return
    _check_reference_inputs(params)
