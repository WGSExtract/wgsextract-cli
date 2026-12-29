"""Boundary validation for lookup query input and decoded records."""

import io
from pathlib import Path

import pytest

from wgsextract_cli.server import queries
from wgsextract_cli.server.path_guard import RequestError


def test_3161_empty_columns_array():
    assert queries.QUERIES["query_variants"].from_query_string(
        {"path": ["variants.tsv"], "columns": []}
    ) == {"path": "variants.tsv", "columns": []}


def test_3161_empty_scalar_list():
    with pytest.raises(RequestError, match="path"):
        queries.QUERIES["query_variants"].from_query_string({"path": []})


def test_3161_tsv_limit_counts_utf8_bytes():
    text = (
        "\t".join(f"col{i}" for i in range(6))
        + "\n"
        + "\t".join(["é" * 100_000] * 6)
        + "\n"
    )
    with pytest.raises(RequestError, match="scan budget"):
        list(queries._iter_tsv_text(io.StringIO(text)))


@pytest.mark.parametrize("sections", [[], None, False, ""])
def test_3161_report_rejects_malformed_falsy_sections(sections):
    with pytest.raises(RequestError, match="malformed report sections"):
        queries._format_report_section(
            Path("report.json"),
            {"schema": "wgsextract.report/1", "sections": sections},
            queries.ReportInputs.parse({"path": "report.json"}),
        )
