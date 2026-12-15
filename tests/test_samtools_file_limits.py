"""Regression coverage for #1724 (samtools sort/merge descriptor limits)."""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import needs_htslib, needs_tools, sam_to_bam, write_fasta
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.commands.alignment.output import run_streamed_alignment
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.alignment.samtools_commands import (
    check_samtools_merge_fds,
    estimated_sort_spills,
)
from wgsextract_cli.core.atomic_output import atomic_output_mode
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.file_limits import raise_nofile_limit

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL


def _get_pysam() -> Any | None:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        try:
            import pysam as mod
        except ImportError:  # pragma: no cover - Windows/minimal fallback
            _PYSAM_MOD = None
        else:
            _PYSAM_MOD = mod
    return _PYSAM_MOD


def _resolve_pinned_tool(tool: str) -> Path | None:
    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_tool(exe: str, expected: Path | None, path_env: str) -> bool:
    if expected is None:
        return False
    try:
        candidate = (
            shutil.which(exe, path=path_env)
            if os.sep not in exe and "/" not in exe
            else exe
        )
        return bool(candidate and Path(candidate).resolve() == expected)
    except OSError:
        return False


def _same_cwd(cwd: Any) -> bool:
    if cwd is None:
        return True
    if not isinstance(cwd, str) or not cwd:
        return False
    candidate = Path(cwd)
    try:
        if not candidate.is_dir():
            return False
        return candidate.resolve() == Path.cwd().resolve()
    except OSError:
        return False


@pytest.fixture(autouse=True)
def _fast_file_limits_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    from tests.vcf_pipeline_helpers import install_cached_build_parser

    install_cached_build_parser(monkeypatch)
    samtools_expected = _resolve_pinned_tool("samtools")
    trusted: list[Any] = []
    if _get_pysam() is not None and samtools_expected is not None:
        prev_spawn = process_registry.ProcessRegistry.spawn

        def _spawn(
            self: process_registry.ProcessRegistry,
            key: str,
            command: Sequence[Any],
            *,
            new_group: bool = True,
            factory: Any = None,
            **kwargs: Any,
        ) -> Any:
            if (
                factory is None
                and not kwargs.get("shell")
                and kwargs.get("executable") is None
                and isinstance(command, Sequence)
                and not isinstance(command, (str, bytes))
                and len(command) >= 5
                and isinstance(command[0], str)
                and kwargs.get("stdin") in (None, subprocess.DEVNULL)
                and kwargs.get("stderr") != subprocess.STDOUT
                and _same_cwd(kwargs.get("cwd"))
            ):
                env = kwargs.get("env")
                if (
                    isinstance(env, Mapping)
                    and isinstance(env.get("PATH"), str)
                    and _matches_tool(command[0], samtools_expected, env["PATH"])
                ):
                    str_args: list[str] = []
                    for part in command[1:]:
                        raw = os.fspath(part) if isinstance(part, os.PathLike) else part
                        if not isinstance(raw, str):
                            str_args = []
                            break
                        str_args.append(raw)
                    out_text: str | None = None
                    pysam = _get_pysam()
                    # Intercept explicit `--no-PG` header reads only (delegate plain `view -H`).
                    if (
                        pysam is not None
                        and len(str_args) == 4
                        and str_args[0] == "view"
                        and str_args[1:3] in (["--no-PG", "-H"], ["-H", "--no-PG"])
                    ):
                        target = str_args[3]
                        if (
                            target
                            and not target.startswith("-")
                            and Path(target).is_file()
                        ):
                            with _PYSAM_LOCK:
                                prev = pysam.set_verbosity(0)
                                try:
                                    with pysam.AlignmentFile(target, "rb") as af:
                                        out_text = str(af.header)
                                except (OSError, ValueError):
                                    out_text = None
                                finally:
                                    pysam.set_verbosity(prev)
                    elif (
                        pysam is not None
                        and len(str_args) == 6
                        and str_args[0] == "view"
                        and str_args[1:3] in (["--no-PG", "-H"], ["-H", "--no-PG"])
                        and str_args[3] == "-T"
                    ):
                        ref_path, target = str_args[4], str_args[5]
                        if (
                            target
                            and not target.startswith("-")
                            and Path(target).is_file()
                            and Path(ref_path).is_file()
                        ):
                            mode = "rc" if target.endswith(".cram") else "rb"
                            with _PYSAM_LOCK:
                                prev = pysam.set_verbosity(0)
                                try:
                                    with pysam.AlignmentFile(
                                        target, mode, reference_filename=ref_path
                                    ) as af:
                                        out_text = str(af.header)
                                except (OSError, ValueError):
                                    out_text = None
                                finally:
                                    pysam.set_verbosity(prev)
                    if out_text is not None:
                        is_text = bool(
                            kwargs.get("text")
                            or kwargs.get("universal_newlines")
                            or kwargs.get("encoding")
                            or kwargs.get("errors")
                        )
                        stdout_stream, stdout_data = _deliver_stream(
                            kwargs.get("stdout"),
                            out_text,
                            text=is_text,
                            fallback_stream=sys.stdout,
                        )
                        stderr_stream, stderr_data = _deliver_stream(
                            kwargs.get("stderr"),
                            "",
                            text=is_text,
                            fallback_stream=sys.stderr,
                        )
                        return _CompletedProcess(
                            [str(part) for part in command],
                            0,
                            stdout=stdout_stream,
                            stderr=stderr_stream,
                            stdout_data=stdout_data,
                            stderr_data=stderr_data,
                        )
            return prev_spawn(
                self, key, command, new_group=new_group, factory=factory, **kwargs
            )

        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
        trusted.append(_spawn)

    install_session_probe_cache(
        monkeypatch, tmp_path_factory, trusted_spawns=tuple(trusted)
    )


@pytest.mark.parametrize(
    ("soft", "hard", "denied", "expected"),
    [
        (256, 1024, False, 1024),
        (256, None, False, 4096),
        (8192, None, False, 8192),
        (256, 1024, True, 256),
    ],
)
def test_issue1724_raise_only_the_soft_nofile_limit(
    soft: int, hard: int | None, denied: bool, expected: int
) -> None:
    resource = pytest.importorskip("resource")
    if hard is None:
        hard = resource.RLIM_INFINITY
    with (
        patch.object(resource, "getrlimit", return_value=(soft, hard)),
        patch.object(
            resource, "setrlimit", side_effect=ValueError if denied else None
        ) as set_limit,
    ):
        assert raise_nofile_limit() == expected
    if expected > soft:
        set_limit.assert_called_once_with(resource.RLIMIT_NOFILE, (expected, hard))
    elif not denied:
        set_limit.assert_not_called()


def test_issue1724_estimates_peak_spills_not_total_temp_files() -> None:
    mib = 1024**2
    # 40 full buffers, each of 4 MiB, plus an uncertain partial batch.
    decoded = 160 * mib + 1
    assert estimated_sort_spills(decoded, 4, mib, consolidates=False) == 164
    assert estimated_sort_spills(decoded, 4, mib, consolidates=True) == 41
    assert estimated_sort_spills(10 * decoded, 4, mib, consolidates=True) == 64


def test_issue1724_merge_counts_all_inputs_against_effective_limit() -> None:
    resource = pytest.importorskip("resource")
    with patch.object(resource, "getrlimit", return_value=(32, 32)):
        check_samtools_merge_fds(16)
        with pytest.raises(WGSExtractError, match=r"17 input files.*32.*ulimit"):
            check_samtools_merge_fds(17)


@needs_htslib
@pytest.mark.parametrize(
    "staged", [False, pytest.param(True, marks=needs_tools("samblaster"))]
)
def test_issue1724_rejected_alignment_preserves_output_and_does_not_start_journal(
    tmp_path: Path, staged: bool
) -> None:
    resource = pytest.importorskip("resource")
    output = tmp_path / "aligned.bam"
    index = output.with_suffix(".bam.bai")
    output.write_bytes(b"previous alignment")
    index.write_bytes(b"previous index")
    journal = tmp_path / "alignment.running"
    with (
        patch.object(resource, "getrlimit", return_value=(32, 32)),
        atomic_output_mode(False),
    ):
        for _ in range(2):
            with pytest.raises(WGSExtractError, match=r"spill.*ulimit"):
                run_streamed_alignment(
                    ["samtools", "view", "-h", str(output)],
                    str(output),
                    threads="1",
                    memory="1M",
                    fmt="BAM",
                    ref="",
                    duplicates=None,
                    expected_reads=1,
                    input_bytes=1024**3,
                    staged_mode=staged,
                    index_suffixes=(".bwt",),
                    before_write=journal.touch,
                )
    assert not journal.exists()
    assert output.read_bytes() == b"previous alignment"
    assert index.read_bytes() == b"previous index"


@needs_htslib
def test_issue1724_tiny_cram_region_can_sort_under_low_limit(tmp_path: Path) -> None:
    resource = pytest.importorskip("resource")
    reference = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 10000})
    rng = random.Random(1724)
    cram = tmp_path / "input.cram"
    pysam = _get_pysam()
    if pysam is not None:
        bam_path = tmp_path / "input.bam"
        header = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [{"SN": "chr1", "LN": 10000}],
        }
        seq = "A" * 100
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                with pysam.AlignmentFile(str(bam_path), "wbu", header=header) as out:
                    rec = pysam.AlignedSegment(out.header)
                    rec.flag = 0
                    rec.reference_id = 0
                    rec.mapping_quality = 60
                    rec.cigar = [(0, 100)]
                    rec.query_sequence = seq
                    for i in range(1, 6000):
                        rec.query_name = f"read{i}"
                        rec.reference_start = i - 1
                        rec.query_qualities = pysam.qualitystring_to_array(
                            "".join(rng.choices("!#%+5?ABDEFGI", k=100))
                        )
                        out.write(rec)
            finally:
                pysam.set_verbosity(prev)
        subprocess.run(
            [
                "samtools",
                "view",
                "-O",
                "CRAM,level=0",
                "-T",
                str(reference),
                "-o",
                str(cram),
                str(bam_path),
            ],
            check=True,
            timeout=30,
        )
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                pysam.index(str(cram))
            finally:
                pysam.set_verbosity(prev)
    else:
        lines = ["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:10000"]
        lines += [
            f"read{i}\t0\tchr1\t{i}\t60\t100M\t*\t0\t0\t{'A' * 100}\t"
            + "".join(rng.choices("!#%+5?ABDEFGI", k=100))
            for i in range(1, 6000)
        ]
        bam = sam_to_bam(lines, tmp_path / "input.bam")
        subprocess.run(
            [
                "samtools",
                "view",
                "-O",
                "CRAM,level=0",
                "-T",
                str(reference),
                "-o",
                str(cram),
                bam,
            ],
            check=True,
            timeout=30,
        )
        subprocess.run(["samtools", "index", str(cram)], check=True, timeout=30)
    with patch.object(resource, "getrlimit", return_value=(32, 32)):
        run_wgsextract(
            "reads", "sort", "--input", str(cram), "--ref", str(reference),
            "--outdir", str(tmp_path), "--threads", "1", "--memory", "1M",
            "--region", "chr1:1-1",
        )  # fmt: skip
    sorted_cram = tmp_path / "input_sorted.cram"
    if pysam is not None:
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                with pysam.AlignmentFile(
                    str(sorted_cram), "rc", reference_filename=str(reference)
                ) as af:
                    count = sum(1 for _ in af)
            finally:
                pysam.set_verbosity(prev)
        assert count == 1
    else:
        result = subprocess.check_output(
            ["samtools", "view", "-c", "-T", str(reference), str(sorted_cram)],
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        assert int(result) == 1


@needs_htslib
def test_issue1724_real_sort_preflight_under_low_nofile_limit(tmp_path: Path) -> None:
    pytest.importorskip("resource")
    seq, qual = "ACGT" * 25, "I" * 100
    records = 60_000
    source = tmp_path / "decoded.bam"
    pysam = _get_pysam()
    if pysam is not None:
        header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": "chr1", "LN": 100000}]}
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                with pysam.AlignmentFile(str(source), "wbu", header=header) as out:
                    rec = pysam.AlignedSegment(out.header)
                    rec.query_name = "read"
                    rec.flag = 0
                    rec.reference_id = 0
                    rec.mapping_quality = 60
                    rec.cigar = [(0, 100)]
                    rec.query_sequence = seq
                    rec.query_qualities = pysam.qualitystring_to_array(qual)
                    for i in range(records, 0, -1):
                        rec.reference_start = i - 1
                        out.write(rec)
            finally:
                pysam.set_verbosity(prev)
    else:
        lines = ["@SQ\tSN:chr1\tLN:100000"]
        lines += [
            f"read\t0\tchr1\t{i}\t60\t100M\t*\t0\t0\t{seq}\t{qual}"
            for i in range(records, 0, -1)
        ]
        compressed = sam_to_bam(lines, tmp_path / "reverse.bam")
        subprocess.run(
            ["samtools", "view", "-u", "-o", str(source), compressed],
            check=True,
            timeout=30,
        )
    output = tmp_path / "sorted.bam"
    script = """
import json
import resource
import subprocess
import sys
from pathlib import Path

from wgsextract_cli.core.alignment.samtools_commands import get_sam_sort_cmd
from wgsextract_cli.core.errors import WGSExtractError

source, output = sys.argv[1:]
decoded_bytes = 4 * Path(source).stat().st_size
resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
refused_msg = None
try:
    get_sam_sort_cmd(
        output, threads="1", memory="1M", write_index=True,
        decoded_bytes=decoded_bytes,
    )
except WGSExtractError as exc:
    refused_msg = str(exc)
exists_after_refusal = Path(output).exists()

command = get_sam_sort_cmd(
    output, threads="1", memory="4M", write_index=True,
    decoded_bytes=decoded_bytes,
)
sorted_proc = subprocess.run(
    [*command, source], capture_output=True, text=True, encoding="utf-8", check=True
)
print(json.dumps({
    "refused_msg": refused_msg,
    "exists_after_refusal": exists_after_refusal,
    "sort_stderr": sorted_proc.stderr,
}))
"""
    combined = subprocess.run(
        [sys.executable, "-c", script, str(source), str(output)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    payload = json.loads(combined.stdout)
    assert payload["refused_msg"] is not None
    assert "spill files" in payload["refused_msg"]
    assert "ulimit -Sn" in payload["refused_msg"]
    assert not payload["exists_after_refusal"]
    assert re.search(r"merging from [1-9]\d* files", payload["sort_stderr"])

    if pysam is not None:
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                stats = pysam.idxstats(str(output))
            finally:
                pysam.set_verbosity(prev)
    else:
        stats = subprocess.check_output(
            ["samtools", "idxstats", str(output)],
            text=True,
            encoding="utf-8",
            timeout=30,
        )
    assert f"chr1\t100000\t{records}\t0" in stats.splitlines()
    assert output.with_suffix(".bam.bai").is_file()


@needs_htslib
def test_issue1724_highly_compressed_alignment_does_not_undercount_spills(
    tmp_path: Path,
) -> None:
    resource = pytest.importorskip("resource")
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 10000})
    seq, qual = "A" * 10_000, "I" * 10_000
    cram = tmp_path / "in.cram"
    pysam = _get_pysam()
    if pysam is not None:
        header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": "chr1", "LN": 10000}]}
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                with pysam.AlignmentFile(
                    str(cram), "wc", header=header, reference_filename=str(ref)
                ) as out:
                    rec = pysam.AlignedSegment(out.header)
                    rec.flag = 0
                    rec.reference_id = 0
                    rec.reference_start = 0
                    rec.mapping_quality = 60
                    rec.cigar = [(0, 10_000)]
                    rec.query_sequence = seq
                    rec.query_qualities = pysam.qualitystring_to_array(qual)
                    for i in range(3000):
                        rec.query_name = f"read{i}"
                        out.write(rec)
            finally:
                pysam.set_verbosity(prev)
    else:
        lines = ["@SQ\tSN:chr1\tLN:10000"]
        lines.extend(
            f"read{i}\t0\tchr1\t1\t60\t10000M\t*\t0\t0\t{seq}\t{qual}"
            for i in range(3000)
        )
        bam = sam_to_bam(lines, tmp_path / "in.bam")
        subprocess.run(
            ["samtools", "view", "-C", "-T", str(ref), "-o", str(cram), bam],
            check=True,
            timeout=30,
        )
    with (
        patch.object(resource, "getrlimit", return_value=(32, 32)),
        pytest.raises(WGSExtractError, match=r"spill files.*32.*ulimit"),
    ):
        run_wgsextract(
            "reads", "sort", "--input", str(cram), "--ref", str(ref), "--outdir",
            str(tmp_path), "--threads", "1", "--memory", "2M",
        )  # fmt: skip
    assert not (tmp_path / "in_sorted.cram").exists()
