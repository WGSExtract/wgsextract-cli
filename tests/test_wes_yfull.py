"""Exome (WES) regions from the reference library: subsetting, per-target
coverage and telling an exome from low-coverage WGS; and the T2T Y+MT BAM
yFull asks for (``extract y-mt-extract --t2t``)."""

import csv
import gzip
import random
from pathlib import Path

import pytest

from tests.htslib_helpers import (
    T2T_CONTIGS,
    needs_tools,
    run_wgsextract,
    sam_to_bam,
    write_fasta,
)
from wgsextract_cli import api
from wgsextract_cli.commands import _extract_yfull
from wgsextract_cli.commands.info.sequencing import screen_sequencing
from wgsextract_cli.core import wes_regions
from wgsextract_cli.core.ref_library import assets
from wgsextract_cli.core.utils import UsageError, run_command
from wgsextract_cli.core.wes_regions import (
    WesScreen,
    find_wes_bed,
    renamed_regions,
)

HG38_CHR1 = 248_956_422
ON_TARGET = 80
# One exome target, chr1:1001-1200 (BED 1000-1200), and one on chrM.
EXOME_BED = "chr1\t1000\t1200\tEX1\nchr1\t5000\t5100\tEX2\nchrM\t100\t200\tEXM\n"


@pytest.fixture
def library(tmp_path, monkeypatch):
    """A reference library holding only the GRCh38 exome BED."""
    folder = tmp_path / "lib"
    folder.mkdir()
    (folder / "xgen_plus_spikein.GRCh38.bed").write_text(EXOME_BED, encoding="utf-8")
    monkeypatch.setattr(assets, "resolve_reference_library", lambda *_: str(folder))
    return folder


def _names(bam) -> set[str]:
    out = run_command(["samtools", "view", str(bam)], capture_output=True).stdout
    return {line.split("\t")[0] for line in out.splitlines()}


def _exome_sample(tmp_path: Path, *, numeric: bool = False) -> str:
    """A GRCh38-sized alignment with 80 reads stacked on target EX1 and two
    off target, on chrN names or, with ``numeric``, 1 and MT."""
    chr1, chrm = ("1", "MT") if numeric else ("chr1", "chrM")
    lines = [f"@SQ\tSN:{chr1}\tLN:{HG38_CHR1}", f"@SQ\tSN:{chrm}\tLN:16569"]
    seq, qual = "A" * 100, "I" * 100
    lines += [
        f"on{i}\t0\t{chr1}\t{1001 + i % 50}\t60\t100M\t*\t0\t0\t{seq}\t{qual}"
        for i in range(ON_TARGET)
    ]
    lines += [
        f"off{i}\t0\t{chr1}\t{start}\t60\t100M\t*\t0\t0\t{seq}\t{qual}"
        for i, start in enumerate((50_001, 900_001))
    ]
    return sam_to_bam(lines, tmp_path / ("num.bam" if numeric else "exome.bam"))


def test_exome_bed_is_renamed_to_the_alignments_contigs(tmp_path):
    bed = tmp_path / "x.bed"
    bed.write_text("track name=x\n" + EXOME_BED + "chr22\t1\t5\n", encoding="utf-8")
    regions = list(renamed_regions(bed, {"1": HG38_CHR1, "MT": 16569}))
    assert regions == [
        ("1", 1000, 1200, "EX1"),
        ("1", 5000, 5100, "EX2"),
        ("MT", 100, 200, "EXM"),
    ]


def test_exome_bed_is_found_per_build_with_an_install_hint(library):
    assert find_wes_bed("hg38").name == "xgen_plus_spikein.GRCh38.bed"
    with pytest.raises(UsageError, match="TruSeq_Exome_TargetedRegions_v1.2.bed"):
        find_wes_bed("hg19")
    with pytest.raises(UsageError, match="GRCh37/hg19 and GRCh38/hg38 alignments"):
        find_wes_bed("t2t")


@pytest.mark.parametrize(
    ("target", "genome", "expected"),
    [(120.0, 2.5, True), (12.0, 3.0, False), (8.0, 0.2, False), (3.5, 3.0, False)],
)
def test_an_exome_is_deep_on_its_targets_and_shallow_elsewhere(
    target, genome, expected
):
    assert WesScreen(target, genome, "x.bed").is_wes is expected


@needs_tools("samtools")
@pytest.mark.parametrize("numeric", [False, True])
def test_bam_subset_wes_keeps_the_reads_in_the_exome(tmp_path, library, numeric):
    sample = _exome_sample(tmp_path, numeric=numeric)
    out = tmp_path / "out"
    run_wgsextract(
        "extract", "bam-subset", "--input", sample, "--outdir", str(out), "--wes"
    )
    stem = Path(sample).stem
    assert _names(out / f"{stem}_WES.bam") == {f"on{i}" for i in range(ON_TARGET)}
    assert Path(f"{out / stem}_WES.bam.bai").is_file()


@needs_tools("samtools")
def test_bam_subset_wes_with_a_fraction_samples_the_exome_reads(tmp_path, library):
    sample = _exome_sample(tmp_path)
    out = tmp_path / "out"
    run_wgsextract(
        "extract",
        "bam-subset",
        "--input",
        sample,
        "--outdir",
        str(out),
        "--wes",
        "--fraction",
        "0.5",
    )
    kept = _names(out / "exome_WES_subset.bam")
    assert kept < {f"on{i}" for i in range(ON_TARGET)} and kept


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        ([], "--fraction or --wes is required"),
        (["--fraction", "0"], "above 0 and at most 1"),
        (["--wes", "--region", "chr1"], "takes no --region or --gene"),
    ],
)
def test_bam_subset_needs_a_fraction_or_the_exome(tmp_path, argv, message):
    with pytest.raises(UsageError, match=message):
        run_wgsextract("extract", "bam-subset", "--input", str(tmp_path), *argv)


@needs_tools("samtools")
def test_wes_coverage_reports_depth_per_exome_target(tmp_path, library):
    sample = _exome_sample(tmp_path)
    result = api.info.calculate_coverage(
        api.CalculateCoverageParams(input=Path(sample), wes=True, outdir=tmp_path / "o")
    )
    table = tmp_path / "o" / "exome.bam_WES_target_coverage.tsv"
    rows = {
        r["Name"]: r
        for r in csv.DictReader(
            (
                line
                for line in table.read_text(encoding="utf-8").splitlines()
                if not line.startswith("#")
            ),
            delimiter="\t",
        )
    }
    assert set(rows) == {"EX1", "EX2", "EXM"}
    assert float(rows["EX1"]["Mean depth"]) > 10
    assert rows["EX2"]["Low"] in ("1", "true", "True")
    assert result.metrics["targets"] == 3
    assert str(library / "xgen_plus_spikein.GRCh38.bed") in {
        i.path for i in result.inputs
    }


def test_wes_coverage_excludes_by_and_bins(tmp_path):
    with pytest.raises(UsageError, match="--wes can't be combined with --by"):
        api.CalculateCoverageParams(input=tmp_path, wes=True, by=tmp_path)
    with pytest.raises(UsageError, match="--wes can't be combined with --bins"):
        api.CalculateCoverageParams(input=tmp_path, wes=True, bins=True)


@needs_tools("samtools")
def test_a_shallow_genome_deep_on_its_exome_is_tagged_wes(tmp_path, library):
    sample = _exome_sample(tmp_path)
    header = run_command(["samtools", "view", "-H", sample], capture_output=True)
    data = {"metrics": {"ard_mapped": 0.01}, "avg_read_len": 100}
    assert screen_sequencing(data, sample, header.stdout, None, str(tmp_path))
    assert data["sequencing_type"] == "WES"
    assert data["metrics"]["ard_wes"] > 10
    # Measured once: a cached tag is kept.
    assert not screen_sequencing(data, sample, header.stdout, None, str(tmp_path))


def test_a_deep_genome_is_wgs_without_measuring(tmp_path, monkeypatch):
    def unexpected(*_args, **_kwargs):
        raise AssertionError("a deep genome isn't screened")

    monkeypatch.setattr(
        "wgsextract_cli.commands.info.sequencing.screen_wes", unexpected
    )
    data = {"metrics": {"ard_mapped": 31.0}}
    assert screen_sequencing(data, "x.bam", "", None, str(tmp_path))
    assert data["sequencing_type"] == "WGS"


def test_wes_screen_without_a_library_bed_leaves_the_type_unknown(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(wes_regions, "find_wes_bed", _no_bed)
    assert wes_regions.screen_wes("x.bam", {"chr1": HG38_CHR1}, 1.0, tmp_path) is None


def _no_bed(*_args):
    raise UsageError("no BED")


def test_t2t_reference_is_the_librarys_chm13(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    monkeypatch.setattr(
        _extract_yfull, "resolve_reference_library", lambda *_: str(lib)
    )
    with pytest.raises(UsageError, match="ref library --install T2Tv20"):
        _extract_yfull.t2t_reference(None)
    fasta = lib / "genomes" / "chm13v2.0.fa.gz"
    fasta.parent.mkdir(parents=True)
    fasta.write_bytes(b"")
    assert _extract_yfull.t2t_reference(None) == str(fasta)


def test_t2t_takes_no_y_scope(tmp_path):
    with pytest.raises(UsageError, match="takes no --y-scope"):
        api.extract.YMtExtractParams(input=tmp_path, t2t=True, y_scope="associated")


@needs_tools("samtools")
def test_t2t_input_has_its_y_and_mt_extracted_without_realigning(tmp_path):
    # No T2T reference is installed here, so realigning would fail the command.
    header = [f"@SQ\tSN:{n}\tLN:{length}" for n, length in T2T_CONTIGS.items()]
    reads = [
        f"{c}_r\t0\t{c}\t101\t60\t10M\t*\t0\t0\tAAAAAAAAAA\tIIIIIIIIII"
        for c in T2T_CONTIGS
    ]
    sample = sam_to_bam(header + reads, tmp_path / "t2t.bam")
    run_wgsextract("sample", "set", "--input", sample, "--sex", "Male")
    run_wgsextract(
        "extract", "y-mt-extract", "--input", sample, "--outdir", str(tmp_path), "--t2t"
    )
    assert _names(tmp_path / "t2t_Y_MT_T2T.bam") == {"chrY_r", "chrM_r"}


@needs_tools("bwa", "samtools")
def test_other_builds_y_and_mt_reads_are_realigned_to_t2t(tmp_path, monkeypatch):
    rng = random.Random(3)
    seqs = {c: "".join(rng.choice("ACGT") for _ in range(3000)) for c in CONTIGS}
    target = write_fasta(tmp_path / "t2t" / "chm13v2.0.fa", seqs)
    monkeypatch.setattr(_extract_yfull, "t2t_reference", lambda _ref: str(target))
    # The source names its contigs differently and has a Y-associated contig.
    lines = ["@HD\tVN:1.6\tSO:unsorted"] + [
        f"@SQ\tSN:{OLD[c]}\tLN:3000" for c in CONTIGS
    ]
    for contig in CONTIGS:
        genome = seqs[contig]
        for i, start in enumerate(range(100, 2500, 200)):
            mate = start + 200
            name = f"{contig}_{i}"
            lines += [
                f"{name}\t99\t{OLD[contig]}\t{start + 1}\t60\t100M\t=\t{mate + 1}\t300\t"
                f"{genome[start : start + 100]}\t{'I' * 100}",
                f"{name}\t147\t{OLD[contig]}\t{mate + 1}\t60\t100M\t=\t{start + 1}\t-300\t"
                f"{genome[mate : mate + 100]}\t{'I' * 100}",
            ]
    (tmp_path / "src").mkdir()
    sample = sam_to_bam(lines, tmp_path / "src" / "old.bam")
    run_wgsextract("sample", "set", "--input", sample, "--sex", "Male")
    out = tmp_path / "out"
    run_wgsextract(
        "extract",
        "y-mt-extract",
        "--input",
        sample,
        "--outdir",
        str(out),
        "--t2t",
        "--threads",
        "2",
    )
    final = out / "old_Y_MT_T2T.bam"
    contigs = {
        line.split("\t")[2]
        for line in run_command(
            ["samtools", "view", str(final)], capture_output=True
        ).stdout.splitlines()
    }
    assert contigs == {"chrY", "chrM"}
    assert {n.split("_")[0] for n in _names(final)} == {"chrY", "chrM"}
    assert Path(f"{final}.bai").is_file()
    # Only the final BAM and its index are left.
    assert sorted(p.name for p in out.iterdir() if not p.name.startswith(".")) == [
        "old_Y_MT_T2T.bam",
        "old_Y_MT_T2T.bam.bai",
    ]


CONTIGS = ("chr1", "chrY", "chrM")
OLD = {"chr1": "1", "chrY": "Y", "chrM": "MT"}


def test_an_exome_is_reported_as_wes_not_low_coverage():
    from wgsextract_cli.commands.info._reporting import _record_info
    from wgsextract_cli.commands.info.render import render_info
    from wgsextract_cli.core.results import CommandResult, collecting

    data = {
        "avg_read_len": 150,
        "gender": "Male",
        "sequencing_type": "WES",
        "metrics": {"ard_mapped": 2.4, "ard_wes": 121.3},
    }
    text = render_info(data, detailed=True)
    assert "WES (exome; 121 x over the exome regions)" in text
    assert "ARD (WES)" in text
    collected = CommandResult(command="info")
    with collecting(collected):
        _record_info(data, "exome.bam")
    codes = [w.code for w in collected.warnings]
    assert "wes_alignment" in codes and "low_coverage" not in codes
    assert collected.metrics["sequencing_type"] == "WES"
    assert collected.metrics["ard_wes"] == 121.3

    shallow = {"avg_read_len": 150, "gender": "Male", "metrics": {"ard_mapped": 2.4}}
    collected = CommandResult(command="info")
    with collecting(collected):
        _record_info(shallow, "lowpass.bam")
    assert [w.code for w in collected.warnings] == ["low_coverage"]


@needs_tools("bwa", "samtools", "bgzip")
def test_2188_yfull_t2t_preflight_requires_t2t_reference_and_offers_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """YFull T2T preflight refuses to silently use another build and offers T2Tv20 download."""
    from tests.server_helpers import _serve
    from tests.test_server_contracts import validate
    from wgsextract_cli.core.ref_library.assets import reference_dict_path

    ref_lib = tmp_path / "refs"
    genomes = ref_lib / "genomes"
    genomes.mkdir(parents=True)
    # Install a GRCh38 FASTA to prove preflight does not silently accept another build.
    other_fasta = genomes / "hs38.fa"
    other_fasta.write_text(">chr1\n" + "A" * 100 + "\n", encoding="utf-8")
    monkeypatch.setattr(
        "wgsextract_cli.server.reference_probe.resolve_reference_library",
        lambda _ref=None: str(ref_lib),
    )
    monkeypatch.setattr(
        _extract_yfull,
        "resolve_reference_library",
        lambda _ref=None: str(ref_lib),
    )

    grch38_bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248956422",
            "@SQ\tSN:chrY\tLN:57227415",
            "@SQ\tSN:chrM\tLN:16569",
        ],
        tmp_path / "sample_hg38.bam",
    )
    t2t_bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248387328",
            "@SQ\tSN:chrY\tLN:62460029",
            "@SQ\tSN:chrM\tLN:16569",
        ],
        tmp_path / "sample_t2t.bam",
    )

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # GRCh38 BAM with t2t=True and no T2T installed -> blocked with T2Tv20 download repair.
        status, report = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(grch38_bam),
                    "ref": str(other_fasta),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not report["ready"], report
        validate(report, "Estimate")
        errors = [
            d for d in report["diagnostics"] if d["code"] == "reference_unconfirmed"
        ]
        assert len(errors) == 1
        assert errors[0]["severity"] == "error"
        assert errors[0]["repair"] == {
            "op": "ref/library",
            "path": str(grch38_bam),
            "params": {"install": "T2Tv20"},
            "requires_consent": True,
        }

        # Already-T2T BAM with t2t=True does not require T2T FASTA to realign.
        status, t2t_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(t2t_bam),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and t2t_report["ready"], t2t_report

        # Installing T2T CHM13 v2.0 with .fai/.gzi but no .dict blocks preflight.
        plain_t2t = tmp_path / "chm13v2.0.fa"
        plain_t2t.write_text(">chrY\n" + "A" * 100 + "\n", encoding="utf-8")
        t2t_gz = genomes / "chm13v2.0.fa.gz"
        with t2t_gz.open("wb") as out_fh:
            run_command(["bgzip", "-c", str(plain_t2t)], stdout=out_fh)
        run_command(["samtools", "faidx", str(t2t_gz)])
        status, missing_dict_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(grch38_bam),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not missing_dict_report["ready"], missing_dict_report
        assert any(
            d["code"] == "reference_metadata_unavailable"
            and "chm13v2.0.dict" in d["message"]
            for d in missing_dict_report["diagnostics"]
        ), missing_dict_report

        # Adding the sequence dictionary makes GRCh38 BAM preflight ready.
        Path(reference_dict_path(t2t_gz)).write_text(
            "@HD\tVN:1.6\n@SQ\tSN:chrY\tLN:100\n", encoding="utf-8"
        )
        status, ready_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(grch38_bam),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and ready_report["ready"], ready_report


@needs_tools("bwa", "samtools", "bgzip")
def test_2188_yfull_t2t_custom_ref_library_dir_shared_between_preflight_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When T2T is only in a reference-library dir passed via ref, preflight and execution both find it."""
    from tests.server_helpers import _serve
    from wgsextract_cli.core.ref_library.assets import reference_dict_path

    default_lib = tmp_path / "default_lib"
    (default_lib / "genomes").mkdir(parents=True)
    monkeypatch.setattr(
        "wgsextract_cli.server.reference_probe.resolve_reference_library",
        lambda _ref=None: str(default_lib),
    )
    monkeypatch.setattr(
        _extract_yfull,
        "resolve_reference_library",
        lambda _ref=None: str(default_lib),
    )

    custom_lib = tmp_path / "custom_lib"
    custom_genomes = custom_lib / "genomes"
    custom_genomes.mkdir(parents=True)

    rng = random.Random(7)
    seqs = {c: "".join(rng.choice("ACGT") for _ in range(3000)) for c in CONTIGS}
    # Put a matching source FASTA in custom_lib so base_args() resolves custom_lib
    # to that file (not the directory) for base.ref.
    source_fasta = write_fasta(
        custom_genomes / "source.fa", {OLD[c]: seqs[c] for c in CONTIGS}
    )
    run_command(["samtools", "faidx", str(source_fasta)])
    run_command(
        ["samtools", "dict", str(source_fasta), "-o", reference_dict_path(source_fasta)]
    )

    # Put T2T CHM13 v2.0 only in custom_lib (never in default_lib).
    plain_t2t = write_fasta(tmp_path / "chm13v2.0.fa", seqs)
    t2t_gz = custom_genomes / "chm13v2.0.fa.gz"
    with t2t_gz.open("wb") as out_fh:
        run_command(["bgzip", "-c", str(plain_t2t)], stdout=out_fh)
    run_command(["samtools", "faidx", str(t2t_gz)])
    run_command(["samtools", "dict", str(t2t_gz), "-o", reference_dict_path(t2t_gz)])

    lines = ["@HD\tVN:1.6\tSO:coordinate"] + [
        f"@SQ\tSN:{OLD[c]}\tLN:3000" for c in CONTIGS
    ]
    for contig in CONTIGS:
        genome = seqs[contig]
        for i, start in enumerate(range(100, 1500, 300)):
            mate = start + 200
            name = f"{contig}_{i}"
            lines += [
                f"{name}\t99\t{OLD[contig]}\t{start + 1}\t60\t100M\t=\t{mate + 1}\t300\t"
                f"{genome[start : start + 100]}\t{'I' * 100}",
                f"{name}\t147\t{OLD[contig]}\t{mate + 1}\t60\t100M\t=\t{start + 1}\t-300\t"
                f"{genome[mate : mate + 100]}\t{'I' * 100}",
            ]
    (tmp_path / "src").mkdir()
    sample = sam_to_bam(lines, tmp_path / "src" / "old.bam")
    run_wgsextract("sample", "set", "--input", sample, "--sex", "Male")

    # Confirm base_args() resolves custom_lib to source.fa (a file, not the library dir).
    from wgsextract_cli.commands._extract_helpers import base_args

    resolved = base_args(
        sample,
        ref=custom_lib,
        outdir=tmp_path / "out_check",
        threads=2,
        memory=None,
    )
    assert resolved.ref == str(source_fasta)

    # Preflight fails without --ref (default_lib has no T2T) and passes with --ref custom_lib.
    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, without_ref = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {"input": str(sample), "outdir": str(tmp_path), "t2t": True},
            },
        )
        assert status == 200 and not without_ref["ready"], without_ref

        status, with_ref = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(sample),
                    "ref": str(custom_lib),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and with_ref["ready"], with_ref

    # Execution with --ref custom_lib succeeds even though base_args() resolves base.ref to source.fa.
    out = tmp_path / "out_with_source"
    run_wgsextract(
        "extract",
        "y-mt-extract",
        "--input",
        sample,
        "--ref",
        str(custom_lib),
        "--outdir",
        str(out),
        "--t2t",
        "--threads",
        "2",
    )
    final = out / "old_Y_MT_T2T.bam"
    assert final.is_file()
    assert {n.split("_")[0] for n in _names(final)} == {"chrY", "chrM"}

    # Also succeeds when custom_lib has no matching source FASTA (so base_args() clears base.ref to None).
    for sidecar in custom_genomes.glob("source.*"):
        sidecar.unlink()
    out_only_t2t = tmp_path / "out_only_t2t"
    run_wgsextract(
        "extract",
        "y-mt-extract",
        "--input",
        sample,
        "--ref",
        str(custom_lib),
        "--outdir",
        str(out_only_t2t),
        "--t2t",
        "--threads",
        "2",
    )
    assert (out_only_t2t / "old_Y_MT_T2T.bam").is_file()


@needs_tools("samtools", "bgzip")
def test_2188_yfull_t2t_preflight_blocks_plain_gzip_and_unreadable_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plain-gzip or unreadable chm13v2.0.fa.gz blocks YFull T2T preflight instead of passing."""
    from tests.server_helpers import _serve
    from tests.test_server_contracts import validate
    from wgsextract_cli.core.errors import WGSExtractError
    from wgsextract_cli.core.ref_library.assets import reference_dict_path

    ref_lib = tmp_path / "refs"
    genomes = ref_lib / "genomes"
    genomes.mkdir(parents=True)
    monkeypatch.setattr(
        "wgsextract_cli.server.reference_probe.resolve_reference_library",
        lambda _ref=None: str(ref_lib),
    )
    monkeypatch.setattr(
        _extract_yfull,
        "resolve_reference_library",
        lambda _ref=None: str(ref_lib),
    )

    grch38_bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248956422",
            "@SQ\tSN:chrY\tLN:57227415",
            "@SQ\tSN:chrM\tLN:16569",
        ],
        tmp_path / "sample_hg38.bam",
    )
    # Ordinary gzip (not BGZF), unindexed: fasta_sidecars() returns ().
    t2t_gz = genomes / "chm13v2.0.fa.gz"
    t2t_gz.write_bytes(gzip.compress(b">chrY\n" + b"A" * 100 + b"\n"))

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, plain_gz_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(grch38_bam),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not plain_gz_report["ready"], plain_gz_report
        validate(plain_gz_report, "Estimate")
        errors = [
            d
            for d in plain_gz_report["diagnostics"]
            if d["code"] == "reference_metadata_unavailable"
        ]
        assert len(errors) == 1
        assert errors[0]["severity"] == "error"
        assert errors[0]["path"] == str(t2t_gz)
        assert "BGZF" in errors[0]["message"]
        assert "repair" not in errors[0] and "repair_op" not in errors[0]

        # Valid BGZF + sidecars, but compression inspection fails (e.g. unreadable).
        plain_t2t = tmp_path / "chm13v2.0.fa"
        plain_t2t.write_text(">chrY\n" + "A" * 100 + "\n", encoding="utf-8")
        with t2t_gz.open("wb") as out_fh:
            run_command(["bgzip", "-c", str(plain_t2t)], stdout=out_fh)
        run_command(["samtools", "faidx", str(t2t_gz)])
        Path(reference_dict_path(t2t_gz)).write_text(
            "@HD\tVN:1.6\n@SQ\tSN:chrY\tLN:100\n", encoding="utf-8"
        )

        def _unreadable(_path: str) -> bool:
            raise WGSExtractError("permission denied")

        monkeypatch.setattr(
            "wgsextract_cli.server.repair_hints.is_bgzf",
            _unreadable,
        )
        status, unreadable_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(grch38_bam),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not unreadable_report["ready"], unreadable_report
        validate(unreadable_report, "Estimate")
        unreadable_errors = [
            d
            for d in unreadable_report["diagnostics"]
            if d["code"] == "reference_metadata_unavailable"
        ]
        assert len(unreadable_errors) == 1
        assert unreadable_errors[0]["severity"] == "error"
        assert unreadable_errors[0]["path"] == str(t2t_gz)
        assert "repair" not in unreadable_errors[0]


@needs_tools("bwa", "samtools", "bgzip")
def test_2188_yfull_t2t_tilde_ref_library_expanded_in_preflight_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--ref '~/custom_lib' expands '~' before permission and directory checks in preflight and execution."""
    from tests.server_helpers import _serve
    from wgsextract_cli.core.ref_library.assets import reference_dict_path
    from wgsextract_cli.server.operations import PathGuard
    from wgsextract_cli.server.reference_probe import t2t_diagnostics

    for env_var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(env_var, str(tmp_path))

    default_lib = tmp_path / "default_lib"
    (default_lib / "genomes").mkdir(parents=True)
    monkeypatch.setattr(
        "wgsextract_cli.server.reference_probe.resolve_reference_library",
        lambda _ref=None: str(default_lib),
    )
    monkeypatch.setattr(
        _extract_yfull,
        "resolve_reference_library",
        lambda _ref=None: str(default_lib),
    )

    custom_lib = tmp_path / "custom_lib"
    custom_genomes = custom_lib / "genomes"
    custom_genomes.mkdir(parents=True)

    rng = random.Random(11)
    seqs = {c: "".join(rng.choice("ACGT") for _ in range(3000)) for c in CONTIGS}
    source_fasta = write_fasta(
        custom_genomes / "source.fa", {OLD[c]: seqs[c] for c in CONTIGS}
    )
    run_command(["samtools", "faidx", str(source_fasta)])
    run_command(
        ["samtools", "dict", str(source_fasta), "-o", reference_dict_path(source_fasta)]
    )

    plain_t2t = write_fasta(tmp_path / "chm13v2.0.fa", seqs)
    t2t_gz = custom_genomes / "chm13v2.0.fa.gz"
    with t2t_gz.open("wb") as out_fh:
        run_command(["bgzip", "-c", str(plain_t2t)], stdout=out_fh)
    run_command(["samtools", "faidx", str(t2t_gz)])
    run_command(["samtools", "dict", str(t2t_gz), "-o", reference_dict_path(t2t_gz)])

    lines = ["@HD\tVN:1.6\tSO:coordinate"] + [
        f"@SQ\tSN:{OLD[c]}\tLN:3000" for c in CONTIGS
    ]
    for contig in CONTIGS:
        genome = seqs[contig]
        for i, start in enumerate(range(100, 1500, 300)):
            mate = start + 200
            name = f"{contig}_{i}"
            lines += [
                f"{name}\t99\t{OLD[contig]}\t{start + 1}\t60\t100M\t=\t{mate + 1}\t300\t"
                f"{genome[start : start + 100]}\t{'I' * 100}",
                f"{name}\t147\t{OLD[contig]}\t{mate + 1}\t60\t100M\t=\t{start + 1}\t-300\t"
                f"{genome[mate : mate + 100]}\t{'I' * 100}",
            ]
    (tmp_path / "src").mkdir()
    sample = sam_to_bam(lines, tmp_path / "src" / "old.bam")
    run_wgsextract("sample", "set", "--input", sample, "--sex", "Male")

    # Direct shared lookup and preflight diagnostics with unexpanded '~' path.
    assert _extract_yfull.find_t2t_reference(Path("~/custom_lib")) == t2t_gz
    assert _extract_yfull.t2t_reference("~/custom_lib") == str(t2t_gz)
    allowed_guard = PathGuard([tmp_path])
    assert (
        t2t_diagnostics(Path(sample), Path("~/custom_lib"), allowed_guard, set()) == []
    )

    # Permission check runs on the expanded path and still refuses disallowed roots.
    other_root = tmp_path / "other_root"
    other_root.mkdir()
    denied_guard = PathGuard([other_root])
    assert (
        _extract_yfull.find_t2t_reference(
            Path("~/custom_lib"), allowed=denied_guard.allows
        )
        is None
    )

    # HTTP preflight with '~/custom_lib' succeeds.
    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, report = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(sample),
                    "ref": "~/custom_lib",
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and report["ready"], report

    # CLI execution with --ref '~/custom_lib' succeeds both with and without matching source FASTA.
    out_with_source = tmp_path / "out_tilde_with_source"
    run_wgsextract(
        "extract",
        "y-mt-extract",
        "--input",
        sample,
        "--ref",
        "~/custom_lib",
        "--outdir",
        str(out_with_source),
        "--t2t",
        "--threads",
        "2",
    )
    assert (out_with_source / "old_Y_MT_T2T.bam").is_file()

    for sidecar in custom_genomes.glob("source.*"):
        sidecar.unlink()
    out_only_t2t = tmp_path / "out_tilde_only_t2t"
    run_wgsextract(
        "extract",
        "y-mt-extract",
        "--input",
        sample,
        "--ref",
        "~/custom_lib",
        "--outdir",
        str(out_only_t2t),
        "--t2t",
        "--threads",
        "2",
    )
    assert (out_only_t2t / "old_Y_MT_T2T.bam").is_file()
