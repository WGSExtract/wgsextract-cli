"""Low-coverage and imputation warnings: depth from the info cache, CRAM
container headers or a BAM index, and genotype rates from written kits."""

import gzip
import json
import logging
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import (
    needs_htslib,
    needs_tools,
    sam_to_bam,
    write_fasta,
)
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import cached_eager_parser, cached_lazy_parser
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.commands.call import contig_calling
from wgsextract_cli.core import config, genotype_qc, process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.genotype_qc import (
    AUTOSOMES,
    CHR_X,
    CHR_Y,
    MTDNA,
    region_targets,
    warn_about_genotypes,
    warn_low_depth,
)
from wgsextract_cli.core.microarray.templates import GenotypeTally
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.main import main

_pysam: Any
try:
    import pysam as _pysam
    import pysam.bcftools as _pysam_bcftools
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None
    _pysam_bcftools = None

_PYSAM_LOCK = threading.Lock()
_REAL_CONTIG_RUN_PIPELINE = contig_calling.run_pipeline


def _resolved_cacheable_tool(tool_name: str) -> Path | None:
    configured = get_tool_path(tool_name)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_tool(exe: str, expected: Path | None, path_env: str | None) -> bool:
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


def _install_safe_terminate_trees(monkeypatch: pytest.MonkeyPatch) -> None:
    """Filter synthetic in-process handles (pid <= 0) before OS signal calls."""
    if getattr(process_registry.terminate_trees, "_filters_nonpositive_pid", False):
        return
    real_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        live = [proc for proc in processes if getattr(proc, "pid", 0) > 0]
        if live:
            real_terminate(live)

    _safe_terminate._filters_nonpositive_pid = True  # type: ignore[attr-defined]
    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate)


def _run_pysam_qc_query(
    cmd: list[str],
    *,
    samtools_expected: Path | None,
    bcftools_expected: Path | None,
    path_env: str | None,
) -> tuple[int, str, str] | None:
    if _pysam is None or len(cmd) < 2:
        return None
    exe = cmd[0]
    stem = Path(exe).stem.lower()
    args = cmd[1:]

    if stem == "samtools" and _matches_tool(exe, samtools_expected, path_env):
        # samtools view -H [-T <ref>] <path>
        if args[:2] == ["view", "-H"]:
            ref: str | None = None
            target_str: str | None = None
            if len(args) == 3:
                target_str = args[2]
            elif len(args) == 5 and args[2] == "-T":
                ref, target_str = args[3], args[4]
            if target_str and target_str != "-" and Path(target_str).is_file():
                mode = "rc" if target_str.lower().endswith(".cram") else "rb"
                with _PYSAM_LOCK:
                    prev = _pysam.set_verbosity(0)
                    try:
                        kwargs: dict[str, Any] = {}
                        if ref and Path(ref).is_file():
                            kwargs["reference_filename"] = ref
                        with _pysam.AlignmentFile(target_str, mode, **kwargs) as af:
                            return (0, str(af.header), "")
                    except (OSError, ValueError):
                        return None
                    finally:
                        _pysam.set_verbosity(prev)
        # samtools idxstats <path>
        if len(args) == 2 and args[0] == "idxstats" and Path(args[1]).is_file():
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    return (0, str(_pysam.idxstats(args[1])), "")
                except (OSError, ValueError, _pysam.SamtoolsError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        # samtools bedcov -j -d 1 [--reference <ref>] <bed> <alignment>
        if len(args) >= 5 and args[0] == "bedcov" and args[-1] != "-":
            bed_path, aln_path = Path(args[-2]), Path(args[-1])
            if bed_path.is_file() and aln_path.is_file():
                with _PYSAM_LOCK:
                    prev = _pysam.set_verbosity(0)
                    try:
                        return (0, str(_pysam.bedcov(*args[1:])), "")
                    except (OSError, ValueError, _pysam.SamtoolsError):
                        return None
                    finally:
                        _pysam.set_verbosity(prev)
        # samtools quickcheck -v -u <path>
        if len(args) >= 2 and args[0] == "quickcheck" and Path(args[-1]).is_file():
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    return (0, str(_pysam.quickcheck(*args[1:])), "")
                except (OSError, ValueError, _pysam.SamtoolsError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        return None

    if (
        stem == "bcftools"
        and _pysam_bcftools is not None
        and _matches_tool(exe, bcftools_expected, path_env)
    ):
        if len(args) == 3 and args[0] == "view" and args[1] == "-H":
            target = Path(args[2])
            if target.is_file():
                with _PYSAM_LOCK:
                    prev = _pysam.set_verbosity(0)
                    try:
                        return (0, str(_pysam_bcftools.view("-H", str(target))), "")
                    except (OSError, ValueError, _pysam.SamtoolsError):
                        return None
                    finally:
                        _pysam.set_verbosity(prev)
    return None


def _run_pysam_small_call_pipeline(
    stages: Sequence[Sequence[object]],
    bcftools_expected: Path | None,
) -> bool:
    """Run a 2-stage bcftools mpileup | bcftools call pipeline in-process."""
    if _pysam is None or _pysam_bcftools is None or bcftools_expected is None:
        return False
    if len(stages) != 2:
        return False
    cmd_stages = [[str(part) for part in stage] for stage in stages]
    mpileup, call = cmd_stages
    if (
        len(mpileup) < 3
        or len(call) < 3
        or not _matches_tool(mpileup[0], bcftools_expected, None)
        or not _matches_tool(call[0], bcftools_expected, None)
        or mpileup[1] != "mpileup"
        or call[1] != "call"
        or "-o" not in call
        or "-Ou" not in mpileup[2:]
    ):
        return False
    # Reject unexpected output-path or output-type overrides on the upstream stage
    # so only the expected uncompressed-BCF pipe shape is accelerated.
    for tok in mpileup[2:]:
        if (
            tok in ("-o", "--output", "-O", "--output-type")
            or tok.startswith(("-o", "--output=", "--output-type="))
            or (tok.startswith("-O") and tok != "-Ou")
        ):
            return False
    mp_args = list(mpileup[2:])
    bam_arg = mp_args.pop()
    if not Path(bam_arg).is_file():
        return False
    call_args = list(call[2:])
    with tempfile.TemporaryDirectory(prefix="wgse-qc-pysam-") as tmp_dir:
        mp_bcf = Path(tmp_dir) / "mpileup.bcf"
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                _pysam_bcftools.mpileup(
                    *mp_args, "-o", str(mp_bcf), bam_arg, catch_stdout=False
                )
                _pysam_bcftools.call(*call_args, str(mp_bcf), catch_stdout=False)
                return True
            except (OSError, ValueError, _pysam.SamtoolsError):
                return False
            finally:
                _pysam.set_verbosity(prev)


@pytest.fixture(autouse=True)
def _fast_genotype_qc_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    install_tool_version_cache(monkeypatch)
    _install_safe_terminate_trees(monkeypatch)
    install_fast_htslib_queries(monkeypatch)

    real_build_parser = cli_parser.build_parser
    if not getattr(real_build_parser, "_genotype_qc_cached", False):

        def _cached_build_parser(*, lazy: bool = False):
            monkeypatch.setattr(cli_parser, "build_parser", real_build_parser)
            try:
                return cached_lazy_parser() if lazy else cached_eager_parser()
            finally:
                monkeypatch.setattr(cli_parser, "build_parser", _cached_build_parser)

        _cached_build_parser._genotype_qc_cached = True  # type: ignore[attr-defined]
        monkeypatch.setattr(cli_parser, "build_parser", _cached_build_parser)

    if _pysam is None:
        return
    samtools_expected = _resolved_cacheable_tool("samtools")
    bcftools_expected = _resolved_cacheable_tool("bcftools")
    if samtools_expected is None and bcftools_expected is None:
        return

    if not getattr(process_registry.ProcessRegistry.spawn, "_genotype_qc_pysam", False):
        prev_spawn = process_registry.ProcessRegistry.spawn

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
                env = kwargs.get("env")
                path_env = env.get("PATH") if isinstance(env, Mapping) else None
                result = _run_pysam_qc_query(
                    cmd_list,
                    samtools_expected=samtools_expected,
                    bcftools_expected=bcftools_expected,
                    path_env=path_env,
                )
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
                    return _CompletedProcess(
                        cmd_list,
                        code,
                        out_stream,
                        err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)

        _spawn._genotype_qc_pysam = True  # type: ignore[attr-defined]
        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)

    if not getattr(contig_calling.run_pipeline, "_genotype_qc_pysam", False):
        real_run_pipeline = contig_calling.run_pipeline

        def _fast_run_pipeline(stages: Sequence[Any], **kwargs: Any) -> None:
            if (
                kwargs.get("stdin") is None
                and kwargs.get("stdout") is None
                and kwargs.get("env") is None
                and kwargs.get("cancel_event") is None
                and _run_pysam_small_call_pipeline(stages, bcftools_expected)
            ):
                return
            real_run_pipeline(stages, **kwargs)

        _fast_run_pipeline._genotype_qc_pysam = True  # type: ignore[attr-defined]
        monkeypatch.setattr(contig_calling, "run_pipeline", _fast_run_pipeline)


LENGTHS = {"chr1": 2000, "chrX": 2000, "chrY": 1000, "chrM": 500}
# 50 bp reads per contig: chr1 2.5x, chrX 1.25x, chrY 2x, chrM 20x.
READS = {"chr1": 100, "chrX": 50, "chrY": 40, "chrM": 200}


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    root = tmp_path_factory.mktemp("qc")
    rng = random.Random(3)
    seqs = {
        c: "".join(rng.choice("ACGT") for _ in range(n)) for c, n in LENGTHS.items()
    }
    ref = write_fasta(root / "ref.fa", seqs)
    reads = []
    for contig, n in READS.items():
        for i in range(n):
            pos = 1 + (i * 37) % (LENGTHS[contig] - 50)
            seq = seqs[contig][pos - 1 : pos + 49]
            reads.append(
                f"r{contig}{i}\t0\t{contig}\t{pos}\t60\t50M\t*\t0\t0\t{seq}\t{'I' * 50}"
            )
    header = [f"@SQ\tSN:{c}\tLN:{n}" for c, n in LENGTHS.items()]
    bam = sam_to_bam(header + reads, root / "s.bam")
    return {"root": root, "ref": str(ref), "bam": bam}


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def test_region_targets():
    assert region_targets(None) == {AUTOSOMES}
    assert region_targets("chrY") == {CHR_Y}
    assert region_targets("chrM:1-100,X") == {MTDNA, CHR_X}
    assert region_targets("chr20:1-5,000") == {AUTOSOMES}
    assert region_targets("chr20:1,500,000-1,600,000 chrY") == {AUTOSOMES, CHR_Y}
    assert region_targets("chrUn_KI270302v1") == set()


@needs_htslib
def test_bam_index_depth_warns_per_target_threshold(sample, caplog):
    caplog.set_level(logging.INFO)
    depths = warn_low_depth(sample["bam"], set(genotype_qc.TARGETS), ref=sample["ref"])
    # Low targets are measured again over sampled windows with reads.
    assert depths == pytest.approx(
        {AUTOSOMES: 2.5, CHR_X: 1.25, CHR_Y: 2.0, MTDNA: 20.0}, rel=0.1
    )
    warnings = _warnings(caplog)
    # Male (chrY > a quarter of chrX), so chrX is held to the haploid 3x.
    assert [w.split(" depth")[0].split()[-1] for w in warnings] == [
        AUTOSOMES,
        CHR_X,
        CHR_Y,
    ]
    assert "below the 15x that diploid" in warnings[0]
    assert "below the 3x that haploid" in warnings[1]
    assert "Mean depth from the BAM index" in caplog.text


@needs_htslib
def test_cli_override_and_zero_disable(sample, caplog):
    assert warn_low_depth(sample["bam"], {AUTOSOMES}, min_depth=2) is not None
    assert warn_low_depth(sample["bam"], {AUTOSOMES}, min_depth=0) is None
    assert not _warnings(caplog)


@needs_htslib
def test_cram_depth_comes_from_container_headers(sample, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cram = tmp_path / "s.cram"
    run_command(
        ["samtools", "view", "-C", "-T", sample["ref"], "--output-fmt-option",
         "multi_seq_per_slice=0", "-o", str(cram), sample["bam"]]
    )  # fmt: skip
    # No index, no decoding: idxstats would need one, so it can't have been used.
    with patch("wgsextract_cli.core.alignment.metrics.parse_idxstats") as idxstats:
        depths = warn_low_depth(str(cram), {MTDNA}, ref=sample["ref"])
    idxstats.assert_not_called()
    assert depths == pytest.approx(
        {AUTOSOMES: 2.5, CHR_X: 1.25, CHR_Y: 2.0, MTDNA: 20.0}
    )
    assert "CRAM container headers" in caplog.text
    assert not _warnings(caplog)
    # htslib packs the small chrY and chrM into a multi-reference container,
    # whose header doesn't say which contigs hold its reads; its index does.
    run_command(
        ["samtools", "view", "-C", "-T", sample["ref"], "-o", str(cram), sample["bam"]]
    )
    assert warn_low_depth(str(cram), {AUTOSOMES}, ref=sample["ref"]) is None
    run_command(["samtools", "index", str(cram)])
    depths = warn_low_depth(str(cram), {AUTOSOMES}, ref=sample["ref"])
    assert depths == pytest.approx({AUTOSOMES: 2.5, CHR_X: 1.25}, rel=0.1)
    assert warn_low_depth(str(cram), {MTDNA}, ref=sample["ref"]) is None
    assert "isn't known without reading it" in caplog.text


@needs_htslib
def test_1248_item_5_plain_crai_preserves_whole_input_depths(sample, tmp_path):
    cram = tmp_path / "s.cram"
    run_command(
        ["samtools", "view", "-C", "-T", sample["ref"], "-o", str(cram), sample["bam"]]
    )
    run_command(["samtools", "index", str(cram)])
    index = cram.with_suffix(".cram.crai")
    compressed = genotype_qc.target_depths(str(cram), ref=sample["ref"])
    # The small chrY and chrM share a container, but chr1 and chrX are known.
    assert compressed is not None
    assert compressed[0] == pytest.approx({AUTOSOMES: 2.5, CHR_X: 1.25})
    index.write_bytes(gzip.decompress(index.read_bytes()))

    assert genotype_qc.target_depths(str(cram), ref=sample["ref"]) == compressed


@needs_htslib
def test_info_cache_is_used_before_counting(sample, tmp_path):
    bam = tmp_path / "c.bam"
    bam.write_bytes(Path(sample["bam"]).read_bytes())
    Path(f"{bam}.bai").write_bytes(Path(f"{sample['bam']}.bai").read_bytes())
    argv = ["wgsextract-cli", "inspect", "--detailed", "--input", str(bam)]
    argv += ["--ref", sample["ref"], "--outdir", str(tmp_path)]
    with patch.object(sys, "argv", argv):
        main()
    with patch.object(genotype_qc, "_counted_depths", side_effect=AssertionError):
        depths = warn_low_depth(str(bam), {AUTOSOMES}, outdir=str(tmp_path))
    assert depths is not None and depths[AUTOSOMES] == pytest.approx(2.5, rel=0.1)


@needs_tools("samtools")
def test_unknown_depth_and_vcf_inputs_never_warn(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    vcf = tmp_path / "s.vcf.gz"
    vcf.touch()
    assert warn_low_depth(str(vcf), {AUTOSOMES}) is None
    unindexed = tmp_path / "s.bam"
    sam_to_bam(["@SQ\tSN:chr1\tLN:100"], unindexed)
    Path(f"{unindexed}.bai").unlink()
    assert warn_low_depth(str(unindexed), {AUTOSOMES}) is None
    assert "isn't known without reading it" in caplog.text
    assert not _warnings(caplog)


def _kit(path: Path, hom: int, het: int, no_calls: int = 0) -> Path:
    rows = ["# rsid\tchromosome\tposition\tgenotype"]
    rows += [f"rs{i}\t{1 + i % 22}\t{i}\tAA" for i in range(hom)]
    rows += [f"rs{i}\t2\t{i}\tAG" for i in range(het)]
    rows += [f"rs{i}\t3\t{i}\t--" for i in range(no_calls)]
    rows += [f"rsx{i}\tX\t{i}\tAG" for i in range(500)]  # not autosomal
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("hom", "het", "expected"),
    [
        (780, 220, None),
        (890, 110, "89.0% of autosomal genotypes are homozygous"),
        (960, 40, "96.0% of autosomal genotypes are homozygous"),
        (500, 500, "Only 50.0% of autosomal genotypes"),
        (95, 5, None),  # too few sites to judge
    ],
)
def test_homozygosity_warnings(tmp_path, caplog, hom, het, expected):
    caplog.set_level(logging.INFO)
    tally = warn_about_genotypes(_kit(tmp_path / "kit.txt", hom, het, 300))
    assert (tally.called, tally.het, tally.sites) == (hom + het, het, hom + het + 300)
    warnings = _warnings(caplog)
    assert warnings[0].startswith(expected) if expected else not warnings
    assert f"het/hom {het / hom:.2f}" in caplog.text


def test_no_call_rates_are_reported_together(tmp_path, caplog):
    kit = _kit(tmp_path / "kit.txt", 780, 220)
    outputs = {
        "23andMe_V5": GenotypeTally(sites=2000, called=1900, het=0),
        "Ancestry_V2": GenotypeTally(sites=2000, called=1500, het=0),
        "FTDNA_V3": GenotypeTally(sites=100, called=10, het=0),
    }
    warn_about_genotypes(kit, outputs)
    [warning] = _warnings(caplog)
    assert "qc_max_no_call_rate 10%): Ancestry_V2 25.0%." in warning
    caplog.clear()
    # Region runs leave most chip sites uncalled by design.
    warn_about_genotypes(kit, outputs, check_no_calls=False)
    assert not _warnings(caplog)


def test_thresholds_come_from_config(tmp_path, caplog):
    kit = _kit(tmp_path / "kit.txt", 960, 40)
    with patch.dict(config.settings, {"qc_max_autosomal_homozygosity": 0.97}):
        warn_about_genotypes(kit)
    assert not _warnings(caplog)


def test_chrY_only_cram_keeps_the_references_n_adjustment(tmp_path):
    # A chrY extract made against hs38 keeps its chrY; hs38's chrY has
    # 33,591,060 N bases, so depth is over its 23,636,355 bases of sequence.
    header = "@SQ\tSN:chr1\tLN:248956422\n@SQ\tSN:chrY\tLN:57227415\n"
    cram = tmp_path / "y.cram"
    cram.touch()
    ref = tmp_path / "hs38.fa.gz"
    ref.touch()
    with (
        patch.object(
            genotype_qc,
            "cram_container_totals",
            return_value={1: (1_575_757, 236_363_550)},
        ),
        patch(
            "wgsextract_cli.core.alignment.metadata.get_bam_header",
            return_value=header,
        ),
    ):
        depths = warn_low_depth(str(cram), {CHR_Y}, ref=str(ref))
    assert depths == pytest.approx(
        {AUTOSOMES: 0.0, CHR_X: 0.0, CHR_Y: 10.0, MTDNA: 0.0}, rel=1e-4
    )


@pytest.fixture(scope="module")
def slice_bam(tmp_path_factory):
    """A 2 Mb chr20 whose reads (20x of 100 bp) cover only 20 kb from 1.2 Mb,
    as `extract` or a region-limited realign writes."""
    cache_dir = shared_basetemp_cache(tmp_path_factory, "genotype-qc-slice")
    cached = cache_dir / "v1"
    sentinel = cached / "complete"
    if not sentinel.is_file():
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"v1.staging.{os.getpid()}"
        with build_lock(str(cached) + ".lock"):
            if not sentinel.is_file():
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                try:
                    rng = random.Random(5)
                    seq = "".join(rng.choices("ACGT", k=20_000)) * 100
                    write_fasta(staging / "ref.fa", {"chr20": seq})
                    reads = [
                        f"r{i}\t0\tchr20\t{pos}\t60\t100M\t*\t0\t0\t{seq[pos - 1 : pos + 99]}\t"
                        + "I" * 100
                        for i, pos in enumerate(range(1_200_001, 1_219_902, 5))
                    ]
                    sam_to_bam(
                        ["@SQ\tSN:chr20\tLN:2000000", *reads], staging / "slice.bam"
                    )
                    sentinel_staging = staging / "complete"
                    sentinel_staging.touch()
                    if cached.exists():
                        shutil.rmtree(cached)
                    staging.rename(cached)
                except BaseException:
                    if staging.exists():
                        shutil.rmtree(staging)
                    raise
    root = tmp_path_factory.mktemp("slice")
    for name in ("ref.fa", "ref.fa.fai", "slice.bam", "slice.bam.bai"):
        shutil.copy2(cached / name, root / name)
    return {"root": root, "ref": str(root / "ref.fa"), "bam": str(root / "slice.bam")}


@needs_htslib
def test_issue_430_slice_isnt_called_low_coverage_over_the_whole_contig(
    slice_bam, caplog
):
    # #430: a 20x slice warned "mean autosomes depth of about 0.2x".
    depths = warn_low_depth(slice_bam["bam"], {AUTOSOMES}, ref=slice_bam["ref"])
    assert depths is not None and depths[AUTOSOMES] == pytest.approx(20, rel=0.05)
    assert not _warnings(caplog)
    assert warn_low_depth(slice_bam["bam"], {AUTOSOMES}, min_depth=25)
    assert "about 20.0x, below the 25x" in _warnings(caplog)[0]


@needs_htslib
@pytest.mark.parametrize(
    ("region", "warned"),
    [
        ("chr20:1200001-1220000", False),
        ("chr20:1500000-1600000", True),
        ("chr20:1100001-1300000", True),
    ],
)
def test_issue_430_vcf_region_is_judged_by_its_own_depth(
    slice_bam, tmp_path, monkeypatch, region, warned
):
    # #430: `vcf ... --region` warned about the whole genome's depth.
    if region == "chr20:1200001-1220000":
        # Exercise the unmodified production bcftools mpileup | call subprocess
        # pipeline on the representative populated regional case.
        monkeypatch.setattr(contig_calling, "run_pipeline", _REAL_CONTIG_RUN_PIPELINE)
    outdir = tmp_path / "out"
    argv = ["call", "small", "--input", slice_bam["bam"], "--ref", slice_bam["ref"]]
    argv += ["--region", region, "--ploidy", "2", "--outdir", str(outdir)]
    main([*argv, "--config", str(tmp_path / "config.toml")])
    (manifest,) = outdir.glob("manifests/*.manifest.json")
    warnings = json.loads(manifest.read_text(encoding="utf-8"))["warnings"]
    low = [w for w in warnings if w["code"] == "low_coverage"]
    assert bool(low) is warned
    if warned:
        assert low[0]["details"]["depth"] < 3


@needs_htslib
def test_issue_430_region_names_like_the_header_or_not(slice_bam, caplog):
    # `20:...` against a chr20 header, with thousands separators, is the slice.
    for region in ("20:1,200,001-1,220,000", "chr20:1200001-1220000 chrUn"):
        depths = warn_low_depth(
            slice_bam["bam"], {AUTOSOMES}, ref=slice_bam["ref"], region=region
        )
        assert depths is not None
        assert depths[AUTOSOMES] == pytest.approx(20, rel=0.05)
    assert not _warnings(caplog)


@needs_htslib
def test_issue_430_region_without_chrY_reads_keeps_a_man_haploid(tmp_path, caplog):
    # A man's 8x chrX is haploid even when the region's chrY has no reads.
    rng = random.Random(7)
    seqs = {c: "".join(rng.choices("ACGT", k=2_000)) * 10 for c in "XY"}
    ref = write_fasta(tmp_path / "ref.fa", {f"chr{c}": s for c, s in seqs.items()})
    reads = [
        f"{c}{pos}\t0\tchr{c}\t{pos}\t60\t100M\t*\t0\t0\t"
        f"{seqs[c][pos - 1 : pos + 99]}\t" + "I" * 100
        for c, last in (("X", 19_901), ("Y", 9_901))
        for pos in range(1, last + 1, 12)
    ]
    header = ["@SQ\tSN:chrX\tLN:20000", "@SQ\tSN:chrY\tLN:20000"]
    bam = sam_to_bam([*header, *reads], tmp_path / "male.bam")
    region = "chrX,chrY:15001-20000"
    warn_low_depth(bam, {CHR_X, CHR_Y}, ref=str(ref), region=region)
    assert [w.split(" depth")[0] for w in _warnings(caplog)] == [
        "Low coverage: male.bam has a mean chrY"
    ]


@needs_htslib
def test_depths_detected_with_other_n_counts_are_measured_again(tmp_path):
    """Review of #1271: stored depths outlived a change in the N counts their
    denominators left out, so low-depth warnings kept the old depth."""
    from wgsextract_cli.core import sample_workspace

    header = ["@SQ\tSN:chr1\tLN:1000", "@SQ\tSN:chrX\tLN:1000"]
    header += ["@SQ\tSN:chrY\tLN:1000", "@SQ\tSN:chrM\tLN:1000"]
    reads = [f"r{i}\t0\tchr1\t{i}\t60\t10M\t*\t0\t0\tAAAAAAAAAA\tIIIIIIIIII"
             for i in range(1, 101)]  # fmt: skip
    bam = sam_to_bam(header + reads, tmp_path / "s.bam")
    run_command(["samtools", "index", bam])
    stale = dict.fromkeys(genotype_qc.TARGETS, 99.0)
    sample_workspace.record(
        "target_depths", bam, stale, method="BAM index", confidence="high"
    )
    depths, source = genotype_qc.target_depths(bam)
    assert depths[genotype_qc.AUTOSOMES] == pytest.approx(1.0)  # 1,000 bases / 1 kb
    assert not source.startswith(sample_workspace.WORKSPACE_FILE)
    # Review of #1271: an unmeasured reference's depth says it keeps its Ns.
    assert "N gaps included" in source
