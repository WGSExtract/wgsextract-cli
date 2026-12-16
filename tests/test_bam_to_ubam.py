"""reads convert --to ubam: unaligned BAMs from BAM/CRAM/FASTQ read back with samtools."""

import gzip
import logging
import subprocess
from pathlib import Path

import pytest

from tests._vcf_cli_helpers import (
    fast_run_wgsextract as run_wgsextract,
)
from tests._vcf_cli_helpers import (
    install_cached_build_parser,
)
from tests.htslib_helpers import needs_tools
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.commands import _bam_ubam
from wgsextract_cli.commands._bam_ubam import read_group_from_name
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import WGSExtractError

pytestmark = [
    needs_tools("samtools"),
    pytest.mark.usefixtures("reuse_tool_versions"),
]

_GENOME = "ACGTTGCAACGGATCCTTAG" * 10  # 200 bp
_COMP = str.maketrans("ACGT", "TGCA")
_NAME = "A00123:8:HABCDEFXX:2:1101:{}:2000"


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


def _samtools(*args: str) -> str:
    return subprocess.run(
        [get_tool_path("samtools"), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout


def _header(bam: Path) -> str:
    try:
        import pysam
    except ImportError:
        return _samtools("view", "-H", str(bam))

    with pysam.AlignmentFile(str(bam), "rb", check_sq=False) as af:
        return str(af.header)


def _aligned(path: Path, rg: bool = False, ref: Path | None = None) -> str:
    """Two aligned pairs and an unmapped read, with alignment-only tags, a soft
    clip and an original-quality (OQ) tag to keep."""
    q1, q2 = "ABCDEFGHIJ", "abcdefghij"
    tag = "\tRG:Z:lane1" if rg else ""
    records_text = [
        f"{_NAME.format(2)}\t99\tchr1\t11\t60\t2S8M\t=\t51\t50\t{_GENOME[8:18]}\t{q1}"
        f"\tNM:i:0\tMD:Z:8\tAS:i:8\tOQ:Z:{q2}{tag}",
        f"{_NAME.format(2)}\t147\tchr1\t51\t60\t10M\t=\t11\t-50\t{_GENOME[50:60]}\t{q2}"
        f"\tNM:i:0\tXS:i:3{tag}",
        f"{_NAME.format(1)}\t83\tchr1\t101\t60\t10M\t=\t61\t-50\t{_GENOME[100:110]}"
        f"\t{q1}\tSA:Z:chr1,5,+,10M,60,0;{tag}",
        f"{_NAME.format(1)}\t163\tchr1\t61\t60\t10M\t=\t101\t50\t{_GENOME[60:70]}"
        f"\t{q2}{tag}",
        f"{_NAME.format(1)}\t2115\tchr1\t5\t60\t10M\t=\t61\t0\t{_GENOME[4:14]}"
        f"\t{q1}{tag}",  # supplementary: must not become a second read
        f"{_NAME.format(3)}\t4\t*\t0\t0\t*\t*\t0\t0\tGGGGCCCCAA\t{q1}{tag}",
    ]
    try:
        import pysam
    except ImportError:
        header_text = (
            "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:200\n"
            + ("@RG\tID:lane1\tSM:NA1\tPL:ILLUMINA\n" if rg else "")
            + "@PG\tID:bwa\tPN:bwa\tCL:bwa mem\n@PG\tID:samtools\tPP:bwa\tPN:samtools\n"
        )
        sam = header_text + "".join(r + "\n" for r in records_text)
        unsorted = path.with_suffix(".unsorted.sam")
        unsorted.write_bytes(sam.encode())
        ref_opt = ["--reference", str(ref)] if ref else []
        out_fmt = path.suffix[1:]
        _samtools("sort", "-O", out_fmt, *ref_opt, "-o", str(path), str(unsorted))
        return str(path)

    header_dict: dict[str, object] = {
        "HD": {"VN": "1.6", "SO": "coordinate"},
        "SQ": [{"SN": "chr1", "LN": 200}],
        "PG": [
            {"ID": "bwa", "PN": "bwa", "CL": "bwa mem"},
            {"ID": "samtools", "PP": "bwa", "PN": "samtools"},
        ],
    }
    if rg:
        header_dict["RG"] = [{"ID": "lane1", "SM": "NA1", "PL": "ILLUMINA"}]
    header = pysam.AlignmentHeader.from_dict(header_dict)
    records = [pysam.AlignedSegment.fromstring(line, header) for line in records_text]
    records.sort(
        key=lambda r: (
            r.reference_id if r.reference_id >= 0 else 1_000_000,
            r.reference_start,
        )
    )
    mode = "wc" if path.suffix == ".cram" else "wb"
    kwargs: dict[str, object] = {"header": header}
    if ref is not None:
        kwargs["reference_filename"] = str(ref)
    with pysam.AlignmentFile(str(path), mode, **kwargs) as out:
        for rec in records:
            out.write(rec)
    return str(path)


def _reads(bam: Path) -> list[list[str]]:
    try:
        import pysam
    except ImportError:
        return [line.split("\t") for line in _samtools("view", str(bam)).splitlines()]

    with pysam.AlignmentFile(str(bam), "rb", check_sq=False) as af:
        return [rec.to_string().split("\t") for rec in af.fetch(until_eof=True)]


def _expected_reads(rg: str) -> list[list[str]]:
    """The reads as sequenced: name order, reverse strands restored, OQ/RG kept."""
    rev = _GENOME[100:110].translate(_COMP)[::-1]
    rev2 = _GENOME[50:60].translate(_COMP)[::-1]
    unmapped = ["*", "0", "0", "*", "*", "0", "0"]
    return [
        [_NAME.format(1), "77", *unmapped, rev, "JIHGFEDCBA", f"RG:Z:{rg}"],
        [_NAME.format(1), "141", *unmapped, _GENOME[60:70], "abcdefghij", f"RG:Z:{rg}"],
        [_NAME.format(2), "77", *unmapped, _GENOME[8:18], "ABCDEFGHIJ",
         "OQ:Z:abcdefghij", f"RG:Z:{rg}"],
        [_NAME.format(2), "141", *unmapped, rev2, "jihgfedcba", f"RG:Z:{rg}"],
        [_NAME.format(3), "4", *unmapped, "GGGGCCCCAA", "ABCDEFGHIJ", f"RG:Z:{rg}"],
    ]  # fmt: skip


def _sorted_tags(reads):
    return [r[:11] + sorted(r[11:]) for r in reads]


def test_bam_without_read_group_gets_one_from_read_names(tmp_path):
    bam = _aligned(tmp_path / "NA1.bam")
    run_wgsextract(
        "reads",
        "convert",
        "--to",
        "ubam",
        "--input",
        bam,
        "--outdir",
        str(tmp_path / "o"),
    )
    out = tmp_path / "o" / "NA1_unaligned.bam"
    header = _header(out)
    assert "@RG\tID:HABCDEFXX.2\tSM:NA1\tLB:lib1\tPU:HABCDEFXX.2\tPL:ILLUMINA" in header
    assert "@SQ" not in header and "ID:bwa" not in header and "SO:queryname" in header
    expected = _expected_reads("HABCDEFXX.2")
    assert _sorted_tags(_reads(out)) == _sorted_tags(expected)


def test_existing_read_groups_win_over_sample_and_platform(tmp_path, caplog):
    bam = _aligned(tmp_path / "NA1.bam", rg=True)
    with caplog.at_level(logging.WARNING):
        run_wgsextract(
            "reads",
            "convert",
            "--to",
            "ubam",
            "--input",
            bam,
            "--sample",
            "other",
            "--platform",
            "ONT",
        )
    out = tmp_path / "WGSEv6" / "NA1_unaligned.bam"
    assert "@RG\tID:lane1\tSM:NA1\tPL:ILLUMINA" in _header(out)
    assert _sorted_tags(_reads(out)) == _sorted_tags(_expected_reads("lane1"))
    assert "--sample/--platform are ignored" in caplog.text


def test_cram_input_needs_and_uses_its_reference(tmp_path):
    ref = _write_fasta_and_fai(tmp_path / "ref.fa", {"chr1": _GENOME})
    (tmp_path / "kit").mkdir()
    cram = _aligned(tmp_path / "kit" / "s.cram", ref=ref)
    run_wgsextract(
        "reads", "convert", "--to", "ubam", "--input", cram, "--ref", str(ref),
        "--sample", "S9", "--library", "L7",
    )  # fmt: skip
    out = tmp_path / "kit" / "WGSEv6" / "s_unaligned.bam"
    header = _header(out)
    assert "@RG\tID:HABCDEFXX.2\tSM:S9\tLB:L7\tPU:HABCDEFXX.2\tPL:ILLUMINA" in header
    assert _sorted_tags(_reads(out)) == _sorted_tags(_expected_reads("HABCDEFXX.2"))
    with pytest.raises(WGSExtractError, match="--ref is required"):
        run_wgsextract(
            "reads", "convert", "--to", "ubam", "--input", cram,
            "--ref", str(tmp_path / "none.fa"), "--outdir", str(tmp_path / "o2"),
        )  # fmt: skip


def test_single_end_gzipped_fastq_with_platform_override(tmp_path):
    fq = tmp_path / "HG002.read1.fastq.gz"
    with gzip.open(fq, "wt", encoding="utf-8") as f:
        f.write("@m1\nACGTA\n+\nIIIII\n@m0\nTTGCA\n+\n!!!!!\n")
    run_wgsextract(
        "reads", "convert", "--to", "ubam", "--r1", str(fq), "--platform", "PACBIO"
    )
    out = tmp_path / "WGSEv6" / "HG002_unaligned.bam"
    assert "@RG\tID:HG002\tSM:HG002\tLB:lib1\tPL:PACBIO" in _header(out)
    assert [r[:2] + r[9:] for r in _reads(out)] == [
        ["m0", "4", "TTGCA", "!!!!!", "RG:Z:HG002"],
        ["m1", "4", "ACGTA", "IIIII", "RG:Z:HG002"],
    ]


def test_undetectable_platform_warns(tmp_path, caplog):
    fq = tmp_path / "x.fq"
    fq.write_text("@read7\nACGT\n+\nIIII\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        run_wgsextract("reads", "convert", "--to", "ubam", "--r1", str(fq))
    assert "pass --platform" in caplog.text
    assert "@RG\tID:x\tSM:x\tLB:lib1\n" in _header(
        tmp_path / "WGSEv6" / "x_unaligned.bam"
    )


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--input", "{bam}", "--r1", "{fq}"], "either --input"),
        ([], "either --input"),
        (["--input", "{bam}", "--r2", "{fq}"], "--r2 needs --r1"),
        (["--input", "{fq}"], "must be a BAM or CRAM"),
        (["--r1", "{bam}"], "Could not read FASTQ"),
        (["--r1", "{sam}"], "does not look like a FASTQ"),
        (["--r1", "{fq}", "--r2", "{missing}"], "--r2"),
    ],
)
def test_bad_inputs_are_rejected(tmp_path, argv, message):
    paths = {
        "bam": tmp_path / "a.bam",
        "fq": tmp_path / "a.fq",
        "missing": tmp_path / "m.fq",
    }
    paths["sam"] = tmp_path / "a.sam"
    paths["sam"].write_text("r\t4\t*\t0\t0\t*\t*\t0\t0\tA\tI\n", encoding="utf-8")
    paths["bam"].write_bytes(gzip.compress(b"BAM\1"))
    paths["fq"].write_text("@r\nA\n+\nI\n", encoding="utf-8")
    argv = [a.format(**paths) for a in argv]
    with pytest.raises(WGSExtractError, match=message):
        run_wgsextract("reads", "convert", "--to", "ubam", *argv)


def test_insufficient_space_and_failed_pipeline_leave_no_output(tmp_path, monkeypatch):
    fq = tmp_path / "x.fq"
    fq.write_text("@read7\nACGT\n+\nIIII\n", encoding="utf-8")
    monkeypatch.setattr(_bam_ubam, "check_free_space", lambda *_: False)
    with pytest.raises(WGSExtractError, match="Insufficient free disk space"):
        run_wgsextract("reads", "convert", "--to", "ubam", "--r1", str(fq))
    monkeypatch.setattr(_bam_ubam, "check_free_space", lambda *_: True)

    def broken(stages, description=""):
        Path(stages[-1][stages[-1].index("-o") + 1]).write_text(
            "partial", encoding="utf-8"
        )
        raise subprocess.CalledProcessError(1, stages[0])

    monkeypatch.setattr(_bam_ubam, "run_pipeline", broken)
    with pytest.raises(WGSExtractError, match="Unaligned BAM creation failed"):
        run_wgsextract("reads", "convert", "--to", "ubam", "--r1", str(fq))
    # The run may leave its (empty) wgse/ output folder, but no file.
    assert [p.name for p in tmp_path.rglob("*") if p.is_file()] == ["x.fq"]


def test_pre_casava_illumina_name_gets_no_bogus_platform_unit():
    assert read_group_from_name("HWI-ST1234:8:1101:1000:2000#0/1")[0] == "HWI-ST1234.8"
    assert read_group_from_name("A00123:8:HABCDEFXX:2:1101")[0] is None


def test_uppercase_fastq_extension_is_stripped(tmp_path):
    fq = tmp_path / "NA1_R1.FASTQ.GZ"
    fq.write_bytes(gzip.compress(b"@read7\nACGT\n+\nIIII\n"))
    run_wgsextract("reads", "convert", "--to", "ubam", "--r1", str(fq))
    assert (tmp_path / "WGSEv6" / "NA1_unaligned.bam").exists()


def test_bcl2fastq_read_one_suffix_is_not_the_sample_name(tmp_path):
    r1 = tmp_path / "Sample_S1_L001_R1_001.fastq"
    r2 = tmp_path / "Sample_S1_L001_R2_001.fastq"
    r1.write_text(f"@{_NAME.format(1)} 1:N:0:1\nACGT\n+\nIIII\n", encoding="utf-8")
    r2.write_text(f"@{_NAME.format(1)} 2:N:0:1\nACGT\n+\nIIII\n", encoding="utf-8")
    run_wgsextract("reads", "convert", "--to", "ubam", "--r1", str(r1), "--r2", str(r2))
    (out,) = (tmp_path / "WGSEv6").glob("*_unaligned.bam")
    assert "R1" not in out.name
    (rg,) = [h for h in _header(out).splitlines() if h[:3] == "@RG"]
    assert "SM:Sample_S1_L001\t" in rg


def test_single_end_fastq_with_slash_one_names_stays_unpaired(tmp_path):
    fq = tmp_path / "se.fq"
    fq.write_text("@HWI-ST1234:8:1101:1000:2000#0/1\nACGT\n+\nIIII\n", encoding="utf-8")
    run_wgsextract(
        "reads", "convert", "--to", "ubam", "--r1", str(fq), "--platform", "ILLUMINA"
    )
    assert [r[1] for r in _reads(tmp_path / "WGSEv6" / "se_unaligned.bam")] == ["4"]


def test_fastq_to_ubam_ignores_configured_input_and_ref_but_rejects_explicit(
    tmp_path, monkeypatch
):
    from wgsextract_cli.core.config import settings

    fq = tmp_path / "NA1_R1.fastq.gz"
    fq.write_bytes(gzip.compress(b"@read7\nACGT\n+\nIIII\n"))
    configured_bam = tmp_path / "configured.bam"
    configured_bam.write_bytes(gzip.compress(b"BAM\1"))
    configured_ref = tmp_path / "configured.fa"
    configured_ref.write_text(">chr1\nACGT\n", encoding="utf-8")

    monkeypatch.setitem(settings, "input_path", str(configured_bam))
    monkeypatch.setitem(settings, "reference_fasta", str(configured_ref))
    monkeypatch.setitem(settings, "mimalloc", "off")

    run_wgsextract(
        "reads",
        "convert",
        "--to",
        "ubam",
        "--r1",
        str(fq),
        "--platform",
        "ILLUMINA",
    )
    assert (tmp_path / "WGSEv6" / "NA1_unaligned.bam").exists()

    with pytest.raises(WGSExtractError, match="either --input"):
        run_wgsextract(
            "reads",
            "convert",
            "--to",
            "ubam",
            "--input",
            str(configured_bam),
            "--r1",
            str(fq),
        )
    with pytest.raises(WGSExtractError, match="--ref does not apply"):
        run_wgsextract(
            "reads",
            "convert",
            "--to",
            "ubam",
            "--r1",
            str(fq),
            "--ref",
            str(configured_ref),
        )


def test_reads_convert_rejects_format_incompatible_options_and_ignores_inapplicable_config(
    tmp_path, monkeypatch
):
    from wgsextract_cli import api
    from wgsextract_cli.api._params import with_config_defaults
    from wgsextract_cli.core.config import settings

    bam = tmp_path / "a.bam"
    fq = tmp_path / "r1.fq"
    ref = tmp_path / "ref.fa"
    for kwargs, pattern in (
        ({"to": "bam", "input": bam, "cram_version": "3.1"}, "--cram-version"),
        ({"to": "bam", "input": bam, "mimalloc": "off"}, "--mimalloc"),
        ({"to": "cram", "input": bam, "memory": "2G"}, "--memory"),
        ({"to": "bam", "input": bam, "memory": "2G"}, "--memory"),
        ({"to": "cram", "input": bam, "r1": "r1.fq"}, "--r1"),
        ({"to": "bam", "input": bam, "r2": "r2.fq"}, "--r2"),
        ({"to": "cram", "input": bam, "se": "se.fq"}, "--se"),
        ({"to": "ubam", "input": bam, "se": "se.fq"}, "--se"),
        ({"to": "ubam", "input": bam, "region": "chr1"}, "--region"),
        ({"to": "ubam", "input": bam, "gene": "BRCA1"}, "--gene"),
        ({"to": "fastq", "input": bam, "sample": "S1"}, "--sample"),
        ({"to": "cram", "input": bam, "library": "L1"}, "--library"),
        ({"to": "bam", "input": bam, "platform": "ILLUMINA"}, "--platform"),
        ({"to": "ubam", "r1": fq, "ref": ref}, "--ref does not apply"),
    ):
        with pytest.raises(api.UsageError, match=pattern):
            api.ReadsConvertParams(**kwargs)

    monkeypatch.setitem(settings, "reference_fasta", str(ref))
    monkeypatch.setitem(settings, "memory_limit", "4G")
    monkeypatch.setitem(settings, "mimalloc", "off")

    ubam = with_config_defaults(api.ReadsConvertParams(to="ubam", r1=fq))
    assert ubam.ref is None
    assert ubam.mimalloc is None
    assert ubam.memory == "4G"

    to_bam = with_config_defaults(api.ReadsConvertParams(to="bam", input=bam))
    assert to_bam.memory is None
    assert to_bam.mimalloc is None
    assert to_bam.ref == ref

    to_cram = with_config_defaults(api.ReadsConvertParams(to="cram", input=bam))
    assert to_cram.memory is None
    assert to_cram.mimalloc == "off"
    assert to_cram.ref == ref
