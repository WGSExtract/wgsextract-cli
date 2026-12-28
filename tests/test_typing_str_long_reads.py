"""`health repeats` on Nanopore and PacBio reads (#615): real LongTR and samtools
on a small GRCh38-headed genome with the HTT CAG repeat at its build 38 coordinates."""

import gzip
import hashlib
import json
import random
import re
from importlib.resources import files
from pathlib import Path

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from tests.test_genotyping_commands import FAKE_EH, HG38, bam, fake_tools, pair
from tests.test_genotyping_commands import eh as eh
from wgsextract_cli import api
from wgsextract_cli.commands.health import long_read_repeats, repeats
from wgsextract_cli.commands.health.common import Alignment, RepeatCall
from wgsextract_cli.commands.health.repeats import THRESHOLDS
from wgsextract_cli.core.pixi_tools import pixi_env_tool
from wgsextract_cli.core.utils import UsageError

pytestmark = needs_tools("samtools", "bcftools")


@pytest.fixture(autouse=True)
def _simulate_posix_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from wgsextract_cli.api import _platform_support

    monkeypatch.setattr(_platform_support, "sys", SimpleNamespace(platform="linux"))


needs_longtr = pytest.mark.skipif(
    not pixi_env_tool("LongTR"), reason="pixi install -e longtr"
)

_RNG = random.Random(615)
FLANK = "".join(_RNG.choice("ACGT") for _ in range(12_000))
# LongTR only reads a repeat several kb from the contig's ends.
PAD, LEFT, RIGHT = FLANK[:5000], FLANK[5000:6000], FLANK[6000:7000]
TAIL = FLANK[7000:]
HTT_START, HTT_END = 3_074_876, 3_074_933  # Zero-based, end-exclusive.
GENOME = "N" * (HTT_START - 6000) + PAD + LEFT + "CAG" * 19 + RIGHT + TAIL
CONTIGS = {"chr1": 248_956_422, "chr4": len(GENOME)}
CATALOG_ROW = f"chr4\t{HTT_START + 1}\t{HTT_END}\tCAG\tHTT\n"


def _read(name: str, units: int, clip: int = 0, hard: int = 0) -> str:
    """A 2 kb read over the repeat with ``units`` CAGs; with ``clip``, its
    first ``clip`` bases (an expansion's worth) are soft-clipped at the
    repeat, as aligners do with expansions longer than they place."""
    if clip:
        seq = "CAG" * (clip // 3) + RIGHT
        cigar = (f"{hard}H" if hard else "") + f"{clip // 3 * 3}S{len(RIGHT)}M"
        return f"{name}\t0\tchr4\t{HTT_END + 1}\t60\t{cigar}\t*\t0\t0\t{seq}\t{'I' * len(seq)}"
    seq = LEFT + "CAG" * units + RIGHT
    extra = 3 * (units - 19)
    cigar = f"1057M{extra}I{len(RIGHT)}M" if extra else f"{len(seq)}M"
    return f"{name}\t0\tchr4\t{HTT_START - len(LEFT) + 1}\t60\t{cigar}\t*\t0\t0\t{seq}\t{'I' * len(seq)}"


def _sample(
    tmp_path: Path, reads: list[str], platform="ONT", ds="",
    *, contigs: dict[str, int] = CONTIGS,
) -> Path:  # fmt: skip
    header = ["@HD\tVN:1.6\tSO:unsorted"]
    header += [f"@SQ\tSN:{name}\tLN:{length}" for name, length in contigs.items()]
    header.append(
        f"@RG\tID:rg\tSM:s\tLB:s\tPL:{platform}" + (f"\tDS:{ds}" if ds else "")
    )
    reads = [f"{read}\tRG:Z:rg" for read in reads]
    (tmp_path / "in dir").mkdir(exist_ok=True)
    return Path(sam_to_bam(header + reads, tmp_path / "in dir" / "s.bam"))


@pytest.fixture
def ref(tmp_path):
    return write_fasta(tmp_path / "ref" / "ref.fa", {"chr4": GENOME})


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path / "catalog.bed"
    path.write_text(CATALOG_ROW, encoding="utf-8")
    return path


def _run(bam, ref, catalog, outdir, **extra):
    return api.health.repeats(
        api.HealthRepeatsParams(
            input=bam, ref=ref, catalog=catalog, outdir=outdir, sex="female",
            threads=2, **extra,
        )
    )  # fmt: skip


def _summary(outdir: Path) -> dict[str, list[str]]:
    lines = (outdir / "s.str.tsv").read_text(encoding="utf-8").splitlines()
    return {row[0]: row for row in (line.split("\t") for line in lines[1:])}


@needs_longtr
def test_nanopore_reads_go_to_longtr_and_an_expanded_htt_is_pathogenic(
    tmp_path, ref, catalog
):
    reads = [_read(f"n{i}", 20) for i in range(15)]
    reads += [_read(f"e{i}", 45) for i in range(15)]
    out = tmp_path / "out dir"
    result = _run(_sample(tmp_path, reads), ref, catalog, out)

    row = _summary(out)["HTT"]
    assert (row[4], row[5], row[8]) == ("20/45", "-", "pathogenic")
    assert result.metrics["repeat_caller"] == "longtr"
    assert result.metrics["flagged_repeats"] == 1
    assert [w.code for w in result.warnings] == ["repeat_outside_normal_range"]
    roles = {Path(o.path).name: o.role for o in result.outputs}
    assert roles["s.str.vcf.gz"] == "repeat_calls"
    assert roles["s.str.tsv"] == "repeat_summary"


@needs_longtr
def test_1286_real_longtr_sizes_only_the_requested_repeat(tmp_path, ref, catalog):
    catalog.write_text(
        CATALOG_ROW + "chr4\t3075001\t3075060\tCTG\tATXN2\n", encoding="utf-8"
    )
    reads = [_read(f"n{i}", 20) for i in range(15)]
    reads += [_read(f"e{i}", 45) for i in range(15)]
    result = _run(_sample(tmp_path, reads), ref, catalog, tmp_path / "out", loci="HTT")

    [row] = result.details["repeat_calls"]
    assert (row["locus"], row["allele_1"], row["allele_2"]) == ("HTT", 20, 45)
    [vcf] = [o.path for o in result.outputs if o.role == "repeat_calls"]
    with gzip.open(vcf, "rt", encoding="utf-8") as stream:
        assert [line.split("\t")[2] for line in stream if not line.startswith("#")] == [
            "HTT"
        ]


@needs_longtr
@pytest.mark.parametrize(("sex", "copies"), [("male", 1), ("female", 2)])
def test_1888_longtr_genotypes_the_same_portable_x_locus(tmp_path, sex, copies):
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps([{
        "LocusId": "x_repeat", "ReferenceRegion": f"chrX:{HTT_START}-{HTT_END}",
        "LocusStructure": "(CAG)*", "VariantType": "Repeat",
    }]), encoding="utf-8")  # fmt: skip
    ref = write_fasta(tmp_path / "ref" / "ref.fa", {"X": GENOME})
    bam = _sample(
        tmp_path,
        [_read(f"n{i}", 20).replace("\tchr4\t", "\tX\t") for i in range(15)],
        contigs={"1": CONTIGS["chr1"], "X": len(GENOME)},
    )
    result = api.health.repeats(
        api.HealthRepeatsParams(
            input=bam, ref=ref, catalog=catalog, outdir=tmp_path / "out",
            sex=sex, threads=1,
        )
    )  # fmt: skip

    [row] = result.details["repeat_calls"]
    assert (row["locus"], row["region"]) == ("x_repeat", f"X:{HTT_START}-{HTT_END}")
    assert row["genotype"] == "/".join(["20"] * copies)
    assert result.metrics["x_copies"] == copies


def test_1888_compound_catalog_cannot_be_flattened_silently(tmp_path, ref):
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps([{
        "LocusId": "compound", "ReferenceRegion": ["chr4:6000-6060", "chr4:6060-6075"],
        "LocusStructure": "(CAG)*(CCG)*", "VariantType": ["Repeat", "Repeat"],
    }]), encoding="utf-8")  # fmt: skip
    bam = _sample(tmp_path, [_read("r", 20)])

    with pytest.raises(api.CommandFailed, match=r"compound.*cannot convert"):
        _run(bam, ref, catalog, tmp_path / "out")


@pytest.mark.parametrize(
    ("catalog_format", "chrom", "sex", "declared_copies", "copies"),
    [
        ("object", "chrX", "male", None, 1),
        ("json", "X", "female", None, 2),
        ("bed", "X", None, 1, 1),
    ],
)
def test_1888_portable_catalog_reaches_expansionhunter(
    tmp_path, eh, monkeypatch, catalog_format, chrom, sex, declared_copies, copies
):
    source = {
        "LocusId": "my_repeat",
        "ReferenceRegion": "chrX:1000-1060",
        "LocusStructure": "(CAG)*",
        "VariantType": "Repeat",
    }
    catalog = tmp_path / ("catalog.bed" if catalog_format == "bed" else "catalog.json")
    text = {
        "json": json.dumps([source]),
        "object": json.dumps(source),
        "bed": "chrX\t1001\t1060\tCAG\tmy_repeat\n",
    }[catalog_format]
    catalog.write_text(text, encoding="utf-8")
    received = tmp_path / "received.json"
    fake_tools(
        monkeypatch, tmp_path,
        {"ExpansionHunter": FAKE_EH.format(fail=False, result=str(eh.result)) + f"""
pathlib.Path({str(received)!r}).write_bytes(pathlib.Path(opt("--variant-catalog")).read_bytes())
"""},
    )  # fmt: skip
    sample = bam(
        tmp_path / "s.bam",
        pair("p", chrom, 1000),
        contigs={chrom: HG38["chrX"], "1" if chrom == "X" else "chr1": HG38["chr1"]},
    )
    result = api.health.repeats(
        api.HealthRepeatsParams(
            input=Path(sample), ref=eh.ref, catalog=catalog, loci="my_repeat",
            outdir=tmp_path / "out", threads=1, sex=sex, x_copies=declared_copies,
        )
    )  # fmt: skip

    assert catalog.read_text(encoding="utf-8") == text
    expected = {**source, "ReferenceRegion": f"{chrom}:1000-1060"}
    assert json.loads(received.read_text(encoding="utf-8")) == (
        expected if catalog_format == "object" else [expected]
    )
    assert result.metrics["x_copies"] == copies
    assert result.metrics["declared_x_copies"] == declared_copies
    assert result.metrics["effective_sex"] == (sex or "unknown")


@pytest.mark.parametrize("caller", ["expansionhunter", "strkit"])
def test_issue_3151_verified_motifs_reach_caller_in_reference_phase_and_strand(
    tmp_path, eh, monkeypatch, caller
):
    catalog = tmp_path / "custom.json"
    rows = [
        {"LocusId": "myHTT", "ReferenceRegion": "chr4:3074876-3074933",
         "LocusStructure": "(AGC)*", "VariantType": "Repeat"},
        {"LocusId": "myRFC1", "ReferenceRegion": "chr4:39348424-39348479",
         "LocusStructure": "(AAGGG)*", "VariantType": "Repeat"},
        {"LocusId": "myPHOX2B", "ReferenceRegion": "chr4:41745972-41746032",
         "LocusStructure": "(GCG)*", "VariantType": "Repeat"},
        {"LocusId": "myFXN", "ReferenceRegion": "chr9:69037286-69037304",
         "LocusStructure": "(TTC)*", "VariantType": "Repeat"},
        {"LocusId": "HTT", "ReferenceRegion": "chr1:3074876-3074933",
         "LocusStructure": "(AGC)*", "VariantType": "Repeat"},
    ]  # fmt: skip
    catalog.write_text(json.dumps(rows), encoding="utf-8")
    received = tmp_path / "received"
    tool, option = (
        ("ExpansionHunter", "--variant-catalog")
        if caller == "expansionhunter"
        else ("strkit", "--loci")
    )
    script = f"""
pathlib.Path({str(received)!r}).write_bytes(pathlib.Path(opt({option!r})).read_bytes())
if "--output-prefix" in sys.argv:
    prefix = opt("--output-prefix")
    report, vcf = prefix + ".json", prefix + ".vcf"
else:
    report, vcf = opt("--json"), opt("--vcf")
pathlib.Path(report).write_text("{{}}")
pathlib.Path(vcf).write_text("##fileformat=VCFv4.2\\n")
"""
    fake_tools(monkeypatch, tmp_path, {tool: script})
    sample = bam(
        tmp_path / "s.bam",
        pair("p", "chr1", 1000),
        contigs={**HG38, "chr4": 190214555, "chr9": 138394717},
    )
    result = _run(Path(sample), eh.ref, catalog, tmp_path / "out", caller=caller)
    assert json.loads(catalog.read_text(encoding="utf-8")) == rows
    text = received.read_text(encoding="utf-8")
    if caller == "expansionhunter":
        assert [row["LocusStructure"] for row in json.loads(text)] == [
            "(CAG)*",
            "(AAGGG)*",
            "(GCN)*",
            "(GAA)*",
            "(AGC)*",
        ]
    else:
        assert text.splitlines() == [
            "chr4\t3074876\t3074933\tID=myHTT;MOTIF=CAG",
            "chr4\t39348424\t39348479\tID=myRFC1;MOTIF=AAGGG",
            "chr4\t41745972\t41746032\tID=myPHOX2B;MOTIF=GCG",
            "chr9\t69037286\t69037304\tID=myFXN;MOTIF=GAA",
            "chr1\t3074876\t3074933\tID=HTT;MOTIF=AGC",
        ]
    assert result.metrics["unclassified_repeats"] == 0  # Exclude unsized repeats.


@pytest.mark.parametrize("source", ["json", "longtr", "native_strkit"])
def test_1888_strkit_gets_sorted_catalog_and_independent_x_ploidy(
    tmp_path, eh, monkeypatch, source
):
    catalog = tmp_path / "catalog"
    if source == "json":
        catalog.write_text(json.dumps([
            {
                "LocusId": name, "ReferenceRegion": [f"chrX:{start}-{start + 60}"],
                "LocusStructure": "(CAG)*", "VariantType": ["Repeat"],
            }
            for name, start in [("later", 1200), ("earlier", 1000)]
        ]), encoding="utf-8")  # fmt: skip
        expected = (
            "chrX\t1000\t1060\tID=earlier;MOTIF=CAG\n"
            "chrX\t1200\t1260\tID=later;MOTIF=CAG\n"
        )
    elif source == "longtr":
        catalog.write_text("chrX\t1001\t1060\tCAG\n", encoding="utf-8")
        expected = "chrX\t1000\t1060\tID=chrX:1000-1060;MOTIF=CAG\n"
    else:
        expected = "chrX\t1000\t1060\t.\t0\tCAG\nchrX\t1200\t1260\tCAG\tCCG\n"
        catalog.write_text(expected, encoding="utf-8")
    received = tmp_path / "received.bed"
    fake_tools(
        monkeypatch,
        tmp_path,
        {"strkit": f"""
pathlib.Path({str(received)!r}).write_bytes(pathlib.Path(opt("--loci")).read_bytes())
ploidy = json.loads(pathlib.Path(opt("--sex-chr")).read_text())
pathlib.Path(opt("--json")).write_text(json.dumps({{"ploidy": ploidy, "results": []}}))
pathlib.Path(opt("--vcf")).write_text("##fileformat=VCFv4.2\\n")
"""},
    )  # fmt: skip
    sample = bam(tmp_path / "s.bam", pair("p", "chrX", 1000))
    result = api.health.repeats(
        api.HealthRepeatsParams(
            input=Path(sample), ref=eh.ref, catalog=catalog, caller="strkit",
            outdir=tmp_path / "out", threads=1, sex="male", x_copies=2,
            catalog_format="longtr" if source == "longtr" else None,
        )
    )  # fmt: skip

    assert received.read_text(encoding="utf-8") == expected
    [report] = [o.path for o in result.outputs if o.role == "strkit_report"]
    ploidy = json.loads(Path(report).read_text(encoding="utf-8"))["ploidy"]["overrides"]
    assert (ploidy["(chr)?X"], ploidy["(chr)?Y"]) == (2, 1)


def test_strkit_ploidy_matches_accession_contigs(tmp_path, monkeypatch):
    x, y = "NC_000023.11", "NC_000024.10"
    aln = Alignment(
        "s.bam",
        {x: 156040895, y: 57227415},
        "hg38",
        False,
        None,
        "s",
        str(tmp_path),
        "1",
    )
    fake_tools(
        monkeypatch,
        tmp_path,
        {
            "strkit": 'pathlib.Path(opt("--json")).write_bytes(pathlib.Path(opt("--sex-chr")).read_bytes())'
        },
    )
    rows = long_read_repeats.catalog_rows(aln, "strkit")
    _, report = long_read_repeats.run_strkit(
        aln, "ref.fa", rows, "male", str(tmp_path / "s"), None, x_copies=1
    )
    config = json.loads(Path(report).read_text(encoding="utf-8"))
    for chrom in (x, y):
        assert any(
            re.fullmatch(pattern, chrom) and copies == 1
            for pattern, copies in config["overrides"].items()
        )


def test_1888_strkit_refuses_to_replace_its_input_catalog(tmp_path, ref):
    catalog = tmp_path / "s.str.strkit.json"
    text = json.dumps([{
        "LocusId": "my_repeat", "ReferenceRegion": "chr4:6000-6060",
        "LocusStructure": "(CAG)*", "VariantType": "Repeat",
    }])  # fmt: skip
    catalog.write_text(text, encoding="utf-8")
    sample = _sample(tmp_path, [_read("r", 20)])

    with pytest.raises(api.CommandFailed, match="overwrite.*input file"):
        _run(sample, ref, catalog, tmp_path, caller="strkit")
    assert catalog.read_text(encoding="utf-8") == text


@needs_longtr
def test_reads_clipped_at_a_repeat_flag_an_expansion_longtr_cannot_size(
    tmp_path, ref, catalog
):
    """#615: PacBio PureTarget DMPK/FMR1/FXN expansions of 1-3 kb were
    soft-clipped by the aligner and called normal or not at all."""
    reads = [_read(f"n{i}", 20) for i in range(15)]
    reads += [_read(f"c{i}", 0, clip=900) for i in range(10)]
    out = tmp_path / "out"
    result = _run(_sample(tmp_path, reads, platform="PACBIO"), ref, catalog, out)

    status = _summary(out)["HTT"][8]
    assert status.startswith("normal (10 reads clipped at the repeat")
    assert [w.details["locus"] for w in result.warnings] == ["HTT"]


# LongTR's HG002 ONT DMPK record (out/615/full/longtr), ALLREADS shortened.
HG002_DMPK = (
    "chr19\t45770205\tDMPK\t" + "CAG" * 20 + "CATT\t" + "CAG" * 11 + "CATT,"
    + "CAG" * 11 + "CAATTCCCTTGCAGCCCCGTCGGGATG\t.\t.\tSTART=45770205;"
    "END=45770264;MOTIF=CAG;PERIOD=3;DP=28\tGT:GB:DP:ALLREADS:MALLREADS\t"
    "1|2:-27|-4:28:-27|20;-4|1:-27|27;-4|1\n"
)  # fmt: skip


def test_longtr_one_read_alleles_are_low_support(tmp_path):
    """#643 review: LongTR called HG002's DMPK 11/19 (truth 11/11), the 19
    from one read of 28."""
    vcf = tmp_path / "dmpk.vcf.gz"
    with gzip.open(vcf, "wt", encoding="utf-8") as f:
        f.write("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG002\n")
        f.write(HG002_DMPK)
    [call] = long_read_repeats.parse_longtr(str(vcf))
    assert (call.alleles, call.allele_reads) == ((11, 19), (27, 1))
    summary = tmp_path / "s.tsv"
    repeats.write_summary(str(summary), [call])
    row = summary.read_text(encoding="utf-8").splitlines()[1].split("\t")
    assert (row[8], row[10]) == ("normal", "27/1 (low support)")


def test_2639_parse_longtr_handles_missing_dot_dp(tmp_path):
    """#2639: FORMAT/DP='.' in a LongTR record must not crash float()."""
    vcf = tmp_path / "missing_dp.vcf.gz"
    with gzip.open(vcf, "wt", encoding="utf-8") as f:
        f.write("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n")
        f.write(
            "chr4\t3074877\tHTT\t"
            + "CAG" * 19
            + "\t"
            + "CAG" * 21
            + "\t.\t.\tSTART=3074877;END=3074933;MOTIF=CAG;PERIOD=3"
            + "\tGT:GB:DP\t0|1:0|6:.\n"
        )
    [call] = long_read_repeats.parse_longtr(str(vcf))
    assert call.variant_id == "HTT"
    assert call.alleles == (19, 21)
    assert call.coverage == 0.0


@needs_longtr
def test_hard_and_soft_clips_together_count_as_one_clip(tmp_path, ref, catalog):
    """Copilot on #643: 10H100S reads were never counted as clipped."""
    reads = [_read(f"n{i}", 20) for i in range(15)]
    reads += [_read(f"c{i}", 0, clip=60, hard=60) for i in range(10)]
    out = tmp_path / "out"
    _run(_sample(tmp_path, reads, platform="PACBIO"), ref, catalog, out)
    assert "10 reads clipped" in _summary(out)["HTT"][8]


@needs_longtr
def test_a_comma_in_the_name_and_catalog_comments_are_handled(tmp_path, ref):
    """Copilot on #643: LongTR split a "s,1" sample name at the comma, and
    comment lines in a --catalog broke the summary."""
    catalog = tmp_path / "catalog.bed"
    catalog.write_text("# my repeats\n\n" + CATALOG_ROW, encoding="utf-8")
    bam = _sample(tmp_path, [_read(f"n{i}", 20) for i in range(15)])
    renamed = bam.with_name("s,1.bam")
    bam.rename(renamed)
    Path(f"{bam}.bai").rename(f"{renamed}.bai")
    out = tmp_path / "out"
    _run(renamed, ref, catalog, out)
    row = (out / "s,1.str.tsv").read_text(encoding="utf-8").splitlines()[1].split("\t")
    assert (row[0], row[4], row[8]) == ("HTT", "20/20", "normal")


@needs_longtr
def test_a_bad_catalog_fails_before_sex_inference(tmp_path, ref, caplog):
    bam = _sample(tmp_path, [_read("r", 20)])
    with pytest.raises(api.CommandFailed, match="Repeat catalog not found"):
        api.health.repeats(
            api.HealthRepeatsParams(input=bam, ref=ref, catalog=tmp_path / "none.bed",
                                outdir=tmp_path / "out", caller="longtr")
        )  # fmt: skip
    assert "Sample sex" not in caplog.text


@needs_longtr
def test_r9_nanopore_reads_warn_that_longtr_drops_them(tmp_path, ref, catalog):
    reads = [_read(f"n{i}", 20) for i in range(12)]
    bam = _sample(tmp_path, reads, ds="basecall_model=dna_r9.4.1_e8_sup@v3.3")
    result = _run(bam, ref, catalog, tmp_path / "out")
    assert "r9_reads" in {w.code for w in result.warnings}


@pytest.mark.parametrize(
    ("platform", "caller", "advice"),
    [("ONT", "expansionhunter", "--caller longtr"),
     ("ILLUMINA", "longtr", "--caller expansionhunter")],
)  # fmt: skip
def test_a_caller_for_the_other_read_type_is_a_usage_error(
    tmp_path, ref, catalog, platform, caller, advice
):
    bam = _sample(tmp_path, [_read("r", 20)], platform=platform)
    with pytest.raises(UsageError, match=advice):
        run_wgsextract("health", "repeats", "-i", str(bam), "--ref", str(ref),
                       "--catalog", str(catalog), "--caller", caller)  # fmt: skip
    assert not list((tmp_path / "in dir").glob("s.str.*"))


def test_mixed_platform_reads_need_an_explicit_caller(tmp_path, ref, catalog):
    """#652: ONT and Illumina read groups in one BAM defaulted to ExpansionHunter."""
    mixed = "ONT\n@RG\tID:ill\tSM:s\tLB:s\tPL:ILLUMINA"
    bam = _sample(tmp_path, [_read("r", 20)], platform=mixed)
    with pytest.raises(UsageError, match="--caller") as error:
        run_wgsextract("health", "repeats", "-i", str(bam), "--ref", str(ref),
                       "--catalog", str(catalog))  # fmt: skip
    assert "illumina, ont" in str(error.value)
    result = api.health.repeats(
        api.HealthRepeatsParams(
            input=bam, ref=ref, catalog=catalog, outdir=tmp_path / "out",
            sex="female", caller="expansionhunter",
        ),
        check=False,
    )  # fmt: skip
    assert result.error is None or "platforms" not in result.error.message


CATALOGS = files("wgsextract_cli.commands.health").joinpath("str_catalog")


@pytest.mark.parametrize("build", ["hg38", "hg19"])
@pytest.mark.parametrize("caller", ["longtr", "strkit"])
def test_bundled_catalogs_hold_every_disease_repeat_their_build_has(build, caller):
    """Only hg19 lacks a repeat: NOTCH2NLC, which GRCh37 doesn't hold (#643
    review); `health repeats` reports it as unavailable."""
    text = CATALOGS.joinpath(f"{build}.{caller}.bed").read_text(encoding="utf-8")
    assert text.startswith("# Modified by WGS Extract")
    alignment = Alignment("sample.bam", CONTIGS, build, True, None, "sample", ".", "1")
    rows = long_read_repeats.catalog_rows(alignment, caller)
    ids = {
        line.split("\t")[4]
        if caller == "longtr"
        else line.split("ID=")[1].split(";")[0]
        for line in rows
    }
    assert set(THRESHOLDS) - ids == ({"NOTCH2NL"} if build == "hg19" else set())


@pytest.mark.parametrize(
    ("chrom", "motif", "status"),
    [
        ("NC_000004.12", "aaggg", "carrier-length expansion, motif unchecked"),
        ("CM000666.2", "MMRRG", "carrier-length expansion, motif unchecked"),
        ("4", "AARRG", "carrier-length expansion, motif unchecked"),
        ("NC_000004.11", "AAGGG", "unclassified"),
        ("chr4", "NNNNN", "unclassified"),
    ],
)
def test_custom_rfc1_uses_the_verified_motif_and_keeps_the_length_caveat(
    chrom, motif, status
):
    call = RepeatCall("alias", motif, f"{chrom}:39348424-39348479", (9, 500), None, 30)
    [row], _ = repeats._summary_rows([call], custom_build="hg38")
    assert row["status"] == status


def test_issue_3151_longtr_deduplicates_aliases_but_keeps_distinct_motifs():
    htt = "chr4\t3074877\t3074933\tCAG,CTG\tmyHTT"
    rfc1 = "chr4\t39348425\t39348479\tAAGGG,AAAAG,CCCTT\tmyRFC1"
    assert repeats._canonical_bed_row(htt, "longtr", "hg38") == (
        "chr4\t3074877\t3074933\tCAG\tmyHTT"
    )
    assert repeats._canonical_bed_row(rfc1, "longtr", "hg38") == (
        "chr4\t39348425\t39348479\tAAGGG,AAAAG\tmyRFC1"
    )


@needs_longtr
@pytest.mark.parametrize("motifs", ["AGC", "CAG,CTG"])
def test_custom_longtr_rotated_htt_uses_the_reference_motif(
    tmp_path, ref, catalog, motifs
):
    catalog.write_text(CATALOG_ROW.replace("CAG", motifs), encoding="utf-8")
    reads = [_read(f"n{i}", 35) for i in range(15)]
    result = _run(_sample(tmp_path, reads), ref, catalog, tmp_path / "out")
    [row] = result.details["repeat_calls"]
    assert (row["repeat_unit"], row["genotype"], row["status"]) == (
        "CAG",
        "35/35",
        "intermediate",
    )


@needs_longtr
def test_custom_longtr_cannot_add_an_unverified_motif(tmp_path, ref, catalog):
    catalog.write_text(CATALOG_ROW.replace("CAG", "CAG,CCG"), encoding="utf-8")
    reads = [_read(f"n{i}", 20) for i in range(15)]
    result = _run(_sample(tmp_path, reads), ref, catalog, tmp_path / "out")
    [row] = result.details["repeat_calls"]
    assert (row["genotype"], row["status"]) == ("20/20", "unclassified")


def test_nipa1_has_one_motif_per_build_on_its_reference_strand():
    """#643 review: GRCh38 inverted NIPA1's region, so (GCG)n on hg38 reads
    (CGC)n on hg19; no wrong-strand STRchive motif is added."""
    motifs = {
        build: next(
            line.split("\t")[3]
            for line in CATALOGS.joinpath(f"{build}.longtr.bed")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.endswith("\tNIPA1")
        )
        for build in ("hg19", "hg38")
    }
    assert motifs == {"hg19": "CGC", "hg38": "GCG"}


def test_bundled_catalogs_match_their_recorded_provenance():
    provenance = json.loads(
        CATALOGS.joinpath("provenance.json").read_text(encoding="utf-8")
    )
    for name, digest in provenance["files"].items():
        data = CATALOGS.joinpath(name).read_bytes()
        assert hashlib.sha256(data).hexdigest() == digest, name
    assert all(s["sha256"] and s["license"] for s in provenance["sources"].values())
