"""The per-command tools and runtime classes that help publishes stay true to the code."""

import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

import pytest

from tests import dependency_scan
from tests.dependency_scan import Scan, scan_handlers, tool_vocabulary
from tests.process_memory import release_module_caches
from tests.vep_pgs_helpers import shared_basetemp_cache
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
from wgsextract_cli.core.runtime import repo_root
from wgsextract_cli.core.warnings import EXPECTED_TIME
from wgsextract_cli.main import main


@pytest.fixture(scope="module")
def entries() -> list[cli_help.CommandEntry]:
    return cli_help.command_index(parser.build_parser()[0])


@pytest.fixture(scope="module", autouse=True)
def _drop_syntax_trees() -> Iterator[None]:
    yield
    release_module_caches(dependency_scan)


def _read_scans(file: Path) -> dict[str, Scan] | None:
    try:
        payload = json.loads(file.read_text(encoding="utf-8"))
        return {
            path: Scan(**{name: set(values) for name, values in row.items()})
            for path, row in payload.items()
        }
    except (OSError, ValueError, TypeError, AttributeError):
        return None


class CommandScan(NamedTuple):
    scans: dict[str, Scan]
    trees_parsed_here: int


@pytest.fixture(scope="module")
def command_scan(tmp_path_factory: pytest.TempPathFactory) -> CommandScan:
    """The full scan, and how many syntax trees it parsed in this process."""
    before = dependency_scan._file_tree.cache_info().misses
    scans = _scan_commands(tmp_path_factory)
    after = dependency_scan._file_tree.cache_info().misses
    return CommandScan(scans, after - before)


@pytest.fixture(scope="module")
def scans(command_scan: CommandScan) -> dict[str, Scan]:
    return command_scan.scans


def _scan_commands(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Scan]:
    cache_file = shared_basetemp_cache(tmp_path_factory, "command-needs") / "scans.json"
    if (cached := _read_scans(cache_file)) is not None:
        return cached
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_file.with_name(f"{cache_file.name}.{os.getpid()}.tmp")
    # In a child process: the syntax trees of every module the commands reach
    # take about 300 MB, which this worker would keep for the whole run (#2977).
    child = subprocess.run(
        [sys.executable, "-m", "tests.dependency_scan", str(tmp)],
        cwd=repo_root(),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert child.returncode == 0, child.stderr
    os.replace(tmp, cache_file)
    computed = _read_scans(cache_file)
    assert computed is not None
    return computed


def test_2977_the_command_scan_leaves_no_syntax_trees_in_the_worker(
    command_scan: CommandScan,
) -> None:
    assert command_scan.scans
    assert command_scan.trees_parsed_here == 0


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
        re.search(r"(--input|-i) \S+\.(fastq|fq|vcf|gvcf|bcf|cfa)\b", ex)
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
