"""Quality-only rewrite regressions for reads bin-quality (#2904)."""

import errno
import gzip
import hashlib
import io
import json
import os
import socket
import struct
import subprocess
import sys
from array import array
from pathlib import Path

import pytest

from wgsextract_cli import api
from wgsextract_cli.core.quality_binning import bin_qualities, quality_table
from wgsextract_cli.main import main


@pytest.mark.parametrize(
    "scheme,bins",
    [
        (
            "illumina8",
            [
                (0, 0, 0),
                (1, 1, 1),
                (2, 9, 6),
                (10, 19, 15),
                (20, 24, 22),
                (25, 29, 27),
                (30, 34, 33),
                (35, 39, 37),
                (40, 93, 40),
            ],
        ),
        ("rta3", [(0, 2, 2), (3, 14, 11), (15, 29, 25), (30, 93, 37)]),
    ],
)
def test_quality_table_every_score_and_edges(scheme, bins):
    table = quality_table(scheme)
    assert len(table) == 256
    for low, high, output in bins:
        for score in range(low, high + 1):
            assert table[score + 33] == output + 33
    assert table[:33] == bytes(range(33))
    assert table[127:] == bytes(range(127, 256))


def test_rta3_preserves_q30_and_q15_counts():
    quality = bytes(range(33, 127)) * 3
    binned = bin_qualities(b"A" * len(quality), quality, quality_table("rta3"))
    for threshold in (15, 30):
        assert sum(q >= threshold + 33 for q in quality) == sum(
            q >= threshold + 33 for q in binned
        )


def test_n_and_lowercase_n_keep_quality():
    assert bin_qualities(b"NnA", b"~!~", quality_table("illumina8")) == b"~!I"
    # A single '*' in FASTQ is a called-base Q9, not SAM's missing QUAL.
    assert bin_qualities(b"A", b"*", quality_table("illumina8")) == b"'"


def _fastq(mate=1):
    sequence = b"ACGT" * 10 + b"Nn"
    quality = bytes(range(33, 73)) + b"~!"
    return (
        b"@same/"
        + str(mate).encode()
        + b" comment\r\n"
        + sequence
        + b"\r\n+same\r\n"
        + quality
        + b"\r\n"
    )


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("paired", [False, True])
def test_fastq_quality_only_and_manifest(tmp_path, compressed, paired):
    source = tmp_path / ("r1.fastq.gz" if compressed else "r1.fastq")
    raw = _fastq()
    source.write_bytes(gzip.compress(raw, mtime=0) if compressed else raw)
    mate = tmp_path / "r2.fastq"
    if paired:
        mate.write_bytes(_fastq(2))
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=source, input_r2=mate if paired else None)
    )
    assert result.status == "ok"
    assert len(result.outputs) == (2 if paired else 1)
    for index, output in enumerate(result.outputs, 1):
        path = Path(output.path)
        assert path.parent == tmp_path / "WGSEv6"
        assert path.name == "r" + str(index) + "_illumina8.fastq.gz"
        original = _fastq(index).splitlines(keepends=True)
        rewritten = gzip.decompress(path.read_bytes()).splitlines(keepends=True)
        assert rewritten[:3] == original[:3]
        assert (
            rewritten[3]
            == b'!"'
            + b"'" * 8
            + b"0" * 10
            + b"7" * 5
            + b"<" * 5
            + b"B" * 5
            + b"F" * 5
            + b"~!"
            + b"\r\n"
        )
        assert path.read_bytes()[12:14] == b"BC"  # BGZF extra field
    assert source.read_bytes() == (gzip.compress(raw, mtime=0) if compressed else raw)
    manifest = json.loads(Path(result.manifest).read_text(encoding="utf-8"))
    assert manifest["metrics"]["scheme"] == "illumina8"
    assert (
        manifest["details"]["inputs"][0]["sha256"]
        == hashlib.sha256(source.read_bytes()).hexdigest()
    )
    assert manifest["metrics"]["size_before_bytes"] == source.stat().st_size + (
        mate.stat().st_size if paired else 0
    )
    assert manifest["metrics"]["size_after_bytes"] == sum(
        Path(output.path).stat().st_size for output in result.outputs
    )


_HEADER = (
    b"@HD\tVN:1.6\tSO:unsorted\n@SQ\tSN:chr1\tLN:1000\n@RG\tID:rg\tSM:sample\n"
    b"@PG\tID:original\tPN:original\n@CO\tKeep this comment\n"
)
_BASES = b"A" * 40 + b"NN"
_QUALITY = bytes(range(33, 73)) + b'!"'
_TAGS = b"\tRG:Z:rg\tNM:i:2\tMD:Z:40A0A0\tXX:Z:unchanged"


def _sam_line(
    name=b"duplicate",
    *,
    flag=0,
    position=1,
    cigar=b"42M",
    bases=_BASES,
    quality=_QUALITY,
    tags=_TAGS,
):
    return b"%s\t%d\tchr1\t%d\t60\t%s\t*\t0\t0\t%s\t%s%s\n" % (
        name,
        flag,
        position,
        cigar,
        bases,
        quality,
        tags,
    )


def _write_alignment(path, sam, ref=None, version=None):
    """Encode with samtools, not pysam, so Windows runs the same cases."""
    options = ["-b"]
    if path.suffix == ".cram":
        options = ["-C", "-T", str(ref)]
        for option in (f"version={version or '3.0'}", "store_md=1", "store_nm=1"):
            options += ["--output-fmt-option", option]
    subprocess.run(
        ["samtools", "view", "--no-PG", *options, "-o", str(path), "-"],
        input=sam,
        check=True,
    )
    return path


def _read_alignment(path, ref=None):
    """Header lines and split records as samtools prints them."""
    options = (
        ["-T", str(ref), "--input-fmt-option", "decode_md=0"]
        if path.suffix == ".cram"
        else []
    )
    lines = subprocess.check_output(
        ["samtools", "view", "--no-PG", "-h", *options, str(path)]
    ).splitlines()
    return (
        [line for line in lines if line.startswith(b"@")],
        [line.split(b"\t") for line in lines if not line.startswith(b"@")],
    )


def _reference(tmp_path):
    ref = tmp_path / "ref.fa"
    ref.write_bytes(b">chr1\n" + b"A" * 1000 + b"\n")
    subprocess.run(["samtools", "faidx", str(ref)], check=True)
    return ref


def _alignment(tmp_path, fmt, version):
    ref = _reference(tmp_path)
    sam = _HEADER + b"".join(
        _sam_line(flag=flag, position=1 + ordinal * 42)
        for ordinal, flag in enumerate((0, 0x100, 0x800, 4))
    )
    sam += _sam_line(b"missing-qualities", flag=4, position=127, quality=b"*")
    sam += _sam_line(
        b"missing-sequence", flag=4, position=127, cigar=b"*", bases=b"*", quality=b"*"
    )
    source = _write_alignment(tmp_path / f"input.{fmt}", sam, ref, version)
    return source, ref


def _run_python_tool(monkeypatch, bindir, name, source):
    """Put a Python stand-in first on PATH, including for Windows bare names."""
    from tests.fake_tool_launchers import python_tool
    from wgsextract_cli.commands.reads import bin_quality

    launcher = python_tool(bindir, name, source)
    monkeypatch.setenv("PATH", str(bindir), prepend=os.pathsep)
    if launcher.suffix != ".cmd":
        return
    # Windows starts only .exe files by bare name, and killing a .cmd leaves
    # its Python running: start the same stand-in directly.
    real_popen = bin_quality.popen
    script = str(launcher.with_suffix(".py"))

    def popen(command, **kwargs):
        if Path(command[0]).stem.lower() == name:
            command = [sys.executable, script, *command[1:]]
        return real_popen(command, **kwargs)

    monkeypatch.setattr(bin_quality, "popen", popen)


@pytest.mark.parametrize(
    "fmt,version", [("bam", None), ("cram", "2.1"), ("cram", "3.0"), ("cram", "3.1")]
)
@pytest.mark.parametrize("scheme", ["illumina8", "rta3"])
def test_alignment_only_qual_changes(tmp_path, fmt, version, scheme):
    source, ref = _alignment(tmp_path, fmt, version)
    original_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=source, ref=ref, scheme=scheme)
    )
    output = Path(result.outputs[0].path)

    headers_before, records_before = _read_alignment(source, ref)
    headers_after, records_after = _read_alignment(output, ref)
    assert headers_after[:-1] == headers_before
    assert b"ID:wgsextract-bin-quality\t" in headers_after[-1]
    assert scheme.encode() in headers_after[-1]
    assert len(records_before) == len(records_after) == 6
    for old, new in zip(records_before, records_after, strict=True):
        assert new[:10] == old[:10]
        assert sorted(new[11:]) == sorted(old[11:])
        assert new[10] == (
            (
                b'!"'
                + b"'" * 8
                + b"0" * 10
                + b"7" * 5
                + b"<" * 5
                + b"B" * 5
                + b"F" * 5
                + b'!"'
                if scheme == "illumina8"
                else b"#" * 3 + b"," * 12 + b":" * 15 + b"F" * 10 + b'!"'
            )
            if old[10] != b"*"
            else b"*"
        )
    assert hashlib.sha256(source.read_bytes()).hexdigest() == original_digest
    if fmt == "cram":
        assert output.read_bytes()[:6] == source.read_bytes()[:6]


def test_refuses_already_binned_input(tmp_path):
    source = tmp_path / "binned.fastq"
    source.write_bytes(b"@read\n" + b"A" * 10_000 + b"\n+\n" + b"5" * 10_000 + b"\n")
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source), check=False)
    assert result.status == "failed"
    assert "already binned" in result.error.message
    assert not result.outputs


@pytest.mark.parametrize("destination", ["input", "existing", "symlink"])
def test_refuses_overwrite(tmp_path, destination):
    source = tmp_path / "input.fastq"
    source.write_bytes(_fastq())
    output = source if destination == "input" else tmp_path / "output.fastq.gz"
    if destination == "existing":
        output.write_bytes(b"do not replace")
    elif destination == "symlink":
        output.symlink_to(source)
    before = source.read_bytes()
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=source, output=output), check=False
    )
    assert result.status == "failed"
    assert not result.outputs
    assert source.read_bytes() == before
    if destination == "existing":
        assert output.read_bytes() == b"do not replace"


def test_refuses_mismatched_pairs_without_publishing(tmp_path):
    source, mate = tmp_path / "r1.fastq", tmp_path / "r2.fastq"
    source.write_bytes(_fastq())
    mate.write_bytes(_fastq(2).replace(b"same", b"different"))
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=source, input_r2=mate), check=False
    )
    assert result.status == "failed"
    assert "Quality binning failed:" in result.error.message
    assert "do not match" in result.error.message
    assert "unexpected error" not in result.error.message
    assert not result.outputs
    assert not list(tmp_path.rglob("*illumina8*"))


def test_bin_quality_help(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["reads", "bin-quality", "--help"])
    assert exit_info.value.code == 0
    text = capsys.readouterr().out
    assert "illumina8" in text and "rta3" in text
    assert "lossy" in text and "WGSEv6" in text


@pytest.mark.parametrize(
    "spec",
    [
        "",
        "0-93",
        "0-93=94",
        "0-94=37",
        "-1-93=37",
        "3-2=2",
        "0-93=-1",
        "0-2=3,3-93=37",
        "0-2=2,4-93=37",
        "0-2=2,2-93=37",
        "1-93=37",
        "0-92=37",
        "0-93=37,0-93=37",
        "0-93=37,",
        "0-93=37junk",
        "0-=94",
    ],
)
def test_custom_bins_invalid_specs_are_usage_errors(spec):
    from wgsextract_cli.core.quality_binning import parse_bins
    from wgsextract_cli.core.utils import UsageError

    with pytest.raises(UsageError, match="--bins"):
        parse_bins(spec)


def test_custom_bins_open_top_and_unsorted_ranges():
    from wgsextract_cli.core.quality_binning import bins_spec, parse_bins

    ranges = parse_bins("30-=37,0-2=2,3-14=12,15-29=23")
    assert ranges == ((0, 2, 2), (3, 14, 12), (15, 29, 23), (30, 93, 37))
    assert bins_spec(ranges) == "0-2=2,3-14=12,15-29=23,30-93=37"


@pytest.mark.parametrize("scheme", ["illumina8", "rta3"])
def test_preset_spec_produces_identical_fastq_bytes(tmp_path, scheme):
    from wgsextract_cli.core.quality_binning import (
        PRESET_SPECS,
        parse_bins,
        translate_table,
    )

    spec = PRESET_SPECS[scheme]
    assert translate_table(parse_bins(spec)) == quality_table(scheme)
    source = tmp_path / "input.fastq"
    source.write_bytes(_fastq())
    preset = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=source, scheme=scheme)
    )
    custom = api.reads.bin_quality(api.ReadsBinQualityParams(input=source, bins=spec))
    assert (
        Path(preset.outputs[0].path).read_bytes()
        == Path(custom.outputs[0].path).read_bytes()
    )
    manifest = json.loads(Path(custom.manifest).read_text(encoding="utf-8"))
    assert manifest["details"]["scheme"] == "custom"
    assert manifest["details"]["bins"] == spec


def test_custom_bins_bam_round_trip_and_program_record(tmp_path):
    spec = "0-19=10,20-39=30,40-=40"
    source, _ = _alignment(tmp_path, "bam", None)
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source, bins=spec))
    _, before = _read_alignment(source)
    header, after = _read_alignment(Path(result.outputs[0].path))
    program = header[-1].split(b"\t")
    assert program[0] == b"@PG"
    assert b"CL:reads bin-quality --bins 0-19=10,20-39=30,40-93=40" in program
    assert b"DS:quality-bins=0-19=10,20-39=30,40-93=40" in program
    for old, new in zip(before, after, strict=True):
        assert new[:10] == old[:10]
        assert new[11:] == old[11:]
        assert new[10] == (b"*" if old[10] == b"*" else b"+" * 20 + b"?" * 20 + b'!"')


def test_custom_bins_conflict_is_usage_error(tmp_path):
    from wgsextract_cli.core.utils import UsageError

    with pytest.raises(UsageError, match="mutually exclusive"):
        api.ReadsBinQualityParams(
            input=tmp_path / "input.bam", scheme="rta3", bins="0-93=37"
        )


@pytest.mark.parametrize(
    "arguments", [["--bins", "0-92=37"], ["--bins", "0-93=37", "--scheme", "rta3"]]
)
def test_invalid_bins_cli_exit_two(tmp_path, arguments, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(
            [
                "reads",
                "bin-quality",
                "--input",
                str(tmp_path / "missing.bam"),
                *arguments,
            ]
        )
    assert exit_info.value.code == 2
    assert "--bins" in capsys.readouterr().err


def test_cram_alternate_reference_changes_only_header_uri(tmp_path):
    source, ref = _alignment(tmp_path, "cram", "3.0")
    copy = tmp_path / "reference-copy.fa"
    copy.write_bytes(ref.read_bytes())
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source, ref=copy))
    before, _ = _read_alignment(source, ref)
    after, _ = _read_alignment(Path(result.outputs[0].path), copy)

    def split_uri(header):
        fields = [line.split(b"\t") for line in header]
        sequence = next(line for line in fields if line[0] == b"@SQ")
        assert any(field.startswith(b"M5:") for field in sequence)
        uri = next(field for field in sequence if field.startswith(b"UR:"))
        sequence.remove(uri)
        return fields, uri[3:].decode()

    old_header, _ = split_uri(before)
    new_header, uri = split_uri(after)
    assert uri == str(copy)
    assert new_header[:-1] == old_header


@pytest.mark.parametrize("paired", [False, True])
def test_bgzf_input(tmp_path, paired):
    source = tmp_path / "input.fastq.bgzf"
    source.write_bytes(subprocess.check_output(["bgzip", "-c"], input=_fastq()))
    mate = tmp_path / "mate.fastq.bgzf"
    if paired:
        mate.write_bytes(subprocess.check_output(["bgzip", "-c"], input=_fastq(2)))
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=source, input_r2=mate if paired else None)
    )
    assert result.status == "ok"
    assert all(
        Path(output.path).parent == tmp_path / "WGSEv6" for output in result.outputs
    )
    assert (
        gzip.decompress(Path(result.outputs[0].path).read_bytes()).splitlines()[:3]
        == _fastq().splitlines()[:3]
    )


def test_cram_requires_local_reference(tmp_path):
    source, _ = _alignment(tmp_path, "cram", "3.0")
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source), check=False)
    assert result.status == "failed"
    assert "local reference" in result.error.message
    assert not result.outputs


@pytest.mark.parametrize("fmt,version", [("bam", None), ("cram", "3.0")])
def test_alignment_refuses_existing_destination(tmp_path, fmt, version):
    source, ref = _alignment(tmp_path, fmt, version)
    output = tmp_path / f"existing.{fmt}"
    output.write_bytes(b"retain existing bytes")
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=source, ref=ref, output=output), check=False
    )
    assert result.status == "failed"
    assert output.read_bytes() == b"retain existing bytes"
    assert not result.outputs


def test_small_low_diversity_sample_warns_and_continues(tmp_path, caplog):
    source = tmp_path / "small.fastq"
    source.write_bytes(b"@read\nACGT\n+\nFFFF\n")
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source))
    assert result.status == "ok"
    assert "fewer than 10,000 bases" in caplog.text
    assert gzip.decompress(Path(result.outputs[0].path).read_bytes()).endswith(
        b"FFFF\n"
    )


def test_fastq_without_final_newline(tmp_path):
    source = tmp_path / "input.fq"
    source.write_bytes(_fastq().removesuffix(b"\r\n"))
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source))
    assert gzip.decompress(Path(result.outputs[0].path).read_bytes()) == (
        _fastq().rsplit(b"\r\n", 2)[0]
        + b"\r\n"
        + b'!"'
        + b"'" * 8
        + b"0" * 10
        + b"7" * 5
        + b"<" * 5
        + b"B" * 5
        + b"F" * 5
        + b"~!"
    )


def test_refuses_phred64_fastq(tmp_path):
    source = tmp_path / "phred64.fastq"
    source.write_bytes(
        b"@read\n" + b"A" * 10_000 + b"\n+\n" + bytes(range(64, 104)) * 250 + b"\n"
    )
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source), check=False)
    assert result.status == "failed"
    assert "Phred+64" in result.error.message
    assert "Phred+33" in result.error.message
    assert not result.outputs


@pytest.mark.parametrize("fail_second", [False, True])
def test_no_hardlink_publication_and_pair_rollback(tmp_path, monkeypatch, fail_second):
    source, mate = tmp_path / "r1.fastq", tmp_path / "r2.fastq"
    source.write_bytes(_fastq())
    mate.write_bytes(_fastq(2))
    first, second = tmp_path / "one.fastq.gz", tmp_path / "two.fastq.gz"
    import shutil

    from wgsextract_cli.core import atomic_output

    copies = []
    monkeypatch.setattr(shutil, "copy2", lambda *args: copies.append(args))
    real_rename = os.rename

    def refused_link(src, dst):
        raise OSError(errno.EOPNOTSUPP, "hard links unsupported")

    def rename(src, dst):
        if fail_second and Path(dst) == second:
            raise OSError("second publication failed")
        return real_rename(src, dst)

    monkeypatch.setattr(os, "link", refused_link)
    monkeypatch.setattr(atomic_output, "rename_noreplace", refused_link)
    monkeypatch.setattr(os, "rename", rename)
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(
            input=source, input_r2=mate, output=first, output_r2=second
        ),
        check=False,
    )
    if fail_second:
        assert result.status == "failed"
        assert not first.exists() and not second.exists()
        assert "second publication failed" in result.error.message
    else:
        assert result.status == "ok"
        assert gzip.decompress(first.read_bytes()).startswith(b"@same/1")
        assert gzip.decompress(second.read_bytes()).startswith(b"@same/2")
    assert not list(tmp_path.glob(".wgse_fastq_*"))
    assert not list(tmp_path.glob(".*.partial"))
    assert copies == []


def test_alignment_preflight_stops_reader_above_sample_cap(tmp_path):
    large = _write_alignment(tmp_path / "large.bam", _HEADER + _sam_line() * 50_000)
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=large))
    assert result.status == "ok"
    assert result.metrics["sampled_records"] == 10_000
    _, records = _read_alignment(Path(result.outputs[0].path))
    assert len(records) == 50_000


@pytest.mark.timeout(20)
@pytest.mark.parametrize("ignore_terminate", [False, True])
def test_preflight_accepts_terminated_reader_exit_one(
    tmp_path, monkeypatch, ignore_terminate
):
    from wgsextract_cli.commands.reads import bin_quality
    from wgsextract_cli.core.quality_binning import sample_quality

    handler = "signal.SIG_IGN" if ignore_terminate else "lambda *args: os._exit(1)"
    _run_python_tool(
        monkeypatch,
        tmp_path / "bin",
        "samtools",
        "import os, signal, sys, time\n"
        "for name in ('SIGTERM', 'SIGPIPE'):\n"
        "    if hasattr(signal, name):\n"
        "        signal.signal(getattr(signal, name), "
        + handler
        + ")\n"
        + """

record = b'read\\t4\\t*\\t0\\t0\\t*\\t*\\t0\\t0\\t' + b'A'*40 + b'\\t' + bytes(range(33,73)) + b'\\n'
try:
    for _ in range(50000):
        sys.stdout.buffer.write(record)
    sys.stdout.buffer.flush()
except BrokenPipeError:
    pass
time.sleep(60)
""",
    )
    if ignore_terminate:
        real_popen = bin_quality.popen

        def popen(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            wait = child.wait

            def short_wait(timeout: float | None = None) -> int:
                # Still time out on the real unresponsive child, but restore the
                # ordinary timeout for reaping it after kill().
                child.wait = wait
                return wait(timeout=min(timeout, 0.05) if timeout else timeout)

            child.wait = short_wait
            return child

        monkeypatch.setattr(bin_quality, "popen", popen)
    with bin_quality._sam_reader(
        tmp_path / "large.bam", None, 1, sample=True
    ) as reader:
        sample = sample_quality(
            bin_quality._sam_records(reader, quality_table("illumina8"))
        )
        assert sample.records == 10_000


def _bam_aux_bytes(path, ref=None):
    """Decode CRAM to BAM, never SAM text, then slice raw BAM auxiliary data."""
    raw = subprocess.check_output(
        [
            "samtools",
            "view",
            "--no-PG",
            "-b",
            *(["-T", str(ref)] if ref else []),
            "--input-fmt-option",
            "decode_md=0",
            str(path),
        ]
    )
    data = gzip.decompress(raw)
    assert data[:4] == b"BAM\x01"
    offset = 8 + struct.unpack_from("<i", data, 4)[0]
    references = struct.unpack_from("<i", data, offset)[0]
    offset += 4
    for _ in range(references):
        offset += 8 + struct.unpack_from("<i", data, offset)[0]
    tags = []
    while offset < len(data):
        size = struct.unpack_from("<i", data, offset)[0]
        record = data[offset + 4 : offset + 4 + size]
        name_length = record[8]
        cigar_count = struct.unpack_from("<H", record, 12)[0]
        bases = struct.unpack_from("<i", record, 16)[0]
        aux_start = 32 + name_length + 4 * cigar_count + (bases + 1) // 2 + bases
        tags.append(record[aux_start:])
        offset += 4 + size
    return tags


@pytest.mark.parametrize(
    "fmt,version", [("bam", None), ("cram", "2.1"), ("cram", "3.0"), ("cram", "3.1")]
)
def test_float_aux_bytes_preserved(tmp_path, fmt, version):
    pysam = pytest.importorskip("pysam")
    source, ref = _alignment(tmp_path, "bam", None)
    tagged = tmp_path / f"float.{fmt}"
    with (
        pysam.AlignmentFile(source) as reader,
        pysam.AlignmentFile(
            tagged,
            "wb" if fmt == "bam" else "wc",
            header=reader.header,
            reference_filename=str(ref),
            format_options=(
                [f"version={version}".encode(), b"store_md=1", b"store_nm=1"]
                if version
                else []
            ),
        ) as writer,
    ):
        for read in reader:
            read.set_tag("de", 0.123456789, value_type="f")
            read.set_tag("rq", 0.999876543, value_type="f")
            read.set_tag("XF", array("f", [0.123456789, -0.987654321]))
            writer.write(read)
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=tagged, ref=ref))
    output = Path(result.outputs[0].path)
    assert _bam_aux_bytes(tagged, ref) == _bam_aux_bytes(output, ref)
    with (
        pysam.AlignmentFile(tagged, reference_filename=str(ref)) as before,
        pysam.AlignmentFile(output, reference_filename=str(ref)) as after,
    ):
        old_header, new_header = before.header.to_dict(), after.header.to_dict()
        assert new_header.pop("PG")[:-1] == old_header.pop("PG")
        assert new_header == old_header
        for old, new in zip(before, after, strict=True):
            assert new.to_string().split("\t")[:10] == old.to_string().split("\t")[:10]
            if old.query_qualities is not None:
                assert list(new.query_qualities) == [
                    q - 33
                    for q in bin_qualities(
                        old.query_sequence.encode(),
                        bytes(q + 33 for q in old.query_qualities),
                        quality_table("illumina8"),
                    )
                ]
            else:
                assert new.query_qualities is None
    if version:
        assert output.read_bytes()[:6] == tagged.read_bytes()[:6]


@pytest.mark.parametrize(
    "fmt,version", [("bam", None), ("cram", "2.1"), ("cram", "3.0"), ("cram", "3.1")]
)
@pytest.mark.parametrize("header", ["", "@HD\tVN:1.6\n@RG\tID:reads\n"])
def test_unaligned_without_sq_float_aux_bytes_preserved(tmp_path, fmt, version, header):
    pysam = pytest.importorskip("pysam")
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\n" + "A" * 100 + "\n")
    pysam.faidx(str(ref))
    source = tmp_path / f"unaligned.{fmt}"
    with pysam.AlignmentFile(
        source,
        "wc" if version else "wb",
        header=pysam.AlignmentHeader.from_text(header),
        reference_filename=str(ref),
        format_options=[f"version={version}".encode()] if version else [],
    ) as writer:
        read = pysam.AlignedSegment(writer.header)
        read.query_name = "unaligned"
        read.flag = 4
        read.query_sequence = "ACGT" * 10 + "NN"
        read.query_qualities = list(range(40)) + [0, 1]
        read.set_tag("rq", 0.999876543, value_type="f")
        read.set_tag("de", 0.123456789, value_type="f")
        read.set_tag("XF", array("f", [0.123456789, -0.987654321]))
        writer.write(read)
    original = source.read_bytes()
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source, ref=ref))
    assert result.status == "ok"
    output = Path(result.outputs[0].path)
    assert _bam_aux_bytes(source, ref) == _bam_aux_bytes(output, ref)
    with (
        pysam.AlignmentFile(source, check_sq=False) as before,
        pysam.AlignmentFile(output, check_sq=False) as after,
    ):
        assert before.references == after.references == ()
        old_header, new_header = before.header.to_dict(), after.header.to_dict()
        assert new_header.pop("PG")[-1]["ID"] == "wgsextract-bin-quality"
        assert new_header == old_header
        old, new = next(before), next(after)
        assert new.to_string().split("\t")[:10] == old.to_string().split("\t")[:10]
        assert list(new.query_qualities) == [
            q - 33
            for q in bin_qualities(
                old.query_sequence.encode(),
                bytes(q + 33 for q in old.query_qualities),
                quality_table("illumina8"),
            )
        ]
    assert source.read_bytes() == original
    if version:
        assert output.read_bytes()[:6] == source.read_bytes()[:6]


def test_binary_reader_error_has_user_facing_advice(tmp_path, monkeypatch):
    pysam = pytest.importorskip("pysam")
    source = tmp_path / "float.bam"
    subprocess.run(
        ["samtools", "view", "--no-PG", "-b", "-o", str(source), "-"],
        input=b"read\t4\t*\t0\t0\t*\t*\t0\t0\tACGT\t!5?I\trq:f:0.999877\n",
        check=True,
    )

    def unreadable(*args, **kwargs):
        raise ValueError(
            "file has no sequences defined. Consider opening with check_sq=False"
        )

    monkeypatch.setattr(pysam, "AlignmentFile", unreadable)
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source), check=False)
    assert result.status == "failed"
    assert "Cannot open BAM/CRAM input" in result.error.message
    assert "--ref" in result.error.message
    assert "check_sq" not in result.error.message
    assert not result.outputs
    assert not list(tmp_path.rglob(".wgse_fastq_*"))


@pytest.mark.parametrize(
    "tag", [b"de:f:0.123457", b"rq:f:0.999877", b"XF:B:f,0.123457"]
)
def test_float_tags_without_pysam_refused(monkeypatch, tmp_path, tag):
    line = b"read\t4\t*\t0\t0\t*\t*\t0\t0\tACGT\t!5?I\t" + tag + b"\n"
    source = tmp_path / "float.bam"
    subprocess.run(
        ["samtools", "view", "--no-PG", "-b", "-o", str(source), "-"],
        input=line,
        check=True,
    )
    monkeypatch.setitem(sys.modules, "pysam", None)
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source), check=False)
    assert result.status == "failed"
    assert "optional pysam" in result.error.message
    assert "Windows" in result.error.message
    assert not result.outputs


@pytest.mark.timeout(30)
def test_fastq_threads_reach_bgzip_codecs(tmp_path, monkeypatch):
    import shutil

    from wgsextract_cli.core.dependencies import clear_tool_caches

    real_bgzip = shutil.which("bgzip")
    assert real_bgzip is not None
    log = tmp_path / "codec-threads.jsonl"
    _run_python_tool(
        monkeypatch,
        tmp_path / "bin",
        "bgzip",
        "import json, subprocess, sys\n"
        + "from pathlib import Path\n"
        + "args = sys.argv[1:]\n"
        + "with Path("
        + repr(str(log))
        + ").open('a') as stream:\n"
        + "    stream.write(json.dumps(args) + '\\n')\n"
        + "sys.exit(subprocess.call(["
        + repr(real_bgzip)
        + ", *args]))\n",
    )
    clear_tool_caches()
    try:
        source = tmp_path / "input.fastq.gz"
        source.write_bytes(gzip.compress(_fastq()))
        result = api.reads.bin_quality(
            api.ReadsBinQualityParams(input=source, threads=8)
        )
        assert result.status == "ok"
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        decode = [args for args in calls if "-dc" in args]
        encode = [args for args in calls if "-c" in args]
        assert decode and encode
        for args in decode + encode:
            assert "-@" in args
            assert 1 < int(args[args.index("-@") + 1]) <= 8
    finally:
        clear_tool_caches()


def test_fastq_builtin_codec_fallback(tmp_path):
    pytest.importorskip("pysam")
    from wgsextract_cli.commands.reads.bin_quality import _bgzf_writer, _fastq_records

    source = tmp_path / "input.fastq.gz"
    source.write_bytes(gzip.compress(_fastq()))
    output = tmp_path / "output.fastq.gz"
    with output.open("wb") as staged, _bgzf_writer(staged, 1, bgzip=False) as writer:
        for _, _, _, original, rewritten in _fastq_records(
            (source,), quality_table("illumina8"), bgzip=False, sample=False
        ):
            assert original == b""
            writer.write(rewritten)
    assert gzip.decompress(output.read_bytes()).endswith(b"FFFFF~!\r\n")
    assert output.read_bytes()[12:14] == b"BC"


@pytest.mark.parametrize("available", [False, True])
def test_float_tag_after_preflight_uses_binary_or_refuses(
    tmp_path, monkeypatch, available
):
    late = _write_alignment(
        tmp_path / "late-float.bam",
        _HEADER + _sam_line() * 10_000 + _sam_line(tags=_TAGS + b"\tXF:f:0.123456789"),
    )
    if available:
        pytest.importorskip("pysam")
    else:
        monkeypatch.setitem(sys.modules, "pysam", None)
    destination = tmp_path / "binned.bam"
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=late, output=destination), check=False
    )
    if available:
        assert result.status == "ok"
        tags = _bam_aux_bytes(destination)
        assert len(tags) == 10_001
        assert tags == _bam_aux_bytes(late)
        assert tags[-1].endswith(b"XFf" + struct.pack("<f", 0.123456789))
    else:
        assert result.status == "failed"
        assert "optional pysam" in result.error.message
        assert not destination.exists()
    assert not list(tmp_path.glob(".wgse_fastq_*"))


def test_late_float_refuses_restart_while_samtools_writer_lives(tmp_path, monkeypatch):
    pysam = pytest.importorskip("pysam")
    from wgsextract_cli.commands.reads import bin_quality

    source, _ = _alignment(tmp_path, "bam", None)
    late = tmp_path / "late-float.bam"
    with (
        pysam.AlignmentFile(source) as reader,
        pysam.AlignmentFile(late, "wb", header=reader.header) as writer,
    ):
        read = next(reader)
        for _ in range(10_000):
            writer.write(read)
        read.set_tag("rq", 0.999876543, value_type="f")
        writer.write(read)

    class StuckWriter:
        pid = 12345

        def __init__(self):
            self.stdin = io.BytesIO()
            self.killed = False

        def poll(self):
            return None

        def kill(self):
            self.killed = True

        def wait(self, timeout):
            raise subprocess.TimeoutExpired("samtools", timeout)

    stuck = StuckWriter()
    real_popen = bin_quality.popen
    real_alignment_file = pysam.AlignmentFile
    binary_opens = []

    def popen(command, **kwargs):
        if command[-1] == "-" and "-b" in command:
            return stuck
        return real_popen(command, **kwargs)

    def alignment_file(*args, **kwargs):
        binary_opens.append(args)
        return real_alignment_file(*args, **kwargs)

    monkeypatch.setattr(bin_quality, "popen", popen)
    monkeypatch.setattr(pysam, "AlignmentFile", alignment_file)
    destination = tmp_path / "binned.bam"
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=late, output=destination), check=False
    )
    assert result.status == "failed"
    assert "samtools writer did not exit" in result.error.message
    assert "Cannot restart" in result.error.message
    assert stuck.killed
    assert binary_opens == []
    assert not destination.exists()
    assert not result.outputs
    assert not list(tmp_path.glob(".wgse_fastq_*"))


def test_small_phred64_like_sample_continues(tmp_path):
    source = tmp_path / "small-high.fastq"
    source.write_bytes(
        b"@read\n" + b"A" * 40 + b"\n+\n" + bytes(range(64, 104)) + b"\n"
    )
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source))
    assert result.status == "ok"
    assert gzip.decompress(Path(result.outputs[0].path).read_bytes()).endswith(
        b"B" * 4 + b"F" * 5 + b"I" * 31 + b"\n"
    )


@pytest.mark.parametrize("maximum", [74, 75, 105, 126])
def test_high_phred33_fastq_succeeds(tmp_path, maximum):
    source = tmp_path / "high-phred33.fastq"
    quality = bytes(range(64, maximum + 1)) * 1000
    source.write_bytes(b"@read\n" + b"A" * len(quality) + b"\n+\n" + quality + b"\n")
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source))
    assert result.status == "ok"
    assert gzip.decompress(Path(result.outputs[0].path).read_bytes()).endswith(
        (b"B" * 4 + b"F" * 5 + b"I" * (maximum - 72)) * 1000 + b"\n"
    )


def test_alignment_without_quality_values_is_refused(tmp_path):
    missing = _write_alignment(
        tmp_path / "missing-qualities.bam", _HEADER + _sam_line(quality=b"*") * 6
    )
    destination = tmp_path / "binned.bam"
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=missing, output=destination), check=False
    )
    assert result.status == "failed"
    assert "no quality values to bin" in result.error.message
    assert not result.outputs
    assert not destination.exists()


@pytest.mark.timeout(30)
@pytest.mark.parametrize("tool", ["bgzip", "samtools"])
def test_writer_waits_for_slow_exit_and_publishes(tmp_path, monkeypatch, tool):
    import shutil

    from wgsextract_cli.commands.reads import bin_quality
    from wgsextract_cli.core.dependencies import clear_tool_caches

    real_tool = shutil.which(tool)
    assert real_tool is not None
    source = tmp_path / "input.fastq"
    if tool == "bgzip":
        source.write_bytes(_fastq())
    else:
        source, _ = _alignment(tmp_path, "bam", None)
    with socket.socket() as gate:
        gate.bind(("127.0.0.1", 0))
        gate.listen()
        gate.settimeout(10)
        _run_python_tool(
            monkeypatch,
            tmp_path / "bin",
            tool,
            "import socket, subprocess, sys\n"
            "args = sys.argv[1:]\n"
            f"code = subprocess.call([{real_tool!r}, *args])\n"
            "if code == 0 and ('-c' in args or '-' in args):\n"
            f"    with socket.create_connection({gate.getsockname()!r}, timeout=10) as conn:\n"
            "        assert conn.recv(1) == b'x'\n"
            "sys.exit(code)\n",
        )
        real_popen = bin_quality.popen
        released = False

        def popen(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            if child.stdin is None:
                return child
            stdin, poll = child.stdin, child.poll

            def poll_writer() -> int | None:
                nonlocal released
                status = poll()
                if status is None and stdin.closed and not released:
                    # The real codec has finished, but the writer must remain
                    # alive at the first exit check after the pipe is closed.
                    with gate.accept()[0] as conn:
                        conn.sendall(b"x")
                    released = True
                return status

            child.poll = poll_writer
            return child

        monkeypatch.setattr(bin_quality, "popen", popen)
        clear_tool_caches()
        try:
            result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source))
            assert result.status == "ok"
            assert released
            output = Path(result.outputs[0].path)
            assert output.is_file()
            if tool == "bgzip":
                assert gzip.decompress(output.read_bytes()).endswith(b"FFFFF~!\r\n")
            else:
                assert len(_read_alignment(output)[1]) == 6
            assert not list(output.parent.glob(".wgse_fastq_*"))
        finally:
            clear_tool_caches()


def test_killed_process_wait_timeout_does_not_escape(caplog):
    from typing import cast

    from wgsextract_cli.commands.reads.bin_quality import _kill_process

    class UnresponsiveProcess:
        pid = 123
        killed = False

        def kill(self):
            self.killed = True

        def wait(self, timeout):
            assert timeout == 5
            raise subprocess.TimeoutExpired("writer", timeout)

    process = UnresponsiveProcess()
    _kill_process(cast(subprocess.Popen[bytes], process))
    assert process.killed
    assert "did not exit after being killed" in caplog.text


@pytest.mark.parametrize("fmt", ["bam", "cram"])
def test_illumina8_alignment_output_with_nine_levels_refuses_rebinning(tmp_path, fmt):
    ref = _reference(tmp_path)
    source = _write_alignment(
        tmp_path / f"full.{fmt}",
        b"@SQ\tSN:chr1\tLN:1000\n"
        b"read\t4\t*\t0\t0\t*\t*\t0\t0\t%s\t%s\n" % (b"A" * 41, bytes(range(33, 74))),
        ref,
    )
    first = api.reads.bin_quality(api.ReadsBinQualityParams(input=source, ref=ref))
    output = Path(first.outputs[0].path)
    assert len(set(_read_alignment(output, ref)[1][0][10])) == 9
    second = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=output, ref=ref, scheme="rta3"), check=False
    )
    assert second.status == "failed"
    assert "already binned (@PG" in second.error.message
    assert not second.outputs
    assert not list(tmp_path.rglob("*rta3*"))


def test_program_record_collision_suffix_is_recognised():
    from wgsextract_cli.commands.reads.bin_quality import _write_pg
    from wgsextract_cli.core.quality_binning import has_bin_quality_program

    stream = io.BytesIO()
    _write_pg(stream, {b"wgsextract-bin-quality"}, "illumina8", None)
    header = stream.getvalue().decode()
    assert "ID:wgsextract-bin-quality.1\t" in header
    assert has_bin_quality_program(header)


@pytest.mark.parametrize(
    "header",
    ["@CO\twgsextract-bin-quality", "@PG\tID:other\tPN:wgsextract-bin-quality"],
)
def test_only_bin_quality_program_id_marks_binning(header):
    from wgsextract_cli.core.quality_binning import has_bin_quality_program

    assert not has_bin_quality_program(header)


def test_binned_fastq_above_eight_levels_has_no_rebinning_detection(tmp_path):
    source = tmp_path / "full.fastq"
    source.write_bytes(
        (b"@read\n" + b"A" * 41 + b"\n+\n" + bytes(range(33, 74)) + b"\n") * 300
    )
    first = api.reads.bin_quality(api.ReadsBinQualityParams(input=source))
    output = Path(first.outputs[0].path)
    assert len(set(gzip.decompress(output.read_bytes()).splitlines()[3])) == 9
    second = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=output, scheme="rta3")
    )
    assert second.status == "ok"
    assert second.metrics["quality_levels"] == 9


@pytest.mark.parametrize("records", [1, 30_000], ids=["preflight", "rewrite"])
def test_truncated_gzip_reports_real_error_without_publishing(
    tmp_path, monkeypatch, records
):
    from wgsextract_cli.commands.reads import bin_quality

    if records > 10_000:
        pytest.importorskip("pysam")
    monkeypatch.setattr(bin_quality, "get_tool_path", lambda _name: None)
    source = tmp_path / "input.fastq.gz"
    source.write_bytes(gzip.compress(_fastq() * records, mtime=0)[:-8])
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source), check=False)
    assert result.status == "failed"
    assert "Quality binning failed:" in result.error.message
    assert "end-of-stream marker" in result.error.message
    assert "unexpected error" not in result.error.message
    assert not result.outputs
    assert not list(tmp_path.rglob("*illumina8*"))


@pytest.mark.parametrize(
    "input_suffix,output_suffix,mate",
    [
        (".bam", ".cram", False),
        (".cram", ".bam", False),
        (".bam", ".fastq.gz", False),
        (".fastq", ".bam", False),
        (".fastq", ".txt.gz", False),
        (".fastq", ".cram", True),
    ],
)
def test_mismatched_output_suffix_is_usage_error(
    tmp_path, capsys, input_suffix, output_suffix, mate
):
    if input_suffix in (".bam", ".cram"):
        source, _ = _alignment(tmp_path, input_suffix[1:], "3.0")
    else:
        source = tmp_path / f"input{input_suffix}"
        source.write_bytes(_fastq())
    output = tmp_path / f"output{output_suffix}"
    arguments = [
        "reads",
        "bin-quality",
        "--input",
        str(source),
        "--output-r2" if mate else "--output",
        str(output),
    ]
    with pytest.raises(SystemExit) as error:
        main(arguments)
    assert error.value.code == 2
    assert "must" in capsys.readouterr().err
    assert not output.exists()


@pytest.mark.parametrize(
    "suffix", [".fastq", ".fq", ".fastq.gz", ".fq.gz", ".fastq.bgz", ".fq.bgzf"]
)
def test_fastq_output_suffix_variants_are_accepted(tmp_path, suffix):
    source = tmp_path / "input.fastq"
    source.write_bytes(_fastq())
    output = tmp_path / f"output{suffix}"
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=source, output=output)
    )
    assert result.status == "ok"
    assert gzip.decompress(output.read_bytes()).startswith(b"@same/1")


@pytest.mark.parametrize(
    "statement",
    [
        "import wgsextract_cli.commands.reads.bin_quality",
        "import tests.test_bin_quality",
    ],
    ids=["wgsextract_cli.commands.reads.bin_quality", "tests.test_bin_quality"],
)
def test_bin_quality_import_without_pysam(statement):
    import sys

    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.modules['pysam'] = None; " + statement,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("float_tags", [False, True])
@pytest.mark.parametrize("base", ["A", "N"])
@pytest.mark.parametrize("late", [False, True], ids=["preflight", "rewrite"])
def test_one_base_q9_bam_round_trip_is_refused(tmp_path, base, late, float_tags):
    if float_tags:
        pytest.importorskip("pysam")
    ambiguous = tmp_path / "q9.bam"
    tags = _TAGS + (b"\tde:f:0.123456789" if float_tags else b"")
    _write_alignment(
        ambiguous,
        _HEADER
        + _sam_line(tags=tags) * (10_000 if late else 1)
        + _sam_line(cigar=b"1M", bases=base.encode(), quality=b"+", tags=b""),
    )
    # SAM text cannot express a one-base Q9, so patch the last BAM byte: QUAL
    # ends a record that has no tags.
    raw = gzip.decompress(ambiguous.read_bytes())
    assert raw[-1] == 10
    ambiguous.write_bytes(
        subprocess.check_output(["bgzip", "-c"], input=raw[:-1] + b"\x09")
    )
    original = ambiguous.read_bytes()
    # SAM cannot distinguish this real Q9 from a missing single-base quality.
    sam = subprocess.check_output(["samtools", "view", str(ambiguous)])
    assert sam.splitlines()[-1].split(b"\t")[10] == b"*"
    output = tmp_path / "binned.bam"
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=ambiguous, output=output), check=False
    )
    assert result.status == "failed"
    assert "single-base" in result.error.message
    assert "Q9" in result.error.message
    assert not output.exists()
    assert not result.outputs
    assert ambiguous.read_bytes() == original
    assert not list(tmp_path.glob(".wgse_fastq_*"))


@pytest.mark.parametrize("fmt,version", [("bam", None), ("cram", "3.0")])
@pytest.mark.parametrize("suffix", [".bai", ".csi", ".crai"])
@pytest.mark.parametrize("short_name", [False, True])
def test_alignment_refuses_stale_destination_index(
    tmp_path, fmt, version, suffix, short_name
):
    source, ref = _alignment(tmp_path, fmt, version)
    output = tmp_path / f"binned.{fmt}"
    index = output.with_suffix(suffix) if short_name else Path(str(output) + suffix)
    index.write_bytes(b"retain index bytes")
    sibling = output.with_suffix(".cram" if fmt == "bam" else ".bam")
    sibling.write_bytes(b"other alignment owning short-name index")
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=source, ref=ref, output=output), check=False
    )
    assert result.status == "failed"
    assert "index" in result.error.message
    assert not output.exists()
    assert not result.outputs
    assert index.read_bytes() == b"retain index bytes"
    assert sibling.read_bytes() == b"other alignment owning short-name index"


@pytest.mark.parametrize("high_mate", [1, 2])
def test_paired_fastq_phred64_evidence_is_per_mate(tmp_path, high_mate):
    sources = [tmp_path / "r1.fastq", tmp_path / "r2.fastq"]
    for mate, source in enumerate(sources, 1):
        quality = bytes(range(64, 104) if mate == high_mate else range(33, 73))
        source.write_bytes(
            b"".join(
                b"@read"
                + str(index).encode()
                + b"/"
                + str(mate).encode()
                + b"\n"
                + b"A" * 40
                + b"\n+\n"
                + quality
                + b"\n"
                for index in range(501)
            )
        )
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=sources[0], input_r2=sources[1]), check=False
    )
    assert result.status == "failed"
    assert "Phred+64" in result.error.message
    assert not result.outputs
    assert not list(tmp_path.rglob("*illumina8*"))


def test_missing_bgzf_codecs_report_actionable_error(tmp_path, monkeypatch):
    import sys

    from wgsextract_cli.commands.reads import bin_quality

    monkeypatch.setitem(sys.modules, "pysam", None)
    monkeypatch.setattr(bin_quality, "get_tool_path", lambda _name: None)
    source = tmp_path / "input.fastq"
    source.write_bytes(_fastq())
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source), check=False)
    assert result.status == "failed"
    assert "BGZF output needs bgzip" in result.error.message
    assert "Install bgzip" in result.error.message
    assert "unexpected error" not in result.error.message
    assert not result.outputs
    assert not list(tmp_path.rglob("*illumina8*"))


def test_bgzip_fastq_writer_does_not_need_pysam(tmp_path, monkeypatch):
    import sys

    from wgsextract_cli.core.dependencies import get_tool_path

    if get_tool_path("bgzip") is None:
        pytest.skip("bgzip required for the external codec path")
    monkeypatch.setitem(sys.modules, "pysam", None)
    source = tmp_path / "input.fastq"
    source.write_bytes(_fastq())
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source))
    assert gzip.decompress(Path(result.outputs[0].path).read_bytes()).endswith(
        b"FFFFF~!\r\n"
    )


def test_custom_bins_single_base_output_q9_is_refused(tmp_path):
    single = _write_alignment(
        tmp_path / "single.bam",
        _HEADER + _sam_line(cigar=b"1M", bases=b"A", quality=b"+"),
    )
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=single, bins="0-19=9,20-93=37"), check=False
    )
    assert result.status == "failed"
    assert "single-base" in result.error.message
    assert "Q9" in result.error.message
    assert not result.outputs
    assert not list(tmp_path.rglob("*custom*"))


@pytest.mark.parametrize("sequence", [b"A", b"N", b"*"])
def test_single_base_missing_sam_quality_is_ambiguous_except_missing_sequence(sequence):
    from wgsextract_cli.commands.reads.bin_quality import _sam_records
    from wgsextract_cli.core.utils import WGSExtractError

    line = b"read\t4\t*\t0\t0\t*\t*\t0\t0\t" + sequence + b"\t*\n"
    records = _sam_records(io.BytesIO(line), quality_table("illumina8"))
    if sequence == b"*":
        assert list(records) == [(b"*", b"", line, line)]
    else:
        with pytest.raises(WGSExtractError, match="Ambiguous single-base"):
            list(records)


def test_alignment_refuses_dangling_destination_index(tmp_path):
    source, _ = _alignment(tmp_path, "bam", None)
    output = tmp_path / "binned.bam"
    index = output.with_suffix(".bai")
    index.symlink_to(tmp_path / "missing.bai")
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=source, output=output), check=False
    )
    assert result.status == "failed"
    assert "index" in result.error.message
    assert index.is_symlink()
    assert not output.exists()


def test_sam_alignment_rewrite_does_not_need_pysam(tmp_path, monkeypatch):
    source, ref = _alignment(tmp_path, "bam", None)
    monkeypatch.setitem(sys.modules, "pysam", None)
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source, ref=ref))
    assert result.status == "ok"
    assert Path(result.outputs[0].path).is_file()


def test_move_publication_rollback_retains_replaced_first_mate(tmp_path, monkeypatch):
    from wgsextract_cli.core import atomic_output

    source, mate = tmp_path / "r1.fastq", tmp_path / "r2.fastq"
    source.write_bytes(_fastq())
    mate.write_bytes(_fastq(2))
    first, second = tmp_path / "one.fastq.gz", tmp_path / "two.fastq.gz"
    native = atomic_output.rename_noreplace
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"another publisher")
    rejected = False

    def fail_second(src, dst):
        nonlocal rejected
        if Path(dst) == second:
            assert first.is_file()
            try:
                os.replace(replacement, first)
            except OSError as error:
                # Windows can rename a delete-shared source but reject replacing
                # an open destination. Rollback still owns the first mate then.
                assert sys.platform == "win32" and error.winerror in (5, 32, 33)
                rejected = True
            raise OSError("second publication failed")
        native(src, dst)

    monkeypatch.setattr(atomic_output, "rename_noreplace", fail_second)
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(
            input=source, input_r2=mate, output=first, output_r2=second
        ),
        check=False,
    )
    assert result.error and result.error.code == "fastq_publication_failed"
    assert "second publication failed" in result.error.message
    if rejected:
        assert not first.exists()
        assert replacement.read_bytes() == b"another publisher"
    else:
        assert first.read_bytes() == b"another publisher"
        assert not replacement.exists()
    assert not second.exists()
    assert not list(tmp_path.glob(".wgse_fastq_*"))


@pytest.mark.parametrize(
    "window",
    [
        "after-rename",
        pytest.param(
            "unlink-recreate",
            marks=pytest.mark.skipif(
                sys.platform == "win32",
                reason="Windows may keep an unlinked, pinned name delete-pending; "
                "covered by test_windows_publication_recreate_is_safe",
            ),
        ),
    ],
)
@pytest.mark.parametrize("fallback", [False, True])
def test_move_publication_rollback_preserves_other_writer(
    tmp_path, monkeypatch, window, fallback
):
    """Observe pin ownership: inode reuse itself depends on the filesystem."""
    from wgsextract_cli.core import atomic_output

    handles = []
    fdopen = os.fdopen

    def observe_handle(*args, **kwargs):
        handle = fdopen(*args, **kwargs)
        handles.append(handle)
        return handle

    monkeypatch.setattr(os, "fdopen", observe_handle)
    pinned = []
    rejected = []

    source, mate = tmp_path / "r1.fastq", tmp_path / "r2.fastq"
    source.write_bytes(_fastq())
    mate.write_bytes(_fastq(2))
    first, second = tmp_path / "one.fastq.gz", tmp_path / "two.fastq.gz"
    native = os.rename if fallback else atomic_output.rename_noreplace

    def publish(src, dst):
        if Path(dst) == second:
            if window == "unlink-recreate":
                identity = first.stat()
                pinned.append(
                    any(
                        not handle.closed
                        and os.path.samestat(os.fstat(handle.fileno()), identity)
                        for handle in handles
                    )
                )
                # Real filesystem operations, without relying on inode reuse.
                first.unlink()
                first.write_bytes(b"another publisher")
            raise OSError("second publication failed")
        native(src, dst)
        if Path(dst) == first and window == "after-rename":
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"another publisher")
            try:
                os.replace(replacement, first)
            except OSError as error:
                assert sys.platform == "win32"
                assert isinstance(error, PermissionError) or error.winerror in (32, 33)
                rejected.append(True)
            else:
                rejected.append(False)

    if fallback:

        def unsupported(src, dst):
            raise OSError(errno.ENOTSUP, "exclusive rename unsupported")

        monkeypatch.setattr(atomic_output, "rename_noreplace", unsupported)
        monkeypatch.setattr(os, "rename", publish)
    else:
        monkeypatch.setattr(atomic_output, "rename_noreplace", publish)
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(
            input=source, input_r2=mate, output=first, output_r2=second
        ),
        check=False,
    )
    assert result.error and result.error.code == "fastq_publication_failed"
    assert "second publication failed" in result.error.message
    if window == "unlink-recreate":
        assert pinned == [True], "published inode must remain pinned until rollback"
    assert all(handle.closed for handle in handles)
    if window == "after-rename":
        assert len(rejected) == 1
    if rejected == [True]:
        assert not first.exists()
    else:
        assert first.read_bytes() == b"another publisher"
    assert not second.exists()
    assert not list(tmp_path.glob(".wgse_fastq_*"))


@pytest.mark.parametrize("fail_second", [False, True])
def test_move_publication_closes_pins(tmp_path, monkeypatch, fail_second):
    from wgsextract_cli.commands.reads import fastq
    from wgsextract_cli.core import atomic_output

    source, mate = tmp_path / "r1.fastq", tmp_path / "r2.fastq"
    source.write_bytes(_fastq())
    mate.write_bytes(_fastq(2))
    first, second = tmp_path / "one.fastq.gz", tmp_path / "two.fastq.gz"
    native, fdopen, unlink = atomic_output.rename_noreplace, os.fdopen, os.unlink
    temporary_file = fastq.NamedTemporaryFile
    writers = []
    handles = []

    def observe_writer(*args, **kwargs):
        writer = temporary_file(*args, **kwargs)
        writers.append(writer)
        return writer

    def observe(*args, **kwargs):
        handle = fdopen(*args, **kwargs)
        handles.append(handle)
        return handle

    def publish(src, dst):
        # An open temporary writer would deny the Windows rename despite the pin.
        assert len(writers) == 2 and all(writer.closed for writer in writers)
        if Path(dst) == second and fail_second:
            raise OSError("second publication failed")
        native(src, dst)

    def remove(path, *args, **kwargs):
        if Path(path) == first:
            identity = first.stat()
            assert not any(
                not handle.closed
                and os.path.samestat(os.fstat(handle.fileno()), identity)
                for handle in handles
            ), "close pin before rollback unlink for Windows"
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(fastq, "NamedTemporaryFile", observe_writer)
    monkeypatch.setattr(os, "fdopen", observe)
    monkeypatch.setattr(os, "unlink", remove)
    monkeypatch.setattr(atomic_output, "rename_noreplace", publish)
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(
            input=source, input_r2=mate, output=first, output_r2=second
        ),
        check=False,
    )
    assert result.status == ("failed" if fail_second else "ok")
    if fail_second:
        assert result.error and "second publication failed" in result.error.message
    assert first.exists() == second.exists() == (not fail_second)
    assert handles and all(handle.closed for handle in handles)
    assert not list(tmp_path.glob(".wgse_fastq_*"))


def test_3157_program_id_requires_collision_suffix():
    from wgsextract_cli.core.quality_binning import has_bin_quality_program

    assert not has_bin_quality_program(
        "@PG\tID:wgsextract-bin-quality-preview\tPN:preview"
    )
    assert has_bin_quality_program("@PG\tID:wgsextract-bin-quality.1")
    assert has_bin_quality_program("@PG\tID:wgsextract-bin-quality")


def test_replaced_input_is_not_published(tmp_path, monkeypatch):
    from wgsextract_cli.commands.reads import bin_quality

    source = tmp_path / "reads.fastq"
    source.write_bytes(_fastq())
    original = hashlib.sha256
    expected = original(_fastq()).hexdigest()

    class ReplacingDigest:
        def __init__(self, *args, **kwargs):
            self.digest = original(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(self.digest, name)

        def hexdigest(self):
            digest = self.digest.hexdigest()
            if digest == expected:
                replacement = tmp_path / "replacement"
                replacement.write_bytes(_fastq().replace(b"ACGT", b"TGCA"))
                replacement.replace(source)
            return digest

    monkeypatch.setattr(bin_quality.hashlib, "sha256", ReplacingDigest)
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source), check=False)
    assert result.status == "failed"
    assert not list(tmp_path.glob("*_illumina8.fastq.gz"))
