"""Parity and isolation regressions for tests/fakes/in_process_dv.py and helpers."""

import gzip
import io
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fake_tool_launchers import (
    HOST_IS_WINDOWS,
    expose_tool_fakes,
    python_tool,
    require_bare_name_fakes,
)
from tests.fakes.deepvariant import FakeDeepVariant
from tests.fakes.docker import FakeDocker
from tests.fakes.gpu import fake_nvidia_smi, set_gpus
from tests.fakes.in_process_dv import (
    enable_in_process_dv,
    real_dv_subprocess,
    uses_in_process_dv,
)
from tests.htslib_helpers import require_runnable, snp_sample, vcf_calls
from tests.test_deepvariant import (
    call,
)
from tests.test_deepvariant import (
    dv as dv,
)
from tests.test_deepvariant import (
    fake_pixi as fake_pixi,
)
from tests.test_deepvariant import (
    linux_native as linux_native,
)
from tests.test_deepvariant import (
    linux_x86 as linux_x86,
)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.commands.call import deepvariant
from wgsextract_cli.core import (
    containers,
    dependency_checks,
    parabricks,
    process_registry,
    windows_arm64,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.run_log import tool_hook
from wgsextract_cli.core.utils import (
    ToolExecutionError,
    WGSExtractError,
    popen,
    run_command,
)

# Opt out of automatic in-process DV in the shared dv fixture so parity tests
# can compare the real subprocess fakes against enable_in_process_dv().
IN_PROCESS_DV = False


def test_in_process_dv_matches_subprocess_fakes(
    dv: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-process DV/Docker fakes match real fakes/docker.py and deepvariant.py
    on outputs, provenance recording, docker/DV logs, and error behaviour."""

    def run_once(label: str) -> dict[str, Any]:
        # Both runs start like a fresh process: clear_tool_caches keeps the
        # persistent tool-version cache, so give each run its own empty one.
        monkeypatch.setitem(settings, "state_directory", str(dv.tmp / f"state-{label}"))
        clear_tool_caches()
        dv.docker.clear()
        dv.deepvariant.clear()
        dv.deepvariant.fail(None)
        out = dv.tmp / f"parity-{label}"
        recorded: list[list[str]] = []
        result = api.call.small(
            api.CallSmallParams(
                caller="deepvariant",
                input=Path(dv.sample.bam),
                ref=Path(dv.sample.ref),
                outdir=out,
                threads=2,
            )
        )
        with tool_hook(lambda cmd: recorded.append(list(cmd))):
            unmounted = str(dv.tmp / "not-mounted" / "reads.bam")
            with pytest.raises(ToolExecutionError) as container_err:
                containers.run_container(
                    deepvariant.DEFAULT_IMAGE,
                    [
                        "/opt/deepvariant/bin/run_deepvariant",
                        "--dry_run=true",
                        f"--reads={unmounted}",
                    ],
                    [dv.sample.bam],
                )
            dv.deepvariant.fail("call_variants")
            with pytest.raises(WGSExtractError) as stage_err:
                call(dv, out=dv.tmp / f"fail-{label}", threads="2")
            dv.deepvariant.fail(None)
        assert result.manifest is not None
        manifest = json.loads(Path(result.manifest).read_text(encoding="utf-8"))
        return {
            "calls": vcf_calls(out / "s_snp.indel.deepvariant.vcf.gz"),
            "provenance_tools": sorted(manifest["provenance"]["tools"]),
            "docker_hook_subcmds": [
                (Path(c[0]).name, c[1])
                for c in recorded
                if Path(c[0]).name == "docker" and len(c) > 1
            ],
            "docker_cmds": [r["cmd"] for r in dv.docker.runs(None)],
            "dv_tools": [r["tool"] for r in dv.deepvariant.runs(None)],
            "container_exc_type": type(container_err.value),
            "container_returncode": container_err.value.returncode,
            "container_message": str(container_err.value),
            "stage_exc_type": type(stage_err.value),
            "stage_cause_type": type(stage_err.value.__cause__),
            "stage_cause_returncode": (
                stage_err.value.__cause__.returncode
                if isinstance(stage_err.value.__cause__, ToolExecutionError)
                else None
            ),
            "stage_message": str(stage_err.value),
        }

    subprocess_run = run_once("subprocess")
    enable_in_process_dv(monkeypatch, dv.docker, dv.deepvariant, force=True)
    in_process_run = run_once("in-process")

    assert in_process_run["calls"] == subprocess_run["calls"]
    assert in_process_run["provenance_tools"] == subprocess_run["provenance_tools"]
    assert "docker" in in_process_run["provenance_tools"]
    assert (
        in_process_run["docker_hook_subcmds"] == subprocess_run["docker_hook_subcmds"]
    )
    assert ("docker", "run") in in_process_run["docker_hook_subcmds"]
    assert ("docker", "events") in in_process_run["docker_hook_subcmds"]
    assert [c for c in in_process_run["docker_cmds"] if c != "events"] == [
        c for c in subprocess_run["docker_cmds"] if c != "events"
    ]
    assert in_process_run["docker_cmds"].count("events") >= 1
    assert in_process_run["dv_tools"] == subprocess_run["dv_tools"]
    assert in_process_run["container_exc_type"] is subprocess_run["container_exc_type"]
    assert (
        in_process_run["container_returncode"] == subprocess_run["container_returncode"]
    )
    assert in_process_run["container_message"] == subprocess_run["container_message"]
    assert "not mounted in the container" in in_process_run["container_message"]
    assert in_process_run["stage_exc_type"] is subprocess_run["stage_exc_type"]
    assert in_process_run["stage_cause_type"] is subprocess_run["stage_cause_type"]
    assert (
        in_process_run["stage_cause_returncode"]
        == subprocess_run["stage_cause_returncode"]
        == 137
    )
    for msg in (in_process_run["stage_message"], subprocess_run["stage_message"]):
        assert msg.startswith("DeepVariant failed: docker failed (exit 137):")
        assert msg.endswith(
            ".deepvariant.work; rerun the same command to resume from them."
        )


def test_in_process_wgse_dv_and_nvidia_smi_match_subprocess_fakes(
    linux_native: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-process wgse-deepvariant and nvidia-smi match the subprocess fakes
    on calls, gVCF output, logs, GPU queries, and stage failures."""

    def run_once(label: str) -> dict[str, Any]:
        clear_tool_caches()
        linux_native.docker.clear()
        linux_native.deepvariant.clear()
        linux_native.deepvariant.fail(None)
        set_gpus(linux_native.gpus, (24_576, 1_024), None)
        gpus = parabricks.gpu_memory()
        driver = parabricks.gpu_driver_version()
        set_gpus(linux_native.gpus, error="driver offline")
        failed_gpus = parabricks.gpu_memory()
        set_gpus(linux_native.gpus, (24_576, 0))
        out = linux_native.tmp / f"native-parity-{label}"
        result = api.call.small(
            api.CallSmallParams(
                caller="deepvariant",
                input=Path(linux_native.sample.bam),
                ref=Path(linux_native.sample.ref),
                outdir=out,
                threads=2,
                gpu=True,
                region="chr1:900-1100",
                reference_evidence="gvcf",
            )
        )
        linux_native.deepvariant.fail("call_variants")
        with pytest.raises(WGSExtractError) as stage_err:
            call(linux_native, "--gpu", out=linux_native.tmp / f"native-fail-{label}")
        linux_native.deepvariant.fail(None)
        assert result.manifest is not None
        manifest = json.loads(Path(result.manifest).read_text(encoding="utf-8"))
        return {
            "calls": vcf_calls(out / "s_snp.indel.deepvariant.vcf.gz"),
            "gvcf_exists": (out / "s_snp.indel.deepvariant.g.vcf.gz").is_file(),
            "gvcf_tbi_exists": (out / "s_snp.indel.deepvariant.g.vcf.gz.tbi").is_file(),
            "provenance_tools": sorted(manifest["provenance"]["tools"]),
            "dv_tools": [r["tool"] for r in linux_native.deepvariant.runs(None)],
            "gpus": [(g.index, g.total_bytes, g.free_bytes) for g in gpus],
            "driver": driver,
            "failed_gpus": failed_gpus,
            "stage_exc_type": type(stage_err.value),
            "stage_cause_returncode": (
                stage_err.value.__cause__.returncode
                if isinstance(stage_err.value.__cause__, ToolExecutionError)
                else None
            ),
        }

    subprocess_run = run_once("subprocess")
    enable_in_process_dv(
        monkeypatch, linux_native.docker, linux_native.deepvariant, force=True
    )
    in_process_run = run_once("in-process")

    assert in_process_run == subprocess_run
    assert in_process_run["gvcf_exists"] and in_process_run["gvcf_tbi_exists"]
    assert "wgse-deepvariant call_variants" in in_process_run["dv_tools"]
    assert in_process_run["stage_cause_returncode"] == 137


def test_in_process_dv_cwd_bed_and_env_propagation_match_subprocess_fakes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-process postprocess_variants resolves relative extensionless BEDs
    under cwd and forwards the child env (e.g. TMPDIR) to every
    samtools/bcftools child."""
    require_bare_name_fakes()
    require_runnable("samtools", "bcftools", "tabix")
    # These run DeepVariant directly, without the caller's _dv_env() cleanup.
    monkeypatch.delenv("PYTHONPATH", raising=False)
    real_samtools = get_tool_path("samtools")
    real_bcftools = get_tool_path("bcftools")
    assert real_samtools and real_bcftools

    env_log = tmp_path / "child_env.jsonl"
    wrapper_bin = tmp_path / "wrapped-tools"

    def wrap_tool(name: str, target: str) -> str:
        script = (
            "import json, os, sys\n"
            f"line = json.dumps({{'tool': {name!r}, 'subcmd': sys.argv[1:3], "
            "'tmpdir': os.environ.get('TMPDIR')}) + '\\n'\n"
            f"fd = os.open({str(env_log)!r}, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)\n"
            "try:\n"
            "    os.write(fd, line.encode('utf-8'))\n"
            "finally:\n"
            "    os.close(fd)\n"
            f"os.execv({target!r}, [{target!r}, *sys.argv[1:]])\n"
        )
        return str(python_tool(wrapper_bin, name, script))

    wrapped_samtools = wrap_tool("samtools", real_samtools)
    wrapped_bcftools = wrap_tool("bcftools", real_bcftools)

    sample = snp_sample(tmp_path / "reads")
    fake = FakeDeepVariant(tmp_path / "deepvariant", wrapped_samtools, wrapped_bcftools)
    docker = FakeDocker(tmp_path / "docker" / "bin", fake.bin)
    docker.add_image(deepvariant.DEFAULT_IMAGE)
    monkeypatch.setenv(
        "PATH",
        f"{docker.root.parent / 'bin'}{os.pathsep}{fake.native_bin}"
        f"{os.pathsep}{os.environ['PATH']}",
    )

    parent_tmp = tmp_path / "parent-tmp"
    child_tmp = tmp_path / "child-tmp"
    parent_tmp.mkdir()
    child_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(parent_tmp))
    child_env = {**os.environ, "TMPDIR": str(child_tmp)}

    def read_env_log() -> list[tuple[str, tuple[str, ...], str | None]]:
        entries = [
            json.loads(line)
            for line in env_log.read_text(encoding="utf-8").splitlines()
        ]
        return sorted((e["tool"], tuple(e["subcmd"]), e["tmpdir"]) for e in entries)

    def gvcf_records(path: Path) -> list[str]:
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            return [line for line in stream if not line.startswith("#")]

    def run_once(label: str) -> dict[str, Any]:
        env_log.unlink(missing_ok=True)
        workdir = tmp_path / f"work-{label}"
        workdir.mkdir()
        (workdir / "targets").write_text("chr1\t900\t1100\n", encoding="utf-8")
        (workdir / "cvo.tfrecord").write_text(
            json.dumps({"ref": sample.ref, "reads": sample.bam, "regions": "targets"}),
            encoding="utf-8",
        )
        (workdir / ".cvo.tfrecord.wgse-count").touch()
        (workdir / "gvcf.tfrecord-00000-of-00001.gz").write_text("", encoding="utf-8")

        run_command(
            [
                str(fake.native_bin / "wgse-deepvariant"),
                "postprocess_variants",
                "--infile=cvo.tfrecord",
                f"--ref={sample.ref}",
                "--output_vcf_outfile=native.vcf.gz",
                "--gvcf_outfile=native.g.vcf.gz",
            ],
            cwd=workdir,
            env=child_env,
        )
        native_log = read_env_log()

        env_log.unlink(missing_ok=True)
        uid_gid = (
            ["-u", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []
        )
        run_command(
            [
                "docker",
                "run",
                "--rm",
                *uid_gid,
                "-w",
                str(workdir),
                "-e",
                f"TMPDIR={child_tmp}",
                "-v",
                f"{tmp_path}:{tmp_path}",
                "--entrypoint",
                "/opt/deepvariant/bin/postprocess_variants",
                deepvariant.DEFAULT_IMAGE,
                f"--ref={sample.ref}",
                "--infile=cvo.tfrecord",
                "--outfile=docker.vcf.gz",
                "--nonvariant_site_tfrecord_path=gvcf.tfrecord@1.gz",
                "--gvcf_outfile=docker.g.vcf.gz",
            ],
        )
        docker_log = read_env_log()
        return {
            "native_calls": vcf_calls(workdir / "native.vcf.gz"),
            "native_bed": (workdir / "native.vcf.gz.bed").read_text(encoding="utf-8"),
            "native_gvcf": gvcf_records(workdir / "native.g.vcf.gz"),
            "native_gvcf_tbi": (workdir / "native.g.vcf.gz.tbi").is_file(),
            "native_child_env": native_log,
            "docker_calls": vcf_calls(workdir / "docker.vcf.gz"),
            "docker_bed": (workdir / "docker.vcf.gz.bed").read_text(encoding="utf-8"),
            "docker_gvcf": gvcf_records(workdir / "docker.g.vcf.gz"),
            "docker_gvcf_tbi": (workdir / "docker.g.vcf.gz.tbi").is_file(),
            "docker_child_env": docker_log,
        }

    subprocess_run = run_once("subprocess")
    enable_in_process_dv(monkeypatch, docker, fake, force=True)
    in_process_run = run_once("in-process")

    assert in_process_run == subprocess_run
    assert in_process_run["native_bed"] == "chr1\t900\t1100\n"
    assert in_process_run["docker_bed"] == "chr1\t900\t1100\n"
    assert [pos for _, pos, *_ in in_process_run["native_calls"]] == ["1000"]
    assert [pos for _, pos, *_ in in_process_run["docker_calls"]] == ["1000"]
    assert in_process_run["native_gvcf"]
    assert in_process_run["native_gvcf_tbi"] and in_process_run["docker_gvcf_tbi"]
    for key in ("native_child_env", "docker_child_env"):
        entries = in_process_run[key]
        calls_seen = [(tool, subcmd) for tool, subcmd, _ in entries]
        assert ("samtools", ("depth", "-aa")) in calls_seen
        assert ("bcftools", ("view", "-h")) in calls_seen
        assert ("bcftools", ("view", "-H")) in calls_seen
        assert ("bcftools", ("sort", "-Oz")) in calls_seen
        assert ("bcftools", ("index", "-t")) in calls_seen
        assert all(tmpdir == str(child_tmp) for _, _, tmpdir in entries)


def test_in_process_dv_child_failure_matches_subprocess_fakes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failing child commands (e.g. bcftools call) translate into exit-1 fake
    process results with captured stderr so production ToolExecutionError and
    stderr-tail handling match real subprocess fakes."""
    require_bare_name_fakes()
    require_runnable("samtools", "bcftools", "tabix")
    # These run DeepVariant directly, without the caller's _dv_env() cleanup.
    monkeypatch.delenv("PYTHONPATH", raising=False)
    real_samtools = get_tool_path("samtools")
    real_bcftools = get_tool_path("bcftools")
    assert real_samtools and real_bcftools

    fail_subcmd = tmp_path / "fail_subcmd.txt"
    wrapper_bin = tmp_path / "failing-tools"
    bcftools_wrapper = str(
        python_tool(
            wrapper_bin,
            "bcftools",
            "import os, pathlib, sys\n"
            f"target = pathlib.Path({str(fail_subcmd)!r}).read_text(encoding='utf-8').strip()\n"
            "if len(sys.argv) > 1 and sys.argv[1] == target:\n"
            "    sys.stderr.write(f'bcftools {target}: synthetic child failure\\n')\n"
            "    sys.exit(2)\n"
            f"os.execv({real_bcftools!r}, [{real_bcftools!r}, *sys.argv[1:]])\n",
        )
    )

    sample = snp_sample(tmp_path / "reads")
    fake = FakeDeepVariant(tmp_path / "deepvariant", real_samtools, bcftools_wrapper)
    docker = FakeDocker(tmp_path / "docker" / "bin", fake.bin)
    docker.add_image(deepvariant.DEFAULT_IMAGE)
    monkeypatch.setenv(
        "PATH",
        f"{docker.root.parent / 'bin'}{os.pathsep}{fake.native_bin}"
        f"{os.pathsep}{os.environ['PATH']}",
    )

    uid_gid = ["-u", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []

    def run_once(label: str, subcmd: str) -> dict[str, Any]:
        fail_subcmd.write_text(subcmd, encoding="utf-8")
        workdir = tmp_path / f"fail-{subcmd}-{label}"
        workdir.mkdir()
        (workdir / "cvo.tfrecord").write_text(
            json.dumps({"ref": sample.ref, "reads": sample.bam, "regions": None}),
            encoding="utf-8",
        )
        (workdir / ".cvo.tfrecord.wgse-count").touch()
        with pytest.raises(ToolExecutionError) as native_err:
            run_command(
                [
                    str(fake.native_bin / "wgse-deepvariant"),
                    "postprocess_variants",
                    "--infile=cvo.tfrecord",
                    f"--ref={sample.ref}",
                    "--output_vcf_outfile=native.vcf.gz",
                ],
                cwd=workdir,
            )
        with pytest.raises(ToolExecutionError) as docker_err:
            run_command(
                [
                    "docker",
                    "run",
                    "--rm",
                    *uid_gid,
                    "-w",
                    str(workdir),
                    "-v",
                    f"{tmp_path}:{tmp_path}",
                    "--entrypoint",
                    "/opt/deepvariant/bin/postprocess_variants",
                    deepvariant.DEFAULT_IMAGE,
                    f"--ref={sample.ref}",
                    "--infile=cvo.tfrecord",
                    "--outfile=docker.vcf.gz",
                ],
            )
        return {
            "native_exc_type": type(native_err.value),
            "native_returncode": native_err.value.returncode,
            "native_stderr": str(native_err.value.stderr or ""),
            "native_message": str(native_err.value),
            "docker_exc_type": type(docker_err.value),
            "docker_returncode": docker_err.value.returncode,
            "docker_stderr": str(docker_err.value.stderr or ""),
            "docker_message": str(docker_err.value),
        }

    subprocess_results = {
        subcmd: run_once("subprocess", subcmd) for subcmd in ("call", "mpileup")
    }
    enable_in_process_dv(monkeypatch, docker, fake, force=True)
    in_process_results = {
        subcmd: run_once("in-process", subcmd) for subcmd in ("call", "mpileup")
    }

    for subcmd in ("call", "mpileup"):
        sub = subprocess_results[subcmd]
        inp = in_process_results[subcmd]
        expected_diag = f"bcftools {subcmd}: synthetic child failure"
        assert inp["native_exc_type"] is sub["native_exc_type"] is ToolExecutionError
        assert inp["docker_exc_type"] is sub["docker_exc_type"] is ToolExecutionError
        assert inp["native_returncode"] == sub["native_returncode"] == 1
        assert inp["docker_returncode"] == sub["docker_returncode"] == 1
        for run in (sub, inp):
            assert expected_diag in run["native_stderr"]
            assert run["native_message"].startswith("wgse-deepvariant failed (exit 1):")
            assert expected_diag in run["docker_stderr"]
            assert run["docker_message"].startswith("docker failed (exit 1):")
        for kind in ("native", "docker"):
            assert "CalledProcessError" in sub[f"{kind}_message"]
            assert expected_diag in inp[f"{kind}_message"]
            # The in-process pipeline reports both stages, including a producer
            # failure caused by the consumer exiting. The injected stage exits 2.
            assert f"{subcmd} exit 2: [" in inp[f"{kind}_message"]
            for stage in ("mpileup", "call"):
                assert re.search(rf"(?m)^{stage} exit -?\d+: \[", inp[f"{kind}_stderr"])


def test_real_dv_subprocess_opts_single_test_out_of_interception() -> None:
    """@real_dv_subprocess opts one test out of in-process DV without affecting
    sibling tests in the same module."""
    from tests.test_deepvariant_native import (
        test_wgse_deepvariant_calls_a_selection_too_big_for_a_command_line_647,
    )

    @real_dv_subprocess
    def opted_out() -> None:
        pass

    def default_test() -> None:
        pass

    enabled_module = SimpleNamespace(IN_PROCESS_DV=True)
    default_module = SimpleNamespace()
    disabled_module = SimpleNamespace(IN_PROCESS_DV=False)

    assert not uses_in_process_dv(SimpleNamespace(obj=opted_out, module=enabled_module))
    assert not uses_in_process_dv(SimpleNamespace(obj=opted_out, module=default_module))
    assert uses_in_process_dv(SimpleNamespace(obj=default_test, module=enabled_module))
    assert uses_in_process_dv(SimpleNamespace(obj=default_test, module=default_module))
    assert not uses_in_process_dv(
        SimpleNamespace(obj=default_test, module=disabled_module)
    )
    assert not uses_in_process_dv(
        SimpleNamespace(
            obj=test_wgse_deepvariant_calls_a_selection_too_big_for_a_command_line_647,
            module=default_module,
        )
    )


@pytest.mark.parametrize(
    "command",
    [
        ["/opt/typo/run_deepvariant", "--dry_run=true"],
        [
            "/bin/bash",
            "-c",
            "time /opt/typo/call_variants --outfile out --examples in@1.gz --checkpoint m",
        ],
        [
            "/bin/bash",
            "-c",
            "time seq 0 0 | parallel -q --halt 2 /opt/typo/make_examples --task {}",
        ],
        [
            "/bin/bash",
            "-c",
            "time seq 0 0 | /opt/typo/parallel -q --halt 2 /opt/deepvariant/bin/make_examples --task {}",
        ],
    ],
    ids=["direct-typo", "shell-typo", "parallel-tool-typo", "parallel-bin-typo"],
)
def test_in_process_dv_rejects_typo_executable_paths(
    dv: Any, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    """Unsupported executable paths fall back to FakeDocker subprocess and fail."""
    enable_in_process_dv(monkeypatch, dv.docker, dv.deepvariant, force=True)
    dv.deepvariant.clear()
    with pytest.raises(ToolExecutionError):
        containers.run_container(deepvariant.DEFAULT_IMAGE, command, [])
    assert dv.deepvariant.runs() == []


def test_in_process_dv_discards_devnull_output(
    dv: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Intercepted FakeDocker commands discard output when stdout/stderr is DEVNULL."""
    enable_in_process_dv(monkeypatch, dv.docker, dv.deepvariant, force=True)
    info = run_command(
        ["docker", "info", "--format", "{{.Architecture}}"],
        stdout=subprocess.DEVNULL,
    )
    assert info.returncode == 0
    helpfull = run_command(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "/opt/deepvariant/bin/postprocess_variants",
            deepvariant.DEFAULT_IMAGE,
            "--helpfull",
        ],
        stdout=subprocess.DEVNULL,
    )
    assert helpfull.returncode == 0
    proc = popen(
        ["docker", "image", "inspect", "missing:tag"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert proc.wait() == 1


def test_in_process_dv_delivers_to_wrapped_text_and_binary_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-process stdout/stderr delivery matches real subprocess behaviour for
    tempfile wrappers (Windows TemporaryFile is _TemporaryFileWrapper) as well
    as SpooledTemporaryFile and in-memory streams, regardless of text=."""
    bindir = tmp_path / "bin"
    docker = FakeDocker(bindir, tmp_path / "image")
    gpus = tmp_path / "gpus.json"
    fake_nvidia_smi(bindir, gpus)
    set_gpus(gpus, (24_576, 0))
    expose_tool_fakes(monkeypatch, bindir, "docker", "nvidia-smi")

    def unexpected_spawn(*args, **kwargs):
        pytest.fail("stream-delivery test escaped the in-process stand-in")

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", unexpected_spawn)
    # Native Windows ARM64 refuses Docker; stream delivery doesn't depend on it.
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: None)
    enable_in_process_dv(monkeypatch, docker, force=True)

    for text_flag in (False, True):
        with (
            tempfile.NamedTemporaryFile(
                mode="w+t", encoding="utf-8", errors="replace"
            ) as out_text,
            tempfile.NamedTemporaryFile(
                mode="w+t", encoding="utf-8", errors="replace"
            ) as err_text,
        ):
            assert (
                process_registry.proc_registry.spawn(
                    "stream-delivery",
                    ["docker", "info", "--format", "{{.Architecture}}"],
                    stdout=out_text,
                    text=text_flag,
                ).wait()
                == 0
            )
            assert (
                process_registry.proc_registry.spawn(
                    "stream-delivery",
                    ["docker", "image", "inspect", "missing:tag"],
                    stderr=err_text,
                    text=text_flag,
                ).wait()
                == 1
            )
            out_text.seek(0)
            err_text.seek(0)
            assert out_text.read().strip() == "x86_64"
            assert "No such image: missing:tag" in err_text.read()

        with (
            tempfile.NamedTemporaryFile(mode="w+b") as out_bin,
            tempfile.NamedTemporaryFile(mode="w+b") as err_bin,
        ):
            assert (
                process_registry.proc_registry.spawn(
                    "stream-delivery",
                    ["docker", "info", "--format", "{{.Architecture}}"],
                    stdout=out_bin,
                    text=text_flag,
                ).wait()
                == 0
            )
            assert (
                process_registry.proc_registry.spawn(
                    "stream-delivery",
                    ["docker", "image", "inspect", "missing:tag"],
                    stderr=err_bin,
                    text=text_flag,
                ).wait()
                == 1
            )
            out_bin.seek(0)
            err_bin.seek(0)
            assert out_bin.read().decode("utf-8").strip() == "x86_64"
            assert "No such image: missing:tag" in err_bin.read().decode("utf-8")

        with (
            tempfile.SpooledTemporaryFile(mode="w+t", encoding="utf-8") as spooled_text,
            tempfile.SpooledTemporaryFile(mode="w+b") as spooled_bin,
        ):
            assert (
                process_registry.proc_registry.spawn(
                    "stream-delivery",
                    ["docker", "info", "--format", "{{.Architecture}}"],
                    stdout=spooled_text,
                    text=text_flag,
                ).wait()
                == 0
            )
            assert (
                process_registry.proc_registry.spawn(
                    "stream-delivery",
                    ["docker", "info", "--format", "{{.Architecture}}"],
                    stdout=spooled_bin,
                    text=text_flag,
                ).wait()
                == 0
            )
            spooled_text.seek(0)
            spooled_bin.seek(0)
            assert spooled_text.read().strip() == "x86_64"
            assert spooled_bin.read().decode("utf-8").strip() == "x86_64"

        text_buf = io.StringIO()
        bin_buf = io.BytesIO()
        assert (
            popen(
                ["docker", "info", "--format", "{{.Architecture}}"],
                stdout=text_buf,
                text=text_flag,
            ).wait()
            == 0
        )
        assert (
            popen(
                ["docker", "info", "--format", "{{.Architecture}}"],
                stdout=bin_buf,
                text=text_flag,
            ).wait()
            == 0
        )
        assert text_buf.getvalue().strip() == "x86_64"
        assert bin_buf.getvalue().decode("utf-8").strip() == "x86_64"

    # Simulate Windows where tempfile.TemporaryFile returns _TemporaryFileWrapper.
    monkeypatch.setattr(
        process_registry.tempfile, "TemporaryFile", tempfile.NamedTemporaryFile
    )
    ok = process_registry.run_captured(
        [
            "nvidia-smi",
            "--query-gpu=index,name,memory.total,memory.free",
            "--format=csv,noheader,nounits",
        ],
        timeout=5.0,
    )
    assert ok.returncode == 0
    assert "NVIDIA GeForce RTX 3090" in ok.stdout

    set_gpus(gpus, error="NVIDIA-SMI couldn't communicate with the driver")
    broken = process_registry.run_captured(
        [
            "nvidia-smi",
            "--query-gpu=index,name,memory.total,memory.free",
            "--format=csv,noheader,nounits",
        ],
        timeout=5.0,
    )
    assert broken.returncode == 1
    assert "NVIDIA-SMI couldn't communicate with the driver" in broken.stderr

    info = process_registry.run_captured(
        ["docker", "info", "--format", "{{json .Runtimes}}"],
        timeout=5.0,
    )
    assert info.returncode == 0
    assert "runc" in info.stdout


def test_snp_sample_cram_cache_preserves_per_sample_ur(tmp_path: Path) -> None:
    """Cached CRAM headers keep each sample's own reference UR."""
    require_runnable("samtools")
    samtools = get_tool_path("samtools")
    assert samtools is not None
    first = snp_sample(tmp_path / "first")
    second = snp_sample(tmp_path / "second")
    for sample in (first, second):
        header = run_command(
            [samtools, "view", "-H", sample.cram], capture_output=True
        ).stdout
        sq_lines = [line for line in header.splitlines() if line.startswith("@SQ\t")]
        assert sq_lines
        assert any(f"UR:{sample.ref}" in line for line in sq_lines)
        assert not any(
            f"UR:{first.ref}" in line for line in sq_lines if sample is second
        )


def test_tool_version_cache_matches_production_semantics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reuse_tool_versions: None,
) -> None:
    """Unified tool version cache mirrors production gating, errors, and keys."""
    import platform

    calls_log = tmp_path / "calls.log"
    bindir = tmp_path / "bin"

    def probe_count() -> int:
        if not calls_log.exists():
            return 0
        return len(calls_log.read_text(encoding="utf-8").splitlines())

    def write_fake(body: str, *, suffix: str = "") -> Path:
        script = (
            "import pathlib, sys\n"
            f"with pathlib.Path({str(calls_log)!r}).open('a', encoding='utf-8') as f:\n"
            "    f.write('call\\n')\n"
            f"{body}\n"
        )
        launcher = python_tool(bindir, "samtools", script)
        if HOST_IS_WINDOWS and suffix:
            launcher.write_bytes(
                launcher.read_bytes() + f"@rem {suffix}\r\n".encode("ascii")
            )
        return launcher

    path_result: list[str | None] = [None]
    monkeypatch.setattr(dependency_checks, "get_tool_path", lambda _t: path_result[0])
    monkeypatch.setattr(
        dependency_checks, "assert_native_windows_command", lambda _cmd: None
    )
    monkeypatch.setattr(
        dependency_checks, "unsupported_windows_arm64_tool", lambda _t: None
    )
    monkeypatch.setattr(dependency_checks, "tool_unsupported_reason", lambda _t: None)

    assert dependency_checks.get_tool_version("samtools") is None
    assert probe_count() == 0

    failing = write_fake("print('missing lib', file=sys.stderr)\nsys.exit(127)")
    path_result[0] = str(failing)
    assert dependency_checks.get_tool_version("samtools") == "Error: missing lib"
    assert dependency_checks.get_tool_version("samtools") == "Error: missing lib"
    assert probe_count() == 2

    v1 = write_fake(
        "print('samtools 1.21')\nprint('Using htslib 1.21')", suffix="v1-banner"
    )
    path_result[0] = str(v1)
    assert dependency_checks.get_tool_version("samtools") == "samtools 1.21"
    clear_tool_caches()
    assert dependency_checks.get_tool_version("samtools") == "samtools 1.21"
    assert dependency_checks.get_tool_version("samtools", full_banner=True) == (
        "samtools 1.21\nUsing htslib 1.21"
    )
    assert probe_count() == 3

    v2 = write_fake(
        "print('samtools 1.22')\nprint('Using htslib 1.22')\n# distinct size",
        suffix="v2-banner-updated",
    )
    path_result[0] = str(v2)
    assert dependency_checks.get_tool_version("samtools") == "samtools 1.22"
    assert probe_count() == 4

    monkeypatch.setattr(platform, "machine", lambda: "riscv64-test-arch")
    assert dependency_checks.get_tool_version("samtools") == "samtools 1.22"
    assert probe_count() == 5

    monkeypatch.setattr(
        dependency_checks, "tool_unsupported_reason", lambda _t: "unsupported arch"
    )
    assert dependency_checks.get_tool_version("samtools") == "Error: unsupported arch"
    assert probe_count() == 5

    def _reject_windows(_cmd: list[str]) -> None:
        raise ValueError("not native arm64")

    monkeypatch.setattr(dependency_checks, "tool_unsupported_reason", lambda _t: None)
    monkeypatch.setattr(
        dependency_checks, "assert_native_windows_command", _reject_windows
    )
    assert dependency_checks.get_tool_version("samtools") == "Error: not native arm64"
    assert probe_count() == 5


def test_alignment_semantic_sha256_hashes_complete_records_ignoring_pg(
    tmp_path: Path,
) -> None:
    """Cache digest ignores only @PG header lines and distinguishes mate fields and tags."""
    pysam = pytest.importorskip("pysam")
    from tests.fakes.in_process_dv_tools import _alignment_semantic_sha256

    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\n" + "ACGT" * 25 + "\n", encoding="utf-8")

    def write_bam(
        name: str,
        *,
        pg_cl: str = "cmd-a",
        next_reference_start: int = 50,
        template_length: int = 44,
        bq_tag: str | None = None,
    ) -> Path:
        path = tmp_path / name
        header = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [{"SN": "chr1", "LN": 100}],
            "RG": [{"ID": "rg1", "SM": "s1"}],
            "PG": [{"ID": "p1", "PN": "aligner", "CL": pg_cl}],
        }
        with pysam.AlignmentFile(path, "wb", header=header) as out:
            rec = pysam.AlignedSegment(out.header)
            rec.query_name = "r1"
            rec.flag = 99
            rec.reference_id = 0
            rec.reference_start = 10
            rec.mapping_quality = 60
            rec.cigarstring = "4M"
            rec.next_reference_id = 0
            rec.next_reference_start = next_reference_start
            rec.template_length = template_length
            rec.query_sequence = "ACGT"
            rec.query_qualities = pysam.qualitystring_to_array("IIII")
            rec.set_tag("RG", "rg1")
            if bq_tag is not None:
                rec.set_tag("BQ", bq_tag)
            out.write(rec)
        return path

    base = _alignment_semantic_sha256(write_bam("base.bam"), ref)
    same_except_pg = _alignment_semantic_sha256(
        write_bam("other_pg.bam", pg_cl="cmd-b"), ref
    )
    diff_mate_pos = _alignment_semantic_sha256(
        write_bam("diff_mate.bam", next_reference_start=60), ref
    )
    diff_tlen = _alignment_semantic_sha256(
        write_bam("diff_tlen.bam", template_length=54), ref
    )
    diff_bq = _alignment_semantic_sha256(write_bam("diff_bq.bam", bq_tag="@@@@"), ref)

    assert base == same_except_pg
    assert base != diff_mate_pos
    assert base != diff_tlen
    assert base != diff_bq


@pytest.mark.parametrize("suffix", [".cmd", ".exe"])
def test_nvidia_smi_launcher_reads_gpu_path_from_python_sidecar(tmp_path, suffix):
    from tests.fakes.in_process_dv import _extract_nvidia_smi_gpus

    launcher = tmp_path / f"nvidia-smi{suffix}"
    launcher.write_bytes(b"\x00\xff")
    gpus = tmp_path / "gpu state.json"
    launcher.with_suffix(".py").write_text(f"GPUS = {str(gpus)!r}\n", encoding="utf-8")
    assert _extract_nvidia_smi_gpus(launcher) == gpus
