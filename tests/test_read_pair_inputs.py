"""Identity checks at read consumers, including orchestration before quickcheck."""

import gzip
import json
import os
import platform
import subprocess
from pathlib import Path

import pytest

from wgsextract_cli import api
from wgsextract_cli.commands.qc import commands as qc
from wgsextract_cli.commands.reads import align, pet, realign
from wgsextract_cli.core.alignment import input as alignment_input
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.main import main


@pytest.fixture(
    params=[
        "same",
        "relative",
        "symlink",
        "hardlink",
        "linked_directory",
        pytest.param(
            "junction",
            marks=pytest.mark.skipif(os.name != "nt", reason="Windows junction"),
        ),
    ]
)
def aliased_reads(tmp_path, monkeypatch, request):
    directory = tmp_path / "inputs"
    directory.mkdir()
    r1 = directory / "reads.fq"
    r1.write_text("@read\nACGT\n+\nIIII\n")
    alias = tmp_path / "alias.fq"
    kind = request.param
    if kind == "same":
        alias = r1
    elif kind == "relative":
        monkeypatch.chdir(tmp_path)
        alias = Path("inputs/reads.fq")
    elif kind == "hardlink":
        alias.hardlink_to(r1)
    elif kind == "junction":
        from _winapi import CreateJunction

        link = tmp_path / "junction"
        CreateJunction(str(directory), str(link))
        alias = link / r1.name
    else:
        try:
            if kind == "symlink":
                alias.symlink_to(r1)
            else:
                link = tmp_path / "linked"
                link.symlink_to(directory, target_is_directory=True)
                alias = link / r1.name
        except OSError as error:
            if os.name == "nt" and getattr(error, "winerror", None) == 1314:
                pytest.skip("Windows symbolic-link privilege unavailable")
            raise
    assert alias.samefile(r1)
    return r1, alias


def guard_tools(monkeypatch):
    # Cache Python host metadata before observing operation tool launches.
    platform.platform()
    calls = []

    def forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("tool/dependency/quickcheck reached")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(alignment_input, "run_command", forbidden)
    monkeypatch.setattr(align, "verify_dependencies", forbidden)
    monkeypatch.setattr(qc, "verify_dependencies", forbidden)
    return calls


def operation(kind, r1, r2, tmp_path):
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\nACGT\n")
    source = tmp_path / "source.bam"
    source.write_bytes(gzip.compress(b"BAM\x01"))
    if kind == "fastp":
        return (
            api.qc.fastp,
            qc.run_fastp,
            api.FastpParams(r1=r1, r2=r2),
            ["qc", "fastp"],
        )
    if kind == "realign":
        return (
            api.reads.realign,
            realign.run_realign,
            api.ReadsRealignParams(input=source, r1=r1, r2=r2, ref=ref),
            ["reads", "realign", "--input", str(source), "--ref", str(ref)],
        )
    options = {"species": "dog"} if kind == "pet" else {}
    flags = ["--species", "dog"] if kind == "pet" else []
    if kind == "align-input":
        options["input"] = source
        flags = ["--input", str(source)]
    return (
        api.reads.align,
        align.run_align,
        api.ReadsAlignParams(r1=r1, r2=r2, ref=ref, **options),
        ["reads", "align", "--ref", str(ref), *flags],
    )


@pytest.mark.parametrize(
    ("kind", "route", "aliased_reads"),
    [
        ("align", "direct", "same"),
        ("align", "api", "same"),
        ("align", "cli", "same"),
        ("align", "cli-genome", "same"),
        ("align-input", "direct", "same"),
        ("align-input", "api", "same"),
        ("align-input", "cli", "same"),
        ("align-input", "cli-genome", "same"),
        ("pet", "direct", "same"),
        ("pet", "api", "same"),
        ("pet", "cli", "same"),
        ("pet", "cli-genome", "same"),
        ("fastp", "direct", "same"),
        ("fastp", "api", "same"),
        ("fastp", "cli", "same"),
        ("fastp", "cli-genome", "same"),
        ("realign", "direct", "same"),
        ("realign", "api", "same"),
        ("realign", "cli", "same"),
        ("realign", "cli-genome", "same"),
        ("align", "direct", "relative"),
        ("align", "direct", "symlink"),
        ("align", "direct", "hardlink"),
        ("align", "direct", "linked_directory"),
        ("align", "cli", "relative"),
        ("align-input", "cli", "relative"),
        ("pet", "cli", "relative"),
        ("fastp", "cli", "relative"),
        ("realign", "cli", "relative"),
        ("align", "cli-genome", "symlink"),
        ("align-input", "cli-genome", "symlink"),
        ("pet", "cli-genome", "symlink"),
        ("fastp", "cli-genome", "symlink"),
        ("realign", "cli-genome", "symlink"),
    ]
    + [
        pytest.param(
            "align",
            "direct",
            "junction",
            marks=pytest.mark.skipif(os.name != "nt", reason="Windows junction"),
        )
    ],
    indirect=["aliased_reads"],
)
def test_same_file_rejected_before_tools(
    aliased_reads, tmp_path, monkeypatch, capsys, kind, route
):
    r1, r2 = aliased_reads
    api_run, direct_run, params, flags = operation(kind, r1, r2, tmp_path)
    config = tmp_path / "config.toml"
    genome = tmp_path / "genomes" / "sample"
    genome.mkdir(parents=True)
    (genome / "genome-config.toml").write_text(
        f"fastq_r1 = {json.dumps(str(r1.resolve()))}\nfastq_r2 = {json.dumps(str(r2.absolute()))}\n"
    )
    config.write_text(f"mygenomes_library = {json.dumps(str(genome.parent))}\n")
    calls = guard_tools(monkeypatch)
    if route == "direct":
        with pytest.raises(UsageError, match="distinct"):
            direct_run(params)
    elif route == "api":
        result = api_run(params, check=False)
        assert result.error is not None
        assert "distinct" in result.error.message
        assert result.exit_code == 2
    else:
        argv = [
            "--config",
            str(config),
            "--json",
            *flags,
            "--r1",
            str(r1),
            "--r2",
            str(r2),
        ]
        if route == "cli-genome":
            argv += ["--genome", "sample"]
        with pytest.raises(SystemExit) as error:
            main(argv)
        result = json.loads(capsys.readouterr().out)
        assert error.value.code == 2
        assert "distinct" in result["error"]["message"]
    assert calls == []


@pytest.mark.parametrize("kind", ["align", "fastp"])
def test_genome_defaults_rejected_before_tools(tmp_path, monkeypatch, capsys, kind):
    r1 = tmp_path / "reads.fq"
    r1.write_text("@read\nACGT\n+\nIIII\n")
    _, _, _, flags = operation(kind, r1, r1, tmp_path)
    genome = tmp_path / "genomes" / "sample"
    genome.mkdir(parents=True)
    (genome / "genome-config.toml").write_text(
        f"fastq_r1 = {json.dumps(str(r1))}\nfastq_r2 = {json.dumps(str(r1))}\n"
    )
    config = tmp_path / "config.toml"
    config.write_text(f"mygenomes_library = {json.dumps(str(genome.parent))}\n")
    calls = guard_tools(monkeypatch)
    with pytest.raises(SystemExit) as error:
        main(["--config", str(config), "--json", *flags, "--genome", "sample"])
    result = json.loads(capsys.readouterr().out)
    assert error.value.code == 2
    assert "distinct" in result["error"]["message"]
    assert calls == []


def test_distinct_files_and_single_inputs_keep_original_paths(tmp_path, monkeypatch):
    from wgsextract_cli.core.read_pair_inputs import validate_read_pair_inputs

    first = tmp_path / "unlabelled.fq"
    second = tmp_path / "other" / "reads.fq"
    second.parent.mkdir()
    first.write_text("same content")
    second.write_text("same content")
    alias = tmp_path / "chosen_R1.fq"
    alias.hardlink_to(first)
    calls = []
    params = api.ReadsAlignParams(
        r1=alias, r2=second, species="dog", ref=tmp_path / "ref.fa"
    )

    def record_pet(params, *, explicit_read_pair=False, saved_read_pair=False):
        assert explicit_read_pair is False
        assert saved_read_pair is False
        calls.append(params)

    monkeypatch.setattr(pet, "run_pet", record_pet)
    align.run_align(params)
    assert calls == [params]
    assert calls[0].r1 == alias
    assert calls[0].r2 == second
    for r1, r2 in [(first, None), (None, None), (first, tmp_path / "missing.fq")]:
        validate_read_pair_inputs("reads align", r1, r2)
    # A different operation must not gain this read-consumer restriction.
    validate_read_pair_inputs("library show", first, first)


def test_unavailable_identity_keeps_existing_validation_owner(tmp_path, monkeypatch):
    from wgsextract_cli.core.read_pair_inputs import validate_read_pair_inputs

    def denied(*args, **kwargs):
        raise PermissionError("metadata unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", denied)
        validate_read_pair_inputs("qc fastp", tmp_path / "r1.fq", tmp_path / "r2.fq")


@pytest.mark.skipif(os.name == "nt", reason="POSIX FIFOs and stdin paths")
def test_stream_identity_never_opens_or_reads_streams(tmp_path, monkeypatch):
    import builtins
    import io

    from wgsextract_cli.core.read_pair_inputs import validate_read_pair_inputs

    r1, r2 = tmp_path / "r1.fq", tmp_path / "r2.fq"
    os.mkfifo(r1)
    os.mkfifo(r2)

    def no_open(*args, **kwargs):
        raise AssertionError("identity validation opened a stream")

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", no_open)
        patch.setattr(io, "open", no_open)
        patch.setattr(os, "open", no_open)
        validate_read_pair_inputs("reads align", r1, r2)
        validate_read_pair_inputs("qc fastp", Path("/dev/stdin"), r2)
        with pytest.raises(UsageError, match="distinct"):
            validate_read_pair_inputs("reads realign", r1, r1)


def test_fastp_arguments_and_output_names_keep_symlink_spelling(tmp_path, monkeypatch):
    first, second = tmp_path / "original.fq", tmp_path / "other.fq"
    first.write_text("@read\nACGT\n+\nIIII\n")
    second.write_bytes(first.read_bytes())
    alias = tmp_path / "chosen_R1.fq"
    try:
        alias.symlink_to(first)
    except OSError as error:
        if os.name == "nt" and getattr(error, "winerror", None) == 1314:
            pytest.skip("Windows symbolic-link privilege unavailable")
        raise
    commands = []

    def capture(command):
        commands.append(command)
        for flag in ("-o", "-O", "-h"):
            Path(command[command.index(flag) + 1]).write_bytes(b"result")
        Path(command[command.index("-j") + 1]).write_text(
            json.dumps(
                {
                    "summary": {
                        "before_filtering": {"total_reads": 2},
                        "after_filtering": {"total_reads": 2, "q30_rate": 1.0},
                    }
                }
            ),
            encoding="utf-8",
        )

    monkeypatch.setattr(qc, "verify_dependencies", lambda *_: None)
    monkeypatch.setattr(qc, "log_dependency_info", lambda *_: None)
    monkeypatch.setattr(qc, "run_command", capture)
    out = tmp_path / "trimmed"
    qc.run_fastp(api.FastpParams(r1=alias, r2=second, outdir=out, threads=1))
    assert len(commands) == 1
    command = commands[0]
    assert command[command.index("-i") + 1] == str(alias)
    assert command[command.index("-I") + 1] == str(second)
    for flag, name in (("-o", "chosen_fp_1.fastq.gz"), ("-O", "chosen_fp_2.fastq.gz")):
        staged = Path(command[command.index(flag) + 1])
        assert staged.name == name
        assert staged != out / name
        assert not staged.exists()
        assert (out / name).read_bytes() == b"result"
    assert command[command.index("--thread") + 1] == "1"


def test_observed_identity_survives_failed_canonical_lookup(tmp_path, monkeypatch):
    from wgsextract_cli.core.read_pair_inputs import validate_read_pair_inputs

    first, alias = tmp_path / "r1.fq", tmp_path / "r2.fq"
    first.touch()
    alias.hardlink_to(first)

    def unresolved(*args, **kwargs):
        raise OSError("canonical path unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", unresolved)
        with pytest.raises(UsageError, match="distinct"):
            validate_read_pair_inputs("reads align", first, alias)


@pytest.mark.parametrize("inode", [0, None], ids=["zero-inode", "missing-inode"])
@pytest.mark.parametrize("same_path", [False, True], ids=["distinct", "same"])
def test_unavailable_file_id_is_not_identity(tmp_path, monkeypatch, inode, same_path):
    from types import SimpleNamespace

    from wgsextract_cli.core.read_pair_inputs import validate_read_pair_inputs

    first, second = tmp_path / "first.fq", tmp_path / "second.fq"
    first.touch()
    second.touch()
    fields = {"st_dev": 7}
    if inode is not None:
        fields["st_ino"] = inode
    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", lambda *args, **kwargs: SimpleNamespace(**fields))
        if same_path:
            with pytest.raises(UsageError, match="distinct"):
                validate_read_pair_inputs("qc fastp", first, first)
        else:
            validate_read_pair_inputs("qc fastp", first, second)


def test_nul_path_keeps_existing_missing_file_error(tmp_path, monkeypatch):
    second = tmp_path / "second.fq"
    second.touch()
    checkout = tmp_path / "read-only-checkout"
    checkout.mkdir()
    monkeypatch.chdir(checkout)
    original_mkdir = Path.mkdir

    def refuse_checkout_output(path, *args, **kwargs):
        if path.absolute().is_relative_to(checkout):
            raise PermissionError("test checkout is read-only")
        return original_mkdir(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "mkdir", refuse_checkout_output)
        result = api.qc.fastp(
            api.FastpParams(r1=tmp_path / "bad\0.fq", r2=second), check=False
        )
    assert result.error is not None
    assert "not found" in result.error.message.lower()
    assert "unexpected" not in result.error.message.lower()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process substitutions")
def test_two_process_substitutions_keep_both_inputs(tmp_path):
    import shutil
    import sys

    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is unavailable")
    script = tmp_path / "check_streams.py"
    script.write_text(
        "from pathlib import Path\nimport sys\n"
        "from wgsextract_cli.core.read_pair_inputs import validate_read_pair_inputs\n"
        "a, b = map(Path, sys.argv[1:])\n"
        "validate_read_pair_inputs('reads align', a, b)\n"
        "print(a.read_text() + '|' + b.read_text())\n"
    )
    result = subprocess.run(
        [
            bash,
            "-c",
            '"$1" "$2" <(printf left) <(printf right)',
            "_",
            sys.executable,
            str(script),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "left|right"


@pytest.mark.parametrize("inode", [0, None], ids=["zero-inode", "missing-inode"])
def test_resolved_alias_without_file_id_is_rejected(tmp_path, monkeypatch, inode):
    from types import SimpleNamespace

    from wgsextract_cli.core.read_pair_inputs import validate_read_pair_inputs

    first = tmp_path / "first.fq"
    first.touch()
    (tmp_path / "sub").mkdir()
    alias = tmp_path / "sub" / ".." / "first.fq"
    assert str(first) != str(alias)
    assert first.resolve() == alias.resolve()
    fields = {"st_dev": 7}
    if inode is not None:
        fields["st_ino"] = inode
    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", lambda *args, **kwargs: SimpleNamespace(**fields))
        with pytest.raises(UsageError, match="distinct"):
            validate_read_pair_inputs("qc fastp", first, alias)
