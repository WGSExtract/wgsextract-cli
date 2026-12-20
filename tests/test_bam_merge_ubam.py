"""reads merge and reads convert --to ubam on tiny synthetic BAMs."""

from __future__ import annotations

import argparse
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests._vcf_cli_helpers import install_cached_build_parser
from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_tools, write_fasta
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.commands.reads._ubam import read_group_from_name
from wgsextract_cli.commands.reads.files import cmd_convert, cmd_merge
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import UsageError, WGSExtractError

needs_samtools = needs_tools("samtools")

_SQ = "@SQ\tSN:chr1\tLN:1000\n@SQ\tSN:chr2\tLN:1000\n"
_RG = "@RG\tID:L1\tSM:S\tPL:ILLUMINA\n"
_SEQ, _QUAL = "ACGTACGTAC", "IIIIIJJJJJ"


@pytest.fixture(autouse=True)
def _fast_bam_merge_ubam(
    monkeypatch: pytest.MonkeyPatch, reuse_tool_versions: None
) -> None:
    del reuse_tool_versions
    install_cached_build_parser(monkeypatch)


def _pysam() -> Any:
    try:
        import pysam
    except ImportError:
        return None
    return pysam


def _samtools(*args: str) -> str:
    return subprocess.run(
        [get_tool_path("samtools"), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout


def _bam(path: Path, records: list[str], sq: str = _SQ, rg: str = _RG) -> str:
    """Write a coordinate-sorted BAM from SAM records (``{rg}`` -> RG tag)."""
    tag = "\tRG:Z:L1" if rg else ""
    header_text = "@HD\tVN:1.6\tSO:coordinate\n" + sq + rg
    formatted = [r.format(rg=tag) for r in records]
    pysam = _pysam()
    if pysam is not None:
        hdr = pysam.AlignmentHeader.from_text(header_text)
        with pysam.AlignmentFile(str(path), "wb", header=hdr) as out:
            for line in formatted:
                out.write(pysam.AlignedSegment.fromstring(line, hdr))
        return str(path)
    body = "".join(line + "\n" for line in formatted)
    subprocess.run(
        [get_tool_path("samtools"), "view", "-b", "-o", str(path), "-"],
        input=(header_text + body).encode("utf-8"),
        capture_output=True,
        check=True,
    )
    return str(path)


def _bam_header(path: str | Path) -> str:
    pysam = _pysam()
    if pysam is not None:
        with pysam.AlignmentFile(str(path), "rb", check_sq=False) as inp:
            return str(inp.header)
    return _samtools("view", "-H", str(path))


def _bam_records(path: str | Path, region: str | None = None) -> list[list[str]]:
    pysam = _pysam()
    if pysam is not None:
        with pysam.AlignmentFile(str(path), "rb", check_sq=region is not None) as inp:
            iterator = (
                inp.fetch(region=region)
                if region is not None
                else inp.fetch(until_eof=True)
            )
            return [rec.to_string().split("\t") for rec in iterator]
    args = ["view", str(path)]
    if region is not None:
        args.append(region)
    return [line.split("\t") for line in _samtools(*args).splitlines()]


def _bam_count(path: str | Path, region: str | None = None) -> int:
    pysam = _pysam()
    if pysam is not None:
        with pysam.AlignmentFile(str(path), "rb", check_sq=region is not None) as inp:
            iterator = (
                inp.fetch(region=region)
                if region is not None
                else inp.fetch(until_eof=True)
            )
            return sum(1 for _ in iterator)
    args = ["view", "-c", str(path)]
    if region is not None:
        args.append(region)
    return int(_samtools(*args).strip())


def _bam_idxstats(path: str | Path) -> dict[str, str]:
    pysam = _pysam()
    if pysam is not None:
        with pysam.AlignmentFile(str(path), "rb") as inp:
            return {
                stat.contig: str(stat.mapped) for stat in inp.get_index_statistics()
            }
    return {
        chrom: mapped
        for chrom, _, mapped, _ in (
            line.split("\t") for line in _samtools("idxstats", str(path)).splitlines()
        )
    }


def _bam_index(
    path: str | Path, dest: str | Path | None = None, *, csi: bool = False
) -> None:
    args: list[str] = []
    if csi:
        args.append("-c")
    elif dest is not None:
        args.append("-b")
    args.append(str(path))
    if dest is not None:
        args.append(str(dest))
    pysam = _pysam()
    if pysam is not None:
        pysam.index(*args)
        return
    _samtools("index", *args)


@pytest.fixture(scope="module")
def _bam_templates(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from tests.fixture_cache_paths import shared_basetemp_cache

    cache_root = shared_basetemp_cache(tmp_path_factory, "bam-merge-ubam")
    cache_root.mkdir(parents=True, exist_ok=True)
    ready = cache_root / ".ready"
    if not ready.is_file():
        with build_lock(str(cache_root / ".build.lock")):
            if not ready.is_file():
                a_bam = _bam(cache_root / "a.bam", _pair("r1", "chr1", 100))
                _bam_index(a_bam)
                _bam(cache_root / "b.bam", _pair("r2", "chr2", 100))
                ubam_work = cache_root / "ubam_work"
                ubam_work.mkdir(exist_ok=True)
                cmd_convert(_ubam_args(ubam_work, input=a_bam))
                shutil.copy2(
                    ubam_work / "out" / "a_unaligned.bam",
                    cache_root / "s_unaligned.bam",
                )
                ready.write_text("ok\n", encoding="utf-8")
    return cache_root


def _pair(name: str, chrom: str, pos: int) -> list[str]:
    mate = pos + 50
    return [
        f"{name}\t99\t{chrom}\t{pos}\t60\t10M\t=\t{mate}\t60\t{_SEQ}\t{_QUAL}"
        "\tNM:i:0\tAS:i:10{rg}",
        f"{name}\t147\t{chrom}\t{mate}\t60\t10M\t=\t{pos}\t-60\t{_SEQ}\t{_QUAL}"
        "\tNM:i:0\tAS:i:10{rg}",
    ]


@pytest.mark.parametrize(
    ("qname", "expected"),
    [
        ("A00123:8:HABCDEFXX:2:1101:1000:2000", ("HABCDEFXX.2", "ILLUMINA")),
        ("ML150009184L1C001R00100083573", ("ML150009184.1", "DNBSEQ")),
        ("E100012345L3C001R0010000001", ("E100012345.3", "DNBSEQ")),
        ("read1", (None, None)),
    ],
)
def test_read_group_from_name(qname, expected):
    assert read_group_from_name(qname) == expected


def _ubam_args(tmp_path: Path, **kw) -> argparse.Namespace:
    args = argparse.Namespace(
        to="ubam",
        input=None,
        r1=None,
        r2=None,
        sample=None,
        library="lib1",
        platform=None,
        outdir=str(tmp_path / "out"),
        ref=None,
        threads="2",
        memory="100M",
    )
    for key, value in kw.items():
        setattr(args, key, value)
    return args


@needs_samtools
def test_to_ubam_strips_alignment_and_name_sorts(tmp_path):
    reads = _pair("r2", "chr1", 100) + _pair("r1", "chr2", 100)
    reads.insert(1, reads[0].replace("\t99\t", "\t2147\t"))  # supplementary
    bam = _bam(tmp_path / "s.bam", reads)
    cmd_convert(_ubam_args(tmp_path, input=bam))

    out = str(tmp_path / "out" / "s_unaligned.bam")
    header = _bam_header(out)
    assert "SO:queryname" in header and "@SQ" not in header
    assert "@RG\tID:L1\tSM:S\tPL:ILLUMINA" in header
    records = _bam_records(out)
    assert [(r[0], r[1]) for r in records] == [
        ("r1", "77"),
        ("r1", "141"),
        ("r2", "77"),
        ("r2", "141"),
    ]
    assert all(r[2] == "*" and r[11:] == ["RG:Z:L1"] for r in records)
    # The reverse-strand mate is restored to its sequenced orientation.
    assert records[1][9] == "GTACGTACGT" and records[1][10] == _QUAL[::-1]


@needs_samtools
def test_to_ubam_adds_read_group_to_fastq(tmp_path):
    name = "A00123:8:HABCDEFXX:2:1101:1000:2000"
    r1, r2 = tmp_path / "x_R1.fq", tmp_path / "x_R2.fq"
    r1.write_text(f"@{name} 1:N:0:ACGT\n{_SEQ}\n+\n{_QUAL}\n", encoding="utf-8")
    r2.write_text(f"@{name} 2:N:0:ACGT\n{_SEQ}\n+\n{_QUAL}\n", encoding="utf-8")
    # --r1 overrides a configured default input (not given on the command line).
    configured = str(tmp_path / "configured.bam")
    cmd_convert(
        _ubam_args(
            tmp_path, r1=str(r1), r2=str(r2), sample="NA1", input=configured,
            _explicit_dests={"to", "r1", "r2", "sample"},
        )
    )  # fmt: skip

    out = str(tmp_path / "out" / "x_unaligned.bam")
    assert (
        "@RG\tID:HABCDEFXX.2\tSM:NA1\tLB:lib1\tPU:HABCDEFXX.2\tPL:ILLUMINA"
        in _bam_header(out)
    )
    records = _bam_records(out)
    assert [r[1] for r in records] == ["77", "141"]
    assert all("BC:Z:ACGT" in r[11:] and "RG:Z:HABCDEFXX.2" in r[11:] for r in records)


@needs_samtools
@pytest.mark.parametrize(
    ("argv", "why"),
    [
        (("reads", "sort"), "no coordinates to sort by"),
        (("reads", "index"), "no coordinates to index"),
        (("reads", "unsort"), "read-name order already"),
        (("reads", "convert", "--to", "ubam"), "already"),
    ],
)
def test_unaligned_bam_is_refused_where_only_an_aligned_one_makes_sense(
    tmp_path, argv, why, _bam_templates
):
    ubam_dir = tmp_path / "out"
    ubam_dir.mkdir()
    ubam = ubam_dir / "s_unaligned.bam"
    shutil.copy2(_bam_templates / "s_unaligned.bam", ubam)
    out = tmp_path / "o"
    with pytest.raises(UsageError, match=rf"unaligned BAM \(uBAM\).*{why}"):
        run_wgsextract(*argv, "--input", str(ubam), "--outdir", str(out))
    assert not out.exists() or not any(out.iterdir())
    assert not Path(f"{ubam}.bai").exists()


def _merge_args(tmp_path: Path, inputs: list[str], **kw) -> argparse.Namespace:
    args = argparse.Namespace(
        inputs=inputs,
        output=None,
        cram=False,
        attach_rg=False,
        outdir=str(tmp_path / "out"),
        ref=None,
        threads="2",
    )
    for key, value in kw.items():
        setattr(args, key, value)
    return args


@needs_samtools
def test_merge_combines_identical_read_groups(tmp_path):
    rg = "@RG\tID:L1\tSM:S\tPL:ILLUMINA\tPU:HABCDEFXX.2\n"  # one lane, two files
    a = _bam(
        tmp_path / "a.bam", _pair("r1", "chr1", 100) + _pair("r3", "chr2", 5), rg=rg
    )
    b = _bam(tmp_path / "b.bam", _pair("r2", "chr1", 120), rg=rg)
    cmd_merge(_merge_args(tmp_path, [a, b]))
    cmd_merge(_merge_args(tmp_path, [a, b]))  # a rerun replaces the result

    out = tmp_path / "out" / "merged.bam"
    assert (tmp_path / "out" / "merged.bam.bai").exists()
    assert _bam_header(out).count("@RG") == 1
    records = _bam_records(out)
    assert [(r[0], r[2], r[3]) for r in records] == [
        ("r1", "chr1", "100"),
        ("r2", "chr1", "120"),
        ("r1", "chr1", "150"),
        ("r2", "chr1", "170"),
        ("r3", "chr2", "5"),
        ("r3", "chr2", "55"),
    ]
    assert all(r[-1] == "RG:Z:L1" for r in records)


@needs_samtools
@pytest.mark.parametrize(
    ("name", "source", "symlink"),
    [
        ("merged.bam", "a.bam", False),
        ("merged.bam.bai", "b.bam", False),
        ("merged.csi", "a.bam.bai", True),
        ("merged.bam.bai", "a.bai", False),
    ],
)
def test_merge_1896_refuses_links_to_input_or_index(
    tmp_path: Path, name: str, source: str, symlink: bool, _bam_templates: Path
) -> None:
    a_path = tmp_path / ("a" if source == "a.bai" else "a.bam")
    b_path = tmp_path / "b.bam"
    shutil.copy2(_bam_templates / "a.bam", a_path)
    shutil.copy2(
        _bam_templates / "a.bam.bai",
        tmp_path / ("a.bai" if source == "a.bai" else "a.bam.bai"),
    )
    shutil.copy2(_bam_templates / "b.bam", b_path)
    a, b = str(a_path), str(b_path)
    original = tmp_path / source
    before = original.read_bytes()
    out = tmp_path / "out"
    out.mkdir()
    dest = out / name
    if symlink:
        try:
            dest.symlink_to(original)
        except OSError:
            pytest.skip("symlinks are not available")
    else:
        dest.hardlink_to(original)

    with pytest.raises(WGSExtractError, match="overwrite.*input"):
        cmd_merge(_merge_args(tmp_path, [a, b]))

    assert dest.samefile(original)
    assert original.read_bytes() == before
    assert list(out.iterdir()) == [dest]


@needs_samtools
def test_merge_1896_replaces_stale_index_generation(tmp_path: Path) -> None:
    a = _bam(tmp_path / "a.bam", _pair("r1", "chr1", 100))
    b = _bam(tmp_path / "b.bam", _pair("r2", "chr1", 200))
    args = _merge_args(tmp_path, [a, b])
    cmd_merge(args)
    out = tmp_path / "out" / "merged.bam"
    stale = (out.with_suffix(".csi"), Path(f"{out}.csi"), out.with_suffix(".bai"))
    for path in stale:
        _bam_index(out, path, csi=path.suffix == ".csi")

    _bam(Path(b), _pair("r3", "chr2", 100))
    cmd_merge(args)

    assert not any(path.exists() for path in stale)
    counts = _bam_idxstats(out)
    assert counts["chr1"] == counts["chr2"] == "2"
    assert [r[0] for r in _bam_records(out, "chr2:90-160")] == ["r3", "r3"]


@needs_samtools
def test_merge_1896_failed_publication_preserves_previous_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _bam(tmp_path / "a.bam", _pair("r1", "chr1", 100))
    b = _bam(tmp_path / "b.bam", _pair("r2", "chr1", 200))
    args = _merge_args(tmp_path, [a, b])
    cmd_merge(args)
    out = tmp_path / "out" / "merged.bam"
    bai = Path(f"{out}.bai")
    csi = Path(f"{out}.csi")
    _bam_index(out, csi, csi=True)
    before = [path.read_bytes() for path in (out, bai, csi)]
    replace = Path.replace
    blocked = False

    def fail_publish_once(path: Path, target: Path) -> Path:
        nonlocal blocked
        if target == out and not blocked:
            blocked = True
            raise OSError("simulated rename failure")
        return replace(path, target)

    _bam(Path(b), _pair("r3", "chr2", 100))
    monkeypatch.setattr(Path, "replace", fail_publish_once)
    with pytest.raises(WGSExtractError, match="simulated rename failure"):
        cmd_merge(args)

    assert [path.read_bytes() for path in (out, bai, csi)] == before
    assert not list(out.parent.glob(".wgse_previous_*"))


@needs_samtools
@pytest.mark.parametrize(
    ("argv", "alias"),
    [
        (("reads", "sort"), "s_sorted.csi"),
        (("reads", "convert", "--to", "ubam"), "s_unaligned.bam"),
        (("reads", "index"), "s.bam.bai"),
    ],
)
def test_alignment_writers_1896_refuse_input_aliases(
    tmp_path: Path, argv: tuple[str, ...], alias: str, _bam_templates: Path
) -> None:
    bam = tmp_path / "s.bam"
    shutil.copy2(_bam_templates / "a.bam", bam)
    before = bam.read_bytes()
    out = tmp_path / alias
    out.hardlink_to(bam)

    opts = ["--outdir", str(tmp_path)] if argv[1] != "index" else []
    with pytest.raises(WGSExtractError, match="overwrite.*input"):
        run_wgsextract(*argv, "--input", str(bam), *opts)

    assert out.samefile(bam)
    assert bam.read_bytes() == before


@needs_samtools
def test_sort_1896_refuses_bed_aliased_to_output_index(
    tmp_path: Path, _bam_templates: Path
) -> None:
    bam_path = tmp_path / "s.bam"
    shutil.copy2(_bam_templates / "a.bam", bam_path)
    bam = str(bam_path)
    bed = tmp_path / "selection.bed"
    bed.write_text("chr1\t90\t160\n", encoding="utf-8")
    index = tmp_path / "s_sorted.bam.bai"
    index.hardlink_to(bed)

    with pytest.raises(WGSExtractError, match="overwrite.*input"):
        run_wgsextract(
            "reads",
            "sort",
            "--input",
            bam,
            "--outdir",
            str(tmp_path),
            "--region",
            str(bed),
        )

    assert index.samefile(bed)
    assert bed.read_text(encoding="utf-8") == "chr1\t90\t160\n"
    assert not (tmp_path / "s_sorted.bam").exists()


@needs_samtools
@pytest.mark.parametrize("name", ["s.bam", "s"])
def test_index_1896_replaces_stale_preferred_csi(
    tmp_path: Path, name: str, _bam_templates: Path
) -> None:
    source = tmp_path / name
    shutil.copy2(_bam_templates / "a.bam", source)
    stale = source.with_suffix(".csi")
    _bam_index(source, stale, csi=True)
    shutil.copy2(_bam_templates / "b.bam", source)

    run_wgsextract("reads", "index", "--input", str(source))

    assert not stale.exists()
    assert _bam_count(source, "chr2:90-160") == 2


@needs_samtools
@pytest.mark.parametrize("name", ["sample", "sample.alignment"])
def test_index_1896_names_crai_from_cram_content(
    tmp_path: Path, name: str, _bam_templates: Path
) -> None:
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 1000, "chr2": "A" * 1000})
    bam_path = tmp_path / "reads.bam"
    shutil.copy2(_bam_templates / "a.bam", bam_path)
    bam = str(bam_path)
    cram = tmp_path / name
    _samtools("view", "-C", "-T", str(ref), "-o", str(cram), bam)

    result = api.reads.index(api.ReadsIndexParams(input=cram))

    assert [Path(output.path) for output in result.outputs] == [Path(f"{cram}.crai")]
    assert not Path(f"{cram}.bai").exists()
    assert (
        _samtools("view", "-c", "-T", str(ref), str(cram), "chr1:90-160").strip() == "2"
    )


@needs_samtools
def test_unindex_1896_removes_short_index_for_neutral_suffix(
    tmp_path: Path, _bam_templates: Path
) -> None:
    source_path = tmp_path / "s.alignment"
    shutil.copy2(_bam_templates / "a.bam", source_path)
    source = str(source_path)
    index = tmp_path / "s.bai"
    shutil.copy2(_bam_templates / "a.bam.bai", index)

    run_wgsextract("reads", "unindex", "--input", source)

    assert not index.exists()
    assert _bam_count(source) == 2


@needs_samtools
def test_realign_1896_refuses_input_alias_before_creating_a_journal(
    tmp_path: Path, _bam_templates: Path
) -> None:
    source = tmp_path / "s.bam"
    shutil.copy2(_bam_templates / "a.bam", source)
    out = tmp_path / "out"
    out.mkdir()
    alias = out / "s_aligned.bam.bai"
    alias.hardlink_to(source)

    with pytest.raises(WGSExtractError, match="overwrite.*input"):
        run_wgsextract(
            "reads",
            "realign",
            "--input",
            str(source),
            "--outdir",
            str(out),
            "--platform",
            "illumina",
            "--aligner",
            "bwa",
        )

    assert alias.samefile(source)
    assert list(out.iterdir()) == [alias]


@needs_samtools
def test_merge_rejects_different_references(tmp_path):
    a = _bam(tmp_path / "a.bam", _pair("r1", "chr1", 100))
    b = _bam(
        tmp_path / "b.bam",
        _pair("r2", "chr1", 100),
        sq="@SQ\tSN:chr1\tLN:2000\n@SQ\tSN:chr2\tLN:1000\n",
    )
    with pytest.raises(WGSExtractError, match="different sequence dictionary"):
        cmd_merge(_merge_args(tmp_path, [a, b]))
    assert not (tmp_path / "out" / "merged.bam").exists()
