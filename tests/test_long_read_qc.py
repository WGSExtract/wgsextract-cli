"""#338: `info` reports long reads' N50, length histogram and mapped fraction,
and warns when the N50 is short or too few reads map."""

import json
import os
import random
import shutil
import subprocess
import sys
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fixture_cache_paths import shared_basetemp_cache
from tests.htslib_helpers import needs_htslib, sam_to_bam
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import atomic_fixture_cache
from wgsextract_cli import api
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.dependencies import get_tool_path

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_THIS_FILE = Path(__file__).resolve()
_PYSAM_LOCK = threading.Lock()
_BGZF_EOF = (
    b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00\x1b\x00"
    b"\x03\x00\x00\x00\x00\x00\x00\x00\x00\x00"
)

LENGTH = 300_000
QUAL = "5"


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


def _write_indexed_fasta_direct(path: Path, seqs: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    offset = 0
    fai_lines: list[str] = []
    with path.open("wb") as stream:
        for name, seq in seqs.items():
            header = f">{name}\n".encode()
            body = seq.encode("ascii")
            stream.write(header)
            offset += len(header)
            fai_lines.append(
                f"{name}\t{len(body)}\t{offset}\t{len(body)}\t{len(body) + 1}\n"
            )
            stream.write(body)
            stream.write(b"\n")
            offset += len(body) + 1
    Path(f"{path}.fai").write_text("".join(fai_lines), encoding="utf-8")
    return path


def _write_bam_direct(
    path: Path,
    *,
    contigs: Sequence[tuple[str, int]],
    rg: dict[str, str] | None,
    sorted_coord: bool,
    records: Sequence[
        tuple[str, int, int, int, list[tuple[int, int]] | None, str | None, str | None]
    ],
) -> str:
    """Write coordinate-sorted records directly via pysam and index the BAM."""
    header: dict[str, Any] = {
        "HD": {"VN": "1.6", **({"SO": "coordinate"} if sorted_coord else {})},
        "SQ": [{"SN": name, "LN": length} for name, length in contigs],
    }
    if rg is not None:
        header["RG"] = [rg]
    rg_id = rg["ID"] if rg is not None else None
    qual_cache: dict[str, Any] = {}
    with _PYSAM_LOCK:
        with _pysam.AlignmentFile(str(path), "wb", header=header) as out:
            for qname, flag, ref_id, pos0, cigar, seq, qual in records:
                seg = _pysam.AlignedSegment(out.header)
                seg.query_name = qname
                seg.flag = flag
                seg.reference_id = ref_id
                seg.reference_start = pos0
                seg.mapping_quality = 60 if ref_id >= 0 else 0
                if cigar is not None:
                    seg.cigartuples = cigar
                seg.query_sequence = seq
                if qual is not None:
                    arr = qual_cache.get(qual)
                    if arr is None:
                        arr = _pysam.qualitystring_to_array(qual)
                        qual_cache[qual] = arr
                    seg.query_qualities = arr
                else:
                    seg.query_qualities = None
                if rg_id is not None:
                    seg.set_tag("RG", rg_id)
                out.write(seg)
        _pysam.index(str(path))
    return str(path)


@pytest.fixture(scope="session")
def genome(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str]:
    seq = "".join(random.Random(338).choices("ACGT", k=LENGTH))

    def build(root: Path) -> None:
        _write_indexed_fasta_direct(root / "ref.fa", {"chr1": seq})

    cached = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "long-read-qc-genome"),
        b"lrqc-genome-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=("ref.fa", "ref.fa.fai"),
        build=build,
    )
    return seq, str(cached / "ref.fa")


def _ont_bam(path, genome, *, read_bp=4_000, unmapped=10, aligned=True):
    """90 reads, one record every 800 bp: each read's primary record and three
    supplementary ones align 1 kb of it (360 mapped records), plus `unmapped`
    reads. So 90 of 100 reads map, though 360 of 370 records do."""
    seq, _ref = genome
    rng = random.Random(1)
    clip = read_bp - 1_000
    if _pysam is not None:
        qual = QUAL * read_bp
        mapped_cigar = [(0, 1_000), (4, clip)]
        parsed_records: list[
            tuple[
                str,
                int,
                int,
                int,
                list[tuple[int, int]] | None,
                str | None,
                str | None,
            ]
        ] = []
        for k in range(360 if aligned else 0):
            pos = 1 + k * 800
            read = seq[pos - 1 : pos + 999] + "".join(rng.choices("ACGT", k=clip))
            flag = 0 if k % 4 == 0 else 2048
            parsed_records.append(
                (f"r{k // 4}", flag, 0, pos - 1, mapped_cigar, read, qual)
            )
        for i in range(unmapped if aligned else 100):
            read = "".join(rng.choices("ACGT", k=read_bp))
            parsed_records.append((f"u{i}", 4, -1, -1, None, read, qual))
        return _write_bam_direct(
            Path(path),
            contigs=(("chr1", LENGTH),),
            rg={"ID": "ont", "SM": "HG002", "PL": "ONT"},
            sorted_coord=aligned,
            records=parsed_records,
        )
    records = []
    for k in range(360 if aligned else 0):
        pos = 1 + k * 800
        read = seq[pos - 1 : pos + 999] + "".join(rng.choices("ACGT", k=clip))
        flag = 0 if k % 4 == 0 else 2048
        records.append(
            f"r{k // 4}\t{flag}\tchr1\t{pos}\t60\t1000M{clip}S\t*\t0\t0\t"
            f"{read}\t{QUAL * read_bp}\tRG:Z:ont"
        )
    for i in range(unmapped if aligned else 100):
        read = "".join(rng.choices("ACGT", k=read_bp))
        records.append(
            f"u{i}\t4\t*\t0\t0\t*\t*\t0\t0\t{read}\t{QUAL * read_bp}\tRG:Z:ont"
        )
    header = [
        "@HD\tVN:1.6\tSO:coordinate" if aligned else "@HD\tVN:1.6",
        f"@SQ\tSN:chr1\tLN:{LENGTH}",
        "@RG\tID:ont\tSM:HG002\tPL:ONT",
    ]
    return sam_to_bam(header + records, path)


def _default_ont_bam_template(
    tmp_path_factory: pytest.TempPathFactory, genome: tuple[str, str]
) -> Path:
    def build(root: Path) -> None:
        _ont_bam(root / "ont.bam", genome)

    return atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "long-read-qc-ont-bam"),
        b"default-ont-bam-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=("ont.bam", "ont.bam.bai"),
        build=build,
    )


def _copy_default_ont_bam(
    dest: Path, tmp_path_factory: pytest.TempPathFactory, genome: tuple[str, str]
) -> str:
    cached = _default_ont_bam_template(tmp_path_factory, genome)
    shutil.copy2(cached / "ont.bam", dest)
    shutil.copy2(cached / "ont.bam.bai", Path(f"{dest}.bai"))
    return str(dest)


def _default_ont_expected_mapped_pct(
    tmp_path_factory: pytest.TempPathFactory,
    genome: tuple[str, str],
    measured_pct: float | None = None,
) -> float:
    cached_bam = _default_ont_bam_template(tmp_path_factory, genome)

    def build(root: Path) -> None:
        pct = (
            measured_pct
            if measured_pct is not None
            else float(
                _info(str(cached_bam / "ont.bam"), genome, root).metrics[
                    "mapped_read_pct"
                ]
            )
        )
        (root / "expected.json").write_text(
            json.dumps({"mapped_read_pct": pct}),
            encoding="utf-8",
        )

    cached = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "long-read-qc-ont-expected"),
        b"default-ont-expected-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=("expected.json",),
        build=build,
    )
    return float(
        json.loads((cached / "expected.json").read_text(encoding="utf-8"))[
            "mapped_read_pct"
        ]
    )


def _info(bam, genome, tmp_path, detailed=True):
    return api.inspect.inspect(
        api.InspectParams(
            input=bam, ref=genome[1], outdir=tmp_path / "out", detailed=detailed
        )
    )


def _codes(result):
    return {w.code: w.details for w in result.warnings}


@needs_htslib
def test_long_reads_get_an_exact_n50_and_length_histogram(
    genome, tmp_path, tmp_path_factory
):
    bam = _copy_default_ont_bam(tmp_path / "ont.bam", tmp_path_factory, genome)
    result = _info(bam, genome, tmp_path, False)
    assert result.metrics["read_n50"] == 4_000
    lengths = result.details["read_lengths"]
    # Every read was sampled, so the N50 is exact, not an estimate.
    assert lengths["exact"] and lengths["sampled_reads"] == 100
    [full] = [row for row in lengths["length_histogram"] if row["reads"]]
    assert (full["min_bp"], full["max_bp"], full["reads_pct"]) == (2_000, 5_000, 100)
    assert "short_read_n50" not in _codes(result)


@needs_htslib
def test_short_long_reads_warn_of_a_short_n50(genome, tmp_path):
    bam = _ont_bam(tmp_path / "short.bam", genome, read_bp=1_500)
    warning = _codes(_info(bam, genome, tmp_path, False))["short_read_n50"]
    assert warning["read_n50"] == 1_500


@needs_htslib
def test_mapped_fraction_counts_reads_not_supplementary_records(
    genome, tmp_path, tmp_path_factory
):
    """90 of 100 reads map. idxstats' records (360 of 370) would say 97%, so
    a contaminated or wrongly referenced sample would pass the 95% check."""
    bam = _copy_default_ont_bam(tmp_path / "ont.bam", tmp_path_factory, genome)
    measured_pct: float | None = None
    for _run in ("measured", "cached"):
        result = _info(bam, genome, tmp_path)
        assert result.metrics["mapped_read_pct"] == pytest.approx(90, abs=1.5)
        warning = _codes(result)["low_mapped_read_fraction"]
        assert warning["mapped_read_pct"] == result.metrics["mapped_read_pct"]
        if measured_pct is None:
            measured_pct = float(result.metrics["mapped_read_pct"])
    assert measured_pct is not None
    _default_ont_expected_mapped_pct(
        tmp_path_factory, genome, measured_pct=measured_pct
    )


@needs_htslib
def test_well_mapped_long_reads_raise_no_mapping_warning(genome, tmp_path):
    result = _info(_ont_bam(tmp_path / "ok.bam", genome, unmapped=0), genome, tmp_path)
    assert result.metrics["mapped_read_pct"] == pytest.approx(100)
    assert "low_mapped_read_fraction" not in _codes(result)


@needs_htslib
def test_unaligned_long_reads_get_an_n50_but_no_mapped_fraction(genome, tmp_path):
    bam = _ont_bam(tmp_path / "ubam.bam", genome, aligned=False)
    result = _info(bam, genome, tmp_path)
    assert result.metrics["read_n50"] == 4_000
    assert "mapped_read_pct" not in result.metrics
    assert "low_mapped_read_fraction" not in _codes(result)


@needs_htslib
def test_short_reads_get_no_long_read_qc(genome, tmp_path):
    seq, _ref = genome
    if _pysam is not None:
        qual = QUAL * 150
        cigar = [(0, 150)]
        bam = _write_bam_direct(
            tmp_path / "sr.bam",
            contigs=(("chr1", LENGTH),),
            rg={"ID": "ill", "SM": "HG002", "PL": "ILLUMINA"},
            sorted_coord=True,
            records=[
                (f"s{i}", 0, 0, i * 100, cigar, seq[i * 100 : i * 100 + 150], qual)
                for i in range(500)
            ],
        )
    else:
        records = [
            f"s{i}\t0\tchr1\t{1 + i * 100}\t60\t150M\t*\t0\t0\t"
            f"{seq[i * 100 : i * 100 + 150]}\t{QUAL * 150}\tRG:Z:ill"
            for i in range(500)
        ]
        header = ["@HD\tVN:1.6\tSO:coordinate", f"@SQ\tSN:chr1\tLN:{LENGTH}",
                  "@RG\tID:ill\tSM:HG002\tPL:ILLUMINA"]  # fmt: skip
        bam = sam_to_bam(header + records, tmp_path / "sr.bam")
    result = _info(bam, genome, tmp_path)
    assert "read_n50" not in result.metrics
    assert "mapped_read_pct" not in result.metrics


@needs_htslib
def test_qc_failed_reads_count_in_the_n50(genome, tmp_path):
    """Review of #461: a library of mostly short QC-failed reads got the
    passing reads' healthy N50, called exact."""
    rng = random.Random(2)
    if _pysam is not None:
        bam = _write_bam_direct(
            tmp_path / "qcfail.bam",
            contigs=(("chr1", LENGTH),),
            rg={"ID": "ont", "SM": "HG002", "PL": "ONT"},
            sorted_coord=False,
            records=[
                (
                    f"{name}{i}",
                    flag,
                    -1,
                    -1,
                    None,
                    "".join(rng.choices("ACGT", k=n)),
                    QUAL * n,
                )
                for name, flag, n, count in (
                    ("ok", 4, 4_000, 10),
                    ("qcf", 4 | 512, 1_000, 100),
                )
                for i in range(count)
            ],
        )
    else:
        records = [
            f"{name}{i}\t{flag}\t*\t0\t0\t*\t*\t0\t0\t"
            f"{''.join(rng.choices('ACGT', k=n))}\t{QUAL * n}\tRG:Z:ont"
            for name, flag, n, count in (
                ("ok", 4, 4_000, 10),
                ("qcf", 4 | 512, 1_000, 100),
            )
            for i in range(count)
        ]
        header = ["@HD\tVN:1.6", f"@SQ\tSN:chr1\tLN:{LENGTH}",
                  "@RG\tID:ont\tSM:HG002\tPL:ONT"]  # fmt: skip
        bam = sam_to_bam(header + records, tmp_path / "qcfail.bam")
    result = _info(bam, genome, tmp_path, False)
    assert result.metrics["read_n50"] == 1_000
    assert _codes(result)["short_read_n50"]["exact"] is True


@needs_htslib
def test_a_short_ont_library_still_gets_long_read_qc(genome, tmp_path):
    """Review of #461: PL:ONT reads averaging 300 bp fell under the 410 bp
    long-read cut-off, so a failed library got no N50 or warning."""
    bam = _ont_bam(tmp_path / "tiny.bam", genome, read_bp=300, aligned=False)
    result = _info(bam, genome, tmp_path, False)
    assert result.metrics["read_n50"] == 300
    assert "short_read_n50" in _codes(result)


@needs_htslib
def test_sampled_primary_share_counts_records_spanning_several_windows(tmp_path):
    """Review of #461: a primary record that starts in one window and runs
    over the next window's first base was dropped, so long primaries were
    undercounted. Here each read is a 15 kb primary record and a 1 kb
    supplementary one, and a 300 kb contig is sampled by adjacent windows."""
    from wgsextract_cli.commands.inspect.metrics import parse_idxstats
    from wgsextract_cli.commands.inspect.render import sampled_primary_share

    if _pysam is not None:
        cigar_primary = [(0, 15_000)]
        cigar_supp = [(0, 1_000), (5, 14_000)]
        bam = _write_bam_direct(
            tmp_path / "span.bam",
            contigs=(("chr1", LENGTH),),
            rg=None,
            sorted_coord=True,
            records=[
                (f"r{i}", flag, 0, 249 + i * 1_000 + offset, cigar, None, None)
                for i in range(280)
                for flag, offset, cigar in (
                    (0, 0, cigar_primary),
                    (2048, 500, cigar_supp),
                )
            ],
        )
    else:
        records = [
            f"r{i}\t{flag}\tchr1\t{250 + i * 1_000 + offset}\t60\t{cigar}\t*\t0\t0\t*\t*"
            for i in range(280)
            for flag, offset, cigar in ((0, 0, "15000M"), (2048, 500, "1000M14000H"))
        ]
        header = ["@HD\tVN:1.6\tSO:coordinate", f"@SQ\tSN:chr1\tLN:{LENGTH}"]
        bam = str(sam_to_bam(header + records, tmp_path / "span.bam"))
    sampled = sampled_primary_share(bam, None, parse_idxstats(bam)[0], str(tmp_path))
    assert sampled is not None
    assert sampled[0] == pytest.approx(0.5, abs=0.02)


@needs_htslib
def test_sampled_primary_share_does_not_overweight_chrm(tmp_path):
    """Review of #461: chrM's one window samples most of it, a chromosome's a
    few percent, yet their read starts were pooled unweighted. Here chr1's
    reads are each a primary and a supplementary record, chrM's 190 reads
    one primary each: 470 of 750 records (63%) are primary, though chrM
    holds most of the sampled starts."""
    from wgsextract_cli.commands.inspect.metrics import parse_idxstats
    from wgsextract_cli.commands.inspect.render import sampled_primary_share

    if _pysam is not None:
        cigar_primary = [(0, 15_000)]
        cigar_supp = [(0, 1_000), (5, 14_000)]
        cigar_m = [(0, 500)]
        bam = _write_bam_direct(
            tmp_path / "chrm.bam",
            contigs=(("chr1", LENGTH), ("chrM", 16569)),
            rg=None,
            sorted_coord=True,
            records=[
                *(
                    (f"r{i}", flag, 0, 249 + i * 1_000 + offset, cigar, None, None)
                    for i in range(280)
                    for flag, offset, cigar in (
                        (0, 0, cigar_primary),
                        (2048, 500, cigar_supp),
                    )
                ),
                *((f"m{i}", 0, 1, 6 + i * 80, cigar_m, None, None) for i in range(190)),
            ],
        )
    else:
        records = [
            f"r{i}\t{flag}\tchr1\t{250 + i * 1_000 + offset}\t60\t{cigar}\t*\t0\t0\t*\t*"
            for i in range(280)
            for flag, offset, cigar in ((0, 0, "15000M"), (2048, 500, "1000M14000H"))
        ] + [
            f"m{i}\t0\tchrM\t{7 + i * 80}\t60\t500M\t*\t0\t0\t*\t*" for i in range(190)
        ]
        header = ["@HD\tVN:1.6\tSO:coordinate", f"@SQ\tSN:chr1\tLN:{LENGTH}",
                  "@SQ\tSN:chrM\tLN:16569"]  # fmt: skip
        bam = str(sam_to_bam(header + records, tmp_path / "chrm.bam"))
    sampled = sampled_primary_share(bam, None, parse_idxstats(bam)[0], str(tmp_path))
    assert sampled is not None
    assert sampled[0] == pytest.approx(470 / 750, abs=0.03)


@needs_htslib
def test_a_cram_gets_the_same_exact_mapped_fraction_as_its_bam(
    genome, tmp_path, tmp_path_factory
):
    """Review of #461: flagstat rejected --reference, so a small CRAM got no
    mapped fraction and redid the detailed analysis on every run."""
    bam = _copy_default_ont_bam(tmp_path / "ont.bam", tmp_path_factory, genome)
    cram = tmp_path / "ont.cram"
    samtools = get_tool_path("samtools")
    subprocess.run(
        [
            samtools,
            "view",
            "-C",
            "--output-fmt-option",
            "level=1",
            "-T",
            genome[1],
            "-o",
            str(cram),
            bam,
        ],
        check=True,
    )
    if _pysam is not None:
        with _PYSAM_LOCK:
            _pysam.index(str(cram))
    else:
        subprocess.run([samtools, "index", str(cram)], check=True)
    expected_mapped_pct = _default_ont_expected_mapped_pct(tmp_path_factory, genome)
    for _run in ("measured", "cached"):
        result = _info(cram, genome, tmp_path / "cram")
        assert result.metrics["mapped_read_pct"] == expected_mapped_pct
        assert "mapped_read_pct" in _codes(result)["low_mapped_read_fraction"]
