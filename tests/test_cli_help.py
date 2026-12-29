"""Command tiers and the help system: the tiered top-level help, 'help --all',
'help <command>', typo hints, and the help contract every command meets."""

import concurrent.futures
import functools
import io
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from tests.home_isolation import state_directory_setting
from wgsextract_cli.api._specs._examples_catalog import EXAMPLES
from wgsextract_cli.cli import help as cli_help
from wgsextract_cli.cli import help_index, hints, parser, stdio
from wgsextract_cli.commands._advanced_options import ADVANCED_OPTIONS, COMMON_ADVANCED
from wgsextract_cli.commands._help_catalog import COMMAND_HELP
from wgsextract_cli.commands._help_topics import HELP_TOPICS
from wgsextract_cli.commands._next_steps import NEXT_STEPS
from wgsextract_cli.commands.registry import (
    COMMAND_TIERS,
    CORE,
    DEPRECATED,
    DEPRECATIONS,
    JOURNEYS,
    Deprecation,
)
from wgsextract_cli.core.config import settings, settings_suspended
from wgsextract_cli.core.results import CommandResult, FileRecord
from wgsextract_cli.core.settings_schema import Settings
from wgsextract_cli.main import main

ROOT = Path(__file__).resolve().parents[1]
ANSI = re.compile(r"\x1b\[")
JOURNEY = [
    "inspect",
    "microarray",
    "lineage",
    "reads",
    "call",
    "consensus",
    "annotate",
    "vcf",
    "report",
]
_REAL_BUILD_PARSER = parser.build_parser


@functools.lru_cache(maxsize=16)
def _cached_parser(
    snapshot: tuple[tuple[str, str], ...], lazy: bool
) -> tuple[parser.argparse.ArgumentParser, parser.argparse.ArgumentParser]:
    del snapshot
    return _REAL_BUILD_PARSER(lazy=lazy)


def _fast_build_parser(
    *, lazy: bool = False
) -> tuple[parser.argparse.ArgumentParser, parser.argparse.ArgumentParser]:
    snapshot = tuple(
        sorted(
            (key, repr(value))
            for key, value in settings.items()
            if key != "state_directory"
        )
    )
    return _cached_parser(snapshot, lazy)


def _help_cache_env(cache_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["XDG_CACHE_HOME"] = str(cache_dir)
    if sys.platform == "win32":
        env["LOCALAPPDATA"] = str(cache_dir)
    elif sys.platform == "darwin":
        env["HOME"] = str(cache_dir)
    return env


def _effective_help_index_path(cache_dir: Path, key: str) -> Path:
    if (ROOT / "tmp" / ".managed-help-cache").is_file():
        return cache_dir / "cli" / key / "help-index.json"
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("XDG_CACHE_HOME", str(cache_dir))
        if sys.platform == "win32":
            mp.setenv("LOCALAPPDATA", str(cache_dir))
        elif sys.platform == "darwin":
            mp.setenv("HOME", str(cache_dir))
        return help_index.cache_path(key)


def _shared_basetemp_cache(tmp_path_factory: pytest.TempPathFactory, name: str) -> Path:
    base = tmp_path_factory.getbasetemp()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        base = base.parent
    return base / name


@pytest.fixture(scope="module")
def _help_cache_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = _shared_basetemp_cache(tmp_path_factory, "cli-help-cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


@pytest.fixture(autouse=True)
def _reuse_help_parser_and_cache(
    monkeypatch: pytest.MonkeyPatch, _help_cache_dir: Path
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(_help_cache_dir))
    if sys.platform == "win32":
        monkeypatch.setenv("LOCALAPPDATA", str(_help_cache_dir))
    monkeypatch.setattr(parser, "build_parser", _fast_build_parser)


@pytest.fixture(scope="module")
def built_parser() -> tuple[
    parser.argparse.ArgumentParser, parser.argparse.ArgumentParser
]:
    with settings_suspended():
        return _fast_build_parser()


@pytest.fixture(scope="module")
def root(built_parser) -> parser.argparse.ArgumentParser:
    return built_parser[0]


@pytest.fixture(scope="module")
def entries(root) -> list[cli_help.CommandEntry]:
    return cli_help.command_index(root)


def test_1537_root_help_does_not_load_command_registration_modules():
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from wgsextract_cli.main import main\n"
            "try:\n"
            "    main(['--help'])\n"
            "except SystemExit as exc:\n"
            "    assert exc.code == 0\n"
            "assert not any(name.startswith('wgsextract_cli.cli.registration.') "
            "for name in sys.modules)\n",
        ],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def _usage_error(argv: list[str], capsys) -> str:
    with pytest.raises(SystemExit) as exit_info:
        main(argv)
    assert exit_info.value.code == 2
    return capsys.readouterr().err


def test_every_command_has_a_tier_and_the_core_tier_is_the_journey(root):
    top = {name for name, _, _ in cli_help._subcommands(root)}
    assert {command.name for command in COMMAND_TIERS} == top
    core = [command.name for command in COMMAND_TIERS if command.tier == CORE]
    assert core == JOURNEY
    assert all(len(command.summary) <= 60 for command in COMMAND_TIERS)


def test_every_runnable_command_meets_the_help_contract(entries):
    paths = {entry.path for entry in entries}
    missing = [
        entry.path
        for entry in entries
        if not (entry.summary and entry.help and entry.help.examples)
        or not entry.help.outputs
    ]
    assert missing == []
    assert set(COMMAND_HELP) - paths == set(), "help catalog has stale commands"


def test_2181_data_check_help_discloses_offline_gnomad_index_writes():
    outputs = COMMAND_HELP["data check"].outputs
    assert "writes no files" not in outputs
    assert "gnomAD v4.1" in outputs
    assert "without --build" in outputs
    assert "missing index" in outputs
    assert "without downloading" in outputs


def test_every_group_and_command_renders_its_help(root):
    """#468: 'wgsextract panel --help' crashed on a bare % in a subcommand's
    summary, which argparse %-formats in its parent's help. --help-all also
    renders the advanced options' help."""
    parsers = [root] + [entry.parser for entry in cli_help.walk_commands(root)]
    for command in parsers:
        for show_advanced in (False, True):
            command.show_advanced = show_advanced
            try:
                text = command.format_help()
            finally:
                command.show_advanced = False
            assert "%%" not in text, command.prog


def test_every_example_parses_to_its_own_command(entries, built_parser):
    root, base = built_parser
    for entry in entries:
        assert entry.help is not None
        for example in entry.help.examples:
            words = shlex.split(example)
            assert words[0] == "wgsextract", example
            args, _ = parser.parse_args(root, base, words[1:])
            assert args._command == entry.path, example


def test_lookup_example_passes_alleles_without_shell_redirection():
    examples = COMMAND_HELP["lookup variant"].examples
    example = next(line for line in examples if "--locus" in line)
    lexer = shlex.shlex(example, posix=True, punctuation_chars=">")
    lexer.whitespace_split = True
    words = list(lexer)
    assert ">" in words[words.index("--locus") + 1]


def test_example_genome_examples_name_catalog_entries():
    ids = {example.example_id for example in EXAMPLES}
    tags = {tag for example in EXAMPLES for tag in example.tags}
    examples = [
        *COMMAND_HELP["library examples list"].examples,
        *COMMAND_HELP["library examples get"].examples,
    ]
    named = []
    for example in examples:
        words = shlex.split(example)
        verb, *rest = words[words.index("examples") + 1 :]
        if "--tag" in rest:
            assert rest[rest.index("--tag") + 1] in tags
        elif verb == "get":
            named += [w for w in rest if not w.startswith("-")]
    assert named and set(named) <= ids


def test_top_level_help_starts_with_the_core_journey(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--help"])
    assert exit_info.value.code == 0

    out = capsys.readouterr().out
    core = out.split("Start here, in this order:", 1)[1].split("\n\n", 1)[0]
    assert [line.split()[0] for line in core.splitlines() if line] == JOURNEY
    assert "Advanced: ancestry, health, qc," in out and "wgsextract help --all" in out
    setup = out.split("Setup:", 1)[1].split("\n\n", 1)[0]
    assert "tools" in setup
    advanced_line = out.split("Advanced:", 1)[1].split("More:", 1)[0]
    assert "dev" in re.findall(r"\b[a-z-]+\b", advanced_line)
    assert max(len(line) for line in cli_help.command_map(False).splitlines()) <= 80
    assert not ANSI.search(out)


def test_2834_dev_help_lists_its_developer_commands(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["dev", "--help"])
    assert exit_info.value.code == 0

    out = capsys.readouterr().out
    assert "fake-data" in out
    assert "benchmark" in out


def test_help_all_prints_one_line_per_runnable_command(capsys, entries):
    main(["help", "--all"])

    output = capsys.readouterr().out
    assert "Certification" in output
    lines = [
        line
        for line in output.splitlines()
        if line.startswith("  ") and not line.startswith("  Path ")
    ]
    listed = sorted(entries, key=lambda e: e.deprecation is not None)
    assert [line.split("  ")[1] for line in lines] == [e.path for e in listed]
    assert all(len(line) <= cli_help.INDEX_WIDTH for line in lines)


def test_help_all_for_a_group_lists_its_core_subcommands_first(capsys):
    main(["help", "--all", "call"])

    out = capsys.readouterr().out
    core, advanced = out.split("Advanced:")
    assert "call small " in core and "call phase " in advanced


def test_help_all_json_is_a_versioned_command_index(capsys, entries):
    main(["help", "--all", "--json"])

    doc = json.loads(capsys.readouterr().out)
    assert doc["schema"] == "wgsextract.help-index/1"
    assert [command["path"] for command in doc["commands"]] == [e.path for e in entries]
    snp = next(c for c in doc["commands"] if c["path"] == "call small")
    assert snp["tier"] == CORE and snp["summary"]
    assert snp["key_flags"]
    assert all("options" not in c and "input_schema" not in c for c in doc["commands"])


def _startup_probe_key(argv: list[str] | None) -> tuple[str, ...] | None:
    return None if argv is None else tuple(argv)


def _materialize_fresh_help_index(probe_cache: Path, destination: Path) -> bool:
    """Materialize ``help-index.json`` in a fresh empty directory via a real subprocess."""
    probe_cache.mkdir(parents=True, exist_ok=True)
    key = help_index.registry_key()
    managed = (ROOT / "tmp" / ".managed-help-cache").is_file()
    assert not destination.exists(), f"Expected cold cache at {destination}"
    env = _help_cache_env(probe_cache)
    if managed:
        materialize_code = (
            "import sys\n"
            "from pathlib import Path\n"
            "import wgsextract_cli.cli.help_index as hi\n"
            "cache_dir = Path(sys.argv.pop(1))\n"
            "hi.cache_path = lambda k: cache_dir / 'cli' / k / 'help-index.json'\n"
            "raise SystemExit(hi.main([]))\n"
        )
        subprocess.run(
            [sys.executable, "-c", materialize_code, str(probe_cache)],
            cwd=ROOT,
            env=env,
            check=True,
        )
    else:
        subprocess.run(
            [sys.executable, "-m", "wgsextract_cli.cli.help_index"],
            cwd=ROOT,
            env=env,
            check=True,
        )
    assert destination.is_file(), f"help_index subprocess did not create {destination}"
    assert help_index.read_index(destination, key) is not None
    return managed


def _run_startup_probe(
    argv: list[str] | None,
    config_path: Path,
    cache_dir: Path,
    *,
    help_index_dest: Path | None = None,
) -> list[str]:
    probe_cache = cache_dir
    redirect_snippet = ""
    if argv == ["help", "--all", "--json"]:
        # Source installs materialize discovery on first use. Always verify real
        # subprocess materialization into a fresh empty directory, then check
        # warm startup against that exact materialized cache.
        probe_cache = config_path.parent / "help-index-probe"
        destination = (
            help_index_dest
            if help_index_dest is not None
            else _effective_help_index_path(probe_cache, help_index.registry_key())
        )
        managed = _materialize_fresh_help_index(probe_cache, destination)
        if managed:
            redirect_snippet = (
                "from pathlib import Path as _Path\n"
                "import wgsextract_cli.cli.help_index as _hi\n"
                f"_hi.cache_path = lambda k: _Path({str(probe_cache)!r}) / 'cli' / k / 'help-index.json'\n"
            )
    code = f"""
import contextlib
import io
import json
import runpy
import sys

preloaded = set(sys.modules)
{redirect_snippet}import wgsextract_cli.main
argv = {argv!r}
with contextlib.redirect_stdout(io.StringIO()):
    if argv is None:
        from wgsextract_cli.cli.parser import build_parser
        build_parser()[0].format_help()
    else:
        sys.argv = ["wgsextract", "--config", {str(config_path)!r}, *argv]
        try:
            runpy.run_module("wgsextract_cli", run_name="__main__")
        except SystemExit as error:
            assert error.code == 0, error.code
heavy = {{"numpy", "pandas", "polars", "scipy", "jsonschema", "pyarrow", "psutil"}}
command_metadata = {{
    "_advanced_options", "_certification", "_command_needs", "_help_catalog",
    "_help_topics", "_messages", "_registry_metadata", "registry",
}}
implementations = {{
    "wgsextract_cli.core.ancestry",
    "wgsextract_cli.core.ancestry_reference",
    "wgsextract_cli.core.pgs",
    "wgsextract_cli.server",
}}
if argv in (
    ["--help"], ["--version"], ["help", "--all", "--json"],
    ["serve", "--help"], ["help", "serve"],
):
    implementations.add("wgsextract_cli.api")
if argv in (["--help"], ["--version"], ["help", "--all", "--json"]):
    implementations.update({{
        "importlib.metadata",
        "wgsextract_cli.core.settings_schema",
        "wgsextract_cli.core.resource_policy",
        "wgsextract_cli.commands._help_catalog",
        "wgsextract_cli.commands._help_topics",
        "wgsextract_cli.core.dependencies",
        "wgsextract_cli.core.run_log",
        "wgsextract_cli.core.utils",
        "concurrent.futures.thread",
    }})
if argv == ["--version"]:
    implementations.update({{
        "argparse", "wgsextract_cli.cli.parser", "wgsextract_cli.cli.help", "dataclasses",
    }})
if argv in (["--help"], ["--version"]):
    implementations.update({{
        "wgsextract_cli.cli.bootstrap", "wgsextract_cli.core.output_schema", "logging",
        "wgsextract_cli.core.execution_context",
    }})
if argv == ["inspect", "--help"]:
    implementations.update({{"wgsextract_cli.api.vcf", "wgsextract_cli.api._public"}})
if argv == ["help", "--all", "--json", "--full"]:
    implementations.add("wgsextract_cli.api._public")
print(json.dumps(sorted(
    name for name in sys.modules.keys() - preloaded
    if name.split(".")[0] in heavy or name in implementations
    or (name.startswith("wgsextract_cli.commands.")
        and name.split(".")[2] not in command_metadata)
)))
"""
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env=_help_cache_env(probe_cache),
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(completed.stdout)


@pytest.fixture(scope="module")
def _startup_probe_results(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    _help_cache_dir: Path,
) -> dict[tuple[str, ...] | None, list[str] | BaseException] | None:
    """Under serial runs, fan out collected startup subprocess probes concurrently."""
    if hasattr(request.config, "workerinput"):
        return None
    collected: list[list[str] | None] = []
    for item in request.session.items:
        if (
            getattr(item, "originalname", None)
            == "test_startup_regression_help_does_not_import_analysis_libraries"
            and hasattr(item, "callspec")
            and "argv" in item.callspec.params
        ):
            collected.append(item.callspec.params["argv"])
    if len(collected) <= 1:
        return None
    cfg_root = tmp_path_factory.mktemp("startup-probes")
    key_str = help_index.registry_key()
    probe_specs: list[tuple[list[str] | None, Path, Path | None]] = []
    for idx, argv in enumerate(collected):
        case_dir = cfg_root / f"case-{idx}"
        case_dir.mkdir()
        cfg = case_dir / "config.toml"
        cfg.touch()
        dest = (
            _effective_help_index_path(case_dir / "help-index-probe", key_str)
            if argv == ["help", "--all", "--json"]
            else None
        )
        probe_specs.append((argv, cfg, dest))
    workers = min(4, os.cpu_count() or 1, len(collected))
    results: dict[tuple[str, ...] | None, list[str] | BaseException] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures: dict[concurrent.futures.Future[list[str]], tuple[str, ...] | None] = {}
        for argv, cfg, dest in probe_specs:
            futures[
                pool.submit(
                    _run_startup_probe,
                    argv,
                    cfg,
                    _help_cache_dir,
                    help_index_dest=dest,
                )
            ] = _startup_probe_key(argv)
        for fut in concurrent.futures.as_completed(futures):
            key = futures[fut]
            try:
                results[key] = fut.result()
            except BaseException as exc:
                results[key] = exc
    return results


@pytest.mark.parametrize(
    "argv",
    [
        None,
        ["--help"],
        ["--version"],
        ["help", "--all", "--json"],
        ["help", "--all", "--json", "--full"],
        ["inspect", "--help"],
        ["serve", "--help"],
        ["help", "serve"],
        ["ancestry", "admixture", "--help"],
        ["health", "pgs", "--help"],
        ["call", "impute", "--help"],
    ],
)
def test_startup_regression_help_does_not_import_analysis_libraries(
    argv: list[str] | None,
    tmp_path: Path,
    _help_cache_dir: Path,
    _startup_probe_results: (
        dict[tuple[str, ...] | None, list[str] | BaseException] | None
    ),
) -> None:
    """#1506: discovery must not load analysis, serving, or unrelated API groups."""
    key = _startup_probe_key(argv)
    if _startup_probe_results is not None and key in _startup_probe_results:
        outcome = _startup_probe_results[key]
        if isinstance(outcome, BaseException):
            raise outcome
        assert outcome == []
        return
    config_path = tmp_path / "config.toml"
    config_path.touch()
    assert _run_startup_probe(argv, config_path, _help_cache_dir) == []


@pytest.mark.parametrize("joined", [False, True])
def test_1506_version_prints_with_desktop_config_and_keeps_warnings(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    joined: bool,
) -> None:
    from wgsextract_cli import __version__

    path = tmp_path / "desktop config.toml"
    path.write_text('cpu_threads = "many"\n', encoding="utf-8")
    options = [f"--config={path}"] if joined else ["--config", str(path)]
    with pytest.raises(SystemExit) as exc:
        main([*options, "--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"wgsextract {__version__}"
    assert "Ignoring invalid cpu_threads" in caplog.text
    assert str(path) in caplog.text


def test_startup_regression_fast_index_matches_live_help(capsys):
    """The fast discovery response must stay identical to the live parser."""
    from wgsextract_cli.core.config import settings_suspended

    with settings_suspended():
        live = parser.build_parser()[0]
        expected = cli_help.index_json(
            cli_help.command_index(live),
            cli_help.global_options_json(live),
            compact=True,
        )
    main(["help", "--all", "--json"])
    assert json.loads(capsys.readouterr().out) == json.loads(expected)


def test_full_json_dump_is_opt_in_and_keeps_command_details(capsys, entries):
    main(["help", "--all", "--json", "--full"])
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema"] == "wgsextract.help/1"
    assert [c["path"] for c in doc["commands"]] == [e.path for e in entries]
    snp = next(c for c in doc["commands"] if c["path"] == "call small")
    assert snp["examples"] and snp["outputs"] and snp["input_schema"]
    assert snp["usage"].startswith("wgsextract call small ")


def test_2085_storage_topic_keeps_advanced_cache_flags_discoverable(capsys):
    flags = {
        "--working-copies",
        "--working-copy-dir",
        "--working-copy-max-size",
        "--working-copy-idle-hours",
    }

    def global_flags(document):
        return {
            flag for option in document["global_options"] for flag in option["flags"]
        }

    main(["help", "--all", "--json"])
    compact = json.loads(capsys.readouterr().out)
    assert flags.isdisjoint(global_flags(compact))
    assert any(topic["name"] == "storage" for topic in compact["topics"])
    main(["help", "--all", "--json", "--full"])
    assert flags <= global_flags(json.loads(capsys.readouterr().out))
    main(["help", "storage", "--json"])
    (topic,) = json.loads(capsys.readouterr().out)["topics"]
    assert all(flag in topic["body"] for flag in flags)


def test_full_requires_json(capsys):
    assert "--full requires --json" in _usage_error(["help", "--full"], capsys)


def test_help_for_a_command_shows_its_examples_and_outputs(capsys):
    main(["help", "call", "small"])

    out = capsys.readouterr().out
    assert out.startswith("usage: wgsextract call small")
    assert "examples:\n  wgsextract call small --input sample.cram" in out
    assert "outputs (in the output directory unless noted):\n  snps.vcf.gz" in out


@pytest.mark.parametrize(
    ("argv", "hint"),
    [
        (["linage"], "unknown command 'linage'. Did you mean 'lineage'?"),
        (["call", "smal"], "unknown 'call' subcommand 'smal'. Did you mean 'small'?"),
        (["help", "call", "smal"], "Did you mean 'small'? See 'wgsextract help call'."),
        (["annotate", "vep", "--assembly", "grch38"], "Did you mean 'GRCh38'?"),
        (
            ["inspect", "--inptu", "x.bam"],
            "unrecognized option '--inptu'. Did you mean '--input'?",
        ),
        (
            ["inspect", "--inptu"],
            "Did you mean '--input'? See 'wgsextract inspect --help'.",
        ),
        (
            ["call", "small", "--inptu=x.bam"],
            "unrecognized option '--inptu'. Did you mean '--input'",
        ),
        (["microarray", "make", "--formts", "all"], "Did you mean '--formats'"),
        (
            ["help", "refrences"],
            "unknown command or topic 'refrences'. Did you mean 'references'?",
        ),
    ],
)
def test_typos_are_usage_errors_with_a_suggestion(argv, hint, capsys):
    assert hint in _usage_error(argv, capsys)


def test_an_unknown_subcommand_without_a_close_match_lists_the_choices(capsys):
    err = _usage_error(["vcf", "zzz"], capsys)
    assert "Choose from: filter, export, repair," in err


def test_2973_dev_fake_data_help_explains_scaled_round_trip_limit(root):
    text = " ".join(
        cli_help.resolve_command(root, ["dev", "fake-data"]).format_help().split()
    )

    assert "Default scaled output has a repetitive reference:" in text
    assert "MAPQ 0 and no variant calls." in text
    assert "It is not suitable for validating an align-then-call round trip." in text
    assert (
        "tests.htslib_helpers.snp_sample (a unique 3 kb reference with exact SNP truth)"
        in text
    )
    assert "extract FASTQ from its BAM before aligning." in text
    assert "Keep caller filters unchanged." in text


def test_vcf_help_marks_advanced_subcommands(root):
    vcf_text = cli_help.resolve_command(root, ["vcf"]).format_help()
    assert vcf_text.index("filter ") < vcf_text.index("trio")
    assert re.search(r"trio\s+\(advanced\) ", vcf_text)
    call_text = cli_help.resolve_command(root, ["call"]).format_help()
    assert call_text.index("small ") < call_text.index("clair3-onnx")
    assert re.search(r"clair3-onnx\s+\(advanced\) ", call_text)


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        return 1


def test_colour_only_on_a_terminal_without_no_color(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(os, "name", "posix")
    assert cli_help.use_color(_Tty()) and not cli_help.use_color(io.StringIO())
    monkeypatch.setenv("NO_COLOR", "1")
    assert not cli_help.use_color(_Tty())


def test_no_colour_when_a_windows_console_refuses_ansi(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(stdio, "enable_windows_vt", lambda fd: False)
    assert not cli_help.use_color(_Tty())
    monkeypatch.setattr(stdio, "enable_windows_vt", lambda fd: True)
    assert cli_help.use_color(_Tty())


def test_piped_help_has_no_colour():
    result = subprocess.run(
        [sys.executable, "-m", "wgsextract_cli.main", "help", "--all"],
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    assert "Start here" in result.stdout and not ANSI.search(result.stdout)


def test_help_index_has_no_settings_from_the_users_config(tmp_path):
    private = "joes-private-dir"
    paths = {
        key: f"/home/{private}/{key}"
        for key in (
            "input_path",
            "output_directory",
            "temp_directory",
            "reference_fasta",
            "log_dir",
            "vep_cache_directory",
            "default_input_vcf",
            "mother_vcf_path",
            "clinvar_vcf_path",
        )
    }
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + "".join(f'{key} = "{value}"\n' for key, value in paths.items())
        + "cpu_threads = 7\n",
        encoding="utf-8",
    )
    # Run in a real subprocess with help_index.cache_path redirected to a fresh
    # directory (overriding managed checkouts' tmp/cache as well as platform
    # cache dirs) so the index is built from scratch with the private config.
    fresh_cache = tmp_path / "help-cache"
    fresh_cache.mkdir()
    expected_index = fresh_cache / "cli" / help_index.registry_key() / "help-index.json"
    assert not expected_index.exists()
    commands = [
        ["help", "--all"],
        ["help", "--all", "--json"],
        ["help", "--all", "--json", "--full"],
        ["help", "vcf", "--json"],
    ]
    probe = (
        "import json, os, sys, tempfile\n"
        "from pathlib import Path\n"
        "import wgsextract_cli.cli.help_index as help_index\n"
        "from wgsextract_cli.main import main\n"
        "config = sys.argv[1]\n"
        "commands = json.loads(sys.argv[2])\n"
        "cache_dir = Path(sys.argv[3])\n"
        "help_index.cache_path = lambda key: cache_dir / 'cli' / key / 'help-index.json'\n"
        "outputs = {}\n"
        "with tempfile.TemporaryDirectory() as tmp:\n"
        "    out_path = Path(tmp) / 'stdout.txt'\n"
        "    for words in commands:\n"
        "        sys.stdout.flush()\n"
        "        saved_out = os.dup(1)\n"
        "        try:\n"
        "            with out_path.open('wb') as out_f:\n"
        "                try:\n"
        "                    os.dup2(out_f.fileno(), 1)\n"
        "                    main(['--config', config, *words])\n"
        "                finally:\n"
        "                    sys.stdout.flush()\n"
        "                    os.dup2(saved_out, 1)\n"
        "        finally:\n"
        "            os.close(saved_out)\n"
        "        outputs[' '.join(words)] = out_path.read_text(\n"
        "            encoding='utf-8', errors='replace'\n"
        "        )\n"
        "sys.stdout.write(json.dumps(outputs))\n"
        "sys.stdout.flush()\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            probe,
            str(config),
            json.dumps(commands),
            str(fresh_cache),
        ],
        env=_help_cache_env(fresh_cache),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    assert expected_index.is_file()
    assert private not in expected_index.read_text(encoding="utf-8")
    assert result.stdout.startswith("{") and result.stdout.endswith("}"), (
        f"Unexpected output on batch subprocess stdout: {result.stdout!r}"
    )
    outputs = json.loads(result.stdout)
    for words, out in outputs.items():
        assert private not in out, words
    doc = json.loads(outputs["help --all --json"])
    threads = next(o for o in doc["global_options"] if "--threads" in o["flags"])
    assert "default" not in threads


def test_first_sentence_keeps_abbreviations():
    text = "Download maps (e.g. GENCODE) for genes. More detail."
    assert cli_help.first_sentence(text) == "Download maps (e.g. GENCODE) for genes."


def test_journey_steps_and_deprecation_replacements_are_runnable_commands(
    built_parser,
):
    # #352: the "start from what you have" paths and the deprecation notices
    # must name commands a user can actually run.
    for words in [
        *(step.split() for journey in JOURNEYS for step, _why in journey.steps),
        *(d.replacement.split() for d in DEPRECATIONS),
    ]:
        flags = [w for w in words if w.startswith("-")]
        path = " ".join(w for w in words if not w.startswith("-"))
        args = parser.parse_args(*built_parser, words)[0]
        assert args._command == path and callable(args.func), words
        assert all(f.lstrip("-").replace("-", "_") in vars(args) for f in flags)


def test_a_deprecated_command_still_runs_warns_and_is_listed_apart(
    tmp_path, capsys, monkeypatch
):
    # #352: a deprecated command keeps working and says what to use instead, in
    # the result and on stderr; 'help --all' lists it apart.
    monkeypatch.setattr(parser, "build_parser", _REAL_BUILD_PARSER)
    retired = Deprecation("ref status", "ref list", "9.9.0")
    monkeypatch.setitem(DEPRECATED, retired.path, retired)

    main(["--json", "ref", "status", "--ref", str(tmp_path)])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["status"] == "ok"
    assert [w["code"] for w in result["warnings"]] == ["deprecated_command"]
    assert result["warnings"][0]["details"] == {
        "replacement": "ref list",
        "remove_in": "9.9.0",
    }
    assert "ref list" in captured.err

    main(["help", "--all"])
    deprecated = capsys.readouterr().out.split("Deprecated:", 1)[1]
    assert "ref status" in deprecated and "Use 'ref list'" in deprecated
    main(["help", "--all", "--json"])
    doc = json.loads(capsys.readouterr().out)
    marked = {c["path"]: c["deprecated"] for c in doc["commands"] if "deprecated" in c}
    assert marked == {
        "ref status": {
            "replacement": "ref list",
            "remove_in": "9.9.0",
            "without_subcommand": False,
        }
    }


@pytest.mark.parametrize(
    ("argv", "error"),
    [
        (["ref", "catalog"], "unknown 'ref' subcommand 'catalog'"),
        (["vep", "--input", "x.vcf.gz"], "unknown command 'vep'"),
        (["data", "--ref", "/tmp"], "give a subcommand: list, status, get"),
    ],
)
def test_removed_duplicate_commands_are_usage_errors(argv, error, capsys):
    # Unknown or incomplete commands fail cleanly with exit code 2.
    with pytest.raises(SystemExit) as exit_info:
        main(argv)
    assert exit_info.value.code == 2
    assert error in capsys.readouterr().err


def test_ref_list_command_lists_the_library(tmp_path, capsys):
    main(["--json", "ref", "list", "--ref", str(tmp_path)])

    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ok"
    assert result["details"]["library"] == str(tmp_path)
    assert {g["status"] for g in result["details"]["genomes"]} == {"missing"}


def test_1247_ref_list_reports_downloaded_gnomad_table(tmp_path, capsys):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    (downloads / "gnomad_hg38.tsv.gz").touch()

    main(["--json", "ref", "list", "--ref", str(tmp_path)])

    resources = json.loads(capsys.readouterr().out)["details"]["resources"]
    assert resources["hg38"]["gnomad"] is True
    assert resources["hg19"]["gnomad"] is False


def _parse(words: list[str]):
    return parser.parse_args(*parser.build_parser(lazy=True), words)[0]


def test_default_help_leaves_out_advanced_options_that_help_all_shows(capsys):
    with pytest.raises(SystemExit):
        main(["microarray", "make", "--help"])
    short = capsys.readouterr().out
    with pytest.raises(SystemExit) as exit_info:
        main(["microarray", "make", "--help-all"])
    assert exit_info.value.code == 0
    full = capsys.readouterr().out
    assert "--min-gq" not in short and "--help-all" in short and "--min-gq" in full
    assert len(short.splitlines()) < len(full.splitlines())
    assert (
        _parse(["microarray", "make", "--input", "x.cram", "--min-gq", "20"]).min_gq
        == 20
    )


def test_advanced_options_name_real_options(root):
    found: set[str] = set()
    for path, flags in ADVANCED_OPTIONS.items():
        known = cli_help.resolve_command(root, path.split())._option_string_actions
        assert set(flags) <= set(known), path
    for entry in cli_help.command_index(root):
        found.update(entry.parser._option_string_actions)
    assert set(COMMON_ADVANCED) <= found


def test_help_topics_are_listed_readable_and_their_examples_parse(
    capsys, root, built_parser
):
    assert not (
        {"topics", *HELP_TOPICS} & {n for n, _, _ in cli_help._subcommands(root)}
    )
    for name, topic in HELP_TOPICS.items():
        assert all(len(line) <= 80 for line in topic.body.splitlines()), name
        for line in topic.body.splitlines():
            if line.startswith("  wgsextract "):
                parser.parse_args(*built_parser, shlex.split(line)[1:])

    main(["help", "topics"])
    listing = capsys.readouterr().out
    assert all(name in listing for name in HELP_TOPICS)
    main(["help", "exit-codes"])
    assert capsys.readouterr().out == HELP_TOPICS["exit-codes"].body
    main(["help", "--json", "manifests"])
    (topic,) = json.loads(capsys.readouterr().out)["topics"]
    assert topic["name"] == "manifests" and topic["body"]


def test_coverage_topic_quotes_the_default_depth_thresholds(capsys):
    main(["help", "coverage"])
    text = " ".join(capsys.readouterr().out.split())
    diploid = Settings().qc_min_diploid_depth
    haploid = Settings().qc_min_haploid_depth
    assert f"warn below {diploid:g}x on autosomes and {haploid:g}x on chrY" in text


def test_typed_commands_embed_their_input_schema(capsys, root):
    main(["help", "--all", "--json", "--full"])
    doc = json.loads(capsys.readouterr().out)
    typed = {c["path"]: c for c in doc["commands"] if "input_schema" in c}
    assert {"microarray make", "call small", "lineage y"} <= set(typed)
    kinds = {"integer": "integer", "number": "number", "boolean": "flag"}
    for path, command in typed.items():
        known = cli_help.resolve_command(root, path.split())._option_string_actions
        options = {flag: o for o in command["options"] for flag in o.get("flags", [])}
        positionals = {o["metavar"] for o in command["options"] if "positional" in o}
        for prop in command["input_schema"]["properties"].values():
            if "x-cli-positional" in prop:
                assert prop["x-cli-positional"] in positionals, path
                continue
            assert prop["x-cli-flag"] in known, path
            kind = prop["type"][0] if isinstance(prop["type"], list) else prop["type"]
            if prop["x-cli-flag"] in options and kind in ("string", *kinds):
                # The CLI view and the schema agree, custom converters included.
                expected = kinds.get(kind, "string")
                assert options[prop["x-cli-flag"]]["type"] == expected, prop
    qc_depth = next(
        o for o in typed["microarray make"]["options"] if o["dest"] == "qc_min_depth"
    )
    assert qc_depth["type"] == "number"


def _value(option: dict) -> str:
    if "choices" in option:
        return option["choices"][0]
    return {"integer": "1", "number": "1.5"}.get(option["type"], "sample.cram")


def test_an_agent_can_go_from_help_json_to_valid_invocations(
    capsys, built_parser, monkeypatch
):
    """Compact index -> per-command schema -> a valid invocation, for every
    command, without needing the full dump."""
    main(["help", "--all", "--json"])
    out = capsys.readouterr().out
    doc = json.loads(out)
    chip = [
        c for c in doc["commands"] if c["tier"] == CORE and "23andMe" in c["summary"]
    ]
    assert [c["path"] for c in chip] == ["microarray make"]
    main(["help", *chip[0]["path"].split(), "--json"])
    chip_details = json.loads(capsys.readouterr().out)["commands"][0]
    schema = chip_details["input_schema"]
    flag = schema["properties"]["input"]["x-cli-flag"]
    formats = next(o for o in chip_details["options"] if o["dest"] == "formats")
    root, base = built_parser
    args = parser.parse_args(
        root,
        base,
        ["microarray", "make", flag, "sample.cram", formats["flags"][0], "23andme_v5"],
    )[0]
    assert (args._command, args.input, args.formats) == (
        "microarray make",
        "sample.cram",
        "23andme_v5",
    )

    monkeypatch.setattr(parser, "build_parser", lambda *, lazy=False: (root, base))
    for entry in doc["commands"]:
        cli_help.run_help(
            parser.argparse.Namespace(
                topic=entry["path"].split(),
                json=True,
                all_commands=False,
                full=False,
            ),
            root,
        )
        details = json.loads(capsys.readouterr().out)
        command = next(c for c in details["commands"] if c["path"] == entry["path"])
        known_flags = {f for o in command["options"] for f in o.get("flags", [])}
        assert set(entry["key_flags"]) <= known_flags, entry["path"]
        words = command["path"].split()
        for option in command["options"]:
            if option.get("positional") and option.get("nargs") not in ("*", "?"):
                words.append(_value(option))
            elif option.get("required"):
                words.append(option["flags"][0])
                if option["type"] != "flag":
                    words.append(_value(option))
        args, _ = parser.parse_args(root, base, words)
        assert args._command == command["path"], words


def test_help_stays_token_efficient(capsys, record_property):
    """Gate individual command help and the average, not command count."""
    with pytest.raises(SystemExit):
        main(["--help"])
    assert len(capsys.readouterr().out) <= 6_000
    main(["help", "--all"])
    record_property("help_text_index_characters", len(capsys.readouterr().out))
    main(["help", "--all", "--json"])
    output = capsys.readouterr().out
    assert len(output) <= 60_000
    # Tokenizer approximation: split words/numbers/punctuation before allowing
    # at most four characters per word piece. Unlike len(text)/4, this accounts
    # for JSON punctuation and fragmented identifiers without model downloads.
    pieces = re.findall(r"[^\W\d_]+|\d{1,3}|_|[^\w\s]", output)
    estimated_tokens = sum((len(piece) + 3) // 4 for piece in pieces)
    record_property("help_index_estimated_tokens", estimated_tokens)
    assert estimated_tokens <= 21_000
    main(["help", "--all", "--json", "--full"])
    output = capsys.readouterr().out
    record_property("help_total_characters", len(output))
    commands = json.loads(output)["commands"]
    sizes = {
        command["path"]: len(json.dumps(command, separators=(",", ":")))
        for command in commands
    }
    # Gate individual schemas and the average, never the number of commands.
    # A new command has room without changing a shared total in every PR.
    # The #2181 data group consolidation reduced total --full JSON help by ~28k
    # chars (495k -> ~467k) while shrinking the denominator (165 -> 142 commands).
    assert all(size <= 12_000 for size in sizes.values()), sizes
    assert sum(sizes.values()) / len(sizes) <= 3_350, sizes


def test_next_step_hints_parse_to_commands(built_parser):
    values = {"source": "--input s.cram", "bam": "s.bam", "vcf": "s.vcf.gz"}
    for path, templates in NEXT_STEPS.items():
        assert path in COMMAND_HELP, path
        for template in templates:
            words = shlex.split(template.format(**values))
            assert parser.parse_args(*built_parser, words[1:])[0]._command != path, (
                template
            )


def _finished(command: str, *outputs: tuple[str, str]) -> CommandResult:
    result = CommandResult(command=command)
    result.outputs = [FileRecord(path, kind, "output") for path, kind in outputs]
    return result


def test_next_step_hints_only_on_a_terminal_and_not_for_json_or_quiet(monkeypatch):
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(os, "name", "posix")
    args = parser.argparse.Namespace(input="my genome.cram", genome=None)
    result = _finished("call small", ("/data/snps.vcf.gz", "vcf"))

    tty = _Tty()
    hints.print_next_steps(args, result, tty)
    assert "annotate clinvar --vcf-input /data/snps.vcf.gz" in tty.getvalue()
    assert ANSI.search(tty.getvalue())

    for changes in ({"json": True}, {"quiet": True}):
        tty = _Tty()
        hints.print_next_steps(
            parser.argparse.Namespace(**vars(args), **changes), result, tty
        )
        assert tty.getvalue() == "", changes
    piped = io.StringIO()
    hints.print_next_steps(args, result, piped)
    assert piped.getvalue() == ""
    result.exit_code = 1
    hints.print_next_steps(args, result, tty := _Tty())
    assert tty.getvalue() == ""

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(stdio, "enable_windows_vt", lambda fd: False)
    hints.print_next_steps(args, _finished("inspect"), tty := _Tty())
    assert (
        "--input 'my genome.cram'" in tty.getvalue()
        or '"my genome.cram"' in tty.getvalue()
    )
    assert not ANSI.search(tty.getvalue())


def test_next_step_hints_skip_what_the_run_cannot_fill():
    args = parser.argparse.Namespace(input=None, genome="family/joe")
    assert hints.next_steps("reads realign", args, []) == []
    assert hints.next_steps("microarray make", args, [])[0].endswith(
        "--genome family/joe"
    )


def test_next_step_hints_keep_the_runs_input_reference_and_config():
    args = _parse(
        [
            "--config",
            "p.toml",
            "inspect",
            "--genome",
            "joe",
            "--input",
            "b.cram",
            "--ref",
            "r",
        ]
    )
    (hint, *_) = hints.next_steps("inspect", args, [])
    assert _parse(shlex.split(hint)[1:]).genome == "joe"
    for words in ("--genome joe --input b.cram", "--ref r", "--config p.toml"):
        assert words in hint
    # --genome alone fills in --input; the hint shouldn't repeat it.
    args = parser.argparse.Namespace(genome="joe", input="/lib/joe/a.cram")
    assert "--input" not in hints.next_steps("inspect", args, [])[0]


def test_next_step_quotes_powershell_literals(monkeypatch):
    from wgsextract_cli.cli import argv
    from wgsextract_cli.commands import _next_steps

    monkeypatch.setattr(argv, "current_shell", lambda: "powershell")
    assert _next_steps.quote(r"C:\Data\$sample's.vcf") == "'C:\\Data\\$sample''s.vcf'"


@pytest.mark.parametrize(
    "shell,path", [("cmd", r"C:\Data\%sample%.vcf"), ("powershell", 'sample"one.vcf')]
)
def test_next_step_hints_skip_unrepresentable_arguments(monkeypatch, shell, path):
    from wgsextract_cli.cli import argv

    monkeypatch.setattr(argv, "current_shell", lambda: shell)
    args = parser.argparse.Namespace(input=path)
    assert hints.next_steps("inspect", args, [], details={"inspect_kind": "vcf"}) == []
    args = parser.argparse.Namespace(
        input="sample.vcf", config_path=path, _explicit_dests={"config_path"}
    )
    assert hints.next_steps("inspect", args, [], details={"inspect_kind": "vcf"}) == []


def test_next_step_hints_keep_safe_output_for_unquotable_input(monkeypatch):
    from wgsextract_cli.cli import argv

    monkeypatch.setattr(argv, "current_shell", lambda: "cmd")
    args = parser.argparse.Namespace(input="100%.bam")
    outputs = [FileRecord("realigned.bam", "bam", "output")]
    assert hints.next_steps("reads realign", args, outputs) == [
        "wgsextract inspect --input realigned.bam"
    ]
    assert hints.next_steps("qc coverage", args, outputs) == []


@pytest.mark.parametrize("dest", ["ref", "config_path"])
def test_next_step_hints_drop_safe_output_for_unquotable_context(monkeypatch, dest):
    from wgsextract_cli.cli import argv

    monkeypatch.setattr(argv, "current_shell", lambda: "cmd")
    args = parser.argparse.Namespace(
        input="input.bam", _explicit_dests={dest}, **{dest: "100%"}
    )
    outputs = [FileRecord("realigned.bam", "bam", "output")]
    assert hints.next_steps("reads realign", args, outputs) == []


def test_next_step_hints_keep_genome_for_implicit_unquotable_input(monkeypatch):
    from wgsextract_cli.cli import argv

    monkeypatch.setattr(argv, "current_shell", lambda: "cmd")
    args = parser.argparse.Namespace(genome="sample", input="100%.bam")
    assert hints.next_steps("microarray make", args, []) == [
        "wgsextract lineage mt --genome sample"
    ]
