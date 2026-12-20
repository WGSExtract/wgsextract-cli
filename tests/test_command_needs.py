"""The per-command tools and runtime classes that help publishes stay true to the code."""

import json
import os
import re

import pytest

from tests.dependency_scan import Scan, scan_handlers, tool_vocabulary
from tests.fixture_cache_paths import shared_basetemp_cache
from wgsextract_cli.cli import help as cli_help
from wgsextract_cli.cli import parser
from wgsextract_cli.cli.dispatch import checks_alignment_input
from wgsextract_cli.commands._command_needs import (
    COMMAND_NEEDS,
    HOURS,
    RUNTIME_LIMITS,
    RUNTIMES,
)
from wgsextract_cli.commands._help_catalog import COMMAND_HELP
from wgsextract_cli.commands.qc.coverage import cmd_coverage
from wgsextract_cli.core.warnings import EXPECTED_TIME
from wgsextract_cli.main import main


@pytest.fixture(scope="module")
def entries() -> list[cli_help.CommandEntry]:
    return cli_help.command_index(parser.build_parser()[0])


@pytest.fixture(scope="module")
def scans(
    entries: list[cli_help.CommandEntry], tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Scan]:
    cache_file = shared_basetemp_cache(tmp_path_factory, "command-needs") / "scans.json"
    if cache_file.is_file():
        try:
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
            return {
                path: Scan(
                    set(row["checked"]),
                    set(row["optional"]),
                    set(row["mentioned"]),
                    set(row["warning_keys"]),
                )
                for path, row in payload.items()
            }
        except (OSError, ValueError, KeyError, TypeError):
            pass
    computed = scan_handlers(
        {entry.path: entry.parser._defaults["func"] for entry in entries}
    )
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_file.with_name(f"{cache_file.name}.{os.getpid()}.tmp")
    tmp.write_text(
        json.dumps(
            {
                path: {
                    "checked": sorted(s.checked),
                    "optional": sorted(s.optional),
                    "mentioned": sorted(s.mentioned),
                    "warning_keys": sorted(s.warning_keys),
                }
                for path, s in computed.items()
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    os.replace(tmp, cache_file)
    return computed


def test_every_runnable_command_declares_its_needs(entries):
    paths = {entry.path for entry in entries}
    assert sorted(paths - set(COMMAND_NEEDS)) == [], "commands without needs"
    assert sorted(set(COMMAND_NEEDS) - paths) == [], "needs for unknown commands"
    vocab = set(tool_vocabulary().values())
    for path, needs in COMMAND_NEEDS.items():
        assert needs.runtime in RUNTIMES, path
        assert set(needs.tools) <= vocab, path
        assert set(needs.optional) <= vocab, path
        assert not set(needs.tools) & set(needs.optional), path


def _preflight(path: str) -> set[str]:
    """samtools, when the documented examples give only BAM/CRAM ``--input``
    (not polymorphic non-alignment inputs) that the CLI checks with
    ``samtools quickcheck`` before the handler runs."""
    examples = COMMAND_HELP[path].examples
    if not checks_alignment_input(path):
        return set()
    has_non_alignment = any(
        re.search(r"(--input|-i) \S+\.(fastq|fq|vcf|gvcf|bcf|dfna)\b", ex)
        for ex in examples
    )
    alignment = any(re.search(r"(--input|-i) \S+\.(bam|cram)\b", ex) for ex in examples)
    return {"samtools"} if alignment and not has_non_alignment else set()


def test_declared_tools_are_those_the_command_uses(scans):
    """The published tools match what the command's code reaches.

    ``tools`` are those every documented run checks for; ``optional`` are those
    only some options or inputs check, probe for or run. Every tool the code
    checks, probes or runs is declared one way or the other, and a declared
    optional tool must at least be named in the code (an option's choices).
    """
    wrong = {}
    for path, found in scans.items():
        needs = COMMAND_NEEDS[path]
        tools, declared = set(needs.tools), {*needs.tools, *needs.optional}
        preflight = _preflight(path)
        reached = found.checked | found.optional | preflight
        if not (
            preflight <= tools <= found.checked | preflight
            and reached <= declared <= reached | found.mentioned
        ):
            wrong[path] = {
                "declared": sorted(needs.tools),
                "optional": sorted(needs.optional),
                "checked": sorted(found.checked | preflight),
                "reached": sorted(reached),
            }
    assert wrong == {}


def test_2836_coverage_reaches_the_shared_inspection_runner():
    """The task-owned wrapper keeps the shared runner visible to tool analysis."""
    found = scan_handlers({"qc coverage": cmd_coverage})["qc coverage"]
    assert "samtools" in found.checked
    assert "bcftools" in found.checked | found.optional


def test_runtime_classes_agree_with_the_gui_time_estimates(scans):
    """A command that warns with GUI time estimates matches its worst-case class."""
    mismatched = {}
    for path, found in scans.items():
        needs = COMMAND_NEEDS[path]
        matched = found.warning_keys & set(EXPECTED_TIME)
        if not matched:
            continue
        key = max(matched, key=lambda k: EXPECTED_TIME[k])
        seconds = EXPECTED_TIME[key]
        expected = next(
            (cls for cls, limit in RUNTIME_LIMITS.items() if seconds < limit),
            HOURS,
        )
        if needs.runtime != expected:
            mismatched[path] = (key, seconds, needs.runtime)
    assert mismatched == {}


def test_help_publishes_the_needs_in_text_and_json(capsys):
    needs = COMMAND_NEEDS["call sv"]
    with pytest.raises(SystemExit):
        main(["call", "sv", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    for tool in (*needs.tools, *needs.optional, needs.runtime):
        assert tool in text

    main(["help", "--all", "--json", "--full"])
    commands = json.loads(capsys.readouterr().out)["commands"]
    for command in commands:
        declared = COMMAND_NEEDS[command["path"]]
        assert command["tools"] == list(declared.tools)
        assert command["optional_tools"] == list(declared.optional)
        assert command["runtime"] == declared.runtime


@pytest.mark.parametrize("engine", [None, "ensembl", "vep-rs"])
@pytest.mark.parametrize("add_chr", [False, True])
def test_1125_vep_add_chr_selects_bgzip(engine, add_chr, monkeypatch):
    from argparse import Namespace

    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.optional_tools import (
        _chosen,
        _vep_tools,
        command_tools,
    )

    monkeypatch.delitem(settings, "vep_engine", raising=False)
    args = Namespace(engine=engine, add_chr=add_chr)
    needs = COMMAND_NEEDS["annotate vep"]
    tools = command_tools("annotate vep", args, needs.tools, needs.optional)
    assert ("bgzip" in tools) is add_chr
    assert ("bgzip" in _chosen(args, needs.optional)) is add_chr
    assert ("bgzip" in _vep_tools(args, download=False)) is add_chr
    assert "bgzip" not in _vep_tools(args, download=True)
