import csv
from importlib import resources

import pytest

from tests.htslib_helpers import needs_tools, write_fasta
from wgsextract_cli.core.builds import build_from_path, canonical_build
from wgsextract_cli.core.constants import REFERENCE_MODELS
from wgsextract_cli.core.ref_library.models import identify_reference
from wgsextract_cli.core.variant_files import calculate_bam_md5

HG19 = {"1": 249250621, "X": 155270560, "Y": 59373566, "MT": 16569}
HG38 = {"1": 248956422, "X": 156040895, "Y": 57227415, "MT": 16569}
T2T = {"1": 248387328, "X": 154259566, "Y": 62460029, "M": 16569}


def _header(lengths: dict[str, int], chr_prefix: bool = False, pad_to: int = 0) -> str:
    names = {(f"chr{n}" if chr_prefix else n): ln for n, ln in lengths.items()}
    for i in range(pad_to - len(names)):
        names[f"unplaced_{i}"] = 1000 + i
    return "".join(f"@SQ\tSN:{n}\tLN:{ln}\n" for n, ln in names.items())


def _identify(header: str, **kwargs):
    return identify_reference(header, calculate_bam_md5("", header=header), **kwargs)


def test_hs38d1s_signature_is_hg38():
    model = identify_reference("", "89cbafdbfcd4369f5aaa3bb34911125d")
    assert model is not None
    assert (model.name, model.fasta, model.evidence) == (
        "hs38d1s",
        "hs38d1s.fa.gz",
        "signature",
    )
    assert canonical_build(model.name) == "hg38"


@pytest.mark.parametrize(
    ("signature", "name", "contigs"),
    [
        ("b3a75eae437d9b130b2a491148a4e608", "hs38d1t", 2582),
        ("7bdc7b6c9928b422cacc4244f7d448cb", "hs38d1c", 2779),
    ],
)
def test_hs38d1_variants_are_hg38_by_signature_and_contig_count(
    signature, name, contigs
):
    model = identify_reference("", signature)
    assert model is not None
    assert (model.name, model.fasta, model.mito) == (name, f"{name}.fa.gz", "")
    assert canonical_build(model.name) == "hg38"
    # A dictionary with the same count but no recognised chr1 still points there.
    by_count = _identify(_header({"MT": 16569}, pad_to=contigs))
    assert by_count is not None
    assert (by_count.fasta, by_count.evidence) == (f"{name}.fa.gz", "contig count")


def test_1167_distributed_t2t_signature_does_not_identify_mitochondria():
    from wgsextract_cli.core.ref_library.models import (
        CHM13_CHRY_MASKED_MD5,
        CHM13_CHRY_UNMASKED_MD5,
    )

    bare = identify_reference("", "ed9f80c8e04c461cba35dd1b85a2e2e8")
    assert bare is not None and (bare.name, bare.tag, bare.fasta, bare.mito) == (
        "T2T CHM13",
        "T2T CHM13",
        "",
        "",
    )
    masked = identify_reference(
        f"@SQ\tSN:chrY\tLN:62460029\tM5:{CHM13_CHRY_MASKED_MD5}\n",
        "ed9f80c8e04c461cba35dd1b85a2e2e8",
    )
    assert masked is not None and (masked.name, masked.fasta, masked.mito) == (
        "T2Tv20",
        "chm13v2.0_maskedY.fa.gz",
        "",
    )
    unmasked = identify_reference(
        f"@SQ\tSN:chrY\tLN:62460029\tM5:{CHM13_CHRY_UNMASKED_MD5}\n",
        "ed9f80c8e04c461cba35dd1b85a2e2e8",
    )
    assert unmasked is not None and (unmasked.name, unmasked.fasta, unmasked.mito) == (
        "T2Tv20u",
        "chm13v2.0.fa.gz",
        "",
    )


@pytest.mark.parametrize(
    ("lengths", "build"), [(HG19, "GRCh37"), (HG38, "GRCh38"), (T2T, "T2T CHM13")]
)
@pytest.mark.parametrize("chr_prefix", [False, True])
def test_unknown_25_contig_dictionary_is_identified_by_chr1(lengths, build, chr_prefix):
    # 25 contigs fits GRCh37, GRCh38 and T2T CHM13 alike, so the count must not decide.
    model = _identify(_header(lengths, chr_prefix, pad_to=25))
    assert model is not None
    assert (model.name, model.evidence) == (build, "chr1 length")
    assert model.naming == ("Chr" if chr_prefix else "Num")
    assert model.mito == ""
    assert model.fasta == ""


def test_unknown_assembly_with_25_contigs_is_not_hg19():
    header = _header({"chr1": 250_000_000, "chrX": 155_000_000}, pad_to=25)
    assert _identify(header) is None


def test_contig_count_names_the_catalog_fasta_only_when_builds_agree():
    model = _identify(_header(HG38, chr_prefix=True, pad_to=455))
    assert model is not None and model.fasta == "hg38.fa.gz"

    # 93 contigs is GRCh37's count, so it can't name a FASTA for a GRCh38 header.
    model = _identify(_header(HG38, chr_prefix=True, pad_to=93))
    assert model is not None and (model.name, model.fasta) == ("GRCh38", "")


def test_contig_count_identifies_pets_despite_a_chr1():
    model = _identify(_header({"1": 123_556_469, "X": 124_992_030}, pad_to=2197))
    assert model is not None
    assert model.name == "Dog_UU_GSD" and model.evidence == "contig count"


# 84 is human_g1k_v37's count, whose file name carries no build token.
@pytest.mark.parametrize("contigs", [455, 84])
def test_human_contig_count_is_ruled_out_by_an_unknown_chr1(contigs):
    assert _identify(_header({"chr1": 250_000_000}, pad_to=contigs)) is None


def test_reference_fasta_is_the_last_resort():
    header = _header({"contig_a": 1000, "contig_b": 2000})
    assert _identify(header) is None
    model = _identify(header, reference_fasta="/refs/hg38/hg19.fa.gz")
    assert model is not None and (model.name, model.evidence) == ("GRCh37", "reference")
    # A folder's name is not evidence about the file in it.
    assert _identify(header, reference_fasta="/refs/hg38/custom.fa") is None


def test_describe():
    from wgsextract_cli.core.ref_library.mitochondrial import RCRS_MD5

    header = _header(HG38, chr_prefix=True, pad_to=30)
    header = header.replace("SN:chrMT\tLN:16569", f"SN:chrMT\tLN:16569\tM5:{RCRS_MD5}")
    model = _identify(header)
    assert model is not None and model.describe() == "GRCh38 (Chr), rCRS, 30 SNs"

    exact = identify_reference(header, "c9ef5f042a951d511567dd4ea9bd126e")
    assert exact is not None and exact.describe() == "hs38 [1K38h] (Chr), rCRS, 30 SNs"


def _catalog() -> list[dict[str, str]]:
    path = resources.files("wgsextract_cli") / "assets/reference/seed_genomes.csv"
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


# Ensembl's current GRCh38 download changes contigs between releases, so no one
# signature describes it; `ref check` would reject a valid older download.
UNVERSIONED = {"GRCh38"}


@pytest.mark.parametrize(
    "row", _catalog(), ids=lambda r: f"{r['Pyth Code']}:{r['Source']}"
)
def test_every_catalog_genome_is_identified_by_its_signature(row):
    """A genome without a signature falls back to weaker evidence in `info`,
    and `ref check` can't check it. Compute a new genome's signature with
    scripts/reference_signatures.py."""
    signature = row["Signature"]
    if row["Pyth Code"] in UNVERSIONED:
        assert not signature
        return
    assert signature in REFERENCE_MODELS, f"{signature!r} not in REFERENCE_MODELS"
    name = REFERENCE_MODELS[signature][0]
    assert canonical_build(name) == build_from_path(
        f"{row['Pyth Code']} {row['Final File Name']}"
    )


@pytest.mark.parametrize(
    "unsigned_md5", [{}, {"md5": ""}, {"md5": None}], ids=["missing", "empty", "none"]
)
@pytest.mark.parametrize(
    "signature", ["", None, "unmatched", "92c90b84dac3d9d8402bf2f2dbe95961"]
)
def test_2919_catalog_genome_for_requires_nonempty_signatures(
    monkeypatch, unsigned_md5, signature
):
    from wgsextract_cli.core.ref_library import catalog

    signed = {
        "code": "hs37d5",
        "final": "hs37d5.fa.gz",
        "md5": "92c90b84dac3d9d8402bf2f2dbe95961",
    }
    genomes = [
        {"code": "GRCh38", "final": "GRCh38.fa.gz", **unsigned_md5},
        signed,
    ]
    monkeypatch.setattr(catalog, "get_available_genomes", lambda: genomes)

    genome = catalog.catalog_genome_for("@SQ\tSN:1\tLN:249250621\n", signature)

    assert genome == (signed if signature == signed["md5"] else None)


@pytest.mark.parametrize("signature", ["", None])
def test_2919_catalog_genome_for_keeps_header_fallback_without_signature(signature):
    from wgsextract_cli.core.ref_library.catalog import catalog_genome_for

    genome = catalog_genome_for(_header(HG19, pad_to=84), signature)

    assert genome is not None
    assert genome["final"] == "human_g1k_v37.fasta.gz"


@pytest.mark.parametrize(
    "signature_kind", ["empty", "missing", "unmatched", "matching"]
)
def test_2919_find_fasta_by_signature_requires_nonempty_signature(
    tmp_path, signature_kind
):
    from wgsextract_cli.core.ref_library.assets import (
        find_fasta_by_signature,
        sequence_signature,
    )

    unindexed = tmp_path / "a-unindexed.fa"
    unindexed.write_text(">chr1\nACGT\n", encoding="utf-8")
    indexed = tmp_path / "b-indexed.fa"
    indexed.write_text(">chr1\nACGT\n", encoding="utf-8")
    indexed.with_suffix(".fa.fai").write_text("chr1\t4\t6\t4\t5\n", encoding="utf-8")
    signature = {
        "empty": "",
        "missing": None,
        "unmatched": "unmatched",
        "matching": sequence_signature({"chr1": 4}),
    }[signature_kind]

    fasta = find_fasta_by_signature([tmp_path], signature)

    assert fasta == (str(indexed) if signature_kind == "matching" else None)


@pytest.mark.parametrize("signature", ["", None])
def test_2919_missing_reference_error_does_not_suggest_grch38_for_grch37(signature):
    from wgsextract_cli.core.ref_library.needs import missing_reference_error

    error = missing_reference_error(
        "variant calling", header="@SQ\tSN:1\tLN:249250621\n", signature=signature
    )

    assert error.code == "reference_missing"
    assert "matching reference (GRCh37)" in str(error)
    assert "GRCh38" not in str(error)


def test_catalog_signatures_reach_ref_verify():
    from wgsextract_cli.core.ref_library.catalog import load_genomes_from_csv

    path = resources.files("wgsextract_cli") / "assets/reference/seed_genomes.csv"
    genomes = {g["final"]: g for g in load_genomes_from_csv(str(path))}
    assert genomes["hs38d1s.fa.gz"]["md5"] == "89cbafdbfcd4369f5aaa3bb34911125d"


def test_vcf_contig_lines_are_read_when_there_are_no_sq_lines():
    header = (
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=248387328>\n"
        "##contig=<ID=chrM,length=16569>\n"
    )
    model = identify_reference(header)
    assert model is not None
    assert (model.name, model.naming, model.mito) == ("T2T CHM13", "Chr", "")


@needs_tools("samtools")
@pytest.mark.parametrize("vcf", [False, True])
def test_1167_t2t_mitochondria_are_identified_by_sequence_not_length(tmp_path, vcf):
    from wgsextract_cli.core.ref_library.mitochondrial import (
        CHM13_CHRM,
        CHM13_CHRM_MD5,
        RCRS_MD5,
        pinned_sequences,
    )

    for md5, sequence, expected in zip(
        (RCRS_MD5, CHM13_CHRM_MD5),
        pinned_sequences(),
        ("rCRS", CHM13_CHRM),
        strict=True,
    ):
        header = (
            f'##contig=<ID=chr1,length=248387328>\n##contig=<ID=chrM,length=16569,md5="{md5}">\n'
            if vcf
            else f"@SQ\tSN:chr1\tLN:248387328\n@SQ\tSN:chrM\tLN:16569\tM5:{md5}\n"
        )
        model = identify_reference(header)
        assert model is not None and model.mito == expected
        plain = header.replace(f',md5="{md5}"', "").replace(f"\tM5:{md5}", "")
        reference = write_fasta(tmp_path / f"{md5}.fa", {"chrM": sequence})
        model = identify_reference(plain, reference_fasta=str(reference))
        assert model is not None and model.mito == expected


@needs_tools("samtools")
def test_1167_rcrs_start_anchor_does_not_confirm_a_compensating_indel_reference(
    tmp_path,
):
    from wgsextract_cli.core.ref_library.mitochondrial import pinned_sequences

    rcrs = pinned_sequences()[0]
    sequence = rcrs[:1000] + "AA" + rcrs[1000:2000] + rcrs[2002:]
    assert len(sequence) == len(rcrs)
    reference = write_fasta(tmp_path / "shifted.fa", {"chrM": sequence})
    header = _header({"chr1": 248956422, "chrM": len(sequence)})
    model = identify_reference(header, reference_fasta=str(reference))
    assert model is not None and model.mito == ""


def test_info_reads_the_model_name_with_or_without_a_naming():
    from wgsextract_cli.commands.inspect.runner import reference_model_name

    human = _identify(_header(HG38, chr_prefix=True, pad_to=30))
    cat = _identify(_header({"chrA1": 239_367_248, "chrA2": 169_388_855}, pad_to=71))
    assert human is not None and cat is not None and cat.naming == ""
    assert reference_model_name(human.describe()) == "GRCh38"
    assert reference_model_name(cat.describe()) == "Cat_Fca126"
    assert reference_model_name("hs38 [1K38h] (Chr), rCRS, 195 SNs") == "hs38"
    assert reference_model_name("Unknown, 12 SNs") == "Unknown"


def test_issue_701_genomes_install_from_a_pinned_github_copy_first():
    """The original hosts (EBI, NCBI, UCSC, AWS) are slow and flaky, so an
    install tries this project's checksummed copy first; only genomes whose
    terms don't allow copying (docs/reference-genomes.md) go to their host."""
    import re

    from wgsextract_cli.core.ref_library.catalog import get_available_genomes

    first: dict[str, dict] = {}
    for genome in get_available_genomes():
        first.setdefault(genome["final"], genome)
    from_host = sorted(f for f, g in first.items() if g["source"] != "GitHub")
    assert from_host == [
        "hg01243_v3.fna.gz",
        "hg18.fa.gz",
        "hg19_yseq.fa.gz",
        "hg38_CP086569.fasta.gz",
    ]
    for genome in first.values():
        if genome["source"] == "GitHub":
            assert re.fullmatch(r"[0-9a-f]{64}", genome["sha256"]), genome["final"]


def test_t2tv20_masked_y_is_first_recommended_and_unmasked_is_advanced():
    """T2Tv20 (masked Y PAR) leads the catalog as recommended; unmasked T2Tv20u
    sits in the advanced section alongside the other T2T/HG002 minor models."""
    from wgsextract_cli.core.ref_library.catalog import (
        get_available_genomes,
        is_y_par_masked,
    )

    genomes = get_available_genomes()
    first = genomes[0]
    assert first["code"] == "T2Tv20"
    assert first["final"] == "chm13v2.0_maskedY.fa.gz"
    assert "(Rec)" in first["label"]
    assert first["y_par_masked"] is True

    last_basic = next(i for i, g in enumerate(genomes) if g["code"] == "THGySeqp")
    pr1_idx = next(i for i, g in enumerate(genomes) if g["code"] == "THG1243v3")
    unmasked_github_idx = next(
        i
        for i, g in enumerate(genomes)
        if g["code"] == "T2Tv20u" and g["source"] == "GitHub"
    )
    assert unmasked_github_idx == pr1_idx - 1
    assert unmasked_github_idx < last_basic
    for g in (x for x in genomes if x["code"] == "T2Tv20u"):
        assert g["final"] == "chm13v2.0.fa.gz"
        assert "(Rec)" not in g["label"]
        assert g["y_par_masked"] is False

    assert is_y_par_masked("T2Tv20") is True
    assert is_y_par_masked("chm13v2.0_maskedY.fa.gz") is True
    assert is_y_par_masked("T2Tv20u") is False
    assert is_y_par_masked("chm13v2.0.fa.gz") is False
    assert is_y_par_masked("hs38") is True
    assert is_y_par_masked("hg38") is False
    assert is_y_par_masked("hs37d5") is True
    assert is_y_par_masked("hg19") is False
    assert is_y_par_masked("T2Tv11") is None
    assert is_y_par_masked("Dog_UU_GSD") is None


def test_alt_site_ordering_places_nih_above_ebi_and_t2tv20_aws_above_unmasked():
    """BASIC mode has no -Alt rows (single entry per genome); in ADVANCED mode,
    T2Tv20 AWS-Alt sits directly above T2Tv20u, and paired NIH-Alt rows sit
    directly above their matching EBI-Alt rows (GitHub -> NIH-Alt -> EBI-Alt)."""
    from wgsextract_cli.core.ref_library.catalog import get_available_genomes

    genomes = get_available_genomes()
    last_basic = next(i for i, g in enumerate(genomes) if g["code"] == "THGySeqp")
    basic = genomes[: last_basic + 1]
    assert not any(g["source"].endswith("-Alt") for g in basic)
    assert len({g["code"] for g in basic}) == len(basic)

    t2t_aws_idx = next(
        i
        for i, g in enumerate(genomes)
        if g["code"] == "T2Tv20" and g["source"] == "AWS-Alt"
    )
    t2tu_aws_idx = next(
        i
        for i, g in enumerate(genomes)
        if g["code"] == "T2Tv20u" and g["source"] == "AWS-Alt"
    )
    assert t2t_aws_idx == t2tu_aws_idx - 1
    assert t2t_aws_idx > last_basic

    for code in ("hs37d5", "hs37-"):
        nih_idx = next(
            i
            for i, g in enumerate(genomes)
            if g["code"] == code and g["source"] == "NIH-Alt"
        )
        ebi_idx = next(
            i
            for i, g in enumerate(genomes)
            if g["code"] == code and g["source"] == "EBI-Alt"
        )
        assert nih_idx == ebi_idx - 1, (
            f"{code} NIH-Alt should be directly above EBI-Alt"
        )


def test_catalog_y_par_masked_matches_reference_ncounts():
    """Every catalog genome's Y PAR Masked flag agrees with its measured chrY N
    bases in reference_ncounts.tsv."""
    from wgsextract_cli.core.ref_library.catalog import get_available_genomes
    from wgsextract_cli.core.ref_library.ncount_table import packaged_table

    ncounts_by_file = {entry.reference: entry for entry in packaged_table()}
    no_y_codes = {"T2Tv11", "T2Tv10", "T2Tv09", "Dog_UU_GSD", "Cat_Fca126"}
    masked_y_ns = {57227415: 33591060, 59373566: 36389037, 62460029: 2795540}
    unmasked_y_ns = {
        57227415: 30812372,
        57772954: 32120000,
        59373566: 33720000,
        62460029: 0,
    }

    seen: set[str] = set()
    for genome in get_available_genomes():
        final = genome["final"]
        if final in seen:
            continue
        seen.add(final)
        assert final in ncounts_by_file, f"{final} missing from reference_ncounts.tsv"
        entry = ncounts_by_file[final]
        if genome["code"] in no_y_codes:
            assert genome["y_par_masked"] is None, final
            continue
        assert isinstance(genome["y_par_masked"], bool), final
        y_row = entry.sequences.get("chrY") or entry.sequences.get("Y")
        if y_row is None:
            # 0 Ns on Y (gapless T2T/HG002/PR1 Y) -> unmasked
            assert genome["y_par_masked"] is False, final
        else:
            length, n_bases = y_row
            if genome["y_par_masked"]:
                assert n_bases == masked_y_ns[length], (final, length, n_bases)
            else:
                assert n_bases == unmasked_y_ns[length], (final, length, n_bases)


def test_2626_chm13_v2_disambiguates_unmasked_cram_and_preserves_ambiguity():
    """Shared CHM13 v2.0 signature disambiguates masked (T2Tv20) vs unmasked
    (T2Tv20u) from chrY M5 or explicit filename, and stays ambiguous without."""
    from wgsextract_cli.core.ref_library.catalog import catalog_genome_for
    from wgsextract_cli.core.ref_library.models import (
        CHM13_CHRY_MASKED_MD5,
        CHM13_CHRY_UNMASKED_MD5,
    )

    sig = "ed9f80c8e04c461cba35dd1b85a2e2e8"
    unmasked_header = f"@SQ\tSN:chr1\tLN:248387328\n@SQ\tSN:chrY\tLN:62460029\tM5:{CHM13_CHRY_UNMASKED_MD5}\n"
    masked_header = f"@SQ\tSN:chr1\tLN:248387328\n@SQ\tSN:chrY\tLN:62460029\tM5:{CHM13_CHRY_MASKED_MD5}\n"
    ur_unmasked_header = "@SQ\tSN:chr1\tLN:248387328\tUR:file:///refs/chm13v2.0.fa.gz\n"
    ambiguous_header = "@SQ\tSN:chr1\tLN:248387328\n@SQ\tSN:chrY\tLN:62460029\n"

    unmasked = catalog_genome_for(unmasked_header, sig)
    assert unmasked is not None and unmasked["code"] == "T2Tv20u"
    assert unmasked["final"] == "chm13v2.0.fa.gz"

    masked = catalog_genome_for(masked_header, sig)
    assert masked is not None and masked["code"] == "T2Tv20"
    assert masked["final"] == "chm13v2.0_maskedY.fa.gz"

    from_ur = catalog_genome_for(ur_unmasked_header, sig)
    assert from_ur is not None and from_ur["code"] == "T2Tv20u"

    # Uncompressed .fa stems preserve masked/unmasked CHM13 v2.0 identity.
    uncompressed_unmasked = identify_reference(
        "@SQ\tSN:chr1\tLN:248387328\tUR:file:///refs/chm13v2.0.fa\n", sig
    )
    assert uncompressed_unmasked is not None and uncompressed_unmasked.name == "T2Tv20u"
    uncompressed_masked = identify_reference(
        "", sig, reference_fasta="/refs/chm13v2.0_maskedY.fa"
    )
    assert uncompressed_masked is not None and uncompressed_masked.name == "T2Tv20"

    assert catalog_genome_for(ambiguous_header, sig) is None
    ambiguous_model = identify_reference(ambiguous_header, sig)
    assert ambiguous_model is not None
    assert ambiguous_model.name == "T2T CHM13"
    assert ambiguous_model.fasta == ""
    assert "[T2T CHM13]" not in ambiguous_model.describe()


def test_2626_yfull_t2t_reference_matches_masked_install_and_legacy_fallback(tmp_path):
    """Installing T2Tv20 creates chm13v2.0_maskedY.fa.gz; find_t2t_reference
    finds it first and still accepts a legacy chm13v2.0.fa.gz install."""
    from wgsextract_cli.commands.reads import _yfull as _extract_yfull

    genomes = tmp_path / "genomes"
    genomes.mkdir()
    assert _extract_yfull.T2T_CODE == "T2Tv20"
    assert _extract_yfull.T2T_FASTA == "chm13v2.0_maskedY.fa.gz"
    assert _extract_yfull.find_t2t_reference(tmp_path) is None

    legacy = genomes / "chm13v2.0.fa.gz"
    legacy.write_bytes(b"legacy")
    assert _extract_yfull.find_t2t_reference(tmp_path) == legacy

    masked = genomes / "chm13v2.0_maskedY.fa.gz"
    masked.write_bytes(b"masked")
    assert _extract_yfull.find_t2t_reference(tmp_path) == masked


def test_2626_both_chm13_variants_installed_selects_matching_chrY_m5(
    tmp_path, monkeypatch
):
    """When both chm13v2.0.fa.gz and chm13v2.0_maskedY.fa.gz are installed,
    find_fasta_by_signature, library_fasta_by_signature, and ReferenceLibrary
    pick the FASTA matching chrY M5 instead of alphabetical order."""
    from pathlib import Path

    from wgsextract_cli.core.ref_library.assets import (
        find_fasta_by_signature,
        library_fasta_by_signature,
        sequence_signature,
    )
    from wgsextract_cli.core.ref_library.models import (
        CHM13_CHRY_MASKED_MD5,
        CHM13_CHRY_UNMASKED_MD5,
    )
    from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary

    genomes = tmp_path / "genomes"
    genomes.mkdir()
    fai_lines = [
        ("chr1", 248387328),
        ("chr2", 242696752),
        ("chr3", 201105948),
        ("chr4", 193574945),
        ("chr5", 182045439),
        ("chr6", 172126628),
        ("chr7", 160567428),
        ("chr8", 146259331),
        ("chr9", 150617247),
        ("chr10", 134758134),
        ("chr11", 135127769),
        ("chr12", 133324548),
        ("chr13", 113566686),
        ("chr14", 101161492),
        ("chr15", 99753195),
        ("chr16", 96330374),
        ("chr17", 84276897),
        ("chr18", 80542538),
        ("chr19", 61707364),
        ("chr20", 66210255),
        ("chr21", 45090682),
        ("chr22", 51324926),
        ("chrX", 154259566),
        ("chrY", 62460029),
        ("chrM", 16569),
    ]
    sig = sequence_signature(dict(fai_lines))
    assert sig == "ed9f80c8e04c461cba35dd1b85a2e2e8"
    fai_text = "".join(f"{name}\t{ln}\t0\t60\t61\n" for name, ln in fai_lines)

    unmasked = genomes / "chm13v2.0.fa.gz"
    masked = genomes / "chm13v2.0_maskedY.fa.gz"
    for fa in (unmasked, masked):
        fa.write_bytes(b"bgzf")
        Path(f"{fa}.fai").write_text(fai_text, encoding="utf-8")

    masked_hdr = f"@SQ\tSN:chr1\tLN:248387328\n@SQ\tSN:chrY\tLN:62460029\tM5:{CHM13_CHRY_MASKED_MD5}\n"
    unmasked_hdr = f"@SQ\tSN:chr1\tLN:248387328\n@SQ\tSN:chrY\tLN:62460029\tM5:{CHM13_CHRY_UNMASKED_MD5}\n"

    assert find_fasta_by_signature([genomes], sig, header=masked_hdr) == str(masked)
    assert find_fasta_by_signature([genomes], sig, header=unmasked_hdr) == str(unmasked)

    monkeypatch.setattr(
        "wgsextract_cli.core.ref_library.assets.resolve_reference_library",
        lambda: str(tmp_path),
    )
    assert library_fasta_by_signature(sig, header=masked_hdr) == str(masked)
    assert library_fasta_by_signature(sig, header=unmasked_hdr) == str(unmasked)

    cram = tmp_path / "sample.cram"
    cram.write_bytes(b"CRAM")
    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.metadata.get_bam_header",
        lambda _path: masked_hdr,
    )
    lib = ReferenceLibrary(
        str(tmp_path), sig, skip_full_search=True, input_path=str(cram)
    )
    assert lib.fasta == str(masked)

    # VCF/gVCF/BCF inputs also read disambiguating headers outside probe mode.
    for ext in ("sample.vcf.gz", "sample.gvcf.gz", "sample.vcf.bgz"):
        vcf = tmp_path / ext
        vcf.write_bytes(b"VCF")
        vcf_lib = ReferenceLibrary(
            str(tmp_path), sig, skip_full_search=True, input_path=str(vcf)
        )
        assert vcf_lib.fasta == str(masked)

    # Same-reference realignment without an explicit FASTA resolves CHM13 via input_path.
    from wgsextract_cli.commands.realignment.preparation import (
        RealignJob,
        _long_read_reference,
    )

    monkeypatch.setattr(
        "wgsextract_cli.commands.realignment.preparation.calculate_bam_md5",
        lambda _path, _hdr=None: sig,
    )
    job = RealignJob(
        input=str(cram),
        ref=str(tmp_path),
        outdir=str(tmp_path),
        aligner="minimap2",
    )
    assert _long_read_reference(job, None) == str(masked)

    # resolve_reference forwards header without requiring input_path.
    from wgsextract_cli.core.variant_files import resolve_reference

    assert resolve_reference(tmp_path, sig, header=masked_hdr) == str(masked)
    assert resolve_reference(tmp_path, sig, header=unmasked_hdr) == str(unmasked)

    # Probe mode uses the supplied header without launching samtools, even without input_path.
    def _no_samtools(_path):
        raise AssertionError("probe mode must not call get_bam_header")

    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.metadata.get_bam_header", _no_samtools
    )
    from wgsextract_cli.core.ref_library.resolver import resolve_metadata_reference

    probed = resolve_metadata_reference(tmp_path, md5_sig=sig, header=masked_hdr)
    assert probed.fasta == masked

    # Ambiguous CHM13 header with both variants installed stays unresolved rather than guessing.
    ambiguous_hdr = "@SQ\tSN:chr1\tLN:248387328\n@SQ\tSN:chrY\tLN:62460029\n"
    assert find_fasta_by_signature([genomes], sig, header=ambiguous_hdr) is None
    assert (
        ReferenceLibrary(
            str(tmp_path), sig, skip_full_search=True, header=ambiguous_hdr
        ).fasta
        is None
    )

    # When only the opposite CHM13 variant is installed, do not return or fall back to it.
    masked.unlink()
    Path(f"{masked}.fai").unlink()
    assert find_fasta_by_signature([genomes], sig, header=masked_hdr) is None
    assert (
        ReferenceLibrary(
            str(tmp_path), sig, skip_full_search=True, header=masked_hdr
        ).fasta
        is None
    )
    assert find_fasta_by_signature([genomes], sig, header=unmasked_hdr) == str(unmasked)
    # Even with only one CHM13 variant installed, an ambiguous header stays unresolved.
    assert find_fasta_by_signature([genomes], sig, header=ambiguous_hdr) is None


def test_2626_server_match_catalog_disambiguates_chm13_by_chry_m5_without_ur(tmp_path):
    """Desktop inventory match_catalog() resolves masked/unmasked CHM13 v2.0
    from chrY M5 even without UR tags or installed local dictionaries."""
    from wgsextract_cli.core.ref_library.models import (
        CHM13_CHRY_MASKED_MD5,
        CHM13_CHRY_UNMASKED_MD5,
    )
    from wgsextract_cli.server.library_catalog import catalog_readiness, match_catalog

    sig = "ed9f80c8e04c461cba35dd1b85a2e2e8"
    (tmp_path / "genomes").mkdir()
    masked_hdr = f"@SQ\tSN:chr1\tLN:248387328\n@SQ\tSN:chrY\tLN:62460029\tM5:{CHM13_CHRY_MASKED_MD5}\n"
    unmasked_hdr = f"@SQ\tSN:chr1\tLN:248387328\n@SQ\tSN:chrY\tLN:62460029\tM5:{CHM13_CHRY_UNMASKED_MD5}\n"
    ambiguous_hdr = "@SQ\tSN:chr1\tLN:248387328\n@SQ\tSN:chrY\tLN:62460029\n"

    masked_match = match_catalog(sig, masked_hdr)
    assert masked_match is not None and masked_match.named is not None
    assert masked_match.named.code == "T2Tv20"
    code, readiness = catalog_readiness(masked_match, str(tmp_path), {})
    assert code == "T2Tv20"
    assert readiness.get("catalog_reference") == "missing"

    unmasked_match = match_catalog(sig, unmasked_hdr)
    assert unmasked_match is not None and unmasked_match.named is not None
    assert unmasked_match.named.code == "T2Tv20u"
    u_code, u_readiness = catalog_readiness(unmasked_match, str(tmp_path), {})
    assert u_code == "T2Tv20u"
    assert u_readiness.get("catalog_reference") == "missing"

    ambiguous_match = match_catalog(sig, ambiguous_hdr)
    assert ambiguous_match is not None and ambiguous_match.named is None

    # chrY M5 takes precedence over a conflicting UR filename.
    conflicting_ur_hdr = (
        "@SQ\tSN:chr1\tLN:248387328\tUR:file:///refs/chm13v2.0.fa.gz\n"
        f"@SQ\tSN:chrY\tLN:62460029\tM5:{CHM13_CHRY_MASKED_MD5}\tUR:file:///refs/chm13v2.0.fa.gz\n"
    )
    m5_wins = match_catalog(sig, conflicting_ur_hdr)
    assert m5_wins is not None and m5_wins.named is not None
    assert m5_wins.named.code == "T2Tv20"


def test_hg18_ncbi36_legacy_catalog_entry_and_build_identification(tmp_path):
    """UCSC hg18 (NCBI Build 36 / March 2006) sits cleanly in the catalog as a
    legacy Build 36 reference and is never misclassified as Build 37 or 38."""
    from wgsextract_cli import api
    from wgsextract_cli.api._specs.report import HirisPlexParams
    from wgsextract_cli.api.ref import RefListParams
    from wgsextract_cli.core.builds import (
        compact_build,
        display_build,
        is_hg18_build,
        is_hg37_build,
        is_hg38_build,
    )
    from wgsextract_cli.core.ref_library.catalog import (
        get_available_genomes,
        is_y_par_masked,
        library_mirrors,
    )
    from wgsextract_cli.core.utils import UsageError

    mirrors = library_mirrors("hg18")
    assert len(mirrors) == 1
    assert library_mirrors("HG18")[0]["code"] == "hg18"
    row = mirrors[0]
    assert row["code"] == "hg18"
    assert row["tag"] == "hg18h"
    assert row["source"] == "UCSC"
    assert row["final"] == "hg18.fa.gz"
    assert (
        row["url"]
        == "https://hgdownload.soe.ucsc.edu/goldenPath/hg18/bigZips/hg18.fa.gz"
    )
    assert row["sn_count"] == 49
    assert row["md5"] == "3ae7fae7b08a57cbc0583beac2906169"
    assert row["y_par_masked"] is False
    assert is_y_par_masked("hg18") is False
    assert is_y_par_masked("hg18.fa.gz") is False

    genomes = get_available_genomes()
    grch37_last_idx = max(
        i for i, g in enumerate(genomes) if g["code"] in {"GRCh37", "GRCh37-"}
    )
    hg18_idx = next(i for i, g in enumerate(genomes) if g["code"] == "hg18")
    dog_idx = next(i for i, g in enumerate(genomes) if g["code"] == "Dog_UU_GSD")
    assert grch37_last_idx < hg18_idx < dog_idx

    for alias in ("hg18", "NCBI36", "Build 36", "b36", "36"):
        assert is_hg18_build(alias) is True
        assert is_hg37_build(alias) is False
        assert is_hg38_build(alias) is False
        assert canonical_build(alias) == "hg18"
        assert display_build(alias) == "NCBI36"
        assert compact_build(alias) == "36"

    assert build_from_path("hg18.fa.gz") == "hg18"
    assert build_from_path("sample_NCBI36.bam") == "hg18"
    assert build_from_path("Homo sapiens Build 36 assembly") == "hg18"
    assert build_from_path("reference build 36") == "hg18"
    assert build_from_path("reference NCBI 36") == "hg18"
    assert build_from_path("build360.fa") is None
    assert build_from_path("samplehg18.bam") is None

    hg18_49_contigs = {
        "chr1": 247249719,
        "chr10": 135374737,
        "chr10_random": 113275,
        "chr11": 134452384,
        "chr11_random": 215294,
        "chr12": 132349534,
        "chr13": 114142980,
        "chr13_random": 186858,
        "chr14": 106368585,
        "chr15": 100338915,
        "chr15_random": 784346,
        "chr16": 88827254,
        "chr16_random": 105485,
        "chr17": 78774742,
        "chr17_random": 2617613,
        "chr18": 76117153,
        "chr18_random": 4262,
        "chr19": 63811651,
        "chr19_random": 301858,
        "chr1_random": 1663265,
        "chr2": 242951149,
        "chr20": 62435964,
        "chr21": 46944323,
        "chr21_random": 1679693,
        "chr22": 49691432,
        "chr22_h2_hap1": 63661,
        "chr22_random": 257318,
        "chr2_random": 185571,
        "chr3": 199501827,
        "chr3_random": 749256,
        "chr4": 191273063,
        "chr4_random": 842648,
        "chr5": 180857866,
        "chr5_h2_hap1": 1794870,
        "chr5_random": 143687,
        "chr6": 170899992,
        "chr6_cox_hap1": 4731698,
        "chr6_qbl_hap2": 4565931,
        "chr6_random": 1875562,
        "chr7": 158821424,
        "chr7_random": 549659,
        "chr8": 146274826,
        "chr8_random": 943810,
        "chr9": 140273252,
        "chr9_random": 1146434,
        "chrM": 16571,
        "chrX": 154913754,
        "chrX_random": 1719168,
        "chrY": 57772954,
    }
    assert len(hg18_49_contigs) == 49
    from wgsextract_cli.core.ref_library.assets import sequence_signature

    computed_sig = sequence_signature(hg18_49_contigs)
    assert computed_sig == "3ae7fae7b08a57cbc0583beac2906169"
    hg18_full_hdr = "\n".join(
        f"@SQ\tSN:{name}\tLN:{length}" for name, length in hg18_49_contigs.items()
    )
    by_sig = identify_reference(hg18_full_hdr, signature=computed_sig)
    assert by_sig is not None
    assert by_sig.name == "hg18"
    assert by_sig.fasta == "hg18.fa.gz"
    assert by_sig.tag == "hg18h"
    assert by_sig.contigs == 49
    assert by_sig.evidence == "signature"

    hg18_hdr = "@SQ\tSN:chr1\tLN:247249719\n@SQ\tSN:chrM\tLN:16571\n"
    by_chr1 = identify_reference(hg18_hdr)
    assert by_chr1 is not None
    assert by_chr1.name == "NCBI36"
    assert by_chr1.evidence == "chr1 length"

    listing = api.ref.list(RefListParams(ref=tmp_path)).details["genomes"]
    listed = next(g for g in listing if g["code"] == "hg18")
    assert listed["build"] == "hg18"
    assert listed["sn_count"] == 49
    assert listed["y_par_masked"] is False
    assert listed["terms"]["license"].startswith("UCSC Genome Browser Data terms")

    sample = tmp_path / "sample.vcf"
    sample.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    )
    with pytest.raises(UsageError, match="GRCh37, GRCh38 or T2T CHM13 v2.0"):
        HirisPlexParams(input=sample, build="hg18")


def test_49_contig_grch38_vcf_without_chr1_is_never_misidentified_as_hg18(tmp_path):
    """Count-only 49-contig inference must not classify a 49-contig GRCh38
    subset lacking chr1 as hg18."""
    from wgsextract_cli.core.vcf_reference import identify_vcf_reference

    contigs = [f"##contig=<ID=chr{i},length={100_000 + i}>" for i in range(2, 23)] + [
        f"##contig=<ID=chrUn_alt{i},length={50_000 + i}>" for i in range(28)
    ]
    assert len(contigs) == 49

    unannotated_hdr = (
        "##fileformat=VCFv4.2\n"
        + "\n".join(contigs)
        + "\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    )
    assert identify_reference(unannotated_hdr) is None

    unannotated_vcf = tmp_path / "subset49.vcf"
    unannotated_vcf.write_text(unannotated_hdr, encoding="utf-8")
    det_plain = identify_vcf_reference(
        unannotated_vcf, header=unannotated_hdr, allow_body_sampling=False
    )
    assert det_plain.build is None

    annotated_hdr = (
        "##fileformat=VCFv4.2\n"
        "##reference=file:///refs/GRCh38.fa.gz\n"
        + "\n".join(contigs)
        + "\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    )
    annotated_vcf = tmp_path / "subset49_grch38.vcf"
    annotated_vcf.write_text(annotated_hdr, encoding="utf-8")
    det_grch38 = identify_vcf_reference(
        annotated_vcf, header=annotated_hdr, allow_body_sampling=False
    )
    assert det_grch38.build == "hg38"
    assert det_grch38.major_build == "GRCh38"


def test_ydna_and_ystr_reject_hg18_explicitly_without_substituting_hg38(
    tmp_path, monkeypatch
):
    """Build 36 / hg18 inputs must fail loudly with UsageError in Y-DNA and
    Y-STR callers rather than warning and substituting GRCh38 Y markers."""
    from types import SimpleNamespace

    from wgsextract_cli.api._specs.lineage import LineageYParams, YStrParams
    from wgsextract_cli.commands._lineage import ydna, ystr
    from wgsextract_cli.core.builds import detect_build, resolve_build
    from wgsextract_cli.core.utils import UsageError
    from wgsextract_cli.ydna.ystr.analysis import header_build

    for alias in ("hg18", "NCBI36", "Build 36", "b36", "36"):
        with pytest.raises(UsageError, match="Build hg18 is not supported here"):
            resolve_build(alias, allowed=("hg19", "hg38", "t2t"), require=True)

    assert detect_build({"chrY": 57772954}) == "hg18"
    assert detect_build({"chr1": 247249719}) == "hg18"
    assert header_build({"chrY": 57772954}) is None

    fake_bam = tmp_path / "sample_hg18.bam"
    fake_bam.write_bytes(b"placeholder")
    fake_lib = SimpleNamespace(
        fasta=None,
        build="hg18",
        md5=None,
        root=str(tmp_path),
        verify_fasta=lambda: None,
    )

    monkeypatch.setattr(ydna, "resolve_y_lineage_reference", lambda *a, **k: fake_lib)
    monkeypatch.setattr(ydna, "check_y_lineage", lambda *a, **k: None)
    monkeypatch.setattr(ydna, "verify_dependencies", lambda *a, **k: None)
    monkeypatch.setattr(ydna, "log_dependency_info", lambda *a, **k: None)
    monkeypatch.setattr(
        ydna, "get_bam_header", lambda *_a, **_k: "@SQ\tSN:chrY\tLN:57772954\n"
    )
    with pytest.raises(UsageError, match="Build hg18 is not supported here"):
        ydna.run_y_haplogroup(LineageYParams(input=fake_bam, outdir=tmp_path / "out_y"))

    monkeypatch.setattr(ystr, "resolve_y_lineage_reference", lambda *a, **k: fake_lib)
    monkeypatch.setattr(ystr, "check_y_lineage", lambda *a, **k: None)
    monkeypatch.setattr(ystr, "verify_dependencies", lambda *a, **k: None)
    monkeypatch.setattr(ystr, "log_dependency_info", lambda *a, **k: None)
    monkeypatch.setattr(
        ystr, "get_bam_header", lambda *_a, **_k: "@SQ\tSN:chrY\tLN:57772954\n"
    )
    with pytest.raises(UsageError, match="Build hg18 is not supported here"):
        ystr.run_y_str(YStrParams(input=fake_bam, outdir=tmp_path / "out_ystr"))


@needs_tools("samtools")
def test_ydna_rejects_hg18_bam_without_configured_library(tmp_path, monkeypatch):
    """When no --ref or reference library is configured (lib.build is None),
    lineage y still detects an hg18 BAM from its header and raises UsageError
    before invoking marker analysis."""
    from pathlib import Path

    from tests.htslib_helpers import sam_to_bam
    from wgsextract_cli.api._specs.lineage import LineageYParams
    from wgsextract_cli.commands._lineage import ydna
    from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
    from wgsextract_cli.core.utils import UsageError

    bam = Path(
        sam_to_bam(
            [
                "@HD\tVN:1.6\tSO:coordinate",
                "@SQ\tSN:chr1\tLN:247249719",
                "@SQ\tSN:chrY\tLN:57772954",
            ],
            tmp_path / "sample_hg18.bam",
        )
    )
    empty_lib = ReferenceLibrary("", skip_full_search=True, input_path=bam)
    assert not empty_lib.root
    assert empty_lib.build is None

    analyzed = []
    monkeypatch.setattr(ydna, "resolve_y_lineage_reference", lambda *a, **k: empty_lib)
    monkeypatch.setattr(ydna, "check_y_lineage", lambda *a, **k: None)
    monkeypatch.setattr(
        "wgsextract_cli.ydna.yleaf_native.analysis.analyze",
        lambda *a, **k: analyzed.append((a, k)),
    )
    with pytest.raises(UsageError, match="Build hg18 is not supported here"):
        ydna.run_y_haplogroup(LineageYParams(input=bam, outdir=tmp_path / "out_y"))
    assert analyzed == []

    # Even with 93 contigs (which contig-count fallback associates with hg19) and
    # no chr1, explicit chrY:57772954 must win as hg18 and fail with UsageError.
    bam_93 = Path(
        sam_to_bam(
            [
                "@HD\tVN:1.6\tSO:coordinate",
                "@SQ\tSN:chrY\tLN:57772954",
                *(f"@SQ\tSN:chrUn_{i}\tLN:{10_000 + i}" for i in range(92)),
            ],
            tmp_path / "sample_93_chry_hg18.bam",
        )
    )
    empty_lib_93 = ReferenceLibrary("", skip_full_search=True, input_path=bam_93)
    monkeypatch.setattr(
        ydna, "resolve_y_lineage_reference", lambda *a, **k: empty_lib_93
    )
    with pytest.raises(UsageError, match="Build hg18 is not supported here"):
        ydna.run_y_haplogroup(LineageYParams(input=bam_93, outdir=tmp_path / "out_y93"))
    assert analyzed == []


@needs_tools("samtools")
def test_ystr_rejects_y_only_hg18_bam_even_with_default_hg38_library(
    tmp_path, monkeypatch
):
    """A Y-only hg18 BAM (chrY:57772954, no chr1) must be rejected cleanly by
    lineage y-str even when a default hg38 FASTA is installed in the library."""
    from pathlib import Path

    from tests.htslib_helpers import sam_to_bam
    from wgsextract_cli.api._specs.lineage import YStrParams
    from wgsextract_cli.commands._lineage import ystr
    from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
    from wgsextract_cli.core.utils import UsageError

    bam = Path(
        sam_to_bam(
            [
                "@HD\tVN:1.6\tSO:coordinate",
                "@SQ\tSN:chrY\tLN:57772954",
            ],
            tmp_path / "y_only_hg18.bam",
        )
    )
    ref_root = tmp_path / "reflib"
    genomes = ref_root / "genomes"
    genomes.mkdir(parents=True)
    hg38_fa = genomes / "hg38.fa.gz"
    hg38_fa.write_bytes(b"placeholder")
    Path(f"{hg38_fa}.fai").write_text("chr1\t248956422\t0\t60\t61\n", encoding="utf-8")

    default_hg38_lib = ReferenceLibrary(
        ref_root, skip_full_search=True, input_path=bam, verify_download=False
    )
    assert default_hg38_lib.build == "hg18"
    assert default_hg38_lib.fasta is None

    analyzed = []
    monkeypatch.setattr(
        ystr, "resolve_y_lineage_reference", lambda *a, **k: default_hg38_lib
    )
    monkeypatch.setattr(ystr, "check_y_lineage", lambda *a, **k: None)
    monkeypatch.setattr(
        "wgsextract_cli.ydna.ystr.analysis.analyze",
        lambda *a, **k: analyzed.append((a, k)),
    )
    with pytest.raises(UsageError, match="Build hg18 is not supported here"):
        ystr.run_y_str(YStrParams(input=bam, outdir=tmp_path / "out_ystr"))
    assert analyzed == []


def test_default_reference_fasta_prefers_hg19_over_legacy_hg18(tmp_path):
    """Installing hg18.fa.gz alongside hg19.fa.gz must never make legacy hg18
    the library's default reference FASTA."""
    from pathlib import Path

    from wgsextract_cli.core.ref_library.resolver import default_reference_fasta

    genomes = tmp_path / "genomes"
    genomes.mkdir()
    for name, chr1_len in (("hg18.fa.gz", 247249719), ("hg19.fa.gz", 249250621)):
        fasta = genomes / name
        fasta.write_bytes(b"placeholder")
        Path(f"{fasta}.fai").write_text(
            f"chr1\t{chr1_len}\t0\t60\t61\n", encoding="utf-8"
        )

    chosen = default_reference_fasta(tmp_path)
    assert chosen is not None
    assert Path(chosen).name == "hg19.fa.gz"
