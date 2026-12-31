"""The typed Python API (wgsextract_cli.api, #346), called directly."""

import argparse
import dataclasses
import functools
import hashlib
import json
import os
import platform
import random
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from tests.fakes.fast_collate import install_fast_samtools_collate
from tests.fakes.in_process_cli import install_spawn_hooks
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_tools, write_fasta, write_read_pairs
from tests.prepared_data import cacheable_tool
from tests.smoke_utils import ensure_fake_data
from tests.tool_version_cache import cached_tool_version, install_tool_version_cache
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.api._params import from_namespace
from wgsextract_cli.core import (
    dependency_checks,
    execution_context,
    operation_signals,
    results,
)
from wgsextract_cli.core.config import get_config_path, settings
from wgsextract_cli.core.microarray import revisions
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.process_registry import proc_registry
from wgsextract_cli.core.utils import child_stdout_to_stderr, popen, run_command

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.shared_fake_data
CLI_ROOT = Path(__file__).resolve().parents[1]
FAKE_DIR = CLI_ROOT / "out" / "fake_30x"
VALIDATOR = Draft202012Validator(results.load_schema())

PARAMS_CLASSES = [
    getattr(api, name)
    for name in api.__all__
    if name.endswith("Params") and name != "Params"
]


_TOOL_VERSION_MEM: dict[str, str] = {}


@functools.cache
def _sha256_file(path_str: str, stamp: object) -> str:
    del stamp
    with open(path_str, "rb") as stream:
        return hashlib.sha256(stream.read()).hexdigest()


def _make_disk_cached_tool_version(cache_dir: Path):
    def _disk_cached_tool_version(
        tool: str, *, full_banner: bool = False
    ) -> str | None:
        if reason := (
            dependency_checks.unsupported_windows_arm64_tool(tool)
            or dependency_checks.tool_unsupported_reason(tool)
        ):
            return f"Error: {reason}"
        cmd_base = dependency_checks.get_tool_path(tool)
        if not cmd_base or not cacheable_tool(cmd_base):
            return cached_tool_version(tool, full_banner=full_banner)
        try:
            dependency_checks.assert_native_windows_command([cmd_base])
        except (OSError, ValueError) as error:
            return f"Error: {error}"
        resolved = Path(cmd_base).resolve()
        exe_stamp = file_stamp(resolved)
        lock_path = CLI_ROOT / "pixi.lock"
        key = hashlib.sha256(
            json.dumps(
                [
                    tool,
                    str(resolved),
                    exe_stamp,
                    _sha256_file(str(resolved), exe_stamp),
                    _sha256_file(str(lock_path), file_stamp(lock_path)),
                    dependency_checks.sys.platform,
                    platform.machine(),
                ],
                default=str,
            ).encode("utf-8")
        ).hexdigest()
        version = _TOOL_VERSION_MEM.get(key)
        if version is None:
            cache_file = cache_dir / f"{key}.txt"
            if cache_file.is_file():
                with open(cache_file, encoding="utf-8") as stream:
                    version = stream.read()
                _TOOL_VERSION_MEM[key] = version
        if version is not None:
            operation_signals.checkpoint()
            return version if full_banner else version.partition("\n")[0]
        version = cached_tool_version(tool, full_banner=True)
        if version is None or version.startswith("Error:"):
            return version
        _TOOL_VERSION_MEM[key] = version
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp_file = cache_dir / f"{key}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp_file, "w", encoding="utf-8") as stream:
                stream.write(version)
            os.replace(tmp_file, cache_dir / f"{key}.txt")
        except OSError:
            tmp_file.unlink(missing_ok=True)
        return version if full_banner else version.partition("\n")[0]

    return _disk_cached_tool_version


@pytest.fixture(scope="module")
def _api_session_tool_version_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return shared_basetemp_cache(tmp_path_factory, "api-tool-versions")


@pytest.fixture(autouse=True)
def _reuse_tool_versions(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    _api_session_tool_version_dir: Path,
) -> None:
    if (
        request.node.name
        != "test_entering_a_scoped_config_keeps_the_tool_versions_found"
    ):
        install_tool_version_cache(monkeypatch)
        monkeypatch.setattr(
            dependency_checks,
            "get_tool_version",
            _make_disk_cached_tool_version(_api_session_tool_version_dir),
        )
        install_fast_htslib_queries(monkeypatch)
        install_fast_samtools_collate(monkeypatch)
        install_spawn_hooks(monkeypatch, in_process_cli=True)


@pytest.fixture
def fake_data() -> tuple[Path, Path]:
    if not shutil.which("samtools"):
        pytest.skip("samtools not found in PATH")
    ensure_fake_data(str(FAKE_DIR))
    return FAKE_DIR / "fake.bam", FAKE_DIR / "fake_ref.fa"


def test_params_coerce_paths_and_validate():
    params = api.InspectParams(input="a.bam", ref="")  # type: ignore[arg-type]
    assert params.input == Path("a.bam")
    assert params.ref is None
    with pytest.raises(api.UsageError, match="--input required"):
        api.InspectParams(input=None)  # type: ignore[arg-type]
    with pytest.raises(api.UsageError, match="panel"):
        api.YStrParams(input=Path("a.bam"), panel="nope")
    with pytest.raises(api.UsageError):
        api.CallSmallParams(input=Path("a.bam"), ploidy="1", ploidy_file=Path("p.txt"))
    with pytest.raises(api.UsageError, match="microarray raw-data file"):
        api.MicroarrayIdentifyParams()
    with pytest.raises(api.UsageError, match="--input required with --detailed"):
        api.MicroarrayIdentifyParams(detailed=True)
    with pytest.raises(api.UsageError, match="--input required with --detailed"):
        api.MicroarrayIdentifyParams(detailed=True, list_revisions=True)
    assert api.MicroarrayIdentifyParams(list_revisions=True).input is None
    with pytest.raises(AttributeError):
        params.detailed = True  # type: ignore[misc]


def test_from_namespace_reads_cli_values_and_defaults_the_rest():
    namespace = argparse.Namespace(
        input="a.cram", formats="23andme_v5", indel_manifest=["m1.tsv", "m2.tsv"]
    )
    assert from_namespace(
        api.MicroarrayMakeParams, namespace
    ) == api.MicroarrayMakeParams(
        input=Path("a.cram"), formats="23andme_v5", indel_manifest=("m1.tsv", "m2.tsv")
    )
    # Attributes the namespace lacks take the field defaults.
    assert from_namespace(
        api.InspectParams, argparse.Namespace(input="a.bam")
    ) == api.InspectParams(input=Path("a.bam"))


def test_config_fills_unset_fields_only(tmp_path: Path) -> None:
    from wgsextract_cli.api import _runtime

    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\nACGT\n", encoding="utf-8")
    bam = tmp_path / "sample.bam"
    bam.touch()  # The callback checks paths only; it never reads the alignment.
    settings["reference_fasta"] = str(ref)
    seen: list[api.InspectParams] = []
    _runtime.run_inline(api.InspectParams(input=bam), seen.append)
    assert seen[0].ref == ref
    seen.clear()
    _runtime.run_inline(api.InspectParams(input=bam, ref=Path("x.fa")), seen.append)
    assert seen[0].ref == Path("x.fa")


@pytest.mark.parametrize("cls", PARAMS_CLASSES, ids=lambda c: c.__name__)
def test_json_schema_describes_every_field(cls):
    schema = api.json_schema(cls)
    Draft202012Validator.check_schema(schema)
    assert set(schema["properties"]) == {f.name for f in api._params.param_fields(cls)}
    assert all(p.get("description") for p in schema["properties"].values())
    for item in api._params.param_fields(cls):
        if item.spec.path:
            prop = schema["properties"][item.name]
            if prop["type"] in ("array", ["array", "null"]):  # lists of files
                prop = prop["items"]
            assert prop["type"] in ("string", ["string", "null"])
            assert prop["format"] == "path"


def test_json_schema_has_choices_and_required():
    schema = api.json_schema(api.YStrParams)
    assert "input" in schema["required"]
    assert "ref" not in schema["required"]
    assert schema["properties"]["panel"]["enum"]


def test_chip_list_is_quiet_and_structured(capsys):
    result = api.microarray.identify(api.MicroarrayIdentifyParams(list_revisions=True))
    assert result.status == "ok" and result.exit_code == 0
    assert result.command == "microarray identify"
    assert result.details["revisions"]
    assert result.provenance.params["list_revisions"] is True
    assert capsys.readouterr().out == ""
    assert_valid(result)


@pytest.mark.parametrize("given", [True, False], ids=["outdir", "config-folder"])
def test_chip_list_saves_html_page(tmp_path, given):
    outdir = tmp_path if given else None
    result = api.microarray.identify(
        api.MicroarrayIdentifyParams(list_revisions=True, outdir=outdir)
    )
    page = ((outdir or get_config_path().parent) / "known_chips.html").absolute()
    assert {o.role: Path(o.path) for o in result.outputs} == {"chip_list_html": page}
    assert all(r["id"] in page.read_text("utf-8") for r in result.details["revisions"])
    assert (page.parent / "manifests" / "known_chips.manifest.json").is_file()


def test_chip_detailed_and_list_default_implied_paths_and_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    template_root = tmp_path / "raw_file_templates"
    body = template_root / "body" / "23andMe_V2.txt"
    body.parent.mkdir(parents=True)
    body.write_text("rs1\t1\t1000\nrs2\t1\t2000\nrs3\t1\t3000\n", encoding="utf-8")
    template_ids = revisions.template_ids
    monkeypatch.setattr(
        revisions,
        "template_ids",
        lambda name, _roots: template_ids(name, [str(template_root)]),
    )
    raw = tmp_path / "sample.txt"
    raw.write_text(
        "# 23andMe raw data\n"
        "# build 37\n"
        "# rsid\tchromosome\tposition\tgenotype\n"
        "rs1\t1\t1000\tAA\n"
        "rs2\t1\t2000\tAG\n",
        encoding="utf-8",
    )
    params = api.MicroarrayIdentifyParams(input=raw, detailed=True, list_revisions=True)
    detailed_folder = params.detailed_page_folder()
    list_folder = params.list_page_folder()
    assert detailed_folder is not None and list_folder is not None
    implied = list(params.implied_paths())
    implied_folders = {
        p.expanduser().absolute() for name, p in implied if name == "outdir"
    }
    assert detailed_folder.expanduser().absolute() in implied_folders
    assert list_folder.expanduser().absolute() in implied_folders

    result = api.microarray.identify(params)
    assert result.status == "ok"
    assert result.details["totals"]["num_probes"] == 2
    assert result.details["revisions"]
    assert result.metrics["probes"] == 2
    assert result.metrics["revisions"] == len(result.details["revisions"])
    expected_raw_page = (
        (detailed_folder / "reports" / "sample_raw_info.html").expanduser().absolute()
    )
    # with_config_defaults fills outdir from input (WGSEv6/ beside sample), so both
    # HTML reports land together in detailed_folder/reports.
    expected_list_page = (
        (detailed_folder / "reports" / "known_chips.html").expanduser().absolute()
    )
    assert {o.role: Path(o.path) for o in result.outputs} == {
        "raw_info_html": expected_raw_page,
        "chip_list_html": expected_list_page,
    }
    assert expected_raw_page.is_file()
    assert expected_list_page.is_file()
    assert_valid(result)


def test_cancelled_before_start():
    token = api.CancelToken()
    token.cancel()
    result = api.microarray.identify(
        api.MicroarrayIdentifyParams(list_revisions=True), cancel=token, check=False
    )
    assert (result.status, result.exit_code) == ("cancelled", 130)
    with pytest.raises(api.CommandFailed) as raised:
        api.microarray.identify(
            api.MicroarrayIdentifyParams(list_revisions=True), cancel=token
        )
    assert raised.value.exit_code == 130
    assert raised.value.result.error is not None


def test_cancel_token_callbacks():
    token = api.CancelToken()
    calls: list[str] = []
    unregister = token.on_cancel(lambda: calls.append("a"))
    token.on_cancel(lambda: calls.append("b"))
    unregister()
    token.cancel()
    token.cancel()
    assert calls == ["b"] and token.is_set()
    token.on_cancel(lambda: calls.append("late"))
    assert calls == ["b", "late"]
    with pytest.raises(api.Cancelled):
        token.raise_if_cancelled()


def test_failure_raises_with_the_result(tmp_path):
    with pytest.raises(api.CommandFailed) as raised:
        api.inspect.inspect(
            api.InspectParams(input=tmp_path / "missing.bam", outdir=tmp_path)
        )
    result = raised.value.result
    assert result.status == "failed" and result.exit_code == raised.value.exit_code
    assert result.error is not None and "missing.bam" in result.error.message
    assert_valid(result)


def test_info_matches_the_cli(fake_data, tmp_path, capsys):
    bam, ref = fake_data
    events: list[api.ProgressEvent] = []
    result = api.inspect.inspect(
        api.InspectParams(input=bam, ref=ref, outdir=tmp_path / "api"),
        progress=events.append,
    )
    assert capsys.readouterr().out == ""
    assert_valid(result)
    assert events[0].stage == "start" and events[-1] == api.ProgressEvent(
        "finish", "inspect", 1.0
    )
    assert any(e.stage == "tool" and "samtools" in e.message for e in events)
    assert result.metrics["reference_model"]

    (rc, stdout, stderr) = _run_cli_batch(
        [
            [
                "inspect",
                "--input",
                str(bam),
                "--ref",
                str(ref),
                "--outdir",
                str(tmp_path / "cli"),
                "--json",
            ]
        ]
    )[0]
    assert rc == 0, stderr
    cli = json.loads(stdout)
    assert cli["command"] == result.command
    assert cli["metrics"] == json.loads(json.dumps(result.metrics))
    assert cli["details"] == json.loads(json.dumps(result.details))
    assert [o["role"] for o in cli["outputs"]] == [o.role for o in result.outputs]


def _run_cli_batch(
    argvs: list[list[str]], *, env: dict[str, str] | None = None
) -> list[tuple[int, str, str]]:
    """Run several CLI invocations in one subprocess while capturing OS fd 1/2
    per invocation and validating the entire subprocess stdout."""
    probe = (
        "import json, os, sys, tempfile\n"
        "from pathlib import Path\n"
        "from wgsextract_cli.main import main\n"
        "results = []\n"
        "with tempfile.TemporaryDirectory() as tmp:\n"
        "    out_path = Path(tmp) / 'stdout.txt'\n"
        "    err_path = Path(tmp) / 'stderr.txt'\n"
        "    for argv in json.loads(sys.argv[1]):\n"
        "        sys.stdout.flush()\n"
        "        sys.stderr.flush()\n"
        "        saved_out = os.dup(1)\n"
        "        saved_err = os.dup(2)\n"
        "        rc = 0\n"
        "        try:\n"
        "            with out_path.open('wb') as out_f, err_path.open('wb') as err_f:\n"
        "                try:\n"
        "                    os.dup2(out_f.fileno(), 1)\n"
        "                    os.dup2(err_f.fileno(), 2)\n"
        "                    try:\n"
        "                        main(argv)\n"
        "                    except SystemExit as exc:\n"
        "                        rc = exc.code if isinstance(exc.code, int) else 1\n"
        "                finally:\n"
        "                    sys.stdout.flush()\n"
        "                    sys.stderr.flush()\n"
        "                    os.dup2(saved_out, 1)\n"
        "                    os.dup2(saved_err, 2)\n"
        "        finally:\n"
        "            os.close(saved_out)\n"
        "            os.close(saved_err)\n"
        "        results.append([\n"
        "            rc,\n"
        "            out_path.read_text(encoding='utf-8', errors='replace'),\n"
        "            err_path.read_text(encoding='utf-8', errors='replace'),\n"
        "        ])\n"
        "sys.stdout.write(json.dumps(results))\n"
        "sys.stdout.flush()\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", probe, json.dumps(argvs)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, **env} if env else None,
        check=True,
    )
    assert completed.stdout.startswith("[") and completed.stdout.endswith("]"), (
        f"Unexpected output on batch subprocess stdout: {completed.stdout!r}"
    )
    return [
        (int(rc), str(stdout), str(stderr))
        for rc, stdout, stderr in json.loads(completed.stdout)
    ]


@needs_tools("bcftools", "tabix")
def test_the_human_report_is_on_the_result_as_the_cli_prints_it(
    fake_data, tmp_path, capsys
):
    """#346: an API caller gets the text the CLI prints, both from
    ``human_output`` (vcf export) and from a former print() renderer that
    --json skipped (ref status); --json stdout is still only the manifest."""
    vcf = FAKE_DIR / "fake.vcf.gz"
    table = api.vcf.export(api.VcfExportParams(input=vcf, outdir=tmp_path))
    status = api.ref.status(api.RefStatusParams(ref=FAKE_DIR))
    assert capsys.readouterr().out == ""
    assert "variant rows" in table.text
    assert "Reference library:" in status.text

    cli_runs = [
        (["vcf", "export", "-i", str(vcf), "--outdir", str(tmp_path)], table),
        (["ref", "status", "--ref", str(FAKE_DIR)], status),
    ]
    all_argvs = [
        *[argv for argv, _ in cli_runs],
        ["ref", "status", "--ref", str(FAKE_DIR), "--json"],
    ]
    captured = _run_cli_batch(all_argvs)
    for (rc, stdout, stderr), (_, result) in zip(captured[:2], cli_runs, strict=True):
        assert rc == 0, stderr
        assert stdout == result.text

    rc, stdout, stderr = captured[2]
    assert rc == 0, stderr
    assert json.loads(stdout)["details"] == json.loads(json.dumps(status.details))


def test_cli_batch_fails_on_fd1_output_from_fake_tool(tmp_path):
    """A fake tool writing directly to OS fd 1 must surface in captured stdout
    and break both human-report equality and JSON parsing, and startup fd-1
    noise outside per-command capture must fail the batch helper itself."""
    ref_dir = tmp_path / "refs"
    ref_dir.mkdir()
    status = api.ref.status(api.RefStatusParams(ref=ref_dir))

    fake_tool = tmp_path / "fake_tool.py"
    fake_tool.write_text(
        "import os\nos.write(1, b'fake tool fd1 leak\\n')\n", encoding="utf-8"
    )

    def _pythonpath_env(site_dir: Path) -> dict[str, str]:
        existing = os.environ.get("PYTHONPATH")
        return {
            "PYTHONPATH": (
                f"{site_dir}{os.pathsep}{existing}" if existing else str(site_dir)
            )
        }

    # 1. Fake tool writes to fd 1 during a CLI command: must pollute that
    # command's captured stdout so both report equality and JSON parsing fail.
    cmd_site = tmp_path / "cmd_leak"
    cmd_site.mkdir()
    (cmd_site / "sitecustomize.py").write_text(
        "import subprocess, sys\n"
        "import wgsextract_cli.main as _main_mod\n"
        "_orig_main = _main_mod.main\n"
        "def _leaking_main(argv=None, *, admitted_by=None):\n"
        f"    subprocess.run([sys.executable, '-S', {str(fake_tool)!r}], check=True)\n"
        "    return _orig_main(argv, admitted_by=admitted_by)\n"
        "_main_mod.main = _leaking_main\n",
        encoding="utf-8",
    )
    captured = _run_cli_batch(
        [
            ["ref", "status", "--ref", str(ref_dir)],
            ["ref", "status", "--ref", str(ref_dir), "--json"],
        ],
        env=_pythonpath_env(cmd_site),
    )
    human_rc, human_out, human_err = captured[0]
    assert human_rc == 0, human_err
    assert "fake tool fd1 leak\n" in human_out
    assert human_out != status.text

    json_rc, json_out, json_err = captured[1]
    assert json_rc == 0, json_err
    assert "fake tool fd1 leak\n" in json_out
    with pytest.raises(json.JSONDecodeError):
        json.loads(json_out)

    # 2. Fake tool writes to fd 1 outside per-command capture (at startup):
    # parsing the entire subprocess stdout must fail rather than discarding
    # earlier lines via splitlines()[-1].
    startup_site = tmp_path / "startup_leak"
    startup_site.mkdir()
    (startup_site / "sitecustomize.py").write_text(
        "import subprocess, sys\n"
        f"subprocess.run([sys.executable, '-S', {str(fake_tool)!r}], check=True)\n",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="fake tool fd1 leak"):
        _run_cli_batch([], env=_pythonpath_env(startup_site))


def test_cancel_while_tools_run(fake_data, tmp_path):
    bam, ref = fake_data
    token = api.CancelToken()

    def cancel_at_first_tool(event: api.ProgressEvent) -> None:
        if event.stage == "tool":
            token.cancel()

    result = api.inspect.inspect(
        api.InspectParams(input=bam, ref=ref, outdir=tmp_path),
        progress=cancel_at_first_tool,
        cancel=token,
        check=False,
    )
    assert (result.status, result.exit_code) == ("cancelled", 130)
    # Cancelled from the tool's own progress event, so the tool never started.
    assert not result.provenance.tools


def test_progress_output_reaches_stdout_but_tools_do_not(fake_data, tmp_path, capfd):
    """The caller's own writes during a call stay on stdout (a stdio JSON-RPC
    server's channel); only the human text and external tools' stdout do not."""
    bam, ref = fake_data
    api.inspect.inspect(
        api.InspectParams(input=bam, ref=ref, outdir=tmp_path),
        progress=lambda event: print(f"progress:{event.stage}", flush=True),
    )
    out = capfd.readouterr().out
    assert out.splitlines()[0] == "progress:start"
    assert out.splitlines()[-1] == "progress:finish"
    assert all(line.startswith("progress:") for line in out.splitlines())

    with child_stdout_to_stderr():
        run_command([sys.executable, "-c", "print('from a tool')"])
    captured = capfd.readouterr()
    assert "from a tool" in captured.err and "from a tool" not in captured.out


def test_runs_without_stdout_or_stderr(fake_data, tmp_path, monkeypatch):
    """pythonw and windowed apps have sys.stdout and sys.stderr set to None."""
    bam, ref = fake_data
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    result = api.inspect.inspect(api.InspectParams(input=bam, ref=ref, outdir=tmp_path))
    assert result.status == "ok"
    with results.stdout_reserved() as real:
        print("dropped")
        real.write("dropped too")


def test_explicit_auto_threads_beat_config(monkeypatch):
    """`--threads auto` (None) must not be replaced by config cpu_threads."""
    from wgsextract_cli.api._cli import cli_handler

    monkeypatch.setitem(settings, "cpu_threads", 4)
    seen: list[api.CallSmallParams] = []
    handler = cli_handler(api.CallSmallParams, seen.append)
    for typed, expected in (({"threads"}, None), (set(), 4)):
        args = argparse.Namespace(input="x.bam", threads=None, _explicit_dests=typed)
        handler(args)
        assert seen.pop().threads == expected


def test_config_is_loaded_on_first_call(monkeypatch, tmp_path):
    from wgsextract_cli.core import config

    path = tmp_path / "config.toml"
    path.write_text("cpu_threads = 3\n", encoding="utf-8")
    monkeypatch.setattr(config._PROCESS_CONFIG, "path", path)
    monkeypatch.setattr(config._PROCESS_CONFIG, "loaded", False)
    saved = dict(settings)
    settings.clear()
    try:
        api.microarray.identify(api.MicroarrayIdentifyParams(list_revisions=True))
        assert settings["cpu_threads"] == 3
    finally:
        settings.clear()
        settings.update(saved)


def test_tools_started_after_cancel_are_stopped():
    proc_registry.cancel()
    try:
        process = popen([sys.executable, "-c", "import time; time.sleep(60)"])
        assert process.wait(timeout=10) != 0
    finally:
        proc_registry.accept_new()
    process = popen([sys.executable, "-c", "pass"])
    assert process.wait(timeout=10) == 0


def test_cancelling_a_call_leaves_other_calls_tools_running():
    """#824: cancelling one library call stopped every tool in the process."""
    other = popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        token = api.CancelToken()
        token.cancel()
        result = api.microarray.identify(
            api.MicroarrayIdentifyParams(list_revisions=True), cancel=token, check=False
        )
        assert result.status == "cancelled"
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def _library_config(tmp_path: Path, name: str) -> tuple[Path, Path]:
    library = tmp_path / name
    library.mkdir()
    config = tmp_path / f"{name}.toml"
    config.write_text(f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8")  # fmt: skip
    return config, library


@needs_tools("samtools")
def test_read_only_calls_run_at_once_on_threads_without_cross_talk(fake_data, tmp_path):
    """#824: library calls ran one at a time, sharing one process-wide result,
    progress callback, cancel token and config.toml. Read-only calls on three
    threads now overlap, each with its own."""
    import threading

    bam, ref = fake_data
    configs = {name: _library_config(tmp_path, name) for name in ("a", "b", "c")}
    calls = {
        "a": lambda **kw: api.inspect.inspect(
            api.InspectParams(input=bam, ref=ref, outdir=tmp_path / "info"), **kw
        ),
        "b": lambda **kw: api.ref.status(api.RefStatusParams(), **kw),
        "c": lambda **kw: api.tools.check(api.ToolsCheckParams(tool="samtools"), **kw),
    }
    together = threading.Barrier(len(calls), timeout=60)
    met: set[str] = set()
    events: dict[str, list[api.ProgressEvent]] = {name: [] for name in calls}
    tokens = {name: api.CancelToken() for name in calls}
    results: dict[str, api.Result] = {}

    def run(name: str) -> None:
        def progress(event: api.ProgressEvent) -> None:
            events[name].append(event)
            if event.stage == "start":
                together.wait()  # all three calls are running now
                met.add(name)
                if name == "c":
                    tokens[name].cancel()

        with api.scoped_config(configs[name][0]):
            results[name] = calls[name](
                progress=progress, cancel=tokens[name], check=False
            )

    threads = [threading.Thread(target=run, args=(name,)) for name in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert met == set(calls)

    info, status, deps = results["a"], results["b"], results["c"]
    assert info.status == "ok" and info.metrics["reference_model"]
    assert status.status == "ok"
    assert status.details["referenceLibrary"]["path"] == str(configs["b"][1])
    assert (deps.status, deps.exit_code) == ("cancelled", 130)
    for name, result in results.items():
        assert {e.message for e in events[name] if e.stage in ("start", "finish")} == {
            result.command
        }
    assert any("samtools" in e.message for e in events["a"] if e.stage == "tool")
    assert not [e for e in events["b"] + events["c"] if e.stage == "tool"]
    assert "Reference library:" in status.text
    assert "Reference library:" not in info.text + deps.text
    assert settings.get("reference_library") not in {
        str(library) for _, library in configs.values()
    }


def test_worker_threads_inherit_the_calls_context(tmp_path):
    """#824: a command's worker threads and pool tasks, and the pool's
    done-callbacks, record into the command's result and read its settings."""
    from wgsextract_cli.core.execution_context import (
        ContextThreadPoolExecutor,
        context_thread,
    )

    config, library = _library_config(tmp_path, "lib")
    result = results.CommandResult(command="test")
    seen: list[object] = []

    def work(code: str) -> None:
        results.warn(code, code)
        seen.append(settings.get("reference_library"))

    with api.scoped_config(config), results.collecting(result):
        thread = context_thread(target=work, args=("thread",))
        thread.start()
        thread.join()
        with ContextThreadPoolExecutor(2) as pool:
            future = pool.submit(work, "task")
            future.add_done_callback(lambda _: work("callback"))
            future.result()
    assert {w.code for w in result.warnings} == {"thread", "task", "callback"}
    assert seen == [str(library)] * 3


def test_done_callbacks_run_in_the_context_they_were_added_in(tmp_path):
    """#824 review: a pool future's done-callbacks ran in the context of
    whichever thread completed or cancelled the future, so a callback could
    report into another operation's result."""
    import threading

    from wgsextract_cli.core.execution_context import ContextThreadPoolExecutor

    mine = results.CommandResult(command="mine")
    release = threading.Event()
    with ContextThreadPoolExecutor(1) as pool:
        busy = pool.submit(release.wait, 60)
        queued = pool.submit(lambda: None)
        with results.collecting(mine):
            queued.add_done_callback(lambda _: results.warn("callback", "callback"))
        canceller = threading.Thread(target=queued.cancel)
        canceller.start()
        canceller.join()
        release.set()
        busy.result()
    assert queued.cancelled()
    assert [w.code for w in mine.warnings] == ["callback"]


@pytest.mark.parametrize(
    ("variant", "overlaps"),
    [("plain", True), ("detailed", False), ("table", False), ("sizes", False)],
)
def test_read_only_calls_asked_to_save_files_run_one_at_a_time(
    variant, overlaps, fake_data, tmp_path, monkeypatch
):
    """#824 review: inspect --detailed/--format and ref list
    --remote-sizes ran beside each other like plain reads, racing on their
    tables and the library's size cache."""
    import threading

    from wgsextract_cli.core.ref_library import remote_sizes

    monkeypatch.setattr(remote_sizes, "probe_size", lambda url: None)  # network
    bam, ref = fake_data
    info = {
        "plain": {},
        "detailed": {"detailed": True},
        "table": {"table_format": "tsv"},
    }

    def call(progress, cancel):
        if variant == "sizes":
            params = api.RefListParams(ref=tmp_path, remote_sizes=True)
            return api.ref.list(params, progress=progress, cancel=cancel, check=False)
        params = api.InspectParams(input=bam, ref=ref, outdir=tmp_path, **info[variant])
        return api.inspect.inspect(
            params, progress=progress, cancel=cancel, check=False
        )

    second_calling = threading.Event()
    second_started = threading.Event()
    tokens = [api.CancelToken(), api.CancelToken()]
    waited: list[bool] = []

    def second_progress(event: api.ProgressEvent) -> None:
        if event.stage == "start":
            second_started.set()
            tokens[1].cancel()

    def run_second() -> None:
        second_calling.set()
        call(second_progress, tokens[1])

    second = threading.Thread(target=run_second)

    def first_progress(event: api.ProgressEvent) -> None:
        if event.stage == "start":
            second.start()
            assert second_calling.wait(timeout=5)
            # A call kept waiting can't start before this one finishes.
            waited.append(second_started.wait(timeout=5 if overlaps else 0.25))
            tokens[0].cancel()

    call(first_progress, tokens[0])
    second.join(timeout=60)
    assert waited == [overlaps]
    assert second_started.is_set()


def test_824_interrupted_tool_leaves_other_calls_tools(monkeypatch):
    """Interrupting one library call must not stop tools of other calls."""
    other = popen([sys.executable, "-c", "import time; time.sleep(60)"])
    started: list[subprocess.Popen[str]] = []

    def interrupted(self, *args, **kwargs):
        started.append(self)
        raise KeyboardInterrupt

    try:
        monkeypatch.setattr(subprocess.Popen, "communicate", interrupted)
        with (
            execution_context.bound(process_scope=object()),
            pytest.raises(KeyboardInterrupt),
        ):
            run_command([sys.executable, "-c", "import time; time.sleep(60)"])
        monkeypatch.undo()
        assert started[0].wait(timeout=10) != 0
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


_SWITCH_DURING_FIRST_LOAD = """
import json, logging, sys, threading
from wgsextract_cli import api
from wgsextract_cli.core import config

first, second = sys.argv[1:3]
config.set_config_path(first)
loading, switcher_calling, switched = (
    threading.Event(),
    threading.Event(),
    threading.Event(),
)


class HoldFirstLoad(logging.Handler):
    def emit(self, record):
        if "zz_first_only" in record.getMessage() and not loading.is_set():
            loading.set()
            assert switcher_calling.wait(timeout=60)
            switched.wait(timeout=0.25)  # use_config waits for this load


logging.getLogger().addHandler(HoldFirstLoad())
reader = threading.Thread(
    target=api.microarray.identify, args=(api.MicroarrayIdentifyParams(list_revisions=True),)
)
reader.start()
assert loading.wait(timeout=60)


def run_switcher():
    switcher_calling.set()
    api.use_config(second)
    switched.set()


switcher = threading.Thread(target=run_switcher)
switcher.start()
reader.join()
switcher.join()
print(json.dumps([str(config.get_config_path()), config.settings["output_directory"]]))
"""


def test_use_config_during_a_read_only_calls_first_load(tmp_path):
    """#824 review: a read-only call's first settings load, running without
    the operation lock, finished after a concurrent use_config(B) and left
    B's path selected with the first file's settings."""
    first, second = tmp_path / "first.toml", tmp_path / "second.toml"
    first.write_text(
        f"output_directory = {json.dumps(str(tmp_path / 'one'))}\nzz_first_only = 1\n",
        encoding="utf-8",
    )
    second.write_text(f"output_directory = {json.dumps(str(tmp_path / 'two'))}\n", encoding="utf-8")  # fmt: skip
    done = subprocess.run(
        [sys.executable, "-c", _SWITCH_DURING_FIRST_LOAD, str(first), str(second)],
        capture_output=True,
        encoding="utf-8",
        timeout=120,
        cwd=CLI_ROOT,
    )
    assert done.returncode == 0, done.stderr
    path, output_directory = json.loads(done.stdout.splitlines()[-1])
    assert (Path(path), Path(output_directory)) == (
        second.resolve(),
        tmp_path / "two",
    )


def test_use_config_inside_a_scope_selects_the_process_config(tmp_path):
    """#824 review: use_config inside scoped_config (or a read-only call's
    progress callback) changed that scope's settings, which vanished with it,
    not the process's."""
    scoped, scoped_library = _library_config(tmp_path, "scoped")
    chosen, chosen_library = _library_config(tmp_path, "chosen")
    later, later_library = _library_config(tmp_path, "later")
    seen: list[object] = []

    def progress(event: api.ProgressEvent) -> None:
        if event.stage == "start":
            api.use_config(later)
            seen.append(settings.get("reference_library"))

    with api.scoped_config(scoped):
        api.use_config(chosen)
        seen.append(settings.get("reference_library"))
    seen.append(settings.get("reference_library"))
    api.microarray.identify(
        api.MicroarrayIdentifyParams(list_revisions=True), progress=progress
    )
    # The running call keeps the settings it started with.
    assert seen == [str(scoped_library), str(chosen_library), str(chosen_library)]
    assert settings.get("reference_library") == str(later_library)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell script tool")
def test_entering_a_scoped_config_keeps_the_tool_versions_found(tmp_path, monkeypatch):
    """#824 review: entering scoped_config cleared the process's tool caches
    while other calls read them (a KeyError in tools check). A scope with the
    same tool command can reuse its version probe."""
    from wgsextract_cli.core.dependency_checks import get_tool_version

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tool = bin_dir / "samtools"
    tool.write_text('#!/bin/sh\ncat "$(dirname "$0")/version.txt"\n', encoding="utf-8")
    tool.chmod(0o755)
    (bin_dir / "version.txt").write_text("samtools 1.21\n", encoding="utf-8")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    found = get_tool_version("samtools")
    assert found and "1.21" in found
    (bin_dir / "version.txt").write_text("samtools 1.22\n", encoding="utf-8")
    with api.scoped_config(_library_config(tmp_path, "lib")[0]):
        assert get_tool_version("samtools") == found


def _child_context() -> tuple[bool, bool]:
    context = execution_context.current()
    return context.progress is None, context.cancel is None


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_forked_workers_do_not_inherit_the_callers_context():
    import multiprocessing

    with execution_context.bound(progress=lambda event: None, cancel=api.CancelToken()):
        with multiprocessing.get_context("fork").Pool(1) as pool:
            assert pool.apply(_child_context) == (True, True)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX sessions")
def test_interrupted_run_command_stops_its_tool(monkeypatch):
    started: list[subprocess.Popen[str]] = []

    def interrupted(self, *args, **kwargs):
        started.append(self)
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run_command([sys.executable, "-c", "import time; time.sleep(60)"])
    monkeypatch.undo()
    assert started[0].wait(timeout=10) != 0


def test_vcf_snp_on_chrm(fake_data, tmp_path):
    if not shutil.which("bcftools"):
        pytest.skip("bcftools not found in PATH")
    bam, ref = fake_data
    result = api.call.small(
        api.CallSmallParams(
            input=bam, ref=ref, outdir=tmp_path, region="chrM", ploidy="1"
        )
    )
    assert_valid(result)
    vcfs = [o for o in result.outputs if o.path.endswith(".vcf.gz")]
    assert vcfs and Path(vcfs[0].path).exists()
    assert "bcftools" in result.provenance.tools
    assert result.manifest and Path(result.manifest).exists()


def _samtools_view(*args: str) -> list[str]:
    if _pysam is not None:
        if len(args) == 1 and not args[0].startswith("-"):
            with _pysam.AlignmentFile(args[0], "rb", check_sq=False) as bam:
                return [rec.to_string() for rec in bam.fetch(until_eof=True)]
        if len(args) == 2 and args[0] == "-H":
            with _pysam.AlignmentFile(args[1], "rb", check_sq=False) as bam:
                return str(bam.header).splitlines()
    out = subprocess.run(["samtools", "view", *args], capture_output=True, encoding="utf-8")  # fmt: skip
    return out.stdout.splitlines()


def test_bam_merge_takes_its_inputs_as_a_tuple_of_paths(fake_data, tmp_path):
    bam, _ref = fake_data
    pieces = []
    for contig in ("chrM", "chrY"):
        piece = tmp_path / f"{contig}.bam"
        if _pysam is not None:
            with (
                _pysam.AlignmentFile(str(bam), "rb") as src,
                _pysam.AlignmentFile(str(piece), "wb", template=src) as dst,
            ):
                for rec in src.fetch(contig):
                    dst.write(rec)
        else:
            subprocess.run(
                ["samtools", "view", "-b", "-o", str(piece), str(bam), contig],
                check=True,
            )
        pieces.append(str(piece))
    params = api.ReadsMergeParams(inputs=pieces, output="merged.bam", outdir=tmp_path)  # type: ignore[arg-type]
    assert params.inputs == tuple(Path(p) for p in pieces)
    assert api.json_schema(api.ReadsMergeParams)["properties"]["inputs"]["type"] == (
        "array"
    )

    result = api.reads.merge(params)
    assert_valid(result)
    merged = tmp_path / "merged.bam"
    assert [o.role for o in result.outputs if o.path == str(merged)] == [
        "merged_alignment"
    ]
    expected = sum(len(_samtools_view(p)) for p in pieces)
    assert len(_samtools_view(str(merged))) == expected
    assert "SO:coordinate" in _samtools_view("-H", str(merged))[0]


def test_bam_sort_region_and_to_ubam(fake_data, tmp_path):
    bam, ref = fake_data
    sorted_result = api.reads.sort(
        api.ReadsSortParams(input=bam, ref=ref, outdir=tmp_path, region="chrM")
    )
    assert_valid(sorted_result)
    sorted_bam = tmp_path / "fake_sorted.bam"
    contigs = {line.split("\t")[2] for line in _samtools_view(str(sorted_bam))}
    assert contigs == {"chrM"}

    ubam = api.reads.convert(
        api.ReadsConvertParams(
            to="ubam", input=sorted_bam, outdir=tmp_path / "u", sample="S1"
        )
    )
    assert_valid(ubam)
    out = Path(next(o.path for o in ubam.outputs if o.role == "unaligned_bam"))
    records = _samtools_view(str(out))
    assert records and all(line.split("\t")[2] == "*" for line in records)
    with pytest.raises(api.UsageError, match="--input .* or --r1"):
        api.ReadsConvertParams(to="ubam")


def test_qc_vcf_reports_bcftools_stats(fake_data, tmp_path):
    if not shutil.which("bcftools"):
        pytest.skip("bcftools not found in PATH")
    vcf = FAKE_DIR / "fake.vcf.gz"
    # PR #442 review: an unused input (here a missing BAM) was still checked.
    unused = tmp_path / "unused.bam"
    params = api.QcVcfParams(input=unused, vcf_input=vcf, outdir=tmp_path)
    result = api.qc.vcf(params)
    assert_valid(result)
    assert [Path(i.path).name for i in result.inputs] == ["fake.vcf.gz"]
    stats = tmp_path / "fake.vcf.gz.vcfstats.txt"
    assert [o.role for o in result.outputs] == ["vcf_stats"]
    assert result.metrics["records"] > 0
    assert stats.read_text(encoding="utf-8").startswith(
        "# This file was produced by bcftools stats"
    )
    with pytest.raises(api.UsageError, match="--input is required"):
        api.QcVcfParams()


def _vcf_records(vcf: Path, *args: str) -> list[str]:
    if not args and str(vcf).endswith((".gz", ".bgz")):
        import gzip

        with gzip.open(vcf, "rt", encoding="utf-8") as stream:
            return [
                line.rstrip("\r\n")
                for line in stream
                if line and not line.startswith("#")
            ]
    out = subprocess.run(
        ["bcftools", "view", "-H", *args, str(vcf)],
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    return out.stdout.splitlines()


@needs_tools("bcftools", "tabix")
def test_vcf_filter_and_table_read_vcf_input(fake_data, tmp_path):
    vcf = FAKE_DIR / "fake.vcf.gz"
    unused = tmp_path / "unused.bam"
    filtered = api.vcf.filter(
        api.VcfFilterParams(
            input=unused, vcf_input=vcf, region="chr1", expr="QUAL>30", outdir=tmp_path
        )
    )
    assert_valid(filtered)
    assert [Path(i.path).name for i in filtered.inputs] == ["fake.vcf.gz"]
    out = tmp_path / "filtered.vcf.gz"
    expected = _vcf_records(vcf, "-r", "chr1", "-i", "QUAL>30")
    assert expected and _vcf_records(out) == expected

    table = api.vcf.export(
        api.VcfExportParams(input=out, outdir=tmp_path, no_sqlite=True)
    )
    assert_valid(table)
    (row_file,) = [o for o in table.outputs if o.role == "variant_table"]
    assert row_file.metrics["rows"] > 0
    assert not list(tmp_path.glob("*.sqlite"))


def test_vcf_confidence_thresholds_are_two_non_negative_numbers():
    vcf = Path("in.vcf.gz")
    params = api.AnnotateGnomadParams(input=vcf, confidence_depth=[5, 12.5])
    assert params.confidence_depth == (5, 12.5)
    with pytest.raises(api.UsageError, match="takes 2 values"):
        api.AnnotateClinvarParams(input=vcf, confidence_gq=(10,))
    for bad in (-1, float("nan")):
        with pytest.raises(api.UsageError, match="at least 0"):
            api.HealthPgxParams(input=vcf, confidence_depth=(bad, 20))
    # PR #452 review: crossed thresholds failed only after the annotation ran.
    with pytest.raises(api.UsageError, match="LOW <= HIGH"):
        api.AnnotateClinvarParams(input=vcf, confidence_gq=(30, 20))


@needs_tools("bwa", "samblaster", "samtools")
def test_align_then_realign_to_renamed_contigs(tmp_path):
    rng = random.Random(7)
    genome = "".join(rng.choice("ACGT") for _ in range(1_200))
    pairs = 24
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    ref = write_fasta(tmp_path / "a" / "ref.fa", {"one": genome})
    new_ref = write_fasta(tmp_path / "b" / "ref.fa", {"chr1": genome})
    r1, r2 = tmp_path / "s_R1.fastq", tmp_path / "s_R2.fastq"
    write_read_pairs(genome, r1, r2, rng.sample(range(len(genome) - 300), pairs))

    aligned = api.reads.align(
        api.ReadsAlignParams(
            r1=r1,
            r2=r2,
            ref=ref,
            aligner="bwa",
            sample="Ann",
            outdir=tmp_path / "a",
            threads=1,
        )
    )
    assert_valid(aligned)
    assert [(Path(i.path).name, i.role) for i in aligned.inputs] == [
        ("s_R1.fastq", "fastq_r1"),
        ("s_R2.fastq", "fastq_r2"),
    ]
    bam = _output(aligned, "alignment")
    assert bam == tmp_path / "a" / "s_aligned.bam"
    assert "\tSM:Ann" in "".join(_samtools_view("-H", str(bam)))
    assert len(_samtools_view(str(bam))) == 2 * pairs

    params = api.ReadsRealignParams(
        input=bam,
        ref=new_ref,
        aligner="bwa",
        outdir=tmp_path / "b",
        no_preflight=True,
        threads=1,
    )
    realigned = api.reads.realign(params)
    assert_valid(realigned)
    out = _output(realigned, "alignment")
    assert out == tmp_path / "b" / "s_aligned_aligned.bam"
    records = [line.split("\t") for line in _samtools_view(str(out))]
    assert len(records) == 2 * pairs and {r[2] for r in records} == {"chr1"}
    assert _output(realigned, "step_journal").is_file()

    # A dry run of a finished realign changes nothing.
    before = out.stat().st_mtime_ns
    dry = api.reads.realign(dataclasses.replace(params, dry_run=True))
    assert dry.status == "ok" and out.stat().st_mtime_ns == before


def test_analyze_batch_gen_then_a_quiet_dry_run_of_the_batch(
    fake_data, tmp_path, capfd, monkeypatch
):
    _bam, ref = fake_data
    scan = tmp_path / "scan"
    scan.mkdir()
    for name, copy in (("fake.cram", "ann.cram"), ("fake.vcf.gz", "ann_snp.vcf.gz")):
        for suffix in ("", ".crai" if name.endswith("cram") else ".tbi"):
            shutil.copy(FAKE_DIR / f"{name}{suffix}", scan / f"{copy}{suffix}")
    batch = tmp_path / "batch.csv"

    made = api.workflow.batch(api.WorkflowBatchParams(directory=scan, output=batch))
    assert _output(made, "batch_file") == batch and made.metrics["samples"] == 1
    params = api.WorkflowRunParams(
        batch=batch, ref=ref, outdir=tmp_path / "out", dry_run=True
    )
    result = api.workflow.run(params)

    assert_valid(result)
    assert (result.metrics["samples"], result.metrics["failed_samples"]) == (1, 0)
    assert not list((tmp_path / "out" / "ann").iterdir())  # a dry run saves nothing
    # The workflow's stage lines aren't printed on the API caller's stdout.
    assert capfd.readouterr().out == ""
    # PR #463 review: with no stdout at all (pythonw) it failed on the first.
    monkeypatch.setattr(sys, "stdout", None)
    assert api.workflow.run(params).status == "ok"


def test_analyze_rejects_crossed_config_thresholds_before_any_work(
    fake_data, tmp_path, monkeypatch
):
    # PR #463 review: Params built before config.toml set crossed thresholds
    # were caught only after the workflow's expensive steps.
    _bam, ref = fake_data
    params = api.WorkflowRunParams(
        vcf_inputs=(FAKE_DIR / "fake.vcf.gz",), ref=ref, outdir=tmp_path / "out"
    )
    monkeypatch.setitem(settings, "confidence_min_depth", 30)
    monkeypatch.setitem(settings, "confidence_high_depth", 20)
    with pytest.raises(api.CommandFailed, match="depth 30/20") as failed:
        api.workflow.run(params)
    assert failed.value.result.exit_code == 2  # a usage error
    assert not (tmp_path / "out" / "analyze.steps.json").exists()  # no step ran


def _output(result: api.Result, role: str) -> Path:
    return Path(next(o.path for o in result.outputs if o.role == role))


def test_each_force_step_is_checked():
    with pytest.raises(api.UsageError, match="--force-step must be one of .*'sort'"):
        api.ReadsRealignParams(input=Path("x.bam"), force_steps=("align", "sort"))


def test_align_without_reads_is_refused_before_it_runs():
    # PR #445 review: a server job without r1 was accepted and then failed late.
    with pytest.raises(api.UsageError, match="--r1 is required"):
        api.ReadsAlignParams(ref=Path("ref.fa"))


def test_2606_api_lazy_exports_match_public_stub_and_stay_lazy() -> None:
    from wgsextract_cli.api import _public

    expected = sorted(_public._exported_names())
    assert api.__all__ == expected
    assert sorted(api._LAZY_EXPORTS) == expected
    for name in expected:
        assert getattr(api, name) is getattr(_public, name)
    probe = (
        "import sys; "
        "from wgsextract_cli.api import Result; "
        "assert 'wgsextract_cli.api._public' not in sys.modules; "
        "assert 'wgsextract_cli.api.reads' not in sys.modules; "
        "assert Result is not None"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(api.__file__).resolve().parents[2])
    subprocess.run([sys.executable, "-c", probe], check=True, env=env)


def assert_valid(result: api.Result) -> None:
    document = json.loads(json.dumps(result.to_dict()))
    errors = sorted(VALIDATOR.iter_errors(document), key=lambda e: list(e.path))
    assert not errors, "\n".join(f"{list(e.path)}: {e.message}" for e in errors)


def test_m28_empty_ancestry_inputs():
    with pytest.raises(api.UsageError, match="at least one input"):
        api.AncestryRelateParams(inputs=())


def test_m28_impute_probability_range():
    with pytest.raises(api.UsageError, match="min-gp"):
        api.CallImputeParams(vcf_input=Path("kit.vcf"), min_gp=1.1)


def test_m28_report_selectors_exclusive():
    with pytest.raises(api.UsageError, match="--run"):
        api.ReportIssueParams(run=Path("run.log"), last_failed=True)


def test_m28_list_threshold_minimum():
    with pytest.raises(api.UsageError, match="at least 0"):
        api.AnnotateClinvarParams(input=Path("kit.vcf"), confidence_depth=[-2, -1])


def test_m28_config_error_returns_result(tmp_path, monkeypatch):
    params = api.WorkflowRunParams(vcf_inputs=(tmp_path / "kit.vcf",))
    monkeypatch.setitem(settings, "output_directory", str(tmp_path / "out"))
    monkeypatch.setitem(settings, "confidence_min_depth", 30)
    monkeypatch.setitem(settings, "confidence_high_depth", 20)
    result = api.workflow.run(params, check=False)
    assert result.exit_code == 2
