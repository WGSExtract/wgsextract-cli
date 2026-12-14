"""`vcf trio` from the proband's, mother's and father's VCFs, and `vcf filter`."""

import gzip
import logging
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_htslib
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    fast_bgzip_index as bgzip_index,
)
from tests.vcf_pipeline_helpers import (
    fast_bgzip_index_text,
    read_vcf_gt,
    read_vcf_ids,
    read_vcf_rows,
)
from tests.vcf_pipeline_helpers import (
    fast_run_wgsextract as run_wgsextract,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.utils import WGSExtractError

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

HEADER = (
    "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=100000>\n"
    '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
)


def _vcf(
    path: Path,
    rows: list[str],
    sample: str = "S",
    header: str = "",
    chrom: str = "chr1",
    length: int = 100000,
    md5: str | None = None,
) -> str:
    """A bgzipped, indexed single-sample VCF on chr1; rows are
    'POS ID REF ALT GT:GQ', tab-separated, with INFO given as '.'."""
    body = []
    for row in rows:
        pos, vid, ref, alt, fmt = row.split()
        info = "."
        if "|END=" in fmt:  # a gVCF reference block
            fmt, info = fmt.split("|")
        body.append(
            f"{chrom}\t{pos}\t{vid}\t{ref}\t{alt}\t50\tPASS\t{info}\tGT:GQ\t{fmt}"
        )
    contig = f"ID={chrom},length={length}" + (f",md5={md5}" if md5 else "")
    text = (
        HEADER.replace("ID=chr1,length=100000", contig)
        + header
        + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample}\n"
        + "".join(line + "\n" for line in body)
    )
    return fast_bgzip_index_text(path, text)


def _ids(vcf: str | Path, region: str | None = None) -> list[str]:
    """IDs of the records, of those in region (read through the index)."""
    return read_vcf_ids(vcf, region=region)


def _trio(tmp_path: Path, child: list[str], mother: list[str], father: list[str]):
    return (
        _vcf(tmp_path / "child.vcf.gz", child),
        _vcf(tmp_path / "mother.vcf.gz", mother),
        _vcf(tmp_path / "father.vcf.gz", father),
    )


def _run_trio(files, outdir: Path, *extra: str) -> None:
    child, mother, father = files
    run_wgsextract(
        "vcf", "trio", "--proband", child, "--mother", mother, "--father", father,
        "--outdir", str(outdir), *extra,
    )  # fmt: skip


def test_trio_modes_report_their_inheritance_patterns(tmp_path):
    files = _trio(
        tmp_path,
        child=[
            "100 denovo A G 0/1:99",
            "200 inherited A G 0/1:99",
            "300 recessive A G 1/1:99",
            "400 comphet_mother A G 0/1:99",
            "500 comphet_father A G 0/1:99",
        ],
        mother=[
            "100 . A . 0/0:99",
            "200 . A G 1/1:99",
            "300 . A G 0/1:99",
            "400 . A G 0/1:99",
            "500 . A . 0/0:99",
        ],
        father=[
            "100 . A . 0/0:99",
            "200 . A . 0/0:99",
            "300 . A G 0/1:99",
            "400 . A . 0/0:99",
            "500 . A G 0/1:99",
        ],
    )
    _run_trio(files, tmp_path / "out", "--mode", "all")

    out = tmp_path / "out"
    assert _ids(out / "trio_denovo.vcf.gz") == ["denovo"]
    assert _ids(out / "trio_recessive.vcf.gz") == ["recessive"]
    assert _ids(out / "trio_comphet.vcf.gz") == ["comphet_mother", "comphet_father"]
    # The VCF path neither clusters nor leaves its merge behind.
    assert sorted(p.name for p in out.iterdir()) == [
        f"trio_{m}.vcf.gz{s}"
        for m in (
            "comphet",
            "comphet_inconclusive",
            "denovo",
            "denovo_inconclusive",
            "recessive",
        )
        for s in ("", ".tbi")
    ]


def test_a_hom_ref_child_is_not_recessive(tmp_path):
    files = _trio(
        tmp_path,
        child=["100 hom_alt A G 1/1:99", "200 hom_ref A G 0/0:99"],
        mother=["100 . A G 0/1:99", "200 . A G 0/1:99"],
        father=["100 . A G 0/1:99", "200 . A G 0/1:99"],
    )
    _run_trio(files, tmp_path / "out", "--mode", "recessive")
    assert _ids(tmp_path / "out" / "trio_recessive.vcf.gz") == ["hom_alt"]


@pytest.mark.parametrize("input_option", ["--vcf-input", "--input"])
def test_trio_defaults_to_denovo_in_wgse_beside_the_proband_input(
    tmp_path, input_option
):
    child, mother, father = _trio(
        tmp_path,
        child=["100 denovo A G 0/1:99"],
        mother=["100 . A . 0/0:99"],
        father=["100 . A . 0/0:99"],
    )
    run_wgsextract(
        "vcf", "trio", input_option, child, "--mother", mother, "--father", father
    )
    assert _ids(tmp_path / "WGSEv6" / "trio_denovo.vcf.gz") == ["denovo"]
    assert not (tmp_path / "WGSEv6" / "trio_recessive.vcf.gz").exists()


@pytest.fixture(scope="module")
def _precedence_inputs(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[str, str, str, str]:
    root = tmp_path_factory.mktemp("trio-precedence")
    child, mother, father = _trio(
        root,
        child=["100 chosen A G 0/1:99"],
        mother=["100 . A . 0/0:99"],
        father=["100 . A . 0/0:99"],
    )
    default = _vcf(root / "default.vcf.gz", ["100 wrong A G 0/1:99"])
    return child, mother, father, default


@pytest.mark.parametrize(
    "selected", ["input", "vcf-input", "vcf-input-default", "proband"]
)
def test_trio_proband_precedence_includes_explicit_input_and_configured_default(
    tmp_path, monkeypatch, _precedence_inputs, selected
):
    child, mother, father, default = _precedence_inputs
    monkeypatch.setitem(
        settings,
        "default_input_vcf",
        child if selected == "vcf-input-default" else default,
    )
    options = ["--input", child if selected == "input" else default]
    if selected in {"vcf-input", "vcf-input-default"}:
        options += ["--vcf-input", child]
    elif selected == "proband":
        options += ["--vcf-input", default, "--proband", child]
    run_wgsextract(
        "vcf", "trio", *options, "--mother", mother, "--father", father,
        "--outdir", str(tmp_path / "out"),
    )  # fmt: skip
    assert _ids(tmp_path / "out" / "trio_denovo.vcf.gz") == ["chosen"]


def test_api_trio_reads_only_the_proband_it_is_given(tmp_path):
    # PR #452 review: an explicit proband beside a stale `input` failed the
    # API's input check on the unused file, and recorded it as an input.
    from wgsextract_cli import api

    child, mother, father = _trio(
        tmp_path,
        child=["100 denovo A G 0/1:99"],
        mother=["100 . A . 0/0:99"],
        father=["100 . A . 0/0:99"],
    )
    result = api.vcf.trio(
        api.VcfTrioParams(
            proband=Path(child),
            input=tmp_path / "missing.bam",
            mother=Path(mother),
            father=Path(father),
            outdir=tmp_path / "out",
        )
    )
    assert result.status == "ok"
    assert _ids(tmp_path / "out" / "trio_denovo.vcf.gz") == ["denovo"]
    assert "missing.bam" not in {Path(i.path).name for i in result.inputs}


def test_trio_region_limits_the_merge(tmp_path):
    files = _trio(
        tmp_path,
        child=["100 left A G 0/1:99", "5000 right A G 0/1:99"],
        mother=["100 . A . 0/0:99", "5000 . A . 0/0:99"],
        father=["100 . A . 0/0:99", "5000 . A . 0/0:99"],
    )
    _run_trio(files, tmp_path / "out", "--region", "1:5,000")
    assert _ids(tmp_path / "out" / "trio_denovo.vcf.gz") == ["right"]


def test_rerunning_trio_replaces_the_old_output_and_index(tmp_path):
    first = _trio(
        tmp_path,
        child=["100 first A G 0/1:99"],
        mother=["100 . A . 0/0:99"],
        father=["100 . A . 0/0:99"],
    )
    _run_trio(first, tmp_path / "out")
    second_dir = tmp_path / "second"
    second_dir.mkdir()
    second = _trio(
        second_dir,
        child=["90000 second A G 0/1:99"],
        mother=["90000 . A . 0/0:99"],
        father=["90000 . A . 0/0:99"],
    )
    _run_trio(second, tmp_path / "out")
    # A stale index would still point into the first run's file.
    denovo = tmp_path / "out" / "trio_denovo.vcf.gz"
    assert _ids(denovo, "chr1:89000-91000") == ["second"]


def test_trio_needs_all_three_and_samples(tmp_path):
    child = _vcf(tmp_path / "child.vcf.gz", ["100 x A G 0/1:99"])
    with pytest.raises(WGSExtractError, match="--proband.*--vcf-input.*--input"):
        run_wgsextract("vcf", "trio", "--mother", child, "--father", child)
    with pytest.raises(WGSExtractError, match="--mother, and --father"):
        run_wgsextract("vcf", "trio", "--proband", child, "--mother", child)

    sites_only = tmp_path / "sites.vcf"
    sites_only.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=100000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nchr1\t100\t.\tA\tG\t50\t.\t.\n",
        encoding="utf-8",
    )
    with pytest.raises(WGSExtractError, match="no samples"):
        run_wgsextract(
            "vcf", "trio", "--proband", child, "--mother", str(sites_only),
            "--father", child, "--outdir", str(tmp_path / "out"),
        )  # fmt: skip
    # The plain VCF is bgzipped to be read, but never beside itself: the
    # folder holding a user's inputs is not written.
    assert not list(tmp_path.glob("sites.vcf.*"))


def test_trio_reports_high_impact_counts_when_annotated(tmp_path, caplog):
    csq = (
        '##INFO=<ID=CSQ,Number=.,Type=String,Description="Consequence '
        'annotations from Ensembl VEP. Format: Allele|IMPACT">\n'
    )
    child = tmp_path / "child.vcf"
    child.write_text(
        HEADER
        + csq
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        + "chr1\t100\thigh\tA\tG\t50\tPASS\tCSQ=G|HIGH\tGT:GQ\t0/1:99\n"
        + "chr1\t200\tlow\tA\tG\t50\tPASS\tCSQ=G|LOW\tGT:GQ\t0/1:99\n",
        encoding="utf-8",
    )
    parent = ["100 . A . 0/0:99", "200 . A . 0/0:99"]
    files = (
        bgzip_index(child),
        _vcf(tmp_path / "mother.vcf.gz", parent),
        _vcf(tmp_path / "father.vcf.gz", parent),
    )
    with caplog.at_level(logging.INFO):
        _run_trio(files, tmp_path / "out")
    assert "DENOVO results: 2 total variants, 1 HIGH impact" in caplog.text


def _many(start: int, gt: str) -> list[str]:
    return [f"{start + 10 * i} v{i} A G {gt}" for i in range(120)]


@pytest.mark.parametrize(
    ("mother_gq", "count", "warned"),
    [
        (5, 120, True),  # GQ-0-like reference calls: inherited variants slip in
        (99, 120, False),  # confident reference calls
        (5, 99, True),  # even one weak reference cannot establish inheritance
    ],
)
def test_838_weak_parental_reference_is_inconclusive_not_denovo(
    tmp_path, caplog, mother_gq, count, warned
):
    child = [f"{100 + 10 * i} v{i} A G 0/1:99" for i in range(count)]
    mother = [f"{100 + 10 * i} . A . 0/0:{mother_gq}" for i in range(count)]
    father = [f"{100 + 10 * i} . A . 0/0:99" for i in range(count)]
    with caplog.at_level(logging.WARNING):
        _run_trio(_trio(tmp_path, child, mother, father), tmp_path / "out")
    assert len(_ids(tmp_path / "out" / "trio_denovo.vcf.gz")) == (
        0 if warned else count
    )
    assert len(_ids(tmp_path / "out" / "trio_denovo_inconclusive.vcf.gz")) == (
        count if warned else 0
    )
    assert ("inconclusive inheritance" in caplog.text) == warned
    if warned:
        assert f"{count:,} denovo candidates" in caplog.text


def test_parental_reference_block_starting_at_the_site_counts_as_reference(
    tmp_path,
):
    # A gVCF block that begins at the child's variant merges as the parent's 0/0.
    files = _trio(
        tmp_path,
        child=["1000 denovo A G 0/1:99"],
        mother=["1000 . A <NON_REF> 0/0:99|END=2000"],
        father=["1000 . A <NON_REF> 0/0:99|END=2000"],
    )
    _run_trio(files, tmp_path / "out")
    assert _ids(tmp_path / "out" / "trio_denovo.vcf.gz") == ["denovo"]


def test_838_sparse_parent_vcf_is_inconclusive_in_denovo_and_comphet(tmp_path):
    files = _trio(
        tmp_path,
        child=["100 denovo A G 0/1:99", "200 comphet A G 0/1:99"],
        # Variants-only VCFs: no hom-ref records.
        mother=["200 . A G 0/1:99"],
        father=["900 . C T 0/1:99"],
    )
    _run_trio(files, tmp_path / "out", "--mode", "all")
    assert _ids(tmp_path / "out" / "trio_denovo.vcf.gz") == []
    assert _ids(tmp_path / "out" / "trio_comphet.vcf.gz") == []
    assert _ids(tmp_path / "out" / "trio_denovo_inconclusive.vcf.gz") == ["denovo"]
    assert _ids(tmp_path / "out" / "trio_comphet_inconclusive.vcf.gz") == [
        "denovo",
        "comphet",
    ]


@pytest.fixture(scope="module")
def _missing_parent_fixed(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[str, str]:
    root = tmp_path_factory.mktemp("trio-missing-parent")
    return (
        _vcf(root / "child.vcf.gz", ["100 candidate A G 0/1:99"]),
        _vcf(root / "father.vcf.gz", ["100 . A . 0/0:99"]),
    )


@pytest.mark.parametrize("gt", ["./.", "0/.", "./1", "0/0"])
@pytest.mark.parametrize("gq", [".", "5", "99"])
def test_838_missing_partial_or_unassessed_parent_is_reported_inconclusive(
    tmp_path, _missing_parent_fixed, gt, gq
):
    from wgsextract_cli import api
    from wgsextract_cli.core import personal_report

    child, father = _missing_parent_fixed
    mother = _vcf(tmp_path / "mother.vcf.gz", [f"100 . A G {gt}:{gq}"])
    out = tmp_path / "out"
    result = api.vcf.trio(
        api.VcfTrioParams(
            proband=Path(child), mother=Path(mother), father=Path(father), outdir=out
        )
    )
    confident = gt == "0/0" and gq == "99"
    assert result.status == "ok"
    assert _ids(out / "trio_denovo.vcf.gz") == (["candidate"] if confident else [])
    unresolved = out / "trio_denovo_inconclusive.vcf.gz"
    assert _ids(unresolved) == ([] if confident else ["candidate"])
    if not confident:
        assert result.metrics["denovo_inconclusive_variants"] == 1
        assert "inconclusive_parent_genotypes" in {w.code for w in result.warnings}
        query = [
            read_vcf_gt(row, i)
            for row in read_vcf_rows(unresolved)
            for i in range(len(row) - 9)
        ]
        assert query == ["0/1", gt, "0/0"]
        report = personal_report.build_report(out)
        assert "inconclusive inheritance" in personal_report.render_markdown(report)


def test_a_parents_other_allele_does_not_hide_a_denovo(tmp_path):
    files = _trio(
        tmp_path,
        child=["100 denovo A T 0/1:99"],
        mother=["100 . A G 0/1:99"],
        father=["100 . A . 0/0:99"],
    )
    _run_trio(files, tmp_path / "out", "--mode", "all")
    assert _ids(tmp_path / "out" / "trio_comphet.vcf.gz") == []
    assert _ids(tmp_path / "out" / "trio_denovo.vcf.gz") == ["denovo"]


@pytest.fixture(scope="module")
def _joint_family_vcf(tmp_path_factory: pytest.TempPathFactory) -> str:
    root = tmp_path_factory.mktemp("trio-joint-family")
    return fast_bgzip_index_text(
        root / "family.vcf.gz",
        HEADER
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tDAD\tKID\tMOM\n"
        + "chr1\t100\tcandidate\tA\tG\t50\tPASS\t.\tGT:GQ\t0/0:99\t0/1:99\t0/0:99\n",
    )


@pytest.mark.parametrize("selection", ["correct", "implicit", "absent", "duplicate"])
def test_1897_joint_vcf_roles_follow_selected_sample_names(
    tmp_path: Path, _joint_family_vcf: str, selection: str
) -> None:
    from wgsextract_cli.main import main

    family = _joint_family_vcf
    files = (family, family, family)
    out = tmp_path / "out"
    args = [
        "--proband-sample", "KID", "--mother-sample", "MOM", "--father-sample", "DAD",
    ]  # fmt: skip
    if selection == "correct":
        import json

        main([
            "vcf", "trio", "--proband", family, "--mother", family, "--father", family,
            "--outdir", str(out), *args,
        ])  # fmt: skip
        assert _ids(out / "trio_denovo.vcf.gz") == ["candidate"]
        metrics = json.loads(
            (out / "manifests" / "trio.manifest.json").read_text(encoding="utf-8")
        )["metrics"]
        assert [metrics[f"{role}_sample"] for role in ("proband", "mother", "father")] == [
            "KID", "MOM", "DAD",
        ]  # fmt: skip
        return
    if selection == "implicit":
        args = args[2:]
        message = "--proband-sample"
    elif selection == "absent":
        args[1] = "UNKNOWN"
        message = "no sample named 'UNKNOWN'"
    else:
        args[1] = "MOM"
        message = "select the same sample 'MOM'"
    with pytest.raises(WGSExtractError, match=message):
        _run_trio(files, out, *args)
    assert not (out / "trio_denovo.vcf.gz").exists()


def test_1897_failed_child_calls_do_not_enter_denovo_file_or_count(
    tmp_path: Path,
) -> None:
    from wgsextract_cli import api

    child_rows = [
        ("passing", "PASS", "0/1:99:PASS"),
        ("site_failed", "LowQual", "0/1:99:PASS"),
        ("genotype_failed", "PASS", "0/1:99:LowQual"),
        ("partial", "PASS", "./1:99:PASS"),
        ("no_call", "PASS", "./.:99:PASS"),
        ("weak", "PASS", "0/1:1:PASS"),
        ("no_gq", "PASS", "0/1:.:PASS"),
        ("parent_failed_site", "PASS", "0/1:99:PASS"),
        ("site_not_filtered", ".", "0/1:99:."),
    ]
    files = {}
    for role in ("proband", "mother", "father"):
        plain = tmp_path / f"{role}.vcf"
        rows = []
        for pos, (vid, site_filter, fmt) in enumerate(child_rows, start=100):
            if role != "proband":
                site_filter = (
                    "LowQual"
                    if role == "mother" and vid == "parent_failed_site"
                    else "PASS"
                )
                vid, fmt = ".", "0/0:99:PASS"
            rows.append(
                f"chr1\t{pos}\t{vid}\tA\tG\t50\t{site_filter}\t.\tGT:GQ:FT\t{fmt}\n"
            )
        plain.write_text(
            HEADER.replace("ID=GQ,Number=1", "Number=1,ID=GQ")
            + '##FILTER=<ID=LowQual,Description="Low quality">\n'
            + '##FORMAT=<Number=1,ID=FT,Type=String,Description="Genotype filter">\n'
            + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{role}\n"
            + "".join(rows),
            encoding="utf-8",
        )
        files[role] = Path(bgzip_index(plain))
    out = tmp_path / "out"
    result = api.vcf.trio(
        api.VcfTrioParams(
            outdir=out,
            proband=files["proband"],
            mother=files["mother"],
            father=files["father"],
        )
    )
    assert _ids(out / "trio_denovo.vcf.gz") == ["passing", "site_not_filtered"]
    assert result.metrics["denovo_variants"] == 2
    assert _ids(out / "trio_denovo_inconclusive.vcf.gz") == ["parent_failed_site"]


# --- vcf filter -----------------------------------------------------------------


def test_filter_keeps_the_region_and_expression_outside_gaps(tmp_path):
    vcf = _vcf(
        tmp_path / "s.vcf.gz",
        [
            "100 low_qual_gt A G 0/1:5",
            "150 in_gap A G 0/1:99",
            "300 kept A G 0/1:99",
            "90000 outside A G 0/1:99",
        ],
    )
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\n" + "A" * 100000 + "\n", encoding="utf-8")
    (tmp_path / "ref_nbin.csv").write_text(
        "#SN\tBinID\tStart\tSize\nchr1\t1\t139\t20\nmalformed line\n"
        "chr1\t2\tnot-a-number\t5\n",
        encoding="utf-8",
    )
    run_wgsextract(
        "vcf", "filter", "--vcf-input", vcf, "--ref", str(ref), "--region",
        "chr1:1-1000", "--expr", "GQ>=20", "--exclude-near-gaps",
        "--outdir", str(tmp_path / "out"),
    )  # fmt: skip
    assert _ids(tmp_path / "out" / "filtered.vcf.gz") == ["kept"]


def test_filter_without_gap_sidecar_warns_and_keeps_everything(tmp_path, caplog):
    vcf = _vcf(tmp_path / "s.vcf.gz", ["150 a A G 0/1:99"])
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\n" + "A" * 1000 + "\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        run_wgsextract(
            "vcf", "filter", "--vcf-input", vcf, "--ref", str(ref),
            "--exclude-near-gaps", "--outdir", str(tmp_path / "out"),
        )  # fmt: skip
    assert "_nbin.csv) not found" in caplog.text
    assert _ids(tmp_path / "out" / "filtered.vcf.gz") == ["a"]


def test_rerunning_filter_replaces_the_index(tmp_path):
    vcf = _vcf(tmp_path / "s.vcf.gz", ["100 left A G 0/1:99", "90000 right A G 0/1:99"])
    out = tmp_path / "out"
    for region in ("chr1:1-1000", "chr1:89000-91000"):
        run_wgsextract(
            "vcf", "filter", "--vcf-input", vcf, "--region", region,
            "--outdir", str(out),
        )  # fmt: skip
    assert _ids(out / "filtered.vcf.gz", "chr1:89000-91000") == ["right"]


@pytest.fixture(scope="module")
def _covering_gvcf_fixed(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, str, str]:
    from tests.htslib_helpers import write_fasta

    root = tmp_path_factory.mktemp("trio-covering-gvcf")
    ref = write_fasta(root / "ref.fa", {"chr1": "T" * 1200})
    block = '##ALT=<ID=NON_REF,Description="Any other allele">\n'
    child = _vcf(root / "child.vcf.gz", ["500 candidate T A 0/1:50"], length=1200)
    father = _vcf(
        root / "father.vcf.gz",
        ["100 . T <NON_REF> 0/0:99|END=1000"],
        header=block,
        length=1200,
    )
    return ref, child, father


@pytest.mark.parametrize("genotype", ["./.:99", "0/.:99", "0/0:5", "0/0:."])
def test_838_covering_gvcf_parent_block_preserves_inconclusive_state(
    tmp_path, _covering_gvcf_fixed, genotype
):
    ref, child, father = _covering_gvcf_fixed
    block = '##ALT=<ID=NON_REF,Description="Any other allele">\n'
    mother = _vcf(
        tmp_path / "mother.vcf.gz",
        [f"100 . T <NON_REF> {genotype}|END=1000"],
        header=block,
        length=1200,
    )
    out = tmp_path / "out"
    _run_trio((child, mother, father), out, "--ref", str(ref))
    assert _ids(out / "trio_denovo.vcf.gz") == []
    assert _ids(out / "trio_denovo_inconclusive.vcf.gz") == ["candidate"]


def test_838_parent_without_gq_field_is_unassessed(tmp_path):
    files = []
    for role, gt in (("child", "0/1"), ("mother", "0/0"), ("father", "0/0")):
        plain = tmp_path / f"{role}.vcf"
        plain.write_text(
            "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=100000>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{role}\n"
            f"chr1\t100\tcandidate\tA\tG\t50\tPASS\t.\tGT\t{gt}\n",
            encoding="utf-8",
        )
        files.append(bgzip_index(plain))
    out = tmp_path / "out"
    _run_trio(files, out)
    assert _ids(out / "trio_denovo.vcf.gz") == []
    assert _ids(out / "trio_denovo_inconclusive.vcf.gz") == ["candidate"]


def _ft_vcf(path: Path, role: str, genotypes: tuple[str, str], ft: str) -> str:
    return fast_bgzip_index_text(
        path,
        HEADER
        + '##FORMAT=<ID=FT,Number=1,Type=String,Description="Genotype filter">\n'
        + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{role}\n"
        + "".join(
            f"chr1\t{pos}\t{vid}\tA\tG\t50\tPASS\t.\tGT:GQ:FT\t{gt}:99:{ft}\n"
            for pos, vid, gt in zip(
                (100, 200), ("denovo", "comphet"), genotypes, strict=True
            )
        ),
    )


@pytest.fixture(scope="module")
def _filtered_parent_fixed(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[str, str]:
    root = tmp_path_factory.mktemp("trio-filtered-parent")
    return (
        _ft_vcf(root / "child.vcf.gz", "child", ("0/1", "0/1"), "PASS"),
        _ft_vcf(root / "father.vcf.gz", "father", ("0/0", "0/0"), "PASS"),
    )


@pytest.mark.parametrize("parent_filter", ["PASS", ".", "LowDP", "LowDP;LowGQ"])
def test_838_filtered_parent_is_inconclusive_despite_high_gq(
    tmp_path, _filtered_parent_fixed, parent_filter
):
    child, father = _filtered_parent_fixed
    mother = _ft_vcf(
        tmp_path / "mother.vcf.gz", "mother", ("0/0", "0/1"), parent_filter
    )
    files = [child, mother, father]
    out = tmp_path / "out"
    _run_trio(files, out, "--mode", "all")
    passed = parent_filter in ("PASS", ".")
    assert _ids(out / "trio_denovo.vcf.gz") == (["denovo"] if passed else [])
    assert _ids(out / "trio_comphet.vcf.gz") == (["comphet"] if passed else [])
    assert _ids(out / "trio_denovo_inconclusive.vcf.gz") == (
        [] if passed else ["denovo", "comphet"]
    )
    assert _ids(out / "trio_comphet_inconclusive.vcf.gz") == (
        [] if passed else ["denovo", "comphet"]
    )


@pytest.mark.parametrize("alias", ["original", "prepared", "hardlink"])
def test_838_inconclusive_output_cannot_overwrite_a_trio_input(tmp_path, alias):
    import os

    files = list(
        _trio(
            tmp_path,
            child=["100 candidate A G 0/1:99"],
            mother=["100 . A G ./.:."],
            father=["100 . A G ./.:."],
        )
    )
    output = tmp_path / "trio_denovo_inconclusive.vcf.gz"
    if alias == "prepared":
        import gzip

        plain = output.with_suffix("")
        with gzip.open(files[0], "rt", encoding="utf-8") as source:
            plain.write_text(source.read(), encoding="utf-8")
        files[0] = str(plain)
    elif alias == "original":
        Path(files[0]).rename(output)
        Path(files[0] + ".tbi").rename(str(output) + ".tbi")
        files[0] = str(output)
    else:
        os.link(files[1], output)
    before = [Path(path).read_bytes() for path in files]
    if alias == "prepared":
        # A plain VCF's bgzipped copy is made in temporary work, not beside
        # it, so the output named like that copy overwrites no input.
        _run_trio(files, tmp_path)
        assert [Path(path).read_bytes() for path in files] == before
        assert _ids(output) == ["candidate"]
        return
    with pytest.raises(WGSExtractError, match="overwrite its input"):
        _run_trio(files, tmp_path)
    assert [Path(path).read_bytes() for path in files] == before
    assert _ids(files[0]) == ["candidate"]
    assert not (tmp_path / "trio_denovo.vcf.gz").exists()


@pytest.fixture(scope="module")
def _normalize_contig_refs(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, Path]:
    from tests.htslib_helpers import write_fasta

    root = tmp_path_factory.mktemp("trio-norm-refs")
    refs: dict[str, Path] = {}
    for idx, contig in enumerate(
        ("11_KI270721v1_random", "Un_KI270302v1", "6_GL000250v2_alt")
    ):
        slot = root / f"r{idx}"
        slot.mkdir()
        refs[contig] = write_fasta(
            slot / "ref.fa", {"chr1": "T" * 1200, f"chr{contig}": "T" * 1200}
        )
    return refs


@pytest.mark.parametrize(
    ("contig", "proband_prefix", "gvcf"),
    [
        ("11_KI270721v1_random", "chr", True),
        ("Un_KI270302v1", "chr", True),
        ("6_GL000250v2_alt", "", True),
        ("11_KI270721v1_random", "chr", False),
    ],
)
def test_trio_normalizes_parent_contigs_without_proband_records(
    tmp_path, _normalize_contig_refs, contig, proband_prefix, gvcf
):
    ref = _normalize_contig_refs[contig]
    child = _vcf(
        tmp_path / "child.vcf.gz",
        ["500 dn T A 0/1:50"],
        header=f"##contig=<ID={proband_prefix}{contig},length=1200>\n",
        chrom=f"{proband_prefix}1",
        length=1200,
    )
    parents = []
    for role in ("mother", "father"):
        alt, info = ("<*>", "END=1000") if gvcf else (".", ".")
        parents.append(
            fast_bgzip_index_text(
                tmp_path / f"{role}.vcf.gz",
                HEADER.replace("ID=chr1,length=100000", "ID=1,length=1200")
                + f"##contig=<ID={contig},length=1200>\n"
                + ('##ALT=<ID=*,Description="Any other allele">\n' if gvcf else "")
                + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{role}\n"
                + f"1\t500\t.\tT\t{alt}\t50\tPASS\t{info}\tGT:GQ\t0/0:40\n"
                + f"{contig}\t100\t.\tT\t{alt}\t50\tPASS\t{info}\tGT:GQ\t0/0:40\n",
            )
        )
    out = tmp_path / "out"
    # #1895: a bare proband contig is renamed before the gVCF merge.
    region = ["--region", "chr1:500"] if not proband_prefix and gvcf else []
    _run_trio((child, *parents), out, *(["--ref", str(ref)] if gvcf else []), *region)
    output = out / "trio_denovo.vcf.gz"
    assert _ids(output) == ["dn"]
    query = "\n".join(
        " ".join([row[0], *(read_vcf_gt(row, i) for i in range(len(row) - 9))])
        for row in read_vcf_rows(output)
    )
    assert query == "chr1 0/1 0/0 0/0"
    with gzip.open(output, "rt", encoding="utf-8") as stream:
        header = "".join(line for line in stream if line.startswith("#"))
    assert f"##contig=<ID=chr{contig}," in header
    assert f"##contig=<ID={contig}," not in header


def _multi_contig_vcf(
    path: Path,
    contigs: list[tuple[str, int]],
    rows: list[str],
    sample: str = "S",
) -> str:
    """Multi-contig bgzipped/indexed single-sample VCF; rows are
    'CHROM POS ID REF ALT GT:GQ'."""
    contig_lines = "".join(
        f"##contig=<ID={name},length={length}>\n" for name, length in contigs
    )
    body = []
    for row in rows:
        chrom, pos, vid, ref, alt, fmt = row.split()
        body.append(f"{chrom}\t{pos}\t{vid}\t{ref}\t{alt}\t50\tPASS\t.\tGT:GQ\t{fmt}")
    text = (
        "##fileformat=VCFv4.2\n"
        + contig_lines
        + '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        + '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
        + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample}\n"
        + "".join(line + "\n" for line in body)
    )
    return fast_bgzip_index_text(path, text)


def test_2639_trio_vcf_keeps_hemizygous_x_linked_calls(tmp_path: Path) -> None:
    """#2639: VCF trio keeps non-PAR X hemizygous calls (including maternal
    X-linked recessive in a son regardless of father's genotype) and rejects
    haploid calls on PAR X, autosomes, and chrM."""
    contigs = [("chr1", 248_956_422), ("chrX", 156_040_895), ("chrM", 16_569)]

    son_dir = tmp_path / "son"
    son_dir.mkdir()
    son_files = (
        _multi_contig_vcf(
            son_dir / "child.vcf.gz",
            contigs,
            [
                # PAR1 negative controls (inside GRCh38 PAR1 <= 2,781,479).
                "chrX 100000 par1_hemi_dn A G 1:99",
                "chrX 100100 par1_hemi_dn_weak A G 1:99",
                # Non-PAR X positive controls.
                "chrX 5000100 hemi_dn A G 1:99",
                "chrX 5000200 hemi_dn_weak A G 1:99",
                "chrX 5000300 xlinked_rec_ref_father A G 1:99",
                "chrX 5000400 xlinked_rec_alt_father A G 1:99",
                # PAR2 negative control (inside GRCh38 PAR2 >= 155,701,383).
                "chrX 155800000 par2_xlinked_rec A G 1:99",
                # Mitochondrial haploid negative controls.
                "chrM 100 chrm_hemi_dn A G 1:99",
                "chrM 200 chrm_hemi_dn_weak A G 1:99",
                "chrM 300 chrm_hemi_rec A G 1:99",
            ],
        ),
        _multi_contig_vcf(
            son_dir / "mother.vcf.gz",
            contigs,
            [
                "chrX 100000 . A . 0/0:99",
                "chrX 100100 . A . 0/0:5",
                "chrX 5000100 . A . 0/0:99",
                "chrX 5000200 . A . 0/0:5",
                "chrX 5000300 . A G 0/1:99",
                "chrX 5000400 . A G 0/1:99",
                "chrX 155800000 . A G 0/1:99",
                "chrM 100 . A . 0/0:99",
                "chrM 200 . A . 0/0:5",
                "chrM 300 . A G 0/1:99",
            ],
        ),
        _multi_contig_vcf(
            son_dir / "father.vcf.gz",
            contigs,
            [
                "chrX 100000 . A . 0:99",
                "chrX 100100 . A . 0:99",
                "chrX 5000100 . A . 0:99",
                "chrX 5000200 . A . 0:99",
                "chrX 5000300 . A . 0:99",
                "chrX 5000400 . A G 1:99",
                "chrX 155800000 . A . 0:99",
                "chrM 100 . A . 0/0:99",
                "chrM 200 . A . 0/0:99",
                "chrM 300 . A . 0/0:99",
            ],
        ),
    )
    son_out = son_dir / "out"
    _run_trio(son_files, son_out, "--mode", "all")
    assert _ids(son_out / "trio_denovo.vcf.gz") == ["hemi_dn"]
    assert _ids(son_out / "trio_denovo_inconclusive.vcf.gz") == ["hemi_dn_weak"]
    assert _ids(son_out / "trio_recessive.vcf.gz") == [
        "xlinked_rec_ref_father",
        "xlinked_rec_alt_father",
    ]

    daughter_dir = tmp_path / "daughter"
    daughter_dir.mkdir()
    daughter_files = (
        _multi_contig_vcf(
            daughter_dir / "child.vcf.gz",
            contigs,
            [
                # Autosomal haploid-father negative controls.
                "chr1 100 chr1_haploid_father_rec A G 1/1:99",
                "chr1 200 chr1_haploid_father_comphet A G 0/1:99",
                "chr1 300 chr1_haploid_father_uncertain A G 0/1:99",
                # PAR1 haploid-father negative controls.
                "chrX 100000 par1_haploid_father_rec A G 1/1:99",
                "chrX 100100 par1_haploid_father_comphet A G 0/1:99",
                "chrX 100200 par1_haploid_father_uncertain A G 0/1:99",
                # Non-PAR X positive controls and diploid hom-alt father negatives.
                "chrX 5000100 daughter_rec A G 1/1:99",
                "chrX 5000200 daughter_comphet_pat A G 0/1:99",
                "chrX 5000300 daughter_comphet_uncertain A G 0/1:99",
                "chrX 5000400 auto_hom_father_rec A G 1/1:99",
                "chrX 5000500 auto_hom_father_het A G 0/1:99",
            ],
        ),
        _multi_contig_vcf(
            daughter_dir / "mother.vcf.gz",
            contigs,
            [
                "chr1 100 . A G 0/1:99",
                "chr1 200 . A . 0/0:99",
                "chr1 300 . A G ./.:.",
                "chrX 100000 . A G 0/1:99",
                "chrX 100100 . A . 0/0:99",
                "chrX 100200 . A G ./.:.",
                "chrX 5000100 . A G 0/1:99",
                "chrX 5000200 . A . 0/0:99",
                "chrX 5000300 . A G ./.:.",
                "chrX 5000400 . A G 0/1:99",
                "chrX 5000500 . A . 0/0:99",
            ],
        ),
        _multi_contig_vcf(
            daughter_dir / "father.vcf.gz",
            contigs,
            [
                "chr1 100 . A G 1:99",
                "chr1 200 . A G 1:99",
                "chr1 300 . A G 1:99",
                "chrX 100000 . A G 1:99",
                "chrX 100100 . A G 1:99",
                "chrX 100200 . A G 1:99",
                "chrX 5000100 . A G 1:99",
                "chrX 5000200 . A G 1:99",
                "chrX 5000300 . A G 1:99",
                "chrX 5000400 . A G 1/1:99",
                "chrX 5000500 . A G 1/1:99",
            ],
        ),
    )
    daughter_out = daughter_dir / "out"
    _run_trio(daughter_files, daughter_out, "--mode", "all")
    assert _ids(daughter_out / "trio_recessive.vcf.gz") == ["daughter_rec"]
    assert _ids(daughter_out / "trio_comphet.vcf.gz") == ["daughter_comphet_pat"]
    assert _ids(daughter_out / "trio_comphet_inconclusive.vcf.gz") == [
        "daughter_comphet_uncertain"
    ]


def test_vcf_input_non_canonical_end_matches_bcftools(tmp_path: Path) -> None:
    """Non-canonical INFO/END values such as END=+20 must delegate to bcftools
    so gVCF classification stays identical to HTSlib."""
    from wgsextract_cli.core.utils import run_command
    from wgsextract_cli.core.vcf_input import is_gvcf

    vcf = tmp_path / "signed_end.vcf"
    vcf.write_text(
        HEADER
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        + "chr1\t10\t.\tA\t.\t50\tPASS\tEND=+20\tGT:GQ\t0/0:99\n",
        encoding="utf-8",
        newline="\n",
    )
    queried = run_command(
        [
            "bcftools",
            "query",
            "--allow-undef-tags",
            "-f",
            "%POS\t%ALT\t%INFO/END\n",
            str(vcf),
        ],
        capture_output=True,
    ).stdout.strip()
    pos, alt, end = queried.split("\t")
    expected = alt == "." and end.isdecimal() and int(end) >= int(pos)
    assert expected is True
    assert is_gvcf(str(vcf)) is expected


def test_vcf_input_non_format_ninth_column_falls_back_to_bcftools(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """A #CHROM header whose 9th column is not FORMAT must fall back to
    HTSlib/bcftools instead of being accepted by the fast text scanner."""
    from wgsextract_cli.core.utils import ToolExecutionError
    from wgsextract_cli.core.vcf_input import is_gvcf

    bad = tmp_path / "bad_col9.vcf"
    bad.write_text(
        HEADER
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tGT\tSample\n"
        + "chr1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(
        ToolExecutionError, match="FORMAT is missing|could not parse header"
    ):
        is_gvcf(str(bad))
    capfd.readouterr()
    with pytest.raises(ToolExecutionError, match="bcftools failed"):
        is_gvcf(str(bad), header=HEADER)
    assert "FORMAT is missing" in capfd.readouterr().err
