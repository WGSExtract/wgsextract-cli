"""The wgsextract.result/1 manifest, the --json switch and exit codes (#345)."""

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import textwrap
import threading
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from tests import fast_htslib_queries
from tests.fakes._subprocess_shim import _CompletedProcess
from tests.htslib_helpers import needs_htslib, sam_to_bam, write_fasta
from tests.lineage_test_helpers import run_cli_in_process
from tests.prepared_data import cacheable_tool
from tests.test_trio_vcfs import _trio
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import cached_eager_parser, fast_bgzip_index_text
from wgsextract_cli.api import AnnotateVepParams
from wgsextract_cli.cli.dispatch import dispatch_command
from wgsextract_cli.core import _managed_popen, process_registry, results, utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    UsageError,
    WGSExtractError,
)

try:
    import pysam as _pysam
except ImportError:
    _pysam = None

pytestmark = [
    pytest.mark.usefixtures("reuse_tool_versions"),
]
SCHEMA = results.load_schema()
VALIDATOR = Draft202012Validator(SCHEMA)


def _install_safe_terminate(monkeypatch: pytest.MonkeyPatch) -> None:
    real_terminate = process_registry.terminate_trees

    def safe_terminate(processes: Sequence[Any]) -> None:
        real = []
        for proc in processes:
            pid = getattr(proc, "pid", None)
            if isinstance(proc, _CompletedProcess) or not (
                isinstance(pid, int) and pid > 0
            ):
                if hasattr(proc, "terminate"):
                    proc.terminate()
            else:
                real.append(proc)
        if real:
            real_terminate(real)

    for module in (process_registry, utils, _managed_popen):
        monkeypatch.setattr(module, "terminate_trees", safe_terminate)
    for mod_name in (
        "wgsextract_cli.core.containers",
        "wgsextract_cli.core._tabix_sweep",
        "wgsextract_cli.commands.vcf.export",
    ):
        loaded = sys.modules.get(mod_name)
        if loaded is not None and hasattr(loaded, "terminate_trees"):
            monkeypatch.setattr(loaded, "terminate_trees", safe_terminate)


def _install_guarded_fast_htslib_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    # Pre-resolve tool paths before hooking ProcessRegistry.spawn so spawn
    # never calls get_tool_path() (or triggers pixi info) under locks.
    pre_resolved: dict[str, str] = {}
    allowed_paths: set[Path] = set()
    for tool_name in ("bcftools", "samtools", "tabix"):
        configured = get_tool_path(tool_name)
        if configured and cacheable_tool(configured):
            pre_resolved[tool_name] = configured
            if tool_name in ("bcftools", "tabix"):
                with suppress(OSError):
                    allowed_paths.add(Path(configured).resolve())
    if not allowed_paths:
        return
    monkeypatch.setattr(fast_htslib_queries, "get_tool_path", pre_resolved.get)
    prev_spawn = process_registry.ProcessRegistry.spawn
    fast_htslib_queries.install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn

    def guarded_spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = [os.fspath(part) for part in cmd]
        if len(cmd_list) >= 2 and cmd_list[1:] != ["--version"]:
            exe = cmd_list[0]
            env = kwargs.get("env")
            if env is not None and not Path(exe).is_absolute():
                return prev_spawn(self, name, cmd, factory=factory, **kwargs)
            candidate = (
                shutil.which(exe) if os.sep not in exe and "/" not in exe else exe
            )
            if candidate:
                with suppress(OSError):
                    if Path(candidate).resolve() in allowed_paths:
                        return fast_spawn(self, name, cmd, factory=factory, **kwargs)
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", guarded_spawn)


@pytest.fixture(autouse=True)
def _fast_manifest_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_safe_terminate(monkeypatch)
    _install_guarded_fast_htslib_queries(monkeypatch)


@pytest.fixture(scope="module")
def _stub_inputs(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    root = tmp_path_factory.mktemp("manifest-stubs")
    ref = root / "fake_ref.fa"
    ref.write_text(">chr1\nACGT\n", encoding="utf-8")
    return SimpleNamespace(root=root, ref=ref)


@pytest.fixture(scope="module")
def _manifest_sample(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    if not shutil.which("samtools"):
        pytest.skip("samtools not found in PATH")
    root = tmp_path_factory.mktemp("manifest-sample")
    rng = random.Random(345)
    contigs = {
        name: "".join(rng.choice("ACGT") for _ in range(1000))
        for name in ("chr1", "chrM", "chrY")
    }
    ref = write_fasta(root / "fake_ref.fa", contigs)
    lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        *(f"@SQ\tSN:{c}\tLN:{len(seq)}" for c, seq in contigs.items()),
        "@RG\tID:rg\tSM:fake\tPL:ILLUMINA",
    ]
    for contig, seq in contigs.items():
        mutated = list(seq)
        mutated[249] = "A" if mutated[249] != "A" else "C"
        for i, start in enumerate(range(150, 350, 10)):
            bases = "".join(mutated[start - 1 : start + 99])
            lines.append(
                f"{contig}_{i}\t0\t{contig}\t{start}\t60\t100M\t*\t0\t0\t"
                f"{bases}\t{'I' * 100}\tRG:Z:rg"
            )
    bam = Path(sam_to_bam(lines, root / "fake.bam"))
    vcf_text = (
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=1000>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tfake\n"
        "chr1\t100\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n"
        "chr1\t200\t.\tC\tT\t50\tPASS\t.\tGT\t1/1\n"
        "chr1\t300\t.\tGA\tG\t50\tPASS\t.\tGT\t0/1\n"
    )
    vcf = Path(fast_bgzip_index_text(root / "fake.vcf.gz", vcf_text))
    return SimpleNamespace(root=root, bam=bam, ref=ref, vcf=vcf)


@pytest.fixture(scope="module")
def _small_bams(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    root = tmp_path_factory.mktemp("manifest-small-bams")
    a = _write_small_bam(root, "a", reads_per_contig=3)
    b = _write_small_bam(root, "b", reads_per_contig=2)
    return SimpleNamespace(a=a, b=b, ref=root / "ref.fa")


def assert_valid(document: dict) -> None:
    errors = sorted(VALIDATOR.iter_errors(document), key=lambda e: list(e.path))
    assert not errors, "\n".join(f"{list(e.path)}: {e.message}" for e in errors)


def dispatch(func, tmp_path: Path, *, as_json: bool = False, **extra) -> int:
    args = argparse.Namespace(
        func=func,
        command="test",
        _command="test cmd",
        outdir=str(tmp_path),
        json=as_json,
        **extra,
    )
    try:
        dispatch_command(args, set())
    except SystemExit as e:
        return int(e.code or 0)
    return 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX self-signalling")
@pytest.mark.parametrize("stop_signal, code", [("SIGINT", 130), ("SIGTERM", 143)])
def test_issue_717_cleanup_failure_cannot_replace_signal_cancellation(
    tmp_path, stop_signal, code
):
    output = tmp_path / "interrupted.txt"
    script = textwrap.dedent(
        f"""
        import argparse, os, signal
        from pathlib import Path
        from wgsextract_cli.cli.bootstrap import configure_logging, install_signal_handlers
        from wgsextract_cli.cli.dispatch import dispatch_command
        from wgsextract_cli.core.results import current_result
        from wgsextract_cli.core.utils import WGSExtractError

        def command(args):
            output = Path({str(output)!r})
            output.write_text("partial")
            current_result().add_output(output, "output")
            try:
                os.kill(os.getpid(), signal.{stop_signal})
            finally:
                raise WGSExtractError("Step cleanup failed.")

        configure_logging(debug=True)
        install_signal_handlers()
        dispatch_command(argparse.Namespace(
            func=command, command="test", json=True, debug=True,
            outdir={str(tmp_path)!r}), set())
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, encoding="utf-8", timeout=60
    )  # fmt: skip
    document = json.loads(proc.stdout)
    assert_valid(document)
    assert document["status"] == "cancelled"
    assert document["exit_code"] == proc.returncode == code
    assert json.loads(results.manifest_path_for(output).read_text(encoding="utf-8")) == document  # fmt: skip
    # The replaced cleanup error stays visible under --debug (review on #718).
    assert "Step cleanup failed." in proc.stderr


def test_schema_is_a_valid_draft_2020_12_schema():
    Draft202012Validator.check_schema(SCHEMA)
    assert SCHEMA["properties"]["schema"]["const"] == results.SCHEMA_ID


def test_fingerprint_is_cheap_copy_stable_and_content_sensitive(tmp_path):
    small = tmp_path / "small.txt"
    small.write_bytes(b"ACGT" * 10)
    large = tmp_path / "large.bin"
    large.write_bytes(os.urandom(5 << 20))
    copy = tmp_path / "copy.bin"
    shutil.copy(large, copy)
    os.utime(copy, (1, 1))

    assert results.fingerprint(large) == results.fingerprint(copy)
    assert results.fingerprint(small) != results.fingerprint(large)
    with copy.open("r+b") as handle:  # a change in a sampled block is seen
        # Flip the first byte: writing a fixed one left a random byte that
        # already had that value unchanged (#437).
        first = handle.read(1)[0]
        handle.seek(0)
        handle.write(bytes([first ^ 0xFF]))
    assert results.fingerprint(large) != results.fingerprint(copy)
    assert results.fingerprint(tmp_path / "missing") is None
    assert VALIDATOR.evolve(schema=SCHEMA["$defs"]["fingerprint"]).is_valid(
        results.fingerprint(small)
    )


@pytest.mark.parametrize(
    ("output", "manifest"),
    [
        ("out/sample_snps.vcf.gz", "out/manifests/sample_snps.vcf.manifest.json"),
        ("out/sample_mtDNA.bam", "out/manifests/sample_mtDNA.bam.manifest.json"),
        ("out/sample.tsv", "out/manifests/sample.tsv.manifest.json"),
        ("out/sample", "out/manifests/sample.manifest.json"),
    ],
)
def test_manifest_is_named_after_the_output(output, manifest):
    assert results.manifest_path_for(output) == Path(manifest)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_fifo_input_is_recorded_without_being_opened(tmp_path):
    fifo = tmp_path / "reads.fifo"
    os.mkfifo(fifo)
    started = threading.Event()
    written = threading.Event()

    def write_once():
        started.set()
        with open(fifo, "w", encoding="utf-8") as stream:  # blocks for a reader
            stream.write("payload")
        written.set()

    writer = threading.Thread(target=write_once, daemon=True)
    writer.start()
    assert started.wait(timeout=5)
    received = []

    def command(args):
        # The writer can only finish if something already read the pipe.
        assert not written.wait(0.02), "the FIFO was drained before the command"
        with open(fifo, encoding="utf-8") as stream:
            received.append(stream.read())

    assert dispatch(command, tmp_path, input=str(fifo)) == 0
    writer.join(timeout=10)
    assert received == ["payload"]
    record = results.FileRecord.describe(fifo, "input")
    assert record.exists and record.size_bytes is None
    assert record.fingerprint is None and results.fingerprint(fifo) is None


@pytest.mark.parametrize(
    ("first", "second"),
    [("_MT.fasta", "_MT.vcf.gz"), ("_Y.bam", "_Y.vcf.gz")],
)
def test_outputs_differing_only_in_type_get_separate_manifests(tmp_path, first, second):
    def run(suffix):
        def command(args):
            out = tmp_path / f"s{suffix}"
            out.write_bytes(b"x")
            results.current_result().add_output(out, suffix)

        assert dispatch(command, tmp_path) == 0

    run(first)
    run(second)
    manifests = sorted(tmp_path.glob("manifests/*.manifest.json"))
    assert len(manifests) == 2
    roles = {json.loads(m.read_text(encoding="utf-8"))["outputs"][0]["role"] for m in manifests}  # fmt: skip
    assert roles == {first, second}


def test_manifest_is_written_atomically_next_to_outputs(tmp_path):
    out_vcf = tmp_path / "s_snps.vcf.gz"

    def command(args):
        out_vcf.write_bytes(b"data")
        (tmp_path / "s_snps.vcf.gz.tbi").write_bytes(b"index")
        results.current_result().add_output(out_vcf, "snps", metrics={"variants": 3})
        results.current_result().add_metrics(variants=3)
        results.warn("low_coverage", "Low coverage.", depth=2.5, threshold=10)
        print("human text")

    assert dispatch(command, tmp_path, token="hunter2") == 0
    manifest = tmp_path / "manifests" / "s_snps.vcf.manifest.json"
    document = json.loads(manifest.read_text(encoding="utf-8"))
    assert_valid(document)
    assert [p.name for p in tmp_path.iterdir() if ".tmp" in p.name] == []
    assert document["status"] == "ok" and document["manifest"] == str(manifest)
    (output,) = document["outputs"]
    assert output["role"] == "snps" and output["kind"] == "vcf"
    assert output["index"] == str(out_vcf) + ".tbi"
    assert output["metrics"] == {"variants": 3} and output["size_bytes"] == 4
    assert document["warnings"][0]["code"] == "low_coverage"
    assert document["provenance"]["params"]["token"] == "<redacted>"


@pytest.mark.parametrize(
    ("error", "code", "kind"),
    [
        (UsageError("--input required."), 2, "usage"),
        (MissingDependencyError("samtools missing"), 3, "missing_dependency"),
        (WGSExtractError("bad"), 1, "failure"),
        (RuntimeError("boom"), 1, "failure"),
    ],
)
def test_exit_codes(tmp_path, capsys, error, code, kind):
    def command(args):
        raise error

    assert dispatch(command, tmp_path, as_json=True) == code
    document = json.loads(capsys.readouterr().out)
    assert_valid(document)
    assert document["exit_code"] == code and document["error"]["kind"] == kind
    assert document["status"] == "failed"


def test_missing_tool_exits_3(tmp_path, capsys):
    from wgsextract_cli.core.dependency_checks import verify_dependencies

    def command(args):
        verify_dependencies(["wgse-no-such-tool"])

    assert dispatch(command, tmp_path, as_json=True) == 3
    assert json.loads(capsys.readouterr().out)["error"]["kind"] == (
        "missing_dependency"
    )


def test_json_restores_stdout_after_flush_failure(tmp_path, monkeypatch):
    def broken_pipe():
        raise BrokenPipeError

    path = tmp_path / "stdout"
    with (
        path.open("w") as out,
        (tmp_path / "stderr").open("w") as err,
        monkeypatch.context() as patch,
    ):
        patch.setattr(sys, "stdout", out)
        patch.setattr(sys, "stderr", err)
        with pytest.raises(BrokenPipeError), results.stdout_reserved() as real:
            patch.setattr(real, "flush", broken_pipe)
        print("later command")
    assert path.read_text() == "later command\n"


def test_json_stdout_is_one_document_despite_child_output(tmp_path):
    # Run in a real process so fd-level output from children is exercised.
    script = textwrap.dedent(
        f"""
        import argparse, subprocess, sys
        from wgsextract_cli.cli.dispatch import dispatch_command
        from wgsextract_cli.core.results import current_result, human_output

        def command(args):
            print("python print")
            human_output("human text")
            subprocess.run([sys.executable, "-c", "print('child stdout')"])
            current_result().add_metrics(answer=42)

        dispatch_command(argparse.Namespace(
            func=command, command="test", _command="test", json=True,
            outdir={str(tmp_path)!r}), set())
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, encoding="utf-8", timeout=60
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    document = json.loads(proc.stdout)
    assert_valid(document)
    assert document["metrics"] == {"answer": 42}
    assert "python print" in proc.stderr and "child stdout" in proc.stderr
    assert "human text" not in proc.stdout + proc.stderr


def test_result_file_keeps_human_output_and_writes_the_document(tmp_path, capsys):
    # The desktop app (#529) reads the document from --result-file so that
    # human-readable reports, such as info's table, still reach the user.
    from wgsextract_cli.core.results import current_result, human_output

    def command(args):
        human_output("human text")
        current_result().add_metrics(answer=42)

    result_file = tmp_path / "result.json"
    assert dispatch(command, tmp_path, _result_file=str(result_file)) == 0
    assert "human text" in capsys.readouterr().out
    document = json.loads(result_file.read_text(encoding="utf-8"))
    assert_valid(document)
    assert document["metrics"] == {"answer": 42}


def test_cli_result_file_records_a_missing_tool(tmp_path):
    result_file = tmp_path / "result.json"
    rc, stdout, stderr = run_cli_in_process(
        ["tools", "check", "--tool", "wgse-no-such-tool"]
        + ["--result-file", str(result_file)]
    )
    assert rc == 3, stderr
    assert not stdout.lstrip().startswith("{")
    document = json.loads(result_file.read_text(encoding="utf-8"))
    assert_valid(document)
    assert document["error"]["kind"] == "missing_dependency"


def test_every_subcommand_gets_its_full_command_name():
    parser, _ = cached_eager_parser()
    args = parser.parse_args(["call", "small", "--json"])
    assert args._command == "call small" and args.json is True
    assert (
        parser.parse_args(["microarray", "identify", "--list"])._command
        == "microarray identify"
    )
    assert parser.parse_args(["inspect"])._command == "inspect"


def test_cli_usage_error_exits_2_with_a_manifest_on_stdout():
    rc, stdout, stderr = run_cli_in_process(["inspect", "--json"])
    assert rc == 2, stderr
    document = json.loads(stdout)
    assert_valid(document)
    assert document["command"] == "inspect" and document["error"]["kind"] == "usage"


def test_cli_extract_writes_a_valid_manifest(tmp_path, _manifest_sample):
    rc, stdout, stderr = run_cli_in_process(
        [
            "reads",
            "extract",
            "--region",
            "mt",
            "--input",
            str(_manifest_sample.bam),
            "--ref",
            str(_manifest_sample.ref),
            "--outdir",
            str(tmp_path),
            "--json",
        ]
    )
    assert rc == 0, stderr
    document = json.loads(stdout)
    assert_valid(document)
    assert document["command"] == "reads extract"
    assert [o["role"] for o in document["outputs"]] == ["mt_bam"]
    assert document["inputs"][0]["fingerprint"].startswith("wgse-fp1:")
    assert document["provenance"]["reference"]["path"].endswith("fake_ref.fa")
    assert "samtools" in document["provenance"]["tools"]
    path = tmp_path / "manifests/fake_mtDNA.bam.manifest.json"
    assert json.loads(path.read_text(encoding="utf-8")) == document


@pytest.mark.parametrize(
    "pair", [("consensus mt", "call mt"), ("reads extract --region y", "call y")]
)
def test_cli_region_output_pairs_keep_both_manifests(tmp_path, pair, _manifest_sample):
    if not shutil.which("bcftools"):
        pytest.skip("bcftools not found in PATH")
    common = ["--input", str(_manifest_sample.bam)]
    common += ["--ref", str(_manifest_sample.ref), "--outdir", str(tmp_path)]
    for command in pair:
        rc, _, stderr = run_cli_in_process([*command.split(), *common])
        assert rc == 0, stderr
    commands = set()
    for manifest in tmp_path.glob("manifests/*.manifest.json"):
        document = json.loads(manifest.read_text(encoding="utf-8"))
        assert_valid(document)
        commands.add(document["command"])
    assert commands == {" ".join(command.split()[:2]) for command in pair}


def test_urls_and_secret_options_are_redacted_from_argv_and_params(tmp_path, capsys):
    url = "https://user:pass@example.org/ref.fa.gz?token=s3cret#frag"
    argv = ["ref", "get", "--url", url, f"--mirror={url}", "--api-key", "k3y"]

    def command(args):
        results.warn("slow_mirror", f"Slow mirror {url}")
        raise WGSExtractError(f"Download failed: {url}")

    code = dispatch(
        command,
        tmp_path,
        as_json=True,
        _argv=argv,
        url=url,
        mirrors=[url],
        api_key="k3y",
    )
    assert code == 1
    stdout = capsys.readouterr().out
    for secret in ("user", "pass", "s3cret", "frag", "k3y"):
        assert secret not in stdout
    provenance = json.loads(stdout)["provenance"]
    clean = "https://example.org/ref.fa.gz"
    assert provenance["argv"] == [
        "ref",
        "get",
        "--url",
        clean,
        f"--mirror={clean}",
        "--api-key",
        "<redacted>",
    ]
    assert provenance["params"]["url"] == clean
    assert provenance["params"]["mirrors"] == [clean]
    document = json.loads(stdout)
    assert document["error"]["message"] == f"Download failed: {clean}"
    assert document["warnings"][0]["message"] == f"Slow mirror {clean}"


def test_params_report_the_genome_selection_actually_used(
    tmp_path, capsys, monkeypatch
):
    from wgsextract_cli.cli import dispatch as dispatch_module

    bam = tmp_path / "genomes" / "s.bam"

    def select(args, _explicit):
        if args.genome == "bad":
            raise UsageError("no such genome")
        args.input, args.outdir = str(bam), str(bam.parent)

    monkeypatch.setattr(dispatch_module, "apply_genome_selection", select)
    assert dispatch(lambda args: None, tmp_path, as_json=True, genome="s") == 0
    params = json.loads(capsys.readouterr().out)["provenance"]["params"]
    assert params["input"] == str(bam) and params["outdir"] == str(bam.parent)

    # A selection that fails still reports the options as given.
    assert dispatch(lambda args: None, tmp_path, as_json=True, genome="bad") == 2
    params = json.loads(capsys.readouterr().out)["provenance"]["params"]
    assert "input" not in params and params["outdir"] == str(tmp_path)


def test_manifest_never_replaces_the_run_log(tmp_path):
    log = tmp_path / "manifests" / "s_mtDNA.bam.manifest.json"

    def command(args):
        (tmp_path / "s_mtDNA.bam").write_bytes(b"bam")
        results.current_result().add_output(tmp_path / "s_mtDNA.bam", "mtdna")

    args = argparse.Namespace(
        func=command,
        command="test",
        _command="test",
        outdir=str(tmp_path),
        json=False,
        log_file=str(log),
    )
    from wgsextract_cli.core.run_log import run_logging

    with run_logging(args, ["test"]):
        dispatch_command(args, set())
    assert not log.read_text(encoding="utf-8").lstrip().startswith("{")
    assert "is this run's log file" in log.read_text(encoding="utf-8")


def test_failed_manifest_write_leaves_manifest_unset(tmp_path, capsys, monkeypatch):
    import wgsextract_cli.core.atomic_output as atomic

    def broken(*_args, **_kwargs):
        raise PermissionError("read-only")

    monkeypatch.setattr(atomic, "atomic_output", broken)

    def command(args):
        (tmp_path / "s.vcf.gz").write_bytes(b"vcf")
        results.current_result().add_output(tmp_path / "s.vcf.gz", "snps")

    assert dispatch(command, tmp_path, as_json=True) == 0
    document = json.loads(capsys.readouterr().out)
    assert_valid(document)
    assert document["manifest"] is None
    assert not (tmp_path / "manifests" / "s.vcf.manifest.json").exists()


def test_rewrapped_dependency_error_still_exits_3(tmp_path, capsys):
    from wgsextract_cli.core.utils import ToolLaunchError

    def command(args):
        try:
            raise ToolLaunchError("Could not start haplogrep: Permission denied.")
        except OSError as e:
            raise WGSExtractError(f"Haplogrep failed: {e}") from e

    assert dispatch(command, tmp_path, as_json=True) == 3
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["kind"] == "missing_dependency"
    assert error["message"].startswith("Haplogrep failed:")


@pytest.mark.skipif(not shutil.which("bcftools"), reason="needs bcftools")
@pytest.mark.skipif(os.name == "nt", reason="needs POSIX execute permissions")
def test_cli_non_executable_haplogrep_exits_3(tmp_path):
    haplogrep = tmp_path / "haplogrep"
    haplogrep.write_text("#!/bin/sh\n", encoding="utf-8")
    haplogrep.chmod(0o644)
    vcf = tmp_path / "s.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chrM,length=16569>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chrM\t73\t.\tA\tG\t50\tPASS\t.\n", encoding="utf-8"
    )  # fmt: skip
    rc, stdout, stderr = run_cli_in_process(
        ["lineage", "mt", "--input", str(vcf)]
        + ["--haplogrep-path", str(haplogrep), "--outdir", str(tmp_path), "--json"]
    )
    assert rc == 3, stderr
    assert json.loads(stdout)["error"]["kind"] == "missing_dependency"


def test_aadr_outputs_are_matched_literally(tmp_path):
    from wgsextract_cli.commands.microarray.combined import record_aadr

    for name in ("sample[1]_AADR_1240k.geno", "sample1_AADR_1240k.geno"):
        (tmp_path / name).write_text("9\n", encoding="utf-8")
    result = results.CommandResult(command="microarray")
    with results.collecting(result):
        record_aadr(str(tmp_path), "sample[1]", "1240k")
    assert [Path(r.path).name for r in result.outputs] == ["sample[1]_AADR_1240k.geno"]


def assert_outputs_match_disk(document: dict) -> None:
    assert document["outputs"], "the run registered no outputs"
    for output in document["outputs"]:
        path = Path(output["path"])
        assert path.is_file(), path
        assert output["size_bytes"] == path.stat().st_size, path
        assert output["fingerprint"] == results.fingerprint(path), path
    assert json.loads(Path(document["manifest"]).read_text(encoding="utf-8")) == document  # fmt: skip


def _write_paired_reads(directory: Path, pairs: int) -> tuple[Path, Path, Path]:
    import gzip
    import random

    rng = random.Random(7)
    seq = "".join(rng.choice("ACGT") for _ in range(20000))
    ref = directory / "ref.fa"
    lines = [seq[i : i + 60] for i in range(0, len(seq), 60)]
    ref.write_text(">chr1\n" + "\n".join(lines) + "\n", encoding="utf-8")
    complement = str.maketrans("ACGT", "TGCA")
    r1, r2 = directory / "reads_R1.fastq.gz", directory / "reads_R2.fastq.gz"
    with gzip.open(r1, "wt", encoding="utf-8") as one, gzip.open(r2, "wt", encoding="utf-8") as two:  # fmt: skip
        for i in range(pairs):
            pos = rng.randrange(0, len(seq) - 400)
            mate = seq[pos + 200 : pos + 300].translate(complement)[::-1]
            one.write(f"@r{i}/1\n{seq[pos : pos + 100]}\n+\n{'I' * 100}\n")
            two.write(f"@r{i}/2\n{mate}\n+\n{'I' * 100}\n")
    return ref, r1, r2


def test_cli_align_manifest_lists_the_alignment_and_its_read_counts(tmp_path):
    if not all(shutil.which(tool) for tool in ("bwa", "samtools")):
        pytest.skip("bwa/samtools not found in PATH")
    ref, r1, r2 = _write_paired_reads(tmp_path, pairs=150)
    rc, stdout, stderr = run_cli_in_process(
        ["reads", "align", "--r1", str(r1), "--r2", str(r2), "--ref", str(ref)]
        + ["--outdir", str(tmp_path / "out"), "--json"]
    )
    assert rc == 0, stderr
    document = json.loads(stdout)
    assert_valid(document)
    assert_outputs_match_disk(document)
    (alignment,) = [o for o in document["outputs"] if o["role"] == "alignment"]
    counted = subprocess.run(
        ["samtools", "view", "-c", alignment["path"]],
        capture_output=True,
        encoding="utf-8",
        check=True,
    ).stdout
    assert alignment["metrics"]["records"] == int(counted) == 300
    assert document["metrics"]["aligner"] == "bwa"
    assert document["provenance"]["reference"]["path"] == str(ref)
    assert not document["warnings"]


@needs_htslib
def test_cli_trio_manifest_lists_every_mode_output(tmp_path):
    child, mother, father = _trio(
        tmp_path,
        child=["100 denovo A G 0/1:99", "300 recessive A G 1/1:99"],
        mother=["100 . A . 0/0:99", "300 . A G 0/1:99"],
        father=["100 . A . 0/0:99", "300 . A G 0/1:99"],
    )
    outdir = tmp_path / "out"
    rc, stdout, stderr = run_cli_in_process(
        ["vcf", "trio", "--proband", child, "--mother", mother, "--father", father]
        + ["--mode", "all", "--outdir", str(outdir), "--json"]
    )
    assert rc == 0, stderr
    document = json.loads(stdout)
    assert_valid(document)
    assert_outputs_match_disk(document)
    assert document["manifest"] == str(outdir / "manifests" / "trio.manifest.json")
    on_disk = {p.name for p in outdir.glob("trio_*.vcf.gz")}
    assert {Path(o["path"]).name for o in document["outputs"]} == on_disk
    family = {i["role"]: i for i in document["inputs"]}
    for role, path in (("proband", child), ("mother", mother), ("father", father)):
        assert family[role]["fingerprint"] == results.fingerprint(path)
    by_role = {o["role"]: o["metrics"]["variants"] for o in document["outputs"]}
    assert by_role["trio_denovo"] == document["metrics"]["denovo_variants"] == 1
    assert by_role["trio_recessive"] == document["metrics"]["recessive_variants"] == 1


def test_cli_failed_run_reports_failure_with_exit_1(tmp_path):
    if not shutil.which("tabix"):
        pytest.skip("tabix not found in PATH")
    import gzip

    broken = tmp_path / "broken.vcf.gz"
    broken.write_bytes(gzip.compress(b"not a vcf\n"))  # gzip, not BGZF
    rc, stdout, _ = run_cli_in_process(
        ["vcf", "filter", "--vcf-input", str(broken), "--expr", "QUAL>30"]
        + ["--outdir", str(tmp_path / "out"), "--json"]
    )
    document = json.loads(stdout)
    assert_valid(document)
    assert rc == document["exit_code"] == 1
    assert document["status"] == "failed" and document["error"]["kind"] == "failure"


@pytest.mark.skipif(
    sys.platform == "win32", reason="these commands are refused on Windows (exit 1)"
)
@pytest.mark.parametrize(
    "argv",
    [
        ["call", "sv", "--pacbio", "--ont"],
        ["call", "small", "--caller", "deepvariant", "--batch-size", "0"],
        [
            "call",
            "small",
            "--caller",
            "deepvariant",
            "--gpu",
            "--checkpoint",
            "model.ckpt",
        ],
        ["call", "small", "--caller", "deepvariant", "--ont", "--pacbio"],
        ["reads", "realign", "--aligner", "bwa", "--preset", "map-ont"],
    ],
)
def test_cli_conflicting_options_exit_2_before_any_work(
    tmp_path, argv, _manifest_sample
):
    outdir = tmp_path / "out"
    rc, stdout, _ = run_cli_in_process(
        [*argv, "--input", str(_manifest_sample.bam)]
        + ["--ref", str(_manifest_sample.ref), "--outdir", str(outdir), "--json"]
    )
    document = json.loads(stdout)
    assert_valid(document)
    assert rc == document["exit_code"] == 2 and document["error"]["kind"] == "usage"
    assert not list(outdir.glob("*.vcf.gz"))


@pytest.mark.skipif(
    sys.platform == "win32", reason="these commands are refused on Windows (exit 1)"
)
@pytest.mark.parametrize(
    "argv",
    [
        ["reads", "align", "--platform", "ont", "--gpu"],
        ["reads", "align", "--aligner", "bwa", "--preset", "map-ont"],
        ["reads", "align", "--aligner", "bwa", "--long-read"],
        ["reads", "align", "--aligner", "bwa-mem2", "--gpu"],
        ["reads", "align", "--aligner", "pbmm2", "--platform", "ont"],
        ["reads", "align", "--aligner", "pbmm2", "--platform", "clr", "--gpu"],
    ],
)
def test_cli_conflicting_align_options_exit_2(tmp_path, argv, _stub_inputs):
    reads = tmp_path / "reads.fastq"
    reads.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    outdir = tmp_path / "out"
    rc, stdout, _ = run_cli_in_process(
        [*argv, "--r1", str(reads), "--ref", str(_stub_inputs.ref)]
        + ["--outdir", str(outdir), "--json"]
    )
    document = json.loads(stdout)
    assert_valid(document)
    assert rc == document["exit_code"] == 2 and document["error"]["kind"] == "usage"
    assert not list(outdir.glob("*.bam"))


@pytest.mark.parametrize(
    "argv",
    [
        ["reads", "merge", "{bam}"],
        ["reads", "merge", "{bam}", "{bam}"],
        ["reads", "convert", "--to", "ubam", "--r2", "{bam}"],
        ["dev", "benchmark", "--coverage", "0"],
        ["dev", "fake-data", "--legacy-bam", "--full-size"],
    ],
    ids=["merge-one", "merge-duplicate", "ubam-r2-alone", "coverage-0", "legacy"],
)
def test_cli_option_conflicts_in_other_commands_exit_2(tmp_path, argv):
    bam = tmp_path / "in.bam"
    bam.write_bytes(b"")
    outdir = tmp_path / "out"
    rc, stdout, _ = run_cli_in_process(
        [arg.format(bam=bam) for arg in argv] + ["--outdir", str(outdir), "--json"]
    )
    document = json.loads(stdout)
    assert_valid(document)
    assert rc == document["exit_code"] == 2 and document["error"]["kind"] == "usage"
    assert not document["outputs"]


def test_cli_deps_check_for_a_missing_tool_exits_3():
    rc, stdout, _ = run_cli_in_process(
        ["tools", "check", "--tool", "wgse-no-such-tool", "--json"]
    )
    document = json.loads(stdout)
    assert_valid(document)
    assert rc == document["exit_code"] == 3
    assert document["error"]["kind"] == "missing_dependency"


@needs_htslib
def test_cram_with_multi_reference_containers_still_reports_records(tmp_path):
    from wgsextract_cli.core.output_checks import alignment_record_counts

    contigs = {f"c{i}": "ACGTTGCAAC" * 30 for i in range(20)}
    ref = tmp_path / "ref.fa"
    ref.write_text("".join(f">{name}\n{seq}\n" for name, seq in contigs.items()), encoding='utf-8')  # fmt: skip
    header = "@HD\tVN:1.6\tSO:coordinate\n" + "".join(
        f"@SQ\tSN:{name}\tLN:300\n" for name in contigs
    )
    reads = [
        f"r{name}_{start}\t0\t{name}\t{start + 1}\t60\t50M\t*\t0\t0\t"
        f"{seq[start : start + 50]}\t{'I' * 50}\n"
        for name, seq in contigs.items()
        for start in (0, 50, 100)
    ]
    sam = tmp_path / "in.sam"
    sam.write_text(header + "".join(reads), encoding="utf-8")
    cram = tmp_path / "multi.cram"
    samtools = shutil.which("samtools")
    assert samtools
    subprocess.run([samtools, "faidx", str(ref)], check=True)
    # Many small contigs per slice: the containers span several references.
    subprocess.run(
        [samtools, "view", "-T", str(ref), "-O", "cram,multi_seq_per_slice=1"]
        + ["-o", str(cram), str(sam)],
        check=True,
    )
    subprocess.run([samtools, "index", str(cram)], check=True)
    assert alignment_record_counts(cram) == {"records": len(reads)}


def _write_small_bam(directory: Path, name: str, reads_per_contig: int = 3) -> Path:
    """A coordinate-sorted, indexed BAM (and its reference) from a tiny SAM."""
    contigs = {f"c{i}": "ACGTTGCAAC" * 30 for i in range(3)}
    ref = directory / "ref.fa"
    if not ref.exists():
        write_fasta(ref, contigs)
    lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        *(f"@SQ\tSN:{c}\tLN:300" for c in contigs),
        f"@RG\tID:{name}\tSM:S1\tPL:ILLUMINA",
        *(
            f"{name}_{c}_{start}\t0\t{c}\t{start + 1}\t60\t50M\t*\t0\t0\t"
            f"{seq[start : start + 50]}\t{'I' * 50}\tRG:Z:{name}"
            for c, seq in contigs.items()
            for start in range(0, 50 * reads_per_contig, 50)
        ),
    ]
    return Path(sam_to_bam(lines, directory / f"{name}.bam"))


def _record_count(path: str, ref: Path) -> int:
    if _pysam is not None:
        mode = "rc" if path.lower().endswith(".cram") else "rb"
        with _pysam.AlignmentFile(
            path, mode, reference_filename=str(ref) if mode == "rc" else None
        ) as aln:
            return sum(1 for _ in aln.fetch(until_eof=True))
    counted = subprocess.run(
        ["samtools", "view", "-c", "-T", str(ref), path],
        capture_output=True,
        encoding="utf-8",
        check=True,
    ).stdout
    return int(counted)


@needs_htslib
@pytest.mark.parametrize(
    "argv",
    [
        ["reads", "sort", "--input", "{a}"],
        ["reads", "convert", "--to", "cram", "--input", "{a}"],
        ["reads", "unsort", "--input", "{a}"],
        ["reads", "merge", "{a}", "{b}", "--output", "merged.bam"],
    ],
    ids=["sort", "to-cram", "unsort", "merge"],
)
def test_cli_bam_manifests_list_alignments_with_true_record_counts(
    tmp_path, argv, _small_bams
):
    a = _small_bams.a
    b = _small_bams.b
    ref = _small_bams.ref
    argv = [arg.format(a=a, b=b) for arg in argv]
    rc, stdout, stderr = run_cli_in_process(
        [*argv, "--ref", str(ref), "--outdir", str(tmp_path / "out"), "--json"]
    )
    assert rc == 0, stderr
    document = json.loads(stdout)
    assert_valid(document)
    assert_outputs_match_disk(document)
    alignments = [o for o in document["outputs"] if o["kind"] in ("bam", "cram")]
    assert len(alignments) == 1
    (alignment,) = alignments
    actual_records = _record_count(alignment["path"], ref)
    assert actual_records == (15 if argv[1] == "merge" else 9)
    if argv[1] != "unsort":  # an unsorted BAM has no index to count from
        assert alignment["metrics"]["records"] == actual_records
    if argv[1] == "merge":
        assert {i["path"] for i in document["inputs"]} >= {str(a), str(b)}
        assert document["metrics"]["merged_inputs"] == 2


@needs_htslib
def test_cli_qc_vcf_metrics_match_bcftools(tmp_path, _manifest_sample):
    vcf = _manifest_sample.vcf
    rc, stdout, stderr = run_cli_in_process(
        ["qc", "vcf", "--vcf-input", str(vcf), "--outdir", str(tmp_path), "--json"]
    )
    assert rc == 0, stderr
    document = json.loads(stdout)
    assert_valid(document)
    assert_outputs_match_disk(document)
    records = subprocess.run(
        ["bcftools", "view", "-H", str(vcf)], capture_output=True, encoding="utf-8", check=True
    ).stdout.count("\n")  # fmt: skip
    assert document["metrics"]["records"] == records > 0
    assert (
        document["metrics"]["snps"] + document["metrics"]["indels"]
        <= document["metrics"]["records"]
    )


@needs_htslib
@pytest.mark.parametrize(
    ("flag", "role"), [("--input", "input"), ("--vcf-input", "vcf_input")]
)
def test_cli_qc_vcf_lists_its_input_once(tmp_path, flag, role, _manifest_sample):
    # PR #442 review: --input was listed twice, as input and as vcf_input.
    vcf = str(_manifest_sample.vcf)
    rc, stdout, stderr = run_cli_in_process(
        ["qc", "vcf", flag, vcf, "--outdir", str(tmp_path), "--json"]
    )
    assert rc == 0, stderr
    inputs = json.loads(stdout)["inputs"]
    assert [(i["path"], i["role"]) for i in inputs] == [(vcf, role)]


def test_cli_repair_vcf_counts_only_changed_records(tmp_path):
    vcf = tmp_path / "ftdna.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t100\t.\tA\tG\t50\tPASS\t.\n"
        "1\t200\t.\tC\tT\t50\tLow Qual!\t.\n"
        "1\t300\t.\tG\tA\t50\tq10\t.\n", encoding="utf-8"
    )  # fmt: skip
    rc, stdout, stderr = run_cli_in_process(
        [
            "vcf",
            "repair",
            "--source",
            "ftdna",
            "--input",
            str(vcf),
            "--outdir",
            str(tmp_path / "o"),
        ]
        + ["--json"]
    )
    assert rc == 0, stderr
    document = json.loads(stdout)
    assert_valid(document)
    assert_outputs_match_disk(document)
    assert document["metrics"]["records"] == 3
    assert document["metrics"]["repaired_records"] == 1


def test_cli_repair_pipe_mode_refuses_json():
    rc, stdout, _ = run_cli_in_process(["vcf", "repair", "--source", "ftdna", "--json"])
    document = json.loads(stdout)
    assert_valid(document)
    assert rc == document["exit_code"] == 2 and document["error"]["kind"] == "usage"


def test_missing_optional_typing_environment_is_a_missing_dependency(monkeypatch):
    from wgsextract_cli.commands.health import common

    monkeypatch.setattr(common, "pixi_env_tool", lambda tool: None)
    with pytest.raises(MissingDependencyError):
        common.env_tool("T1K", "typing")


def test_installers_record_only_the_files_they_add_or_change(tmp_path):
    library = tmp_path / "reflib"
    (library / "downloads").mkdir(parents=True)
    kept = library / "downloads" / "kept.vcf.gz"
    kept.write_text("old", encoding="utf-8")
    (library / ".partial").mkdir()
    before = results.file_snapshot(library)
    (library / "downloads" / "new.vcf.gz").write_text("new", encoding="utf-8")
    (library / ".partial" / "chunk").write_text("work", encoding="utf-8")
    result = results.CommandResult("data get")
    with results.collecting(result):
        changed = results.record_changed_files(library, before, "reference_resource")
    assert [Path(p).name for p in changed] == ["new.vcf.gz"]
    assert [Path(o.path).name for o in result.outputs] == ["new.vcf.gz"]


@needs_htslib
def test_cli_ref_index_lists_only_this_fastas_new_indexes(tmp_path):
    if not shutil.which("bwa"):
        pytest.skip("bwa not found in PATH")
    ref = tmp_path / "genome.fa"
    ref.write_text(">c1\n" + "ACGT" * 200 + "\n", encoding="utf-8")
    other = tmp_path / "other.fa.fai"
    other.write_text("c1\t800\t4\t800\t801\n", encoding="utf-8")
    rc, stdout, stderr = run_cli_in_process(
        ["ref", "index", "--ref", str(ref), "--json"]
    )
    assert rc == 0, stderr
    document = json.loads(stdout)
    assert_valid(document)
    assert_outputs_match_disk(document)
    names = {Path(o["path"]).name for o in document["outputs"]}
    assert {"genome.fa.fai", "genome.dict", "genome.fa.bwt"} <= names
    assert "other.fa.fai" not in names and "genome.fa" not in names
    assert not [name for name in names if name.endswith((".lock", ".guard"))]


def test_cli_sign_create_never_lists_its_own_result_manifest(tmp_path):
    data = tmp_path / "results"
    data.mkdir()
    (data / "a.txt").write_text("a", encoding="utf-8")
    for _ in range(2):
        rc, stdout, stderr = run_cli_in_process(["sign", "create", str(data), "--json"])
        assert rc == 0, stderr
        document = json.loads(stdout)
        assert_valid(document)
        assert_outputs_match_disk(document)
        assert document["metrics"]["files"] == 1
    rc, stdout, stderr = run_cli_in_process(
        ["sign", "verify", str(data / "SHA256SUMS"), "--json"]
    )
    assert rc == 0, stderr
    document = json.loads(stdout)
    assert document["metrics"]["changed_files"] == 0
    assert [w["code"] for w in document["warnings"]] == ["unsigned"]


def test_vep_records_an_existing_output_it_skips(tmp_path):
    from wgsextract_cli.commands.annotate import vep as _vep_run

    vcf = tmp_path / "s.vcf.gz"
    vcf.write_bytes(b"")
    _, final = _vep_run.vep_output_paths(str(vcf), str(tmp_path), "tab")
    Path(final).write_text("annotated\n", encoding="utf-8")
    params = AnnotateVepParams(input=vcf, outdir=tmp_path, format="tab")
    result = results.CommandResult("annotate vep")
    with results.collecting(result):
        status, _ = _vep_run._run_vep_on_input(params, str(vcf), "1")
    assert status == "SKIPPED"
    assert [(o.path, o.role) for o in result.outputs] == [(final, "vep_annotated")]
    assert [w.code for w in result.warnings] == ["output_exists"]


@needs_htslib
def test_analyze_carries_each_steps_manifest_outputs_and_warnings(
    tmp_path, _manifest_sample
):
    from wgsextract_cli.commands.workflow._workflows import (
        AnalyzeJob,
        run_cli_subcommand,
    )

    step_dir = tmp_path / "qc"
    args = AnalyzeJob(ref=str(_manifest_sample.ref), threads=1)
    result = results.CommandResult("workflow run")
    with results.collecting(result):
        run_cli_subcommand(
            ["qc", "vcf", "--vcf-input", str(_manifest_sample.vcf)]
            + ["--outdir", str(step_dir)],
            args,
        )
    roles = {o.role: o for o in result.outputs}
    step = json.loads(Path(roles["step_manifest"].path).read_text(encoding="utf-8"))
    assert step["command"] == "qc vcf"
    assert {o["path"] for o in step["outputs"]} <= {o.path for o in result.outputs}
    (stats,) = (o for o in step["outputs"] if o["role"] == "vcf_stats")
    assert roles["vcf_stats"].metrics == stats["metrics"] and stats["metrics"]


@needs_htslib
def test_analyze_steps_show_their_output_and_keep_their_results(
    tmp_path, capfd, _manifest_sample, _small_bams
):
    from wgsextract_cli.commands.workflow._workflows import (
        AnalyzeJob,
        run_cli_subcommand,
    )

    bam = _small_bams.a
    out = tmp_path / "out"
    args = AnalyzeJob(threads=1)
    result = results.CommandResult("workflow run")
    with results.collecting(result):
        run_cli_subcommand(
            ["inspect", "--detailed", "--input", str(bam), "--outdir", str(out)], args
        )
        run_cli_subcommand(
            ["qc", "vcf", "--vcf-input", str(_manifest_sample.vcf)]
            + ["--outdir", str(out)],
            args,
        )
    shown = capfd.readouterr().out
    assert "By Reference Sequence Name" in shown  # info's chromosome table
    # info writes no manifest, yet its warnings, with their details, survive.
    assert not list(out.glob("info*.manifest.json"))
    (low,) = (w for w in result.warnings if w.code == "low_coverage")
    assert low.details["step"] == "inspect"
    assert len(low.details) > 1  # depth and threshold survive, not just the step
    roles = {o.role: o for o in result.outputs}
    assert roles["vcf_stats"].path == str(out / "fake.vcf.gz.vcfstats.txt")
    assert not [p for p in out.iterdir() if p.name.startswith(".wgse-step-")]


def test_a_text_sink_can_read_the_report_and_detach_itself():
    """#470 review: a sink that redraws the whole report or stops streaming
    from inside its callback must not deadlock the command."""
    result = results.CommandResult(command="test")
    seen: list[str] = []

    def sink(text: str) -> None:
        seen.append(result.text)
        result.stream_text(None)

    result.stream_text(sink)
    worker = threading.Thread(
        target=lambda: [result.add_text("a\n"), result.add_text("b\n")],
        daemon=True,
    )
    worker.start()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert seen == ["a\n"] and result.text == "a\nb\n"


@pytest.mark.parametrize("winerror", [5, 32, 33])
def test_2996_windows_replacement_error_names_destination_and_recovery(
    tmp_path, winerror
):
    destination = tmp_path / "existing.vcf.gz"
    error = PermissionError(13, "Access is denied", str(tmp_path / "staged.partial"))
    error.filename2 = str(destination)
    error.winerror = winerror
    result = results.CommandResult("vcf sort")

    results.fail_from_exception(result, error)

    assert result.exit_code == 1
    assert result.error is not None
    assert result.error.code == "output_not_writable"
    assert str(destination) in result.error.message
    assert "read-only" in result.error.message
    assert "open in another program" in result.error.message
    assert "permissions" in result.error.message
    assert "output location" in result.error.message


@pytest.mark.parametrize("backup", [False, True])
def test_windows_replacement_preserves_both_paths_and_original_error(tmp_path, backup):
    source = tmp_path / ("sample.vcf.gz" if backup else "staged.partial")
    destination = tmp_path / (".wgse_previous_x/0" if backup else "sample.vcf.gz")
    error = PermissionError(13, "Access is denied", str(source))
    error.filename2 = str(destination)
    error.winerror = 5
    result = results.CommandResult("vcf sort")

    results.fail_from_exception(result, error)

    assert result.error is not None
    assert str(source) in result.error.message
    assert str(destination) in result.error.message
    assert str(error) in result.error.message
    assert result.exit_code == 1


def test_3157_file_kind_does_not_probe_lowercase_sibling(tmp_path, monkeypatch):
    from wgsextract_cli.core.result_files import file_kind

    path = tmp_path / "Sample.BAM"
    path.write_bytes(b"bam")
    sibling = tmp_path / "sample.bam"
    if sibling.exists():
        pytest.skip("case-insensitive filesystem")
    sibling.mkdir()
    monkeypatch.chdir(tmp_path)
    assert file_kind(path.name) == "bam"


def test_3157_remote_fingerprint_matches_result_schema():
    from dataclasses import asdict

    from jsonschema import Draft202012Validator

    from tests.http_server import serving
    from wgsextract_cli.core.result_files import FileRecord
    from wgsextract_cli.core.result_schema import result_schema

    with serving(b"alignment") as server:
        record = FileRecord.describe(server.url_for("sample.bam"), "input")
    assert record.fingerprint is None
    assert record.remote_identity.startswith("url:")
    schema = result_schema()
    Draft202012Validator({"$ref": "#/$defs/file", "$defs": schema["$defs"]}).validate(
        asdict(record)
    )


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps the current directory open")
def test_dispatch_reports_json_when_working_directory_was_deleted(
    tmp_path, monkeypatch, capsys
):
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.last_run import last_run_path

    monkeypatch.setitem(settings, "state_directory", str(tmp_path / "state"))
    original = Path.cwd()
    gone = tmp_path / "gone"
    gone.mkdir()
    try:
        os.chdir(gone)
        gone.rmdir()
        with pytest.raises(OSError):
            Path.cwd()
        code = dispatch(
            lambda args: os.chdir(original),
            tmp_path / "out",
            as_json=True,
            _private_provenance=True,
        )
    finally:
        os.chdir(original)
    assert json.loads(capsys.readouterr().out)["exit_code"] == code
    assert (
        json.loads(last_run_path().read_text(encoding="utf-8"))["working_directory"]
        is None
    )
