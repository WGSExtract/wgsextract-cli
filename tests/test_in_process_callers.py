"""Regressions and subprocess parity tests for tests/fakes/in_process_callers.py."""

import gzip
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.fake_tool_launchers import expose_tool_fakes
from tests.fakes.clair3 import FakeClair3
from tests.fakes.docker import FakeDocker
from tests.fakes.gatk import FakeGatk
from tests.fakes.gpu import fake_image_torch
from tests.fakes.in_process_callers import (
    install_in_process_caller_fakes,
    set_real_stand_ins,
    use_real_stand_ins,
)
from tests.fakes.in_process_dv import enable_in_process_dv
from tests.fakes.parabricks import FakeParabricks
from tests.htslib_helpers import needs_htslib, snp_sample, vcf_calls
from wgsextract_cli.core import containers, parabricks, process_registry
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.utils import ToolExecutionError, popen, run_command

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="FakeDocker and Parabricks fakes run by shebang",
)


@pytest.mark.parametrize(
    ("command", "entrypoint", "needs_work_dir"),
    [
        (["/opt/typo/pbrun", "deepvariant", "--tmp-dir"], None, True),
        (["deepvariant", "--tmp-dir"], "/opt/typo/pbrun", True),
        (["/usr/local/bin/pbrun", "deepvariant", "--tmp-dir"], None, True),
        (
            [
                "/opt/typo/python",
                "-c",
                "import torch; print(torch.cuda.is_available())",
            ],
            None,
            False,
        ),
    ],
    ids=["direct-typo", "entrypoint-typo", "unmapped-abs", "python-typo"],
)
def test_in_process_docker_rejects_typo_executable_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
    entrypoint: str | None,
    needs_work_dir: bool,
) -> None:
    """Unsupported container executable paths fall back to FakeDocker subprocess,
    fail instead of dispatching by basename, and log the docker run only once."""
    image = parabricks.DEFAULT_IMAGE
    host = FakeParabricks(tmp_path / "gpu", image)
    fake_image_torch(tmp_path / "gpu" / "image", cuda=True)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    expose_tool_fakes(monkeypatch, host.bin, "docker")
    clear_tool_caches()
    install_in_process_caller_fakes(monkeypatch, force=True)

    full_command = [*command, str(work_dir)] if needs_work_dir else list(command)
    with pytest.raises(ToolExecutionError):
        containers.run_container(
            image,
            full_command,
            [str(work_dir)],
            gpus=True,
            entrypoint=entrypoint,
            capture_output=True,
        )

    assert host.runs() == []
    assert len(host.docker.runs("run")) == 1


@pytest.mark.parametrize(
    ("kind", "exe_template"),
    [
        ("bare", "python"),
        ("opt-bin", "/opt/bin/python"),
        ("opt-dv-bin", "/opt/deepvariant/bin/python"),
        ("dv-bin", None),
    ],
    ids=["bare", "opt-bin", "opt-dv-bin", "dv-bin"],
)
def test_in_process_docker_intercepts_supported_executable_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    exe_template: str | None,
) -> None:
    """Bare names, explicit /opt/.../bin/ mappings, and dv_bin paths run cleanly
    and log a single docker run."""
    image = "example.com/torch:1"
    dv_bin = tmp_path / "image-bin"
    fake_image_torch(dv_bin, cuda=True)
    docker = FakeDocker(tmp_path / "docker-bin", dv_bin)
    docker.set(gpus=True, runtimes='{"nvidia":{},"runc":{}}')
    docker.add_image(image)
    expose_tool_fakes(monkeypatch, tmp_path / "docker-bin", "docker")
    clear_tool_caches()
    install_in_process_caller_fakes(monkeypatch, force=True)

    exe = str(dv_bin / "python") if exe_template is None else exe_template
    mounts = [str(dv_bin)] if kind == "dv-bin" else []
    result = containers.run_container(
        image,
        [exe, "-c", "import torch; print(torch.cuda.is_available())"],
        mounts,
        gpus=True,
        capture_output=True,
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "True"
    assert len(docker.runs("run")) == 1


@needs_htslib
def test_in_process_gatk_matches_subprocess_stand_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-process FakeGatk matches the real subprocess stand-in on --version,
    HaplotypeCaller VCF/gVCF, GenotypeGVCFs, run logs, and failure paths."""
    bcftools = shutil.which("bcftools")
    samtools = shutil.which("samtools")
    assert bcftools and samtools
    sample = snp_sample(tmp_path / "sample")
    ref_dict = Path(sample.ref).with_suffix(".dict")
    run_command([samtools, "dict", "-o", str(ref_dict), sample.ref])

    def run_once(label: str, *, in_process: bool) -> dict[str, Any]:
        root = tmp_path / label
        bindir = root / "bin"
        bindir.mkdir(parents=True)
        gatk = FakeGatk(bindir, bcftools, samtools=samtools, version="4.6.2.0")
        gatk_exe = str(bindir / "gatk")
        tmp_dir = root / "tmp"
        tmp_dir.mkdir()
        vcf_out = root / "hc.vcf.gz"
        gvcf_out = root / "hc.g.vcf.gz"
        genotyped = root / "genotyped.vcf.gz"
        with monkeypatch.context() as mp:
            if in_process:
                install_in_process_caller_fakes(mp, force=True)
            version_res = run_command([gatk_exe, "--version"], capture_output=True)
            run_command(
                [
                    gatk_exe,
                    "--java-options",
                    "-Xmx2g",
                    "HaplotypeCaller",
                    "-R",
                    sample.ref,
                    "-I",
                    sample.bam,
                    "-O",
                    str(vcf_out),
                    "--tmp-dir",
                    str(tmp_dir),
                ],
                capture_output=True,
            )
            run_command(
                [
                    gatk_exe,
                    "HaplotypeCaller",
                    "-R",
                    sample.ref,
                    "-I",
                    sample.bam,
                    "-O",
                    str(gvcf_out),
                    "-ERC",
                    "GVCF",
                    "--tmp-dir",
                    str(tmp_dir),
                ],
                capture_output=True,
            )
            run_command(
                [
                    gatk_exe,
                    "GenotypeGVCFs",
                    "-V",
                    str(gvcf_out),
                    "-O",
                    str(genotyped),
                ],
                capture_output=True,
            )
            gatk.set(fail="synthetic gatk failure")
            with pytest.raises(ToolExecutionError) as err:
                run_command(
                    [
                        gatk_exe,
                        "HaplotypeCaller",
                        "-R",
                        sample.ref,
                        "-I",
                        sample.bam,
                        "-O",
                        str(root / "fail.vcf.gz"),
                        "--tmp-dir",
                        str(tmp_dir),
                    ],
                    capture_output=True,
                )
        return {
            "version_stdout": version_res.stdout.strip(),
            "vcf_calls": vcf_calls(vcf_out),
            "genotyped_calls": vcf_calls(genotyped),
            "run_tools": [
                argv[2] if argv[:1] == ["--java-options"] else argv[0]
                for argv in gatk.runs()
            ],
            "fail_returncode": err.value.returncode,
            "fail_has_msg": "synthetic gatk failure" in str(err.value),
        }

    assert run_once("subprocess", in_process=False) == run_once(
        "in-process", in_process=True
    )


@needs_htslib
def test_in_process_clair3_matches_subprocess_stand_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-process FakeClair3 matches the real subprocess stand-in on --version,
    VCF/gVCF calling, run logs, and failure reporting."""
    bcftools = shutil.which("bcftools")
    samtools = shutil.which("samtools")
    assert bcftools and samtools
    sample = snp_sample(tmp_path / "sample")

    def run_once(label: str, *, in_process: bool) -> dict[str, Any]:
        root = tmp_path / label
        bindir = root / "bin"
        bindir.mkdir(parents=True)
        clair3 = FakeClair3(bindir, bcftools, version="2.0.5", samtools=samtools)
        model_dir = clair3.models / "ilmn"
        model_dir.mkdir()
        (model_dir / "pileup.pt").write_bytes(b"weights")
        (model_dir / "full_alignment.pt").write_bytes(b"weights")
        exe = str(bindir / "run_clair3.sh")
        out_ok = root / "out-ok"
        out_fail = root / "out-fail"
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        with monkeypatch.context() as mp:
            if in_process:
                install_in_process_caller_fakes(mp, force=True)
            version_res = run_command(
                [exe, "--version"],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
            )
            run_command(
                [
                    exe,
                    f"--bam_fn={sample.bam}",
                    f"--ref_fn={sample.ref}",
                    f"--model_path={model_dir}",
                    f"--output={out_ok}",
                    "--threads=1",
                    "--platform=ilmn",
                    "--sample_name=sample1",
                    "--gvcf",
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
            )
            clair3.fail("[ERROR] synthetic clair3 failure", stderr="stderr detail\n")
            with pytest.raises(ToolExecutionError) as err:
                run_command(
                    [
                        exe,
                        f"--bam_fn={sample.bam}",
                        f"--ref_fn={sample.ref}",
                        f"--model_path={model_dir}",
                        f"--output={out_fail}",
                        "--threads=1",
                        "--platform=ilmn",
                        "--sample_name=sample1",
                    ],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                )
        return {
            "version_stdout": version_res.stdout.strip(),
            "vcf_calls": vcf_calls(out_ok / "merge_output.vcf.gz"),
            "gvcf_exists": (out_ok / "merge_output.gvcf.gz").is_file(),
            "run_count": len(clair3.runs()),
            "stdin_closed": [r["stdin_closed"] for r in clair3.runs()],
            "fail_returncode": err.value.returncode,
            "fail_has_msg": "synthetic clair3 failure" in str(err.value),
            "fail_log_exists": (
                out_fail / "log" / "1_call_var_bam_pileup.log"
            ).is_file(),
        }

    assert run_once("subprocess", in_process=False) == run_once(
        "in-process", in_process=True
    )


@needs_htslib
def test_in_process_parabricks_and_docker_match_subprocess_stand_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-process FakeParabricks + FakeDocker match the real subprocess
    stand-ins on pbrun variant calling, container run logs, and GPU OOM errors."""
    sample = snp_sample(tmp_path / "sample")
    image = parabricks.DEFAULT_IMAGE

    def run_once(label: str, *, in_process: bool) -> dict[str, Any]:
        root = tmp_path / label
        host = FakeParabricks(root / "gpu", image)
        work = root / "work"
        work.mkdir(parents=True)
        bed = work / "regions.bed"
        bed.write_text("chr1\t0\t100\n", encoding="utf-8")
        out_vcf = work / "pb.vcf.gz"
        with monkeypatch.context() as mp:
            expose_tool_fakes(mp, host.bin, "docker", "nvidia-smi")
            clear_tool_caches()
            if in_process:
                install_in_process_caller_fakes(mp, force=True)
            containers.run_container(
                image,
                [
                    "pbrun",
                    "haplotypecaller",
                    "--ref",
                    sample.ref,
                    "--in-bam",
                    sample.bam,
                    "--out-variants",
                    str(out_vcf),
                    "--interval-file",
                    str(bed),
                    "--tmp-dir",
                    str(work),
                ],
                [str(Path(sample.ref).parent), str(work)],
                gpus=True,
                capture_output=True,
            )
            # Trigger GPU OOM path (free VRAM below haplotypecaller requirement).
            host.set_gpus((16_000, 12_000))
            with pytest.raises(ToolExecutionError) as oom_err:
                containers.run_container(
                    image,
                    [
                        "pbrun",
                        "haplotypecaller",
                        "--ref",
                        sample.ref,
                        "--in-bam",
                        sample.bam,
                        "--out-variants",
                        str(work / "oom.vcf.gz"),
                        "--tmp-dir",
                        str(work),
                    ],
                    [str(Path(sample.ref).parent), str(work)],
                    gpus=True,
                    capture_output=True,
                )
        return {
            "vcf_calls": vcf_calls(out_vcf),
            "pbrun_tools": [tool for tool, _ in host.runs()],
            "intervals": host.intervals(),
            "docker_run_count": len(host.docker.runs("run")),
            "oom_returncode": oom_err.value.returncode,
            "oom_has_msg": "cudaErrorMemoryAllocation" in str(oom_err.value),
        }

    assert run_once("subprocess", in_process=False) == run_once(
        "in-process", in_process=True
    )


@needs_htslib
def test_in_process_bgzip_pipe_matches_real_bgzip_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-process bgzip pipe emulation produces valid multi-block BGZF output
    that decompresses identically with both gzip and the real bgzip binary."""
    bgzip = shutil.which("bgzip")
    assert bgzip is not None
    payload = b"chr1\t100\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n" * 4_000

    def compress(label: str, *, in_process: bool) -> bytes:
        out_path = tmp_path / f"{label}.vcf.gz"
        with monkeypatch.context() as mp:
            if in_process:
                install_in_process_caller_fakes(mp, force=True)
            with out_path.open("wb") as sink:
                proc = popen([bgzip, "-c"], stdin=subprocess.PIPE, stdout=sink)
                assert proc.stdin is not None
                proc.stdin.write(payload)
                proc.stdin.close()
                assert proc.wait() == 0
        return out_path.read_bytes()

    real_bytes = compress("real", in_process=False)
    inproc_bytes = compress("inproc", in_process=True)
    assert gzip.decompress(real_bytes) == payload
    assert gzip.decompress(inproc_bytes) == payload
    # Both end with the standard 28-byte BGZF empty-block EOF marker.
    assert inproc_bytes[-28:] == real_bytes[-28:]
    decoded = subprocess.run(
        [bgzip, "-dc"], input=inproc_bytes, capture_output=True, check=True
    ).stdout
    assert decoded == payload


def test_real_stand_ins_flag_disables_in_process_interception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--real-stand-ins`` keeps ProcessRegistry.spawn untouched for both caller
    and DV installers unless ``force=True`` is requested, and restores prior state."""
    docker = FakeDocker(tmp_path / "bin", tmp_path / "image")
    original_spawn = process_registry.ProcessRegistry.spawn
    prior = use_real_stand_ins()
    try:
        set_real_stand_ins(True)
        assert use_real_stand_ins() is True
        install_in_process_caller_fakes(monkeypatch)
        assert process_registry.ProcessRegistry.spawn is original_spawn
        enable_in_process_dv(monkeypatch, docker)
        assert process_registry.ProcessRegistry.spawn is original_spawn

        with monkeypatch.context() as mp:
            install_in_process_caller_fakes(mp, force=True)
            assert process_registry.ProcessRegistry.spawn is not original_spawn
        assert process_registry.ProcessRegistry.spawn is original_spawn

        with monkeypatch.context() as mp:
            enable_in_process_dv(mp, docker, force=True)
            assert process_registry.ProcessRegistry.spawn is not original_spawn
        assert process_registry.ProcessRegistry.spawn is original_spawn
    finally:
        set_real_stand_ins(prior)
    assert use_real_stand_ins() is prior
