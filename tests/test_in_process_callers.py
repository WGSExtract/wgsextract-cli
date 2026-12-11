"""Regressions for tests/fakes/in_process_callers.py."""

import sys
from pathlib import Path

import pytest

from tests.fake_tool_launchers import expose_tool_fakes
from tests.fakes.docker import FakeDocker
from tests.fakes.gpu import fake_image_torch
from tests.fakes.in_process_callers import install_in_process_caller_fakes
from tests.fakes.parabricks import FakeParabricks
from wgsextract_cli.core import containers, parabricks
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.utils import ToolExecutionError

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
    install_in_process_caller_fakes(monkeypatch)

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
    install_in_process_caller_fakes(monkeypatch)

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
