import csv
import functools
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Sequence
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.home_isolation import state_directory_setting
from tests.htslib_helpers import needs_tools, sam_to_bam
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.commands.inspect import metrics, render, runner
from wgsextract_cli.commands.qc import coverage
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.results import CommandResult, collecting
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.main import main

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_THIS_FILE = Path(__file__).resolve()
_PYSAM_LOCK = threading.Lock()
_REAL_BUILD_PARSER = cli_parser.build_parser
_BGZF_EOF = (
    b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00\x1b\x00"
    b"\x03\x00\x00\x00\x00\x00\x00\x00\x00\x00"
)


@functools.lru_cache(maxsize=16)
def _cached_parser(
    snapshot: tuple[tuple[str, str], ...], lazy: bool
) -> tuple[cli_parser.argparse.ArgumentParser, cli_parser.argparse.ArgumentParser]:
    del snapshot
    return _REAL_BUILD_PARSER(lazy=lazy)


def _fast_build_parser(
    *, lazy: bool = False
) -> tuple[cli_parser.argparse.ArgumentParser, cli_parser.argparse.ArgumentParser]:
    snapshot = tuple(
        sorted(
            (key, repr(value))
            for key, value in settings.items()
            if key != "state_directory"
        )
    )
    return _cached_parser(snapshot, lazy)


@pytest.fixture(autouse=True)
def _reuse_cli_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_parser, "build_parser", _fast_build_parser)


def _pre_resolved_tool(tool_name: str) -> Path | None:
    configured = get_tool_path(tool_name)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_pre_resolved(exe: str, expected: Path | None, *, has_env: bool) -> bool:
    if expected is None:
        return False
    is_abs = os.path.isabs(exe)
    if has_env and not is_abs:
        return False
    if not is_abs and (os.sep in exe or (bool(os.altsep) and os.altsep in exe)):
        return False
    candidate = exe if is_abs else shutil.which(exe)
    if not candidate:
        return False
    try:
        return Path(candidate).resolve() == expected
    except OSError:
        return False


def _run_pysam_samtools_query(
    cmd: list[str], *, samtools_path: Path | None, has_env: bool
) -> tuple[int, str, str] | None:
    if _pysam is None or len(cmd) < 2:
        return None
    args = cmd[1:]
    if args == ["--version"] or not _matches_pre_resolved(
        cmd[0], samtools_path, has_env=has_env
    ):
        return None

    # samtools view -H --no-PG [-T <ref> | --reference <ref>] <path>
    if args[0] == "view":
        rest = args[1:]
        ref: str | None = None
        target: str | None = None
        saw_h = False
        saw_no_pg = False
        idx = 0
        valid = True
        while idx < len(rest):
            tok = rest[idx]
            if tok == "-H":
                saw_h = True
                idx += 1
            elif tok == "--no-PG":
                saw_no_pg = True
                idx += 1
            elif tok in ("-T", "--reference") and idx + 1 < len(rest):
                ref = rest[idx + 1]
                idx += 2
            elif not tok.startswith("-") and target is None and idx == len(rest) - 1:
                target = tok
                idx += 1
            else:
                valid = False
                break
        if (
            valid
            and saw_h
            and saw_no_pg
            and target
            and target != "-"
            and target.lower().endswith((".bam", ".cram"))
            and Path(target).is_file()
        ):
            mode = "rc" if target.lower().endswith(".cram") else "rb"
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.AlignmentFile(
                        target, mode, reference_filename=ref
                    ) as af:
                        return (0, str(af.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

    # samtools idxstats <bam_path>
    if len(args) == 2 and args[0] == "idxstats":
        target = args[1]
        if (
            target.lower().endswith(".bam")
            and Path(target).is_file()
            and (
                Path(f"{target}.bai").is_file()
                or Path(target).with_suffix(".bai").is_file()
            )
        ):
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.AlignmentFile(target, "rb") as af:
                        rows = [
                            f"{s.contig}\t{af.get_reference_length(s.contig)}\t{s.mapped}\t{s.unmapped}\n"
                            for s in af.get_index_statistics()
                        ]
                        rows.append(f"*\t0\t0\t{af.nocoordinate}\n")
                        return (0, "".join(rows), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

    # samtools quickcheck [-v] <bam_path>
    if args[0] == "quickcheck" and (
        (len(args) == 2 and not args[1].startswith("-"))
        or (len(args) == 3 and args[1] == "-v" and not args[2].startswith("-"))
    ):
        target = args[-1]
        target_path = Path(target)
        if target.lower().endswith(".bam") and target_path.is_file():
            try:
                size = target_path.stat().st_size
                if size >= len(_BGZF_EOF):
                    with target_path.open("rb") as raw:
                        raw.seek(-len(_BGZF_EOF), os.SEEK_END)
                        has_eof = raw.read(len(_BGZF_EOF)) == _BGZF_EOF
                    if has_eof:
                        with _PYSAM_LOCK:
                            prev = _pysam.set_verbosity(0)
                            try:
                                with _pysam.AlignmentFile(target, "rb") as af:
                                    _ = af.header.references
                                return (0, "", "")
                            except (OSError, ValueError):
                                return None
                            finally:
                                _pysam.set_verbosity(prev)
            except OSError:
                return None

    return None


@pytest.fixture(autouse=True)
def _fast_samtools_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    real_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [
            proc
            for proc in processes
            if isinstance(getattr(proc, "pid", None), int) and proc.pid > 0
        ]
        if real:
            real_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate)
    for mod_name, mod in list(sys.modules.items()):
        if mod is None or not mod_name.startswith("wgsextract_cli"):
            continue
        for attr, value in list(vars(mod).items()):
            if value is real_terminate:
                monkeypatch.setattr(mod, attr, _safe_terminate)

    samtools_path = _pre_resolved_tool("samtools")
    if _pysam is None or samtools_path is None:
        return

    prev_spawn = process_registry.ProcessRegistry.spawn

    def _safe_spawn(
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
        compatible_stdin = stdin in (None, subprocess.DEVNULL)
        if same_cwd and compatible_stdin:
            result = _run_pysam_samtools_query(
                cmd_list,
                samtools_path=samtools_path,
                has_env=kwargs.get("env") is not None,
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

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _safe_spawn)


def _write_sorted_bam(
    bam_path: Path,
    contigs: Sequence[tuple[str, int]],
    records: Sequence[tuple[str, int, int, str, str]],
) -> str:
    """Write coordinate-sorted 100 bp M-cigar records as an indexed BAM."""
    if _pysam is not None:
        header = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [{"SN": name, "LN": length} for name, length in contigs],
        }
        with _PYSAM_LOCK:
            with _pysam.AlignmentFile(str(bam_path), "wb", header=header) as out:
                for qname, ref_id, pos0, seq, qual in records:
                    seg = _pysam.AlignedSegment(out.header)
                    seg.query_name = qname
                    seg.flag = 0
                    seg.reference_id = ref_id
                    seg.reference_start = pos0
                    seg.mapping_quality = 60
                    seg.cigartuples = [(0, len(seq))]
                    seg.query_sequence = seq
                    seg.query_qualities = _pysam.qualitystring_to_array(qual)
                    out.write(seg)
            _pysam.index(str(bam_path))
        return str(bam_path)
    header_lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        *(f"@SQ\tSN:{name}\tLN:{length}" for name, length in contigs),
    ]
    sam_records = [
        f"{qname}\t0\t{contigs[ref_id][0]}\t{pos0 + 1}\t60\t{len(seq)}M\t*\t0\t0\t{seq}\t{qual}"
        for qname, ref_id, pos0, seq, qual in records
    ]
    return sam_to_bam(header_lines + sam_records, bam_path)


HG38_MD5 = "bd894134bddba260df88a90123a2ee9c"
BODY_SAMPLE = metrics.BodySample(
    1000, 150.0, 2.0, 300.0, 50.0, True, "A00910:1:ABCDEFGHI:1:1:1:1"
)
IDXSTATS = (
    [
        {"name": "1", "length": 248956422, "mapped": 1000000, "unmapped": 0},
        {"name": "X", "length": 155270560, "mapped": 1000000, "unmapped": 0},
        {"name": "Y", "length": 57227415, "mapped": 500000, "unmapped": 0},
    ],
    461454397,
    2500000,
    0,
)


@pytest.fixture
def info_env(tmp_path, monkeypatch):
    """A real (dummy) input file with all samtools-backed helpers mocked."""
    sample = tmp_path / "sample.bam"
    sample.write_bytes(b"not really a bam")
    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.input.validate_alignment_input",
        lambda _path: None,
    )
    mocks = {
        "verify_dependencies": None,
        "log_dependency_info": None,
        "get_bam_header": "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:1\tLN:248956422",
        "calculate_bam_md5": HG38_MD5,
        "is_sorted": True,
        "get_file_stats": (50.0, True),
        "run_body_sample": BODY_SAMPLE,
        "parse_idxstats": IDXSTATS,
    }
    calls: dict[str, int] = {}
    for name, value in mocks.items():

        def fake(*_args, _name=name, _value=value, **_kwargs):
            calls[_name] = calls.get(_name, 0) + 1
            return _value

        monkeypatch.setattr(runner, name, fake)
    monkeypatch.setattr(
        "wgsextract_cli.core.variant_files.get_file_version", lambda _p: "BAM"
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.variant_files.resolve_reference",
        lambda ref, _md5, **_k: ref,
    )
    return sample, calls


def _run_cli(*args: str) -> str:
    out = io.StringIO()
    with redirect_stdout(out), patch.object(sys, "argv", ["wgsextract-cli", *args]):
        main()
    return out.getvalue()


def _run_info(sample: Path, *args: str) -> str:
    return _run_cli(*args, "--input", str(sample), "--outdir", str(sample.parent))


def test_info_fast_mode(info_env):
    sample, _calls = info_env
    output = _run_info(sample, "inspect")

    assert "Reference Genome            hg38 [hg38h] (Num), , 1 SNs" in output
    assert "File Stats                  Sorted, Indexed, 50.0 GBs" in output
    assert "Avg Read Length             150 bp" in output
    assert "Avg Insert Size             300 bp" in output
    assert "Sequencer                   Illumina NS 6000 (Dante)" in output
    cache = json.loads(next(sample.parent.glob("manifests/*.json")).read_text(encoding="utf-8"))  # fmt: skip
    assert cache["input_signature"]["size"] == sample.stat().st_size


def test_info_detailed_mode(info_env):
    sample, _calls = info_env
    output = _run_info(sample, "inspect", "--detailed")

    assert "hg38 [hg38h] (Num), , 1 SNs" in output
    assert "150 bp" in output
    assert "Bio Gender                  Unknown" in output
    assert "Illumina NS 6000 (Dante)" in output
    assert "File Content                Auto, X, Y" in output


def test_info_csv_mode_is_pure_csv_and_cached(info_env):
    sample, calls = info_env
    output = _run_info(sample, "inspect", "--detailed", "--csv")

    lines = output.splitlines()
    assert lines[0] == (
        "Seq Name,Model Len,Model N Len,# Segs Map,Map Gbases,Map ARD,Breadth Coverage"
    )
    assert all(line.count(",") == 6 for line in lines)
    assert any(line.startswith("1,248956422") for line in lines)

    # The freshly computed table was cached, so a second run is a cache hit.
    assert _run_info(sample, "inspect", "--detailed", "--csv") == output
    assert calls["parse_idxstats"] == 1


def test_info_cache_invalidated_when_input_changes(info_env):
    sample, calls = info_env
    _run_info(sample, "inspect")
    _run_info(sample, "inspect")
    assert calls["run_body_sample"] == 1

    sample.write_bytes(b"a different, replaced input file")
    _run_info(sample, "inspect")
    assert calls["run_body_sample"] == 2


@needs_tools("samtools")
def test_1215_info_recomputes_metrics_for_same_size_and_mtime_bam(tmp_path):
    sample = tmp_path / "sample.bam"
    samtools = get_tool_path("samtools")
    assert samtools is not None
    (tmp_path / "genome-config.toml").write_text("", encoding="utf-8")
    workspace = SampleWorkspace(tmp_path)

    def bam_bytes(read_length, read_name):
        bases, quality = "A" * read_length, "I" * read_length
        if _pysam is not None:
            header = {
                "HD": {"VN": "1.6", "SO": "coordinate"},
                "SQ": [{"SN": "1", "LN": 248956422}],
            }
            with _PYSAM_LOCK, tempfile.TemporaryDirectory(dir=tmp_path) as stage:
                out_path = Path(stage) / "u.bam"
                with _pysam.AlignmentFile(str(out_path), "wbu", header=header) as out:
                    seg = _pysam.AlignedSegment(out.header)
                    seg.query_name = read_name
                    seg.flag = 0
                    seg.reference_id = 0
                    seg.reference_start = 9
                    seg.mapping_quality = 60
                    seg.cigartuples = [(0, read_length)]
                    seg.query_sequence = bases
                    seg.query_qualities = _pysam.qualitystring_to_array(quality)
                    out.write(seg)
                return out_path.read_bytes()
        sam = (
            "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:1\tLN:248956422\n"
            f"{read_name}\t0\t1\t10\t60\t{read_length}M\t*\t0\t0\t{bases}\t{quality}\n"
        )
        return subprocess.run(
            [*_tool_command_parts(samtools), "view", "-u", "--no-PG", "-"],
            input=sam.encode(),
            capture_output=True,
            check=True,
        ).stdout

    # Two extra bases occupy three bytes in uncompressed BAM. Shorten the
    # read name by three bytes so both valid BAMs have the same size.
    sample.write_bytes(bam_bytes(20, "read000"))
    assert "20 bp" in _run_info(sample, "inspect")
    workspace.record("sex", sample, "Female", method="screening", confidence="high")
    assert workspace.detected("sex", sample) is not None
    cache = tmp_path / "manifests" / "sample.bam.wgse_info.json"
    assert json.loads(cache.read_text(encoding="utf-8"))["avg_read_len"] == 20
    before = sample.stat()

    sample.write_bytes(bam_bytes(22, "read"))
    os.utime(sample, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = sample.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )
    assert "22 bp" in _run_info(sample, "inspect")
    assert json.loads(cache.read_text(encoding="utf-8"))["avg_read_len"] == 22
    assert workspace.detected("sex", sample) is None
    read_length = workspace.detected("read_length", sample)
    assert read_length is not None and read_length.value == 22


def test_1215_cached_info_returns_no_metrics_for_a_missing_input(tmp_path):
    assert metrics.cached_info(str(tmp_path / "missing.bam")) is None


@pytest.mark.parametrize("payload", ['{"filename": "x", "avg_read_len": 99}', "{bad"])
def test_info_legacy_or_corrupt_cache_is_recomputed(info_env, payload):
    sample, calls = info_env
    Path(str(sample) + ".wgse_info.json").write_text(
        payload, encoding="utf-8"
    )  # where it used to be

    output = _run_info(sample, "inspect")

    assert calls["run_body_sample"] == 1
    assert "Avg Read Length             150 bp" in output


def test_cached_reference_from_older_detection_is_recomputed(info_env):
    # #77: a cache whose read metrics are valid but whose reference
    # classification came from older, wrong detection.
    sample, calls = info_env
    _run_info(sample, "inspect", "--detailed")
    cache_path = sample.parent / "manifests" / f"{sample.name}.wgse_info.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    cache["ref_model_str"] = "hg19 (Chr), , 1 SNs"
    cache_path.write_text(json.dumps(cache), encoding="utf-8")

    output = _run_info(sample, "inspect", "--detailed")

    assert "hg38 [hg38h] (Num), , 1 SNs" in output
    assert calls["run_body_sample"] == 2
    assert calls["parse_idxstats"] == 2
    assert json.loads(cache_path.read_text(encoding="utf-8"))[
        "ref_model_str"
    ].startswith("hg38 [hg38h]")


def test_reference_name_counts_only_for_a_fasta_the_user_named(info_env, monkeypatch):
    sample, _calls = info_env
    monkeypatch.setattr(runner, "calculate_bam_md5", lambda *_a, **_k: "0" * 32)
    monkeypatch.setattr(
        runner, "get_bam_header", lambda *_a, **_k: "@SQ\tSN:contig_a\tLN:1000"
    )
    # The library search picked an hg19 FASTA; that says nothing about the input.
    monkeypatch.setattr(
        "wgsextract_cli.core.variant_files.resolve_reference",
        lambda _ref, _md5, **_k: "/library/genomes/hg19.fa.gz",
    )
    assert "Unknown, 1 SNs" in _run_info(sample, "inspect")

    fasta = sample.parent / "hg38.fa.gz"
    fasta.write_bytes(b"")
    output = _run_info(sample, "inspect", "--ref", str(fasta))
    assert "GRCh38, , 1 SNs" in output


def test_json_reports_the_library_resolved_reference(info_env, monkeypatch, capsys):
    sample, _calls = info_env
    fasta = sample.parent / "library" / "hs38.fa.gz"
    fasta.parent.mkdir()
    fasta.write_bytes(b"")
    monkeypatch.setattr(
        "wgsextract_cli.core.variant_files.resolve_reference",
        lambda _ref, _md5, **_k: str(fasta),
    )
    argv = ["wgsextract-cli", "inspect", "--json", "--input", str(sample)]
    with patch.object(sys, "argv", argv):
        main()
    reference = json.loads(capsys.readouterr().out)["provenance"]["reference"]
    assert reference["path"] == str(fasta) and reference["build"] == "hg38"


def test_region_coverage_does_not_poison_whole_genome_cache(info_env, monkeypatch):
    sample, _calls = info_env
    seen = []

    def fake_full_coverage(input_p, ref_p, out_p, region=None, legacy_p=None, **_):
        seen.append((os.path.basename(out_p), legacy_p))
        return {"1": "42 %"}

    monkeypatch.setattr(coverage, "run_full_coverage", fake_full_coverage)
    region_out = _run_info(sample, "qc", "coverage", "-r", "1:1-1000")
    assert "42 %" in region_out
    assert seen == [("sample.bam_1_1_1000_coverage.tsv", None)]
    assert not (sample.parent / "manifests" / f"{sample.name}.wgse_info.json").exists()

    detailed = _run_info(sample, "inspect", "--detailed")
    assert "42 %" not in detailed


def test_info_errors_exit_nonzero(tmp_path, info_env, monkeypatch):
    sample, _calls = info_env
    monkeypatch.setattr(runner, "get_bam_header", lambda *_a, **_k: "")
    with pytest.raises(SystemExit) as exc:
        _run_info(sample, "inspect")
    assert exc.value.code != 0


def test_global_options_before_subcommand_are_preserved(tmp_path):
    with (
        patch("wgsextract_cli.commands.inspect.cmd_inspect") as mock_run,
        patch("wgsextract_cli.core.alignment.input.validate_alignment_input"),
    ):
        _run_cli(
            "--input",
            "sample.bam",
            "--outdir",
            str(tmp_path),
            "--ref",
            "ref",
            "inspect",
        )

    args = mock_run.call_args.args[0]
    assert args.input == "sample.bam"
    assert args.outdir == str(tmp_path)
    assert args.ref == "ref"


def test_load_n_counts_reads_reference_bundle_format(tmp_path):
    ref = tmp_path / "hs38.fa.gz"
    ref.write_bytes(b"")
    (tmp_path / "hs38_ncnt.csv").write_text(
        "#Processing Ref Model: hs38.fa.gz with >300bp runs of N\n"
        "#Seq\tNumBP\tNumNs\tNumNreg\n"
        "chr1\t248,956,422\t18,475,410\t40\n"
        "chrM\t16,569\t0\t0\n"
        "chrX\t156,040,895\tnot-a-number\t1\n"
        "\n"
        # Genome totals trailer; its first field is a sequence count, not a contig.
        "#TOTALS:\n"
        "2\t249,000,000\t18,475,410\t40\t\t\t0\n",
        encoding="utf-8",
    )

    assert metrics.load_n_counts(str(ref)) == {"1": 18475410, "M": 0}


def test_load_n_counts_accepts_two_column_csv(tmp_path):
    ref = tmp_path / "custom.fasta"
    ref.write_bytes(b"")
    (tmp_path / "custom_ncnt.csv").write_text('#SN,NumNs\nMT,5\n2,"1,000"\n', encoding="utf-8")  # fmt: skip

    assert metrics.load_n_counts(str(ref)) == {"M": 5, "2": 1000}


def test_contig_key_normalization():
    assert metrics.contig_key("chr1") == "1"
    assert metrics.contig_key("chrMT") == "M"
    assert metrics.contig_key("MT") == "M"
    assert metrics.contig_key("chrUn_KI270302v1") == "UN_KI270302V1"
    assert metrics.is_primary_contig("chrX")
    assert not metrics.is_primary_contig("chrM")


IDX = [
    {"name": "chr1", "length": 1_000_000, "mapped": 1, "unmapped": 0},
    {"name": "chr2", "length": 200_000, "mapped": 1, "unmapped": 0},
    {"name": "chrM", "length": 16569, "mapped": 1, "unmapped": 0},
    {"name": "tiny", "length": 500, "mapped": 1, "unmapped": 0},
]


def test_sample_targets_resolve_regions_and_aliases():
    assert render._resolve_sample_targets(IDX, None) == [
        ("chr1", 1, 1_000_000),
        ("chr2", 1, 200_000),
    ]
    assert render._resolve_sample_targets(IDX, "1") == [("chr1", 1, 1_000_000)]
    assert render._resolve_sample_targets(IDX, "chr1:1-1000") == [("chr1", 1, 1000)]
    assert render._resolve_sample_targets(IDX, "MT") == [("chrM", 1, 16569)]
    assert render._resolve_sample_targets(IDX, "tiny") == [("tiny", 1, 500)]
    with pytest.raises(WGSExtractError):
        render._resolve_sample_targets(IDX, "chr9")
    with pytest.raises(WGSExtractError):
        render._resolve_sample_targets(IDX, "chr1:500-100")


def test_sample_windows_are_proportional_and_in_bounds():
    targets = [("chr1", 1, 1_000_000), ("chr2", 1, 200_000), ("tiny", 1, 500)]
    windows = render._sample_windows(targets)
    per_contig = {name: 0 for name, _s, _e in targets}
    for name, start, end in windows:
        per_contig[name] += 1
        span_end = next(e for n, _s, e in targets if n == name)
        assert 0 <= start < end <= span_end
    assert per_contig["chr1"] > per_contig["chr2"] >= 10
    assert per_contig["tiny"] == 1
    assert ("tiny", 0, 500) in windows


def _write_coverage(path: Path, rows: list[tuple[str, int, int]]) -> None:
    lines = ["#rname\tstartpos\tendpos\tnumreads\tcovbases\tcoverage"]
    lines += [f"{n}\t1\t{length}\t10\t{cov}\t0" for n, length, cov in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_full_coverage_reuses_only_fresh_results(tmp_path, monkeypatch):
    sample = tmp_path / "s.bam"
    sample.write_bytes(b"x")
    out = tmp_path / "s.bam_coverage.tsv"
    commands = []

    def fake_run_command(cmd, *args, **kwargs):
        commands.append(cmd)
        _write_coverage(Path(cmd[cmd.index("-o") + 1]), [("chr1", 100, 50)])

    monkeypatch.setattr(render, "run_command", fake_run_command)

    _write_coverage(out, [("chr1", 100, 100)])
    stale = sample.stat().st_mtime - 10
    os.utime(out, (stale, stale))  # results older than the input
    assert render.run_full_coverage(str(sample), None, str(out)) == {
        "1": "50.00 %",
        "TOTAL_EST": "50.00 %",
    }
    assert len(commands) == 1
    assert render.run_full_coverage(str(sample), None, str(out))["1"] == "50.00 %"
    assert len(commands) == 1


def test_overlapping_full_coverage_runs_publish_independent_tables(
    tmp_path, monkeypatch
):
    sample = tmp_path / "s.bam"
    sample.touch()
    out = tmp_path / "s.bam_coverage.tsv"
    counts = iter((50, 75))

    def run_coverage(cmd):
        covered = next(counts)
        stage = Path(cmd[cmd.index("-o") + 1])
        _write_coverage(stage, [("chr1", 100, covered)])
        if covered == 50:
            # The other writer finishes before this one publishes its table.
            other = render.run_full_coverage(str(sample), None, str(out))
            assert other["1"] == "75.00 %"
            assert stage.exists()

    monkeypatch.setattr(render, "run_command", run_coverage)
    result = render.run_full_coverage(str(sample), None, str(out))
    assert result["1"] == "50.00 %"
    assert render.parse_samtools_coverage(str(out)) == {"chr1": (50, 100)}


def test_full_coverage_accepts_fresh_legacy_bincvg(tmp_path, monkeypatch):
    sample = tmp_path / "s.bam"
    sample.write_bytes(b"x")
    legacy = tmp_path / "s.bam_bincvg.csv"
    legacy.write_text(
        "chr\tzero\tnonzero\tsum nz\tfract nz\tavg nz\tavg all\tTotalBC\n"
        "chr1\t25\t75\t0\t0\t0\t0\t100\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        render, "run_command", lambda *a, **k: pytest.fail("should reuse legacy")
    )

    collected = CommandResult(command="qc coverage")
    with collecting(collected):
        result = render.run_full_coverage(
            str(sample),
            None,
            str(tmp_path / "s.bam_coverage.tsv"),
            legacy_p=str(legacy),
        )
    assert result["1"] == "75.00 %"
    # The manifest names the file the numbers came from, not the unwritten TSV.
    assert [record.path for record in collected.outputs] == [str(legacy)]


def test_full_coverage_failure_raises_and_leaves_no_output(tmp_path, monkeypatch):
    sample = tmp_path / "s.bam"
    sample.write_bytes(b"x")
    out = tmp_path / "s.bam_coverage.tsv"

    def failing(cmd, *args, **kwargs):
        Path(cmd[cmd.index("-o") + 1]).write_text("#partial\nchr1\t1\t9", encoding="utf-8")  # fmt: skip
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(render, "run_command", failing)
    with pytest.raises(WGSExtractError):
        render.run_full_coverage(str(sample), None, str(out))
    assert not list(tmp_path.glob("s.bam_coverage*"))


def _tiny_bam_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    def build(root: Path) -> None:
        read = "A" * 100
        qual = "I" * 100
        records = [
            (f"r{i}", 0, pos - 1, read, qual)
            for i, pos in enumerate(range(1, 5001, 100))
        ]
        _write_sorted_bam(
            root / "tiny.bam",
            (("chr1", 10000), ("chr2", 800)),
            records,
        )

    return atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "test-info-tiny"),
        b"tiny-bam-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=("tiny.bam", "tiny.bam.bai"),
        build=build,
    )


@pytest.fixture
def tiny_bam(tmp_path, tmp_path_factory):
    if not get_tool_path("samtools"):
        pytest.skip("samtools not available")
    cached = _tiny_bam_template(tmp_path_factory)
    bam = tmp_path / "tiny.bam"
    shutil.copy2(cached / "tiny.bam", bam)
    shutil.copy2(cached / "tiny.bam.bai", tmp_path / "tiny.bam.bai")
    return str(bam)


def test_coverage_commands_against_real_samtools(tiny_bam, tmp_path):
    idx_stats, *_ = metrics.parse_idxstats(str(tiny_bam))

    full = render.run_full_coverage(
        str(tiny_bam), None, str(tmp_path / "full.tsv"), region="chr1"
    )
    assert full == {"1": "50.00 %"}

    sampled = render.run_sampled_coverage(
        str(tiny_bam), None, idx_stats, str(tmp_path / "s.json"), region="chr1"
    )
    assert sampled == {"1": "~50.00 %"}
    assert json.loads((tmp_path / "s.json").read_text(encoding="utf-8")) == sampled

    exact = render.run_sampled_coverage(
        str(tiny_bam), None, idx_stats, str(tmp_path / "r.json"), "chr1:4901-5100"
    )
    assert exact == {"1": "~50.00 %"}
    assert render.run_sampled_coverage(
        str(tiny_bam), None, idx_stats, str(tmp_path / "c2.json"), "chr2"
    ) == {"2": "~0.00 %"}


@pytest.mark.parametrize("platform_mode", ["native", "cloud-capable"])
def test_1087_cli_info_no_cache_does_not_create_an_output_folder(
    tiny_bam: Path, tmp_path: Path, platform_mode: str
) -> None:
    config = tmp_path / "config.toml"
    # #1580: this child uses an explicit config and cannot inherit pytest's
    # in-process state isolation.
    config.write_text(state_directory_setting(tmp_path), encoding="utf-8")
    # #1506: check a fresh process so test imports don't mask startup costs.
    code = """
import sys

# #2536: exercise online-only admission on hosts without cloud placeholders.
if sys.argv[1] == "cloud-capable":
    from wgsextract_cli.core import paths

    paths.cloud_placeholders_supported = lambda: True

from wgsextract_cli.main import main

main(sys.argv[2:])
download_modules = {"urllib.request", "wgsextract_cli.core.ref_library.downloads"}
assert not (loaded := download_modules & sys.modules.keys()), sorted(loaded)
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            code,
            platform_mode,
            "--config",
            str(config),
            "--json",
            "inspect",
            "--input",
            str(tiny_bam),
            "--no-cache",
        ],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "ok"
    assert not (tmp_path / "WGSEv6").exists()
    record = json.loads((tmp_path / "state" / "last-run.json").read_text("utf-8"))
    assert record["result"]["command"] == "inspect"


def _stat(name, length, mapped):
    return {"name": name, "length": length, "mapped": mapped, "unmapped": 0}


@pytest.mark.parametrize(
    "path", ["/data/s.cram", r"C:\Users\Lab User\s.cram", "relative:name.cram"]
)
def test_file_version_reads_htsfile_output_after_the_path(path, monkeypatch):
    # A Windows path has a colon of its own; htsfile separates with ":\t".
    from types import SimpleNamespace

    from wgsextract_cli.core import variant_files

    def fake_run(cmd, **_kw):
        out = f"{path}:\tCRAM version 3.1 compressed sequence data\n"
        return SimpleNamespace(returncode=0, stdout=out)

    monkeypatch.setattr(variant_files, "run_command", fake_run)
    assert variant_files.get_file_version(path) == "CRAM version 3.1 compressed"


CRAM_REF_ERROR = (
    "[E::refs_load_fai] Failed to open reference file '/mnt/x/hg38.fa.gz'\n"
    '[W::cram_get_ref] Failed to populate reference "1"\n'
    "samtools view: retrieval of region #0 failed"
)


def _run_info_json(sample: Path, capsys) -> dict:
    argv = ["wgsextract-cli", "inspect", "--json", "--input", str(sample)]
    with patch.object(sys, "argv", argv):
        main()
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (CRAM_REF_ERROR, "cram_reference_missing"),
        ("[E::hts_open_format] Failed to open file", "reads_unreadable"),
    ],
)
def test_unreadable_reads_warn_and_report_unknown_not_zero(
    info_env, monkeypatch, capsys, error, code
):
    # A CRAM whose reference isn't installed decodes no reads: its read
    # metrics are unknown, not 0 bp single-end from an "Unknown" sequencer.
    sample, _calls = info_env
    unread = metrics.BodySample(0, 0, 0, 0, 0, False, None, error=error)
    monkeypatch.setattr(runner, "run_body_sample", lambda *_a, **_k: unread)

    result = _run_info_json(sample, capsys)

    metrics_out = result["metrics"]
    for key in ("avg_read_len", "is_paired", "avg_insert_size", "sequencer"):
        assert metrics_out[key] is None, key
    assert result["details"]["avg_read_len"] is None
    assert "read_sample_error" not in result["details"]
    warning = next(w for w in result["warnings"] if w["code"] == code)
    assert "Could not read the reads in sample.bam" in warning["message"]
    if code == "cram_reference_missing":
        assert "the hg38 reference is not installed" in warning["message"]
        assert "ref get hg38" in warning["message"]


def test_readable_reads_do_not_warn_about_unreadable_reads(info_env, capsys):
    sample, _calls = info_env
    codes = {w["code"] for w in _run_info_json(sample, capsys)["warnings"]}
    assert not codes & {"cram_reference_missing", "reads_unreadable"}


_HALF_N_NAMES = ("s.bam", "s.bam.bai", "ref.fa", "ref_ncnt.csv")


def _half_n_genome_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    def build(root: Path) -> None:
        (root / "ref.fa").write_text(
            f">chr1\n{'ACGT' * 1250}{'N' * 5000}\n>chr2\n{'ACGT' * 200}\n",
            encoding="utf-8",
        )
        (root / "ref_ncnt.csv").write_text(
            "#Seq\tNumBP\tNumNs\tNumNreg\nchr1\t10000\t5000\t1\nchr2\t800\t0\t0\n",
            encoding="utf-8",
        )
        read, qual = "A" * 100, "I" * 100
        records = [
            (f"{contig}r{pos}", idx, pos - 1, read, qual)
            for idx, (contig, end) in enumerate((("chr1", 5001), ("chr2", 401)))
            for pos in range(1, end, 100)
        ]
        _write_sorted_bam(
            root / "s.bam",
            (("chr1", 10000), ("chr2", 800)),
            records,
        )

    return atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "test-info-half-n"),
        b"half-n-genome-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=_HALF_N_NAMES,
        build=build,
    )


def _half_n_genome_with_bins_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = _half_n_genome_template(tmp_path_factory)

    def build(root: Path) -> None:
        for name in _HALF_N_NAMES:
            shutil.copy2(base / name, root / name)
        _run_info(
            root / "s.bam",
            "qc",
            "coverage",
            "--with-bins",
            "--ref",
            str(root / "ref.fa"),
        )

    return atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "test-info-half-n-bins"),
        b"half-n-genome-bins-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=(*_HALF_N_NAMES, "s.bam_coverage_bins.tsv"),
        build=build,
    )


def _half_n_genome(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, Path]:
    """chr1: 5 kb of sequence then 5 kb of N, all its sequence read; chr2: 800 bp,
    half read. The reference carries its count-ns sidecar."""
    if not get_tool_path("samtools"):
        pytest.skip("samtools not available")
    cached = _half_n_genome_template(tmp_path_factory)
    for name in _HALF_N_NAMES:
        shutil.copy2(cached / name, tmp_path / name)
    return tmp_path / "s.bam", tmp_path / "ref.fa"


def _half_n_genome_with_bins(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, Path, Path]:
    if not get_tool_path("samtools"):
        pytest.skip("samtools not available")
    cached = _half_n_genome_with_bins_template(tmp_path_factory)
    for name in _HALF_N_NAMES:
        shutil.copy2(cached / name, tmp_path / name)
    report = tmp_path / "s.bam_coverage_bins.tsv"
    shutil.copy2(cached / "s.bam_coverage_bins.tsv", report)
    os.utime(report, None)
    return tmp_path / "s.bam", tmp_path / "ref.fa", report


def _table_breadth(path: Path) -> dict[str, str]:
    rows = [line.split("\t") for line in path.read_text(encoding="utf-8").splitlines()]
    rows = [r for r in rows if not r[0].startswith("#")]
    col = rows[0].index("breadth_pct")
    return {r[0]: r[col] for r in rows[1:]}


def test_breadth_leaves_reference_ns_out_of_the_length(tmp_path, tmp_path_factory):
    """Breadth divided by the whole model length, Ns included, so a fully read
    contig with gaps reported well under 100 %."""
    bam, ref = _half_n_genome(tmp_path, tmp_path_factory)
    _run_info(bam, "qc", "coverage", "--ref", str(ref), "--format", "tsv")
    assert _table_breadth(tmp_path / "s.bam_chromosomes.tsv") == {
        "chr1": "100",
        "chr2": "50",
        "Total": "93.1",  # 5,400 read of the 5,800 non-N bases
    }

    sampled = _run_info(
        bam, "qc", "coverage", "--quick", "--ref", str(ref), "-r", "chr1"
    )
    assert "~100.00 %" in sampled
    # A partial span's share of the Ns is unknown, so it is a plain fraction.
    part = _run_info(bam, "qc", "coverage", "--ref", str(ref), "-r", "chr1:1-6000")
    assert "83.33 %" in part


def test_detailed_coverage_bins_leave_ns_out_and_feed_detailed_info(
    tmp_path, tmp_path_factory
):
    """Detailed Coverage (--with-bins) shows the v4 bin table, N column and
    N-free percentages; Detailed Info then shows the breadth it measured."""
    bam, ref = _half_n_genome(tmp_path, tmp_path_factory)
    shown = _run_info(bam, "qc", "coverage", "--with-bins", "--ref", str(ref))
    assert shown.startswith("Bin Coverage by Sequence Name")
    total = next(line for line in shown.splitlines() if line.startswith("Total"))
    assert total.split()[-2:] == ["93.10", "%"]  # 5,400 of 5,800 non-N bases

    report = tmp_path / "s.bam_coverage_bins.tsv"
    rows = [ln for ln in report.read_text(encoding="utf-8").splitlines() if not ln.startswith("#")]  # fmt: skip
    chr1 = next(r for r in csv.DictReader(rows, delimiter="\t"))
    assert chr1["Model N Len"] == "5000"
    assert chr1["Depth 0 bases"] == "5000"  # the Ns, which the fractions leave out
    assert float(chr1["Depth 0 fraction"]) == 0.0
    assert float(chr1["Depth 1-3 fraction"]) == 1.0

    # Without the metrics cache, Detailed Info reuses the saved coverage result.
    (tmp_path / "manifests" / "s.bam.wgse_info.json").unlink()
    _run_info(
        bam, "inspect", "--detailed", "--no-cache", "--ref", str(ref), "--format", "tsv"
    )
    assert _table_breadth(tmp_path / "s.bam_chromosomes.tsv")["chr1"] == "100"


def _bins_total(text: str) -> str:
    return next(ln for ln in text.splitlines() if ln.startswith("Total")).split()[-2]


def test_n_counts_counted_after_detailed_coverage_update_it_without_rescan(
    tmp_path, tmp_path_factory, monkeypatch
):
    """Review of the N-aware bins: a reference counted (ref check --count-ns) after a
    run must change the reused reports, not leave the old figures."""
    from wgsextract_cli.commands.qc import bins

    bam, ref = _half_n_genome(tmp_path, tmp_path_factory)
    ncnt = tmp_path / "ref_ncnt.csv"
    counts = ncnt.read_text(encoding="utf-8")
    ncnt.unlink()
    manifest = json.loads(
        _run_info(
            bam,
            "--json",
            "qc",
            "coverage",
            "--with-bins",
            "--ref",
            str(ref),
        )
    )
    assert "n_counts_unavailable" in {w["code"] for w in manifest["warnings"]}
    assert _table_breadth_from_cache(tmp_path)["chr1"] == "50.00 %"

    ncnt.write_text(counts, encoding="utf-8")
    status = json.loads(_run_info(bam, "--json", "qc", "coverage", "--status"))
    assert status["details"]["current"] is True
    monkeypatch.setattr(
        bins, "popen", Mock(side_effect=AssertionError("bins must be reused"))
    )
    shown = _run_info(bam, "qc", "coverage", "--with-bins", "--ref", str(ref))
    assert _bins_total(shown) == "93.10"
    report = tmp_path / "s.bam_coverage_bins.tsv"
    rows = [ln for ln in report.read_text(encoding="utf-8").splitlines() if not ln.startswith("#")]  # fmt: skip
    assert next(csv.DictReader(rows, delimiter="\t"))["Model N Len"] == "5000"
    assert _table_breadth_from_cache(tmp_path)["chr1"] == "100.00 %"


def _table_breadth_from_cache(folder: Path) -> dict[str, str]:
    cache = json.loads((folder / "manifests" / "s.bam.wgse_info.json").read_text(encoding="utf-8"))  # fmt: skip
    rows = list(csv.reader(io.StringIO(cache["chrom_table_csv"])))
    col = rows[0].index("Breadth Coverage")
    return {r[0]: r[col] for r in rows[1:]}


def test_bins_report_from_before_n_column_is_reused_with_ns(
    tmp_path, tmp_path_factory, monkeypatch
):
    from wgsextract_cli.commands.qc import bins

    bam, ref, report = _half_n_genome_with_bins(tmp_path, tmp_path_factory)
    old = [
        "\t".join(c for i, c in enumerate(line.split("\t")) if i != 2)
        for line in report.read_text(encoding="utf-8").splitlines()
        if not line.startswith("#")
    ]
    report.write_text("\n".join(old) + "\n", encoding="utf-8")
    monkeypatch.setattr(
        bins, "popen", Mock(side_effect=AssertionError("bins must be reused"))
    )
    rerun = _run_info(bam, "qc", "coverage", "--with-bins", "--ref", str(ref))
    assert _bins_total(rerun) == "93.10"
    assert "Model N Len" in report.read_text(encoding="utf-8")


def test_bins_report_from_1203_is_not_double_n_subtracted(
    tmp_path, tmp_path_factory, monkeypatch
):
    """Review of #1271: #1203 saved depth 0 less the Ns; reusing it subtracted
    them again."""
    from wgsextract_cli.commands.qc import bins

    bam, ref, report = _half_n_genome_with_bins(tmp_path, tmp_path_factory)
    lines = report.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        cols = line.split("\t")
        if cols[0] == "chr1":  # as #1203 wrote it: 5,000 Ns, none uncovered
            lines[i] = "\t".join([*cols[:3], "0", *cols[4:]])
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(
        bins, "popen", Mock(side_effect=AssertionError("bins must be reused"))
    )
    shown = _run_info(bam, "qc", "coverage", "--with-bins", "--ref", str(ref))
    assert _bins_total(shown) == "93.10"
    rows = [ln for ln in report.read_text(encoding="utf-8").splitlines() if not ln.startswith("#")]  # fmt: skip
    assert next(csv.DictReader(rows, delimiter="\t"))["Depth 0 bases"] == "5000"


def test_partial_region_needs_no_n_counts_and_csv_is_one_table(
    tmp_path, tmp_path_factory
):
    """Review of #1271: a partial span keeps every coordinate, so it must not
    ask for N counts; with --csv and --with-bins only the bins CSV prints."""
    bam, ref = _half_n_genome(tmp_path, tmp_path_factory)
    (tmp_path / "ref_ncnt.csv").unlink()
    args = ("qc", "coverage", "-r", "chr1:1-6000", "--ref", str(ref))
    manifest = json.loads(_run_info(bam, "--json", *args))
    assert "n_counts_unavailable" not in {w["code"] for w in manifest["warnings"]}
    out = _run_info(bam, *args, "--csv", "--with-bins")
    rows = list(csv.reader(out.splitlines()))
    assert [r[0] for r in rows] == ["Seq Name", "chr1"]
    bins = tmp_path / "s.bam_chr1_1_6000_coverage_bins.tsv"
    assert rows == list(csv.reader(bins.read_text(encoding="utf-8").splitlines(), delimiter="\t"))  # fmt: skip


def test_truncated_bins_report_is_rescanned(tmp_path, tmp_path_factory):
    """Review of #1271: a truncated row made reuse raise IndexError."""
    bam, ref, report = _half_n_genome_with_bins(tmp_path, tmp_path_factory)
    lines = report.read_text(encoding="utf-8").splitlines()
    report.write_text(
        "\n".join(
            ln if not ln.startswith("chr1") else "chr1\t10000\t5000\t5000"
            for ln in lines
        )
        + "\n",
        encoding="utf-8",
    )
    shown = _run_info(bam, "qc", "coverage", "--with-bins", "--ref", str(ref))
    assert _bins_total(shown) == "93.10"
