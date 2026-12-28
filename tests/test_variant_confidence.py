"""Confidence labels on ClinVar, rare-variant and discovery findings (#337),
checked through the commands' outputs: the labelled VCF, the TSV and the
result manifest."""

import csv
import gc
import io
import json
import warnings
from functools import cache
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_tools, sam_to_bam
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    cached_lazy_parser,
    fast_bgzip_bytes,
    fast_bgzip_index_text,
    read_vcf_info,
    read_vcf_rows,
)
from wgsextract_cli.cli.dispatch import dispatch_command
from wgsextract_cli.cli.parser import parse_args
from wgsextract_cli.commands.workflow._results import run_discovery_filter
from wgsextract_cli.core import results
from wgsextract_cli.core.utils import UsageError, run_command
from wgsextract_cli.core.variant_confidence import (
    Thresholds,
    clinical_count,
    label_records,
    label_vcf,
)

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")
needs_bcftools = needs_tools("bcftools", "bgzip", "tabix")
HG38_CHR1 = 248956422


@pytest.fixture(scope="module")
def _confidence_xdg_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("confidence-xdg-cache")


@pytest.fixture(autouse=True)
def _share_confidence_xdg_cache(
    monkeypatch: pytest.MonkeyPatch, _confidence_xdg_cache: Path
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(_confidence_xdg_cache))
    install_fast_htslib_queries(monkeypatch)


@cache
def _result_validator() -> Draft202012Validator:
    return Draft202012Validator(results.load_schema())


FORMATS = {
    "GT": "String",
    "AD": "Integer",
    "DP": "Integer",
    "GQ": "Integer",
    "PL": "Integer",
    "VAF": "Float",
}
INFOS = {
    "CLNSIG": "String",
    "CLNDN": "String",
    "GNOMAD_AF": "Float",
    "DP4": "Integer",
    "MQ": "Float",
    "QD": "Float",
}


def _text(
    rows: list[str], *, header: str = "", contig: str = "chr1", mq: str = "MQ"
) -> str:
    """One-sample VCF text; each row is space-separated from POS onwards."""
    return (
        "##fileformat=VCFv4.2\n"
        + header
        + f"##contig=<ID={contig},length={HG38_CHR1}>\n"
        + "".join(
            f'##FILTER=<ID={name},Description="{name}">\n'
            for name in ("RefCall", "LowQual")
        )
        + "".join(
            f'##INFO=<ID={tag},Number=.,Type={kind},Description="{mq if tag == "MQ" else tag}">\n'
            for tag, kind in INFOS.items()
        )
        + "".join(
            f'##FORMAT=<ID={tag},Number=.,Type={kind},Description="{tag}">\n'
            for tag, kind in FORMATS.items()
        )
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        + "".join(f"{contig}\t" + "\t".join(r.split()) + "\n" for r in rows)
    )


def test_1103_native_encoded_haploid_variants_use_published_policy():
    """#1103: a native 1/1 at 7x is moderate off PAR, low inside PAR."""
    from wgsextract_cli.core.reference_evidence import POLICY_HEADER_KEY, Provenance

    provenance = Provenance(
        "deepvariant",
        "wgse-deepvariant 0.4.0",
        "gq",
        ploidy="chrX:1-40=1,chrX:61-100=1",
    )
    text = _text(
        [
            "20 . A C 50 PASS . GT:DP:GQ:AD 1/1:7:50:0,7",
            "50 . A C 50 PASS . GT:DP:GQ:AD 1/1:7:50:0,7",
            "60 . AC A 50 PASS . GT:DP:GQ:AD 1/1:7:50:0,7",
            "80 . A C 50 PASS . GT:DP:GQ:AD 1/1:7:50:0,7",
        ],
        header=provenance.header(key=POLICY_HEADER_KEY) + "\n",
        contig="chrX",
    )
    labelled = [
        row
        for row in label_records(
            text.splitlines(),
            Thresholds(
                min_depth=10,
                high_depth=20,
                min_gq=20,
                high_gq=30,
            ),
        )
        if isinstance(row, str) and not row.startswith("#")
    ]
    assert [row.split("\t")[7].split(";")[0] for row in labelled] == [
        "WGSE_CONF=moderate",
        "WGSE_CONF=low",
        "WGSE_CONF=low",
        "WGSE_CONF=moderate",
    ]
    assert all("low_depth" not in row for row in (labelled[0], labelled[3]))
    assert all("low_depth" in row for row in (labelled[1], labelled[2]))


def _vcf(path: Path, rows: list[str], **kwargs: str) -> str:
    return fast_bgzip_index_text(path, _text(rows, **kwargs))


def _labels(vcf: str | Path) -> list[str]:
    labelled = []
    for row in read_vcf_rows(vcf):
        info = read_vcf_info(row)
        conf = info.get("WGSE_CONF", ".")
        reasons = info.get("WGSE_CONF_REASONS", ".")
        labelled.append(f"{row[1]}:{conf}:{reasons}")
    return labelled


@needs_bcftools
def test_1473_variant_confidence_closes_subprocess_pipes(tmp_path: Path) -> None:
    source = _vcf(tmp_path / "sample.vcf.gz", ["100 . A G 50 PASS . GT 0/1"])
    labelled = tmp_path / "labelled.vcf.gz"
    thresholds = Thresholds(min_depth=10, high_depth=20, min_gq=20, high_gq=30)
    gc.collect()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        summary = label_vcf(source, labelled, thresholds)
        gc.collect()

    # #1683: subprocess pipes are file streams named by a descriptor, not sockets.
    assert not [
        w.message
        for w in caught
        if issubclass(w.category, ResourceWarning)
        and isinstance(w.source, io.IOBase)
        and isinstance(getattr(w.source, "name", None), int)
    ]
    assert summary.carried == 1
    assert [row.split(":")[0] for row in _labels(labelled)] == ["100"]


@needs_bcftools
def test_1248_item_3_split_reference_record_keeps_confidence_for_both_alts(tmp_path):
    source = _vcf(
        tmp_path / "sample.vcf.gz",
        ["100 . A G,T 50 PASS . GT:AD:DP:GQ 0/0:14,0,0:14:99"],
    )
    labelled = tmp_path / "labelled.vcf.gz"
    thresholds = Thresholds(min_depth=10, high_depth=20, min_gq=20, high_gq=30)
    summary = label_vcf(source, labelled, thresholds, include_reference=True)
    assert summary.carried == 1

    split = tmp_path / "split.vcf"
    run_command(["bcftools", "norm", "-m", "-any", "-o", str(split), str(labelled)])
    queried = run_command(
        ["bcftools", "query", "-f", "%ALT:%WGSE_CONF:%WGSE_CONF_REASONS\n", str(split)],
        capture_output=True,
    )
    assert queried.stdout.splitlines() == [
        "G:moderate:moderate_depth",
        "T:moderate:moderate_depth",
    ]


def _table(path: Path) -> list[dict[str, str]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    assert any("not whether a variant causes disease" in ln for ln in lines[:4])
    return list(
        csv.DictReader((ln for ln in lines if not ln.startswith("#")), delimiter="\t")
    )


@pytest.fixture(scope="module")
def _shared_calls_clinvar_and_ref(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[str, Path] | None:
    from tests.reference_fixture_helpers import reference_for_vcf
    from wgsextract_cli.core.dependencies import get_tool_path

    if not all(
        get_tool_path(tool) for tool in ("bcftools", "bgzip", "tabix", "samtools")
    ):
        return None
    root = tmp_path_factory.mktemp("confidence-shared")
    sites = [line.split()[:4] for line in CALLS]
    clinvar = _vcf(
        root / "clinvar.vcf.gz",
        [
            f"{pos} {i} {ref} {alt} . . CLNSIG=Pathogenic;CLNDN=Disease_{i} GT 0/1"
            for i, (pos, _, ref, alt) in enumerate(sites)
        ],
    )
    sample = _vcf(root / "calls.vcf.gz", CALLS)
    ref = reference_for_vcf(root / "ref.fa.gz", sample, clinvar)
    return clinvar, ref


_SHARED_CLINVAR: str | None = None
_SHARED_REF: Path | None = None


@pytest.fixture(autouse=True)
def _bind_shared_clinvar(
    _shared_calls_clinvar_and_ref: tuple[str, Path] | None,
) -> None:
    global _SHARED_CLINVAR, _SHARED_REF
    if _shared_calls_clinvar_and_ref is None:
        _SHARED_CLINVAR, _SHARED_REF = None, None
    else:
        _SHARED_CLINVAR, _SHARED_REF = _shared_calls_clinvar_and_ref


def _run(tmp_path: Path, *argv: str) -> dict:
    """Run an ``annotate`` command as `wgsextract` does and return its manifest."""
    if argv[0] == "clinvar":
        from tests.reference_fixture_helpers import reference_for_vcf

        clinvar_arg = argv[argv.index("--clinvar-file") + 1]
        if _SHARED_REF is not None and clinvar_arg == _SHARED_CLINVAR:
            reference = _SHARED_REF
        else:
            sample = argv[argv.index("--vcf-input") + 1]
            reference = reference_for_vcf(tmp_path / "ref.fa.gz", sample, clinvar_arg)
        argv = (*argv, "--ref", str(reference))
    args, _ = parse_args(*cached_lazy_parser(), ["annotate", *argv])
    try:
        dispatch_command(args, set())
    except SystemExit as error:
        assert not error.code
    manifest = next(Path(args.outdir).glob("manifests/*.manifest.json"))
    document = json.loads(manifest.read_text(encoding="utf-8"))
    errors = list(_result_validator().iter_errors(document))
    assert not errors, errors
    return document


# Sample calls at ClinVar pathogenic sites, by their read evidence.
CALLS = [
    "100 good C T 50 PASS . GT:AD:DP:GQ 0/1:15,15:30:99",
    "200 shallow A G 50 PASS . GT:AD:DP:GQ 0/1:3,3:6:40",
    "300 skewed G A 50 PASS . GT:AD:DP:GQ 0/1:27,3:30:50",
    "400 middling T C 50 PASS . GT:AD:DP:GQ 0/1:7,7:14:25",
    "500 refcall C A 0 RefCall . GT:AD:DP:GQ 0/0:30,0:30:50",
    "600 failed A T 50 LowQual . GT:AD:DP:GQ 1/1:0,30:30:60",
]


def _clinvar(tmp_path: Path) -> str:
    if _SHARED_CLINVAR is not None:
        return _SHARED_CLINVAR
    sites = [line.split()[:4] for line in CALLS]
    return _vcf(
        tmp_path / "clinvar.vcf.gz",
        [
            f"{pos} {i} {ref} {alt} . . CLNSIG=Pathogenic;CLNDN=Disease_{i} GT 0/1"
            for i, (pos, _, ref, alt) in enumerate(sites)
        ],
    )


@needs_bcftools
def test_clinvar_findings_carry_labels_reasons_and_a_disclaimer(tmp_path):
    sample = _vcf(tmp_path / "s.vcf.gz", CALLS)
    out = tmp_path / "out"
    document = _run(tmp_path, "clinvar", "--vcf-input", sample,
                    "--clinvar-file", _clinvar(tmp_path), "--outdir", str(out))  # fmt: skip

    assert _labels(out / "clinvar_pathogenic.vcf.gz") == [
        "100:high:.",
        "200:low:low_depth",
        "300:low:allele_imbalance",
        "400:moderate:moderate_depth|moderate_gq",
        "500:.:.",  # not carried: no label, even though ClinVar lists the site
        "600:low:filtered",
    ]
    rows = _table(out / "clinvar_pathogenic.confidence.tsv")
    assert [(r["pos"], r["confidence"], r["CLNDN"]) for r in rows] == [
        ("100", "high", "Disease_0"),
        ("200", "low", "Disease_1"),
        ("300", "low", "Disease_2"),
        ("400", "moderate", "Disease_3"),
        ("600", "low", "Disease_5"),
    ]
    assert rows[2]["alt_fraction"] == "0.100" and rows[1]["depth"] == "6"

    metrics = document["metrics"]
    assert (metrics["confidence_high"], metrics["confidence_moderate"],
            metrics["confidence_low"], metrics["confidence_not_carried"]) == (1, 1, 3, 1)  # fmt: skip
    warnings = {w["code"]: w for w in document["warnings"]}
    assert warnings["low_confidence_findings"]["details"]["count"] == 3
    assert warnings["unconfirmed_clinical_findings"]["details"]["count"] == 5
    roles = {Path(o["path"]).name: o["role"] for o in document["outputs"]}
    assert roles["clinvar_pathogenic.vcf.gz"] == "clinvar_pathogenic"
    assert roles["clinvar_pathogenic.confidence.tsv"] == "confidence_table"
    (confidence,) = document["details"]["confidence"]
    assert confidence["scheme"] == "wgsextract.confidence/1"
    assert confidence["thresholds"]["min_depth"] == 10
    assert [(f["pos"], f["confidence"], f["reasons"]) for f in confidence["findings"]][
        1
    ] == (200, "low", ["low_depth"])
    assert "accredited clinical laboratory" in confidence["disclaimer"]


@needs_bcftools
@pytest.mark.parametrize("clinvar_has_geneinfo", [True, False])
def test_clinvar_carries_its_geneinfo_into_the_calls_table(
    tmp_path, clinvar_has_geneinfo
):
    # #397: the report names a call's gene from ClinVar's GENEINFO, never from
    # a GENEINFO the input VCF already had.
    geneinfo = '##INFO=<ID=GENEINFO,Number=1,Type=String,Description="Genes">\n'
    sample = _vcf(
        tmp_path / "s.vcf.gz",
        [CALLS[0].replace(" . GT", " GENEINFO=STALE:1 GT")],
        header=geneinfo,
    )
    info = "CLNSIG=Pathogenic;CLNDN=D"
    if clinvar_has_geneinfo:
        info += ";GENEINFO=BRCA2:675|ZAR1L:345862"
    clinvar = _vcf(
        tmp_path / "clinvar.vcf.gz",
        [f"100 0 C T . . {info} GT 0/1"],
        header=geneinfo if clinvar_has_geneinfo else "",
    )
    out = tmp_path / "out"
    _run(tmp_path, "clinvar", "--vcf-input", sample, "--clinvar-file",
         clinvar, "--outdir", str(out))  # fmt: skip
    rows = _table(out / "clinvar_pathogenic.confidence.tsv")
    expected = "BRCA2:675|ZAR1L:345862" if clinvar_has_geneinfo else ""
    assert [(r["pos"], r["GENEINFO"]) for r in rows] == [("100", expected)]


@needs_bcftools
def test_command_line_thresholds_override_the_defaults(tmp_path):
    sample = _vcf(tmp_path / "s.vcf.gz", CALLS[:2])
    out = tmp_path / "out"
    _run(tmp_path, "clinvar", "--vcf-input", sample, "--clinvar-file",
         _clinvar(tmp_path), "--outdir", str(out), "--confidence-depth", "5", "6",
         "--confidence-gq", "10", "20")  # fmt: skip
    assert _labels(out / "clinvar_pathogenic.vcf.gz") == ["100:high:.", "200:high:."]


def test_thresholds_must_not_cross():
    with pytest.raises(UsageError, match="LOW <= HIGH"):
        Thresholds(min_depth=20, high_depth=10, min_gq=20, high_gq=30)


@needs_bcftools
@pytest.mark.parametrize(
    "header",
    [
        "##source=Mutect2\n",
        "##GATKCommandLine=<ID=Mutect2,CommandLine=Mutect2>\n",
        '##GATKCommandLine=<ID="Mutect2",CommandLine=Mutect2>\n',
        '##GATKCommandLine=<CommandLine="Mutect2, --argument",ID=Mutect2>\n',
        '##GATKCommandLine=<CommandLine="Mutect2",ID="Mutect2">\n',
        "##source=HaplotypeCaller\n##source=Mutect2\n",
    ],
)
def test_bug_862_mutect2_germline_policy_is_explicit(tmp_path, header):
    sample = _vcf(
        tmp_path / "somatic.vcf.gz",
        [
            "100 low_vaf C T 99 PASS . GT:DP:GQ:AD 0/1:100:99:90,10",
            "200 balanced A G 99 PASS . GT:DP:GQ:AD 0/1:100:99:50,50",
        ],
        header=header,
    )
    out = tmp_path / "out"
    document = _run(
        tmp_path,
        "clinvar",
        "--vcf-input",
        sample,
        "--clinvar-file",
        _clinvar(tmp_path),
        "--outdir",
        str(out),
    )
    assert _labels(out / "clinvar_pathogenic.vcf.gz") == [
        "100:low:unsupported_somatic",
        "200:low:unsupported_somatic",
    ]
    rows = _table(out / "clinvar_pathogenic.confidence.tsv")
    assert float(rows[0]["alt_fraction"]) == pytest.approx(0.1)
    assert rows[0]["zygosity"] == "unassessed"
    confidence = document["details"]["confidence"][0]
    assert confidence["caller"] == "mutect2"
    assert confidence["policy"] == "unsupported_somatic"
    warnings = {w["code"]: w for w in document["warnings"]}
    assert warnings["unsupported_somatic_confidence"]["details"]["policy"] == (
        "unsupported_somatic"
    )
    assert (
        sum(w["code"] == "unsupported_somatic_confidence" for w in document["warnings"])
        == 1
    )


@needs_bcftools
@pytest.mark.parametrize(
    "header",
    [
        "##source=HaplotypeCaller\n",
        '##GATKCommandLine=<CommandLine="example,ID=Mutect2",ID=HaplotypeCaller>\n',
    ],
)
def test_bug_862_germline_gatk_keeps_imbalance_safeguard(tmp_path, header):
    sample = _vcf(
        tmp_path / "germline.vcf.gz",
        ["100 low_vaf C T 99 PASS . GT:DP:GQ:AD 0/1:100:99:90,10"],
        header=header,
    )
    document = _run(
        tmp_path,
        "clinvar",
        "--vcf-input",
        sample,
        "--clinvar-file",
        _clinvar(tmp_path),
        "--outdir",
        str(tmp_path / "out"),
    )
    assert _labels(tmp_path / "out/clinvar_pathogenic.vcf.gz") == [
        "100:low:allele_imbalance"
    ]
    assert document["details"]["confidence"][0]["policy"] == "germline"
    assert "unsupported_somatic_confidence" not in {
        w["code"] for w in document["warnings"]
    }


@needs_bcftools
def test_rare_variant_output_is_labelled(tmp_path):
    sample = _vcf(tmp_path / "s.vcf.gz", CALLS[:3])
    gnomad = _vcf(
        tmp_path / "gnomad.vcf.gz",
        ["100 . C T . . AF=0.0001 GT 0/1", "300 . G A . . AF=0.3 GT 0/1"],
        header='##INFO=<ID=AF,Number=A,Type=Float,Description="AF">\n',
    )
    out = tmp_path / "out"
    document = _run(tmp_path, "gnomad", "--vcf-input", sample, "--gnomad-file",
                    gnomad, "--max-af", "0.01", "--outdir", str(out))  # fmt: skip
    # The download hint is not part of the dataset identity (PR #1363).
    resources = {resource["id"]: resource for resource in document["resources"]}
    assert Path(resources["gnomad"]["path"]) == Path(gnomad)
    # 100 is rare in gnomAD and 200 absent from it; 300 is common.
    assert _labels(out / "gnomad_af_lt_0.01.vcf.gz") == [
        "100:high:.",
        "200:low:low_depth",
    ]
    rows = _table(out / "gnomad_af_lt_0.01.confidence.tsv")
    assert [(r["pos"], r["GNOMAD_AF"]) for r in rows] == [
        ("100", "0.0001"),
        ("200", ""),
    ]
    roles = {o["role"]: o for o in document["outputs"]}
    assert {"rare_variants", "confidence_table"} <= set(roles)
    assert roles["rare_variants"]["metrics"]["variants"] == 2
    assert document["metrics"]["filtered_variants"] == 2
    codes = {w["code"] for w in document["warnings"]}
    assert "low_confidence_findings" in codes
    assert "unconfirmed_clinical_findings" not in codes


@needs_bcftools
def test_1900_structural_discovery_excludes_other_participants_calls(tmp_path):
    source = tmp_path / "family.vcf"
    source.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=50>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=CN,Number=1,Type=Integer,Description="Copy number">\n'
        '##ALT=<ID=DEL,Description="Deletion">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tMOTHER\tCHILD\n"
        "chr1\t10\t.\tA\t<DEL>\t50\tPASS\t.\tGT:CN\t0/1:1\t0/0:2\n"
        "chr1\t20\t.\tA\t<DEL>\t50\tPASS\t.\tGT:CN\t0/0:2\t0/1:1\n"
        "chr1\t30\t.\tA\t<DEL>\t50\tPASS\t.\tGT:CN\t0/0:2\t./.:1\n"
        "chr1\t40\t.\tA\t<DEL>\t50\tPASS\t.\tGT:CN\t0/1:1\t./.:.\n"
        "chr1\t45\t.\tA\t<DEL>\t50\tPASS\t.\tGT:CN\t0/0:2\t./1:.\n"
        "chr1\t46\t.\tA\t<DEL>\t50\tPASS\t.\tGT:CN\t0/1:1\t0/.:.\n",
        encoding="utf-8",
    )
    out = tmp_path / "selected.vcf.gz"
    with results.collecting(results.CommandResult(command="workflow run")):
        assert run_discovery_filter(str(source), "cnv", str(out), sample="CHILD") == 3
    records = run_command(
        ["bcftools", "query", "-f", "%POS[\\t%SAMPLE]\\n", out], capture_output=True
    ).stdout
    assert records.splitlines() == ["20\tCHILD", "30\tCHILD", "45\tCHILD"]


@needs_bcftools
def test_discovery_report_labels_likely_pathogenic_findings(tmp_path):
    annotated = _vcf(
        tmp_path / "chain_annotated.vcf.gz",
        [
            "100 a C T 50 PASS CLNSIG=Likely_pathogenic GT:AD:DP:GQ 0/1:15,15:30:99",
            "200 b A G 50 PASS CLNSIG=Benign;GNOMAD_AF=0.4 GT:AD:DP:GQ 0/1:3,3:6:40",
        ],
    )
    out = tmp_path / "significant_snp-indel_s.vcf.gz"
    with results.collecting(results.CommandResult(command="analyze")):
        assert run_discovery_filter(annotated, "snp-indel", str(out)) == 1
        result = results.current_result()
    assert _labels(out) == ["100:high:."]
    (row,) = _table(tmp_path / "significant_snp-indel_s.confidence.tsv")
    assert (row["CLNSIG"], row["confidence"]) == ("Likely_pathogenic", "high")
    codes = [w.code for w in result.warnings]
    assert codes == ["unconfirmed_clinical_findings"]


@needs_bcftools
def test_split_multiallelic_calls_are_not_judged_by_site_level_evidence(tmp_path):
    # A 1/2 call: annotation splits it into one record per ALT, which trims PL
    # to REF/that ALT (dropping the called 1/2) and copies DP4, whose alt reads
    # belong to both ALTs. Neither may make a well-supported call look bad.
    plain = tmp_path / "s.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID=chr1,length={HG38_CHR1}>\n"
        "##bcftools_callCommand=call -mv\n"
        '##INFO=<ID=DP,Number=1,Type=Integer,Description="DP">\n'
        '##INFO=<ID=MQ,Number=1,Type=Float,Description="Average mapping quality">\n'
        '##INFO=<ID=DP4,Number=4,Type=Integer,Description="DP4">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="GT">\n'
        '##FORMAT=<ID=PL,Number=G,Type=Integer,Description="PL">\n'
        '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="AD">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="DP">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        + "".join(
            "chr1\t" + "\t".join(row.split()) + "\n"
            for row in (
                "100 . A G,T 200 . DP=30;MQ=60;DP4=0,0,15,15 GT:PL 1/2:255,255,255,255,0,255",
                "200 . A G,T 200 . DP=30;MQ=60;DP4=0,0,15,15 GT:PL:AD:DP "
                "1/2:255,255,255,255,0,255:0,15,15:30",
                "300 . A G,T 200 . DP=30;MQ=60;DP4=0,0,28,2 GT:PL:AD:DP "
                "1/2:255,255,255,255,0,255:0,28,2:30",
            )
        ),
        encoding="utf-8",
    )
    fast_bgzip_bytes(f"{plain}.gz", plain.read_bytes())
    plain.unlink()
    sites = _vcf(
        tmp_path / "clinvar.vcf.gz",
        [f"{pos} . A {alt} . . CLNSIG=Pathogenic GT 0/1"
         for pos in (100, 200, 300) for alt in "GT"],
    )  # fmt: skip
    out = tmp_path / "out"
    _run(tmp_path, "clinvar", "--vcf-input", f"{plain}.gz",
         "--clinvar-file", sites, "--outdir", str(out))  # fmt: skip

    assert _labels(out / "clinvar_pathogenic.vcf.gz") == [
        # No allele counts or genotype quality apply: unknown, not low.
        "100:moderate:gq_unknown|allele_balance_unknown",
        "100:moderate:gq_unknown|allele_balance_unknown",
        # AD and FORMAT/DP give each ALT's own read fraction.
        "200:moderate:gq_unknown",
        "200:moderate:gq_unknown",
        # ... so a lopsided 1/2 call is still caught.
        "300:low:allele_imbalance|gq_unknown",
        "300:low:allele_imbalance|gq_unknown",
    ]


def _label(
    rows: list[str], header: str = "", mq: str = "MQ", **thresholds: float
) -> list[str]:
    t = Thresholds(**{"min_depth": 10, "high_depth": 20, "min_gq": 20,
                      "high_gq": 30, **thresholds})  # fmt: skip
    lines = _text(rows, header=header, mq=mq).splitlines()
    with results.collecting(results.CommandResult(command="test")):
        out = [x for x in label_records(lines, t) if isinstance(x, str)]
    labelled = []
    for line in out:
        if line.startswith("#"):
            continue
        info = dict(i.partition("=")[::2] for i in line.split("\t")[7].split(";"))
        labelled.append(f"{info.get('WGSE_CONF')}:{info.get('WGSE_CONF_REASONS')}")
    return labelled


@pytest.mark.parametrize(
    ("genotype", "significance", "condition", "count"),
    [("0/1", "Benign", "first", 0), ("0/2", "Pathogenic", "second", 1)],
)
def test_clinvar_findings_use_only_the_carried_alts_annotations(
    genotype, significance, condition, count
):
    text = _text(
        [
            "100 . A C,G 50 PASS CLNSIG=Benign,Pathogenic;CLNDN=.,first,second "
            f"GT:AD:DP:GQ {genotype}:15,10,5:30:99"
        ]
    )
    text = text.replace("ID=CLNSIG,Number=.", "ID=CLNSIG,Number=A")
    text = text.replace("ID=CLNDN,Number=.", "ID=CLNDN,Number=R")
    summary = list(
        label_records(
            text.splitlines(),
            Thresholds(10, 20, 20, 30),
            summary_columns=("CLNSIG", "CLNDN"),
        )
    )[-1]
    assert not isinstance(summary, str)
    assert clinical_count(summary) == count
    (finding,) = summary.findings
    assert finding.annotations == {"CLNSIG": significance, "CLNDN": condition}


def test_bcftools_calls_are_judged_by_likelihoods_and_strand_counts():
    header = "##bcftools_callCommand=call -mv\n"
    assert _label(
        [
            # Genotype quality from PL; DP4 alt reads all on one strand.
            "100 . C T 50 . DP4=12,13,0,15;MQ=60 GT:PL:AD 0/1:200,0,200:25,15",
            "200 . C T 50 . DP4=12,13,7,8;MQ=60 GT:PL:AD 0/1:200,0,200:25,15",
            "300 . C T 50 . DP4=12,13,7,8;MQ=60 GT:PL:AD 0/1:200,0,15:25,15",
            "400 . C T 50 . DP4=12,13,7,8;MQ=15 GT:PL:AD 0/1:200,0,200:25,15",
        ],
        header,
        mq="Average mapping quality",
    ) == [
        "low:strand_bias",
        "high:.",
        "low:low_gq",
        "low:low_mapq",
    ]


def test_mapping_quality_floor_follows_how_the_caller_averages_it():
    # bcftools' MQ is a mean, far below the RMS of the same reads.
    rows = [
        "100 . C T 50 . MQ=30 GT:AD:DP:GQ 0/1:15,15:30:99",
        "200 . C T 50 . MQ=15 GT:AD:DP:GQ 0/1:15,15:30:99",
    ]
    for rms in ("RMS Mapping Quality", "Root mean square mapping quality"):
        assert _label(rows, mq=rms) == ["low:low_mapq", "low:low_mapq"]
    assert _label(rows, mq="Average mapping quality") == ["high:.", "low:low_mapq"]


@needs_bcftools
def test_1555_fractional_bcftools_mapping_quality_keeps_threshold_precision(
    tmp_path: Path,
) -> None:
    rows = [
        f"{pos} . C T 50 PASS MQ={mq} GT:AD:DP:GQ 0/1:15,15:30:99"
        for pos, mq in enumerate(("19.25", "19.999", "20", "20.001"), 100)
    ]
    source = _vcf(tmp_path / "sample.vcf.gz", rows, mq="Average mapping quality")
    labelled = tmp_path / "labelled.vcf.gz"
    label_vcf(
        source,
        labelled,
        Thresholds(min_depth=10, high_depth=20, min_gq=20, high_gq=30),
        include="INFO/MQ>=19.5",
    )
    assert _labels(labelled) == [
        "101:low:low_mapq",
        "102:high:.",
        "103:high:.",
    ]


def test_quality_by_depth_is_judged_only_on_gatk_quality_scores():
    # A clean 34x heterozygote; DRAGEN's recalibrated QUAL gives it QD 1.5.
    row = ["100 . C T 50 PASS QD=1.5 GT:AD:DP:GQ 0/1:15,19:34:49"]
    gatk = "##GATKCommandLine=<ID=HaplotypeCaller>\n"
    dragen = "##DRAGENCommandLine=<ID=dragen>\n"
    assert _label(row, gatk) == ["low:low_qd"]
    assert _label(row, dragen) == ["high:."]


def test_haploid_and_deepvariant_style_calls():
    header = "##DeepVariant_version=1.6.1\n"
    assert _label(
        [
            # A hemizygous call needs half the depth of a diploid one.
            "100 . C T 50 PASS . GT:DP:GQ:VAF 1:7:40:1.0",
            "200 . C T 50 PASS . GT:DP:GQ:VAF 0/1:7:40:0.5",
            # DeepVariant's VAF stands in for allele counts.
            "300 . C T 50 PASS . GT:DP:GQ:VAF 0/1:30:40:0.12",
            # No metrics at all: nothing vouches for the call.
            "400 . C T 50 PASS . GT 1/1",
        ],
        header,
    ) == [
        "moderate:moderate_depth",
        "low:low_depth",
        "low:allele_imbalance",
        "low:no_call_metrics|depth_unknown|gq_unknown|allele_balance_unknown",
    ]


def test_relabelling_replaces_earlier_labels():
    rows = ["100 . C T 50 PASS . GT:AD:DP:GQ 0/1:15,15:30:99"]
    first = _label(rows)
    lines = _text(rows).splitlines()
    t = Thresholds(min_depth=40, high_depth=50, min_gq=20, high_gq=30)
    with results.collecting(results.CommandResult(command="test")):
        once = [x for x in label_records(lines, t) if isinstance(x, str)]
        twice = [x for x in label_records(once, t) if isinstance(x, str)]
    assert first == ["high:."]
    assert once == twice
    assert sum("ID=WGSE_CONF," in line for line in twice) == 1


def test_1900_multisample_confidence_does_not_label_an_unselected_person():
    text = _text(["100 . C T 50 PASS . GT:AD:DP:GQ 0/1:15,15:30:99"])
    text = text.replace("\tS\n", "\tparticipant_a\tT\n").replace(
        ":99\n", ":99\t0/0:30,0:30:99\n"
    )
    t = Thresholds(min_depth=10, high_depth=20, min_gq=20, high_gq=30)
    with results.collecting(results.CommandResult(command="test")):
        with pytest.raises(UsageError, match="--sample"):
            list(label_records(text.splitlines(), t))
        lines = list(label_records(text.splitlines(), t, sample="T"))
    assert lines[-1].findings == []
    assert lines[-2].endswith("\t0/0:30,0:30:99")


@needs_bcftools
def test_1900_multisample_site_totals_are_not_one_samples_evidence(tmp_path):
    # INFO/DP and DP4 pool both samples: alone they can't vouch for the first.
    text = _text(["100 . C T 50 PASS DP=60;DP4=15,15,15,15 GT:GQ 0/1:99"])
    text = text.replace("\tS\n", "\tS\t^T,other\n").replace(
        "0/1:99\n", "0/0:99\t0/1:99\n"
    )
    text = text.replace(
        "##fileformat=VCFv4.2\n",
        '##fileformat=VCFv4.2\n##INFO=<ID=DP,Number=1,Type=Integer,Description="Depth">\n',
    )
    source = tmp_path / "family.vcf"
    source.write_text(text, encoding="utf-8")
    out = tmp_path / "labelled.vcf.gz"
    t = Thresholds(min_depth=10, high_depth=20, min_gq=20, high_gq=30)
    with results.collecting(results.CommandResult(command="test")):
        (finding,) = label_vcf(source, out, t, sample="^T,other").findings
    assert finding.confidence.label == "moderate"
    assert finding.confidence.reasons == ["depth_unknown", "allele_balance_unknown"]


@needs_tools("bcftools", "bgzip", "tabix", "samtools")
def test_1900_joint_confidence_does_not_inherit_the_wrong_participants_freemix(
    tmp_path,
):
    from wgsextract_cli.core.sample_workspace import SampleWorkspace

    (tmp_path / "genome-config.toml").write_text("", encoding="utf-8")
    bam_path = tmp_path / "reads.bam"
    if _pysam is not None:
        hdr = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [{"SN": "chr1", "LN": 50}],
            "RG": [{"ID": "run", "SM": "MOTHER"}],
        }
        with _pysam.AlignmentFile(str(bam_path), "wb", header=hdr) as out:
            rec = _pysam.AlignedSegment(out.header)
            rec.query_name = "read"
            rec.flag = 0
            rec.reference_id = 0
            rec.reference_start = 0
            rec.mapping_quality = 60
            rec.cigar = ((0, 5),)
            rec.query_sequence = "AAAAA"
            rec.query_qualities = _pysam.qualitystring_to_array("IIIII")
            rec.set_tag("RG", "run")
            out.write(rec)
        _pysam.index(str(bam_path))
        bam = str(bam_path)
    else:
        bam = sam_to_bam([
            "@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:50",
            "@RG\tID:run\tSM:MOTHER",
            "read\t0\tchr1\t1\t60\t5M\t*\t0\t0\tAAAAA\tIIIII\tRG:Z:run",
        ], bam_path)  # fmt: skip
    workspace = SampleWorkspace(tmp_path)
    workspace.record(
        "contamination", bam, 0.1, method="VerifyBamID2", confidence="high"
    )
    joint = tmp_path / "family.vcf"
    text = _text(["100 . C T 50 PASS . GT:AD:DP:GQ 0/1:15,15:30:99"])
    joint.write_text(
        text.replace("\tS\n", "\tCHILD\tMOTHER\n").replace(
            ":99\n", ":99\t0/1:15,15:30:99\n"
        ),
        encoding="utf-8",
    )
    thresholds = Thresholds(min_depth=10, high_depth=20, min_gq=20, high_gq=30)
    with results.collecting(results.CommandResult(command="test")):
        child = label_vcf(joint, None, thresholds, sample="CHILD", samples=(bam,))
    assert child.contamination is None
    assert child.counts["high"] == 1
    with results.collecting(results.CommandResult(command="test")):
        mother = label_vcf(joint, None, thresholds, sample="MOTHER", samples=(bam,))
    assert mother.contamination == 0.1
    assert mother.counts["moderate"] == 1


@needs_bcftools
def test_imputed_rare_variants_are_never_listed_as_clinvar_findings(tmp_path):
    # #621: imputation can't see a rare allele the reads don't show, so a rare
    # imputed ClinVar hit must not reach the findings; a common one is listed
    # as low confidence, with the reason.
    imputed = (
        '##INFO=<ID=IMP,Number=0,Type=Flag,Description="Imputed genotype">\n'
        '##INFO=<ID=RAF,Number=A,Type=Float,Description="Panel AF">\n'
        '##INFO=<ID=AF,Number=A,Type=Float,Description="Target sample AF">\n'
        '##INFO=<ID=AC,Number=A,Type=Integer,Description="Panel AC">\n'
        '##INFO=<ID=AN,Number=1,Type=Integer,Description="Panel AN">\n'
        '##INFO=<ID=WGSE_PANEL_AC,Number=A,Type=Integer,Description="Stable panel AC">\n'
        '##INFO=<ID=WGSE_PANEL_AN,Number=1,Type=Integer,Description="Stable panel AN">\n'
        '##FORMAT=<ID=GP,Number=G,Type=Float,Description="GP">\n'
        '##wgsextract_imputation=<Tool=GLIMPSE2,Version="2.0.1",Panel="p">\n'
    )
    calls = [
        "100 common C T . PASS IMP;RAF=0.2 GT:GP 0/1:0.01,0.98,0.01",
        "200 rare A G . PASS IMP;RAF=0.002 GT:GP 0/1:0.02,0.97,0.01",
        "300 sequenced G A 50 PASS . GT:AD:DP:GQ 0/1:15,15:30:99",
        # #621: a Beagle heterozygote's target AF=0.5 must not hide a rare panel allele.
        "400 beagle_rare G T . PASS IMP;AF=0.5;WGSE_PANEL_AC=4;WGSE_PANEL_AN=6404 GT:GP 0/1:0.01,0.98,0.01",
        "500 external G T . PASS IMP;AF=0.5 GT:GP 0/1:0.01,0.98,0.01",
        "600 beagle_common G T . PASS IMP;WGSE_PANEL_AC=2000;WGSE_PANEL_AN=6404 GT:GP 0/1:0.01,0.98,0.01",
    ]
    sample = _vcf(tmp_path / "s.vcf.gz", calls, header=imputed)
    subset = tmp_path / "subset.vcf.gz"
    # #732: phasing selects a sample; ordinary AC/AN are rewritten to 1/2.
    run_command(["bcftools", "view", "-s", "S", "-Oz", "-o", str(subset), sample])
    sample = str(subset)
    clinvar = _vcf(
        tmp_path / "clinvar.vcf.gz",
        [f"{c.split()[0]} {c.split()[1]} {c.split()[2]} {c.split()[3]} . . "
         "CLNSIG=Pathogenic GT 0/1" for c in calls],
    )  # fmt: skip
    out = tmp_path / "out"
    document = _run(tmp_path, "clinvar", "--vcf-input", sample,
                    "--clinvar-file", clinvar, "--outdir", str(out))  # fmt: skip

    rows = _table(out / "clinvar_pathogenic.confidence.tsv")
    assert [(r["pos"], r["confidence"], r["reasons"]) for r in rows] == [
        ("100", "low", "imputed"),
        ("300", "high", ""),
        ("600", "low", "imputed"),
    ]  # fmt: skip
    warnings = {w["code"]: w for w in document["warnings"]}
    assert warnings["rare_imputed_not_listed"]["details"]["count"] == 3
    assert warnings["unconfirmed_clinical_findings"]["details"]["count"] == 3
