"""Y-lineage decisions and resume in the comprehensive workflow."""

import json
import os
import shutil
import subprocess
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.in_process_cli import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import sam_to_bam
from tests.prepared_data import cacheable_tool
from tests.test_analyze_workflows import FakeSteps
from tests.test_analyze_workflows import fake as fake
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.ydna.yleaf_native.trees import tree_metadata

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_PYSAM_LOCK = threading.Lock()
_REAL_BUILD_PARSER = cli_parser.build_parser
_LAZY_PARSER_CACHE: dict[tuple[tuple[str, str], ...], tuple[Any, Any]] = {}


def _cached_lazy_parser() -> tuple[Any, Any]:
    # FakeSteps writes per-test tmp_path entries into state_directory,
    # reference_library, *_path, and vep_cache_directory; none affect
    # `analyze comprehensive` parser construction.
    key = tuple(
        sorted(
            (k, repr(v))
            for k, v in settings.items()
            if k not in ("state_directory", "reference_library", "vep_cache_directory")
            and not k.endswith("_path")
        )
    )
    cached = _LAZY_PARSER_CACHE.get(key)
    if cached is None:
        cached = _REAL_BUILD_PARSER(lazy=True)
        _LAZY_PARSER_CACHE[key] = cached
    return cached


def _resolve_regular_tool(tool_name: str) -> Path | None:
    configured = get_tool_path(tool_name)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_resolved(
    exe: str, expected: Path | None, env: Mapping[str, str] | None = None
) -> bool:
    if expected is None:
        return False
    if env is not None and not os.path.isabs(exe):
        return False
    try:
        has_sep = os.sep in exe or (os.altsep is not None and os.altsep in exe)
        candidate = exe if has_sep else shutil.which(exe)
        return bool(candidate) and Path(candidate).resolve() == expected
    except OSError:
        return False


def _run_pysam_samtools(
    cmd: list[str],
    samtools_path: Path | None,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str, str] | None:
    if (
        _pysam is None
        or len(cmd) < 2
        or not _matches_resolved(cmd[0], samtools_path, env)
    ):
        return None
    args = cmd[1:]
    if args[0] == "--version":
        return None
    if len(args) == 3 and args[0] == "view" and args[1] == "-H":
        target = args[2]
        if target == "-" or not Path(target).is_file():
            return None
        mode = "rc" if target.lower().endswith(".cram") else "rb"
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                with _pysam.AlignmentFile(target, mode, check_sq=False) as af:
                    return (0, str(af.header), "")
            except (OSError, ValueError):
                return None
            finally:
                _pysam.set_verbosity(prev)
    if len(args) == 2 and args[0] == "quickcheck":
        target = args[1]
        if target == "-" or not Path(target).is_file():
            return None
        mode = "rc" if target.lower().endswith(".cram") else "rb"
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                with _pysam.AlignmentFile(target, mode, check_sq=False):
                    return (0, "", "")
            except (OSError, ValueError):
                return None
            finally:
                _pysam.set_verbosity(prev)
    if len(args) == 2 and args[0] == "faidx":
        target = args[1]
        if target == "-" or not Path(target).is_file():
            return None
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                _pysam.faidx(target)
                return (0, "", "")
            except (OSError, ValueError):
                return None
            finally:
                _pysam.set_verbosity(prev)
    if len(args) == 3 and args[0] == "faidx" and not args[1].startswith("-"):
        target, region = args[1], args[2]
        if target == "-" or not Path(target).is_file() or region.startswith("-"):
            return None
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                with _pysam.FastaFile(target) as ff:
                    contig = region.split(":", 1)[0]
                    if contig not in ff.references:
                        return (
                            1,
                            f">{region}\n",
                            f"[faidx] Failed to fetch sequence in {region}\n",
                        )
                    seq = ff.fetch(region=region)
                return (0, f">{region}\n{seq}\n", "")
            except (OSError, ValueError, KeyError):
                return None
            finally:
                _pysam.set_verbosity(prev)
    return None


@pytest.fixture(autouse=True)
def _fast_y_resume_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reuse the lazy CLI parser and handle read-only samtools probes via pysam."""

    def _cached_build_parser(*, lazy: bool = False) -> tuple[Any, Any]:
        if not lazy:
            return _REAL_BUILD_PARSER(lazy=lazy)
        return _cached_lazy_parser()

    monkeypatch.setattr(cli_parser, "build_parser", _cached_build_parser)

    if _pysam is None:
        return
    samtools_path = _resolve_regular_tool("samtools")
    if samtools_path is None:
        return

    prev_spawn = process_registry.ProcessRegistry.spawn
    prev_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[subprocess.Popen[Any]]) -> None:
        real = [proc for proc in processes if getattr(proc, "pid", 0) > 0]
        if real:
            prev_terminate(real)

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = [str(part) for part in cmd]
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        if same_cwd and stdin in (None, subprocess.DEVNULL):
            result = _run_pysam_samtools(cmd_list, samtools_path, kwargs.get("env"))
            if result is not None:
                code, stdout_text, stderr_text = result
                text = bool(kwargs.get("text") or kwargs.get("encoding"))
                stdout_target = kwargs.get("stdout")
                stderr_target = kwargs.get("stderr")
                if stderr_target == subprocess.STDOUT:
                    stdout_text += stderr_text
                    stderr_text = ""
                    stderr_target = None
                out_stream, out_data = _deliver_stream(
                    stdout_target, stdout_text, text=text, fallback_stream=None
                )
                err_stream, err_data = _deliver_stream(
                    stderr_target, stderr_text, text=text, fallback_stream=None
                )
                proc = _CompletedProcess(
                    cmd_list,
                    code,
                    out_stream,
                    err_stream,
                    stdout_data=out_data,
                    stderr_data=err_data,
                )
                proc.pid = -1
                return proc
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


@pytest.fixture(scope="module")
def bam(tmp_path_factory: pytest.TempPathFactory) -> str:
    """A read-only header-only BAM shared across workers under basetemp."""
    if not get_tool_path("samtools"):
        pytest.skip("samtools missing")
    cache_dir = shared_basetemp_cache(tmp_path_factory, "analyze-y-resume")
    root = cache_dir / "header-bam"
    target = root / "sample.bam"
    marker = root / "complete"
    if not (marker.is_file() and target.is_file() and Path(f"{target}.bai").is_file()):
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"header-bam.{os.getpid()}.staging"
        with build_lock(str(root) + ".lock"):
            if not (
                marker.is_file()
                and target.is_file()
                and Path(f"{target}.bai").is_file()
            ):
                shutil.rmtree(root, ignore_errors=True)
                shutil.rmtree(staging, ignore_errors=True)
                staging.mkdir(parents=True)
                staged_bam = staging / "sample.bam"
                if _pysam is not None:
                    header = {
                        "HD": {"VN": "1.6", "SO": "coordinate"},
                        "SQ": [{"SN": "chr1", "LN": 10000}],
                        "RG": [{"ID": "rg", "SM": "S"}],
                    }
                    with _PYSAM_LOCK:
                        with _pysam.AlignmentFile(str(staged_bam), "wb", header=header):
                            pass
                        _pysam.index(str(staged_bam))
                else:
                    sam_to_bam(
                        [
                            "@HD\tVN:1.6\tSO:coordinate",
                            "@SQ\tSN:chr1\tLN:10000",
                            "@RG\tID:rg\tSM:S",
                        ],
                        staged_bam,
                    )
                (staging / "complete").touch()
                staging.rename(root)
    return str(target)


def test_1215_stale_info_cache_does_not_skip_y_lineage(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    out = tmp_path / "o"
    out.mkdir()
    cache = out / f"{Path(bam).name}.wgse_info.json"
    cache.write_text(json.dumps({"gender": "Female"}), encoding="utf-8")
    fake.leave_info_cache = True
    run = fake.run("--input", bam, "--outdir", str(out), "--skip-calling")
    assert run.code == 0
    assert run.ran == ["info", "mt-haplogroup", "y-haplogroup"]
    assert json.loads(cache.read_text(encoding="utf-8"))["gender"] == "Female"


@pytest.mark.parametrize(
    ("tree_id", "module"),
    [
        ("ftdna", "polarity"),
        ("isogg", "polarity"),
        # PR #2676 review: yleaf-yfull-v14.06.0-2 repacks positions, same version.
        ("yfull", "positions"),
        ("yfull", "tree"),
    ],
)
def test_issue1168_updated_module_pin_reruns_y_lineage_on_resume(
    fake: FakeSteps,
    bam: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tree_id: str,
    module: str,
) -> None:
    fake.settings["y_tree"] = tree_id
    args = ("--input", bam, "--outdir", str(tmp_path / "out"), "--skip-calling")
    spec = tree_metadata(tree_id)["modules"][module]
    first = fake.run(*args)
    assert first.code == 0
    assert first.ran == ["info", "mt-haplogroup", "y-haplogroup"]
    assert fake.run(*args).ran == []

    # Simulate upgrading only the bundled module pin, not the underlying tree.
    monkeypatch.setitem(spec, "sha256", "0" * 64)
    resumed = fake.run(*args)
    assert resumed.code == 0
    assert resumed.ran == ["y-haplogroup"]
    assert fake.run(*args).ran == []
