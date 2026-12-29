"""The command-line parser: config defaults against explicit options, --genome,
the help and config commands."""

import argparse
import json
import os
import signal
import subprocess
import sys
import tomllib
from argparse import Namespace
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.vcf_pipeline_helpers import cached_eager_parser, cached_lazy_parser
from wgsextract_cli.cli import parser
from wgsextract_cli.cli.dispatch import dispatch_command
from wgsextract_cli.core import config
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.settings_schema import DEV_SETTINGS, SETTINGS, STORAGE_SETTINGS
from wgsextract_cli.core.working_copies import working_copy_options
from wgsextract_cli.main import main


def _config(text: str) -> Path:
    path = config.get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    config.reload_settings()
    return path


def _parse(argv: list[str]) -> tuple[Namespace, set[str]]:
    return parser.parse_args(*cached_lazy_parser(), argv)


def test_2082_child_cli_inherits_explicit_working_copy_options(tmp_path, monkeypatch):
    _config('[storage]\nworking_copies = "always"\nworking_copy_idle_hours = 24\n')
    monkeypatch.chdir(tmp_path)
    child_dir = tmp_path / "child"
    child_dir.mkdir()
    script = """
import json, sys
from wgsextract_cli.cli.parser import build_parser, parse_args
args, _ = parse_args(*build_parser(lazy=True), sys.argv[1:])
print(json.dumps([args.working_copies, args.working_copy_dir,
                  args.working_copy_max_size, args.working_copy_idle_hours]))
"""
    with working_copy_options(
        working_copies="never",
        working_copy_dir="local SSD",
        working_copy_max_size=1.5,
        working_copy_idle_hours=0,
    ):
        completed = subprocess.run(
            [sys.executable, "-c", script, *config.config_args(), "inspect"],
            cwd=child_dir,
            capture_output=True,
            check=True,
            text=True,
        )
    assert json.loads(completed.stdout) == [
        "never",
        str(tmp_path / "local SSD"),
        1.5,
        0,
    ]


@pytest.mark.parametrize("flag", ["--assembly", "--vep-assembly"])
def test_vep_run_assembly_aliases_preserve_the_runtime_destination(flag, caplog):
    from wgsextract_cli.commands.annotate.vep import _apply_forced_assembly
    from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary

    args, explicit = _parse(["annotate", "vep", flag, "GRCh37"])
    assert args.vep_assembly == "GRCh37"
    assert "vep_assembly" in explicit
    lib = ReferenceLibrary(None)
    lib.fasta = "/lib/GRCh38.fa"
    _apply_forced_assembly(lib, args.vep_assembly)
    assert lib.build == "hg19" and lib.fasta is None
    assert "--assembly GRCh37" in caplog.text
    assert "--vep-assembly" not in caplog.text


def test_vep_download_assembly_still_selects_the_cache_build():
    args, _ = _parse(["data", "get", "vep", "--assembly", "GRCh37"])
    assert args.assembly == "GRCh37"


def test_config_supplies_defaults_that_options_override():
    _config(
        'input = "/cfg/in.bam"\noutdir = "/cfg/out"\nref = "/cfg/ref.fa"\n'
        'memory = "5G"\nthreads = 6\ndebug_mode = true\n'
    )

    args, explicit = _parse(["inspect"])
    assert (args.input, args.outdir, args.ref) == (
        "/cfg/in.bam",
        "/cfg/out",
        "/cfg/ref.fa",
    )
    assert (args.memory, args.threads, args.debug) == ("5G", 6, True)
    assert explicit == set() and args._explicit_dests == set()

    args, explicit = _parse(["-i", "x.bam", "inspect", "--memory=3G", "-t", "2"])
    assert (args.input, args.memory, args.threads) == ("x.bam", "3G", 2)
    assert args.outdir == "/cfg/out"
    assert explicit == {"input", "memory", "threads"} == args._explicit_dests


def test_shared_flags_and_typed_options_are_explicit():
    args, explicit = _parse(["--parent-pid", "42", "inspect", "--quiet", "--debug"])

    assert args.parent_pid == 42
    assert args.quiet is True and args.debug is True
    assert explicit == {"parent_pid", "quiet", "debug"}


def test_parse_args_reads_sys_argv_by_default(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["wgsextract", "inspect", "--outdir", "o"])

    args, explicit = parser.parse_args(*cached_eager_parser())

    assert (args.command, args.outdir, explicit) == ("inspect", "o", {"outdir"})


def test_help_command_prints_the_command_tree(capsys):
    main(["help"])

    out = capsys.readouterr().out
    assert "GLOBAL OPTIONS:" in out and "--genome" in out
    tree = out.split("COMMAND TREE:", 1)[1].splitlines()
    tools = next(i for i, line in enumerate(tree) if line.startswith("- tools"))
    assert any(line.startswith("  - check") for line in tree[tools + 1 :])


def test_full_help_flag_prints_the_tree_and_exits(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--full-help"])

    assert exit_info.value.code == 0
    assert "COMMAND TREE:" in capsys.readouterr().out


def test_no_command_prints_usage(capsys):
    main([])

    assert "usage:" in capsys.readouterr().out


def test_config_command_shows_set_values_and_redacts_keys(capsys, tmp_path):
    path = _config(
        f"output_directory = '{tmp_path / 'out'}'\n"
        'signing_key = "/home/me/.ssh/id_ed25519"\n'
    )

    main(["config"])

    out = capsys.readouterr().out
    assert f"Config File:      {path}" in out
    lines = {line.split()[0]: line for line in out.splitlines() if line.strip()}
    assert str(tmp_path / "out") in lines["output_directory"]
    assert "[SET]" in lines["output_directory"]
    assert "<redacted>" in lines["signing_key"] and "id_ed25519" not in out
    assert "[DEFAULT/UNSET]" in lines["reference_library"]
    assert "does not exist yet" not in out


def test_showing_the_config_does_not_create_the_output_directory(tmp_path):
    outdir = tmp_path / "media" / "nas" / "wgse"
    _config(f"output_directory = '{outdir}'\n")

    main(["config"])

    assert not (tmp_path / "media").exists()


@pytest.mark.parametrize(
    ("answer", "created", "message"),
    [("y", True, "Created default config"), ("n", False, "Skipping bootstrap")],
)
def test_config_command_offers_to_bootstrap_a_default_config(
    monkeypatch, capsys, answer, created, message
):
    path = config.get_config_path()
    path.unlink()
    monkeypatch.setattr("builtins.input", lambda prompt: answer)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    main(["config"])

    assert path.exists() is created
    assert message in capsys.readouterr().out
    if created:
        assert path.read_text(encoding="utf-8") == parser.DEFAULT_CONFIG


def test_config_bootstrap_survives_a_closed_stdin(monkeypatch, capsys, tmp_path):
    def closed(prompt):
        raise EOFError

    monkeypatch.setattr("builtins.input", closed)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    parser.bootstrap_default_config(tmp_path / "cfg" / "config.toml")

    assert "Bootstrap cancelled." in capsys.readouterr().out
    assert not (tmp_path / "cfg").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal and signal")
def test_1746_interrupt_config_prompt_without_enter(tmp_path):
    import pty
    import select
    import time

    config_path = tmp_path / "missing.toml"
    # With no config file to set state_directory in, the CLI would keep its
    # command-name migration marker in the checkout's state/; keep it here.
    launcher = (
        "import sys\n"
        "from pathlib import Path\n"
        "from wgsextract_cli.core import last_run\n"
        "from wgsextract_cli.main import main\n"
        "last_run._default_state_directory = lambda: Path(sys.argv[1])\n"
        "main(sys.argv[2:])\n"
    )
    master, terminal = pty.openpty()
    try:
        with subprocess.Popen(
            [
                sys.executable,
                "-c",
                launcher,
                str(tmp_path / "state"),
                "--config",
                str(config_path),
                "config",
            ],
            stdin=terminal,
            stdout=terminal,
            stderr=subprocess.DEVNULL,
        ) as process:
            try:
                output = b""
                # CLI startup can be slow on a loaded hosted macOS runner.
                prompt_deadline = time.monotonic() + 60
                while b"Would you like to bootstrap" not in output:
                    remaining = prompt_deadline - time.monotonic()
                    # contract: #2880 bounds a hung CLI with one overall deadline.
                    assert remaining > 0, (
                        f"Timed out waiting for bootstrap prompt: {output!r}"
                    )
                    if select.select([master], [], [], min(1, remaining))[0]:
                        chunk = os.read(master, 8192)
                        output += chunk
                        assert chunk, (
                            f"Terminal closed before bootstrap prompt: {output!r}"
                        )
                    else:
                        assert process.poll() is None, (
                            f"CLI exited before bootstrap prompt (exit {process.returncode}): {output!r}"
                        )
                interrupt_deadline = time.monotonic() + 15
                process.send_signal(signal.SIGINT)
                try:
                    returncode = process.wait(
                        timeout=interrupt_deadline - time.monotonic()
                    )
                except subprocess.TimeoutExpired:
                    pytest.fail(
                        f"CLI did not exit after SIGINT at bootstrap prompt: {output!r}"
                    )
                assert returncode == 130, output
                assert not config_path.exists()
            finally:
                if process.poll() is None:
                    process.kill()
    finally:
        os.close(terminal)
        os.close(master)


def test_1230_config_bootstrap_keeps_a_config_saved_while_it_prompted(
    monkeypatch, capsys, tmp_path
):
    # Issue #1230: the app may save config.toml while the prompt waits.
    path = tmp_path / "config.toml"

    def answer(prompt):
        path.write_text('reference_library = "/ref"\n', encoding="utf-8")
        return "y"

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    parser.bootstrap_default_config(path)

    assert path.read_text(encoding="utf-8") == 'reference_library = "/ref"\n'
    assert "created meanwhile" in capsys.readouterr().out


def test_every_default_config_entry_is_a_setting_once_uncommented():
    """The bootstrapped file is all comments; uncommenting an example line must
    set a canonical setting from settings_schema, never a short alias."""
    assert tomllib.loads(parser.DEFAULT_CONFIG) == {}
    examples = [
        line.lstrip("# ").split("#")[0]
        for line in parser.DEFAULT_CONFIG.splitlines()
        # Table headers too: [y_trees.<id>] examples come last, as they must.
        if " = " in line or line.startswith("# [")
    ]
    uncommented = tomllib.loads("\n".join(examples))
    for table, schema in (("dev", DEV_SETTINGS), ("storage", STORAGE_SETTINGS)):
        for key in uncommented.pop(table):
            assert key in schema, key
    for key in uncommented:
        assert key in SETTINGS, key
        assert key not in config.CONFIG_ALIASES, key


def test_2650_desktop_config_aliases_match_python_config_aliases():
    """Desktop setup and settings must use every CLI alias in the same order."""
    go_path = (
        Path(__file__).resolve().parents[1]
        / "daemon/internal/runner/config_bootstrap.go"
    )
    source = go_path.read_text(encoding="utf-8")
    body = source.split("var ConfigAliases =", 1)[1].split("\n}", 1)[0]
    pairs = []
    for line in body.splitlines()[1:]:
        line = line.strip().rstrip(",")
        if not line or line.startswith("//"):
            continue
        alias, canonical = json.loads(f"[{line[1:-1]}]")
        pairs.append((alias, canonical))
    assert pairs == list(config.CONFIG_ALIASES.items())


# --genome replaces the inputs the user didn't give with the genome folder's.


@pytest.fixture
def genome(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.input.validate_alignment_input",
        lambda path: None,
    )
    library = tmp_path / "genomes"
    folder = library / "ken"
    (folder / "calls").mkdir(parents=True)
    for name in ("ken.bam", "calls/ken.vcf.gz", "ken_R1.fastq.gz", "ken_R2.fastq.gz"):
        (folder / name).write_text("x", encoding="utf-8")
    settings["genome_library"] = str(library)
    return folder


def _dispatched(argv: list[str]) -> Namespace:
    """The arguments a command function receives for this command line."""
    args, explicit = _parse(argv)
    seen = []
    args.func = seen.append
    dispatch_command(args, explicit)
    return seen[0]


def test_genome_uses_normal_output_location_unless_a_folder_is_chosen(genome, tmp_path):
    args = _dispatched(["--genome", "ken", "inspect"])
    assert (args.input, args.outdir) == (
        str(genome / "ken.bam"),
        str(genome / "WGSEv6"),
    )

    out = tmp_path / "mine"
    args = _dispatched(
        ["inspect", "--genome", "ken", "-i", "my.bam", "--outdir", str(out)]
    )
    assert (args.input, args.outdir) == ("my.bam", str(out))
    assert out.is_dir()


@pytest.mark.parametrize(
    "argv",
    [
        ["--genome", "ken", "inspect", "-imy.bam"],
        ["--genome", "ken", "inspect", "--inp", "my.bam"],
    ],
)
def test_genome_keeps_an_input_in_any_spelling_argparse_accepts(genome, argv):
    assert _dispatched(argv).input == "my.bam"


@pytest.mark.parametrize(
    ("argv", "field", "expected"),
    [
        (
            ["vcf", "filter", "--vcf-input", "my.vcf.gz", "--expr", "QUAL>1"],
            "vcf_input",
            "my.vcf.gz",
        ),
        (
            [
                "vcf",
                "trio",
                "--proband",
                "p.vcf.gz",
                "--mother",
                "m.vcf.gz",
                "--father",
                "f.vcf.gz",
            ],
            "proband",
            "p.vcf.gz",
        ),
        (
            ["reads", "align", "--r1", "a_R1.fq.gz", "--r2", "a_R2.fq.gz"],
            "r1",
            "a_R1.fq.gz",
        ),
    ],
)
def test_genome_keeps_command_inputs_the_user_gave(
    genome, argv, field, expected, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    if field == "r1":
        for name in ("a_R1.fq.gz", "a_R2.fq.gz"):
            (tmp_path / name).write_bytes(b"reads")
    args = _dispatched(["--genome", "ken", *argv])
    assert getattr(args, field) == expected


def test_tokens_after_double_dash_are_not_options():
    args, explicit = _parse(["library", "examples", "get", "--", "--debug"])

    assert args.example_ids == ["--debug"]
    assert args.debug is False and "debug" not in explicit


# Global options parse the same before the command and after it (#348).

GLOBALS = [
    "--input", "in.bam", "-o", "out", "--genome", "g", "--ref", "r.fa",
    "-t", "2", "--memory=3G", "--tmp-dir", "tmp", "--json", "--quiet",
    "--debug", "--log-file", "run.log", "--keep-awake", "--no-atomic-output",
    "--config", "c.toml", "--parent-pid", "7",
]  # fmt: skip


def _commands(
    command: argparse.ArgumentParser, path: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], argparse.ArgumentParser]]:
    """Every runnable command, once per parser (aliases skipped)."""
    seen: list[argparse.ArgumentParser] = []
    groups = [a for a in command._actions if isinstance(a, argparse._SubParsersAction)]
    if path and not any(group.required for group in groups):
        yield path, command
    for group in groups:
        for name, sub in group.choices.items():
            if not any(sub is done for done in seen):
                seen.append(sub)
                yield from _commands(sub, (*path, name))


def _required_args(command: argparse.ArgumentParser) -> list[str]:
    """Placeholder values for the command's own required arguments."""
    argv: list[str] = []
    groups = [g for g in command._mutually_exclusive_groups if g.required]
    for action in command._actions:
        if isinstance(action, argparse._SubParsersAction):
            continue
        if action.nargs == 0:
            argv += action.option_strings[:1] if action.required else []
            continue
        value = str(action.choices and next(iter(action.choices)) or "1")
        if not action.option_strings:
            if action.nargs not in ("?", "*"):
                argv.append(value)
        elif action.required or any(g._group_actions[0] is action for g in groups):
            argv += [action.option_strings[0], value]
    return argv


# The tree's shape doesn't depend on the config, so it can be read at collection.
with config.settings_suspended():
    COMMAND_PATHS = [path for path, _ in _commands(cached_eager_parser()[0])]


@pytest.fixture(scope="module")
def _shared_parser() -> tuple[
    tuple[argparse.ArgumentParser, argparse.ArgumentParser],
    dict[tuple[str, ...], list[str]],
]:
    from wgsextract_cli.core.config import settings_suspended

    with settings_suspended():
        built = cached_eager_parser()
        required_by_path = {
            path: _required_args(cmd) for path, cmd in _commands(built[0])
        }
    return built, required_by_path


@pytest.mark.parametrize("path", COMMAND_PATHS, ids=" ".join)
def test_global_options_parse_the_same_before_or_after_the_command(
    path, _shared_parser
):
    built, required_by_path = _shared_parser
    required = required_by_path[path]
    before, explicit = parser.parse_args(*built, [*GLOBALS, *path, *required])
    assert before.input == "in.bam" and before.parent_pid == 7
    for split in range(1, len(path) + 1):
        argv = [*path[:split], *GLOBALS, *path[split:], *required]
        after, after_explicit = parser.parse_args(*built, argv)
        assert vars(after) == vars(before), argv
        assert after_explicit == explicit


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["-i", "a.bam", "inspect", "--input", "b.bam"], "'-i a.bam' and '--input b.bam'"),
        (["call", "-t", "auto", "small", "-t", "4"], "'-t auto' and '-t 4'"),
        (["--keep-awake", "inspect", "--no-keep-awake"], "'--keep-awake' and '--no-keep-awake'"),
        (["--outdir", "a", "--outdir", "b", "inspect", "-o", "a"], "'--outdir b' and '-o a'"),
        # Only each level's last value counts, whatever the order (#371 review).
        (["--input", "a", "inspect", "--input", "a", "--input", "b"], "'--input a' and '--input b'"),
        (["--keep-awake", "inspect", "--keep-awake", "--no-keep-awake"], "'--keep-awake' and '--no-keep-awake'"),
        (["--no-atomic-output", "call", "--atomic-output", "small", "--no-atomic-output"], "'--no-atomic-output' and '--atomic-output'"),
    ],
)  # fmt: skip
def test_conflicting_global_options_are_a_usage_error(argv, message, capsys):
    with pytest.raises(SystemExit) as exit_info:
        _parse(argv)

    assert exit_info.value.code == 2
    assert message in capsys.readouterr().err


def test_a_global_option_repeated_with_the_same_value_is_allowed():
    args, explicit = _parse(["-i", "a.bam", "--json", "inspect", "--input", "a.bam", "--json"])  # fmt: skip
    assert (args.input, args.json, explicit) == ("a.bam", True, {"input", "json"})


@pytest.mark.parametrize(
    ("argv", "dest", "expected"),
    [
        (["-i", "a", "inspect", "-i", "b", "-i", "a"], "input", "a"),
        (["--no-keep-awake", "inspect", "--keep-awake", "--no-keep-awake"], "keep_awake", False),
    ],
)  # fmt: skip
def test_levels_agreeing_on_their_last_value_are_not_a_conflict(argv, dest, expected):
    args, _ = _parse(argv)
    assert getattr(args, dest) == expected


def test_the_last_global_option_wins_within_one_command_level():
    args, _ = _parse(
        ["inspect", "-t", "2", "--input", "a.bam", "-t", "1", "-i", "b.bam"]
    )
    assert (args.threads, args.input) == (1, "b.bam")


def test_config_defaults_do_not_hide_a_global_given_before_the_command():
    _config('input = "/cfg/in.bam"\nthreads = 6\n')

    args, _ = _parse(["--input", "x.bam", "call", "small", "-t", "3"])

    assert (args.input, args.threads) == ("x.bam", 3)


def test_command_help_lists_global_options_in_one_short_group(capsys):
    with pytest.raises(SystemExit):
        main(["call", "small", "--help"])

    out = capsys.readouterr().out
    usage, rest = out.split("\n\n", 1)
    assert "--input" not in usage and "--json" not in usage
    globals_help = rest.split("global options:", 1)[1]
    assert "-i/--input" in globals_help and "wgsextract --help" in globals_help
    options = out.split("\nexamples:", 1)[0]
    assert options.count("--input") == 1


@pytest.mark.parametrize("command", ["align", "realign"])
def test_cram_profile_help_shows_the_measured_archive_tradeoff(command, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["reads", command, "--help"])

    assert exc.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "archive: 3.1x write time, 9.4% smaller on HG002" in help_text


def test_a_command_option_clashing_with_a_global_option_is_rejected(monkeypatch):
    class Clashing:
        @staticmethod
        def register(subparsers, base_parser):
            subparsers.add_parser("clash").add_argument("--threads")

    monkeypatch.setattr(parser, "COMMAND_MODULES", [Clashing])

    with pytest.raises(RuntimeError, match="'wgsextract clash'.*--threads"):
        parser.build_parser()


def test_2195_server_allow_removals_setting_defaults_false_and_validates_bool(caplog):
    from wgsextract_cli.core.errors import WGSExtractError

    _config("")
    assert config.typed_settings().server.allow_removals is False

    caplog.clear()
    _config("[server]\nallow_removals = true\n")
    assert config.typed_settings().server.allow_removals is True
    assert not any("Unknown setting" in r.message for r in caplog.records)

    with pytest.raises(WGSExtractError, match="server.allow_removals"):
        _config('[server]\nallow_removals = "yes"\n')


@pytest.mark.parametrize("lazy", [False, True])
def test_2617_subcommand_all_and_allow_options_parse_with_global_allow_flags(lazy):
    built = parser.build_parser(lazy=True) if lazy else cached_eager_parser()
    args, explicit = parser.parse_args(
        *built,
        [
            "--config",
            "settings.toml",
            "library",
            "examples",
            "get",
            "--tag",
            "smallest",
            "--all",
            "--method",
            "auto",
            "--force",
        ],
    )
    assert args._command == "library examples get"
    assert args.all is True
    assert {"config_path", "tag", "all", "method", "force"} <= explicit

    help_args, help_explicit = parser.parse_args(*built, ["help", "--all"])
    assert help_args._command == "help"
    assert help_args.all_commands is True
    assert "all_commands" in help_explicit

    serve_args, _ = parser.parse_args(*built, ["serve", "--allow", "/tmp"])
    assert serve_args._command == "serve"
    assert serve_args.allow == ["/tmp"]

    serve_eq_args, _ = parser.parse_args(*built, ["serve", "--allow=/tmp"])
    assert serve_eq_args._command == "serve"
    assert serve_eq_args.allow == ["/tmp"]


def test_2617_subcommand_option_defers_ambiguity_against_eager_base_parser(
    monkeypatch,
):
    """Python 3.10–3.11 ArgumentParser._parse_optional errors eagerly on any
    ambiguous prefix match before a subparser can claim the token."""
    base_parse_optional = argparse.ArgumentParser._parse_optional

    def eager_py311_parse_optional(self, arg_string):
        result = base_parse_optional(self, arg_string)
        if isinstance(result, list) and len(result) > 1:
            matches = ", ".join(item[1] for item in result)
            self.error(f"ambiguous option: {arg_string} could match {matches}")
        return result

    monkeypatch.setattr(
        argparse.ArgumentParser, "_parse_optional", eager_py311_parse_optional
    )

    built = cached_eager_parser()
    args, explicit = parser.parse_args(
        *built,
        [
            "--config",
            "settings.toml",
            "library",
            "examples",
            "get",
            "--tag",
            "smallest",
            "--all",
            "--method",
            "auto",
            "--force",
        ],
    )
    assert args._command == "library examples get"
    assert args.all is True
    assert "all" in explicit


def _simulate_argparse_parse_optional_shape(
    monkeypatch: pytest.MonkeyPatch, shape: str
) -> list[tuple[str, object]]:
    """Simulate CPython's three ``argparse._parse_optional`` return shapes.

    - ``"3-tuple"``: CPython 3.10–3.11.8 and 3.12.0 (eager ambiguity error)
    - ``"4-tuple"``: CPython 3.11.9+ and early 3.12.x (eager ambiguity error)
    - ``"list-of-4-tuples"``: CPython 3.12.7+ and 3.13+ (deferred list)

    Returns every non-``None`` result produced by
    ``WgsArgumentParser._parse_optional`` after verifying it unpacks with that
    CPython release's exact shape.
    """
    base_parse_optional = argparse.ArgumentParser._parse_optional
    base_parse_known_args = argparse.ArgumentParser._parse_known_args

    probe_parser = argparse.ArgumentParser(add_help=False)
    probe_parser.add_argument("--probe")
    host_probe: object = base_parse_optional(probe_parser, "--probe")
    host_is_list = isinstance(host_probe, list)
    host_sample = host_probe[0] if isinstance(host_probe, list) else host_probe
    assert isinstance(host_sample, tuple)
    host_len = len(host_sample)

    def _to_four_tuple(
        item: tuple[object, ...],
    ) -> tuple[object, object, object, object]:
        if len(item) == 4:
            return (item[0], item[1], item[2], item[3])
        return (item[0], item[1], None, item[2])

    def _pack_for_host(
        items: list[tuple[object, object, object, object]],
    ) -> object:
        formatted = [
            (a, opt, sep, exp) if host_len == 4 else (a, opt, exp)
            for a, opt, sep, exp in items
        ]
        return formatted if host_is_list else formatted[0]

    def simulated_base_parse_optional(self, arg_string):
        raw: object = base_parse_optional(self, arg_string)
        if raw is None:
            return None
        raw_items = raw if isinstance(raw, list) else [raw]
        items = [_to_four_tuple(x) for x in raw_items]
        if shape == "list-of-4-tuples":
            return items
        if len(items) > 1:
            matches = ", ".join(str(item[1]) for item in items)
            self.error(f"ambiguous option: {arg_string} could match {matches}")
        action, option_string, sep, explicit_arg = items[0]
        if shape == "4-tuple":
            return (action, option_string, sep, explicit_arg)
        return (action, option_string, explicit_arg)

    observed: list[tuple[str, object]] = []

    class _HostShapeAdapter:
        """Delegate to the real parser while checking the simulated CPython
        ``_parse_optional`` return shape before handing it to the host stdlib
        ``_parse_known_args`` unpacker."""

        def __init__(self, target: argparse.ArgumentParser) -> None:
            object.__setattr__(self, "_target", target)

        def _parse_optional(self, arg_string: str) -> object:
            result = self._target._parse_optional(arg_string)
            if result is None:
                return None
            observed.append((arg_string, result))
            if shape == "3-tuple":
                assert isinstance(result, tuple), f"expected 3-tuple, got {result!r}"
                action, option_string, explicit_arg = result
                return _pack_for_host([(action, option_string, None, explicit_arg)])
            if shape == "4-tuple":
                assert isinstance(result, tuple), f"expected 4-tuple, got {result!r}"
                action, option_string, sep, explicit_arg = result
                return _pack_for_host([(action, option_string, sep, explicit_arg)])
            assert isinstance(result, list), (
                f"expected list of 4-tuples, got {result!r}"
            )
            unpacked = [
                (action, option_string, sep, explicit_arg)
                for action, option_string, sep, explicit_arg in result
            ]
            return _pack_for_host(unpacked)

        def __getattr__(self, name: str) -> object:
            return getattr(object.__getattribute__(self, "_target"), name)

        def __setattr__(self, name: str, value: object) -> None:
            setattr(object.__getattribute__(self, "_target"), name, value)

    def simulated_base_parse_known_args(self, *args, **kwargs):
        return base_parse_known_args(
            _HostShapeAdapter(self),  # type: ignore[arg-type]
            *args,
            **kwargs,
        )

    monkeypatch.setattr(
        argparse.ArgumentParser, "_parse_optional", simulated_base_parse_optional
    )
    monkeypatch.setattr(
        argparse.ArgumentParser, "_parse_known_args", simulated_base_parse_known_args
    )
    return observed


@pytest.mark.parametrize("shape", ["3-tuple", "4-tuple", "list-of-4-tuples"])
def test_2617_deferred_ambiguity_matches_runtime_argparse_shape(
    monkeypatch, capsys, shape
):
    observed = _simulate_argparse_parse_optional_shape(monkeypatch, shape)
    built = cached_eager_parser()

    # Genuine ambiguity at the root parser exits with status 2 instead of
    # failing to unpack the deferred option result.
    with pytest.raises(SystemExit) as exit_info:
        parser.parse_args(*built, ["--all", "help"])

    assert exit_info.value.code == 2
    assert (
        "wgsextract: error: ambiguous option: --all could match "
        "--allow-large-download, --allow-online-only"
    ) in capsys.readouterr().err

    # Valid child --all options still parse cleanly when deferred by parents.
    observed.clear()
    args, explicit = parser.parse_args(
        *built,
        [
            "--config",
            "settings.toml",
            "library",
            "examples",
            "get",
            "--tag",
            "smallest",
            "--all",
            "--method",
            "auto",
            "--force",
        ],
    )
    assert args._command == "library examples get"
    assert args.all is True
    assert "all" in explicit

    help_args, help_explicit = parser.parse_args(*built, ["help", "--all"])
    assert help_args._command == "help"
    assert help_args.all_commands is True
    assert "all_commands" in help_explicit

    deferred_all = [
        res
        for token, res in observed
        if token == "--all"
        and isinstance(
            res[0][0] if isinstance(res, list) else res[0],
            parser._AmbiguousOptionAction,
        )
    ]
    assert deferred_all
    for res in deferred_all:
        if shape == "3-tuple":
            assert isinstance(res, tuple) and len(res) == 3
        elif shape == "4-tuple":
            assert isinstance(res, tuple) and len(res) == 4
        else:
            assert isinstance(res, list) and len(res) == 1 and len(res[0]) == 4


@pytest.mark.parametrize(
    ("argv", "expected_prog", "expected_option"),
    [
        (["--all", "help"], "wgsextract", "--all"),
        (
            ["library", "--all", "examples", "list"],
            "wgsextract library",
            "--all",
        ),
        (["--allow=/tmp", "serve"], "wgsextract", "--allow=/tmp"),
        (["inspect", "--all"], "wgsextract inspect", "--all"),
        (
            ["library", "examples", "list", "--allow"],
            "wgsextract library examples list",
            "--allow",
        ),
    ],
)
def test_2617_genuinely_ambiguous_options_still_fail(
    argv, expected_prog, expected_option, capsys
):
    with pytest.raises(SystemExit) as exit_info:
        _parse(argv)

    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert (
        f"{expected_prog}: error: ambiguous option: {expected_option} could match "
        "--allow-large-download, --allow-online-only"
    ) in err
