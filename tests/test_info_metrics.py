"""`info` on tiny real BAM/CRAM files: read length, insert size, mapped
reads, depth, sex and file state as samtools sees them, plus the edge cases
(empty, unsorted, unindexed, CRAM without its reference, numeric contigs)."""

import csv
import io
import json
import os
import random
import shutil
import stat
import sys
from pathlib import Path

import pytest

from tests._vcf_cli_helpers import fast_run_wgsextract, install_cached_build_parser
from tests.fakes.in_process_cli import run_cli_in_process
from tests.htslib_helpers import needs_htslib, sam_to_bam, write_fasta
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.commands.inspect import metrics, render, runner
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command
from wgsextract_cli.core.variant_files import calculate_bam_md5

pytestmark = pytest.mark.usefixtures("reuse_tool_versions", "_cached_parser")


@pytest.fixture
def _cached_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    install_cached_build_parser(monkeypatch)


LENGTHS = {"chr1": 1000, "chrX": 1000, "chrY": 1000, "chrM": 500}
QUAL = "I" * 50
NOVASEQ = "A00123:8:HABCDEFXX:2:1101:1000:{}"


def _pairs(contig: str, n: int, seq: str, start: int = 1) -> list[str]:
    """n 50 bp FR pairs with a 250 bp insert, named after the contig."""
    lines = []
    for i in range(n):
        pos = start + (i * 7) % (len(seq) - 300)
        name = NOVASEQ.format(1000 * list(LENGTHS).index(contig) + i)
        r1, r2 = seq[pos - 1 : pos + 49], seq[pos + 199 : pos + 249]
        lines += [
            f"{name}\t99\t{contig}\t{pos}\t60\t50M\t=\t{pos + 200}\t250\t{r1}\t{QUAL}",
            f"{name}\t147\t{contig}\t{pos + 200}\t60\t50M\t=\t{pos}\t-250\t{r2}\t{QUAL}",
        ]
    return lines


UNMAPPED = [
    f"{NOVASEQ.format(9999)}\t77\t*\t0\t0\t*\t*\t0\t0\t{'A' * 50}\t{QUAL}",
    f"{NOVASEQ.format(9999)}\t141\t*\t0\t0\t*\t*\t0\t0\t{'C' * 50}\t{QUAL}",
]


def _copy_bam(src: str | Path, dst: Path) -> str:
    """Copy a BAM and its .bam.bai sidecar (preserving timestamps, no hardlinks)."""
    src_path = Path(src)
    shutil.copy2(src_path, dst)
    bai = Path(f"{src_path}.bai")
    if bai.exists():
        shutil.copy2(bai, Path(f"{dst}.bai"))
    return str(dst)


@pytest.fixture(scope="module")
def genome(tmp_path_factory):
    root = tmp_path_factory.mktemp("info")
    rng = random.Random(5)
    seqs = {
        c: "".join(rng.choice("ACGT") for _ in range(n)) for c, n in LENGTHS.items()
    }
    ref = write_fasta(root / "ref.fa", seqs)
    data = {"root": root, "ref": str(ref), "seqs": seqs}
    male_bam = _sample(data, root / "tpl_male.bam", MALE)
    female_y1_bam = _sample(data, root / "tpl_female_y1.bam", {**FEMALE, "chrY": 1})
    reset = root / "tpl_reset.bam"
    run_command(["samtools", "reset", "-o", str(reset), male_bam])
    ubam = root / "tpl_u.bam"
    run_command(["samtools", "sort", "-N", "-o", str(ubam), str(reset)])
    reset.unlink()
    data["male_bam"] = male_bam
    data["female_y1_bam"] = female_y1_bam
    data["ubam"] = str(ubam)
    return data


def _sample(genome, path: Path, counts: dict[str, int], unmapped: bool = True,
            rename: dict[str, str] | None = None) -> str:  # fmt: skip
    """A sorted, indexed BAM with counts[contig] pairs on each contig."""
    rename = rename or {}
    header = [f"@SQ\tSN:{rename.get(c, c)}\tLN:{n}" for c, n in LENGTHS.items()]
    reads = []
    for contig, n in counts.items():
        for line in _pairs(contig, n, genome["seqs"][contig]):
            f = line.split("\t")
            f[2] = rename.get(f[2], f[2])
            reads.append("\t".join(f))
    return sam_to_bam(header + reads + (UNMAPPED if unmapped else []), path)


MALE = {"chr1": 20, "chrX": 10, "chrY": 4, "chrM": 1}
FEMALE = {"chr1": 20, "chrX": 20}


def _info_result(path, *args: str, outdir: Path | None = None) -> tuple[int, str, str]:
    argv = [*args, "--input", str(path)]
    argv += ["--outdir", str(outdir or Path(path).parent)]
    return run_cli_in_process(["inspect", *argv])


def _info(path, *args: str, outdir: Path | None = None) -> str:
    rc, stdout, stderr = _info_result(path, *args, outdir=outdir)
    if stderr:
        sys.stderr.write(stderr)
    if rc != 0:
        raise SystemExit(rc)
    return stdout


def _field(text: str, label: str) -> str:
    """The value printed after a `label` at the start of an info line."""
    return next(
        line[28:] for line in text.splitlines() if line.startswith(label)
    ).strip()


def _table(path, outdir: Path) -> dict[str, list[str]]:
    rows = csv.reader(io.StringIO(_info(path, "--detailed", "--csv", outdir=outdir)))
    next(rows)
    return {row[0]: row[1:] for row in rows if row}


@pytest.fixture
def no_remote_refs(tmp_path, monkeypatch):
    """Keep htslib from fetching a CRAM's reference by its M5 from the EBI server."""
    monkeypatch.setenv("REF_PATH", str(tmp_path / "no-ref-cache"))
    monkeypatch.setenv("REF_CACHE", str(tmp_path / "no-ref-cache"))


# --- fast and detailed metrics from real samtools ----------------------------


@needs_htslib
def test_fast_info_reports_reads_and_file_state(genome, tmp_path):
    bam = _copy_bam(genome["male_bam"], tmp_path / "m.bam")
    text = _info(bam)
    assert _field(text, "Avg Read Length") == "50 bp (SD=0 bp), Paired-end"
    assert _field(text, "Avg Insert Size") == "250 bp (SD=0 bp)"
    assert _field(text, "Sequencer") == "Illumina Novaseq 6000"
    assert _field(text, "File Stats") == "Sorted, Indexed, 0.0 GBs"
    assert _field(text, "File Format").startswith("BAM")
    assert _field(text, "MD5 Signature") == calculate_bam_md5(bam)
    # Fast mode doesn't count reads per contig, so it states no sex.
    assert "Bio Gender" not in text
    assert json.loads(
        (tmp_path / "manifests" / "m.bam.wgse_info.json").read_text(encoding="utf-8")
    )["avg_read_len"] == pytest.approx(50)


@needs_htslib
def test_detailed_info_counts_reads_depth_and_sex(genome, tmp_path):
    bam = _copy_bam(genome["male_bam"], tmp_path / "m.bam")
    text = _info(bam, "--detailed")
    assert _field(text, "Bio Gender") == "Unknown"
    assert _field(text, "File Content") == "Auto, X, Y, Mito, Unmap"
    # 70 of the 72 reads are mapped.
    assert _field(text, "Reads").split()[:2] == ["97", "%"]

    table = _table(bam, tmp_path)
    # Model Len, N Len, # Segs Map, Map Gbases, Map ARD (segs x 50 bp / length)
    assert table["chr1"][:5] == ["1000", "0", "40", "0.00", "2"]
    assert table["chrX"][:5] == ["1000", "0", "20", "0.00", "1"]
    assert table["chrY"][2] == "8" and table["chrM"][2] == "2"
    assert table["Total"][:5] == ["3500", "0", "70", "0.00", "1"]


@needs_htslib
def test_unknown_sex_total_keeps_chrY(genome, tmp_path):
    # Sparse targeted reads cannot establish XX, even with few Y reads.
    bam = _copy_bam(genome["female_y1_bam"], tmp_path / "f.bam")
    table = _table(bam, tmp_path)
    assert _field(_info(bam, "--detailed"), "Bio Gender") == "Unknown"
    assert table["chrY"][2] == "2"
    assert table["Total"][1:3] == ["0", "82"]
    assert table["Total"][0] == "3000"


@needs_htslib
def test_numeric_contig_names_get_the_same_metrics(genome, tmp_path):
    rename = {"chr1": "1", "chrX": "X", "chrY": "Y", "chrM": "MT"}
    chr_bam = _copy_bam(genome["male_bam"], tmp_path / "c.bam")
    num_bam = _sample(genome, tmp_path / "n.bam", MALE, rename=rename)
    chr_table, num_table = _table(chr_bam, tmp_path), _table(num_bam, tmp_path)
    assert {rename.get(k, k): v for k, v in chr_table.items()} == num_table
    text = _info(num_bam, "--detailed")
    assert _field(text, "Bio Gender") == "Unknown"
    assert _field(text, "File Content") == "Auto, X, Y, Mito, Unmap"


@needs_htslib
def test_unmapped_mates_are_not_counted_as_mapped(genome, tmp_path):
    seq = genome["seqs"]["chr1"]
    reads = []
    for i in range(10):
        pos = 1 + 50 * i
        name = f"m{i}"
        reads += [
            f"{name}\t73\tchr1\t{pos}\t60\t50M\t=\t{pos}\t0\t{seq[pos - 1 : pos + 49]}\t{QUAL}",
            f"{name}\t133\tchr1\t{pos}\t0\t*\t=\t{pos}\t0\t{'A' * 50}\t{QUAL}",
        ]  # fmt: skip
    header = [f"@SQ\tSN:{c}\tLN:{n}" for c, n in LENGTHS.items()]
    bam = sam_to_bam(header + reads, tmp_path / "half.bam")
    assert _field(_info(bam, "--detailed"), "Reads").split()[:2] == ["50", "%"]


# --- edge cases ---------------------------------------------------------------


@needs_htslib
def test_empty_bam_reports_what_it_cannot_compute(genome, tmp_path, capsys):
    header = [f"@SQ\tSN:{c}\tLN:{n}" for c, n in LENGTHS.items()]
    bam = sam_to_bam(header, tmp_path / "empty.bam")
    assert _field(_info(bam), "Avg Read Length") == "Could not compute"
    text = _info(bam, "--detailed")
    assert _field(text, "Reads").split()[:2] == ["0", "%"]
    assert _field(text, "File Content") == ""
    assert "low mapped average read depth" in capsys.readouterr().err


@needs_htslib
def test_unindexed_bam_still_gets_detailed_counts(genome, tmp_path):
    bam = _copy_bam(genome["male_bam"], tmp_path / "m.bam")
    Path(f"{bam}.bai").unlink()
    text = _info(bam, "--detailed")
    assert _field(text, "File Stats") == "Sorted, Unindexed, 0.0 GBs"
    assert _field(text, "Bio Gender") == "Unknown"


@needs_htslib
def test_name_sorted_bam_is_reported_name_sorted(genome, tmp_path):
    bam = _copy_bam(genome["male_bam"], tmp_path / "m.bam")
    named = tmp_path / "n.bam"
    run_command(["samtools", "sort", "-n", "-o", str(named), bam])
    text = _info(named)
    assert _field(text, "File Stats") == "Name sorted, Unindexed, 0.0 GBs"
    assert _field(text, "Avg Insert Size") == "250 bp (SD=0 bp)"
    assert "Alignment" not in text  # aligned, just not by coordinate


def _ubam(genome, tmp_path: Path) -> Path:
    """An unaligned BAM as GATK's pipelines start from: alignments reset (which
    drops the @SQ lines), queryname-sorted, mates interleaved."""
    return Path(_copy_bam(genome["ubam"], tmp_path / "u.bam"))


@needs_htslib
@pytest.mark.parametrize("detailed", [False, True], ids=["basic", "detailed"])
def test_unaligned_bam_is_identified_on_the_info_card(genome, tmp_path, detailed):
    ubam = _ubam(genome, tmp_path)
    text = _info(ubam, *(["--detailed"] if detailed else []))
    assert _field(text, "Alignment").startswith("Unaligned BAM (uBAM)")
    assert _field(text, "Reference Genome") == "None"
    assert _field(text, "File Stats") == "Unaligned, Name sorted, Unindexed, 0.0 GBs"
    assert _field(text, "Avg Read Length").endswith("Paired-end, mates interleaved")
    # Nothing that needs an alignment: no insert size, depth, sex or signature.
    for absent in ("Avg Insert Size", "Avg Read Depth", "Bio Gender", "MD5"):
        assert absent not in text
    # 35 pairs plus the unmapped pair; the read count is a detailed metric.
    assert ("Read Segs" in text) == detailed
    if detailed:
        assert _field(text, "Read Segs") == "0.0 M"


@needs_htslib
def test_unaligned_bam_that_kept_its_sequences_is_identified(genome, tmp_path):
    ubam = _ubam(genome, tmp_path)
    kept = tmp_path / "kept.bam"
    header = "".join(f"@SQ\tSN:{c}\tLN:{n}\n" for c, n in LENGTHS.items())
    reads = run_command(["samtools", "view", str(ubam)], capture_output=True).stdout
    sam = tmp_path / "kept.sam"
    sam.write_text(
        "@HD\tVN:1.6\tSO:unsorted\n" + header + reads, encoding="utf-8", newline="\n"
    )
    run_command(["samtools", "view", "-b", "-o", str(kept), str(sam)])
    result = api.inspect.inspect(api.InspectParams(input=kept, outdir=tmp_path / "o"))
    assert result.metrics["unaligned"] is True
    assert result.metrics["sort_order"] == "unsorted"
    assert "Unaligned, Unsorted, Unindexed" in _info(kept)


@needs_htslib
def test_unaligned_bam_has_no_coverage_to_calculate(genome, tmp_path):
    ubam = _ubam(genome, tmp_path)
    with pytest.raises(UsageError, match=r"unaligned BAM \(uBAM\)"):
        fast_run_wgsextract("qc", "coverage", "--input", str(ubam))


def _unsorted_bam(path: Path, records: list[str]) -> Path:
    sam = path.with_suffix(".sam")
    header = "".join(f"@SQ\tSN:{c}\tLN:{n}\n" for c, n in LENGTHS.items())
    text = "@HD\tVN:1.6\tSO:unsorted\n" + header + "\n".join(records) + "\n"
    sam.write_text(text, encoding="utf-8", newline="\n")
    run_command(["samtools", "view", "-b", "-o", str(path), str(sam)])
    return path


@needs_htslib
def test_aligned_bam_starting_with_many_unmapped_reads_is_not_a_ubam(genome, tmp_path):
    # PR #1740 review: 1,000 unmapped first records don't make a uBAM when a
    # mapped one follows.
    unmapped = [
        f"u{i}\t4\t*\t0\t0\t*\t*\t0\t0\t{'A' * 50}\t{QUAL}" for i in range(1001)
    ]
    mapped = _pairs("chr1", 1, genome["seqs"]["chr1"])
    text = _info(_unsorted_bam(tmp_path / "late.bam", unmapped + mapped))
    assert "Alignment" not in text
    assert _field(text, "File Stats") == "Unsorted, Unindexed, 0.0 GBs"


@needs_htslib
def test_ubam_cache_never_reports_alignment_metrics(genome, tmp_path):
    # PR #1740 review: a second run, and a cache from before uBAMs were told
    # apart, must not bring back an insert size.
    single = [r for r in run_command(
        ["samtools", "view", str(_ubam(genome, tmp_path))], capture_output=True
    ).stdout.splitlines() if int(r.split("\t")[1]) & 64]  # fmt: skip
    ubam = _unsorted_bam(
        tmp_path / "se.bam", [r.replace("\t77\t", "\t4\t") for r in single]
    )
    out = tmp_path / "o"
    for _ in range(2):
        result = api.inspect.inspect(api.InspectParams(input=ubam, outdir=out))
        assert result.metrics["unaligned"] is True
        assert result.metrics["avg_insert_size"] is None
    cache = out / "manifests" / "se.bam.wgse_info.json"
    stale = json.loads(cache.read_text(encoding="utf-8"))
    del stale["file_stats"]["unaligned"]
    stale.update(avg_insert_size=50.0, alignment_health={"duplicates_marked": False})
    cache.write_text(json.dumps(stale), encoding="utf-8")
    result = api.inspect.inspect(api.InspectParams(input=ubam, outdir=out))
    assert result.metrics["avg_insert_size"] is None
    assert result.metrics["duplicates_marked"] is None


def _cram_without_reference(genome, tmp_path: Path) -> Path:
    """A CRAM whose @SQ UR: points nowhere, so only --ref can decode it."""
    bam = _copy_bam(genome["male_bam"], tmp_path / "m.bam")
    cram = tmp_path / "m.cram"
    run_command(["samtools", "view", "-C", "-T", genome["ref"], "-o", str(cram), bam])
    header = run_command(["samtools", "view", "-H", str(cram)], capture_output=True)
    (tmp_path / "h.sam").write_text(
        header.stdout.replace(genome["ref"], "/gone.fa"), encoding="utf-8"
    )
    moved = tmp_path / "s.cram"
    with open(moved, "wb") as f:
        run_command(
            ["samtools", "reheader", str(tmp_path / "h.sam"), str(cram)], stdout=f
        )
    run_command(["samtools", "index", str(moved)])
    return moved


@needs_htslib
def test_cram_without_reference(genome, tmp_path, no_remote_refs, capsys):
    cram = _cram_without_reference(genome, tmp_path)
    # The header needs no reference; the reads do.
    text = _info(cram)
    assert _field(text, "Avg Read Length") == "Could not compute"
    assert _field(text, "File Stats") == "Sorted, Indexed, 0.0 GBs"
    with pytest.raises(SystemExit) as exc:
        _info(cram, "--detailed", outdir=tmp_path / "o")
    assert exc.value.code != 0
    assert "--ref required for detailed mode with CRAM" in capsys.readouterr().err


def test_2789_qc_coverage_cram_rejects_wrong_build_fallback_and_names_missing_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2789: qc coverage on an hs37 CRAM when only hs38 is installed must fail
    cleanly with a missing-reference UsageError naming hs37, never passing
    hs38.fa.gz to samtools coverage."""
    from wgsextract_cli.api._specs.qc import QcCoverageParams
    from wgsextract_cli.commands.inspect import runner as info_runner
    from wgsextract_cli.core.errors import UsageError

    ref_root = tmp_path / "reflib"
    hs38 = ref_root / "genomes" / "hs38.fa.gz"
    hs38.parent.mkdir(parents=True)
    hs38.write_text(">chr1\nACGT\n", encoding="utf-8")
    Path(f"{hs38}.fai").write_text("chr1\t248956422\t6\t60\t61\n", encoding="utf-8")

    cram = tmp_path / "sample.cram"
    cram.write_bytes(b"CRAM")
    hs37_header = "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:1\tLN:249250621\n"

    monkeypatch.setattr(info_runner, "verify_dependencies", lambda *_a, **_kw: None)
    monkeypatch.setattr(info_runner, "log_dependency_info", lambda *_a, **_kw: None)
    monkeypatch.setattr(info_runner, "get_bam_header", lambda *_a, **_kw: hs37_header)
    monkeypatch.setattr(info_runner, "is_unaligned", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        info_runner,
        "calculate_bam_md5",
        lambda *_a, **_kw: "14b392c68a6a34d0083b360d734eb5f7",
    )
    from wgsextract_cli.core import config as core_config

    monkeypatch.setitem(core_config.settings, "reference_library", str(ref_root))
    monkeypatch.setattr(
        "wgsextract_cli.commands.inspect.render.run_command",
        lambda cmd, **_kw: (_ for _ in ()).throw(
            AssertionError(f"samtools must not run with mismatched ref: {cmd}")
        ),
    )

    with pytest.raises(UsageError) as exc:
        info_runner.run_info(
            QcCoverageParams(input=str(cram), outdir=str(tmp_path / "out"))
        )

    msg = str(exc.value)
    assert "--ref required for detailed mode with CRAM" in msg
    assert "hs37" in msg
    assert "wgsextract ref get hs37" in msg


@needs_htslib
def test_cram_with_reference(genome, tmp_path, no_remote_refs):
    cram = _cram_without_reference(genome, tmp_path)
    text = _info(cram, "--detailed", "--ref", genome["ref"])
    assert _field(text, "Avg Read Length") == "50 bp (SD=0 bp), Paired-end"
    assert _field(text, "Bio Gender") == "Unknown"
    assert _field(text, "File Format").startswith("CRAM")


# --- sample_sex ---------------------------------------------------------------


@needs_htslib
def test_1786_sample_sex_uses_the_current_info_cache(genome, tmp_path):
    bam = _copy_bam(genome["male_bam"], tmp_path / "m.bam")
    assert metrics.sample_sex(bam) == "Unknown"
    _info(bam, "--detailed")
    cache = tmp_path / "manifests" / "m.bam.wgse_info.json"
    data = json.loads(cache.read_text(encoding="utf-8"))
    # Distinguish a cache hit from an independent measurement of the toy BAM.
    data["gender"] = "Female"
    data["sex_call"] = ["Female", "non-PAR depth", "medium"]
    cache.write_text(json.dumps(data), encoding="utf-8")
    assert metrics.sample_sex(bam) == "Female"


@needs_htslib
def test_sample_sex_unknown_when_idxstats_fails(tmp_path, caplog):
    bad = tmp_path / "bad.bam"
    bad.write_bytes(b"not a bam")
    assert metrics.sample_sex(str(bad)) == "Unknown"
    assert "Could not check chrY coverage" in caplog.text


@needs_htslib
def test_sample_sex_ignores_the_cache_of_a_replaced_file(genome, tmp_path):
    bam = tmp_path / "s.bam"
    _copy_bam(genome["male_bam"], bam)
    _info(bam, "--detailed")
    # The file is replaced by a female sample aligned to the same reference.
    _copy_bam(genome["female_y1_bam"], tmp_path / "f.bam")
    shutil.move(tmp_path / "f.bam", bam)
    shutil.move(tmp_path / "f.bam.bai", f"{bam}.bai")
    assert metrics.sample_sex(str(bam)) == "Unknown"


@needs_htslib
def test_info_cache_from_an_older_infer_sex_is_recomputed(genome, tmp_path):
    bam = _copy_bam(genome["male_bam"], tmp_path / "m.bam")
    _info(bam, "--detailed")
    cache = Path(bam).parent / "manifests" / f"{Path(bam).name}.wgse_info.json"
    # As written before the version stamp, with a sex call it no longer makes
    old = json.loads(cache.read_text(encoding="utf-8"))
    del old["sex_inference_version"]
    old["gender"] = "Female"
    cache.write_text(json.dumps(old), encoding="utf-8")
    assert metrics.sample_sex(bam) == "Unknown"
    _info(bam, "--detailed")
    data = json.loads(cache.read_text(encoding="utf-8"))
    assert data["gender"] == "Unknown"
    assert data["sex_inference_version"] == metrics.SEX_INFERENCE_VERSION


# --- metrics helpers ----------------------------------------------------------


@needs_htslib
def test_body_sample_skips_secondary_supplementary_and_qc_fail(tmp_path):
    seq = "ACGT" * 25
    reads = [
        f"a\t99\tc\t1\t60\t100M\t=\t101\t300\t{seq}\t{'I' * 100}",
        f"a\t355\tc\t50\t0\t100M\t=\t101\t0\t{seq}\t{'I' * 100}",  # secondary
        f"a\t2147\tc\t60\t0\t10M\t=\t101\t0\t{seq[:10]}\t{'I' * 10}",  # supplementary
        f"b\t512\tc\t70\t60\t100M\t*\t0\t0\t{seq}\t{'I' * 100}",  # QC fail
        f"a\t147\tc\t101\t60\t60M\t=\t1\t-300\t{seq[:60]}\t{'I' * 60}",
        f"c\t0\tc\t200\t60\t80M\t*\t0\t0\t{seq[:80]}\t{'I' * 80}",
    ]
    bam = sam_to_bam(["@SQ\tSN:c\tLN:1000", *reads], tmp_path / "b.bam")
    sample = metrics.run_body_sample(bam, [])
    assert sample[:7] == (3, 80.0, sample.std_len, 300.0, 0, True, "a")
    assert sample.std_len == pytest.approx((800 / 3) ** 0.5)
    # The N50's lengths count the QC-failed primary read too (#338).
    assert sorted(sample.lengths) == [60, 80, 100, 100]


@needs_htslib
def test_body_sample_counts_one_base_but_not_missing_sequence(tmp_path):
    bam = sam_to_bam(
        [
            "@SQ\tSN:chr1\tLN:10",
            "a\t0\tchr1\t1\t60\t1M\t*\t0\t0\tA\tI",
            "b\t0\tchr1\t2\t60\t3M\t*\t0\t0\tAAA\tIII",
            "c\t0\tchr1\t3\t60\t1M\t*\t0\t0\t*\t*",
        ],
        tmp_path / "short.bam",
    )
    sample = metrics.run_body_sample(bam, [])
    assert sample.avg_len == 2
    assert sample.lengths == (1, 3)

    _info(bam)
    cache = tmp_path / "manifests" / "short.bam.wgse_info.json"
    stale = json.loads(cache.read_text(encoding="utf-8"))
    stale.pop("body_sample_version", None)
    stale["avg_read_len"] = 3
    stale["avg_insert_size"] = 3
    cache.write_text(json.dumps(stale), encoding="utf-8")
    _info(bam)
    refreshed = json.loads(cache.read_text(encoding="utf-8"))
    assert refreshed["avg_read_len"] == 2
    assert refreshed["avg_insert_size"] == 2


def test_body_sample_of_unreadable_file_returns_nothing(tmp_path):
    bad = tmp_path / "bad.bam"
    bad.write_bytes(b"junk")
    assert metrics.run_body_sample(str(bad), [])[:7] == (0, 0, 0, 0, 0, False, None)


@needs_htslib
def test_body_sample_of_unreadable_file_keeps_samtools_error(tmp_path):
    bad = tmp_path / "bad.bam"
    bad.write_bytes(b"junk")
    assert metrics.run_body_sample(str(bad), []).error


@needs_htslib
def test_body_sample_of_readable_file_has_no_error(tmp_path):
    seq = "ACGT" * 25
    read = f"a	0	c	1	60	100M	*	0	0	{seq}	{'I' * 100}"
    bam = sam_to_bam(["@SQ	SN:c	LN:1000", read], tmp_path / "b.bam")
    assert metrics.run_body_sample(bam, []).error is None


@pytest.mark.parametrize(
    ("error", "missing"),
    [
        ('[W::cram_get_ref] Failed to populate reference "1"', True),
        ("[E::refs_load_fai] Failed to open reference file 'x.fa'", True),
        ("[E::cram_decode_slice] Unable to fetch reference 1:1-2", True),
        ("[E::hts_open_format] Failed to open file bad.bam", False),
        (None, False),
    ],
)
def test_is_missing_cram_reference(error, missing):
    assert metrics.is_missing_cram_reference(error) is missing


@pytest.mark.parametrize(
    ("index", "indexed"),
    [
        ("s.bam.bai", True),
        ("s.bai", True),
        ("s.bam.csi", True),
        ("s.bam.crai", True),
        ("other.bai", False),
    ],
)
def test_file_stats_finds_each_index_name(tmp_path, index, indexed):
    (tmp_path / "s.bam").write_bytes(b"x" * 1024)
    (tmp_path / index).write_bytes(b"")
    size_gb, found = metrics.get_file_stats(str(tmp_path / "s.bam"))
    assert found is indexed and size_gb == 1024 / 1024**3


def test_file_stats_finds_replaced_extension_crai(tmp_path):
    (tmp_path / "s.cram").write_bytes(b"")
    (tmp_path / "s.crai").write_bytes(b"")
    assert metrics.get_file_stats(str(tmp_path / "s.cram"))[1] is True


@pytest.mark.parametrize(
    ("qname", "sequencer"),
    [
        (None, "Unknown"),
        ("read1", "Unknown"),
        ("A00910:1:ABCDEFGHI:1:1:1:1", "Illumina NS 6000 (Dante)"),
        ("E200006123L1C001R0010012345", "MGI DNB T7 (Dante, 6123 bad)"),
        # Native names preserved in ENA ERR12952981 and SRR26436635.
        ("AV233803:AV003:2327436833:1:20802:0822:2245", "Element AVITI"),
        (
            "AV100006:aviti0139A:2319586294,810-00002,2307240031,20240724:1:10102:0485:0057/1",
            "Element AVITI",
        ),
        (
            "lab-1_AVITI:Run_1:FC-run_42:2:20802:0000:0999:ACGT+TGCA",
            "Element AVITI",
        ),
        ("AV23380:AV003:2327436833:1:20802:0822:2245", "Unknown"),
        ("AV233803:AV003:2327436833:3:20802:0822:2245", "Unknown"),
        ("AV233803:AV003:2327436833:1:20802:00822:2245", "Unknown"),
        ("lab-1_VITARI:Run_1:2327436833:1:20802:0822:2245", "Unknown"),
        ("AV233803:AV003:2327436833:1:20802:0822:2245:extra", "Unknown"),
        # Ultima's own CRAMs (GIAB HG008) carry the barcode; MyHeritage's don't.
        ("038266_2-Z0138-3185054028", "Ultima Genomics UG 100"),
        ("608478_2-3317701967", "Ultima Genomics UG 100"),
        ("439863_1-0160611537", "Ultima Genomics UG 100"),
    ],
)
def test_determine_sequencer(qname, sequencer):
    assert metrics.determine_sequencer(qname) == sequencer


def test_ultima_read_group_names_the_sequencer_when_read_names_dont():
    ultima = "@HD\tVN:1.6\n@RG\tID:Z0092-TwiP1-9\tPL:ULTIMA\tSM:S\n"
    assert metrics.determine_sequencer("renamed.1", ultima) == "Ultima Genomics UG 100"
    assert metrics.determine_sequencer(None, ultima) == "Ultima Genomics UG 100"
    illumina = "@RG\tID:L1\tPL:ILLUMINA\tSM:S\n"
    assert metrics.determine_sequencer("renamed.1", illumina) == "Unknown"
    # A recognized read name wins over the read group.
    a00910 = "A00910:1:ABCDEFGHI:1:1:1:1"
    assert metrics.determine_sequencer(a00910, ultima) == "Illumina NS 6000 (Dante)"


@needs_htslib
def test_cached_unknown_sequencer_is_redetected(tmp_path):
    seq = "ACGT" * 25
    reads = [
        f"608478_1-000000000{i}\t0\tchr1\t{1 + i}\t60\t100M\t*\t0\t0\t{seq}\t"
        f"{'I' * 100}\tRG:Z:Z0092"
        for i in range(5)
    ]
    header = ["@SQ\tSN:chr1\tLN:1000", "@RG\tID:Z0092\tPL:ULTIMA\tSM:S"]
    bam = sam_to_bam([*header, *reads], tmp_path / "mh.bam")
    assert _field(_info(bam), "Sequencer") == "Ultima Genomics UG 100"
    # A cache from before MyHeritage's read names were known.
    cache = tmp_path / "manifests" / "mh.bam.wgse_info.json"
    data = json.loads(cache.read_text(encoding="utf-8"))
    data["sequencer"] = "Unknown"
    cache.write_text(json.dumps(data), encoding="utf-8")
    assert _field(_info(bam), "Sequencer") == "Ultima Genomics UG 100"


def test_load_n_counts_without_reference_or_sidecar(tmp_path):
    assert metrics.load_n_counts(None) == {}
    assert metrics.load_n_counts(str(tmp_path / "missing.fa")) == {}
    (tmp_path / "ref.fa").write_text(">c\nACGT\n", encoding="utf-8")
    assert metrics.load_n_counts(str(tmp_path / "ref.fa")) == {}


def test_load_n_counts_skips_short_rows_and_rejects_binary(tmp_path, caplog):
    (tmp_path / "ref.fa").write_text(">c\nACGT\n", encoding="utf-8")
    (tmp_path / "ref_ncnt.csv").write_text("chr1\nchr2\t100\t7\n", encoding="utf-8")
    assert metrics.load_n_counts(str(tmp_path / "ref.fa")) == {"2": 7}
    (tmp_path / "ref_ncnt.csv").write_bytes(b"\xff\xfe\x00chr1\t1\t2\n")
    assert metrics.load_n_counts(str(tmp_path / "ref.fa")) == {}
    assert "Failed to read reference N counts" in caplog.text


def _stat(name, length, mapped, unmapped=0):
    return {"name": name, "length": length, "mapped": mapped, "unmapped": unmapped}


@pytest.mark.parametrize(
    "counts",
    [
        {"chr7": 1000, "chrX": 600, "chrY": 0},
        {"chr7": 1000, "chrX": 700, "chrY": 0},
        {"chrY": 1000},
        {},
    ],
)
def test_issue_856_raw_counts_cannot_establish_sex(counts):
    rows = [_stat(c, 1_000_000, n) for c, n in counts.items()]
    assert metrics.infer_sex(rows) == "Unknown"


def test_chrom_table_dog_cat_and_other_contigs():
    dog = metrics.generate_chrom_table(
        [_stat("chr38", 1000, 10), _stat("chrX", 1000, 10), _stat("chrY", 1000, 10)],
        100.0,
        "Female",
        "Dog_CanFam4",
    )
    # chr38 is a dog autosome; dogs have no chrY row, so it is "Other".
    assert [r[1] for r in dog] == ["chr38", "chrX", "Total", "Other"]
    assert dog[2][4] == 20 and dog[3][4] == 10

    cat = metrics.generate_chrom_table(
        [_stat("chrB1", 1000, 10), _stat("chrA1", 1000, 10), _stat("chrY", 1000, 5)],
        100.0,
        "Female",
        "Cat_Fca126",
    )
    # A cat's chrY counts toward the total even for a female call.
    assert [r[1] for r in cat] == ["chrA1", "chrB1", "chrY", "Total"]
    assert cat[3][4] == 25


def test_chrom_table_n_counts_from_the_reference_lower_effective_length():
    table = metrics.generate_chrom_table(
        [_stat("chr1", 1000, 10)], 100.0, "Unknown", "custom", n_counts={"1": 500}
    )
    assert table[0][3] == 500
    assert table[0][6] == 2  # 10 x 100 bp over 500 non-N bases


# --- runner -------------------------------------------------------------------


def test_info_requires_an_input(monkeypatch):
    from wgsextract_cli.commands.inspect import cmd_inspect

    monkeypatch.setattr(runner, "verify_dependencies", lambda _t: None)
    monkeypatch.setattr(runner, "log_dependency_info", lambda _t: None)
    args = type("A", (), {"input": None})()
    with pytest.raises(WGSExtractError, match="--input required"):
        cmd_inspect(args)  # type: ignore[arg-type]


@needs_htslib
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_info_cache_is_readable_by_other_users_pr1001(genome, tmp_path):
    # PR #1001 made the cache write atomic, which created it 0600; Install
    # Lab's oracle (another user) then failed with "Permission denied".
    bam = _copy_bam(genome["male_bam"], tmp_path / "m.bam")
    old = os.umask(0o022)
    try:
        _info(bam)
    finally:
        os.umask(old)
    mode = stat.S_IMODE(
        (tmp_path / "manifests" / "m.bam.wgse_info.json").stat().st_mode
    )
    assert mode == 0o644


def test_cache_write_failure_is_only_a_warning(tmp_path, caplog):
    assert runner._save_cache(str(tmp_path / "missing" / "c.json"), {}) is False
    assert "Failed to write metrics cache" in caplog.text


@needs_htslib
def test_cache_from_before_health_checks_gets_them_added(genome, tmp_path):
    bam = _copy_bam(genome["male_bam"], tmp_path / "m.bam")
    _info(bam)
    cache = tmp_path / "manifests" / "m.bam.wgse_info.json"
    data = json.loads(cache.read_text(encoding="utf-8"))
    del data["alignment_health"]
    cache.write_text(json.dumps(data), encoding="utf-8")
    _info(bam)
    assert "alignment_health" in json.loads(cache.read_text(encoding="utf-8"))


@needs_htslib
def test_long_reads_are_warned_about(tmp_path, capsys):
    seq = "ACGT" * 125
    reads = [
        f"r{i}\t0\tchr1\t{1 + i}\t60\t500M\t*\t0\t0\t{seq}\t{'I' * 500}"
        for i in range(5)
    ]
    bam = sam_to_bam(["@SQ\tSN:chr1\tLN:1000", *reads], tmp_path / "long.bam")
    text = _info(bam, "--detailed")
    assert _field(text, "Avg Read Length") == "500 bp (SD=0 bp), Single-end"
    assert _field(text, "Avg Insert Size") == "500 bp (SD=0 bp)"
    assert "long-read sequencer" in capsys.readouterr().err


@needs_htslib
def test_single_end_insert_size_uses_read_length_mean_and_sd(tmp_path):
    lengths = (200, 300, 400)
    reads = [
        f"se{i}\t0\tchr1\t{1 + i * 10}\t60\t{length}M\t*\t0\t0\t{'A' * length}\t{'I' * length}"
        for i, length in enumerate(lengths)
    ]
    bam = sam_to_bam(["@SQ\tSN:chr1\tLN:2000", *reads], tmp_path / "se.bam")
    text = _info(bam)
    # mean = 300, population SD = sqrt(((100^2 + 0 + 100^2) / 3)) ~= 81.65 -> 82 bp
    assert _field(text, "Avg Read Length") == "300 bp (SD=82 bp), Single-end"
    assert _field(text, "Avg Insert Size") == "300 bp (SD=82 bp)"

    cache = tmp_path / "manifests" / "se.bam.wgse_info.json"
    cached = json.loads(cache.read_text(encoding="utf-8"))
    assert cached["is_paired"] is False
    assert cached["avg_insert_size"] == pytest.approx(cached["avg_read_len"])
    assert cached["std_insert_size"] == pytest.approx(cached["std_read_len"])

    # Older single-end caches that stored 0 bp insert size are upgraded on load.
    cached["avg_insert_size"] = 0
    cached["std_insert_size"] = 0
    cache.write_text(json.dumps(cached), encoding="utf-8")
    upgraded_text = _info(bam)
    assert _field(upgraded_text, "Avg Insert Size") == "300 bp (SD=82 bp)"
    upgraded = json.loads(cache.read_text(encoding="utf-8"))
    assert upgraded["avg_insert_size"] == pytest.approx(300.0)
    assert upgraded["std_insert_size"] == pytest.approx(cached["std_read_len"])


# --- render -------------------------------------------------------------------


def test_render_detailed_extras():
    text = render.render_info(
        {
            "chrom_table_csv": "Seq Name,Model Len,Model N Len,# Segs Map,"
            "Map Gbases,Map ARD,Breadth Coverage\nchrM,500,0,0,0.00,0,\n",
            "refined_ns": True,
            "sequencer": "Unknown",
            "first_qname": "odd:read:name",
        },
        detailed=True,
    )
    row = next(line for line in text.splitlines() if line.startswith("chrM"))
    assert row.split() == ["chrM", "500", "0", "K", "0", "K", "0.00", "0", "x"]
    assert "Breadth" not in text.split("\n")[1]  # no coverage column
    assert "Active (using sidecar _ncnt.csv)" in text
    assert "Unknown: odd:read:name" in text
    # Fast output never shows a raw read name.
    assert "odd:read:name" not in render.render_info(
        {"sequencer": "Unknown", "first_qname": "odd:read:name"}
    )


def test_render_detailed_v5_coverage_and_sex_chromosome_star():
    table = (
        "Seq Name,Model Len,Model N Len,# Segs Map,Map Gbases,Map ARD,Breadth Coverage\n"
        "chr1,1000,0,10,0.00,30,90.85 %\nchrX,1000,0,5,0.00,15,84.86 %\n"
        "Total,2000,0,15,0.00,22,89.05 %\n"
    )
    text = render.render_info({"chrom_table_csv": table}, detailed=True)
    rows = {line.split()[0]: line for line in text.splitlines() if line.strip()}
    assert rows["chrX"].endswith("15 x*   84.86 %")
    assert rows["chr1"].endswith("30 x    90.85 %")
    assert len(rows["chrX"]) == len(rows["chr1"])
    assert "* Expect smaller Map ARD on chrX and chrY" in text
    assert "Coverage                    89.05 %" in text
    # Without Breadth of Coverage there is no summary Coverage line.
    bare = table.replace(",90.85 %", ",").replace(",84.86 %", ",")
    bare = bare.replace(",89.05 %", ",")
    assert "\nCoverage " not in render.render_info(
        {"chrom_table_csv": bare}, detailed=True
    )


def test_render_detailed_estimated_coverage_labels():
    table = (
        "Seq Name,Model Len,Model N Len,# Segs Map,Map Gbases,Map ARD,Breadth Coverage\n"
        "chr1,1000,0,10,0.00,30,~99.64 %\n"
        "Total,1000,0,10,0.00,30,~99.64 %\n"
    )
    text = render.render_info({"chrom_table_csv": table}, detailed=True)
    assert "Est. Breadth" in text
    assert "Estimated Coverage          ~99.64 %" in text
    assert "\nCoverage " not in text


def test_cram_coverage_passes_the_reference(tmp_path):
    ref = tmp_path / "ref.fa"
    ref.write_text(">c\nA\n", encoding="utf-8")
    assert render._cram_reference_opts("x.CRAM", str(ref)) == ["--reference", str(ref)]
    assert render._cram_reference_opts("x.bam", str(ref)) == []
    assert render._cram_reference_opts("x.cram", str(tmp_path / "missing.fa")) == []


def test_unreadable_coverage_cache_is_recomputed(tmp_path, monkeypatch, caplog):
    sample = tmp_path / "s.bam"
    sample.write_bytes(b"")
    out = tmp_path / "s_coverage.tsv"
    out.write_text("chr1\tnot-a-number\t10\t1\t5\n", encoding="utf-8")

    def fake_run(cmd, **_kw):
        Path(cmd[cmd.index("-o") + 1]).write_text(
            "#rname\tstartpos\tendpos\tnumreads\tcovbases\nchr1\t1\t100\t3\t25\n"
            "short\tline\n",
            encoding="utf-8",
        )

    monkeypatch.setattr(render, "run_command", fake_run)
    assert render.run_full_coverage(str(sample), None, str(out)) == {
        "1": "25.00 %",
        "TOTAL_EST": "25.00 %",
    }
    assert "Ignoring unreadable coverage file" in caplog.text


@pytest.mark.parametrize("region", ["chr1:abc-10", "chr1:500-100", "chr1:0-10"])
def test_sampled_coverage_rejects_bad_regions(region):
    with pytest.raises(WGSExtractError, match="Invalid region"):
        render._resolve_sample_targets([_stat("chr1", 1000, 1)], region)


def test_sampled_coverage_needs_a_primary_chromosome(tmp_path):
    with pytest.raises(WGSExtractError, match="No primary chromosomes"):
        render.run_sampled_coverage(
            "x.bam", None, [_stat("chrUn_1", 500_000, 1)], str(tmp_path / "o.json")
        )


def test_all_n_contig_leaves_breadth_total_alone():
    """Review: an all-N contig put its whole length back in the denominator."""
    from wgsextract_cli.commands.inspect.breadth import breadth_map

    result = breadth_map(
        {"chr1": (10, 10), "chr2": (0, 10)}, with_total=True, excluded={"2": 10}
    )
    assert result == {"1": "100.00 %", "TOTAL_EST": "100.00 %"}


def test_breadth_map_uses_two_decimal_places():
    from wgsextract_cli.commands.inspect.breadth import breadth_map

    exact = breadth_map({"chr1": (9964, 10000)}, with_total=True)
    assert exact == {"1": "99.64 %", "TOTAL_EST": "99.64 %"}

    approx = breadth_map({"chr1": (9964, 10000)}, with_total=True, approx=True)
    assert approx == {"1": "~99.64 %", "TOTAL_EST": "~99.64 %"}


def test_legacy_integer_breadth_cache_is_invalidated():
    from wgsextract_cli.commands.inspect.runner import _has_legacy_breadth_precision

    legacy = (
        "Seq Name,Model Len,Model N Len,# Segs Map,Map Gbases,Map ARD,Breadth Coverage\n"
        "chr1,1000,0,10,0.00,30,100 %\n"
    )
    current = (
        "Seq Name,Model Len,Model N Len,# Segs Map,Map Gbases,Map ARD,Breadth Coverage\n"
        "chr1,1000,0,10,0.00,30,100.00 %\n"
    )
    empty = (
        "Seq Name,Model Len,Model N Len,# Segs Map,Map Gbases,Map ARD,Breadth Coverage\n"
        "chr1,1000,0,10,0.00,30,\n"
    )
    assert _has_legacy_breadth_precision(legacy) is True
    assert _has_legacy_breadth_precision(current) is False
    assert _has_legacy_breadth_precision(empty) is False


def test_other_row_leaves_out_alt_contig_ns():
    """Review of #1271: alt contigs' Ns now known, the Other row kept them in."""
    table = metrics.generate_chrom_table(
        [_stat("chr1", 1000, 10), _stat("chr1_alt", 1000, 10)],
        100.0,
        "Unknown",
        "custom",
        n_counts={"1_ALT": 500},
    )
    other = next(r for r in table if r[1] == "Other")
    assert (other[3], other[6]) == (500, 2)  # 10 x 100 bp over 500 non-N bases


def test_file_stats_recognizes_replacement_csi(tmp_path):
    from wgsextract_cli.core.alignment.metrics import get_file_stats

    path = tmp_path / "sample.bam"
    path.write_bytes(b"bam")
    path.with_suffix(".csi").touch()
    assert get_file_stats(str(path))[1] is True


def test_cache_header_probe_failure_is_a_miss(tmp_path):
    import json

    from wgsextract_cli.core.alignment.info_cache import cached_info, input_signature
    from wgsextract_cli.core.execution_context import bound

    path = tmp_path / "broken.bam"
    path.write_bytes(b"not an alignment")
    (tmp_path / "broken.bam.wgse_info.json").write_text(
        json.dumps(
            {
                "gender": "Male",
                "input_signature": input_signature(str(path)),
                "md5_signature": "old-header",
            }
        )
    )
    with bound(share_measurements=True):
        assert cached_info(str(path), str(tmp_path)) is None
