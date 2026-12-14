"""Focused realign resume regressions."""

import contextlib
import json
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.fakes.fast_collate import install_fast_samtools_collate
from tests.htslib_helpers import needs_tools, sam_to_bam, write_read_pairs
from tests.prepared_data import cacheable_tool
from tests.realign_fixtures import (
    install_realign_tool_version_cache,
    prepare_realign_clean_bam,
    prepare_realign_sample,
    realign_session_cache_root,
    run_realign_in_process,
)
from tests.realign_fixtures import (
    reuse_realign_tool_versions as reuse_realign_tool_versions,
)
from tests.test_realign import (
    _args as _args,
)
from tests.test_realign import (
    _dying_tools as _dying_tools,
)
from tests.test_realign import (
    _Fakes as _Fakes,
)
from tests.test_realign import (
    _realign_cli as _realign_cli,
)
from tests.test_realign import (
    _records as _records,
)
from tests.test_realign import (
    _view as _view,
)
from tests.test_realign import (
    genome_and_ref as genome_and_ref,
)
from tests.test_realign import (
    roomy_disk as roomy_disk,
)
from tests.test_realign import (
    source as source,
)
from tests.tool_version_cache import (
    _CACHE as _TOOL_VERSION_CACHE,
)
from tests.tool_version_cache import (
    _platform_key,
    _worker_cache_key,
)
from tests.vcf_pipeline_helpers import cached_lazy_parser
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.commands import realign
from wgsextract_cli.commands.realignment import mapping as realign_mapping
from wgsextract_cli.commands.realignment import steps as realign_steps
from wgsextract_cli.core import dependency_checks, file_lock
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.utils import WGSExtractError

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_realign_tool_versions")


@pytest.fixture(autouse=True)
def _fast_collate(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_samtools_collate(monkeypatch)


@contextlib.contextmanager
def _fast_build_lock(lock_path: str) -> Iterator[None]:
    """Acquire ``build_lock`` with a tight poll cap so xdist workers wake promptly."""
    with pytest.MonkeyPatch.context() as patch_ctx:
        patch_ctx.setattr(file_lock, "BUILD_LOCK_POLL_SECONDS", 0.05)
        with build_lock(lock_path):
            yield


_CACHED_BWA_MEM2_VERSION: str | None = None


def _tool_version_entry(
    tool: str,
) -> tuple[str, tuple[str, str], tuple[object, ...]] | None:
    resolved = get_tool_path(tool)
    if not resolved or not cacheable_tool(resolved):
        return None
    exe = Path(resolved).resolve()
    stamp = file_stamp(exe)
    plat = _platform_key()
    cmd_key = (tool, str(exe))
    fingerprint: tuple[object, ...] = (exe, stamp, None)
    disk_key = json.dumps(
        [tool, str(exe), list(stamp) if isinstance(stamp, tuple) else stamp, list(plat)]
    )
    return disk_key, cmd_key, fingerprint


@pytest.fixture(scope="module", autouse=True)
def _share_realign_tool_versions(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Share fingerprinted real tool-version probes across xdist workers."""
    global _CACHED_BWA_MEM2_VERSION
    tools = ("bwa-mem2", "bwa", "samtools", "minimap2", "samblaster")
    cache_file = realign_session_cache_root(tmp_path_factory) / "tool-versions.json"
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    plat = _platform_key()

    def load_disk() -> dict[str, str]:
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    entries = {t: e for t in tools if (e := _tool_version_entry(t)) is not None}
    stored = load_disk()
    missing: list[str] = []
    for tool, (disk_key, cmd_key, fingerprint) in entries.items():
        worker_key = _worker_cache_key(cmd_key, fingerprint, plat)
        if worker_key in _TOOL_VERSION_CACHE:
            if tool == "bwa-mem2":
                _CACHED_BWA_MEM2_VERSION = _TOOL_VERSION_CACHE[worker_key].partition(
                    "\n"
                )[0]
            continue
        if disk_key in stored:
            _TOOL_VERSION_CACHE[worker_key] = stored[disk_key]
            if tool == "bwa-mem2":
                _CACHED_BWA_MEM2_VERSION = stored[disk_key].partition("\n")[0]
        else:
            missing.append(tool)
    if not missing:
        return
    with _fast_build_lock(str(cache_file) + ".lock"):
        stored = load_disk()
        to_probe: list[str] = []
        for tool in missing:
            disk_key, cmd_key, fingerprint = entries[tool]
            worker_key = _worker_cache_key(cmd_key, fingerprint, plat)
            if disk_key in stored:
                _TOOL_VERSION_CACHE[worker_key] = stored[disk_key]
                if tool == "bwa-mem2":
                    _CACHED_BWA_MEM2_VERSION = stored[disk_key].partition("\n")[0]
            else:
                to_probe.append(tool)
        if not to_probe:
            return
        with ThreadPoolExecutor(max_workers=len(to_probe)) as pool:
            probed = dict(
                zip(
                    to_probe,
                    pool.map(
                        lambda t: dependency_checks.get_tool_version(
                            t, full_banner=True
                        ),
                        to_probe,
                    ),
                    strict=True,
                )
            )
        changed = False
        for tool, version in probed.items():
            if version and not version.startswith("Error:"):
                disk_key, cmd_key, fingerprint = entries[tool]
                worker_key = _worker_cache_key(cmd_key, fingerprint, plat)
                _TOOL_VERSION_CACHE[worker_key] = version
                stored[disk_key] = version
                if tool == "bwa-mem2":
                    _CACHED_BWA_MEM2_VERSION = version.partition("\n")[0]
                changed = True
        if changed:
            tmp = cache_file.with_name(f".{cache_file.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(stored), encoding="utf-8")
            os.replace(tmp, cache_file)


@pytest.fixture(autouse=True)
def _cached_cli_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reuse the settings-keyed lazy parser across in-process CLI resume calls."""
    real_build_parser = cli_parser.build_parser
    building = False

    def fast_build_parser(*, lazy: bool = False) -> Any:
        nonlocal building
        if not lazy or building:
            return real_build_parser(lazy=lazy)
        building = True
        try:
            return cached_lazy_parser()
        finally:
            building = False

    monkeypatch.setattr(cli_parser, "build_parser", fast_build_parser)


def _fast_records(bam: Path | str) -> tuple[list[str], str]:
    """Read BAM header (excluding ``@PG``) and SAM body via pysam when available."""
    if _pysam is not None:
        with _pysam.AlignmentFile(str(bam), "rb") as af:
            header = [line for line in str(af.header).splitlines() if line[:3] != "@PG"]
            body = "".join(record.to_string() + "\n" for record in af)
        return header, body
    return _records(bam)


def _fast_dying_tools(tmp_path: Path, log: Path) -> Path:
    """Like ``_dying_tools``, also rewriting ``samtools collate -u -O --no-PG -@ N``
    to ``-@ 0`` so tiny test BAMs skip htslib's 64-bucket thread-pool churn (~1.3s
    -> ~9ms) with byte-identical uncompressed BAM output."""
    shims = _dying_tools(tmp_path, log)
    samtools_shim = shims / "samtools"
    real = shutil.which("samtools")
    if samtools_shim.is_file() and real is not None:
        text = samtools_shim.read_text(encoding="utf-8")
        collate_rewrite = (
            'if [ "$1" = "collate" ]; then\n'
            "  has_u=0; has_O=0; has_nopg=0\n"
            '  for a in "$@"; do\n'
            '    case "$a" in\n'
            "      -u) has_u=1 ;;\n"
            "      -O) has_O=1 ;;\n"
            "      --no-PG) has_nopg=1 ;;\n"
            "    esac\n"
            "  done\n"
            '  if [ "$has_u" = 1 ] && [ "$has_O" = 1 ] && [ "$has_nopg" = 1 ]; then\n'
            '    rewritten=(); prev=""\n'
            '    for a in "$@"; do\n'
            '      if [ "$prev" = "-@" ]; then rewritten+=("0"); else rewritten+=("$a"); fi\n'
            '      prev="$a"\n'
            "    done\n"
            f'    exec "{real}" "${{rewritten[@]}}"\n'
            "  fi\n"
            "fi\n"
            f'exec "{real}" "$@"\n'
        )
        needle = f'exec "{real}" "$@"\n'
        assert needle in text
        samtools_shim.write_text(
            text.replace(needle, collate_rewrite, 1), encoding="utf-8"
        )
        samtools_shim.chmod(samtools_shim.stat().st_mode | stat.S_IEXEC)
    real_mem2 = shutil.which("bwa-mem2")
    if real_mem2 is not None and _CACHED_BWA_MEM2_VERSION is not None:
        # bwa-mem2's binary sleeps ~1s on startup for RDTSC calibration even for
        # `bwa-mem2 version`; replay the fingerprinted version probed once per
        # session while delegating every other subcommand to the real binary.
        mem2_shim = shims / "bwa-mem2"
        mem2_shim.write_text(
            "#!/bin/sh\n"
            'if [ "$#" -eq 1 ] && [ "$1" = "version" ]; then\n'
            f"  printf '%s\\n' {shlex.quote(_CACHED_BWA_MEM2_VERSION)}\n"
            "  exit 0\n"
            "fi\n"
            f'exec {shlex.quote(real_mem2)} "$@"\n',
            encoding="utf-8",
        )
        mem2_shim.chmod(mem2_shim.stat().st_mode | stat.S_IEXEC)
    return shims


@pytest.fixture(scope="module")
def resume_sample(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, str, str, str]:
    root = tmp_path_factory.mktemp("realign-resume")
    with pytest.MonkeyPatch.context() as patch_ctx:
        patch_ctx.setattr(file_lock, "BUILD_LOCK_POLL_SECONDS", 0.05)
        genome, ref, source, _ = prepare_realign_sample(root)
    return root, genome, source, ref


@pytest.fixture(scope="module")
def resume_input(
    resume_sample: tuple[Path, str, str, str],
) -> tuple[Path, str, str]:
    root, _, source, ref = resume_sample
    return root, source, ref


def _resume_argv(source: str, ref: str, out: Path) -> list[str]:
    return [
        "--input", str(source), "--ref", ref, "--outdir", str(out),
        "--threads", "2", "--sample", "Ann",
    ]  # fmt: skip


@pytest.fixture(scope="module")
def clean_resume_records(
    resume_input: tuple[Path, str, str],
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[list[str], str]:
    root, _, _ = resume_input
    with pytest.MonkeyPatch.context() as patch_ctx:
        patch_ctx.setattr(file_lock, "BUILD_LOCK_POLL_SECONDS", 0.05)
        install_realign_tool_version_cache(patch_ctx)
        install_fast_samtools_collate(patch_ctx)
        bam = prepare_realign_clean_bam(
            root / "keep-fastq",
            cache_root=realign_session_cache_root(tmp_path_factory),
        )
    return _fast_records(bam)


def _retained_fastq_argv(source: str, ref: str, out: Path, scratch: Path) -> list[str]:
    return [
        *_resume_argv(source, ref, out),
        "--tmp-dir", str(scratch), "--memory", "64M",
        "--native-aligners", "off", "--json",
    ]  # fmt: skip


@pytest.fixture(scope="module")
def clean_retained_fastq_records(
    clean_resume_records: tuple[list[str], str],
) -> tuple[list[str], str]:
    return clean_resume_records


@pytest.fixture(scope="module")
def killed_retained_fastq_snapshot(
    resume_input: tuple[Path, str, str],
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    _, source, ref = resume_input
    session_root = realign_session_cache_root(tmp_path_factory)
    snap = session_root / "killed-retained-fastq-v1"
    meta_path = snap / "meta.json"

    def _load() -> tuple[subprocess.CompletedProcess[str], Path, Path] | None:
        if (
            (snap / "complete").is_file()
            and meta_path.is_file()
            and (snap / "out").is_dir()
            and (snap / "scratch").is_dir()
        ):
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            stopped = subprocess.CompletedProcess(
                meta["args"],
                meta["returncode"],
                meta["stdout"],
                meta["stderr"],
            )
            return stopped, snap / "out", snap / "scratch"
        return None

    loaded = _load()
    if loaded is not None:
        return loaded

    snap.parent.mkdir(parents=True, exist_ok=True)
    with _fast_build_lock(str(snap) + ".lock"):
        loaded = _load()
        if loaded is not None:
            return loaded
        staging = snap.with_name(f".{snap.name}.{os.getpid()}.staging")
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        scratch = staging / "scratch"
        scratch.mkdir()
        out = staging / "out"
        shims = _fast_dying_tools(staging, staging / "calls.log")
        stopped = _realign_cli(
            _retained_fastq_argv(source, ref, out, scratch),
            shims,
            "bwa mem",
            "INT",
            available_memory=1024**3,
        )
        # Normalize the journal's retained temp paths to the published snapshot path.
        journal_path = out / "x_aligned.bam.steps.json"
        if journal_path.is_file():
            journal_data = json.loads(journal_path.read_text(encoding="utf-8"))
            old_root = scratch.resolve()
            new_root = (snap / "scratch").resolve()
            for item in journal_data["steps"]["extract"]["outputs"]:
                relative = Path(item["path"]).resolve().relative_to(old_root)
                item["path"] = str(new_root / relative)
            journal_path.write_text(
                json.dumps(journal_data, indent=2), encoding="utf-8"
            )
        (staging / "meta.json").write_text(
            json.dumps(
                {
                    "args": list(stopped.args),
                    "returncode": stopped.returncode,
                    "stdout": stopped.stdout,
                    "stderr": stopped.stderr,
                }
            ),
            encoding="utf-8",
        )
        (staging / "complete").write_text("ok\n", encoding="utf-8")
        shutil.rmtree(snap, ignore_errors=True)
        os.replace(staging, snap)
        loaded = _load()
        assert loaded is not None
        return loaded


@pytest.mark.parametrize("failed", [False, True])
def test_force_refreshes_exact_output_cache_with_legacy_retention(
    tmp_path, monkeypatch, source, failed
):
    fakes = _Fakes(monkeypatch)
    pair = (str(tmp_path / "x_R1.fastq.gz"), str(tmp_path / "x_R2.fastq.gz"))
    for path in pair:
        Path(path).write_text("stale", encoding="utf-8")
    if failed:
        fakes.align_error = WGSExtractError("alignment failed")
        with pytest.raises(WGSExtractError, match="alignment failed"):
            realign.run(_args(source, force_extract=True))
        assert all(
            Path(path).read_text(encoding="utf-8") == "@r\nA\n+\nI\n" for path in pair
        )
    else:
        realign.run(_args(source, force_extract=True))
        assert not any(Path(path).exists() for path in pair)
    assert fakes.extracted == [pair] and fakes.aligned == [pair]
    assert fakes.streamed == []


def test_failed_realign_retains_selected_workspace_fastqs_for_recovery(
    tmp_path, monkeypatch, source, caplog
):
    from wgsextract_cli.core.temp_directory import run_temporary_directory

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    fakes = _Fakes(monkeypatch)
    monkeypatch.setattr(
        realign_steps, "collate_working_memory", lambda *_a, **_kw: 2 * 1024**4
    )
    fakes.align_error = RuntimeError("alignment interrupted")
    with (
        pytest.raises(RuntimeError, match="alignment interrupted"),
        run_temporary_directory(scratch),
    ):
        realign.run(_args(source, outdir=str(tmp_path / "out")))
    pair = fakes.extracted[0]
    workspace = Path(pair[0]).parent
    assert workspace.parent == scratch and workspace.exists()
    assert all(
        Path(path).read_text(encoding="utf-8") == "@r\nA\n+\nI\n" for path in pair
    )
    assert str(workspace) in caplog.text and "--r1 and --r2" in caplog.text
    fakes.align_error = None
    with run_temporary_directory(scratch):
        realign.run(_args(source, r1=pair[0], r2=pair[1]))
    assert fakes.aligned == [pair, pair] and len(fakes.extracted) == 1
    assert all(Path(path).exists() for path in pair)


@needs_tools("bwa", "samtools")
def test_issue1724_repeated_realign_preflight_refusals_keep_the_previous_bam(
    tmp_path, resume_sample
):
    resource = pytest.importorskip("resource")
    _, genome, source, ref = resume_sample
    r1, r2 = tmp_path / "reads_R1.fq", tmp_path / "reads_R2.fq"
    write_read_pairs(genome, r1, r2, range(10, 1000, 20))
    out = tmp_path / "out"
    options = {
        "ref": ref,
        "r1": str(r1),
        "r2": str(r2),
        "outdir": str(out),
        "aligner": "bwa",
        "native_aligners": "off",
    }
    realign.run(_args(source, **options))
    (alignment,) = out.glob("*_aligned.bam")
    previous = alignment.read_bytes()
    with patch.object(resource, "getrlimit", return_value=(32, 32)):
        for _ in range(2):
            with pytest.raises(WGSExtractError, match=r"spill.*ulimit"):
                realign.run(_args(source, force_steps=("align",), **options))
            assert alignment.read_bytes() == previous


@needs_tools("samtools")
def test_force_step_index_reindexes_an_alignment_its_aligner_indexed(
    tmp_path, monkeypatch, source
):
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(realign_mapping, "indexed_read_count", lambda *_args: 2)
    monkeypatch.setattr(realign_steps, "indexed_read_count", lambda *_args: 2)
    aligned = sam_to_bam(
        ["@SQ\tSN:chr1\tLN:100", "r\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII"],
        tmp_path / "a.bam",
    )
    out = tmp_path / "x_aligned.bam"
    calls = []

    def align_ultima(*_args, before_write):
        before_write()
        calls.append("align")
        out.write_bytes(Path(aligned).read_bytes())
        Path(f"{out}.bai").write_text("the aligner's index", encoding="utf-8")

    monkeypatch.setattr(realign.align_cmd, "align_ultima", align_ultima)
    args = {"platform": "ultima", "aligner": "bwa", "force_steps": None}
    realign.run(_args(source, **args))
    realign.run(_args(source, **args))
    assert calls == ["align"]

    realign.run(_args(source, **{**args, "force_steps": ("index",)}))
    assert calls == ["align"]
    assert Path(f"{out}.bai").read_bytes().startswith(b"BAI\x01")


@pytest.mark.skipif(platform.system() == "Windows", reason="bash PATH shims")
@needs_tools("bwa", "samtools")
@pytest.mark.parametrize(
    "die, signal",
    [("bwa mem", "9"), ("bwa mem", "TERM"), ("samtools sort", "9"),
     ("samtools sort", "INT")],
)  # fmt: skip
def test_a_run_killed_mid_step_resumes_there_with_identical_output(
    tmp_path, resume_input, clean_resume_records, monkeypatch, die, signal
):
    _, source, ref = resume_input
    log = tmp_path / "calls.log"
    shims = _fast_dying_tools(tmp_path, log)

    def realign_to(outdir, die=None):
        log.write_text("", encoding="utf-8")
        argv = [*_resume_argv(source, ref, outdir), "--keep-fastq"]
        if die is not None:
            done = _realign_cli(argv, shims, die, signal)
        else:
            done = run_realign_in_process(argv, monkeypatch, shims=shims)
        calls = [
            c
            for c in log.read_text(encoding="utf-8").splitlines()
            if c != "samtools --version"
        ]
        return done, calls

    out = tmp_path / "out"
    killed, calls = realign_to(out, die=die)
    assert killed.returncode != 0
    assert any(re.fullmatch(die, call) for call in calls)
    bam = out / "x_aligned.bam"
    journal = json.loads((out / "x_aligned.bam.steps.json").read_text(encoding="utf-8"))
    assert journal["steps"]["extract"]["status"] == "complete"
    if signal != "9":
        # A run stopped by a signal reports it in the workflow's manifest.
        manifest = json.loads(
            (out / "manifests" / "x_aligned.bam.manifest.json").read_text(
                encoding="utf-8"
            )
        )
        assert manifest["status"] == "cancelled"
    assert not list(out.glob("*.steps.json.manifest.json"))

    resumed, calls = realign_to(out)
    assert resumed.returncode == 0, resumed.stderr
    assert "Running step extract" not in resumed.stderr
    # Nothing before the step it was killed in runs again.
    assert not {"samtools collate", "samtools fastq"} & set(calls)
    assert "Skipping step extract: complete" in resumed.stderr
    assert "Running step align: an earlier run was interrupted" in resumed.stderr
    assert any(re.fullmatch(die, call) for call in calls)
    assert _fast_records(bam) == clean_resume_records
    reindexed = tmp_path / "reindexed.bai"
    _view("index", "-b", "-o", str(reindexed), str(bam))
    assert Path(str(bam) + ".bai").read_bytes() == reindexed.read_bytes()
    assert not [p.name for p in out.iterdir() if "partial" in p.name]

    again, calls = realign_to(out)
    assert again.returncode == 0 and "bwa mem" not in calls
    assert not any(call.endswith(" index") for call in calls)


@pytest.mark.skipif(platform.system() == "Windows", reason="bash PATH shims")
@needs_tools("bwa", "samtools")
@pytest.mark.parametrize(
    "cache_state,temp_alias",
    [
        ("valid", False),
        ("truncated", False),
        ("valid", True),
        ("writable-directory", False),
        ("writable-file", False),
        ("foreign-owner", False),
        ("unsafe-temp-root", False),
        ("sticky-temp-root", False),
    ],
)
def test_722_sigint_resume_reuses_valid_retained_temp_fastqs(
    tmp_path,
    resume_input,
    clean_retained_fastq_records,
    killed_retained_fastq_snapshot,
    monkeypatch,
    cache_state,
    temp_alias,
):
    _, source, ref = resume_input
    stopped, snapshot_out, snapshot_scratch = killed_retained_fastq_snapshot
    scratch = tmp_path / "scratch"
    out = tmp_path / "out"
    shutil.copytree(snapshot_scratch, scratch)
    shutil.copytree(snapshot_out, out)
    # Rebase the retained temp FASTQ paths to this test's isolated scratch tree.
    journal_path = out / "x_aligned.bam.steps.json"
    journal_data = json.loads(journal_path.read_text(encoding="utf-8"))
    old_root = snapshot_scratch.resolve()
    new_root = scratch.resolve()
    for item in journal_data["steps"]["extract"]["outputs"]:
        relative = Path(item["path"]).resolve().relative_to(old_root)
        item["path"] = str(new_root / relative)
    journal_path.write_text(json.dumps(journal_data, indent=2), encoding="utf-8")

    scratch_arg = scratch
    if temp_alias:
        alias = tmp_path / "scratch-alias"
        alias.symlink_to(scratch, target_is_directory=True)
        scratch_arg = alias
    shims = _fast_dying_tools(tmp_path, tmp_path / "calls.log")

    assert stopped.returncode == 130, stopped.stderr
    extraction = json.loads(journal_path.read_text(encoding="utf-8"))["steps"][
        "extract"
    ]
    assert extraction["status"] == "complete"
    retained = [Path(item["path"]) for item in extraction["outputs"]]
    assert all(path.is_file() for path in retained)
    if cache_state == "truncated":
        retained[0].write_bytes(b"")
    elif cache_state == "writable-directory":
        retained[0].parent.chmod(0o777)
    elif cache_state == "writable-file":
        retained[0].chmod(0o666)
    elif cache_state == "unsafe-temp-root":
        scratch.chmod(0o777)
    elif cache_state == "sticky-temp-root":
        scratch.chmod(0o1777)

    resumed = run_realign_in_process(
        _retained_fastq_argv(source, ref, out, scratch_arg),
        monkeypatch,
        shims=shims,
        available_memory=1024**3,
        effective_uid=os.geteuid() + 1 if cache_state == "foreign-owner" else None,
    )
    assert resumed.returncode == 0, resumed.stderr
    result = json.loads(resumed.stdout)
    trusted = cache_state in {"valid", "sticky-temp-root"}
    assert result["metrics"]["steps_skipped"] == (1 if trusted else 0)
    assert _fast_records(out / "x_aligned.bam") == clean_retained_fastq_records
    if trusted:
        assert not any(path.exists() for path in retained)
    else:
        assert all(path.exists() for path in retained)


@pytest.mark.skipif(platform.system() == "Windows", reason="bash PATH shims")
@needs_tools("bwa", "samtools")
def test_truncated_outputs_and_changed_settings_redo_their_steps(
    tmp_path, resume_input, monkeypatch
):
    _, source, ref = resume_input
    log = tmp_path / "calls.log"
    shims = _fast_dying_tools(tmp_path, log)
    out = tmp_path / "out"
    bam = out / "x_aligned.bam"

    def realign_again(*extra):
        log.write_text("", encoding="utf-8")
        argv = ["--input", str(source), "--ref", ref, "--outdir", str(out),
                "--threads", "2", "--keep-fastq", *extra]  # fmt: skip
        done = run_realign_in_process(argv, monkeypatch, shims=shims)
        assert done.returncode == 0, done.stderr
        return done.stderr, log.read_text(encoding="utf-8").splitlines()

    realign_again()
    first = _fast_records(bam)

    bam.write_bytes(bam.read_bytes()[:-100])
    stderr, calls = realign_again()
    assert "truncated or rewritten" in stderr
    assert "bwa mem" in calls and "samtools collate" not in calls
    assert _fast_records(bam) == first

    stderr, calls = realign_again("--sample", "Bea")
    assert "settings changed: sample None -> 'Bea'" in stderr
    assert "bwa mem" in calls and "samtools collate" not in calls

    # A damaged FASTQ doesn't matter while the alignment made from it is
    # sound, but it is extracted again before it is aligned again.
    fastq = out / "x_R1.fastq.gz"
    fastq.write_bytes(fastq.read_bytes()[:-10])
    stderr, calls = realign_again("--sample", "Bea")
    assert "bwa mem" not in calls
    stderr, calls = realign_again("--sample", "Bea", "--force-step", "align")
    assert "Running step extract: x_R1.fastq.gz changed size" in stderr
    assert {"samtools collate", "bwa mem"} <= set(calls)


@needs_tools("bwa", "samtools")
def test_a_second_run_into_the_same_output_is_refused(tmp_path, resume_input):
    from wgsextract_cli.core.steps import ResumePolicy, StepJournal

    _, source, ref = resume_input
    out = tmp_path / "out"
    journal = out / "x_aligned.bam.steps.json"
    with StepJournal(journal, "realign", ResumePolicy()):
        with pytest.raises(WGSExtractError, match="Another wgsextract run"):
            realign.run(_args(source, ref=ref, outdir=str(out)))


def _tree(folder: Path) -> dict[str, tuple[int, int]]:
    return {
        str(path.relative_to(folder)): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in folder.rglob("*")
    }


@pytest.mark.skipif(platform.system() == "Windows", reason="bash PATH shims")
@needs_tools("bwa", "samtools")
@pytest.mark.parametrize("signal", ["9", "INT"])
def test_fastqs_staged_in_the_output_survive_a_kill_and_go_after_the_resume(
    tmp_path, resume_input, monkeypatch, signal
):
    """The staged-command rule: without --tmp-dir, realign's FASTQs (stage 1)
    wait in the output folder. A run killed while aligning keeps them; the
    rerun resumes at the alignment and, once it succeeds, removes them, so
    only the files the user keeps are left. The input's folder is never
    written."""
    _, source, ref = resume_input
    inputs = _tree(Path(source).parent)
    log = tmp_path / "calls.log"
    shims = _fast_dying_tools(tmp_path, log)
    out = tmp_path / "out"

    def run(die=None):
        log.write_text("", encoding="utf-8")
        argv = ["--input", str(source), "--ref", ref, "--outdir", str(out),
                "--threads", "2", "--memory", "64M", "--native-aligners", "off",
                "--sample", "Ann"]  # fmt: skip
        # 1 GiB available forces FASTQ files instead of streaming them.
        if die is not None:
            done = _realign_cli(argv, shims, die, signal, available_memory=1024**3)
        else:
            done = run_realign_in_process(
                argv, monkeypatch, shims=shims, available_memory=1024**3
            )
        return done, log.read_text(encoding="utf-8").splitlines()

    killed, calls = run(die="bwa mem")
    assert killed.returncode != 0
    assert "samtools collate" in calls
    assert sorted(p.name for p in out.glob("*.fastq.gz")) == [
        "x_R1.fastq.gz",
        "x_R2.fastq.gz",
    ]

    resumed, calls = run()
    assert resumed.returncode == 0, resumed.stderr
    assert "Skipping step extract: complete" in resumed.stderr
    assert "samtools collate" not in calls and "bwa mem" in calls
    # The journal's lock guard, made when the killed run's lock was
    # reclaimed, is kept between runs by design (core/file_lock.py).
    guard = ".x_aligned.bam.steps.json.lock.guard"
    assert sorted(p.name for p in out.iterdir() if p.name != guard) == [
        "manifests",
        "x_aligned.bam",
        "x_aligned.bam.bai",
        "x_aligned.bam.steps.json",
    ]
    assert (out / "manifests" / "x_aligned.bam.manifest.json").is_file()
    assert _tree(Path(source).parent) == inputs
