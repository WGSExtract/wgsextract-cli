"""Chain annotation forwards CADD's published resource options to its child."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from tests._vcf_cli_helpers import install_cached_build_parser
from tests.cli_helpers import run_wgsextract
from tests.fakes.in_process_cli import run_cli_in_process
from tests.htslib_helpers import needs_tools
from tests.reference_fixture_helpers import reference_for_vcf
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.commands.annotate import chain as chain_mod
from wgsextract_cli.core import process_registry, utils
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.workspace_activity import WORKSPACE_LEASE_ARGUMENT

pytestmark = needs_tools("samtools", "bcftools", "bgzip", "tabix")

_CADD_HEADER = "#Chrom\tPos\tRef\tAlt\tRawScore\tPHRED"
_SUPPORTED_SPAWN_KEYS = frozenset(
    {"stdout", "stderr", "stdin", "text", "encoding", "errors", "env", "cwd"}
)


class _InProcessCliProcess:
    """Minimal Popen-compatible handle returned to production ``run_command``."""

    def __init__(self, returncode: int, stdout: str, stderr: str) -> None:
        self.pid = 0
        self.returncode = returncode
        self.stdin = None
        self.stdout = None
        self.stderr = None
        self._stdout = stdout
        self._stderr = stderr

    def poll(self) -> int:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return self.returncode

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass

    def communicate(
        self, input: str | None = None, timeout: float | None = None
    ) -> tuple[str, str]:
        del input, timeout
        return self._stdout, self._stderr


@pytest.fixture(autouse=True)
def _in_process_chain_cadd(
    monkeypatch: pytest.MonkeyPatch, reuse_tool_versions: None
) -> None:
    del reuse_tool_versions
    install_cached_build_parser(monkeypatch)
    real_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        key: str,
        command: Any,
        **kwargs: Any,
    ) -> Any:
        if (
            isinstance(command, (list, tuple))
            and len(command) >= 3
            and isinstance(command[0], str)
            and command[0] == sys.executable
            and command[1] == "-m"
            and command[2] == "wgsextract_cli.main"
            and all(isinstance(part, str) for part in command)
            and set(kwargs).issubset(_SUPPORTED_SPAWN_KEYS)
            and kwargs.get("stdout") is subprocess.PIPE
            and kwargs.get("stderr") is subprocess.PIPE
            and kwargs.get("stdin") is None
            and kwargs.get("text") is True
            and kwargs.get("encoding", "utf-8") == "utf-8"
            and kwargs.get("errors", "replace") == "replace"
        ):
            env = kwargs.get("env")
            cwd = kwargs.get("cwd")
            valid_env = (
                isinstance(env, Mapping)
                and isinstance(env.get("PATH"), str)
                and all(
                    isinstance(k, str) and isinstance(v, str) for k, v in env.items()
                )
            )
            if cwd is None:
                valid_cwd = True
            elif isinstance(cwd, (str, os.PathLike)):
                raw_cwd = os.fspath(cwd)
                valid_cwd = (
                    isinstance(raw_cwd, str)
                    and bool(raw_cwd)
                    and Path(raw_cwd).is_dir()
                )
            else:
                valid_cwd = False
            if valid_env and valid_cwd:
                tokens = list(command[3:])
                admitted_by = None
                if tokens and tokens[0].startswith(WORKSPACE_LEASE_ARGUMENT):
                    admitted_by = tokens.pop(0)[len(WORKSPACE_LEASE_ARGUMENT) :]
                code, out, err = run_cli_in_process(
                    tokens,
                    env=env,
                    cwd=cwd,
                    admitted_by=admitted_by,
                )
                return _InProcessCliProcess(code, out, err)
        return real_spawn(self, key, command, **kwargs)

    real_run_command = utils.run_command

    def _chain_run_command(command: Any, **kwargs: Any) -> Any:
        if "env" not in kwargs:
            kwargs["env"] = dict(os.environ)
        return real_run_command(command, **kwargs)

    monkeypatch.setattr(chain_mod, "run_command", _chain_run_command)
    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


@pytest.fixture(scope="module")
def _cadd_inputs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from tests.fixture_cache_paths import shared_basetemp_cache
    from tests.vcf_annotation_helpers import SAMPLE_ROWS, _sample, _tsv

    cache_root = shared_basetemp_cache(tmp_path_factory, "chain-cadd")
    cache_root.mkdir(parents=True, exist_ok=True)
    ready = cache_root / ".ready"
    if not ready.is_file():
        with build_lock(str(cache_root / ".build.lock")):
            if not ready.is_file():
                sample = _sample(cache_root, SAMPLE_ROWS)
                downloads = cache_root / "downloads"
                downloads.mkdir(parents=True, exist_ok=True)
                _tsv(
                    downloads / "cadd_hg38.tsv.gz",
                    _CADD_HEADER,
                    ["1 100 C T 2.5 24.1"],
                )
                _tsv(
                    downloads / "cadd_indel_hg38.tsv.gz",
                    _CADD_HEADER,
                    ["1 400 CA C 4.2 31"],
                )
                reference_for_vcf(cache_root / "genomes" / "hg38.fa.gz", sample)
                ready.write_text("ok\n", encoding="utf-8")
    return cache_root


@pytest.mark.parametrize("with_indels", [False, True])
def test_1093_chain_cadd_applies_the_resolved_snv_and_indel_resources(
    tmp_path: Path, with_indels: bool, _cadd_inputs: Path
) -> None:
    from tests.vcf_annotation_helpers import _query

    library = tmp_path / "lib"
    resources = library / "downloads"
    genomes = library / "genomes"
    resources.mkdir(parents=True)
    genomes.mkdir(parents=True)

    sample_dir = tmp_path / "in"
    sample_dir.mkdir()
    sample = sample_dir / "sample.vcf.gz"
    for suffix in ("", ".tbi"):
        shutil.copy2(
            _cadd_inputs / "in" / f"sample.vcf.gz{suffix}", f"{sample}{suffix}"
        )
    shutil.copy2(
        _cadd_inputs / "downloads" / "cadd_hg38.tsv.gz",
        resources / "cadd_hg38.tsv.gz",
    )
    if with_indels:
        shutil.copy2(
            _cadd_inputs / "downloads" / "cadd_indel_hg38.tsv.gz",
            resources / "cadd_indel_hg38.tsv.gz",
        )
    for suffix in ("", ".fai", ".gzi"):
        shutil.copy2(
            _cadd_inputs / "genomes" / f"hg38.fa.gz{suffix}",
            genomes / f"hg38.fa.gz{suffix}",
        )

    output = tmp_path / "out"
    run_wgsextract(
        "annotate", "chain", "--vcf-input", str(sample), "--ref", str(library),
        "--annotations", "cadd", "--outdir", str(output),
    )  # fmt: skip
    scores = dict(
        row.split(":", 1)
        for row in _query(output / "chain_annotated.vcf.gz", "%ID:%CADD_PHRED\n")
    )
    assert scores["snv"] == "24.1"
    assert scores["del"] == ("31" if with_indels else ".")
    assert not list(output.glob("chain_step_*"))
