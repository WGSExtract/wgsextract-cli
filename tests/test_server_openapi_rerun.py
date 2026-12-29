"""Public rerun options match the CLI-only daemon route (#3175)."""

import pytest
from jsonschema import Draft202012Validator

from wgsextract_cli.server.openapi import openapi_document


def test_rerun_query_contract() -> None:
    post = openapi_document()["paths"]["/v1/jobs/{id}/rerun"]["post"]
    assert {param["name"] for param in post["parameters"]} == {
        "resume",
        "offline",
        "review",
        "allow_online_only",
        "online_only_digest",
    }


@pytest.mark.parametrize("flag", ["resume", "offline", "review", "allow_online_only"])
def test_rerun_query_flags_use_zero_one_wire_values(flag: str) -> None:
    post = openapi_document()["paths"]["/v1/jobs/{id}/rerun"]["post"]
    parameter = next(param for param in post["parameters"] if param["name"] == flag)
    validator = Draft202012Validator(parameter["schema"])
    for value in ("0", "1"):
        assert validator.is_valid(value), value
    for value in ("true", "false", "", "2", "-1", True, False):
        assert not validator.is_valid(value), value


def test_rerun_description_names_approval_response_field() -> None:
    post = openapi_document()["paths"]["/v1/jobs/{id}/rerun"]["post"]
    # The error schema is generic; callers need the exact ticket field path.
    assert "consent.approval" in post["description"]


def test_rerun_approval_body_contract() -> None:
    post = openapi_document()["paths"]["/v1/jobs/{id}/rerun"]["post"]
    schema = post["requestBody"]["content"]["application/json"]["schema"]
    assert schema["required"] == ["resume"]
    assert schema["properties"]["approval"]["type"] == "string"
    assert schema["properties"]["review"]["type"] == "boolean"
    assert schema["additionalProperties"] is False
