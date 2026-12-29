import csv
import io
import os
import shutil
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests._vcf_cli_helpers import (
    fast_run_wgsextract as run_wgsextract,
)
from tests._vcf_cli_helpers import (
    install_cached_build_parser,
)
from tests.htslib_helpers import needs_tools
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.commands.qc.bins import count_depth_bins
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import WGSExtractError, run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")
needs_samtools = needs_tools("samtools")


@pytest.fixture(autouse=True)
def _cache_cli_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    install_cached_build_parser(monkeypatch)


def _write_fasta_and_fai(path: Path, contigs: dict[str, str]) -> Path:
    fa_chunks: list[bytes] = []
    fai_lines: list[bytes] = []
    offset = 0
    for name, seq in contigs.items():
        header = f">{name}\n".encode()
        fa_chunks.append(header)
        offset += len(header)
        seq_bytes = seq.encode("ascii")
        line_bases = len(seq_bytes)
        body = seq_bytes + b"\n"
        fa_chunks.append(body)
        fai_lines.append(
            f"{name}\t{line_bases}\t{offset}\t{line_bases}\t{line_bases + 1}\n".encode(
                "ascii"
            )
        )
        offset += len(body)
    path.write_bytes(b"".join(fa_chunks))
    Path(f"{path}.fai").write_bytes(b"".join(fai_lines))
    return path


def _write_alignment(
    lines: Sequence[str],
    path: Path,
    *,
    reference: Path | None = None,
    index: bool = False,
) -> str:
    try:
        import pysam
    except ImportError:
        sam_path = path.with_suffix(".unsorted.sam")
        sam_lines = [
            "@HD\tVN:1.6\tSO:unsorted",
            *(line for line in lines if not line.startswith("@HD\t")),
        ]
        sam_path.write_bytes(("\n".join(sam_lines) + "\n").encode())
        sort_cmd = ["samtools", "sort"]
        if reference is not None:
            sort_cmd += ["-O", "cram", "--reference", str(reference)]
        sort_cmd += ["-o", str(path), str(sam_path)]
        run_command(sort_cmd)
        if index:
            run_command(["samtools", "index", str(path)])
        return str(path)

    sq: list[dict[str, object]] = []
    records_text: list[str] = []
    for line in lines:
        if line.startswith("@SQ\t"):
            fields = dict(part.split(":", 1) for part in line.split("\t")[1:])
            sq.append({"SN": fields["SN"], "LN": int(fields["LN"])})
        elif not line.startswith("@"):
            records_text.append(line)
    header = pysam.AlignmentHeader.from_dict(
        {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": sq}
    )
    records = [pysam.AlignedSegment.fromstring(line, header) for line in records_text]
    records.sort(
        key=lambda r: (
            r.reference_id if r.reference_id >= 0 else 1_000_000,
            r.reference_start,
        )
    )
    mode = "wc" if reference is not None else "wb"
    kwargs: dict[str, object] = {"header": header}
    if reference is not None:
        kwargs["reference_filename"] = str(reference)
    with pysam.AlignmentFile(str(path), mode, **kwargs) as out:
        for rec in records:
            out.write(rec)
    if index:
        pysam.index(str(path))
    return str(path)


def _cached_indexed_bam(
    tmp_path_factory: pytest.TempPathFactory,
    key: str,
    lines: Sequence[str],
    dest: Path,
) -> str:
    """Build and index a reusable BAM once per pytest basetemp, copying BAM+BAI."""
    from tests.vep_pgs_helpers import shared_basetemp_cache

    cache_root = shared_basetemp_cache(tmp_path_factory, f"info_bins_{key}")
    cache_root.mkdir(parents=True, exist_ok=True)
    cached_bam = cache_root / dest.name
    cached_bai = Path(f"{cached_bam}.bai")
    ready = cache_root / ".ready"
    if not (ready.is_file() and cached_bam.is_file() and cached_bai.is_file()):
        with build_lock(str(cache_root / ".lock")):
            if not (ready.is_file() and cached_bam.is_file() and cached_bai.is_file()):
                _write_alignment(lines, cached_bam, index=True)
                tmp_ready = cache_root / f".ready.{os.getpid()}.tmp"
                tmp_ready.write_bytes(b"ok\n")
                tmp_ready.replace(ready)
    shutil.copy2(cached_bam, dest)
    shutil.copy2(cached_bai, Path(f"{dest}.bai"))
    return str(dest)


def _saved_bins(folder: Path) -> list[dict[str, str]]:
    """The rows of the one bins TSV report in ``folder``."""
    (report,) = folder.glob("*_coverage_bins.tsv")
    lines = [
        ln
        for ln in report.read_text(encoding="utf-8").splitlines()
        if not ln.startswith("#")
    ]
    return list(csv.DictReader(lines, delimiter="\t"))


def test_bin_boundaries_and_inferred_uncovered_contigs():
    depths = [0, 1, 3, 4, 7, 8, 11, 44, 77, 100]
    rows = [f"chrY\t{i + 1}\t{depth}\n" for i, depth in enumerate(depths)]
    assert count_depth_bins(
        io.BytesIO("".join(rows).encode()), {"chrY": 13, "chrM": 3}
    ) == {
        "chrY": [4, 2, 2, 5],
        "chrM": [3, 0, 0, 0],
    }
    with pytest.raises(WGSExtractError, match="Unexpected"):
        count_depth_bins(io.BytesIO(b"bad\n"), {"chrY": 10})


@pytest.mark.parametrize("chunk_bytes", [1, 2, 7, 19, 1000])
@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_binary_chunks_preserve_rows_and_contig_boundaries(chunk_bytes, newline):
    class ShortReads(io.BytesIO):
        def read(self, size=-1):
            return super().read(min(size, chunk_bytes))

    data = newline.join(
        [
            b"1\t101\t1",
            b"1\t102\t10",
            b"10\t1\t0",
            b"10\t2\t7",
            b"chrY\t1\t8",
            b"1\t103\t3",
        ]
    )
    assert count_depth_bins(ShortReads(data), {"1": 10, "10": 5, "chrY": 3}) == {
        "1": [7, 2, 0, 1],
        "10": [4, 0, 1, 0],
        "chrY": [2, 0, 0, 1],
    }


@pytest.mark.parametrize(
    "data",
    [
        b"chrY\t1\t-1\n",
        b"chrY\t1\tno\n",
        b"chrY\t1\tchr\n",
        b"chrY\t1\t\n",
        b"chrY\t1\t1\textra\n",
        b"chrY\t1\t\t1\nchrY\t2\n",
        b"chrY\t1\t1\nunknown\t2\t2\nchrY\t3\t3\n",
    ],
)
def test_chunked_counter_rejects_malformed_rows(data):
    with pytest.raises(WGSExtractError):
        count_depth_bins(io.BytesIO(data), {"chrY": 10})


def test_chunked_counter_rejects_sites_exceeding_length():
    with pytest.raises(WGSExtractError, match="exceed"):
        count_depth_bins(io.BytesIO(b"chrY\t1\t1\nchrY\t2\t8\n"), {"chrY": 1})


@needs_samtools
@pytest.mark.parametrize("region", [None, "Y:2-5"])
@pytest.mark.parametrize("cram", [False, True])
def test_bins_real_samtools_default_filters_and_region(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, capsys, region, cram
):
    lines = ["@SQ\tSN:chrY\tLN:10", "@SQ\tSN:chrM\tLN:3"]
    for position, depth in enumerate([0, 1, 3, 4, 7, 8, 9, 0, 0, 0], 1):
        for read in range(depth):
            lines.append(
                f"p{position}_{read}\t0\tchrY\t{position}\t0\t1M\t*\t0\t0\tA\t!"
            )
    for flag in [256, 512, 1024]:
        lines.append(f"filtered{flag}\t{flag}\tchrY\t1\t60\t1M\t*\t0\t0\tA\tI")
    # Deletions do not increase depth, and both overlapping mates do.
    lines += [
        "deletion\t0\tchrY\t9\t60\t1M1D\t*\t0\t0\tA\tI",
        "pair\t65\tchrY\t8\t60\t1M\t=\t8\t1\tA\tI",
        "pair\t129\tchrY\t8\t60\t1M\t=\t8\t-1\tA\tI",
    ]
    reference = None
    if cram:
        reference = _write_fasta_and_fai(
            tmp_path / "reference.fa", {"chrY": "A" * 10, "chrM": "AAA"}
        )
        bam = _write_alignment(
            lines, tmp_path / "tiny.cram", reference=reference, index=True
        )
    else:
        bam = _cached_indexed_bam(
            tmp_path_factory, "default_filters_v1", lines, tmp_path / "tiny.bam"
        )
    args = [
        "--bins",
        "--input",
        bam,
        "--outdir",
        str(tmp_path / "o"),
        "--threads",
        "2",
    ]
    if region:
        args += ["--region", region]
    if reference:
        args += ["--ref", str(reference)]
    run_wgsextract("qc", "coverage", *args)
    rows = _saved_bins(tmp_path / "o")
    y = rows[0]
    assert [int(y[f"Depth {b} bases"]) for b in ("0", "1-3", "4-7", "8+")] == (
        [0, 2, 2, 0] if region else [2, 4, 2, 2]
    )
    assert sum(
        float(y[f"Depth {b} fraction"]) for b in ("0", "1-3", "4-7", "8+")
    ) == pytest.approx(1)
    if not region:
        assert rows[1]["Depth 0 bases"] == "3"
    assert len(list((tmp_path / "o").glob("*_coverage_bins.tsv"))) == 1
    assert not list((tmp_path / "o").glob("*_coverage.tsv"))


@needs_samtools
@pytest.mark.parametrize("directory_ref", [False, True])
def test_cram_bins_require_a_usable_explicit_reference(
    tmp_path, monkeypatch, directory_ref
):
    from wgsextract_cli.commands.qc import bins

    reference = _write_fasta_and_fai(tmp_path / "reference.fa", {"chrY": "AAAA"})
    cram = _write_alignment(
        ["@SQ\tSN:chrY\tLN:4", "read\t0\tchrY\t1\t60\t1M\t*\t0\t0\tA\tI"],
        tmp_path / "sample.cram",
        reference=reference,
    )
    launch = Mock(
        side_effect=AssertionError("depth must not decode without a reference")
    )
    monkeypatch.setattr(bins, "popen", launch)
    args = [
        "--bins",
        "--input",
        str(cram),
        "--outdir",
        str(tmp_path / "o"),
    ]
    if directory_ref:
        empty_library = tmp_path / "empty-library"
        empty_library.mkdir()
        args += ["--ref", str(empty_library)]
    with pytest.raises(WGSExtractError, match="--ref required"):
        run_wgsextract("qc", "coverage", *args)
    launch.assert_not_called()


@needs_samtools
@pytest.mark.parametrize("region", ["MT", "MT:2-5"])
def test_bins_honor_exact_name_before_mitochondrial_aliases(
    tmp_path, tmp_path_factory: pytest.TempPathFactory, capsys, region
):
    bam = _cached_indexed_bam(
        tmp_path_factory,
        "dual_mt_v1",
        [
            "@SQ\tSN:chrM\tLN:6",
            "@SQ\tSN:MT\tLN:10",
            "prefixed\t0\tchrM\t2\t60\t1M\t*\t0\t0\tA\tI",
            "exact1\t0\tMT\t2\t60\t1M\t*\t0\t0\tA\tI",
            "exact2\t0\tMT\t4\t60\t1M\t*\t0\t0\tA\tI",
        ],
        tmp_path / "dual.bam",
    )
    run_wgsextract(
        "qc",
        "coverage",
        "--bins",
        "--input",
        bam,
        "--outdir",
        str(tmp_path / "o"),
        "--region",
        region,
    )
    rows = _saved_bins(tmp_path / "o")
    assert len(rows) == 1
    assert rows[0]["Seq Name"] == "MT"
    assert rows[0]["Model Len"] == ("10" if region == "MT" else "4")
    assert rows[0]["Depth 1-3 bases"] == "2"


@needs_samtools
def test_bins_parquet_holds_the_printed_table(tmp_path: Path, capsys):
    pq = pytest.importorskip("pyarrow.parquet")
    lines = ["@SQ\tSN:chrY\tLN:4", "@SQ\tSN:chrM\tLN:3"]
    lines += [f"r{i}\t0\tchrY\t{i}\t60\t1M\t*\t0\t0\tA\tI" for i in (1, 2, 2)]
    bam = _write_alignment(lines, tmp_path / "tiny.bam")
    out = tmp_path / "o"
    run_wgsextract(
        "qc", "coverage", "--bins", "--format", "parquet",
        "--input", bam, "--outdir", str(out),
    )  # fmt: skip
    printed = capsys.readouterr().out
    table = pq.read_table(out / "tiny.bam_coverage_bins.parquet")
    assert table.column("Seq Name").to_pylist() == ["chrY", "chrM"]
    assert table.column("Depth 1-3 bases").to_pylist() == [2, 0]
    assert table.column("Depth 0 fraction").to_pylist() == [0.5, 1.0]
    # --bins prints the rows as TSV, as before Ns were counted.
    assert printed.splitlines()[1].startswith("chrY\t4\t0\t2\t2\t0\t0\t0.5")
    assert not list(out.glob("*.tsv"))


@needs_samtools
def test_with_bins_shows_the_bins_table_and_reuses_both_reports(
    tmp_path, capsys, monkeypatch
):
    from wgsextract_cli.commands.qc import bins

    lines = ["@SQ\tSN:chrY\tLN:10", "@SQ\tSN:chrM\tLN:3"]
    for position, depth in enumerate([0, 1, 3, 4, 7, 8, 9, 0, 0, 0], 1):
        for read in range(depth):
            lines.append(
                f"p{position}_{read}\t0\tchrY\t{position}\t60\t1M\t*\t0\t0\tA\tI"
            )
    bam = _write_alignment(lines, tmp_path / "tiny.bam", index=True)
    args = ["--with-bins", "--input", bam]
    args += ["--outdir", str(tmp_path / "o")]

    run_wgsextract("qc", "coverage", *args)
    first = capsys.readouterr().out
    # The bins table is the report (the v4 Detailed Coverage window); the
    # chromosome table is cached for `inspect --detailed`.
    assert first.startswith("Bin Coverage by Sequence Name")
    assert "Map ARD" not in first
    assert any(line.startswith("chrM") for line in first.splitlines())  # as in v4
    y = _saved_bins(tmp_path / "o")[0]
    assert [int(y[f"Depth {b} bases"]) for b in ("0", "1-3", "4-7", "8+")] == [
        4,
        2,
        2,
        2,
    ]
    assert len(list((tmp_path / "o").glob("*_coverage.tsv"))) == 1
    assert len(list((tmp_path / "o").glob("*_coverage_bins.tsv"))) == 1

    # Shown again from the saved report, without another samtools depth pass.
    monkeypatch.setattr(
        bins, "popen", Mock(side_effect=AssertionError("bins must be reused"))
    )
    run_wgsextract("qc", "coverage", *args)
    assert capsys.readouterr().out == first


@needs_samtools
def test_status_says_whether_with_bins_would_show_its_reports_again(
    tmp_path, tmp_path_factory: pytest.TempPathFactory, capsys
):
    """#825: the app's Detailed Coverage button asks this instead of a script."""
    import json

    from tests.fakes.in_process_cli import run_cli_in_process

    lines = ["@SQ\tSN:chrY\tLN:4", "r1\t0\tchrY\t1\t60\t1M\t*\t0\t0\tA\tI"]
    bam = _cached_indexed_bam(
        tmp_path_factory, "tiny_single_read_v1", lines, tmp_path / "tiny.bam"
    )
    out = tmp_path / "o"

    def status(*input_args: str) -> dict:
        code, stdout, stderr = run_cli_in_process(
            ["--json", "qc", "coverage", "--status", *input_args]
        )
        assert code == 0, stderr
        return json.loads(stdout)["details"]

    assert status("--input", bam, "--outdir", str(out))["current"] is False
    assert not out.exists()  # a status run makes nothing
    run_wgsextract(
        "qc",
        "coverage",
        "--with-bins",
        "--input",
        bam,
        "--outdir",
        str(out),
    )
    capsys.readouterr()
    details = status("--input", bam, "--outdir", str(out))
    assert details["current"] is True
    assert Path(details["coverage_bins"]) == out / "tiny.bam_coverage_bins.tsv"

    later = Path(details["coverage"]).stat().st_mtime + 10
    os.utime(bam, (later, later))  # the BAM changed after its reports
    assert status("--input", bam, "--outdir", str(out))["current"] is False
    # No BAM chosen yet, or one that isn't there: nothing is current.
    assert status()["current"] is False
    assert status("--input", "")["current"] is False
    assert status("--input", str(tmp_path / "missing.bam"))["current"] is False


@needs_samtools
def test_status_uses_configured_default_outdir(tmp_path, tmp_path_factory, monkeypatch):
    import json

    from tests.fakes.in_process_cli import run_cli_in_process
    from wgsextract_cli.core import config

    lines = ["@SQ\tSN:chrY\tLN:4", "r1\t0\tchrY\t1\t60\t1M\t*\t0\t0\tA\tI"]
    bam = _cached_indexed_bam(
        tmp_path_factory, "tiny_single_read_v1", lines, tmp_path / "tiny.bam"
    )
    default_out = tmp_path / "WGSEv6"
    monkeypatch.setattr(config, "output_directory", lambda _inputs: str(default_out))

    code, stdout, stderr = run_cli_in_process(
        ["--json", "qc", "coverage", "--status", "--input", bam]
    )
    assert code == 0, stderr
    assert json.loads(stdout)["details"]["current"] is False

    run_wgsextract("qc", "coverage", "--with-bins", "--input", bam)
    code, stdout, stderr = run_cli_in_process(
        ["--json", "qc", "coverage", "--status", "--input", bam]
    )
    assert code == 0, stderr
    details = json.loads(stdout)["details"]
    assert details["current"] is True
    assert Path(details["coverage_bins"]) == default_out / "tiny.bam_coverage_bins.tsv"


@pytest.mark.parametrize("extra", [["--bins"], ["--by", "targets.bed"], ["-r", "chrY"]])
def test_status_is_refused_with_bins_by_or_region(tmp_path, extra):
    from wgsextract_cli.core.utils import UsageError

    with pytest.raises(UsageError, match="--status"):
        run_wgsextract("qc", "coverage", "--status", *extra, "--input", "x.bam")


@pytest.mark.parametrize("extra", [["--bins"], ["--by", "targets.bed"]])
def test_with_bins_is_refused_with_bins_or_by(tmp_path, extra):
    from wgsextract_cli.core.utils import UsageError

    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"")
    with pytest.raises(UsageError, match="--with-bins"):
        run_wgsextract("qc", "coverage", "--with-bins", *extra, "--input", str(bam))


def test_cat_autosomes_are_rows_of_the_bins_table():
    """Review: the human-only check pooled a cat's A1-F2 into Other."""
    from wgsextract_cli.commands.qc.bins import render_bins

    # Seq Name, Model Len, Model N Len, depth 0, 1-3, 4-7, 8+ bases
    rows = [("chrA1", 10, 0, 5, 5, 0, 0), ("chrUn1", 10, 0, 10, 0, 0, 0)]
    lines = render_bins(rows).splitlines()
    assert any(ln.startswith("chrA1") for ln in lines)
    total = next(ln for ln in lines if ln.startswith("Total"))
    assert total.split()[-2] == "50.00"


@needs_samtools
def test_with_bins_csv_prints_the_bins_rows_as_csv(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, capsys
):
    """Review: `qc coverage --csv --with-bins` printed the table."""
    lines = ["@SQ\tSN:chrY\tLN:4", "r1\t0\tchrY\t1\t60\t1M\t*\t0\t0\tA\tI"]
    bam = _cached_indexed_bam(
        tmp_path_factory, "tiny_single_read_v1", lines, tmp_path / "tiny.bam"
    )
    run_wgsextract(
        "qc", "coverage", "--csv", "--with-bins",
        "--input", bam, "--outdir", str(tmp_path / "o"),
    )  # fmt: skip
    rows = list(csv.reader(capsys.readouterr().out.splitlines()))
    assert rows[-2][:4] == ["Seq Name", "Model Len", "Model N Len", "Depth 0 bases"]
    assert rows[-1][:5] == ["chrY", "4", "0", "3", "1"]


def test_reads_over_an_n_base_keep_shares_within_100_percent():
    """HG01356: reads spanning chrM's one N read as 100.01 % at 8 or more."""
    from wgsextract_cli.commands.qc.bins import render_bins

    # Seq Name, Model Len, Model N Len, depth 0, 1-3, 4-7, 8+ bases
    lines = render_bins([("chrM", 16569, 1, 0, 0, 0, 16569)]).splitlines()
    assert next(ln for ln in lines if ln.startswith("chrM")).split()[-2] == "100.00"


def test_reused_bins_survives_report_removed_after_parse(tmp_path, monkeypatch):
    from wgsextract_cli.commands.qc import bins

    alignment = tmp_path / "sample.bam"
    alignment.touch()
    report = tmp_path / "sample.bam_coverage_bins.tsv"
    report.write_text(
        "chrom\tlength\tzero\tlow\tmedium\thigh\ta\tb\tc\td\nchr1\t100\t0\t0\t0\t100\t0\t0\t0\t0\n"
    )
    original = Path.read_text
    reads = []

    def read_once(path, *args, **kwargs):
        text = original(path, *args, **kwargs)
        if path == report:
            reads.append(path)
            path.unlink()
        return text

    monkeypatch.setattr(Path, "read_text", read_once)
    assert (
        bins.run_depth_bins(
            str(alignment), None, {"chr1": 100}, str(tmp_path), reuse=True
        )
        == report
    )
    assert reads == [report]
