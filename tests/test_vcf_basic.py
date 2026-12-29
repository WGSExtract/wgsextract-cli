"""`call small`, `call small --variants indel` and `annotate custom` with bcftools on tiny data, and the
helpers that pick their inputs, ploidy and reference."""

import argparse
import gzip
import json
import logging
import os
import random
import shlex
import shutil
import stat
import subprocess
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fakes.in_process_cli import run_cli_in_process
from tests.htslib_helpers import (
    needs_htslib,
    needs_tools,
    sam_to_bam,
    vcf_body,
    write_fasta,
)
from tests.prepared_data import cacheable_tool
from tests.test_publication_pins import publication_handles as publication_handles
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    cached_lazy_parser,
    fast_bgzip_bytes,
    install_cached_build_parser,
)
from tests.vcf_pipeline_helpers import (
    fast_bgzip_index as bgzip_index,
)
from tests.vcf_pipeline_helpers import (
    fast_run_wgsextract as run_wgsextract,
)
from tests.vcf_pipeline_helpers import (
    read_vcf_calls as vcf_calls,
)
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.commands.annotate import custom
from wgsextract_cli.commands.call import bcftools, setup
from wgsextract_cli.commands.vcf import inputs
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.sample_ploidy import ploidy_args
from wgsextract_cli.core.utils import WGSExtractError, run_command, run_pipeline
from wgsextract_cli.core.variant_files import ensure_vcf_indexed
from wgsextract_cli.main import main

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_PYSAM_LOCK = threading.Lock()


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


def _run_pysam_tool(
    cmd: list[str],
    *,
    samtools_path: Path | None,
    bcftools_path: Path | None,
    tabix_path: Path | None,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str, str] | None:
    if _pysam is None or len(cmd) < 2:
        return None
    args = cmd[1:]
    if args[0] == "--version":
        return None

    if _matches_resolved(cmd[0], samtools_path, env):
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
        if len(args) == 2 and args[0] == "idxstats":
            target = args[1]
            if (
                target == "-"
                or not Path(target).is_file()
                or not (
                    Path(f"{target}.bai").is_file()
                    or Path(target).with_suffix(".bai").is_file()
                )
            ):
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.AlignmentFile(target, "rb") as af:
                        stats = af.get_index_statistics()
                        lines = [
                            f"{s.contig}\t{af.get_reference_length(s.contig)}"
                            f"\t{s.mapped}\t{s.unmapped}\n"
                            for s in stats
                        ]
                        lines.append(f"*\t0\t0\t{af.nocoordinate}\n")
                        return (0, "".join(lines), "")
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
        return None

    if _matches_resolved(cmd[0], bcftools_path, env):
        if (len(args) == 3 and args[0] == "view" and args[1] == "-h") or (
            len(args) == 4
            and args[0] == "view"
            and args[1] == "--no-version"
            and args[2] == "-h"
        ):
            target = args[-1]
            if target == "-" or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.VariantFile(target) as vf:
                        return (0, str(vf.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        if len(args) == 3 and args[0] == "query" and args[1] == "-l":
            target = args[2]
            if target == "-" or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.VariantFile(target) as vf:
                        samples = list(vf.header.samples)
                    out = "\n".join(samples) + "\n" if samples else ""
                    return (0, out, "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        if len(args) == 3 and args[0] == "index" and args[1] in ("-s", "--nrecords"):
            target = args[2]
            if (
                target == "-"
                or not Path(target).is_file()
                or not Path(f"{target}.tbi").is_file()
                or Path(f"{target}.csi").is_file()
            ):
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    if args[1] == "--nrecords":
                        with _pysam.TabixFile(target) as tbx:
                            total = sum(
                                sum(1 for _ in tbx.fetch(chrom))
                                for chrom in tbx.contigs
                            )
                        return (0, f"{total}\n", "")
                    with (
                        _pysam.VariantFile(target) as vf,
                        _pysam.TabixFile(target) as tbx,
                    ):
                        lines = []
                        for chrom in tbx.contigs:
                            count = sum(1 for _ in tbx.fetch(chrom))
                            if count <= 0:
                                continue
                            contig = vf.header.contigs.get(chrom)
                            length = (
                                str(contig.length)
                                if contig is not None and contig.length is not None
                                else "."
                            )
                            lines.append(f"{chrom}\t{length}\t{count}\n")
                        return (0, "".join(lines), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        return None

    if _matches_resolved(cmd[0], tabix_path, env):
        if args in (["-f", "-p", "vcf", args[-1]], ["-p", "vcf", args[-1]]):
            target = args[-1]
            if not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    _pysam.tabix_index(target, preset="vcf", force=args[0] == "-f")
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
    return None


@pytest.fixture(autouse=True)
def _fast_vcf_basic_runtime(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reuse lazy parser and accelerate read-only htslib/samtools queries."""
    install_cached_build_parser(monkeypatch)

    if _pysam is None:
        return
    # Keep real tabix execution for all index-refresh tests.
    test_name = request.node.name
    allow_tabix = not any(tag in test_name for tag in ("1231", "1243", "1519"))
    samtools_path = _resolve_regular_tool("samtools")
    bcftools_path = _resolve_regular_tool("bcftools")
    tabix_path = _resolve_regular_tool("tabix") if allow_tabix else None
    if samtools_path is None and bcftools_path is None and tabix_path is None:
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
            result = _run_pysam_tool(
                cmd_list,
                samtools_path=samtools_path,
                bcftools_path=bcftools_path,
                tabix_path=tabix_path,
                env=kwargs.get("env"),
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


def _write_indexed_fasta(path: Path, ref_seq: str) -> Path:
    if _pysam is not None:
        path.write_text(f">chr1\n{ref_seq}\n", encoding="utf-8")
        with _PYSAM_LOCK:
            _pysam.faidx(str(path))
        return path
    return write_fasta(path, {"chr1": ref_seq})


def _write_sorted_bam(
    records: list[tuple[str, int, int, str, str]],
    bam_path: Path,
    contig_len: int = 1000,
) -> str:
    """Write a coordinate-sorted, indexed chr1 BAM in-process via pysam when available."""
    ordered = sorted(records, key=lambda rec: rec[2])
    if _pysam is not None:
        header = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [{"SN": "chr1", "LN": contig_len}],
        }
        with _PYSAM_LOCK:
            with _pysam.AlignmentFile(str(bam_path), "wb", header=header) as sink:
                for qname, flag, start, cigar, bases in ordered:
                    seg = _pysam.AlignedSegment(sink.header)
                    seg.query_name = qname
                    seg.flag = flag
                    seg.reference_id = 0
                    seg.reference_start = start - 1
                    seg.mapping_quality = 60
                    seg.cigarstring = cigar
                    seg.query_sequence = bases
                    seg.query_qualities = _pysam.qualitystring_to_array(
                        "I" * len(bases)
                    )
                    sink.write(seg)
            _pysam.index(str(bam_path))
        return str(bam_path)
    lines = [f"@SQ\tSN:chr1\tLN:{contig_len}"]
    for qname, flag, start, cigar, bases in ordered:
        lines.append(
            f"{qname}\t{flag}\tchr1\t{start}\t60\t{cigar}\t*\t0\t0\t"
            f"{bases}\t{'I' * len(bases)}"
        )
    return sam_to_bam(lines, bam_path)


# A het SNP (A>G) at 500 and a het 2 bp deletion (CGT>C) at 700, each carried by
# half of 24 reads; the deletion's flanks differ, so it can't be left-shifted.
SNP_POS, DEL_POS = 500, 700


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    cache_dir = shared_basetemp_cache(tmp_path_factory, "vcf-basic-sample")
    root = cache_dir / "calls"
    ref = root / "ref.fa"
    bam = root / "sample.bam"
    marker = root / "complete"
    if not (
        marker.is_file()
        and ref.is_file()
        and Path(f"{ref}.fai").is_file()
        and bam.is_file()
        and Path(f"{bam}.bai").is_file()
    ):
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"calls.{os.getpid()}.staging"
        with build_lock(str(root) + ".lock"):
            if not (
                marker.is_file()
                and ref.is_file()
                and Path(f"{ref}.fai").is_file()
                and bam.is_file()
                and Path(f"{bam}.bai").is_file()
            ):
                shutil.rmtree(root, ignore_errors=True)
                shutil.rmtree(staging, ignore_errors=True)
                staging.mkdir(parents=True)
                rng = random.Random(11)
                seq = list("".join(rng.choice("ACGT") for _ in range(1000)))
                seq[SNP_POS - 1] = "A"
                seq[DEL_POS - 2 : DEL_POS + 4] = "ACGTCA"  # 699..704
                ref_seq = "".join(seq)
                _write_indexed_fasta(staging / "ref.fa", ref_seq)

                def read(start, alt):
                    """(CIGAR, bases) of a 100 bp read at ``start``, carrying its variant if alt."""
                    s, cigar, bases = start - 1, "100M", ref_seq[start - 1 : start + 99]
                    if alt and start < SNP_POS:
                        k = SNP_POS - start
                        bases = bases[:k] + "G" + bases[k + 1 :]
                    elif alt:
                        left = DEL_POS - start + 1  # bases up to and including POS
                        cigar = f"{left}M2D{100 - left}M"
                        bases = ref_seq[s:DEL_POS] + ref_seq[DEL_POS + 2 : s + 102]
                    return cigar, bases

                records = []
                for group, first in (("snp", 440), ("del", 650)):
                    for i in range(24):
                        start = first + 2 * i
                        cigar, bases = read(start, alt=i % 2 == 0)
                        records.append((f"{group}{i}", 0, start, cigar, bases))
                _write_sorted_bam(records, staging / "sample.bam")
                (staging / "complete").touch()
                staging.rename(root)
    return {"ref": str(ref), "bam": str(bam)}


def _call(cmd, sample, outdir, *extra):
    threads_args = () if "--threads" in extra else ("--threads", "1")
    run_wgsextract(
        "call", "small", "--variants", cmd, "--input", sample["bam"], "--ref", sample["ref"],
        "--outdir", str(outdir), "--ploidy", "GRCh38", *threads_args, *extra,
    )  # fmt: skip


def _mpileup_argv(vcf):
    with gzip.open(vcf, "rt", encoding="utf-8") as source:
        command = next(
            line.split("=", 1)[1]
            for line in source
            if line.startswith(
                ("##bcftoolsCommand=mpileup ", "##bcftools_mpileupCommand=")
            )
        )
    return shlex.split(command.split("; Date=", 1)[0])


@needs_htslib
@pytest.mark.parametrize(
    ("cmd", "out", "expected"),
    [
        ("snp", "sample_snp.vcf.gz", ("chr1", str(SNP_POS), "A", "G", "0/1")),
        ("indel", "sample_indel.vcf.gz", ("chr1", str(DEL_POS), "CGT", "C", "0/1")),
    ],
)
def test_caller_finds_only_its_variant_type(sample, tmp_path, cmd, out, expected):
    _call(cmd, sample, tmp_path)
    assert vcf_calls(tmp_path / out) == [expected]
    assert (tmp_path / f"{out}.tbi").is_file()


@needs_htslib
@pytest.mark.parametrize("kind", ["snp", "indel"])
def test_982_baq_opt_in_records_choice_and_preserves_default_calls(
    sample, tmp_path, monkeypatch, kind
):
    monkeypatch.setitem(settings, "baq", False)
    bodies = {}
    cls = api.CallSmallParams
    call = api.call.small
    for mode in (None, False, True):
        output = tmp_path / str(mode)
        result = call(
            cls(
                variants=kind,
                input=Path(sample["bam"]),
                ref=Path(sample["ref"]),
                outdir=output,
                ploidy="GRCh38",
                threads=1,
                baq=mode,
                reference_evidence="gvcf",
            )
        )
        assert result.provenance.params["baq"] is bool(mode)
        vcf = output / f"sample_{kind}.vcf.gz"
        bodies[mode] = vcf_body(vcf)
        assert vcf_calls(vcf) == [
            ("chr1", "500", "A", "G", "0/1")
            if kind == "snp"
            else ("chr1", "700", "CGT", "C", "0/1")
        ]
        for called in (vcf, output / "sample_snp.indel.g.vcf.gz"):
            argv = _mpileup_argv(called)
            # contract: heuristic BAQ is enabled only by omitting mpileup -B (#982).
            assert ("-B" not in argv) is bool(mode)
            assert "-D" not in argv and "-E" not in argv
    assert bodies[None] == bodies[False]


@needs_htslib
@pytest.mark.parametrize(
    ("kind", "configured", "flag"),
    [("snp", True, "--no-baq"), ("indel", False, "--baq")],
    ids=["snp", "indel"],
)
def test_982_cli_baq_overrides_persistent_choice(
    sample, tmp_path, monkeypatch, kind, configured, flag
):
    from wgsextract_cli.cli.dispatch import dispatch_command
    from wgsextract_cli.cli.parser import parse_args

    monkeypatch.setitem(settings, "baq", configured)
    for extra in ((), (flag,)):
        output = tmp_path / f"{configured}-{bool(extra)}"
        args, explicit = parse_args(
            *cached_lazy_parser(),
            [
                "call", "small", "--variants", kind, "--input", sample["bam"], "--ref", sample["ref"],
                "--outdir", str(output), "--ploidy", "GRCh38",
                "--threads", "1", *extra,
            ],
        )  # fmt: skip
        dispatch_command(args, explicit)
        argv = _mpileup_argv(output / f"sample_{kind}.vcf.gz")
        expected = not configured if extra else configured
        # contract: CLI/config BAQ selection must reach the real mpileup (#982).
        assert ("-B" not in argv) is expected
        manifest = json.loads(
            (output / "manifests" / f"sample_{kind}.vcf.manifest.json").read_text(
                encoding="utf-8"
            )
        )
        assert manifest["provenance"]["params"]["baq"] is expected


@pytest.fixture(scope="module")
def _ultima_sample(sample, tmp_path_factory):
    cache_dir = shared_basetemp_cache(tmp_path_factory, "vcf-basic-ultima")
    root = cache_dir / "ultima"
    bam = root / "ultima.bam"
    marker = root / "complete"
    if not (marker.is_file() and bam.is_file() and Path(f"{bam}.bai").is_file()):
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"ultima.{os.getpid()}.staging"
        with build_lock(str(root) + ".lock"):
            if not (
                marker.is_file() and bam.is_file() and Path(f"{bam}.bai").is_file()
            ):
                shutil.rmtree(root, ignore_errors=True)
                shutil.rmtree(staging, ignore_errors=True)
                staging.mkdir(parents=True)
                staged_bam = staging / "ultima.bam"
                if _pysam is not None:
                    with _PYSAM_LOCK:
                        with _pysam.AlignmentFile(sample["bam"], "rb") as reader:
                            header_dict = reader.header.to_dict()
                            header_dict.setdefault("RG", []).append(
                                {"ID": "ultima", "PL": "ULTIMA", "SM": "sample"}
                            )
                            with _pysam.AlignmentFile(
                                str(staged_bam), "wb", header=header_dict
                            ) as writer:
                                for rec in reader:
                                    writer.write(rec)
                        _pysam.index(str(staged_bam))
                else:
                    header = run_command(
                        ["samtools", "view", "-H", sample["bam"]], capture_output=True
                    ).stdout
                    header_path = staging / "ultima.sam"
                    header_path.write_text(
                        header + "@RG\tID:ultima\tPL:ULTIMA\tSM:sample\n",
                        encoding="utf-8",
                    )
                    with staged_bam.open("wb") as target:
                        run_command(
                            ["samtools", "reheader", str(header_path), sample["bam"]],
                            stdout=target,
                        )
                    run_command(["samtools", "index", str(staged_bam)])
                (staging / "complete").touch()
                staging.rename(root)
    return {"bam": str(bam), "ref": sample["ref"]}


@needs_htslib
@pytest.mark.parametrize("kind", ["snp", "indel"])
def test_982_ultima_profile_cannot_silently_disable_requested_baq(
    _ultima_sample, tmp_path, monkeypatch, kind
):
    monkeypatch.setitem(settings, "baq", True)
    output = tmp_path / "rejected"
    with pytest.raises(WGSExtractError, match="Ultima.*disables BAQ"):
        _call(
            kind,
            _ultima_sample,
            output,
            "--reference-evidence",
            "gvcf",
        )
    assert not output.exists()
    _call(kind, _ultima_sample, tmp_path, "--no-baq")
    argv = _mpileup_argv(tmp_path / f"ultima_{kind}.vcf.gz")
    # contract: rejecting the opt-in must not change Ultima's default profile.
    assert argv[argv.index("-X") + 1] == "ultima" and "-B" in argv


@needs_htslib
@pytest.mark.parametrize("kind", ["snp", "indel"])
@pytest.mark.parametrize("version", ["1.12", "unknown"])
def test_982_heuristic_baq_refuses_old_or_unknown_bcftools(
    sample, tmp_path, monkeypatch, kind, version
):
    from wgsextract_cli.core.utils import MissingDependencyError

    # Boundary: the installed tool's reported version, not its command execution.
    monkeypatch.setattr(bcftools, "get_tool_version", lambda tool: version)
    output = tmp_path / "rejected"
    with pytest.raises(MissingDependencyError, match="bcftools 1.13"):
        _call(kind, sample, output, "--baq", "--reference-evidence", "gvcf")
    assert not output.exists()
    if version == "1.12":
        _call(kind, sample, tmp_path, "--no-baq")
        assert vcf_calls(tmp_path / f"sample_{kind}.vcf.gz")


@needs_htslib
@pytest.mark.parametrize("cmd", ["snp", "indel"])
def test_caller_warns_when_its_region_has_no_variants(sample, tmp_path, caplog, cmd):
    with caplog.at_level(logging.WARNING):
        _call(cmd, sample, tmp_path, "-r", "chr1:1-100")
    assert vcf_calls(tmp_path / f"sample_{cmd}.vcf.gz") == []
    assert "No variants were called in chr1:1-100" in caplog.text


@needs_htslib
def test_caller_applies_the_ploidy_file(sample, tmp_path):
    ploidy = tmp_path / "ploidy.txt"
    ploidy.write_text("chr1 1 1000 M 1\nchr1 1 1000 F 1\n", encoding="utf-8")
    run_wgsextract(
        "call", "small", "--input", sample["bam"], "--ref", sample["ref"],
        "--outdir", str(tmp_path), "--ploidy-file", str(ploidy), "--threads", "1",
    )  # fmt: skip
    # Diploid, the site is a 0/1 het; haploid, half the reads carrying G is no call.
    assert vcf_calls(tmp_path / "sample_snp.vcf.gz") == []


@needs_htslib
def test_vcf_indel_default_prior_keeps_low_support_het_indel_issue_860(tmp_path):
    """#860: `call small --variants indel` calls with a flat prior (-P 0), which raised indel
    recall on GIAB HG002 at equal precision. A 2 bp deletion in 3 of 30 reads
    must stay in indels.vcf.gz; bcftools' default prior drops it."""
    rng = random.Random(11)
    seq = list("".join(rng.choice("ACGT") for _ in range(1000)))
    seq[DEL_POS - 2 : DEL_POS + 4] = "ACGTCA"
    ref_seq = "".join(seq)
    ref = _write_indexed_fasta(tmp_path / "ref.fa", ref_seq)
    records = []
    for i in range(30):
        start, cigar = 640 + 2 * i % 50, "100M"
        bases = ref_seq[start - 1 : start + 99]
        if i < 3:
            left = DEL_POS - start + 1
            cigar = f"{left}M2D{100 - left}M"
            bases = ref_seq[start - 1 : DEL_POS] + ref_seq[DEL_POS + 2 : start + 101]
        records.append((f"r{i}", 16 * (i % 2), start, cigar, bases))
    bam = _write_sorted_bam(records, tmp_path / "low.bam")

    _call("indel", {"bam": bam, "ref": str(ref)}, tmp_path)
    assert vcf_calls(tmp_path / "low_indel.vcf.gz") == [
        ("chr1", str(DEL_POS), "CGT", "C", "0/1")
    ]

    # The fixture must discriminate: the same pileup under bcftools' default
    # prior (1.1e-3) calls nothing.
    bcftools = get_tool_path("bcftools")
    default_vcf = tmp_path / "default-prior.vcf"
    with default_vcf.open("wb") as out:
        run_pipeline(
            [
                [bcftools, "mpileup", "-B", "-C", "50", "-f", str(ref), bam],
                [bcftools, "call", "-m", "-v"],
            ],
            stdout=out,
        )
    calls = default_vcf.read_text(encoding="utf-8").splitlines()
    assert [line for line in calls if not line.startswith("#")] == []


def test_caller_requires_input(tmp_path):
    with pytest.raises(WGSExtractError, match="--input is required"):
        run_wgsextract(
            "call", "small", "--caller", "freebayes", "--outdir", str(tmp_path)
        )


@needs_htslib
def test_caller_requires_a_reference(sample, tmp_path):
    with pytest.raises(WGSExtractError, match="--ref is required for variant calling"):
        run_wgsextract(
            "call", "small", "--input", sample["bam"], "--outdir", str(tmp_path)
        )
    assert list(tmp_path.iterdir()) == []


def test_missing_ploidy_file_is_reported(tmp_path):
    lib = argparse.Namespace(ploidy_file=None, build=None)
    with pytest.raises(WGSExtractError, match="--ploidy-file"):
        ploidy_args(None, str(tmp_path / "nope.txt"), lib)  # type: ignore[arg-type]


def test_explicit_ploidy_wins_over_the_librarys_file():
    lib = argparse.Namespace(ploidy_file="/lib/ploidy.txt", build="hg38")
    assert ploidy_args("1", None, lib) == ["--ploidy", "1"]  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("vcf_input", "input_path", "explicit", "expected"),
    [
        ("given.vcf.gz", "in.vcf.gz", set(), "given.vcf.gz"),
        ("default.vcf.gz", "in.vcf.gz", {"input"}, "in.vcf.gz"),
        ("default.vcf.gz", "in.vcf.gz", {"input", "vcf_input"}, "default.vcf.gz"),
        ("default.vcf.gz", "in.vcf.gz", set(), "default.vcf.gz"),
        (None, "in.vcf.gz", set(), "in.vcf.gz"),
        (None, None, set(), None),
    ],
)
def test_vcf_input_selection(monkeypatch, vcf_input, input_path, explicit, expected):
    monkeypatch.setitem(settings, "default_input_vcf", "default.vcf.gz")
    args = argparse.Namespace(
        input=input_path, vcf_input=vcf_input, _explicit_dests=explicit
    )
    assert inputs._select_vcf_input(args) == expected


@needs_htslib
def test_plain_reference_uses_and_indexes_the_uncompressed_sibling(tmp_path):
    plain = tmp_path / "ref.fa"
    plain.write_text(">chr1\nACGT\n", encoding="utf-8")
    with gzip.open(tmp_path / "ref.fa.gz", "wt", encoding="utf-8") as f:
        f.write(">chr1\nACGT\n")
    with setup.plain_reference(str(tmp_path / "ref.fa.gz"), str(tmp_path)) as ref:
        assert ref == str(plain)
        assert Path(f"{plain}.fai").is_file()
    with setup.plain_reference(str(plain), str(tmp_path)) as ref:
        assert ref == str(plain)


def test_plain_reference_reports_a_corrupt_gzip(tmp_path):
    bad = tmp_path / "ref.fa.gz"
    bad.write_bytes(b"not gzip")
    with pytest.raises(WGSExtractError, match="uncompressed reference"):
        with setup.plain_reference(str(bad), str(tmp_path)):
            pass
    assert [p.name for p in tmp_path.iterdir()] == ["ref.fa.gz"]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("#CHROM\tPOS\tRSID\tHG\n", "CHROM,POS,ID,INFO/HG"),
        ("chr\tpos\tother\tid\n", "CHROM,POS,-,ID"),
        ("name\tvalue\n", "ID"),  # no CHROM/POS columns: the default
    ],
)
def test_annotation_columns_from_a_tab_header(tmp_path, header, expected):
    tab = tmp_path / "ann.tab.gz"
    with gzip.open(tab, "wt", encoding="utf-8") as f:
        f.write(header)
    assert custom._annotation_columns(str(tab)) == expected


@needs_htslib
def test_annotation_columns_of_an_unreadable_vcf_default_to_id(tmp_path):
    vcf = tmp_path / "ann.vcf"
    vcf.write_text("not a vcf\n", encoding="utf-8")
    assert custom._annotation_columns(str(vcf)) == "ID"


def _vcf(path: Path, records: list[str], info: str = "") -> str:
    path.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
        + info
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        + "".join(f"{r}\n" for r in records),
        encoding="utf-8",
    )
    return bgzip_index(path)


@needs_htslib
def test_annotate_copies_ids_and_hg_from_the_annotation_vcf(tmp_path):
    sample = _vcf(
        tmp_path / "sample.vcf",
        ["chr1\t100\t.\tA\tG\t50\tPASS\t.", "chr1\t200\t.\tC\tT\t50\tPASS\t."],
    )
    ann = _vcf(
        tmp_path / "ann.vcf",
        ["chr1\t100\trs1\tA\tG\t.\t.\tHG=R1b"],
        '##INFO=<ID=HG,Number=1,Type=String,Description="Haplogroup">\n',
    )
    outdir = tmp_path / "out"
    outdir.mkdir()
    run_wgsextract(
        "annotate",
        "custom",
        "--input",
        sample,
        "--ann-vcf",
        ann,
        "--outdir",
        str(outdir),
    )
    out = outdir / "annotated.vcf.gz"
    query = ["bcftools", "query", "-f", "%POS %ID %INFO/HG\n", str(out)]
    assert run_command(query, capture_output=True).stdout.splitlines() == [
        "100 rs1 R1b",
        "200 . .",
    ]
    assert Path(f"{out}.tbi").is_file()


@needs_htslib
@pytest.mark.parametrize("source", ["sample", "annotation"])
def test_custom_annotation_preserves_inputs_named_like_output(tmp_path, source):
    sample = _vcf(tmp_path / "sample.vcf", ["chr1\t100\t.\tA\tG\t50\tPASS\t."])
    ann = _vcf(tmp_path / "ann.vcf", ["chr1\t100\trs1\tA\tG\t.\t.\t."])
    output = tmp_path / "annotated.vcf.gz"
    original = Path(sample if source == "sample" else ann)
    original.rename(output)
    Path(f"{original}.tbi").rename(f"{output}.tbi")
    previous = output.read_bytes()
    with pytest.raises(WGSExtractError, match="overwrite an input"):
        run_wgsextract(
            "annotate",
            "custom",
            "--input",
            str(output) if source == "sample" else sample,
            "--ann-vcf",
            str(output) if source == "annotation" else ann,
            "--outdir",
            str(tmp_path),
        )
    assert output.read_bytes() == previous


@needs_htslib
def test_annotate_without_an_annotation_file_fails(tmp_path):
    sample = _vcf(tmp_path / "sample.vcf", ["chr1\t100\t.\tA\tG\t50\tPASS\t."])
    with pytest.raises(WGSExtractError, match="--ann-vcf is required"):
        run_wgsextract("annotate", "custom", "--input", sample)


def test_annotate_requires_input():
    with pytest.raises(WGSExtractError, match="--input is required"):
        run_wgsextract("annotate", "custom", "--ann-vcf", "ann.vcf.gz")


def _write_index_test_vcf(vcf: Path, *positions: int, length: int = 100000) -> None:
    plain = vcf.with_suffix("")
    text = (
        f"##fileformat=VCFv4.2\n##contig=<ID=chr1,length={length}>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        + "".join(f"chr1\t{pos}\trs{pos}\tA\tG\t50\tPASS\t.\n" for pos in positions)
    )
    plain.write_text(text, encoding="utf-8")
    fast_bgzip_bytes(vcf, text.encode("utf-8"))


@pytest.fixture(scope="module")
def _rewritten_vcf_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the stale-indexed rewritten VCF once per session across xdist workers."""
    cache_dir = shared_basetemp_cache(tmp_path_factory, "vcf-basic-rewritten")
    root = cache_dir / "template"
    marker = root / "complete"
    needed = ("sample.vcf.gz", "sample.vcf.gz.tbi", "sample.vcf.gz.csi")
    if not (marker.is_file() and all((root / name).is_file() for name in needed)):
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"template.{os.getpid()}.staging"
        with build_lock(str(root) + ".lock"):
            if not (
                marker.is_file() and all((root / name).is_file() for name in needed)
            ):
                shutil.rmtree(root, ignore_errors=True)
                shutil.rmtree(staging, ignore_errors=True)
                staging.mkdir(parents=True)
                vcf = staging / "sample.vcf.gz"
                _write_index_test_vcf(vcf, 100)
                run_command(["tabix", "-p", "vcf", vcf])
                run_command(["tabix", "-C", "-p", "vcf", vcf])
                _write_index_test_vcf(vcf, 50000)
                (staging / "complete").touch()
                staging.rename(root)
    return root


@pytest.fixture
def rewritten_vcf(tmp_path, _rewritten_vcf_template):
    folder = tmp_path / "input"
    folder.mkdir()
    vcf = folder / "sample.vcf.gz"
    for name in ("sample.vcf.gz", "sample.vcf.gz.tbi", "sample.vcf.gz.csi"):
        shutil.copyfile(_rewritten_vcf_template / name, folder / name)
    for ext in ("tbi", "csi"):
        os.utime(f"{vcf}.{ext}", (1_000_000, 1_000_000))
    return vcf


def _index_test_query(vcf: str, position: int = 50000) -> str:
    if _pysam is not None and "##idx##" in vcf:
        vcf_path, idx_path = vcf.split("##idx##", 1)
        if idx_path and Path(vcf_path).is_file() and Path(idx_path).is_file():
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.TabixFile(vcf_path, index=idx_path) as tbx:
                        if "chr1" not in tbx.contigs:
                            return ""
                        return "".join(
                            line.split("\t")[2] + "\n"
                            for line in tbx.fetch("chr1", position - 1, position)
                        )
                except (OSError, ValueError):
                    pass
                finally:
                    _pysam.set_verbosity(prev)
    return run_command(
        ["bcftools", "query", "-r", f"chr1:{position}-{position}", "-f", "%ID\n", vcf],
        capture_output=True,
    ).stdout


@needs_htslib
def test_issue_1519_vcf_index_does_not_suggest_sorting_a_gzip_file(tmp_path):
    vcf = tmp_path / "ordinary.vcf.gz"
    _write_index_test_vcf(vcf, 100, 200)
    vcf.write_bytes(gzip.compress(vcf.with_suffix("").read_bytes()))

    with pytest.raises(WGSExtractError, match="not BGZF") as exc:
        ensure_vcf_indexed(vcf)

    assert "coordinate-sorted" not in str(exc.value)


@needs_htslib
@pytest.mark.parametrize("stale", ["csi", "tbi", "both", "short-name-csi"])
def test_1231_refreshes_coexisting_indexes_after_vcf_rewrite(rewritten_vcf, stale):
    vcf = rewritten_vcf
    if stale != "both":
        options = ["-C"] if stale == "tbi" else []
        run_command(["tabix", "-f", *options, "-p", "vcf", vcf])

    csi = Path(f"{vcf}.csi")
    if stale == "short-name-csi":
        csi = csi.rename(vcf.with_suffix(".csi"))
    stale_index = f"{vcf}.tbi" if stale == "tbi" else str(csi)
    assert _index_test_query(f"{vcf}##idx##{stale_index}") == ""
    ensure_vcf_indexed(vcf)

    assert _index_test_query(str(vcf)) == "rs50000\n"
    for index in (f"{vcf}.tbi", csi):
        assert _index_test_query(f"{vcf}##idx##{index}") == "rs50000\n"


@needs_htslib
@pytest.mark.parametrize("existing", [False, True], ids=["missing", "stale"])
def test_1231_uses_csi_when_rewritten_positions_exceed_tbi(rewritten_vcf, existing):
    vcf = rewritten_vcf
    if not existing:
        for ext in ("tbi", "csi"):
            Path(f"{vcf}.{ext}").unlink()
    _write_index_test_vcf(vcf, 600_000_000, length=700_000_000)
    ensure_vcf_indexed(vcf)

    assert _index_test_query(str(vcf), 600_000_000) == "rs600000000\n"
    assert not Path(f"{vcf}.tbi").exists()


@needs_htslib
@pytest.mark.skipif(os.name == "nt", reason="Uses a POSIX tool wrapper")
def test_1231_index_refresh_fails_when_source_changes_mid_build(
    rewritten_vcf, tmp_path, monkeypatch
):
    vcf = rewritten_vcf
    ann = _vcf(tmp_path / "ann.vcf", ["chr1\t100\trs1\tA\tG\t.\t.\t."])
    replacement = tmp_path / "replacement.vcf.gz"
    _write_index_test_vcf(replacement, 50000, 60000)
    tabix = get_tool_path("tabix")
    assert tabix is not None
    wrapper = tmp_path / "tabix"
    # Run real tabix, then replace the input after the first index build.
    wrapper.write_text(
        "#!/bin/sh\n"
        f'{shlex.quote(tabix)} "$@" || exit $?\n'
        'case "$*" in\n'
        f'  *"-p vcf"*) [ ! -f {shlex.quote(str(replacement))} ] || '
        f"mv {shlex.quote(str(replacement))} {shlex.quote(str(vcf))} ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    clear_tool_caches()

    returncode, _stdout, stderr = run_cli_in_process(
        [
            "annotate",
            "custom",
            "--input",
            str(vcf),
            "--ann-vcf",
            ann,
            "--outdir",
            str(tmp_path),
        ]
    )
    assert returncode == 1
    assert "changed while indexing" in stderr
    assert not (tmp_path / "annotated.vcf.gz").exists()
    assert _index_test_query(str(vcf), 60000) == ""


@needs_htslib
def test_1231_retries_after_a_backdated_rewrite_during_publication(
    rewritten_vcf, tmp_path, monkeypatch
):
    vcf = rewritten_vcf
    replacement = tmp_path / "replacement.vcf.gz"
    _write_index_test_vcf(replacement, 90000)
    os.utime(replacement, (900_000, 900_000))
    replace = Path.replace

    def swap_after_publish(path, target):
        result = replace(path, target)
        if Path(target) == Path(f"{vcf}.csi"):
            replace(replacement, vcf)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", swap_after_publish)
        with pytest.raises(WGSExtractError, match="changed while indexing"):
            ensure_vcf_indexed(vcf)

    ensure_vcf_indexed(vcf)
    assert _index_test_query(str(vcf), 90000) == "rs90000\n"


@needs_htslib
@pytest.mark.parametrize(
    "window",
    [
        pytest.param(
            "unlink-recreate",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="Windows may keep pinned names delete-pending"
            ),
        ),
        pytest.param(
            "windows-recreate",
            marks=pytest.mark.skipif(os.name != "nt", reason="Windows sharing"),
        ),
        "replace",
    ],
)
def test_2937_vcf_index_cleanup_preserves_other_writer(
    rewritten_vcf, monkeypatch, publication_handles, window
):
    """Observe the pins at cleanup, then really unlink and recreate each index."""
    vcf = rewritten_vcf
    indexes = {Path(f"{vcf}.{ext}") for ext in ("csi", "tbi")}
    replace, stat = os.replace, os.stat
    published, checked, rejected = set(), set(), set()
    pinned = []

    def publish(src, dst):
        replace(src, dst)
        if Path(dst) in indexes:
            published.add(Path(dst))
            if published == indexes:
                os.utime(vcf, ns=(1, 1))

    def check(path, *args, **kwargs):
        if (
            isinstance(path, (str, os.PathLike))
            and (index := Path(path)) in indexes
            and published == indexes
            and index not in checked
        ):
            checked.add(index)
            identity = stat(index)
            pinned.append(
                any(
                    not handle.closed
                    and os.path.samestat(os.fstat(handle.fileno()), identity)
                    for handle in publication_handles
                )
            )
            try:
                if window == "replace":
                    replacement = vcf.parent / "other-index"
                    replacement.write_bytes(b"other writer")
                    replace(replacement, index)
                else:
                    index.unlink()
                    index.write_bytes(b"other writer")
            except OSError as error:
                assert os.name == "nt"
                assert isinstance(error, PermissionError) or error.winerror in (32, 33)
                rejected.add(index)
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", publish)
        patch.setattr(os, "stat", check)
        with pytest.raises(WGSExtractError, match="changed while indexing"):
            ensure_vcf_indexed(vcf)
    assert checked == indexes
    for index in indexes:
        if index in rejected:
            assert not index.exists()
        else:
            assert index.read_bytes() == b"other writer"
    assert pinned == [True, True], "keep both index pins through the cleanup decision"
    assert all(handle.closed for handle in publication_handles)
    assert not list(vcf.parent.glob(".wgse-*"))


@needs_htslib
@pytest.mark.parametrize("failure", [None, OSError, KeyboardInterrupt])
@pytest.mark.parametrize("changed", [False, True])
def test_2937_vcf_index_pins_close_on_every_exit(
    rewritten_vcf, monkeypatch, publication_handles, failure, changed
):
    vcf = rewritten_vcf
    indexes = {Path(f"{vcf}.{ext}") for ext in ("csi", "tbi")}
    replace, unlink = os.replace, os.unlink
    published = []

    def publish(src, dst):
        if Path(dst) in indexes:
            if published and failure is not None:
                raise failure("second publication failed")
            replace(src, dst)
            published.append(Path(dst))
            if changed:
                os.utime(vcf, ns=(1, 1))
        else:
            replace(src, dst)

    def remove(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and Path(path) in published:
            identity = Path(path).stat()
            assert not any(
                not handle.closed
                and os.path.samestat(os.fstat(handle.fileno()), identity)
                for handle in publication_handles
            ), "close the index pin before rollback unlink for Windows"
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "replace", publish)
    monkeypatch.setattr(os, "unlink", remove)
    if changed:
        with pytest.raises(WGSExtractError, match="changed while indexing"):
            ensure_vcf_indexed(vcf)
        assert all(not index.exists() for index in published)
    elif failure is not None:
        error = WGSExtractError if failure is OSError else failure
        with pytest.raises(error, match="second publication failed"):
            ensure_vcf_indexed(vcf)
    else:
        ensure_vcf_indexed(vcf)
        for index in indexes:
            assert _index_test_query(f"{vcf}##idx##{index}") == "rs50000\n"
    assert publication_handles
    assert all(handle.closed for handle in publication_handles)
    assert not list(vcf.parent.glob(".wgse-*"))


@needs_htslib
@pytest.mark.parametrize("replacement", [False, True])
def test_2937_vcf_index_identity_comes_from_pin_after_rename(
    rewritten_vcf, monkeypatch, publication_handles, replacement
):
    """A renamed file ID can change; a destination name may already be replaced."""
    vcf = rewritten_vcf
    indexes = {Path(f"{vcf}.{ext}") for ext in ("csi", "tbi")}
    replace, stat, fstat = os.replace, os.stat, os.fstat
    renamed, replaced = [], set()

    def renumber(info):
        if any(os.path.samestat(info, identity) for identity in renamed):
            fields = list(info)
            fields[1] += 1000000  # Simulate a relocated FAT directory-entry ID.
            return os.stat_result(fields)
        return info

    def publish(src, dst):
        identity = stat(src)
        replace(src, dst)
        if (index := Path(dst)) in indexes:
            renamed.append(identity)
            os.utime(vcf, ns=(1, 1))
            if replacement:
                other = vcf.parent / "other-index"
                other.write_bytes(b"other writer")
                try:
                    replace(other, index)
                except OSError as error:
                    assert os.name == "nt"
                    assert isinstance(error, PermissionError) or error.winerror in (
                        32,
                        33,
                    )
                else:
                    replaced.add(index)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", publish)
        patch.setattr(os, "stat", lambda *a, **kw: renumber(stat(*a, **kw)))
        patch.setattr(os, "fstat", lambda fd: renumber(fstat(fd)))
        with pytest.raises(WGSExtractError, match="changed while indexing"):
            ensure_vcf_indexed(vcf)
    assert len(renamed) == 2
    for index in indexes:
        if index in replaced:
            assert index.read_bytes() == b"other writer"
        else:
            assert not index.exists()
    assert publication_handles
    assert all(handle.closed for handle in publication_handles)
    assert not list(vcf.parent.glob(".wgse-*"))


@needs_htslib
def test_1231_refresh_does_not_overwrite_a_siblings_short_index(rewritten_vcf):
    vcf = rewritten_vcf
    Path(f"{vcf}.csi").unlink()
    sibling = vcf.with_suffix(".bgz")
    _write_index_test_vcf(sibling, 90000)
    run_command(["tabix", "-C", "-p", "vcf", sibling])
    Path(f"{sibling}.csi").rename(sibling.with_suffix(".csi"))

    with pytest.raises(WGSExtractError, match="share the index name"):
        ensure_vcf_indexed(vcf)

    assert _index_test_query(str(sibling), 90000) == "rs90000\n"


@needs_htslib
@pytest.mark.parametrize(
    ("name", "other"), [("KIT.VCF.GZ", "KIT.VCF.BGZ"), ("KIT.VCF.BGZ", "KIT.VCF.GZ")]
)
def test_issue_1243_upper_case_siblings_sharing_a_short_index_are_refused(
    tmp_path, name, other
):
    # A sibling was looked up in lower case only, so on case-sensitive disks
    # KIT.VCF.GZ overwrote KIT.VCF.BGZ's short index.
    vcf, sibling = tmp_path / name, tmp_path / other
    _write_index_test_vcf(vcf, 50000)
    _write_index_test_vcf(sibling, 90000)
    run_command(["tabix", "-C", "-p", "vcf", sibling])
    Path(f"{sibling}.csi").rename(tmp_path / "KIT.VCF.csi")

    with pytest.raises(WGSExtractError, match="share the index name"):
        ensure_vcf_indexed(vcf)

    assert _index_test_query(str(sibling), 90000) == "rs90000\n"


@needs_htslib
def test_issue_1243_upper_case_vcf_refreshes_its_own_short_index(tmp_path):
    # Its own short index isn't a sibling's, whatever case the disk folds.
    vcf = tmp_path / "KIT.VCF.BGZ"
    _write_index_test_vcf(vcf, 100)
    run_command(["tabix", "-C", "-p", "vcf", vcf])
    short = Path(f"{vcf}.csi").rename(tmp_path / "KIT.VCF.csi")
    _write_index_test_vcf(vcf, 50000)
    os.utime(short, (1_000_000, 1_000_000))

    ensure_vcf_indexed(vcf)

    assert _index_test_query(str(vcf)) == "rs50000\n"


@needs_htslib
@pytest.mark.parametrize(
    "mode",
    [
        0o600,
        pytest.param(
            0o200,
            marks=pytest.mark.skipif(
                os.name == "nt" or getattr(os, "geteuid", lambda: -1)() == 0,
                reason="Unreadable POSIX modes require an unprivileged user, not root",
            ),
        ),
        pytest.param(
            0o000,
            marks=pytest.mark.skipif(
                os.name == "nt" or getattr(os, "geteuid", lambda: -1)() == 0,
                reason="Unreadable POSIX modes require an unprivileged user, not root",
            ),
        ),
    ],
)
@pytest.mark.parametrize("outcome", ["success", "rollback", "other-writer"])
def test_2937_refresh_pins_before_restricting_index_permissions(
    rewritten_vcf, monkeypatch, publication_handles, mode, outcome
):
    vcf = rewritten_vcf
    indexes = {Path(f"{vcf}.{ext}") for ext in ("csi", "tbi")}
    for index in indexes:
        index.chmod(mode)
    expected_modes = {index: stat.S_IMODE(index.stat().st_mode) for index in indexes}
    replace, unlink = os.replace, os.unlink
    published = set()
    replacements = set()

    def publish(src, dst):
        replace(src, dst)
        if (index := Path(dst)) not in indexes:
            return
        published.add(index)
        identity = index.stat()
        assert stat.S_IMODE(identity.st_mode) == expected_modes[index]
        handles = [
            handle
            for handle in publication_handles
            if not handle.closed
            and os.path.samestat(os.fstat(handle.fileno()), identity)
        ]
        assert len(handles) == 1, "keep the published index pinned despite chmod"
        assert handles[0].read(1), "the pin must remain readable after chmod"
        if outcome == "other-writer":
            other = vcf.parent / "other-index"
            other.write_bytes(b"other writer")
            try:
                replace(other, index)
            except OSError as error:
                assert os.name == "nt"
                assert isinstance(error, PermissionError) or error.winerror in (32, 33)
            else:
                replacements.add(index)
        if outcome != "success":
            os.utime(vcf, ns=(1, 1))

    def remove(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and Path(path) in published:
            identity = Path(path).stat()
            assert not any(
                not handle.closed
                and os.path.samestat(os.fstat(handle.fileno()), identity)
                for handle in publication_handles
            ), "close the pin before rollback unlink, including on Windows"
        unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", publish)
        patch.setattr(os, "unlink", remove)
        if outcome == "success":
            ensure_vcf_indexed(vcf)
        else:
            with pytest.raises(WGSExtractError, match="changed while indexing"):
                ensure_vcf_indexed(vcf)
    assert published == indexes
    assert publication_handles
    assert all(handle.closed for handle in publication_handles)
    for index in indexes:
        if outcome == "success":
            assert stat.S_IMODE(index.stat().st_mode) == expected_modes[index]
            index.chmod(0o600)
            assert _index_test_query(f"{vcf}##idx##{index}") == "rs50000\n"
        elif index in replacements:
            assert index.read_bytes() == b"other writer"
        else:
            assert not index.exists()
    assert not list(vcf.parent.glob(".wgse-*"))


@needs_htslib
@pytest.mark.skipif(os.name == "nt", reason="POSIX file permissions")
def test_1231_refresh_preserves_restrictive_index_permissions(rewritten_vcf):
    vcf = rewritten_vcf
    csi = Path(f"{vcf}.csi")
    csi.chmod(0o600)
    previous = os.umask(0o022)
    try:
        ensure_vcf_indexed(vcf)
    finally:
        os.umask(previous)

    assert _index_test_query(str(vcf)) == "rs50000\n"
    assert stat.S_IMODE(csi.stat().st_mode) == 0o600


@needs_htslib
def test_1231_refresh_preserves_compressed_annotation_table_support(tmp_path):
    sample = _vcf(tmp_path / "sample.vcf", ["chr1\t100\t.\tA\tG\t50\tPASS\t."])
    table = tmp_path / "annotation.tab"
    table.write_text(
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t100\trs123\tA\tG\t.\t.\t.\n",
        encoding="utf-8",
    )
    compressed = tmp_path / "annotation.tab.gz"
    fast_bgzip_bytes(compressed, table.read_bytes())

    run_wgsextract(
        "annotate", "custom", "--input", sample, "--ann-vcf", str(compressed),
        "--cols", "CHROM,POS,ID,REF,ALT", "--outdir", str(tmp_path),
    )  # fmt: skip

    assert _index_test_query(str(tmp_path / "annotated.vcf.gz"), 100) == "rs123\n"


@needs_htslib
@pytest.mark.parametrize("problem", ["unsorted", "read-only"])
def test_1231_failed_refresh_stops_annotation(rewritten_vcf, tmp_path, capsys, problem):
    vcf = rewritten_vcf
    assert _index_test_query(str(vcf)) == ""
    ann = _vcf(tmp_path / "ann.vcf", ["chr1\t100\trs1\tA\tG\t.\t.\t."])
    outdir = tmp_path / "out"
    outdir.mkdir()
    if problem == "unsorted":
        _write_index_test_vcf(vcf, 50000, 100)
    elif os.name == "nt":
        pytest.skip("Windows chmod doesn't restrict directory writes")

    old_indexes = {p: p.read_bytes() for p in vcf.parent.glob("*.vcf.gz.*")}
    try:
        if problem == "read-only":
            vcf.parent.chmod(0o555)
            if os.access(vcf.parent, os.W_OK):
                pytest.skip("This account can write to the read-only fixture")
        with pytest.raises(SystemExit) as failure:
            main(
                ["annotate", "custom", "--input", str(vcf), "--ann-vcf", ann,
                 "--outdir", str(outdir)]
            )  # fmt: skip
        assert failure.value.code == 1
        error = capsys.readouterr().err
        assert vcf.name in error
        assert (
            "coordinate-sorted" if problem == "unsorted" else "writable directory"
        ) in error
        assert not (outdir / "annotated.vcf.gz").exists()
        assert all(path.read_bytes() == data for path, data in old_indexes.items())
    finally:
        if problem == "read-only":
            vcf.parent.chmod(0o755)


def test_2836_mixed_vcf_runner_annotations_resolve() -> None:
    from typing import get_type_hints

    from wgsextract_cli.api._specs.annotate import AnnotateCustomParams
    from wgsextract_cli.api._specs.call_variants import VcfIndelParams, VcfSnpParams
    from wgsextract_cli.api.vcf_specs.shared import _VcfFileParams

    assert get_type_hints(bcftools.run_small_variants)["params"] == (
        VcfSnpParams | VcfIndelParams
    )
    assert get_type_hints(custom.run_annotate)["params"] is AnnotateCustomParams
    assert get_type_hints(setup.caller_setup)["return"] is setup.CallerSetup
    assert get_type_hints(setup.CallerSetup)["lib"] is setup.ReferenceLibrary
    assert get_type_hints(inputs.require_vcf_input)["params"] is _VcfFileParams


def test_2836_mixed_vcf_task_imports_do_not_load_other_runners() -> None:
    for statement, forbidden in (
        (
            "import wgsextract_cli.commands.annotate.custom",
            "wgsextract_cli.commands.call.bcftools",
        ),
        (
            "import wgsextract_cli.commands.call.bcftools",
            "wgsextract_cli.commands.annotate.custom",
        ),
        (
            "import wgsextract_cli.commands.vcf.inputs",
            "wgsextract_cli.commands.call.setup",
        ),
    ):
        code = (
            statement
            + """
import sys
assert 'wgsextract_cli.commands.vcf.basic' not in sys.modules
assert sys.argv[1] not in sys.modules
"""
        )
        subprocess.run([os.sys.executable, "-c", code, forbidden], check=True)


@needs_htslib
def test_2969_baq_gate_explains_unreported_version(sample, tmp_path, monkeypatch):
    from wgsextract_cli.core.utils import MissingDependencyError

    monkeypatch.setattr(bcftools, "get_tool_version", lambda tool: "Unknown")
    with pytest.raises(MissingDependencyError) as error:
        _call(
            "snp",
            sample,
            tmp_path / "rejected",
            "--baq",
            "--reference-evidence",
            "gvcf",
        )
    assert str(error.value) == (
        "--baq requires bcftools 1.13 or newer for heuristic BAQ "
        "(detected: version not reported). Use --no-baq otherwise."
    )


@pytest.mark.parametrize(
    "suffix", [".TAB.GZ", pytest.param(".vcf.bgz", marks=needs_tools("bcftools"))]
)
def test_3161_custom_columns_compressed_suffixes(tmp_path, suffix):
    from wgsextract_cli.commands.annotate.custom import _annotation_columns

    path = tmp_path / ("scores" + suffix)
    if suffix == ".TAB.GZ":
        path.write_bytes(gzip.compress(b"#CHROM\tPOS\tHG\n", mtime=0))
        expected = "CHROM,POS,INFO/HG"
    else:
        path.write_bytes(
            gzip.compress(
                b'##fileformat=VCFv4.2\n##INFO=<ID=HG,Number=1,Type=String,Description="Score">\n'
                b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
                mtime=0,
            )
        )
        expected = "ID,INFO/HG"
    assert _annotation_columns(str(path)) == expected
