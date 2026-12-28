"""``lineage mt --closest`` from an all-sites VCF, gVCF or consensus FASTA."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.haplogrep_helpers import mini_tree as mini_tree
from tests.htslib_helpers import bgzip_index
from tests.test_lineage_haplogroups import _haplogrep as fake_haplogrep
from wgsextract_cli.core.mt_closest import (
    MtMixedSite,
    MtPublishedMitogenome,
    MtSampleEventConflictError,
    rank_closest,
)
from wgsextract_cli.core.mt_closest_vcf import MtVcfSample, sample_from_vcf
from wgsextract_cli.core.mt_comparison_filters import MT_COMPARISON_EXCLUDED_POSITIONS
from wgsextract_cli.core.mt_variant_normalization import normalize_notation
from wgsextract_cli.core.ref_library.mitochondrial import (
    CHM13_CHRM_MD5,
    RCRS_MD5,
    pinned_sequences,
)

RCRS, CHM13 = pinned_sequences()
LENGTH = len(RCRS)
UNMASKED = LENGTH - len(MT_COMPARISON_EXCLUDED_POSITIONS)
HEADER = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID=chrM,length=16569{md5}>\n"
    '##FILTER=<ID=LowQual,Description="x">\n'
    '##INFO=<ID=END,Number=1,Type=Integer,Description="x">\n'
    '##INFO=<ID=DP,Number=1,Type=Integer,Description="x">\n'
    '##INFO=<ID=DP4,Number=4,Type=Integer,Description="x">\n'
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="x">\n'
    '##FORMAT=<ID=AF,Number=A,Type=Float,Description="x">\n'
    '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="x">\n'
    '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="x">\n'
    '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="x">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{names}\n"
)


def block(start: int, end: int, depth: int | None = 500, reference: str = RCRS) -> str:
    """A gVCF reference block, with its minimum depth unless None."""
    keys, values = ("GT:MIN_DP", f"0:{depth}") if depth is not None else ("GT", "0")
    return (
        f"chrM\t{start}\t.\t{reference[start - 1]}\t<NON_REF>\t.\t.\tEND={end}"
        f"\t{keys}\t{values}\n"
    )


def call(
    position: int,
    ref: str,
    alt: str,
    keys: str,
    values: str,
    *,
    info: str = ".",
    status: str = "PASS",
) -> str:
    return f"chrM\t{position}\t.\t{ref}\t{alt}\t.\t{status}\t{info}\t{keys}\t{values}\n"


def write(
    path: Path, body: str, *, names: str = "S", md5: str = f",md5={RCRS_MD5}"
) -> Path:
    path.write_text(HEADER.format(names=names, md5=md5) + body, encoding="utf-8")
    return path


def around(*records: tuple[int, str], depth: int | None = 500) -> str:
    """Reference blocks over chrM with ``records`` in their places."""
    body, start = "", 1
    for position, line in records:
        body += block(start, position - 1, depth) + line
        start = position + len(line.split("\t")[3])
    return body + block(start, LENGTH, depth)


def read(tmp_path: Path, body: str, **options: bool) -> MtVcfSample:
    return sample_from_vcf(write(tmp_path / "s.vcf", body), **options)


def test_only_positions_a_record_calls_are_callable(tmp_path: Path) -> None:
    found = read(
        tmp_path,
        block(1, 72)
        + call(73, "A", "G", "GT:AD:DP", "1:2,498:500")
        + block(74, 99, depth=99)  # too thin
        + call(100, "G", "<NON_REF>", "GT", ".", info="END=149")
        + block(150, 199)
        # 200-299 has no record at all.
        + block(300, 310)
        + call(263, "A", "G", "GT:AD:DP", "1:0,500:500", status="LowQual"),
    )
    assert found.sample.variants == normalize_notation(["73G"])
    assert found.sample.callable_positions == (
        frozenset(range(1, 74))
        | frozenset(range(150, 200))
        | frozenset(range(300, 311))
    )
    assert found.has_reference_calls
    assert (found.positions_without_depth, found.differences_without_level) == (0, 0)


@pytest.mark.parametrize(
    ("alt", "keys", "values", "info", "expected"),
    [
        # A diploid caller's heterozygous genotype with nearly every read ALT,
        # as Mutect2 writes a homoplasmy.
        ("G", "GT:AF:DP", "0/1:0.998:500", ".", "event"),
        ("G", "GT:AF:AD:DP", "0/1:1.2:50,50:100", ".", 0.5),
        ("G", "GT:VAF:AD:DP", "0/1:1.2:50,50:100", ".", 0.5),
        ("G", "GT:AD:DP", "1/1:1,499:500", ".", "event"),
        # Haploid callers report a mixture as one allele; its reads tell.
        ("G", "GT:AD:DP", "1:200,300:500", ".", 0.6),
        ("G", "GT", "1", "DP=500;DP4=100,100,150,150", 0.6),
        ("G", "GT:AD:DP", "0:400,100:500", ".", 0.2),
        ("G", "GT:AF:DP", "0/1:0.05:500", ".", "reference"),
        # The reads disagree with the genotype about the only allele.
        ("G", "GT:AD:DP", "1:490,10:500", ".", "uncalled"),
        ("G", "GT:AD:DP", "0:0,500:500", ".", "uncalled"),
        # Reads of an allele the record doesn't name.
        ("<NON_REF>", "GT:AD:DP", "0:400,100:500", ".", "uncalled"),
        ("<DEL>", "GT:DP", "1:500", ".", "uncalled"),
        # Fractions follow the ALT column, whatever order the genotype has.
        ("C,G", "GT:AF:DP", "2/1:0.7,0.3:500", ".", (0.7, 0.3)),
        ("C,G", "GT:AF:DP", "1/2:0.7,0.3:500", ".", (0.7, 0.3)),
        ("C,G", "GT:VAF:DP", "2|1:0.7,0.3:500", ".", (0.7, 0.3)),
        ("G,<NON_REF>", "GT:AF:DP", "1/1:0.99,0.0:500", ".", "event"),
        ("G", "GT:DP", "0/1:500", ".", None),
    ],
)
def test_genotypes_and_read_shares_decide_each_site(
    tmp_path: Path, alt: str, keys: str, values: str, info: str, expected: object
) -> None:
    line = call(73, "A", alt, keys, values, info=info)
    sample = read(tmp_path, around((73, line))).sample
    assert (73 in sample.callable_positions) is (expected != "uncalled")
    assert bool(sample.variants) is (expected == "event")
    if expected in ("event", "reference", "uncalled"):
        assert sample.mixed_sites == ()
        return
    levels = expected if isinstance(expected, tuple) else (expected,)
    assert sample.mixed_sites == tuple(
        MtMixedSite(73, "A", allele, level)
        for allele, level in zip(alt.split(","), levels, strict=True)
    )


MUTSERVE = "##Mutserve=v2.0.0-rc12\n"
MUTSERVE_AF = '##FORMAT=<ID=AF,Number=1,Type=String,Description="x">\n'


@pytest.mark.parametrize(
    ("header", "alts", "genotype", "variant"),
    [
        ("", "C,G", "2/1", "73C"),
        (MUTSERVE + MUTSERVE_AF, "C,G", "2/1", "73G"),
        (MUTSERVE + MUTSERVE_AF, "C,G", "1/2", "73C"),
        # Either line alone doesn't identify mutserve's own records.
        (MUTSERVE, "C,G", "2/1", "73C"),
        (MUTSERVE_AF, "C,G", "2/1", "73C"),
        # Fewer fractions than ALTs: only the called alleles have one.
        ("", "C,G,<NON_REF>", "2/1", "73C"),
        (MUTSERVE + MUTSERVE_AF, "C,G,T", "2/1", "73G"),
    ],
)
def test_2167_only_mutserve_lists_fractions_in_genotype_order(
    tmp_path: Path, header: str, alts: str, genotype: str, variant: str
) -> None:
    source = write(
        tmp_path / "s.vcf",
        around((73, call(73, "A", alts, "GT:AF:DP", f"{genotype}:0.98,0.02:500"))),
    )
    text = source.read_text(encoding="utf-8")
    if MUTSERVE_AF in header:
        lines = text.splitlines(True)
        text = "".join(line for line in lines if "<ID=AF," not in line)
    text = text.replace("#CHROM", f"{header}#CHROM")
    source.write_text(text, encoding="utf-8")
    sample = sample_from_vcf(source).sample
    assert sample.variants == normalize_notation([variant])
    assert sample.mixed_sites == ()


def test_deleted_bases_are_called_by_the_deletion_record(tmp_path: Path) -> None:
    # bcftools also writes thin site records inside the deletion.
    deletion = RCRS[8279:8289]
    line = call(8280, deletion, deletion[0], "GT:AD:DP", "1:0,500:500")
    sample = read(tmp_path, around((8280, line)) + block(8283, 8285, depth=3)).sample
    assert sample.variants == normalize_notation(["8281-8289del"])
    assert len(sample.callable_positions) == LENGTH


@pytest.mark.parametrize(
    ("record", "unassessed"),
    [
        ("", {"insertion", "deletion"}),
        # Any indel, even at the 3107 placeholder, shows the caller looks for them.
        (call(3106, "CN", "C", "GT:AD:DP", "1:0,500:500"), set()),
        (call(302, "A", "AC", "GT:AD:DP", "0:500,5:505"), set()),
    ],
)
def test_calls_without_any_indel_are_no_evidence_against_one(
    tmp_path: Path, record: str, unassessed: set[str]
) -> None:
    sample = read(tmp_path, record + block(1, LENGTH)).sample
    assert sample.unassessed == unassessed
    published = MtPublishedMitogenome(
        "A1", "H1", normalize_notation(["315.1C", "5752del", "73G"])
    )
    (match,) = rank_closest(sample, [published]).matches
    assert match.distance == (1 if unassessed else 3)


def test_missing_depth_and_read_shares_are_counted(tmp_path: Path) -> None:
    body = block(1, 72, depth=None) + call(73, "A", "G", "GT", "1") + block(74, 100)
    found = read(tmp_path, body)
    assert found.sample.variants == normalize_notation(["73G"])
    assert (found.positions_without_depth, found.differences_without_level) == (73, 1)


def test_cohort_depths_are_not_the_samples(tmp_path: Path) -> None:
    line = call(73, "A", "G", "GT", "1", info="DP=5000;DP4=0,0,2500,2500")
    assert read(tmp_path, line).differences_without_level == 0
    found = read(tmp_path, line, use_info=False)
    assert (found.positions_without_depth, found.differences_without_level) == (1, 1)


def test_calls_that_collide_name_the_vcf(tmp_path: Path) -> None:
    lines = "".join(
        call(position, "AA", "A", "GT:AD:DP", "1:0,500:500")
        for position in (5747, 5751)
    )
    with pytest.raises(MtSampleEventConflictError, match="VCF calls at 5747 and 5751"):
        read(tmp_path, lines)


# --- the command ----------------------------------------------------------------


@pytest.fixture
def lineage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mini_tree: object):
    """Run ``lineage mt --closest`` against three published records."""
    from wgsextract_cli import api
    from wgsextract_cli.core import mitoleaf

    def record(accession: str, *tokens: str) -> MtPublishedMitogenome:
        return MtPublishedMitogenome(accession, "H1", normalize_notation(tokens))

    monkeypatch.setattr(mitoleaf, "ensure_table", lambda library: tmp_path / "t")
    monkeypatch.setattr(
        mitoleaf,
        "read_records",
        lambda path: mitoleaf.MitoleafRecords(
            (
                record("FAR", "73G", "150T", "263G", "5752del"),
                record("SAME", "73G", "263G", "5752del"),
                record("NEAR", "73G", "263G"),
            ),
            (),
        ),
    )
    tool = fake_haplogrep(tmp_path)

    def run(source: Path, **options: object):
        return api.lineage.mt(
            api.LineageMtParams(
                input=source,
                outdir=tmp_path / "o",
                haplogrep_path=tool,
                closest=2,
                threads=1,
                **options,
            )
        )

    return run


def sample_body(*, depth: bool = True) -> str:
    keys, values = ("GT:AD:DP", "1:0,500:500") if depth else ("GT", "1")
    return around(
        (73, call(73, "A", "G", keys, values)),
        (263, call(263, "A", "G", keys, values)),
        (5746, call(5746, "GA", "G", keys, values)),
        depth=500 if depth else None,
    )


# NEAR and FAR tie at the second place, so both are kept.
EXPECTED = [("SAME", 0, []), ("FAR", 1, ["150:C/T"]), ("NEAR", 1, ["5752:-/A"])]


def ranking(result) -> list[tuple[str, int, list[str]]]:
    return [
        (match["accession"], match["distance"], match["differences"])
        for match in result.details["closest_mitogenomes"]["matches"]
    ]


def test_closest_from_a_gvcf_needs_no_contamination_check(tmp_path, lineage) -> None:
    source = bgzip_index(write(tmp_path / "s.g.vcf", sample_body()))
    result = lineage(Path(source))
    assert ranking(result) == EXPECTED
    details = result.details["closest_mitogenomes"]
    assert details["callable_fraction"] == 1.0
    assert details["evidence"] == {
        "source": "VCF",
        "positions_without_depth": 0,
        "differences_without_allele_fraction": 0,
    }
    assert "mt_closest_unchecked_calls" not in {w.code for w in result.warnings}
    assert {o.role for o in result.outputs} >= {
        "haplogroup_report",
        "closest_mitogenomes",
    }


def test_closest_reads_only_the_chosen_column_of_a_joint_vcf(tmp_path, lineage) -> None:
    body = "".join(f"{line}\t0\n" for line in sample_body(depth=False).splitlines())
    source = bgzip_index(write(tmp_path / "s.vcf", body, names="S\tOTHER"))
    result = lineage(Path(source), sample="S")
    assert ranking(result) == EXPECTED
    (warning,) = [w for w in result.warnings if w.code == "mt_closest_unchecked_calls"]
    assert "no read depth" in warning.message
    assert "3 of the sample's variants" in warning.message


def test_closest_refuses_a_variants_only_vcf_and_says_why(tmp_path, lineage) -> None:
    body = "".join(
        line for line in sample_body().splitlines(True) if "<NON_REF>" not in line
    )
    result = lineage(Path(bgzip_index(write(tmp_path / "s.vcf", body))))
    refused = result.details["closest_mitogenomes"]["refused"]
    assert f"Only 4 of {UNMASKED:,}" in refused and "variants only" in refused
    assert result.metrics["haplogroup"]
    assert not (tmp_path / "o" / "closest_mitogenomes.tsv").exists()


@pytest.mark.parametrize(
    ("body", "md5", "message"),
    [
        (block(1, LENGTH, reference=CHM13), f",md5={CHM13_CHRM_MD5}", "CHM13v2.0"),
        # One REF base that both sequences share proves neither.
        (block(1, LENGTH), "", "nothing in this input confirms"),
    ],
)
def test_closest_refuses_calls_not_on_the_rcrs(
    tmp_path, lineage, body, md5, message
) -> None:
    from wgsextract_cli import api

    source = Path(bgzip_index(write(tmp_path / "s.g.vcf", body, md5=md5)))
    with pytest.raises(api.CommandFailed, match=message):
        lineage(source)


@pytest.mark.parametrize("suffix", [".cfa", ".hfna"])
def test_closest_from_a_consensus_fasta_leaves_out_unread_and_mixed_bases(
    tmp_path, lineage, suffix
) -> None:
    bases = list(RCRS)
    bases[73 - 1] = bases[263 - 1] = "G"
    bases[5747 - 1] = "-"
    bases[150 - 1] = "Y" if suffix == ".cfa" else "N"
    bases[1000 - 1 : 1100 - 1] = "N" * 100
    source = tmp_path / f"s{suffix}"
    kind = "consensus" if suffix == ".cfa" else "haploid"
    source.write_text(
        f">chrM [format=wgse-{kind}-fasta/1] [LN={LENGTH}] [M5={RCRS_MD5}]\n"
        + "".join(bases)
        + "\n",
        encoding="utf-8",
    )
    result = lineage(source)
    # 150 is left out, so FAR (150T) ties with SAME.
    assert ranking(result) == [("FAR", 0, []), ("SAME", 0, [])]
    details = result.details["closest_mitogenomes"]
    assert details["mixed_sites"] == (
        [{"position": 150, "ref": "C", "alt": "T", "allele_fraction": None}]
        if suffix == ".cfa"
        else []
    )
    assert details["matches"][0]["compared_positions"] == UNMASKED - 101
    assert details["evidence"]["source"] == "consensus FASTA"


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("s.bam", "--closest needs --contamination on a BAM or CRAM"),
        ("s_MT.fasta", "consensus hfasta --target mt"),
    ],
)
def test_closest_explains_unusable_input(tmp_path, name, message) -> None:
    from wgsextract_cli.api import LineageMtParams
    from wgsextract_cli.commands.lineage import run_mt_haplogroup
    from wgsextract_cli.core.utils import WGSExtractError

    source = tmp_path / name
    source.write_bytes(b">chrM\n")
    with pytest.raises(WGSExtractError, match=message):
        run_mt_haplogroup(LineageMtParams(input=source, closest=10))
