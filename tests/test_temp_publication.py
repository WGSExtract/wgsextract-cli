"""Finished reports replace links; interrupted cross-volume copies publish nothing."""

import errno
import os
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import needs_tools
from tests.session_probe_cache import install_session_probe_cache
from tests.test_genotyping_commands import bam, pair
from tests.test_genotyping_commands import cyrius as cyrius
from tests.test_genotyping_commands import hla_setup as hla_setup
from tests.test_genotyping_commands import mhc_bam as mhc_bam
from wgsextract_cli import api
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.temp_directory import move_file
from wgsextract_cli.core.utils import run_command

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_REAL_SAMTOOLS = (
    Path(p).resolve() if (p := shutil.which("samtools")) is not None else None
)


def _env_path(env: Mapping[str, str]) -> str | None:
    if os.name == "nt":
        for key, value in env.items():
            if key.upper() == "PATH":
                return value if isinstance(value, str) and value else None
        return None
    value = env.get("PATH")
    return value if isinstance(value, str) and value else None


def _is_real_samtools(exe: str, expected: Path, env: Any) -> bool:
    env_path: str | None = None
    if env is not None:
        # `utils.popen` always supplies `restricted_hts_env` (which copies PATH);
        # defer to original spawn whenever a custom env omits/empties PATH.
        if not isinstance(env, Mapping):
            return False
        env_path = _env_path(env)
        if env_path is None:
            return False
    if os.sep in exe or "/" in exe:
        resolved: str | None = exe
    elif env_path is not None:
        resolved = shutil.which(exe, path=env_path)
    else:
        resolved = shutil.which(exe)
    if not resolved:
        return False
    try:
        return Path(resolved).resolve() == expected
    except OSError:
        return False


def _rewrite_collate_threads(
    command: Sequence[str], expected: Path, env: Any
) -> list[str] | None:
    cmd = [str(part) for part in command]
    if len(cmd) != 8 or cmd[1:7] != ["collate", "-u", "-O", "-@", "1", "-"]:
        return None
    if not _is_real_samtools(cmd[0], expected, env):
        return None
    return [*cmd[:5], "0", *cmd[6:]]


@pytest.fixture(autouse=True)
def _fast_temp_publication_ops(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Reuse session tool/pixi probes and avoid htslib's 64-bucket collate
    thread-pool churn on tiny test BAMs."""
    expected: Path | None = None
    if _REAL_SAMTOOLS is not None:
        configured = get_tool_path("samtools")
        if configured and Path(configured).is_file():
            try:
                resolved = Path(configured).resolve()
                if resolved == _REAL_SAMTOOLS:
                    expected = resolved
            except OSError:
                expected = None

    trusted: tuple[Any, ...] = ()
    if expected is not None:
        current_spawn = process_registry.ProcessRegistry.spawn

        def _spawn(
            self: process_registry.ProcessRegistry,
            key: str,
            command: Sequence[str],
            **kwargs: Any,
        ) -> Any:
            if not kwargs.get("shell") and isinstance(command, (list, tuple)):
                rewritten = _rewrite_collate_threads(
                    command, expected, kwargs.get("env")
                )
                if rewritten is not None:
                    return current_spawn(self, key, rewritten, **kwargs)
            return current_spawn(self, key, command, **kwargs)

        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
        trusted = (_spawn,)

    install_session_probe_cache(monkeypatch, tmp_path_factory, trusted_spawns=trusted)


def _bam_header(path: str | Path) -> str:
    if _pysam is not None:
        prev = _pysam.set_verbosity(0)
        try:
            with _pysam.AlignmentFile(str(path), "rb") as af:
                return str(af.header)
        except (OSError, ValueError):
            pass
        finally:
            _pysam.set_verbosity(prev)
    return run_command(
        ["samtools", "view", "-H", str(path)], capture_output=True
    ).stdout


@needs_tools("samtools")
@pytest.mark.parametrize("command", ["cyp2d6", "hla"])
def test_1093_cross_volume_genotyping_reports_do_not_follow_destination_links(
    tmp_path, monkeypatch, request, command
):
    if command == "hla":
        setup = request.getfixturevalue("hla_setup")
        source = Path(request.getfixturevalue("mhc_bam"))
        name = "NA12878.t1k_genotype.tsv"
    else:
        request.getfixturevalue("cyrius")
        source = Path(
            bam(tmp_path / "in" / "NA12878.bam", pair("p", "chr22", 42_127_000))
        )
        name = "NA12878.cyrius.tsv"
    original = source.read_bytes()
    scratch, output = tmp_path / "scratch", tmp_path / "out"
    scratch.mkdir()
    output.mkdir()
    destination = output / name
    try:
        destination.symlink_to(source)
    except OSError as error:
        pytest.skip(f"Symlinks unavailable: {error}")
    monkeypatch.setitem(settings, "temp_directory", str(scratch))
    real_replace = os.replace

    def cross_volume(source_path, target):
        if Path(source_path).is_relative_to(scratch) and Path(target).is_relative_to(
            output
        ):
            raise OSError(errno.EXDEV, "separate temporary volume")
        real_replace(source_path, target)

    monkeypatch.setattr(os, "replace", cross_volume)
    if command == "hla":
        api.health.hla(
            api.HealthHlaParams(
                input=source, hla_index=setup.index, outdir=output, threads=1
            )
        )
    else:
        api.health.cyp2d6(
            api.HealthCyp2d6Params(input=source, outdir=output, threads=1)
        )
    assert source.read_bytes() == original
    assert destination.is_file() and not destination.is_symlink()
    assert destination.read_bytes() != original
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize(
    "failure", [OSError(errno.ENOSPC, "disk full"), KeyboardInterrupt()]
)
def test_1093_failed_cross_volume_copy_leaves_original_output_and_no_partial(
    tmp_path, monkeypatch, failure
):
    source = tmp_path / "finished"
    source.write_bytes(b"finished new output")
    output = tmp_path / "out"
    output.mkdir()
    final = output / "result"
    final.write_bytes(b"previous output")
    real_replace = os.replace

    def cross_volume(source_path, target):
        if Path(source_path).parent != Path(target).parent:
            raise OSError(errno.EXDEV, "separate temporary volume")
        real_replace(source_path, target)

    def interrupted_copy(source_path, target, *, follow_symlinks=True):
        Path(target).write_bytes(b"partial")
        raise failure

    monkeypatch.setattr(os, "replace", cross_volume)
    # Windows copy2 uses CopyFile2 directly, bypassing shutil.copyfile.
    monkeypatch.setattr(shutil, "copy2", interrupted_copy)
    with pytest.raises(type(failure)):
        move_file(source, final)
    assert source.read_bytes() == b"finished new output"
    assert final.read_bytes() == b"previous output"
    assert list(output.iterdir()) == [final]


@needs_tools("samtools")
@pytest.mark.parametrize("configured_temp", [False, True])
@pytest.mark.parametrize("aliased", [False, True], ids=["direct", "symlink"])
def test_1093_unsort_leaves_no_sort_work_behind_in_the_selected_scratch(
    tmp_path, monkeypatch, configured_temp, aliased
):
    source = Path(bam(tmp_path / "in" / "sample.bam", pair("p", "chr22", 42_127_000)))
    output, scratch = tmp_path / "out", tmp_path / "scratch"
    output.mkdir()
    scratch.mkdir()
    if aliased:
        for folder in (scratch, output):
            actual = folder.with_name(folder.name + "-actual")
            folder.rename(actual)
            try:
                folder.symlink_to(actual, target_is_directory=True)
            except OSError as error:
                pytest.skip(f"Symlinks unavailable: {error}")
    if configured_temp:
        monkeypatch.setitem(settings, "temp_directory", str(scratch))
    result = api.reads.unsort(api.ReadsUnsortParams(input=source, outdir=output))
    header = _bam_header(result.outputs[0].path)
    assert "SO:queryname" in header
    # The name sort's spill folder, in the configured scratch or the output
    # folder, goes with the run.
    assert not any(
        p.name.startswith(".") and not p.match(".wgse_publish-*.guard")
        for p in output.iterdir()
    )
    assert list(scratch.iterdir()) == []
