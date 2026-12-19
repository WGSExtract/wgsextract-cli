"""The dev benchmark implementation retains public dispatch and child setup."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import wgsextract_cli
from wgsextract_cli import api
from wgsextract_cli.cli.parser import build_parser
from wgsextract_cli.commands.dev.benchmark import _subprocess, execution, runner


def test_dev_benchmark_dispatches_to_task_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[api.DevBenchmarkParams] = []

    def record(params: api.DevBenchmarkParams, **kwargs: object) -> None:
        seen.append(params)

    monkeypatch.setattr(runner, "run_benchmark", record)
    params = api.DevBenchmarkParams(profile="smoke", suite="core")
    result = api.dev.benchmark(params)
    parser, _ = build_parser(lazy=True)
    args = parser.parse_args(
        [
            "dev",
            "benchmark",
            "--profile",
            "smoke",
            "--suite",
            "core",
        ]
    )
    args.func(args)

    assert result.status == "ok"
    assert seen == [params, params]


def test_dev_benchmark_child_pythonpath_preserves_package_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PYTHONPATH", "existing-path")

    env = execution._subprocess_env()

    package_dir = Path(wgsextract_cli.__file__).resolve().parent
    assert env["PYTHONPATH"] == f"{package_dir}{os.pathsep}existing-path"


def test_dev_benchmark_subprocess_uses_loaded_execution_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(execution, "platform", SimpleNamespace(system=lambda: "Darwin"))

    assert not _subprocess._tool_active_for_benchmark("sambamba", "sambamba")
    assert _subprocess._tool_active_for_benchmark("samtools", "samtools")
