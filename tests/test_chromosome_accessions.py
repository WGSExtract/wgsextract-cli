"""RefSeq and GenBank names stand for the chromosome of one assembly."""

import io
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from wgsextract_cli.commands.ancestry import relate
from wgsextract_cli.commands.annotate import resource_ref_check
from wgsextract_cli.commands.health import acmg, paraphase, repeats
from wgsextract_cli.commands.health import common as health_common
from wgsextract_cli.commands.qc.targets import read_bed
from wgsextract_cli.commands.report import hirisplex
from wgsextract_cli.commands.vcf import caller_ploidy, merge
from wgsextract_cli.commands.vcf.compare_inputs import Dictionary, Input, verify_build
from wgsextract_cli.core import (
    chromosomes,
    lookup,
    pgs,
    pgs_inputs,
    sample_workspace,
    sex_inference,
    variant_files,
)
from wgsextract_cli.core.alignment.metadata import vcf_metadata_build_hint
from wgsextract_cli.core.alignment.metrics import infer_sex_call, is_primary_contig
from wgsextract_cli.core.builds import detect_build, resolve_build
from wgsextract_cli.core.chromosomes import (
    chromosome_accessions,
    chromosome_name,
    chromosome_rename_mapping,
    match_chromosome_name,
)
from wgsextract_cli.core.errors import UsageError, WGSExtractError
from wgsextract_cli.core.genotype_qc import TARGETS
from wgsextract_cli.core.lookup.cfasta_lookup import open_cfasta_metadata
from wgsextract_cli.core.mygenomes import facts
from wgsextract_cli.core.raw import gvcf_to_hfasta
from wgsextract_cli.core.raw.reader import ConsensusFastaReader
from wgsextract_cli.core.reference_evidence import ploidy_zero
from wgsextract_cli.core.region_selection import resolved_region
from wgsextract_cli.core.sample_ploidy import accession_ploidy_rules
from wgsextract_cli.core.variant_files import check_header_build
from wgsextract_cli.core.vcf_headers import (
    AssemblyEvidence,
    Contig,
    match_contig_names,
    verify_common_assembly,
)
from wgsextract_cli.core.vcf_reference import identify_vcf_reference

CHROMOSOMES = [*map(str, range(1, 23)), "X", "Y"]


@pytest.mark.parametrize(
    ("accession", "standard"),
    [
        ("NC_000001.10", "chr1"),
        ("CM000663.2", "chr1"),
        ("NC_000023.11", "chrX"),
        ("CP086569.2", "chrY"),
        ("NC_012920.1", "chrM"),
        ("J01415.2", "chrM"),
    ],
)
def test_an_accession_and_a_standard_name_find_each_other(accession, standard):
    bare = chromosome_name(standard, prefixed=False)
    for name in (standard, bare):
        assert match_chromosome_name(name, ["other", accession]) == accession
        assert match_chromosome_name(accession, ["other", name]) == name
    assert chromosome_name(accession, prefixed=True) == standard


def test_an_accession_never_matches_another_assembly():
    assert match_chromosome_name("NC_000001.10", ["NC_000001.11"]) is None
    assert match_chromosome_name("NC_000001.10", ["CM000663.2"]) is None
    assert match_chromosome_name("NC_000001.11", ["CM000663.2"]) == "CM000663.2"


@pytest.mark.parametrize("name", ["KI270740.1", "NC_000001.99", "NW_015148969.2"])
def test_other_accessions_are_not_chromosomes(name):
    assert match_chromosome_name(name, ["chr1", "1", "chrY", "Y"]) is None
    assert chromosome_name(name, prefixed=False) == name


def test_every_primary_chromosome_has_both_names_in_three_assemblies():
    names = [name for chrom in CHROMOSOMES for name in chromosome_accessions(chrom)]
    assert len(names) == len(set(names)) == 24 * 3 * 2
    assert all(is_primary_contig(name) for name in names)


def test_a_whole_accession_dictionary_is_renamed_to_standard_names():
    refseq = [chromosome_accessions(chrom)[2] for chrom in CHROMOSOMES]
    prefixed = [f"chr{chrom}" for chrom in CHROMOSOMES]
    pairs = list(zip(refseq, prefixed, strict=True))
    assert chromosome_rename_mapping(refseq, prefixed) == pairs
    assert chromosome_rename_mapping(prefixed, refseq) == [(b, a) for a, b in pairs]


def test_chr1_accession_length_identifies_the_build():
    assert detect_build({"NC_000001.11": 248_956_422}) == "hg38"
    assert detect_build({"CM000663.1": 249_250_621}) == "hg19"
    assert detect_build({"CP068277.2": 248_387_328}) == "t2t"


def test_a_standard_region_selects_the_accession_contig():
    lengths = {"NC_000020.11": 5000}
    assert resolved_region("chr20:10-20", lengths) == ("NC_000020.11", 10, 20)


def test_ploidy_rules_follow_the_accession():
    rows = [["chrY", "1", "100", "F", "0"], ["*", "*", "*", "F", "2"]]
    assert accession_ploidy_rules(rows, ["NC_000024.10", "chrY", "KI270740.1"]) == [
        ["NC_000024.10", "1", "100", "F", "0"]
    ]
    assert ploidy_zero(rows, "F", {"NC_000024.10": 80}) == ("NC_000024.10:1-80",)


def test_a_tables_own_accession_rule_wins():
    rows = [["chrX", "1", "9", "M", "1"], ["NC_000023.11", "1", "9", "M", "2"]]
    assert accession_ploidy_rules(rows, ["NC_000023.11"]) == []


@pytest.mark.parametrize("contig", ["NC_000023.11", "CM000685.2"])
@pytest.mark.parametrize(
    ("own", "expected"),
    [
        ([], [(0, 1000, 1)]),
        ([("1", "1000", "2")], [(0, 1000, 2)]),
        ([("1", "100", "1")], [(0, 100, 1), (100, 1000, 2)]),
    ],
)
def test_every_caller_keeps_a_tables_own_accession_rules(contig, own, expected):
    rows = [["chrX", "1", "1000", "M", "1"], ["*", "*", "*", "M", "2"]]
    rows += [[contig, start, end, "M", ploidy] for start, end, ploidy in own]
    rows += accession_ploidy_rules(rows, [contig])
    policy = caller_ploidy._policy(rows, {contig: [(0, 1000)]}, "M")
    assert [(item.start, item.end, item.ploidy) for item in policy] == expected


def _paired(source: str, target: str) -> dict[str, str]:
    return match_contig_names(
        {source: Contig(source)}, {target: Contig(target)}, label="inputs"
    )


def test_header_contigs_without_lengths_pair_only_within_an_assembly():
    assert _paired("NC_000001.10", "NC_000001.11") == {}
    assert _paired("NC_000001.11", "CM000663.2") == {"NC_000001.11": "CM000663.2"}
    assert _paired("NC_012920.1", "NC_001807.4") == {}
    assert _paired("chr1", "NC_000001.11") == {"chr1": "NC_000001.11"}


def _trio(**mitochondria: str) -> dict[str, AssemblyEvidence]:
    return {
        role: AssemblyEvidence((Contig("chr1", 248_956_422), Contig(name)), "hg38")
        for role, name in mitochondria.items()
    }


@pytest.mark.parametrize("third", ["proband", "gVCF reference"])
def test_a_standard_name_does_not_join_accessions_of_two_assemblies(third):
    parents = {"mother": "NC_012920.1", "father": "NC_001807.4"}
    with pytest.raises(UsageError, match="mother and father: NC_012920.1 and NC_0018"):
        verify_common_assembly(_trio(**{third: "chrM"}, **parents))
    # RefSeq and GenBank names of one sequence are not a conflict.
    verify_common_assembly(_trio(**{third: "chrM"}, **parents | {"father": "J01415.2"}))


@pytest.mark.parametrize("renames", [None, {}])
def test_the_vcf_build_check_compares_accessions_of_two_assemblies(renames):
    header = "##contig=<ID=NC_000024.9,length=59373566>\n"
    with pytest.raises(WGSExtractError, match="NC_000024.9 .* vs NC_000024.10"):
        check_header_build(
            header, {"NC_000024.10": 57_227_415}, "--ref", renames=renames
        )
    check_header_build(header, {"NC_000024.9": 59_373_566}, "--ref", renames=renames)
    check_header_build(header, {"CM000686.1": 59_373_566}, "--ref")
    with pytest.raises(WGSExtractError, match="accessions are hg19, not hg38"):
        check_header_build(header, {"NC_000001.11": 248_956_422}, "--ref")


def test_vcf_comparison_refuses_accessions_of_two_assemblies():
    dictionary = Dictionary({}, {}, None)
    dictionary.mapping(["NC_000001.11"], allow_new=True)
    assert dictionary.mapping(["chr1"]) == {"chr1": "NC_000001.11"}
    with pytest.raises(UsageError, match="Reference build mismatch"):
        dictionary.mapping(["NC_000001.10"])
    dictionary.mapping(["NC_012920.1"], allow_new=True)
    with pytest.raises(UsageError, match="Reference build mismatch"):
        dictionary.mapping(["NC_001807.4"])


@pytest.mark.parametrize("name", ["chrM", "MT", "chrMT", "M", "NC_012920.1"])
def test_chm13s_mitochondrion_never_stands_for_another(name):
    """It is as long as the rCRS but starts elsewhere, so no length check could
    tell once chrM matched both."""
    chm13 = "CP068254.1"
    for source, target in ((name, chm13), (chm13, name)):
        assert match_chromosome_name(source, [target]) is None
        assert chromosome_rename_mapping([source], [target]) == []
        assert _paired(source, target) == {}
        dictionary = Dictionary({}, {}, None)
        dictionary.mapping([source], allow_new=True)
        with pytest.raises(UsageError, match="not in the comparison reference"):
            dictionary.mapping([target])


def test_sex_is_measured_on_accession_named_chromosomes(monkeypatch):
    def depths(_alignment, contigs, **_options):
        return {c: (15.0 if c in {"X", "Y"} else 30.0, 0.9) for c in contigs}

    monkeypatch.setattr(sex_inference, "sampled_depth", depths)
    names = ("NC_000007.14", "NC_000019.10", "NC_000023.11", "NC_000024.10")
    stats = [
        {"name": name, "length": 10**8, "mapped": 1, "unmapped": 0} for name in names
    ]
    assert infer_sex_call(stats, alignment="sample.bam").sex == "Male"


@pytest.mark.parametrize(
    ("fact", "version", "value"),
    [("sex", 9, "Unknown"), ("target_depths", 3, dict.fromkeys(TARGETS, 0.0))],
)
def test_facts_recorded_before_accessions_were_measured_are_detected_again(
    fact, version, value, tmp_path, monkeypatch
):
    alignment = tmp_path / "sample.bam"
    alignment.write_bytes(b"reads")
    workspace = sample_workspace.SampleWorkspace(str(tmp_path))

    def record():
        assert workspace.record(
            fact, alignment, value, method="sampling", confidence="low"
        )
        return workspace.detected(fact, alignment)

    with monkeypatch.context() as older:
        spec = sample_workspace.FACTS[fact]
        older.setitem(sample_workspace.FACTS, fact, replace(spec, version=version))
        assert record() is not None
    assert workspace.detected(fact, alignment) is None
    assert record() is not None


@pytest.mark.parametrize("first", ["chr1", "NC_000001.10"])
def test_vcf_comparison_refuses_two_assemblies_behind_a_standard_name(first):
    dictionary = Dictionary({}, {}, None)
    dictionary.mapping([first], allow_new=True)
    dictionary.mapping(["NC_000001.10"], allow_new=True)
    dictionary.mapping(["chr1"], allow_new=True)
    with pytest.raises(UsageError, match="Reference build mismatch"):
        dictionary.mapping(["NC_000001.11"], allow_new=True)


def test_a_standard_region_refuses_accessions_of_two_assemblies():
    lengths = {"NC_000001.10": 5000, "NC_000001.11": 5000}
    with pytest.raises(ValueError, match="Ambiguous contig alias 'chr1'"):
        resolved_region("chr1:10-20", lengths)
    assert resolved_region("NC_000001.11:10-20", lengths)[0] == "NC_000001.11"


@pytest.mark.parametrize(
    ("standard", "accession"),
    [("chr1", "NC_000001.11"), ("chrX", "NC_000023.11"), ("MT", "NC_012920.1")],
)
def test_merge_sees_an_accession_as_the_same_contig(standard, accession):
    assert merge._contig_key(standard) == merge._contig_key(accession)


def test_acmg_refuses_accession_names_its_databases_lack():
    """fastVEP looks variants up by plain name: each would read as absent."""
    gnomad = acmg._Database(Path("g"), "gnomad", "GRCh38", frozenset({"1", "X"}))
    assert acmg._unclassifiable([gnomad], ["chr1"]) == []
    with pytest.raises(WGSExtractError, match="holds nothing of NC_000001.11"):
        acmg._unclassifiable([gnomad], ["NC_000001.11"])


def test_relate_has_no_sites_for_accession_names():
    header = "@SQ\tSN:NC_000001.10\tLN:249250621\n"
    item = SimpleNamespace(header=header, path="sample.bam")
    with pytest.raises(WGSExtractError, match="no hg19 sites file for contigs"):
        relate._sites_for(item, "library")


_LENGTHLESS = "##fileformat=VCFv4.2\n{}##contig=<ID={}>\n"


@pytest.mark.parametrize(
    ("name", "build"),
    [
        ("NC_000001.10", "hg19"),
        ("CM000664.2", "hg38"),
        ("NC_060948.1", "t2t"),
        ("NC_012920.1", None),
        ("chr1", None),
    ],
)
def test_an_accession_names_the_build_without_a_length(name, build, tmp_path):
    header = _LENGTHLESS.format("", name)
    assert vcf_metadata_build_hint(header) == build
    assert detect_build(header=header) == build
    assert AssemblyEvidence.from_vcf(header, "VCF").build == build
    assert facts._header_build(header) == build
    assert resource_ref_check._resolve_vcf_header_build(
        header, {}, source_label="VCF"
    ) == {"hg19": "GRCh37", "hg38": "GRCh38", "t2t": "T2T CHM13"}.get(build or "")
    source = SimpleNamespace(path="VCF", lengths={}, contigs=[name], header=header)
    assert lookup.header_build(source) == lookup.build_name(build)


def test_a_stated_build_cannot_override_accessions():
    header = _LENGTHLESS.format("##reference=file:///hg19.fa\n", "NC_000001.11")
    with pytest.raises(UsageError, match="contradicts"):
        resolve_build("GRCh37", header=header)
    with pytest.raises(UsageError, match="conflicting reference build"):
        AssemblyEvidence.from_vcf(header, "VCF")


def test_a_file_without_chr1_is_identified_by_its_accession():
    lengths = {"NC_000002.12": 242193529}
    assert detect_build(lengths) == "hg38"
    assert detect_build({"chr2": 242193529}) is None
    with pytest.raises(UsageError, match="contradicts"):
        resolve_build("GRCh37", lengths)


def test_accessions_of_two_builds_name_neither():
    header = _LENGTHLESS.format("##contig=<ID=NC_000001.10>\n", "NC_000001.11")
    assert vcf_metadata_build_hint(header) is None
    assert detect_build(header=header) is None


def test_record_accessions_identify_a_vcf_with_no_contig_lines(tmp_path):
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "NC_000002.12\t100\t.\tA\tG\t.\tPASS\t.\n"
    )
    assert identify_vcf_reference(str(vcf), ref_lib_dir=str(tmp_path)).build == "hg38"


@pytest.mark.parametrize("chr1", ["chr1", "NC_000001.10"])
def test_a_lengthless_accession_vcf_needs_its_own_build(chr1):
    grch37 = {chr1: 249250621}
    check_header_build(_LENGTHLESS.format("", "NC_000001.10"), grch37, "--ref")
    with pytest.raises(WGSExtractError, match="different reference than --ref"):
        check_header_build(_LENGTHLESS.format("", "NC_000001.11"), grch37, "--ref")


def test_pgs_refuses_accessions_of_another_build():
    pgs_inputs.check_accessions(["NC_000001.11", "chr2", "MT"], "GRCh38", "VCF")
    with pytest.raises(UsageError, match="accessions are GRCh38, not GRCh37"):
        pgs_inputs.check_accessions(["NC_000001.11"], "GRCh37", "VCF")


def test_pgs_refuses_a_partial_dictionary_of_another_build():
    lengths = {"NC_000002.12": 242193529}
    pgs_inputs.check_build(lengths, "GRCh38", "cFASTA")
    with pytest.raises(UsageError, match="accessions are GRCh38, not GRCh37"):
        pgs_inputs.check_build(lengths, "GRCh37", "cFASTA")


def test_pgs_confident_bed_must_be_on_the_scoring_build(tmp_path):
    bed = tmp_path / "confident.bed"
    bed.write_text("NC_000001.10\t100\t200\n")
    assert pgs.ConfidentBed(bed, "GRCh37").contains("1", 150)
    with pytest.raises(UsageError, match="accessions are GRCh37, not GRCh38"):
        pgs.ConfidentBed(bed, "GRCh38")


@pytest.mark.parametrize("name", ["NC_012920.1", "J01415.2"])
def test_a_lengthless_rcrs_needs_an_rcrs_reference(name):
    header = _LENGTHLESS.format("", name)
    check_header_build(header, {"chr1": 249250621, "MT": 16569}, "--ref")
    check_header_build(header, {"chr1": 248956422, "chrM": 16569}, "--ref")
    with pytest.raises(WGSExtractError, match=r"16,569 vs 16,571"):
        check_header_build(header, {"chr1": 249250621, "chrM": 16571}, "--ref")
    with pytest.raises(WGSExtractError, match="not CHM13's mitochondrion"):
        check_header_build(header, {"chr1": 248387328, "chrM": 16569}, "--ref")


def test_every_accession_has_the_length_its_build_is_detected_by():
    for index, build in enumerate(("hg19", "hg38", "t2t")):
        lengths = {
            names[index][0]: chromosomes._CHROMOSOME_LENGTHS[chrom][index]
            for chrom, names in chromosomes._CHROMOSOME_ACCESSIONS.items()
            if chrom not in ("MT", "M")
        }
        assert chromosomes.accession_builds(lengths) == {build}
        for name, length in lengths.items():
            detected = resource_ref_check._primary_build_from_lengths(
                {name: length}, source_label="FASTA"
            )
            assert detected == {
                "hg19": "GRCh37",
                "hg38": "GRCh38",
                "t2t": "T2T CHM13",
            }.get(build)


GRCH37 = {"chr1": 249250621, "chr2": 243199373, "chrM": 16571}
GRCH38 = {"chr1": 248956422, "chr2": 242193529, "chrM": 16569}
CHM13 = {"chr1": 248387328, "chr2": 242696752, "chrM": 16569}


@pytest.mark.parametrize(
    ("name", "lengths", "expected"),
    [
        ("NC_000002.12", GRCH38, "chr2"),
        ("NC_000002.12", GRCH37, None),
        ("NC_000002.12", CHM13, None),
        ("NC_000002.12", {"chr2": 5000}, "chr2"),
        ("NC_012920.1", GRCH38, "chrM"),
        ("NC_012920.1", GRCH37, None),
        ("NC_012920.1", CHM13, None),
        ("NC_001807.4", GRCH37, "chrM"),
        ("NC_001807.4", GRCH38, None),
    ],
)
def test_an_accession_matches_only_a_contig_of_its_own_length(name, lengths, expected):
    assert match_chromosome_name(name, lengths) == expected
    renames = chromosome_rename_mapping([name], lengths)
    assert renames == ([(name, expected)] if expected else [])
    if expected:
        assert resolved_region(f"{name}:10-20", lengths)[0] == expected
        assert match_chromosome_name(expected, [name], length=lengths[expected]) == name
    else:
        with pytest.raises(ValueError):
            resolved_region(f"{name}:10-20", lengths)
        # Without lengths a caller has to compare them itself.
        assert match_chromosome_name(name, list(lengths)) is not None


def test_a_standard_name_skips_an_accession_of_another_length():
    assert match_chromosome_name("chr2", ["NC_000002.12"], length=243199373) is None
    assert match_chromosome_name("chr2", ["NC_000002.12"]) == "NC_000002.12"


def test_a_bed_of_another_build_is_refused(tmp_path):
    bed = tmp_path / "targets.bed"
    bed.write_text("NC_000002.12\t100\t200\n")
    (target,) = read_bed(bed, GRCH38, option="--bed")
    assert target.chrom == "chr2"
    with pytest.raises(UsageError):
        read_bed(bed, GRCH37, option="--bed")


def test_a_chm13_reference_with_the_rcrs_accession_keeps_it():
    lengths = {"chr1": 248387328, "NC_012920.1": 16569}
    for name in ("NC_012920.1", "J01415.2"):
        assert match_chromosome_name(name, lengths) == "NC_012920.1"
        assert chromosome_rename_mapping([name], lengths) == (
            [] if name == "NC_012920.1" else [(name, "NC_012920.1")]
        )
        header = f"##fileformat=VCFv4.2\n##contig=<ID={name}>\n"
        check_header_build(header, lengths, "--ref")
        with pytest.raises(WGSExtractError, match="not CHM13's mitochondrion"):
            check_header_build(header, CHM13, "--ref")


@pytest.mark.parametrize("build", ["hg19", "hg38"])
def test_tools_with_their_own_contig_names_refuse_accessions(build):
    version = {"hg19": 10, "hg38": 11}[build]
    lengths = {f"NC_000001.{version}": 1}
    aln = health_common.Alignment("a.bam", lengths, build, False, None, "a", ".", "1")
    for refuse in (
        lambda: health_common.illumina_genome(aln, "Cyrius"),
        lambda: paraphase._genome(aln),
        lambda: repeats._catalog(aln),
    ):
        with pytest.raises(WGSExtractError, match="by accession"):
            refuse()


HG19_CHR1, CHM13_CHR1 = 249250621, 248387328
# An rCRS accession beside a chrM that is hg19's Yoruba sequence, or CHM13's own,
# which is as long as the rCRS.
OTHER_MITOCHONDRIA = [(HG19_CHR1, 16571), (CHM13_CHR1, 16569)]


def _mito_vcf(chr1: int, name: str, length: int | None = None) -> str:
    size = f",length={length}" if length else ""
    return (
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID=chr1,length={chr1}>\n"
        f"##contig=<ID={name}{size}>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
    )


@pytest.mark.parametrize(("chr1", "chr_m"), OTHER_MITOCHONDRIA)
@pytest.mark.parametrize("accession_first", [True, False])
def test_a_trio_refuses_a_lengthless_rcrs_beside_another_chrm(
    chr1, chr_m, accession_first
):
    headers = [_mito_vcf(chr1, "NC_012920.1"), _mito_vcf(chr1, "chrM", chr_m)]
    if not accession_first:
        headers.reverse()
    mother, proband = (AssemblyEvidence.from_vcf(h, "input") for h in headers)
    with pytest.raises(UsageError, match="Reference build mismatch"):
        verify_common_assembly({"mother": mother, "proband": proband})


def test_a_trio_accepts_a_lengthless_rcrs_beside_the_rcrs():
    mother = AssemblyEvidence.from_vcf(_mito_vcf(HG19_CHR1, "NC_012920.1"), "mother")
    proband = AssemblyEvidence.from_vcf(_mito_vcf(HG19_CHR1, "MT", 16569), "proband")
    verify_common_assembly({"mother": mother, "proband": proband})


def _comparison(tmp_path: Path, chr1: int, chr_m: int) -> Dictionary:
    vcf, ref = tmp_path / "input.vcf", tmp_path / "ref.fa"
    vcf.write_text(_mito_vcf(chr1, "NC_012920.1"), encoding="utf-8", newline="\n")
    ref.write_text(">chr1\nA\n", encoding="ascii")
    Path(f"{ref}.fai").write_text(
        f"chr1\t{chr1}\t6\t60\t61\nchrM\t{chr_m}\t9\t60\t61\n", encoding="ascii"
    )
    return verify_build({"a": Input.read(vcf, None, "a")}, ref, False)


@pytest.mark.parametrize(("chr1", "chr_m"), OTHER_MITOCHONDRIA)
def test_vcf_comparison_refuses_a_lengthless_rcrs_beside_another_chrm(
    tmp_path, chr1, chr_m
):
    with pytest.raises(UsageError, match="build mismatch"):
        _comparison(tmp_path, chr1, chr_m)


@pytest.mark.parametrize(("chr1", "chr_m"), OTHER_MITOCHONDRIA)
@pytest.mark.parametrize("accession_first", [True, False])
def test_vcf_comparison_without_a_reference_refuses_another_chrm(
    tmp_path, chr1, chr_m, accession_first
):
    headers = [_mito_vcf(chr1, "NC_012920.1"), _mito_vcf(chr1, "chrM", chr_m)]
    if not accession_first:
        headers.reverse()
    inputs = {}
    for label, header in zip("ab", headers, strict=True):
        path = tmp_path / f"{label}.vcf"
        path.write_text(header, encoding="utf-8", newline="\n")
        inputs[label] = Input.read(path, None, label)
    with pytest.raises(UsageError, match="build mismatch"):
        verify_build(inputs, None, False)


def test_vcf_comparison_accepts_a_lengthless_rcrs_beside_the_rcrs(tmp_path):
    names = _comparison(tmp_path, HG19_CHR1, 16569).mapping(["NC_012920.1"])
    assert names == {"NC_012920.1": "chrM"}


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize("reference", ["", " [reference=hg19]"])
def test_a_cfasta_without_chr1_is_identified_by_its_accession(
    tmp_path, indexed, reference
):
    path, header = tmp_path / "sample.cfa", f">NC_000015.10{reference}\n"
    path.write_text(f"{header}ACGT\n", encoding="ascii", newline="\n")
    if indexed:
        Path(f"{path}.fai").write_text(
            f"NC_000015.10\t4\t{len(header)}\t4\t5\n", encoding="ascii"
        )
    with ConsensusFastaReader(path) as reader:
        assert reader.build == "hg38"
    assert open_cfasta_metadata(path, None, None)[2] == "GRCh38"
    with pytest.raises(UsageError, match="doesn't match"):
        open_cfasta_metadata(path, None, "GRCh37")


def test_hirisplex_refuses_a_build_the_cfasta_accession_contradicts(tmp_path):
    path = tmp_path / "sample.cfa"
    path.write_text(">NC_000015.10\nACGT\n", encoding="ascii", newline="\n")
    Path(f"{path}.fai").write_text("NC_000015.10\t4\t14\t4\t5\n", encoding="ascii")
    params = SimpleNamespace(build="GRCh37", min_dp=0)
    with pytest.raises(UsageError, match="conflicts with input assembly"):
        hirisplex._cfasta_calls(params, path)


def test_contigs_of_two_builds_identify_neither():
    lengths = {"chr1": HG19_CHR1, "NC_000015.10": 101991189}
    assert detect_build(lengths) is None
    with pytest.raises(UsageError):
        resolve_build("GRCh37", lengths)


def test_merge_refuses_a_lengthless_rcrs_beside_hg19s_chrm(monkeypatch):
    headers = {
        "a.vcf": _mito_vcf(HG19_CHR1, "NC_012920.1"),
        "b.vcf": _mito_vcf(HG19_CHR1, "chrM", 16571),
    }
    monkeypatch.setattr(
        merge, "run_command", lambda cmd, **_: SimpleNamespace(stdout=headers[cmd[-1]])
    )
    with pytest.raises(UsageError, match="different reference builds"):
        merge._refuse_mixed_builds(list(headers))


@pytest.mark.parametrize(
    ("names", "first_length"),
    [
        (("chrY", "NC_000024.10"), None),
        (("CM000686.2", "Y"), None),
        (("chr1", "1"), 248956422),
    ],
)
def test_merge_refuses_a_lengthless_contig_beside_its_alias(
    names, first_length, monkeypatch
):
    headers = {
        names[0]: _header({names[0]: first_length}),
        names[1]: _header({names[1]: None}),
    }
    monkeypatch.setattr(
        merge, "run_command", lambda cmd, **_: SimpleNamespace(stdout=headers[cmd[-1]])
    )
    with pytest.raises(UsageError, match="names it"):
        merge._refuse_mixed_builds(list(names))
    merge._refuse_mixed_builds([names[0], names[0]])


@pytest.mark.parametrize(
    ("build", "lengths"),
    [
        ("hg19", {"NC_000005.9": 180915260}),
        ("hg38", {"chr1": 248956422, "NC_000005.10": 181538259}),
    ],
)
def test_tools_with_their_own_contig_names_check_every_chromosome(build, lengths):
    aln = health_common.Alignment(
        "a.bam", lengths, build, "chr1" in lengths, None, "a", ".", "1"
    )
    for refuse in (
        lambda: health_common.illumina_genome(aln, "Cyrius"),
        lambda: paraphase._genome(aln),
        lambda: repeats._catalog(aln),
    ):
        with pytest.raises(WGSExtractError, match="by accession"):
            refuse()


def test_an_rcrs_accession_alone_does_not_refuse_those_tools():
    lengths = {"chr1": 248956422, "NC_012920.1": 16569}
    aln = health_common.Alignment("a.bam", lengths, "hg38", True, None, "a", ".", "1")
    assert paraphase._genome(aln) == "38"


CHM13_EVIDENCE = [
    "##contig=<ID=NC_060925.1,length=248387328>",
    "##contig=<ID=NC_060926.1>",
    "##contig=<ID=chr2,length=242696752>",
    "##reference=chm13v2.0.fa",
]


@pytest.mark.parametrize("evidence", CHM13_EVIDENCE)
@pytest.mark.parametrize("chr_m", ["chrM,length=16569", "chrM"])
@pytest.mark.parametrize("accession_first", [True, False])
def test_chm13s_mitochondrion_never_pairs_with_the_rcrs(
    tmp_path, evidence, chr_m, accession_first
):
    headers = [
        f"##fileformat=VCFv4.2\n{evidence}\n##contig=<ID={name}>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        for name in ("NC_012920.1", chr_m)
    ]
    if not accession_first:
        headers.reverse()
    with pytest.raises(UsageError):
        verify_common_assembly(
            {
                label: AssemblyEvidence.from_vcf(header, label)
                for label, header in zip("ab", headers, strict=True)
            }
        )
    inputs = {}
    for label, header in zip("ab", headers, strict=True):
        path = tmp_path / f"{label}.vcf"
        path.write_text(header, encoding="utf-8", newline="\n")
        inputs[label] = Input.read(path, None, label)
    # The build may be unverified, but not the two mitochondria mixed.
    with pytest.raises(UsageError, match="build mismatch"):
        verify_build(inputs, None, True)


MIXED_BUILDS = [
    {"chr1": HG19_CHR1, "NC_000015.10": 101991189},
    {"NC_000014.8": 107349540, "NC_000015.10": 101991189},
    {"chr2": 243199373, "NC_000015.10": 101991189},
]


@pytest.mark.parametrize("lengths", MIXED_BUILDS)
@pytest.mark.parametrize("given", ["GRCh37", "GRCh38", None])
def test_lookup_refuses_a_vcf_whose_contigs_name_two_builds(lengths, given):
    source = SimpleNamespace(
        path="x.vcf", lengths=lengths, contigs=list(lengths), header=""
    )
    with pytest.raises(UsageError, match="inconsistent contigs"):
        lookup.input_build(source, given)


@pytest.mark.parametrize("given", ["CHM13v2.0", None])
def test_lookup_accepts_chm13_with_the_grch38_y(tmp_path, given):
    # The library's CHM13v11Y: ordinary names, chr1 of CHM13 and chrY of GRCh38.
    lengths = {"chr1": 248387328, "chrY": 57227415}
    source = SimpleNamespace(
        path="x.vcf", lengths=lengths, contigs=list(lengths), header=""
    )
    assert lookup.input_build(source, given) == "CHM13v2.0"
    path = tmp_path / "sample.cfa"
    path.write_text(">chr1\nACGT\n>chrY\nACGT\n", encoding="ascii", newline="\n")
    Path(f"{path}.fai").write_text(
        "chr1\t248387328\t6\t4\t5\nchrY\t57227415\t17\t4\t5\n", encoding="ascii"
    )
    assert open_cfasta_metadata(path, None, given)[2] == "CHM13v2.0"
    if given:
        params = SimpleNamespace(build=given, min_dp=0)
        assert hirisplex._cfasta_calls(params, path)[0] == "t2t"


@pytest.mark.parametrize("given", ["GRCh37", "GRCh38", None])
def test_a_cfasta_whose_contigs_name_two_builds_is_refused(tmp_path, given):
    path = tmp_path / "sample.cfa"
    path.write_text(
        ">NC_000014.8\nACGT\n>NC_000015.10\nACGT\n", encoding="ascii", newline="\n"
    )
    with pytest.raises(UsageError, match="inconsistent contigs"):
        open_cfasta_metadata(path, None, given)
    Path(f"{path}.fai").write_text(
        "NC_000014.8\t4\t13\t4\t5\nNC_000015.10\t4\t32\t4\t5\n", encoding="ascii"
    )
    with pytest.raises(UsageError, match="inconsistent contigs"):
        open_cfasta_metadata(path, None, given)
    with pytest.raises(UsageError, match="inconsistent contigs"):
        hirisplex._cfasta_calls(SimpleNamespace(build=given, min_dp=0), path)


RCRS_IN_CHM13 = {"chr1": CHM13_CHR1, "NC_012920.1": 16569}


def _header(lengths, extra=""):
    return f"##fileformat=VCFv4.2\n{extra}" + "".join(
        f"##contig=<ID={name}{f',length={length}' if length else ''}>\n"
        for name, length in lengths.items()
    )


def test_an_ordinary_chrm_does_not_match_the_rcrs_in_a_chm13_reference():
    # It may be CHM13's own, so it is left out as if the names were unrelated.
    assert match_chromosome_name("chrM", RCRS_IN_CHM13) is None
    assert chromosome_rename_mapping(["chrM"], RCRS_IN_CHM13) == []
    assert match_chromosome_name("NC_012920.1", RCRS_IN_CHM13) == "NC_012920.1"
    grch38 = {"chr1": 248956422, "NC_012920.1": 16569}
    assert match_chromosome_name("chrM", grch38) == "NC_012920.1"
    assert chromosome_rename_mapping(["chrM"], grch38) == [("chrM", "NC_012920.1")]


OTHER_CHRM_HEADERS = [
    _header({"chr1": CHM13_CHR1, "chrM": 16569}),
    _header({"chr2": 242696752, "chrM": None}),
    _header({"chrM": None}, "##reference=file:///ref/chm13v2.0.fa\n"),
    _header({"chrM": 16571}),
]


@pytest.mark.parametrize("header", OTHER_CHRM_HEADERS)
def test_another_chrm_is_refused_for_a_reference_naming_the_rcrs(
    header, tmp_path, monkeypatch
):
    with pytest.raises(WGSExtractError, match="different reference"):
        check_header_build(header, {"NC_012920.1": 16569}, "--ref")
    vcf = tmp_path / "x.vcf"
    columns = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    vcf.write_text(header + columns, encoding="utf-8", newline="\n")
    for lengths in ({"NC_012920.1": 16569}, RCRS_IN_CHM13):
        monkeypatch.setattr(
            gvcf_to_hfasta, "reference_contig_lengths", lambda _, found=lengths: found
        )
        monkeypatch.setattr(gvcf_to_hfasta, "detect_format_tags", lambda _: set())
        monkeypatch.setattr(gvcf_to_hfasta, "vcf_index_chromosomes", lambda _: ["chrM"])
        with pytest.raises(WGSExtractError, match="Reference mismatch"):
            gvcf_to_hfasta.gvcf_to_haploid_fasta(
                str(vcf), "ref.fa", io.StringIO(), target="mt"
            )


def test_the_rcrs_chrm_is_accepted_for_a_reference_naming_the_rcrs():
    header = _header({"chr1": 248956422, "chrM": 16569})
    check_header_build(header, {"NC_012920.1": 16569}, "--ref")


@pytest.mark.parametrize("length", [None, 16569])
def test_the_rcrs_is_refused_for_chm13_known_only_by_chr2(length):
    with pytest.raises(WGSExtractError, match="CHM13's mitochondrion"):
        check_header_build(
            _header({"NC_012920.1": length}),
            {"chr2": 242696752, "chrM": 16569},
            "--ref",
            renames={"NC_012920.1": "chrM"},
        )


@pytest.mark.parametrize(
    "header",
    [
        _header({"chrY": None}, "##assembly=GRCh37\n"),
        _header({"chrY": None}, "##reference=file:///ref/GRCh37.fa\n"),
        _header({"Y": None}, "##contig=<ID=1,assembly=GRCh37>\n"),
        _header({"chr1": 249250621, "chrY": None}),
        _header({"chrY": 59373566}),
    ],
)
def test_a_vcf_of_another_build_is_refused_for_an_accession(
    header, tmp_path, monkeypatch
):
    """Its ordinary chrY has no length, but the header still shows the build."""
    for name in ("NC_000024.10", "CM000686.2"):
        with pytest.raises(WGSExtractError, match="different reference"):
            check_header_build(header, {name: 57227415}, "--ref")
    vcf = tmp_path / "x.vcf"
    columns = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    vcf.write_text(header + columns, encoding="utf-8", newline="\n")
    monkeypatch.setattr(variant_files, "vcf_index_chromosomes", lambda _: [])
    with pytest.raises(WGSExtractError, match="Reference build mismatch"):
        variant_files.normalize_vcf_chromosomes(vcf, ["NC_000024.10"], tmp_path)


@pytest.mark.parametrize(
    "header",
    [
        _header({"chrY": None}),
        _header({"chrY": None}, "##assembly=GRCh38\n"),
        # The contig's own length outweighs a leftover ##reference line.
        _header({"chrY": 57227415}, "##reference=file:///ref/GRCh37.fa\n"),
    ],
)
def test_a_vcf_of_the_same_or_an_unknown_build_is_accepted_for_an_accession(header):
    check_header_build(header, {"NC_000024.10": 57227415}, "--ref")
    # A reference with ordinary names may mix builds, so it isn't judged by name.
    check_header_build(
        _header({"chrY": None}, "##assembly=GRCh37\n"), {"chrY": 57227415}, "--ref"
    )
