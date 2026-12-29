"""Focused realign streaming regressions."""

import contextlib
import json
import logging
import os
import platform
import shutil
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.parabricks import FakeParabricks
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from tests.prepared_data import cacheable_tool
from tests.realign_fixtures import (
    _BWA_INDEX_SUFFIXES,
    _BWA_MEM2_INDEX_SUFFIXES,
    atomic_prepared_dir,
    copy_prepared_tree,
    prepare_realign_sample,
    realign_session_cache_root,
)
from tests.realign_fixtures import (
    reuse_realign_tool_versions as reuse_realign_tool_versions,
)
from tests.test_realign import (
    _args as _args,
)
from tests.test_realign import (
    _Fakes as _Fakes,
)
from tests.test_realign import (
    _old_alignment as _old_alignment,
)
from tests.test_realign import (
    _view as _view,
)
from tests.test_realign import (
    _visible as _visible,
)
from tests.test_realign import (
    _write_realign_reference as _write_realign_reference,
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
from wgsextract_cli.commands.alignment import common, preparation, short_reads
from wgsextract_cli.commands.reads import realign
from wgsextract_cli.commands.realignment import steps as realign_steps
from wgsextract_cli.core import dependency_checks, file_lock, parabricks
from wgsextract_cli.core.alignment import memory as alignment_memory
from wgsextract_cli.core.atomic_output import atomic_output_mode
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.utils import WGSExtractError, run_command

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_realign_tool_versions")


def _read_sam(path: str | Path, *, header: bool = False, ref: str | None = None) -> str:
    """Read BAM/CRAM header or SAM body in-process via pysam, falling back to samtools."""
    target = str(path)
    if _pysam is not None:
        mode = "rc" if target.endswith(".cram") else "rb"
        kwargs = {"reference_filename": ref} if ref is not None else {}
        with _pysam.AlignmentFile(target, mode, **kwargs) as af:
            if header:
                return str(af.header)
            return "".join(record.to_string() + "\n" for record in af)
    args = ["view"]
    if header:
        args.append("-H")
    if ref is not None:
        args.extend(["-T", ref])
    args.append(target)
    return _view(*args)


def _session_tool_version_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return realign_session_cache_root(tmp_path_factory) / "tool-versions.json"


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


@contextlib.contextmanager
def _fast_build_lock(lock_path: str) -> Iterator[None]:
    """Acquire ``build_lock`` with a tight poll cap so xdist workers wake promptly."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(file_lock, "BUILD_LOCK_POLL_SECONDS", 0.05)
        with build_lock(lock_path):
            yield


@pytest.fixture(scope="module", autouse=True)
def _share_realign_tool_versions(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Share fingerprinted real tool-version probes across xdist workers."""
    tools = ("bwa-mem2", "bwa", "samtools", "minimap2", "samblaster")
    cache_file = _session_tool_version_file(tmp_path_factory)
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
            continue
        if disk_key in stored:
            _TOOL_VERSION_CACHE[worker_key] = stored[disk_key]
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
                changed = True
        if changed:
            tmp = cache_file.with_name(f".{cache_file.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(stored), encoding="utf-8")
            os.replace(tmp, cache_file)


def test_existing_fastqs_are_reused_and_kept(tmp_path, monkeypatch, source):
    fakes = _Fakes(monkeypatch)
    pair = (str(tmp_path / "x_R1.fq.gz"), str(tmp_path / "x_R2.fq.gz"))
    for path in pair:
        Path(path).write_text("reads", encoding="utf-8")

    realign.run(_args(source))

    assert fakes.extracted == [] and fakes.aligned == [pair]
    assert all(Path(p).read_text(encoding="utf-8") == "reads" for p in pair)


@needs_tools("samtools")
def test_mem2_realign_prepares_missing_fai_before_index_preflight(
    tmp_path, monkeypatch, source
):
    fakes = _Fakes(monkeypatch)
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 8 * 1024**3)
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\nACGT\n", encoding="utf-8")
    pair = (str(tmp_path / "r1.fq"), str(tmp_path / "r2.fq"))
    for path in pair:
        Path(path).write_text("@r\nA\n+\nI\n", encoding="utf-8")
    assert not Path(str(ref) + ".fai").exists()
    assert not Path(str(ref) + ".ann").exists()

    realign.run_realign(
        _args(source, ref=str(ref), aligner="bwa-mem2", r1=pair[0], r2=pair[1])
    )

    assert Path(str(ref) + ".fai").read_text(encoding="utf-8").split("\t")[:2] == [
        "chr1",
        "4",
    ]
    assert fakes.aligned == [pair]


def test_force_extract_streams_without_touching_existing_fastqs(
    tmp_path, monkeypatch, source
):
    fakes = _Fakes(monkeypatch)
    for name in ("x_R1.fastq.gz", "x_R2.fastq.gz"):
        (tmp_path / name).write_text("stale", encoding="utf-8")
    outdir = tmp_path / "out"

    realign.run(_args(source, outdir=str(outdir), force_extract=True))

    pair = (str(outdir / "x_R1.fastq.gz"), str(outdir / "x_R2.fastq.gz"))
    assert fakes.extracted == [] and fakes.aligned == [pair]
    assert fakes.streamed[0]["read_paths"] == [str(source)]
    assert not any(Path(p).exists() for p in pair)
    # The pair beside the input is not this run's to delete.
    assert (tmp_path / "x_R1.fastq.gz").read_text(encoding="utf-8") == "stale"


def test_reads_passed_in_are_aligned_and_never_deleted(tmp_path, monkeypatch, source):
    fakes = _Fakes(monkeypatch)
    r1 = tmp_path / "reads.fq"
    r1.write_text("reads", encoding="utf-8")

    realign.run(_args(source, r1=str(r1)))

    assert fakes.extracted == [] and fakes.aligned == [(str(r1), None)]
    assert r1.exists()
    with pytest.raises(WGSExtractError, match="--r2"):
        realign.run(_args(source, r1=str(r1), r2=str(tmp_path / "gone.fq")))


@pytest.mark.parametrize("error", [WGSExtractError("boom"), KeyboardInterrupt()])
def test_failed_extraction_leaves_no_truncated_fastqs(
    tmp_path, monkeypatch, source, error
):
    fakes = _Fakes(monkeypatch)

    def truncated(_input, r1, r2, **_kwargs):
        Path(r1).write_text("@r\nAC", encoding="utf-8")
        raise error

    monkeypatch.setattr(realign_steps, "alignments_to_fastq", truncated)
    with pytest.raises(type(error)):
        realign.run(_args(source, keep_fastq=True))
    assert list(tmp_path.glob("*.fastq.gz")) == []
    assert fakes.aligned == []


def test_failed_alignment_keeps_fastqs_for_the_rerun(tmp_path, monkeypatch, source):
    fakes = _Fakes(monkeypatch)
    fakes.align_error = WGSExtractError("bwa alignment failed")
    with pytest.raises(WGSExtractError, match="bwa alignment failed"):
        realign.run(_args(source, keep_fastq=True))
    pair = (str(tmp_path / "x_R1.fastq.gz"), str(tmp_path / "x_R2.fastq.gz"))
    assert all(Path(p).is_file() for p in pair)

    fakes.align_error = None
    realign.run(_args(source))
    assert fakes.extracted == [pair] and fakes.aligned == [pair, pair]
    # Reused, not extracted by this run: left in place.
    assert all(Path(p).is_file() for p in pair)


@pytest.mark.parametrize("error", [WGSExtractError("boom"), KeyboardInterrupt()])
def test_stream_failure_leaves_no_fastqs_or_collate_spills(monkeypatch, source, error):
    fakes = _Fakes(monkeypatch)
    fakes.align_error = error
    with pytest.raises(type(error)):
        realign.run(_args(source))
    assert fakes.extracted == [] and len(fakes.streamed) == 1
    assert list(source.parent.glob("*.fastq.gz")) == []
    assert list(source.parent.glob(".collate_*")) == []


@pytest.fixture(scope="module")
def filtered_alignments(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[str, str, str, str, int]:
    root = tmp_path_factory.mktemp("filtered-alignments")
    has_bwa = realign.align_cmd.get_tool_path("bwa") is not None
    has_mem2 = realign.align_cmd.get_tool_path("bwa-mem2") is not None
    tools = ["samtools"]
    names = [
        "new/ref.fa",
        "new/ref.fa.fai",
        "old/filtered.bam",
        "old/filtered.bam.bai",
        "old/encode.fa",
        "old/encode.fa.fai",
        "old/filtered.cram",
        "old/filtered.cram.crai",
    ]
    if has_bwa:
        tools.append("bwa")
        names.extend(f"new/ref.fa{suffix}" for suffix in _BWA_INDEX_SUFFIXES)
    if has_mem2:
        tools.append("bwa-mem2")
        names.extend(f"new/ref.fa{suffix}" for suffix in _BWA_MEM2_INDEX_SUFFIXES)

    def build(dest: Path) -> None:
        genome, ref = _write_realign_reference(dest)
        source, _ = _old_alignment(dest, genome)
        records = _read_sam(source).splitlines()
        extra = []
        for flag in (0x100, 0x800):
            fields = records[0].split("\t")
            fields[1] = str(int(fields[1]) | flag)
            extra.append("\t".join(fields))
        extra.append(
            f"singleton\t73\told1\t1\t60\t100M\t*\t0\t0\t{genome[:100]}\t{'I' * 100}"
        )
        tie = records[0].split("\t")
        tie[10] = "!" * len(tie[10])
        extra.append("\t".join(tie))
        bam = sam_to_bam(
            [*_read_sam(source, header=True).splitlines(), *records, *extra],
            dest / "old" / "filtered.bam",
        )
        input_ref = str(write_fasta(dest / "old" / "encode.fa", {"old1": genome}))
        cram = dest / "old" / "filtered.cram"
        run_command(["samtools", "view", "-C", "-T", input_ref, "-o", cram, bam])
        run_command(["samtools", "index", cram])
        if has_bwa:
            run_command(["bwa", "index", ref])
        if has_mem2:
            run_command(["bwa-mem2", "index", ref])

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(file_lock, "BUILD_LOCK_POLL_SECONDS", 0.05)
        cached = atomic_prepared_dir(
            [
                b"realign-filtered-alignments-v1",
                f"bwa={has_bwa}|mem2={has_mem2}".encode("ascii"),
            ],
            tools,
            tuple(names),
            build,
            cache_root=realign_session_cache_root(tmp_path_factory),
        )
    if cached is not None:
        copy_prepared_tree(cached, root)
    else:
        build(root)
    return (
        str(root / "old" / "filtered.bam"),
        str(root / "old" / "filtered.cram"),
        str(root / "new" / "ref.fa"),
        str(root / "old" / "encode.fa"),
        151,
    )


@pytest.fixture(scope="module")
def paired_files_baselines(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[
    Path,
    dict[tuple[str, bool, bool], tuple[str, str]],
    Path,
]:
    session_root = (
        realign_session_cache_root(tmp_path_factory) / "streaming-paired-baselines"
    )
    session_root.mkdir(parents=True, exist_ok=True)
    return tmp_path_factory.mktemp("paired-files-baselines"), {}, session_root


def _publish_extracted_fastqs(files_dir: Path, fastq_target: Path) -> None:
    if (fastq_target / "complete").is_file():
        return
    with _fast_build_lock(str(fastq_target) + ".lock"):
        if (fastq_target / "complete").is_file():
            return
        fq_stage = fastq_target.with_name(f".{fastq_target.name}.{os.getpid()}.staging")
        shutil.rmtree(fq_stage, ignore_errors=True)
        fq_stage.mkdir(parents=True)
        for name in ("filtered_R1.fastq.gz", "filtered_R2.fastq.gz"):
            shutil.copy2(files_dir / name, fq_stage / name)
        (fq_stage / "complete").write_text("ok\n", encoding="utf-8")
        shutil.rmtree(fastq_target, ignore_errors=True)
        os.replace(fq_stage, fastq_target)


def _shared_paired_baseline(
    baselines_root: Path,
    session_root: Path,
    *,
    aligner: str,
    markdup: bool,
    cram: bool,
    bam: str,
    encoded: str,
    ref: str,
    input_ref: str,
) -> tuple[str, str]:
    """Compute or load one session-shared file-mode baseline across xdist workers,
    guaranteeing real file-mode extraction runs for both BAM and CRAM formats."""
    entry = session_root / f"{aligner}-{int(markdup)}"
    body_file = entry / "body.sam"
    header_file = entry / "header.sam"
    fastq_own = session_root / ("fastq-cram" if cram else "fastq-bam")
    fastq_other = session_root / ("fastq-bam" if cram else "fastq-cram")

    def _load_entry() -> tuple[str, str] | None:
        if (
            (entry / "complete").is_file()
            and body_file.is_file()
            and header_file.is_file()
        ):
            return (
                body_file.read_text(encoding="utf-8"),
                header_file.read_text(encoding="utf-8"),
            )
        return None

    def _run_file_baseline(
        files_dir: Path, *, extract_from_cram: bool, reuse_from: Path | None
    ) -> tuple[str, str]:
        shutil.rmtree(files_dir, ignore_errors=True)
        files_dir.mkdir(parents=True, exist_ok=True)
        if reuse_from is not None:
            for name in ("filtered_R1.fastq.gz", "filtered_R2.fastq.gz"):
                shutil.copy2(reuse_from / name, files_dir / name)
        realign.run(
            _args(
                encoded if extract_from_cram else bam,
                ref=ref,
                input_ref=input_ref if extract_from_cram else None,
                aligner=aligner,
                outdir=str(files_dir),
                keep_fastq=True,
                **({"native_aligners": "off"} if aligner == "minimap2" else {}),
            )
        )
        files = files_dir / "filtered_aligned.bam"
        return _read_sam(files), _read_sam(files, header=True)

    cached = _load_entry()
    if cached is not None and (fastq_own / "complete").is_file():
        return cached

    if cached is None:
        with _fast_build_lock(str(entry) + ".lock"):
            cached = _load_entry()
            if cached is None:
                files_dir = baselines_root / f"{aligner}-{int(markdup)}-{int(cram)}"
                own_ready = (fastq_own / "complete").is_file()
                other_ready = (fastq_other / "complete").is_file()
                if own_ready and other_ready:
                    files_body, files_header = _run_file_baseline(
                        files_dir, extract_from_cram=False, reuse_from=fastq_own
                    )
                else:
                    # Extract from this test's format first if not yet exercised;
                    # otherwise exercise the still-untested format.
                    extract_cram = cram if not own_ready else (not cram)
                    files_body, files_header = _run_file_baseline(
                        files_dir, extract_from_cram=extract_cram, reuse_from=None
                    )
                    _publish_extracted_fastqs(
                        files_dir,
                        session_root / ("fastq-cram" if extract_cram else "fastq-bam"),
                    )
                staging = entry.with_name(f".{entry.name}.{os.getpid()}.staging")
                shutil.rmtree(staging, ignore_errors=True)
                staging.mkdir(parents=True)
                (staging / "body.sam").write_text(files_body, encoding="utf-8")
                (staging / "header.sam").write_text(files_header, encoding="utf-8")
                (staging / "complete").write_text("ok\n", encoding="utf-8")
                shutil.rmtree(entry, ignore_errors=True)
                os.replace(staging, entry)
                cached = (files_body, files_header)

    # Guarantee this format's real file-mode extraction ran even if another xdist
    # worker already built every (aligner, markdup) baseline from the other format.
    if not (fastq_own / "complete").is_file():
        with _fast_build_lock(str(fastq_own) + ".lock"):
            if not (fastq_own / "complete").is_file():
                fmt_dir = baselines_root / f"extract-{'cram' if cram else 'bam'}"
                fmt_body, _ = _run_file_baseline(
                    fmt_dir, extract_from_cram=cram, reuse_from=None
                )
                assert fmt_body == cached[0]
                fq_stage = fastq_own.with_name(
                    f".{fastq_own.name}.{os.getpid()}.staging"
                )
                shutil.rmtree(fq_stage, ignore_errors=True)
                fq_stage.mkdir(parents=True)
                for name in ("filtered_R1.fastq.gz", "filtered_R2.fastq.gz"):
                    shutil.copy2(fmt_dir / name, fq_stage / name)
                (fq_stage / "complete").write_text("ok\n", encoding="utf-8")
                shutil.rmtree(fastq_own, ignore_errors=True)
                os.replace(fq_stage, fastq_own)

    return cached


@needs_tools("samtools")
@pytest.mark.parametrize("cram", [False, True], ids=["bam", "cram"])
@pytest.mark.parametrize("markdup", [False, True], ids=["auto-marker", "markdup"])
@pytest.mark.parametrize("aligner", ["bwa", "bwa-mem2", "minimap2"])
def test_paired_stream_body_matches_files_including_discarded_reads(
    tmp_path,
    filtered_alignments,
    paired_files_baselines,
    monkeypatch,
    ram,
    cram,
    markdup,
    aligner,
):
    if realign.align_cmd.get_tool_path(aligner) is None:
        pytest.skip(f"{aligner} unavailable")
    # Exercise both streaming memory checks even on runners with little free RAM.
    ram(16 * 1024**3)
    bam, encoded, ref, input_ref, pairs = filtered_alignments
    source = encoded if cram else bam
    if markdup:
        original = realign.align_cmd.get_tool_path
        for module in (realign.align_cmd, common, preparation, short_reads):
            monkeypatch.setattr(
                module,
                "get_tool_path",
                lambda tool: None if tool == "samblaster" else original(tool),
            )
    baselines_root, baselines, session_root = paired_files_baselines
    key = (aligner, markdup, cram)
    if key not in baselines:
        baselines[key] = _shared_paired_baseline(
            baselines_root,
            session_root,
            aligner=aligner,
            markdup=markdup,
            cram=cram,
            bam=bam,
            encoded=encoded,
            ref=ref,
            input_ref=input_ref,
        )
    files_body, files_header = baselines[key]

    realign.run(
        _args(
            source,
            ref=ref,
            input_ref=input_ref if cram else None,
            aligner=aligner,
            outdir=str(tmp_path / "stream"),
            keep_fastq=False,
            **({"native_aligners": "off"} if aligner == "minimap2" else {}),
        )
    )
    stream = tmp_path / "stream" / "filtered_aligned.bam"
    body = _read_sam(stream)
    assert body == files_body
    assert len(body.splitlines()) == pairs * 2
    assert "singleton" not in body
    header = _read_sam(stream, header=True)
    if aligner == "minimap2":
        # #1125: the default run never extracted a seekable mate pair.
        assert ".fastq.gz" not in header
    else:
        assert "-p " in header
    assert ".fastq.gz" in files_header
    assert not list((tmp_path / "stream").glob("*.fastq.gz"))
    assert not list((tmp_path / "stream").glob(".collate_*"))


@needs_tools("minimap2", "samtools")
def test_1125_minimap2_memory_fallback_keeps_extraction_step(
    tmp_path, monkeypatch, caplog
):
    _, ref, source, pairs = prepare_realign_sample(tmp_path, bwa_index=False)
    monkeypatch.setattr(realign_steps, "available_memory", lambda: 256 * 1024**2)
    with caplog.at_level(logging.INFO):
        realign.run(
            _args(
                source,
                ref=ref,
                aligner="minimap2",
                outdir=tmp_path / "fallback",
                native_aligners="off",
            )
        )
    alignment = tmp_path / "fallback" / "x_aligned.bam"
    assert len(_read_sam(alignment).splitlines()) == pairs * 2
    assert ".fastq.gz" in _read_sam(alignment, header=True)
    assert "does not fit available RAM" in caplog.text


@needs_tools("minimap2", "samtools")
def test_1125_forced_minimap2_extract_replaces_cached_mates(tmp_path):
    _, ref, source, pairs = prepare_realign_sample(tmp_path, bwa_index=False)
    outdir = tmp_path / "out"
    options = {
        "ref": ref,
        "aligner": "minimap2",
        "outdir": outdir,
        "native_aligners": "off",
    }
    realign.run(_args(source, **options, keep_fastq=True))
    for path in outdir.glob("*.fastq.gz"):
        path.write_bytes(b"stale FASTQ")
    realign.run(_args(source, **options, force_steps=("extract",)))
    assert not list(outdir.glob("*.fastq.gz"))
    assert len(_read_sam(outdir / "x_aligned.bam").splitlines()) == pairs * 2


@needs_tools("minimap2", "samtools")
def test_1125_failed_late_memory_fallback_keeps_previous_alignment(
    tmp_path, monkeypatch, caplog
):
    _, ref, source, _ = prepare_realign_sample(tmp_path, bwa_index=False)
    outdir = tmp_path / "out"
    output = outdir / "x_aligned.bam"
    options = {
        "ref": ref,
        "aligner": "minimap2",
        "outdir": outdir,
        "native_aligners": "off",
    }
    with atomic_output_mode(True):
        realign.run(_args(source, **options))
        original = output.read_bytes()
        monkeypatch.setattr(realign_steps, "available_memory", lambda: 8 * 1024**3)
        monkeypatch.setattr(short_reads, "available_memory", lambda: 256 * 1024**2)
        replace_file = os.replace
        blocked_path = outdir / "x_R1.fastq.gz"

        def refuse_publish(src, dst, **kwargs):
            if Path(dst) == blocked_path:
                raise PermissionError(f"could not publish {blocked_path.name}")
            return replace_file(src, dst, **kwargs)

        monkeypatch.setattr(os, "replace", refuse_publish)
        with pytest.raises(PermissionError, match="could not publish x_R1"):
            realign.run(_args(source, **options, sample="new-sample"))
        assert output.read_bytes() == original

        blocked_path = output
        with (
            caplog.at_level(logging.INFO),
            pytest.raises(WGSExtractError, match="could not publish x_aligned"),
        ):
            realign.run(_args(source, **options, sample="new-sample"))
    assert (
        "Available RAM changed before streaming started; extracting FASTQs."
        in caplog.text
    )
    assert output.read_bytes() == original
    _view("quickcheck", output)


@pytest.fixture(scope="module")
def single_end_sample(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str]:
    root = tmp_path_factory.mktemp("single-end-sample")
    genome, ref = _write_realign_reference(root)
    lines = ["@HD\tVN:1.6\tSO:unsorted", f"@SQ\tSN:old1\tLN:{len(genome)}"]
    for i, flag in enumerate((0, 4, 0)):
        seq = genome[i * 100 : i * 100 + 100] if flag == 0 else "A" * 100
        pos = (i * 100 + 1, "100M") if flag == 0 else (0, "*")
        rname = "old1" if flag == 0 else "*"
        lines.append(
            f"se{i}\t{flag}\t{rname}\t{pos[0]}\t60\t{pos[1]}\t*\t0\t0\t{seq}\t{'I' * 100}"
        )
    source = sam_to_bam(lines, root / "old" / "single.bam")
    return source, ref


@needs_tools("bwa", "samtools")
@pytest.mark.parametrize("keep_fastq", [False, True], ids=["stream", "files"])
def test_single_end_reads_are_refused_before_extraction(
    tmp_path, single_end_sample, monkeypatch, keep_fastq
):
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 8 * 1024**3)
    for module in (realign.align_cmd, preparation, short_reads):
        monkeypatch.setattr(module, "streaming_mapping_fits", lambda *_a, **_kw: True)
    source, ref = single_end_sample
    outdir = tmp_path / "out"
    with pytest.raises(WGSExtractError, match=r"3 of 3 sampled .* \(e\.g\. se0\)"):
        realign.run(_args(source, ref=ref, outdir=str(outdir), keep_fastq=keep_fastq))
    assert _visible(outdir) == []


@needs_tools("bwa", "samtools")
def test_streamed_cram_output_matches_file_path(tmp_path, monkeypatch):
    for module in (realign.align_cmd, preparation, short_reads):
        monkeypatch.setattr(module, "streaming_mapping_fits", lambda *_a, **_kw: True)
    _, ref, source, _ = prepare_realign_sample(tmp_path)
    for mode in ("files", "stream"):
        realign.run(
            _args(
                source,
                ref=ref,
                aligner="bwa",
                format="CRAM",
                outdir=str(tmp_path / mode),
                keep_fastq=mode == "files",
            )
        )
    outputs = [tmp_path / mode / "x_aligned.cram" for mode in ("files", "stream")]
    assert _read_sam(outputs[0], ref=ref) == _read_sam(outputs[1], ref=ref)
    assert Path(str(outputs[1]) + ".crai").is_file()


@needs_tools("bwa", "samtools")
def test_native_stream_failure_removes_partial_output_and_collation(
    tmp_path,
    monkeypatch,
):
    for module in (realign.align_cmd, preparation, short_reads):
        monkeypatch.setattr(module, "streaming_mapping_fits", lambda *_a, **_kw: True)
    _, ref, source, _ = prepare_realign_sample(tmp_path, bwa_index=False)
    monkeypatch.setattr(preparation, "ensure_bwa_index", lambda _ref: None)
    outdir = tmp_path / "failure"
    with pytest.raises(WGSExtractError, match="bwa alignment failed"):
        realign.run(_args(source, ref=ref, outdir=str(outdir), aligner="bwa"))
    assert _visible(outdir) == []


@pytest.mark.skipif(
    sys.platform == "win32", reason="the fake GPU host's tools are shell scripts"
)
def test_cleanup_problem_does_not_fail_a_finished_realign(
    tmp_path, monkeypatch, source, caplog, ram
):
    # A GPU realign always goes through FASTQs; run it on a fake GPU host.
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    ram(128 * 10**9)
    host = FakeParabricks(tmp_path / "gpu", parabricks.DEFAULT_IMAGE)
    monkeypatch.setenv("PATH", f"{host.bin}{os.pathsep}{os.environ['PATH']}")
    fakes = _Fakes(monkeypatch)

    def align(args, *, before_write):
        fakes.align(args, before_write=before_write)
        Path(args.r1).unlink()

    monkeypatch.setattr(realign.align_cmd, "run", align)
    with caplog.at_level(logging.WARNING):
        realign.run(_args(source, gpu=True))
    assert "Could not remove" in caplog.text
    assert fakes.extracted and not list(tmp_path.glob("*.fastq.gz"))
