"""Simulated CPU/helper responses for Windows package qualification, not ISA tests."""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def native_paths(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "packaging/windows")
    )
    import native_paths

    # Model AVX512F present. This must never stand in for AVX512BW.
    monkeypatch.setattr(
        native_paths,
        "ctypes",
        SimpleNamespace(
            windll=SimpleNamespace(
                kernel32=SimpleNamespace(IsProcessorFeaturePresent=lambda flag: True)
            )
        ),
    )
    return native_paths


def test_avx512bw_requires_capability_helper(native_paths):
    with pytest.raises(RuntimeError, match="AVX512BW capability helper is required"):
        native_paths.unsupported_cpu(Path("bwa-mem2.avx512bw.exe"))


@pytest.mark.parametrize("supported", [False, True], ids=["f-without-bw", "bw"])
def test_avx512bw_qualification_uses_helper_not_avx512f(
    native_paths, monkeypatch, tmp_path, supported
):
    probe = tmp_path / "cpu-probe.exe"
    calls = []

    def run_probe(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(
            command, 0, f"avx512bw={int(supported)}\n".encode("ascii")
        )

    monkeypatch.setattr(
        native_paths,
        "subprocess",
        SimpleNamespace(run=run_probe, SubprocessError=subprocess.SubprocessError),
    )
    monkeypatch.setattr(native_paths, "read_manifests", lambda _: {0: b"manifest"})
    exercises = []

    def exercise(executable, root, *, cwd):
        exercises.append((executable, root))
        return b"identical index and SAM records"

    monkeypatch.setattr(native_paths, "exercise", exercise)
    original = tmp_path / "original" / "bwa-mem2.avx512bw.exe"
    candidate = tmp_path / "bwa-mem2.avx512bw.exe"
    result = native_paths.qualify(original, candidate, tmp_path, cpu_probe=probe)
    assert result["runtime"] == (
        "passed: ASCII, accented, non-Latin and long paths, over 300, 1100, 4200 characters"
        if supported
        else "not run: CPU/OS lacks AVX512BW"
    )
    assert len(exercises) == (7 if supported else 0)
    assert calls == [
        (
            [str(probe)],
            {"capture_output": True, "check": True, "timeout": 10},
        )
    ]


@pytest.mark.parametrize(
    "output",
    [
        b"",
        b"avx512bw=2\n",
        b"yes\n",
        b"avx512bw=1\nextra\n",
        pytest.param(b"\xff", id="non-text"),
    ],
)
def test_avx512bw_invalid_helper_output_fails(native_paths, monkeypatch, output):
    monkeypatch.setattr(
        native_paths,
        "subprocess",
        SimpleNamespace(
            run=lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, output),
            SubprocessError=subprocess.SubprocessError,
        ),
    )
    with pytest.raises(RuntimeError, match="Invalid AVX512BW capability helper output"):
        native_paths.unsupported_cpu(
            Path("bwa-mem2.avx512bw.exe"), cpu_probe=Path("cpu-probe.exe")
        )


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError("missing"),
        subprocess.CalledProcessError(1, "probe"),
        subprocess.TimeoutExpired("probe", 10),
    ],
    ids=["missing", "failed", "timeout"],
)
def test_avx512bw_helper_error_fails(native_paths, monkeypatch, error):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(
        native_paths,
        "subprocess",
        SimpleNamespace(run=fail, SubprocessError=subprocess.SubprocessError),
    )
    with pytest.raises(RuntimeError, match="AVX512BW capability helper failed"):
        native_paths.unsupported_cpu(
            Path("bwa-mem2.avx512bw.exe"), cpu_probe=Path("cpu-probe.exe")
        )


@pytest.mark.parametrize("name", ["bwa-mem2.exe", "bwa-mem2.avx2.exe", "bwa.exe"])
def test_other_tools_do_not_require_bw_helper(native_paths, name):
    assert native_paths.unsupported_cpu(Path(name)) is None
