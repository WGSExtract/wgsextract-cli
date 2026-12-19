"""Certification discovery, evidence and execution contracts (#1596)."""

import json
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from jsonschema import Draft202012Validator

from tests.htslib_helpers import needs_htslib
from wgsextract_cli.commands._certification import (
    certification_paths,
)
from wgsextract_cli.core.certification import CertificationLevel
from wgsextract_cli.core.results import load_schema
from wgsextract_cli.main import main

APPROVED_INVENTORY = Path(__file__).parent / "fixtures/certification_inventory_1596.tsv"


def test_1596_compact_help_matches_the_approved_certification_inventory(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # https://github.com/WGSExtract/wgsextract-cli/issues/1596#issuecomment-7183272426
    rows = APPROVED_INVENTORY.read_text(encoding="utf-8").splitlines()
    expected = {path: level for path, _, level in (row.partition("\t") for row in rows)}
    assert len(rows) == len(expected) == 113
    main(["help", "--all", "--json"])
    commands = json.loads(capsys.readouterr().out)["commands"]
    actual = {command["path"]: command["certification"] for command in commands}
    assert {path: actual.get(path) for path in expected} == expected


def test_1596_all_commands_have_reviewed_certification(
    capsys: pytest.CaptureFixture[str],
) -> None:
    main(["help", "--all", "--json", "--full"])
    document = json.loads(capsys.readouterr().out)
    commands = document["commands"]
    assert set(certification_paths()) == {command["path"] for command in commands}
    assert set(document["certification_evidence"]) == set(certification_paths())
    for command in commands:
        level = CertificationLevel(command["certification"])
        evidence = document["certification_evidence"][command["path"]]
        assert evidence["summary"] and date.fromisoformat(evidence["reviewed"])
        if level in {CertificationLevel.CERTIFIED, CertificationLevel.VALIDATED}:
            assert evidence["platforms"] and evidence["links"], command["path"]
            assert all(
                urlsplit(link).scheme == "https" and urlsplit(link).netloc
                for link in evidence["links"]
            )
        if level is CertificationLevel.CERTIFIED:
            assert {"Linux", "macOS", "Windows"} <= set(evidence["platforms"])

    main(["help", "vcf", "compare"])
    assert "Certification: Validated" in capsys.readouterr().out
    main(["help", "vcf", "compare", "--json"])
    (compare,) = json.loads(capsys.readouterr().out)["commands"]
    assert compare["certification_evidence"]["links"]


@needs_htslib
@pytest.mark.parametrize("suppress", [False, True])
def test_1596_certification_notice_is_configurable_but_manifest_keeps_level(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], suppress: bool
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        "certification_notices = false\n" if suppress else "", encoding="utf-8"
    )
    ref = tmp_path / "sample.fa"
    ref.write_text(">chr1\nACGTNNACGT\n", encoding="utf-8")
    main(
        [
            "--config",
            str(config),
            "--json",
            "ref",
            "check",
            "--count-ns",
            "--ref",
            str(ref),
        ]
    )
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    Draft202012Validator(load_schema()).validate(doc)
    assert doc["certification"] == "Tested"
    manifest = json.loads(Path(doc["manifest"]).read_text(encoding="utf-8"))
    assert manifest["certification"] == "Tested"
    assert doc["warnings"] == manifest["warnings"] == []
    notices = [
        line for line in captured.err.splitlines() if "Tested certification" in line
    ]
    assert len(notices) == (0 if suppress else 1)


def test_2181_ref_index_dense_sa_keeps_tested_certification_and_mode_tools() -> None:
    from argparse import Namespace

    from wgsextract_cli.commands._certification import record_certification
    from wgsextract_cli.commands._command_needs import COMMAND_NEEDS
    from wgsextract_cli.core.optional_tools import command_tools
    from wgsextract_cli.core.results import CommandResult

    normal = CommandResult("ref index")
    record_certification(normal, "ref index", dense_sa=False)
    assert normal.certification == "Validated"

    dense = CommandResult("ref index")
    record_certification(dense, "ref index", dense_sa=True)
    assert dense.certification == "Tested"

    # Mode-specific tool resolution omits tools unused by the selected mode.
    for cmd, ns, expect_empty in (
        ("ref get", Namespace(url="https://example.org/a.fa.gz", out="a.fa.gz"), True),
        ("ref get", Namespace(url=None, ref_genome="hs38"), False),
        ("ref check", Namespace(count_ns=True), True),
        ("ref check", Namespace(count_ns=False), False),
        ("ref index", Namespace(dense_sa=True, list=True, delete=False), True),
        ("ref index", Namespace(dense_sa=False, aligner="bwa"), False),
    ):
        need = COMMAND_NEEDS[cmd]
        tools = command_tools(cmd, ns, need.tools, need.optional)
        assert (tools == []) is expect_empty, (cmd, ns, tools)
