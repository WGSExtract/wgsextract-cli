"""Polymorphic ``inspect``: FASTQ inspection, format detection, flag validation,
and config-default handling across BAM/CRAM, FASTQ, VCF/gVCF/BCF, and cFASTA."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from tests._vcf_cli_helpers import install_cached_build_parser
from tests.cli_helpers import parse_wgsextract
from wgsextract_cli import api
from wgsextract_cli.api import InspectParams
from wgsextract_cli.commands.inspect import cmd_inspect
from wgsextract_cli.commands.inspect.fastq import compression, interleaved
from wgsextract_cli.core.input_kinds import input_kind

SEQ, QUAL = "ACGTACGTACGTACGTACGT", "IIIIIIIIIIIIIIIIIIII"


@pytest.fixture(autouse=True)
def _cached_cli_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    install_cached_build_parser(monkeypatch)


def _read(lane: int, n: int, mate: int, flowcell: str = "HFLOWCELL") -> str:
    return f"@A00123:8:{flowcell}:{lane}:1101:{1000 + n}:2000 {mate}:N:0:ACGT\n{SEQ}\n+\n{QUAL}\n"


def _fastq(path: Path, reads: list[str]) -> Path:
    path.write_bytes(gzip.compress("".join(reads).encode(), compresslevel=1))
    return path


def _lane_pairs(folder: Path, lanes=(1, 2), reads: int = 5) -> None:
    for lane in lanes:
        for mate in (1, 2):
            _fastq(
                folder / f"s_S1_L{lane:03d}_R{mate}_001.fastq.gz",
                [_read(lane, n, mate) for n in range(reads)],
            )


@pytest.mark.parametrize("separator,extra", [(" ", ""), ("\t", ""), ("\t", " extra")])
@pytest.mark.parametrize("mate", [1, 2])
def test_casava_header_uses_first_space_or_tab(tmp_path, separator, extra, mate):
    from wgsextract_cli.core.fastq_reads import describe_fastq

    path = _fastq(
        tmp_path / "reads.fastq.gz",
        [f"@A:1:FC:2:1101:1:2{separator}{mate}:N:0:ACGT{extra}\n{SEQ}\n+\n{QUAL}\n"],
    )
    read = describe_fastq(path)
    assert (read.run, read.lane, read.mate) == ("FC", 2, mate)
    assert read.name_mate is None


def test_describes_a_per_lane_pair_set_from_any_one_file(tmp_path):
    _lane_pairs(tmp_path)
    result = api.inspect.inspect(
        InspectParams(input=tmp_path / "s_S1_L002_R2_001.fastq.gz")
    )
    details = result.details
    assert details["sample"] == "s_S1"
    assert details["layout"] == "paired (R1 and R2 files)"
    assert details["reads"] == 20 and not details["estimated"]
    assert details["bases"] == 20 * len(SEQ)
    assert [(f["mate"], f["lane"], f["reads"]) for f in details["files"]] == [
        (1, 1, 5),
        (2, 1, 5),
        (1, 2, 5),
        (2, 2, 5),
    ]
    assert {f["run"] for f in details["files"]} == {"HFLOWCELL"}
    assert details["median_read_length"] == len(SEQ)
    assert len([i for i in result.inputs if i.role == "fastq"]) == 4
    assert not result.outputs  # it only reads


def test_declares_every_sibling_it_reads(tmp_path):
    # A server checks only declared paths; info reads the whole set.
    _lane_pairs(tmp_path, lanes=(1,))
    params = InspectParams(input=tmp_path / "s_S1_L001_R1_001.fastq.gz")
    assert {path.name for _, path in params.implied_paths()} == {
        "s_S1_L001_R1_001.fastq.gz",
        "s_S1_L001_R2_001.fastq.gz",
    }


def test_recognizes_interleaved_and_single_end_files(tmp_path):
    pairs = [_read(1, n, mate) for n in range(3) for mate in (1, 2)]
    mixed = _fastq(tmp_path / "a_interleaved.fastq.gz", pairs)
    single = _fastq(tmp_path / "b.fastq.gz", [_read(1, n, 1) for n in range(3)])
    assert interleaved(mixed) and not interleaved(single)
    assert api.inspect.inspect(InspectParams(input=mixed)).details["layout"] == (
        "interleaved pairs"
    )
    assert api.inspect.inspect(InspectParams(input=single)).details["layout"] == (
        "single-end"
    )


def test_tells_plain_gzip_and_bgzf_apart(tmp_path):
    plain = tmp_path / "p.fastq"
    plain.write_text(_read(1, 0, 1), encoding="utf-8")
    gz = _fastq(tmp_path / "g.fastq.gz", [_read(1, 0, 1)])
    # A BGZF member: gzip with FEXTRA whose first subfield is BC.
    bgzf = tmp_path / "b.fastq.gz"
    bgzf.write_bytes(
        b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00\x1b\x00"
        + b"\x03\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    )
    assert (compression(plain), compression(gz), compression(bgzf)) == (
        "plain",
        "gzip",
        "bgzf",
    )


@pytest.mark.parametrize(
    ("name", "content", "kind"),
    [
        ("x.bam", b"", "alignment"),
        ("x.CRAM", b"", "alignment"),
        ("x_R1.fq.gz", b"", "fastq"),
        ("x.vcf.gz", b"", "vcf"),
        ("x.bcf", b"", "vcf"),
        ("x.fa.gz", b"", "fasta"),
        ("genome_v5.txt", b"# rsid\tchromosome\n", "microarray"),
        ("raw.zip", b"PK\x03\x04", "microarray"),
        # Named by none of the suffixes: decided by content.
        ("reads.txt", b"@r1\nACGT\n+\nIIII\n", "fastq"),
        ("calls.txt", b"##fileformat=VCFv4.2\n", "vcf"),
        ("seq.txt", b">chrM\nACGT\n", "fasta"),
        ("aln.dat", b"CRAM\x03\x00", "alignment"),
    ],
)
def test_input_kind(tmp_path, name, content, kind):
    path = tmp_path / name
    path.write_bytes(content)
    assert input_kind(path) == kind


def test_input_kind_reads_gzipped_content(tmp_path):
    path = tmp_path / "calls.gz"
    path.write_bytes(gzip.compress(b"##fileformat=VCFv4.2\n"))
    assert input_kind(path) == "vcf"


def _parse(*argv: str):
    return parse_wgsextract(*argv)[0]


@pytest.mark.parametrize(
    "name",
    ["s_R1.fastq.gz", "calls.vcf.gz", "sample.cram", "sample.cfa.gz"],
)
def test_inspect_parses_for_every_supported_input_kind(tmp_path, name):
    path = tmp_path / name
    path.write_bytes(b"")
    args = _parse("inspect", "--input", str(path))
    assert args._command == "inspect"


def test_info_keeps_its_retained_subcommands(tmp_path):
    vcf = tmp_path / "calls.vcf.gz"
    vcf.write_bytes(b"")
    assert (
        _parse("microarray", "--input", str(vcf), "identify")._command
        == "microarray identify"
    )
    assert _parse("inspect")._command == "inspect"
    assert _parse("inspect", "build", "--input", str(tmp_path / "a.bam"))._command == (
        "inspect build"
    )


@pytest.mark.parametrize(
    ("name", "option", "message"),
    [
        ("calls.vcf", "--detailed", "--detailed applies only to BAM/CRAM and cFASTA"),
        ("s.fastq", "--csv", "--csv applies only to BAM/CRAM"),
        ("s.fastq", "--format=tsv", "--format applies only to BAM/CRAM"),
        ("s.fastq", "--no-cache", "--cache/--no-cache applies only to BAM/CRAM"),
        ("calls.vcf", "--cache", "--cache/--no-cache applies only to BAM/CRAM"),
        ("sample.bam", "--verify-md5", "--verify-md5 applies only to cFASTA"),
        ("sample.bam", "--no-html", "--html/--no-html applies only to cFASTA"),
        ("sample.bam", "--html", "--html/--no-html applies only to cFASTA"),
        ("s.fastq", "--ref=hg38.fa", "--ref does not apply to FASTQ"),
        ("calls.vcf", "--outdir=out", "--outdir does not apply to VCF"),
        ("genome_v5.txt", None, "describe it with 'microarray identify'"),
        ("cons.fa", None, "cons.fa is a FASTA"),
    ],
)
def test_inspect_refuses_inapplicable_explicit_flags_and_kinds(
    tmp_path, name, option, message
):
    path = tmp_path / name
    path.write_text("# rsid\n" if name.endswith(".txt") else "", encoding="utf-8")
    args = _parse("inspect", "--input", str(path), *([option] if option else []))
    with pytest.raises(api.UsageError, match=message):
        cmd_inspect(args)


def test_inspect_ignores_config_defaults_for_fastq_and_vcf(tmp_path):
    fq = _fastq(tmp_path / "s_R1.fastq.gz", [_read(1, 0, 1)])
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'reference_fasta = "{(tmp_path / "ref.fa").as_posix()}"\n'
        f'output_directory = "{(tmp_path / "out").as_posix()}"\n',
        encoding="utf-8",
    )
    with api.scoped_config(cfg):
        res = api.inspect.inspect(InspectParams(input=fq))
    assert res.status == "ok"
    assert res.details["reads"] == 1
    assert not (tmp_path / "out").exists()


def test_base_total_is_not_rounded_through_the_mean(tmp_path):
    # PR #1937 review: 20 + 20 + 21 bases are 61, not 3 x round(20.3).
    reads = [
        f"@r{n}\n{'A' * length}\n+\n{'I' * length}\n"
        for n, length in enumerate((20, 20, 21))
    ]
    path = _fastq(tmp_path / "x.fastq.gz", reads)
    details = api.inspect.inspect(InspectParams(input=path)).details
    assert details["bases"] == 61 and details["files"][0]["mean_read_length"] == 20.3


def test_a_highly_compressible_fastq_is_reported_as_estimated(tmp_path):
    # PR #1937 review: under 4 MiB compressed but over the 16 MiB decoded
    # sample, so its count is extrapolated.
    record = f"@r\n{'A' * 200}\n+\n{'I' * 200}\n".encode()
    path = tmp_path / "big.fastq.gz"
    path.write_bytes(gzip.compress(record * 45_000, compresslevel=1))
    assert path.stat().st_size < 4 << 20
    details = api.inspect.inspect(InspectParams(input=path)).details
    assert details["estimated"] and details["files"][0]["estimated"]


def test_inspect_is_offered_as_read_only():
    from wgsextract_cli.api._runtime import READ_ONLY_COMMANDS

    assert "inspect" in READ_ONLY_COMMANDS


def test_inspect_cli_ignores_configured_output_directory_and_ref_for_fastq(
    tmp_path, capsys
):
    """P1 (#2181 review): CLI inspect on FASTQ ignores config.toml output_directory
    and reference_fasta without creating the configured output folder."""
    from wgsextract_cli.main import main

    fq = _fastq(tmp_path / "s_R1.fastq.gz", [_read(1, 0, 1)])
    outdir = tmp_path / "configured_out"
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'reference_fasta = "{(tmp_path / "ref.fa").as_posix()}"\n'
        f'output_directory = "{outdir.as_posix()}"\n',
        encoding="utf-8",
    )
    main(["--config", str(cfg), "inspect", "--input", str(fq)])
    out = capsys.readouterr().out
    assert "Reads:" in out
    assert not outdir.exists()


def test_inspect_rejects_explicit_positive_incompatible_flags_in_api_and_http(tmp_path):
    """P1 (#2181 review): explicit cache=True on FASTQ or html=True on BAM is rejected
    over Python API and HTTP JSON, matching CLI validation."""
    from wgsextract_cli.server.operations import find
    from wgsextract_cli.server.path_guard import RequestError, params_from_json

    fq = _fastq(tmp_path / "s_R1.fastq.gz", [_read(1, 0, 1)])
    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"")

    with pytest.raises(api.UsageError, match="--cache/--no-cache"):
        InspectParams(input=fq, cache=True)
    with pytest.raises(api.UsageError, match="--html/--no-html"):
        InspectParams(input=bam, html=True)

    op = find("inspect")
    with pytest.raises(RequestError) as fq_err:
        params_from_json(op, {"input": str(fq), "cache": True})
    assert fq_err.value.status == 400
    with pytest.raises(RequestError) as bam_err:
        params_from_json(op, {"input": str(bam), "html": True})
    assert bam_err.value.status == 400


def test_inspect_fastq_online_only_sibling_r2_is_disclosed_and_rechecked(
    tmp_path, monkeypatch
):
    """P0 (#2181 review): local R1 with online-only R2 discloses R2 during admission
    and refuses to open an unapproved online-only R2 at execution time."""
    from wgsextract_cli.core import execution_context
    from wgsextract_cli.core.dataless_io import OnlineOnlyError
    from wgsextract_cli.server.online_only_inputs import online_only_input_paths
    from wgsextract_cli.server.operations import find
    from wgsextract_cli.server.path_guard import PathGuard, params_from_json

    r1 = _fastq(tmp_path / "s_S1_L001_R1_001.fastq.gz", [_read(1, 0, 1)])
    r2 = _fastq(tmp_path / "s_S1_L001_R2_001.fastq.gz", [_read(1, 0, 2)])

    def fake_offline(path):
        return Path(path).resolve() == r2.resolve()

    monkeypatch.setattr("wgsextract_cli.core.paths.is_cloud_offline_path", fake_offline)
    monkeypatch.setattr(
        "wgsextract_cli.server.online_only_inputs.is_cloud_offline_path", fake_offline
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.execution_context.is_cloud_offline_path", fake_offline
    )

    op = find("inspect")
    params = params_from_json(op, {"input": str(r1)})
    disclosed = online_only_input_paths(
        "inspect", params, {"input": str(r1)}, PathGuard([str(tmp_path)])
    )
    assert disclosed == (r2,)

    # At execution time inside a server job without R2 approved, run_fastq_info
    # must fail with OnlineOnlyError before opening R2.
    with execution_context.bound(server_job=True, approved_online_only=frozenset()):
        with pytest.raises(OnlineOnlyError):
            from wgsextract_cli.commands.inspect.fastq import run_fastq_info

            run_fastq_info(InspectParams(input=r1))

    # Extensionless content-detected FASTQ `ext_R1` must also disclose online-only
    # sibling `ext_R2.fastq.gz` for approval!
    ext_r1 = tmp_path / "ext_R1"
    ext_r1.write_text(_read(1, 0, 1), encoding="utf-8")
    ext_r2 = _fastq(tmp_path / "ext_R2.fastq.gz", [_read(1, 0, 2)])

    def fake_offline_ext(path):
        return Path(path).resolve() == ext_r2.resolve()

    monkeypatch.setattr(
        "wgsextract_cli.core.paths.is_cloud_offline_path", fake_offline_ext
    )
    monkeypatch.setattr(
        "wgsextract_cli.server.online_only_inputs.is_cloud_offline_path",
        fake_offline_ext,
    )
    ext_params = params_from_json(op, {"input": str(ext_r1)})
    assert online_only_input_paths(
        "inspect", ext_params, {"input": str(ext_r1)}, PathGuard([str(tmp_path)])
    ) == (ext_r2,)


def test_inspect_fastq_enumerates_siblings_once_and_passes_checked_list(
    tmp_path, monkeypatch
):
    """P0 (#2181 Round 2): run_fastq_info enumerates sibling_paths once and hands
    that exact verified list to sample_fastqs without re-listing the folder."""
    from wgsextract_cli.core import fastq_reads

    r1 = _fastq(tmp_path / "s_S1_L001_R1_001.fastq.gz", [_read(1, 0, 1)])
    r2 = _fastq(tmp_path / "s_S1_L001_R2_001.fastq.gz", [_read(1, 0, 2)])
    calls = 0
    real_siblings = fastq_reads.sibling_paths

    def counting_siblings(path):
        nonlocal calls
        calls += 1
        return real_siblings(path)

    monkeypatch.setattr(fastq_reads, "sibling_paths", counting_siblings)
    res = api.inspect.inspect(InspectParams(input=r1))
    assert res.status == "ok"
    assert calls == 1
    assert res.metrics["inspect_kind"] == "fastq"
    assert {Path(f["path"]) for f in res.details["files"]} == {r1, r2}


def test_inspect_fastq_refuses_sibling_r2_denied_by_read_scope_before_sampling(
    tmp_path, monkeypatch
):
    """P1 (#2181 Round 3): when R1 is allowed by read_scope but sibling R2 is denied,
    run_fastq_info refuses before sample_fastqs ever starts."""
    from wgsextract_cli.commands.inspect import fastq as fastq_info
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.utils import WGSExtractError

    r1 = _fastq(tmp_path / "s_S1_L001_R1_001.fastq.gz", [_read(1, 0, 1)])
    r2 = _fastq(tmp_path / "s_S1_L001_R2_001.fastq.gz", [_read(1, 0, 2)])

    started = False

    def fail_if_sampled(*_args, **_kwargs):
        nonlocal started
        started = True
        raise AssertionError("sample_fastqs must not run when sibling R2 is denied")

    monkeypatch.setattr(fastq_info, "sample_fastqs", fail_if_sampled)
    with read_scope.limited_to(lambda p: Path(p).resolve() != r2.resolve()):
        with pytest.raises(WGSExtractError, match="outside allowed folders"):
            fastq_info.run_fastq_info(InspectParams(input=r1))
    assert started is False


def test_inspect_recognizes_case_insensitive_diploid_assembly_type_in_fa_gz(tmp_path):
    """P1 (#2181 review): [assembly_type=Diploid] in .fa.gz is recognized as cfasta."""
    from wgsextract_cli.core.input_kinds import detect_input_kind

    cfa = tmp_path / "sample.fa.gz"
    cfa.write_bytes(gzip.compress(b">chr1 [LN=4] [assembly_type=Diploid]\nACGT\n"))
    assert detect_input_kind(cfa) == "cfasta"
    res = api.inspect.inspect(InspectParams(input=cfa))
    assert res.status == "ok"
    assert res.details["contig_count"] == 1


def test_inspect_tool_needs_and_next_steps_are_format_aware(tmp_path):
    """P1/P2 (#2181 review): tools ready and Next: hints adapt to inspect's input format."""
    from wgsextract_cli.cli.hints import _display_path, next_steps, quote
    from wgsextract_cli.commands._readiness_tools import command_tools

    r1 = tmp_path / "reads_R1.fastq.gz"
    r2 = tmp_path / "reads_R2.fastq.gz"
    vcf = tmp_path / "calls.vcf.gz"
    bam = tmp_path / "sample.cram"
    cfa = tmp_path / "sample.cfa.gz"
    r1_shown = quote(_display_path(str(r1)))
    r2_shown = quote(_display_path(str(r2)))

    assert command_tools(_parse("inspect", "--input", str(r1))) == []
    assert command_tools(_parse("inspect", "--input", str(cfa))) == []
    assert command_tools(_parse("inspect", "--input", str(vcf))) == ["bcftools"]
    assert command_tools(_parse("inspect", "--input", str(bam))) == ["samtools"]

    # Paired R1+R2 inspected via R2 must still emit canonical --r1 <r1> --r2 <r2>.
    paired_details = {
        "inspect_kind": "fastq",
        "layout": "paired (R1 and R2 files)",
        "files": [
            {"path": str(r1), "mate": 1},
            {"path": str(r2), "mate": 2},
        ],
    }
    paired_hints = next_steps(
        "inspect", _parse("inspect", "--input", str(r2)), [], details=paired_details
    )
    assert len(paired_hints) == 1
    assert (
        f"--r1 {r1_shown}" in paired_hints[0] and f"--r2 {r2_shown}" in paired_hints[0]
    )

    # Single-end 1-file FASTQ emits --r1 <only>.
    se_details = {
        "inspect_kind": "fastq",
        "layout": "single-end",
        "files": [{"path": str(r1), "mate": 1}],
    }
    se_hints = next_steps(
        "inspect", _parse("inspect", "--input", str(r1)), [], details=se_details
    )
    assert se_hints == [f"wgsextract reads align --r1 {r1_shown}"]

    # Multi-file (>2 files) and R2-only sets omit reads align rather than dropping mates.
    multi_details = {
        "inspect_kind": "fastq",
        "layout": "paired (R1 and R2 files)",
        "files": [
            {"path": str(r1), "mate": 1},
            {"path": str(r2), "mate": 2},
            {"path": str(tmp_path / "reads_L002_R1.fastq.gz"), "mate": 1},
            {"path": str(tmp_path / "reads_L002_R2.fastq.gz"), "mate": 2},
        ],
    }
    assert (
        next_steps(
            "inspect", _parse("inspect", "--input", str(r1)), [], details=multi_details
        )
        == []
    )
    r2_only_details = {
        "inspect_kind": "fastq",
        "layout": "read 2 only (its R1 file is missing)",
        "files": [{"path": str(r2), "mate": 2}],
    }
    assert (
        next_steps(
            "inspect",
            _parse("inspect", "--input", str(r2)),
            [],
            details=r2_only_details,
        )
        == []
    )

    vcf_hints = next_steps("inspect", _parse("inspect", "--input", str(vcf)), [])
    assert any("annotate clinvar --vcf-input" in h for h in vcf_hints)
    assert not any("microarray" in h for h in vcf_hints)

    bam_hints = next_steps("inspect", _parse("inspect", "--input", str(bam)), [])
    assert any("microarray" in h for h in bam_hints)


def test_inspect_read_only_context_suppresses_cache_for_extensionless_alignment(
    tmp_path,
):
    """P1 (#2181 review): read-only execution suppresses cache writes at runtime even
    when an alignment file has no .bam/.cram extension."""
    import shutil
    import subprocess

    from wgsextract_cli.core import execution_context

    if not shutil.which("samtools"):
        pytest.skip("samtools not installed")

    sam = tmp_path / "tiny.sam"
    sam.write_text(
        "@HD\tVN:1.6\tSO:coordinate\n"
        "@SQ\tSN:chr1\tLN:100\n"
        "r1\t0\tchr1\t1\t60\t10M\t*\t0\t0\tACGTACGTAC\tIIIIIIIIII\n",
        encoding="utf-8",
    )
    blob = tmp_path / "alignment_blob"
    subprocess.run(["samtools", "view", "-bS", "-o", str(blob), str(sam)], check=True)
    outdir = tmp_path / "nonexistent_ro_out"

    with execution_context.bound(read_only=True):
        res = api.inspect.inspect(InspectParams(input=blob, outdir=outdir))
    assert res.status == "ok"
    assert res.metrics["inspect_kind"] == "alignment"
    assert not outdir.exists()


def test_empty_gzip_members_exhaust_platform_prefix(tmp_path):
    from wgsextract_cli.core.alignment import read_counts
    from wgsextract_cli.core.alignment.fastq_platform import (
        FastqSampleLimit,
        fastq_platform,
    )

    empty = gzip.compress(b"")
    path = tmp_path / "empty-prefix.fastq.gz"
    path.write_bytes(
        empty * (read_counts._COMPRESSED_SAMPLE_BYTES // len(empty) + 1)
        + gzip.compress(b"@r\nA\n+\nI\n")
    )
    with pytest.raises(FastqSampleLimit):
        fastq_platform(str(path))
