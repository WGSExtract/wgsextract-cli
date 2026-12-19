import json
import platform
import subprocess
import sys
from pathlib import Path

import pytest

from wgsextract_cli import api
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    UsageError,
    WGSExtractError,
)

pytestmark = pytest.mark.skipif(
    sys.platform not in ("linux", "win32")
    or platform.machine().lower() not in ("x86_64", "amd64"),
    reason="the optional ONNX environment supports Linux and Windows x64 only",
)


@pytest.fixture
def _cached_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests._vcf_cli_helpers import install_cached_build_parser

    install_cached_build_parser(monkeypatch)


@pytest.fixture
def _onnx_probe_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    from tests.session_probe_cache import install_session_probe_cache

    install_session_probe_cache(monkeypatch, tmp_path_factory)


@pytest.fixture
def paths(tmp_path: Path) -> tuple[Path, Path]:
    model = tmp_path / "altered model.onnx"
    model.write_bytes(b"not the pinned graph")
    tensors = tmp_path / "input tensors.npy"
    tensors.write_bytes(b"not loaded before the graph is verified")
    return model, tensors


def _infer(model: Path, tensors: Path, output: Path) -> None:
    from tests._vcf_cli_helpers import fast_run_wgsextract

    fast_run_wgsextract(
        "call",
        "clair3-onnx",
        "--stage",
        "pileup",
        "--model",
        str(model),
        "--tensors",
        str(tensors),
        "--output",
        str(output),
    )


def test_1120_inference_requires_an_explicit_optional_install(
    tmp_path: Path, paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "wgsextract_cli.core.runtime.source_checkout_root", lambda: None
    )
    output = tmp_path / "predictions"
    with pytest.raises(MissingDependencyError, match=r"pixi install .* -e onnx"):
        _infer(*paths, output)
    model, tensors = paths
    result = api.call.clair3_onnx(
        api.CallClair3OnnxParams(
            stage="pileup", model=model, tensors=tensors, output=output
        ),
        check=False,
    )
    assert result.error is not None
    assert result.error.kind == "missing_dependency"
    assert not output.exists()


@pytest.mark.usefixtures("_cached_parser")
@pytest.mark.parametrize(
    ("command_path", "input_field"),
    [
        (["tools", "model", "clair3-onnx"], "checkpoint"),
        (["call", "clair3-onnx"], "model"),
    ],
)
def test_1120_onnx_help_exposes_typed_inputs(
    command_path: list[str], input_field: str
) -> None:
    from tests.fakes.in_process_cli import run_cli_in_process

    code, stdout, _stderr = run_cli_in_process(["help", *command_path, "--json"])
    assert code == 0
    (command,) = json.loads(stdout)["commands"]
    schema = command["input_schema"]
    assert input_field in schema["required"]
    assert schema["properties"][input_field]["x-cli-flag"] == f"--{input_field}"


@pytest.mark.parametrize("tilde", [False, True])
def test_1120_inference_refuses_to_replace_input(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tilde: bool
) -> None:
    model, tensors = paths
    monkeypatch.setenv(
        "USERPROFILE" if sys.platform == "win32" else "HOME", str(model.parent)
    )
    before = model.read_bytes()
    output = Path("~") / model.name if tilde else model
    with pytest.raises(UsageError, match="overwrite an input"):
        _infer(model, tensors, output)
    assert model.read_bytes() == before


@pytest.mark.usefixtures("_onnx_probe_cache")
def test_1120_modified_onnx_graph_cannot_replace_existing_predictions(
    tmp_path: Path, paths: tuple[Path, Path]
) -> None:
    from wgsextract_cli.commands._clair3_onnx_common import installed_onnx_python_argv

    if installed_onnx_python_argv() is None:
        pytest.skip("requires the optional onnx environment")
    output = tmp_path / "previous.prediction"
    output.write_bytes(b"previous output")
    with pytest.raises(WGSExtractError, match="pinned SHA-256"):
        _infer(*paths, output)
    assert output.read_bytes() == b"previous output"


@pytest.mark.usefixtures("_onnx_probe_cache")
@pytest.mark.skipif(sys.platform != "linux", reason="Clair3 export uses Linux")
def test_1120_onnx_matches_clair3_cpu_on_both_tensor_shapes(tmp_path: Path) -> None:
    from wgsextract_cli.commands._clair3_onnx_common import installed_onnx_python_argv

    argv = installed_onnx_python_argv()
    if not argv:
        pytest.skip("requires the optional onnx environment")
    smoke = Path(__file__).with_name("fixtures") / "clair3_onnx_smoke.py"
    subprocess.run([*argv, str(smoke), str(tmp_path), "--parity"], check=True)


def test_2181_tools_model_clair3_onnx_preserves_card_output_behavior() -> None:
    from wgsextract_cli.api._command_kinds import is_cli_read_only
    from wgsextract_cli.api._runtime import card_wanted

    assert not is_cli_read_only("tools model clair3-onnx")
    assert card_wanted("tools model clair3-onnx", True) is True
    for read_only_cmd in (
        "tools list",
        "tools check",
        "tools ready",
        "tools needs",
    ):
        assert is_cli_read_only(read_only_cmd)
        assert card_wanted(read_only_cmd, True) is False


def test_2181_tools_list_cli_card_flag_writes_no_card_or_manifest(
    tmp_path: Path,
) -> None:
    from tests.vcf_pipeline_helpers import run_cli_in_process

    bam = tmp_path / "existing.bam"
    bam.write_bytes(b"")
    out = tmp_path / "out"
    out.mkdir()

    code, _stdout, stderr = run_cli_in_process(
        ["tools", "list", "--input", str(bam), "--outdir", str(out), "--card"]
    )
    assert code == 0, stderr
    assert list(out.rglob("*")) == []
