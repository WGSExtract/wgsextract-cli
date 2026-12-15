"""JSON Schema validation for server response contracts, decoupled from server.operations."""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = ROOT / "src/wgsextract_cli/assets/schemas"


@cache
def _response_schema_doc() -> dict[str, Any]:
    schema: dict[str, Any] = json.loads(
        (SCHEMAS / "wgsextract.server.responses.1.schema.json").read_text(
            encoding="utf-8"
        )
    )
    Draft202012Validator.check_schema(schema)
    return schema


@cache
def _response_validator(name: str) -> Draft202012Validator:
    schema = {**_response_schema_doc(), "$ref": f"#/$defs/{name}"}
    return Draft202012Validator(schema)


def validate(value: object, name: str) -> None:
    _response_validator(name).validate(value)
