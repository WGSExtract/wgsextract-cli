"""Public rerun options match the CLI-only daemon route (#3175)."""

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


def test_rerun_approval_body_contract() -> None:
    post = openapi_document()["paths"]["/v1/jobs/{id}/rerun"]["post"]
    schema = post["requestBody"]["content"]["application/json"]["schema"]
    assert schema["required"] == ["resume"]
    assert schema["properties"]["approval"]["type"] == "string"
    assert schema["properties"]["review"]["type"] == "boolean"
    assert schema["additionalProperties"] is False
