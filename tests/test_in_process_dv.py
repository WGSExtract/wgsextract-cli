"""Parity and isolation regressions for tests/fakes/in_process_dv.py and helpers."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.fake_tool_launchers import HOST_IS_WINDOWS, python_tool
from tests.fakes.gpu import set_gpus
from tests.fakes.in_process_dv import enable_in_process_dv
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
from wgsextract_cli.commands.vcf import deepvariant
from wgsextract_cli.core import containers, dependency_checks, parabricks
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
        clear_tool_caches()
        dv.docker.clear()
        dv.deepvariant.clear()
        dv.deepvariant.fail(None)
        out = dv.tmp / f"parity-{label}"
        recorded: list[list[str]] = []
        result = api.vcf.deepvariant(
            api.VcfDeepvariantParams(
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
            "calls": vcf_calls(out / "deepvariant.vcf.gz"),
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
    enable_in_process_dv(monkeypatch, dv.docker, dv.deepvariant)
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
        result = api.vcf.deepvariant(
            api.VcfDeepvariantParams(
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
            "calls": vcf_calls(out / "deepvariant.vcf.gz"),
            "gvcf_exists": (out / "deepvariant.g.vcf.gz").is_file(),
            "gvcf_tbi_exists": (out / "deepvariant.g.vcf.gz.tbi").is_file(),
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
    enable_in_process_dv(monkeypatch, linux_native.docker, linux_native.deepvariant)
    in_process_run = run_once("in-process")

    assert in_process_run == subprocess_run
    assert in_process_run["gvcf_exists"] and in_process_run["gvcf_tbi_exists"]
    assert "wgse-deepvariant call_variants" in in_process_run["dv_tools"]
    assert in_process_run["stage_cause_returncode"] == 137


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
    enable_in_process_dv(monkeypatch, dv.docker, dv.deepvariant)
    dv.deepvariant.clear()
    with pytest.raises(ToolExecutionError):
        containers.run_container(deepvariant.DEFAULT_IMAGE, command, [])
    assert dv.deepvariant.runs() == []


def test_in_process_dv_discards_devnull_output(
    dv: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Intercepted FakeDocker commands discard output when stdout/stderr is DEVNULL."""
    enable_in_process_dv(monkeypatch, dv.docker, dv.deepvariant)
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
