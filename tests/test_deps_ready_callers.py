"""`tools ready` for the caller families (#1183, offline readiness): Clair3's
and DeepVariant's backends, images, GPUs and model weights, with Docker,
nvidia-smi and the callers' releases faked at their boundaries. Readiness
inspects local images and never pulls one."""

import hashlib
import json
import os
import platform
import shutil
import subprocess
from argparse import Namespace
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests._vcf_cli_helpers import install_cached_build_parser
from tests.fake_tool_launchers import require_bare_name_fakes
from tests.fakes.clair3 import FakeClair3
from tests.fakes.docker import FakeDocker
from tests.fakes.gpu import fake_image_torch, fake_nvidia_smi, set_gpus
from tests.fakes.in_process_callers import install_in_process_caller_fakes
from tests.fakes.in_process_dv import enable_in_process_dv
from tests.fakes.pixi import _read_checkout_sizes
from tests.htslib_helpers import needs_tools, require_runnable, snp_sample
from tests.process_memory import module_cache
from tests.test_clair3 import (
    CORE_TOOLS,
    DORADO_RG,
    make_model,
)
from tests.test_clair3 import (
    clair3_gpu as clair3_gpu,
)
from tests.test_clair3 import (
    fake_clair3 as fake_clair3,
)
from tests.test_deepvariant import (
    apple as apple,
)
from tests.test_deepvariant import (
    dv as dv,
)
from tests.test_deepvariant import (
    linux_x86 as linux_x86,
)
from tests.test_deepvariant import (
    mac_native as mac_native,
)
from tests.test_deps_ready import item, ready
from tests.test_deps_ready import offline as offline
from tests.tool_version_cache import install_tool_version_cache
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.commands.call import clair3, clair3_readiness, deepvariant
from wgsextract_cli.core import (
    dependency_checks,
    pixi_lock,
    pixi_tools,
)
from wgsextract_cli.core.dependencies import clear_tool_caches, tool_versions
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.readiness import components
from wgsextract_cli.core.runtime import source_checkout_root
from wgsextract_cli.main import main

PINNED_MODEL = "r1041_e82_400bps_sup_v500"

_WORKER_TOOL_VERSIONS: dict[
    tuple[str, str], dict[tuple[str, ...], tuple[tuple[object, ...], str]]
] = {}
_PIXI_INFO_CACHE: dict[tuple[object, ...], tuple[str, str]] = module_cache(__name__)
_LOCK_SIZES_CACHE: dict[tuple[Path, object], dict[tuple[str, str], int]] = module_cache(
    __name__
)


def no_pulls(docker) -> None:
    """Docker was asked for nothing it would fetch from a registry."""
    commands = docker.runs(None)
    assert not [c for c in commands if c["cmd"] == "pull"]
    assert all(c["pull"] == "--pull=never" for c in commands if c["cmd"] == "run")


def _copy_sample(template: Namespace, dest: Path) -> Namespace:
    dest.mkdir(parents=True, exist_ok=True)
    src_dir = Path(template.ref).parent
    for file in src_dir.iterdir():
        if file.is_file() and file.name != "complete":
            shutil.copy2(file, dest / file.name)
    return Namespace(
        ref=str(dest / Path(template.ref).name),
        bam=str(dest / Path(template.bam).name),
        cram=str(dest / Path(template.cram).name),
        calls=[tuple(row) for row in template.calls],
    )


@pytest.fixture(scope="module")
def _ont_template(tmp_path_factory: pytest.TempPathFactory) -> Namespace:
    cache_root = shared_basetemp_cache(tmp_path_factory, "deps-ready-ont")
    entry = cache_root / "dorado"
    marker = entry / "complete"
    if not marker.is_file():
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(cache_root / "dorado.lock")):
            if not marker.is_file():
                staging = cache_root / f"dorado.staging.{os.getpid()}"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                built = snp_sample(staging, DORADO_RG)
                (staging / "complete").write_text(
                    json.dumps(
                        {
                            "ref": Path(built.ref).name,
                            "bam": Path(built.bam).name,
                            "cram": Path(built.cram).name,
                            "calls": [list(row) for row in built.calls],
                        }
                    ),
                    encoding="utf-8",
                )
                if entry.exists():
                    shutil.rmtree(entry)
                staging.replace(entry)
    meta = json.loads(marker.read_text(encoding="utf-8"))
    return Namespace(
        ref=str(entry / meta["ref"]),
        bam=str(entry / meta["bam"]),
        cram=str(entry / meta["cram"]),
        calls=tuple(tuple(row) for row in meta["calls"]),
    )


@pytest.fixture
def ont(tmp_path: Path, fake_clair3, request: pytest.FixtureRequest) -> Namespace:
    """Build reads only after the caller fixture checks launcher support."""
    return _copy_sample(request.getfixturevalue("_ont_template"), tmp_path / "ont")


@pytest.fixture(scope="module")
def _shared_lock_sizes_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return shared_basetemp_cache(tmp_path_factory, "deps-ready-pixi-lock-sizes")


@pytest.fixture(autouse=True)
def _cache_tool_versions(
    monkeypatch: pytest.MonkeyPatch, _shared_lock_sizes_dir: Path
) -> None:
    install_tool_version_cache(monkeypatch)
    install_cached_build_parser(monkeypatch)
    install_in_process_caller_fakes(monkeypatch)
    checkout = source_checkout_root()
    read_sizes = pixi_lock.read_locked_environment_sizes

    def load_sizes(path: Path) -> dict[tuple[str, str], int]:
        if checkout is not None and path == checkout / "pixi.lock":
            stamp = file_stamp(path)
            mem_key = (path, stamp)
            cached = _LOCK_SIZES_CACHE.get(mem_key)
            if cached is not None:
                return cached
            digest = hashlib.sha256(repr(stamp).encode()).hexdigest()[:16]
            cache_file = _shared_lock_sizes_dir / f"{digest}.json"
            if cache_file.is_file():
                raw = json.loads(cache_file.read_text(encoding="utf-8"))
                parsed = {(k[0], k[1]): int(v) for k, v in raw}
                _LOCK_SIZES_CACHE[mem_key] = parsed
                return parsed
            _shared_lock_sizes_dir.mkdir(parents=True, exist_ok=True)
            with build_lock(str(_shared_lock_sizes_dir / f"{digest}.lock")):
                if cache_file.is_file():
                    raw = json.loads(cache_file.read_text(encoding="utf-8"))
                    parsed = {(k[0], k[1]): int(v) for k, v in raw}
                else:
                    parsed = _read_checkout_sizes(path)
                    tmp_file = _shared_lock_sizes_dir / f"{digest}.{os.getpid()}.tmp"
                    tmp_file.write_text(
                        json.dumps([[list(k), v] for k, v in parsed.items()]),
                        encoding="utf-8",
                    )
                    tmp_file.replace(cache_file)
            _LOCK_SIZES_CACHE[mem_key] = parsed
            return parsed
        return read_sizes(path)

    real_check_all = components.check_all_dependencies
    real_run_captured = pixi_tools.run_captured

    def cached_check_all_dependencies(
        mandatory: list[str] | None = None,
        optional: list[str] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        plat_key = (dependency_checks.sys.platform, platform.machine())
        saved = _WORKER_TOOL_VERSIONS.setdefault(plat_key, {})
        for cmd_key, entry in saved.items():
            tool_versions.setdefault(cmd_key, entry)
        result = real_check_all(mandatory, optional)
        if (dependency_checks.sys.platform, platform.machine()) == plat_key:
            for cmd_key, (fp, ver) in tool_versions.items():
                if not ver.startswith("Error:"):
                    saved[cmd_key] = (fp, ver)
        return result

    def _is_checkout_pixi_info(command: Sequence[str], cwd: str | None) -> bool:
        if (
            checkout is None
            or len(command) < 3
            or list(command[1:3]) != ["info", "--json"]
        ):
            return False
        rest = list(command[3:])
        if rest == ["--manifest-path", str(checkout / "pixi.toml")]:
            return True
        if not rest:
            base = Path(cwd) if cwd is not None else Path.cwd()
            return base.resolve() == checkout.resolve()
        return False

    def cached_pixi_run_captured(
        command: Sequence[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        cwd = kwargs.get("cwd")
        if _is_checkout_pixi_info(command, cwd):
            checkpoint = kwargs.get("checkpoint")
            if checkpoint is not None:
                checkpoint()
            exe = Path(shutil.which(command[0]) or command[0])
            overrides = tuple(
                sorted(
                    (k, v)
                    for k, v in os.environ.items()
                    if k == "PIXI_NO_CONFIG" or k.startswith("CONDA_OVERRIDE_")
                )
            )
            assert checkout is not None
            key = (
                tuple(str(part) for part in command),
                str(cwd) if cwd is not None else None,
                file_stamp(exe),
                file_stamp(checkout / "pixi.toml"),
                file_stamp(checkout / "pixi.lock"),
                overrides,
            )
            cached = _PIXI_INFO_CACHE.get(key)
            if cached is not None:
                if checkpoint is not None:
                    checkpoint()
                return subprocess.CompletedProcess(command, 0, cached[0], cached[1])
            digest = hashlib.sha256(repr(key).encode()).hexdigest()[:16]
            cache_file = _shared_lock_sizes_dir / f"pixi-info-{digest}.json"
            if cache_file.is_file():
                raw = json.loads(cache_file.read_text(encoding="utf-8"))
                cached = (str(raw["stdout"]), str(raw["stderr"]))
                _PIXI_INFO_CACHE[key] = cached
                if checkpoint is not None:
                    checkpoint()
                return subprocess.CompletedProcess(command, 0, cached[0], cached[1])
            _shared_lock_sizes_dir.mkdir(parents=True, exist_ok=True)
            with build_lock(str(_shared_lock_sizes_dir / f"pixi-info-{digest}.lock")):
                if cache_file.is_file():
                    raw = json.loads(cache_file.read_text(encoding="utf-8"))
                    cached = (str(raw["stdout"]), str(raw["stderr"]))
                    _PIXI_INFO_CACHE[key] = cached
                    if checkpoint is not None:
                        checkpoint()
                    return subprocess.CompletedProcess(command, 0, cached[0], cached[1])
                result = real_run_captured(command, **kwargs)
                if result.returncode == 0:
                    cached = (result.stdout, result.stderr)
                    tmp_file = (
                        _shared_lock_sizes_dir / f"pixi-info-{digest}.{os.getpid()}.tmp"
                    )
                    tmp_file.write_text(
                        json.dumps({"stdout": cached[0], "stderr": cached[1]}),
                        encoding="utf-8",
                    )
                    tmp_file.replace(cache_file)
                    _PIXI_INFO_CACHE[key] = cached
                return result
        return real_run_captured(command, **kwargs)

    monkeypatch.setattr(pixi_lock, "read_locked_environment_sizes", load_sizes)
    monkeypatch.setattr(
        components, "check_all_dependencies", cached_check_all_dependencies
    )
    monkeypatch.setattr(pixi_tools, "run_captured", cached_pixi_run_captured)


@pytest.fixture
def cuda_readiness(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Use x86 Linux CUDA for readiness without changing the OS of local I/O."""
    require_bare_name_fakes()
    monkeypatch.setattr(clair3, "verify_gpu", clair3.verify_cuda)
    require_runnable("samtools", "bcftools", "tabix")
    ont_template: Namespace = request.getfixturevalue("_ont_template")
    image_bin = tmp_path / "image" / "bin"
    fake = FakeClair3(image_bin, CORE_TOOLS["bcftools"] or "bcftools", "2.0.6")
    fake_image_torch(image_bin)
    docker = FakeDocker(tmp_path / "docker" / "bin", image_bin)
    docker.set(gpus=True, runtimes='{"nvidia":{},"runc":{}}')
    docker.add_image(clair3.DEFAULT_GPU_IMAGE)
    gpus = tmp_path / "gpus.json"
    set_gpus(gpus, (24_576, 0))
    fake_nvidia_smi(docker.root.parent / "bin", gpus)
    monkeypatch.setenv(
        "PATH", f"{docker.root.parent / 'bin'}{os.pathsep}{os.environ['PATH']}"
    )
    monkeypatch.delitem(clair3.settings, "clair3_model", raising=False)
    monkeypatch.delitem(clair3.settings, "clair3_gpu_image", raising=False)
    clear_tool_caches()
    reads = _copy_sample(ont_template, tmp_path / "reads")
    gpu = SimpleNamespace(
        clair3=fake,
        docker=docker,
        gpus=gpus,
        image_bin=image_bin,
        reads=reads,
        out=tmp_path / "out",
    )
    monkeypatch.setattr(clair3_readiness, "verify_gpu", clair3.verify_cuda)
    monkeypatch.setattr(clair3_readiness, "sys", SimpleNamespace(platform="linux"))
    enable_in_process_dv(monkeypatch, gpu.docker, gpus=gpu.gpus)
    return gpu


# Clair3 ----------------------------------------------------------------------


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_a_clair3_model_that_fails_its_digest_blocks_the_run(
    offline, linux_x86, ont, tmp_path, capsys
):
    model = make_model(tmp_path / "models", PINNED_MODEL, b"not the published weights")

    code, details = ready(
        capsys, "call", "small", "--caller", "clair3", "--input", ont.bam, "--ref", ont.ref,
        "--model", str(model),
    )  # fmt: skip

    found = item(details, "model")
    assert (code, found["status"], found["blocking"]) == (3, "incompatible", True)
    evidence = found["evidence"]
    assert evidence["verified"] is False
    assert (
        evidence["sha256"]["pileup.pt"]
        == hashlib.sha256(b"not the published weights").hexdigest()
    )
    assert evidence["terms"]["status"] == "unknown"
    assert evidence["source"] in found["fix_text"]
    assert item(details, "tool", "run_clair3.sh")["version"] == "Clair3 v2.0.5"


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_an_unpinned_clair3_model_is_ready_but_unverified(
    offline, linux_x86, ont, tmp_path, capsys
):
    model = make_model(tmp_path / "models", "my_r1041_model")

    code, details = ready(
        capsys, "call", "small", "--caller", "clair3", "--input", ont.bam, "--ref", ont.ref,
        "--model", str(model),
    )  # fmt: skip

    assert (code, details["status"]) == (0, "ready_unverified")
    found = item(details, "model")
    assert found["status"] == "unverified"
    assert found["evidence"]["terms"]["status"] == "unknown"


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_clair3_gpu_records_image_version_driver_and_devices_without_pulling(
    offline, cuda_readiness, tmp_path, capsys
):
    reads = cuda_readiness.reads
    model = make_model(tmp_path / "models", "my_r1041_model")

    code, details = ready(
        capsys, "call", "small", "--caller", "clair3", "--input", reads.bam, "--ref", reads.ref,
        "--gpu", "--model", str(model),
    )  # fmt: skip

    assert (code, details["status"]) == (0, "ready_unverified")
    backend = item(details, "backend")
    assert (backend["status"], backend["version"]) == ("runnable", "2.0.6")
    image = item(details, "image")
    assert (image["status"], image["evidence"]["image_id"]) == ("runnable", "sha256:1")
    gpu = item(details, "gpu")
    assert (gpu["status"], gpu["version"]) == ("runnable", "550.54.14")
    assert gpu["evidence"]["devices"] == [0]
    no_pulls(cuda_readiness.docker)


def _no_docker(gpu) -> None:
    """No docker anywhere on PATH (nvidia-smi stays)."""
    (gpu.docker.root.parent / "bin" / "docker").unlink()
    os.environ["PATH"] = os.pathsep.join(
        folder
        for folder in os.environ["PATH"].split(os.pathsep)
        if not (Path(folder) / "docker").exists()
    )
    clear_tool_caches()


@needs_tools("samtools", "bcftools", "tabix")
@pytest.mark.parametrize(
    ("setup", "backend", "message"),
    [
        pytest.param(lambda gpu: gpu.docker.set(images={}), "missing",
                     "docker pull hkubal/clair3", id="no-local-image"),
        pytest.param(_no_docker, "missing", "Docker not found", id="no-docker"),
        pytest.param(lambda gpu: fake_image_torch(gpu.image_bin, cuda=False),
                     "incompatible", "can't use the GPU", id="driver-too-old"),
        pytest.param(lambda gpu: set_gpus(gpu.gpus, error="NVML: Driver/library version mismatch"),
                     "missing", "NVIDIA driver isn't working", id="broken-driver"),
    ],
)  # fmt: skip
def test_1183_clair3_gpu_names_what_the_host_lacks_and_pulls_nothing(
    offline, cuda_readiness, tmp_path, capsys, monkeypatch, setup, backend, message
):
    monkeypatch.setenv("PATH", os.environ["PATH"])  # restored after the test
    setup(cuda_readiness)
    reads = cuda_readiness.reads

    code, details = ready(
        capsys, "call", "small", "--caller", "clair3", "--input", reads.bam, "--ref", reads.ref,
        "--gpu", "--model", str(make_model(tmp_path / "models", "my_r1041_model")),
    )  # fmt: skip

    found = item(details, "backend")
    assert (code, found["status"], found["blocking"]) == (3, backend, True)
    assert message in found["detail"]
    if (cuda_readiness.docker.root.parent / "bin" / "docker").exists():
        no_pulls(cuda_readiness.docker)


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_a_missing_local_image_names_the_explicit_pull(
    offline, cuda_readiness, tmp_path, capsys
):
    cuda_readiness.docker.set(images={})
    reads = cuda_readiness.reads

    _, details = ready(
        capsys, "call", "small", "--caller", "clair3", "--input", reads.bam, "--ref", reads.ref, "--gpu",
    )  # fmt: skip

    image = item(details, "image")
    assert (image["status"], image["blocking"]) == ("missing", True)
    assert image["fix_text"].startswith("Download it explicitly: docker pull")
    no_pulls(cuda_readiness.docker)


# DeepVariant -----------------------------------------------------------------


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_wgse_deepvariant_weights_are_checked_against_their_digests(
    offline, mac_native, capsys
):
    sample, config = mac_native.sample, mac_native.tmp / "config.toml"
    config.write_text(
        f"deepvariant_weights = {json.dumps(str(mac_native.weights))}\n",
        encoding="utf-8",
    )
    command = (
        "--config", str(config),
        "call", "small", "--caller", "deepvariant", "--input", sample.bam, "--ref", sample.ref,
    )  # fmt: skip

    code, details = ready(capsys, *command)

    backend = item(details, "backend")
    assert details["blocking"] == []
    assert (code, backend["name"], backend["status"]) == (
        0,
        "wgse-deepvariant",
        "runnable",
    )
    weights = item(details, "model")
    assert (weights["status"], weights["evidence"]["verified"]) == ("runnable", True)
    assert weights["evidence"]["terms"]["status"] == "unknown"
    assert backend["evidence"]["model_type"] == "WGS"

    (mac_native.weights / "wgs.dvw").write_bytes(b"other weights")
    code, details = ready(capsys, *command)
    weights = item(details, "model")
    assert (code, weights["status"], weights["blocking"]) == (3, "incompatible", True)


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_googles_image_is_identified_in_the_local_engine(offline, dv, capsys):
    dv.docker.add_image(
        deepvariant.DEFAULT_IMAGE,
        image_id="sha256:dv",
        repo_digests=("google/deepvariant@sha256:abc",),
        labels={"org.opencontainers.image.licenses": "BSD-3-Clause"},
    )

    code, details = ready(
        capsys,
        "call",
        "small",
        "--caller",
        "deepvariant",
        "--input",
        dv.sample.bam,
        "--ref",
        dv.sample.ref,
    )

    assert (code, item(details, "backend")["status"]) == (0, "runnable")
    evidence = item(details, "image")["evidence"]
    assert evidence["image_id"] == "sha256:dv"
    assert evidence["repo_digests"] == ["google/deepvariant@sha256:abc"]
    assert evidence["terms"] == {
        "status": "recorded",
        "licence": "BSD-3-Clause",
        "source": "image label org.opencontainers.image.licenses",
    }
    no_pulls(dv.docker)


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_apple_silicon_without_the_native_image_names_its_local_build(
    offline, apple, capsys
):
    code, details = ready(
        capsys, "call", "small", "--caller", "deepvariant", "--input", apple.sample.bam,
        "--ref", apple.sample.ref,
    )  # fmt: skip

    image = item(details, "image")
    assert (code, image["status"]) == (3, "missing")
    assert "packaging/deepvariant-arm64/build.sh" in image["fix_text"]
    no_pulls(apple.docker)


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_deepvariant_gpu_is_unsupported_on_a_mac(offline, apple, capsys):
    code, details = ready(
        capsys, "call", "small", "--caller", "deepvariant", "--input", apple.sample.bam,
        "--ref", apple.sample.ref, "--gpu",
    )  # fmt: skip

    backend = item(details, "backend")
    assert (code, backend["status"]) == (3, "unsupported")
    assert "--gpu is not supported on this platform" in backend["detail"]


# Copilot review round 2 on PR #1371 ------------------------------------------


def test_1183_a_remote_clair3_input_is_not_probed_and_leaks_no_credentials(
    offline, linux_x86, fake_clair3, capsys
):
    """Typed as a Path, the URL lost a slash of its scheme (https:/...),
    which the URL redactor didn't recognise in samtools' failure log."""
    url = "https://reader:hunter2@example.org/ont.bam?X-Amz-Signature=abc123"
    capsys.readouterr()

    with pytest.raises(SystemExit) as exit_:
        main(
            [
                "--json",
                "--debug",
                "tools",
                "ready",
                "--",
                "call",
                "small",
                "--caller",
                "clair3",
                "--input",
                url,
            ]
        )

    out, err = capsys.readouterr()
    assert exit_.value.code == 3
    assert item(json.loads(out)["details"], "input")["status"] == "unsupported"
    assert "hunter2" not in out + err and "abc123" not in out + err


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_a_deepvariant_checkpoint_prefix_is_a_model_not_a_missing_file(
    offline, dv, capsys
):
    """model.ckpt names model.ckpt.index and model.ckpt.data-*, not a file."""
    checkpoint = dv.tmp / "custom" / "model.ckpt"
    checkpoint.parent.mkdir()
    for suffix in (".index", ".data-00000-of-00001"):
        Path(f"{checkpoint}{suffix}").write_bytes(b"weights")

    code, details = ready(
        capsys, "call", "small", "--caller", "deepvariant", "--input", dv.sample.bam,
        "--ref", dv.sample.ref, "--checkpoint", str(checkpoint),
    )  # fmt: skip

    assert (code, details["status"]) == (0, "ready_unverified")
    assert item(details, "model")["status"] == "unverified"
    assert str(checkpoint) not in details["blocking"]
