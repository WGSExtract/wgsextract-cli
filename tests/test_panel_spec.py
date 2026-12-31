"""``health panel check`` and the ``wgsextract.panel/1`` research panel format (#1287)."""

import copy
import gzip
import hashlib
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import tomli_w

from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import install_cached_build_parser
from tests.vep_pgs_helpers import bgzip_index_fast
from wgsextract_cli import api
from wgsextract_cli.core.errors import CodedError

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

FIXTURES = Path(__file__).parent / "fixtures" / "panel"
SCHEMA = json.loads(
    (
        Path(__file__).parents[1]
        / "src/wgsextract_cli/assets/schemas/wgsextract.panel.1.schema.json"
    ).read_text(encoding="utf-8")
)
Panel = dict[str, Any]
_PANEL_TEMPLATE: Panel = json.loads(
    (FIXTURES / "research_panel.json").read_text(encoding="utf-8")
)
_VERIFIED_SCHEMA_DIGESTS: set[str] = set()


@pytest.fixture(autouse=True)
def _fast_panel_spec_env(monkeypatch: pytest.MonkeyPatch) -> None:
    install_tool_version_cache(monkeypatch)
    install_fast_htslib_queries(monkeypatch)
    install_cached_build_parser(monkeypatch)


def _validate_schema(document: object, schema: dict[str, Any]) -> None:
    digest = hashlib.sha256(
        json.dumps(schema, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if digest not in _VERIFIED_SCHEMA_DIGESTS:
        jsonschema.Draft202012Validator.check_schema(schema)
        _VERIFIED_SCHEMA_DIGESTS.add(digest)
    jsonschema.Draft202012Validator(schema).validate(document)


def _panel() -> Panel:
    return copy.deepcopy(_PANEL_TEMPLATE)


def _check(path: Path, **fields: Any) -> api.Result:
    return api.health.panel_check(
        api.HealthPanelCheckParams(panel=path, **fields), check=False
    )


def _write(tmp_path: Path, document: Panel, suffix: str) -> Path:
    path = tmp_path / f"panel{suffix}"
    if suffix == ".toml":
        path.write_bytes(tomli_w.dumps(document).encode())
    else:
        path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _genes(result: api.Result) -> dict[str, dict[str, Any]]:
    (group,) = result.details["groups"]
    return {gene["given"]: gene for gene in group["genes"]}


@pytest.mark.parametrize("name", ["research_panel.toml", "research_panel.json"])
def test_valid_panel_resolves_its_genes_and_warns_about_the_rest(name):
    result = _check(FIXTURES / name)
    assert result.exit_code == 0
    details = result.details
    assert details["valid"] and details["problems"] == []
    assert details["research_only"] is True
    assert details["panel"]["id"] == "synthetic-test-panel"
    genes = _genes(result)
    # OTC is 354 amino acids: 1,065 coding bases with the stop codon.
    assert genes["OTC"]["cds_bp"] == 1065
    assert genes["OTC"]["cds_basis"] == "mane_select"
    assert genes["cps1"]["symbol"] == "CPS1"
    assert (genes["CYPIID6"]["status"], genes["CYPIID6"]["symbol"]) == (
        "alias",
        "CYP2D6",
    )
    assert genes["HGNC:613"]["symbol"] == "APOE"
    assert genes["NOT_A_GENE"]["status"] == "unknown"
    assert genes["UBC6"]["status"] == "ambiguous"
    assert set(genes["UBC6"]["candidates"]) == {"UBE2J1", "UBE2J2"}
    assert details["sites"][0]["genes"] == ["MTHFR"]
    codes = {w.code: w for w in result.warnings}
    assert codes["panel_gene_unresolved"].details["location"] == "groups[0].genes[5]"
    assert codes["panel_gene_ambiguous"].details["gene"] == "UBC6"
    assert codes["panel_gene_alias"].details["symbol"] == "CYP2D6"
    assert codes["panel_gene_noncoding"].details["gene"] == "MALAT1"
    assert {"panel_research_only", "panel_haplotype_pharmcat_gene"} <= set(codes)
    assert result.metrics["unresolved_genes"] == 2


def test_toml_and_json_panels_give_the_same_check():
    toml, json_ = (_check(FIXTURES / f"research_panel.{s}") for s in ("toml", "json"))
    for result in (toml, json_):
        for key in ("path", "format", "sha256"):
            del result.details["panel"][key]
    assert toml.details == json_.details
    assert [w.code for w in toml.warnings] == [w.code for w in json_.warnings]


def test_group_filters_override_the_defaults():
    (group,) = _check(FIXTURES / "research_panel.toml").details["groups"]
    filters = group["filters"]
    assert filters["max_af"] == 0.001
    assert filters["max_popmax_af"] == 0.01
    # An override's qualify replaces the defaults' clauses whole.
    assert filters["qualify"] == [{"min_spliceai": 0.2}]
    assert filters["missing_scores"] == "unscored"


def _set(path: str, value: Any) -> Callable[[Panel], None]:
    def edit(panel: Panel) -> None:
        *parents, last = path.split("/")
        node: Any = panel
        for key in parents:
            node = node[int(key)] if key.isdigit() else node[key]
        if value is _DELETE:
            del node[int(last) if last.isdigit() else last]
        else:
            node[int(last) if last.isdigit() else last] = value

    return edit


_DELETE = object()
_HAPLOTYPE_SITE = "GRCh38:chr10:94781859:G"

# code, location, edit, and whether the JSON Schema alone refuses it too: one
# or more of each class of problem.
CASES: list[tuple[str, str, Callable[[Panel], None], bool]] = [
    ("unknown_key", "defaults.max_maf", _set("defaults/max_maf", 0.01), True),
    ("unknown_key", "groups[0].gene", _set("groups/0/gene", "OTC"), True),
    ("missing_key", "version", _set("version", _DELETE), True),
    ("missing_key", "groups[0].genes", _set("groups/0/genes", _DELETE), True),
    ("wrong_type", "defaults.max_af", _set("defaults/max_af", "0.01"), True),
    ("wrong_type", "defaults.pass_only", _set("defaults/pass_only", 1), True),
    ("wrong_type", "calibration.bins", _set("calibration/bins", 2.5), True),
    ("bad_value", "defaults.max_af", _set("defaults/max_af", 3), True),
    ("bad_value", "defaults.min_confidence", _set("defaults/min_confidence", "x"), True),
    ("bad_value", "defaults.qualify[0]", _set("defaults/qualify/0", {}), True),
    ("bad_value", "groups[0].genes", _set("groups/0/genes", []), True),
    ("bad_value", "sites[0].locus", _set("sites/0/locus", "chr1:11796321:G>A"), True),
    ("bad_value", "id", _set("id", "Has Spaces"), True),
    ("bad_value", "sites[0].locus", _set("sites/0/locus", "GRCh38:chr1:5:G>G"), False),
    ("bad_value", "haplotypes[0].alleles.a b", _set("haplotypes/0/alleles/a b", ["G", "C"]), False),
    ("duplicate", "defaults.qualify[0].impacts", _set("defaults/qualify/0/impacts", ["HIGH", "HIGH"]), True),
    ("duplicate", "sites[0].id", _set("sites/0/id", "group_a"), False),
    ("duplicate", "groups[0].genes[1]", _set("groups/0/genes/1", "otc"), False),
    ("duplicate", "haplotypes[0].alleles.c", _set("haplotypes/0/alleles/c", ["G", "A"]), False),
    ("unsupported_schema", "schema", _set("schema", "wgsextract.panel/2"), True),
    ("recessive_not_in_group", "groups[0].recessive[0]", _set("groups/0/recessive", ["ASL"]), False),
    ("no_qualify_rule", "groups[0]", lambda p: (p["defaults"].pop("qualify"), p["groups"][0]["overrides"].pop("qualify")), False),
    ("empty_panel", "", lambda p: [p.pop(k) for k in ("groups", "sites", "haplotypes")], False),
    ("build_mismatch", "build", _set("build", _DELETE), False),
    ("build_mismatch", "sites[0].locus", _set("sites/0/locus", "GRCh37:chr1:11856378:G>A"), False),
    ("locus_out_of_range", "sites[0].locus", _set("sites/0/locus", "GRCh38:chr21:46709984:G>A"), False),
    ("allele_length", "haplotypes[0].alleles.b", _set("haplotypes/0/alleles/b", ["A"]), False),
    ("haplotype_split", "haplotypes[0].sites", _set("haplotypes/0/sites/1", "GRCh38:chr11:100:A"), False),
]  # fmt: skip


@pytest.mark.parametrize("suffix", [".toml", ".json"])
@pytest.mark.parametrize(("code", "location", "edit", "in_schema"), CASES)
def test_each_problem_is_reported_with_its_location(
    tmp_path, suffix, code, location, edit, in_schema
):
    document = _panel()
    edit(document)
    result = _check(_write(tmp_path, document, suffix))
    assert result.exit_code == 1
    assert result.error is not None and result.error.code == "panel_invalid"
    assert result.details["valid"] is False
    found = {(p["code"], p["location"]) for p in result.details["problems"]}
    assert (code, location) in found
    if location:
        assert location in result.error.message


@pytest.mark.parametrize(("code", "location", "edit", "in_schema"), CASES)
def test_the_schema_refuses_what_it_can_express(code, location, edit, in_schema):
    """The generated JSON Schema refuses every structural problem; the
    cross-field ones pass it, and only `health panel check` finds them."""
    document = _panel()
    edit(document)
    errors = list(jsonschema.Draft202012Validator(SCHEMA).iter_errors(document))
    assert bool(errors) == in_schema


def test_the_schema_accepts_the_valid_panels():
    toml = tomllib.loads((FIXTURES / "research_panel.toml").read_text("utf-8"))
    _validate_schema(toml, SCHEMA)
    _validate_schema(_panel(), SCHEMA)


def test_misplaced_keys_name_the_keys_that_fit(tmp_path):
    document = _panel()
    document["groups"][0]["max_af"] = 0.01
    result = _check(_write(tmp_path, document, ".toml"))
    (problem,) = result.details["problems"]
    assert problem["location"] == "groups[0].max_af"
    assert "overrides" in problem["message"]


@pytest.mark.parametrize(
    ("suffix", "text", "location"),
    [
        (".toml", 'schema = "wgsextract.panel/1"\nid = \n', "line 2, column 6"),
        (".json", '{"schema": "wgsextract.panel/1",\n "id": }', "line 2, column 8"),
        (".json", '{"id": "a", "id": "b"}', ""),
    ],
)
def test_syntax_errors_give_the_line(tmp_path, suffix, text, location):
    path = tmp_path / f"panel{suffix}"
    path.write_text(text, encoding="utf-8")
    result = _check(path)
    (problem,) = result.details["problems"]
    assert (problem["code"], problem["location"]) == ("syntax", location)


def test_genes_resolve_in_the_requested_build():
    result = _check(FIXTURES / "research_panel.toml", build="hg19")
    assert result.details["build"] == "hg19"
    (otc,) = _genes(result)["OTC"]["loci"]
    assert otc == {"chrom": "chrX", "start": 38_186_936, "end": 38_282_181}
    # GRCh37's annotation tags no MANE transcripts.
    assert _genes(result)["OTC"]["cds_basis"] == "refseq_select"
    assert "panel_build_differs" in {w.code for w in result.warnings}


def test_haplotype_in_a_pharmcat_gene_is_allowed_with_a_pointer_to_pharmcat():
    result = _check(FIXTURES / "research_panel.toml")
    (haplotype,) = result.details["haplotypes"]
    assert haplotype["pharmcat_gene"] is True and result.exit_code == 0
    (warning,) = [
        w for w in result.warnings if w.code == "panel_haplotype_pharmcat_gene"
    ]
    assert "health pgx" in warning.message


def test_the_cli_fails_an_invalid_panel_with_its_problems(tmp_path):
    from tests.cli_helpers import run_wgsextract

    document = copy.deepcopy(_panel())
    document["defaults"]["max_af"] = 2
    path = _write(tmp_path, document, ".toml")
    with pytest.raises(CodedError, match=r"defaults\.max_af: must be at most 1"):
        run_wgsextract("health", "panel", "check", "--panel", str(path))
    run_wgsextract(
        "health", "panel", "check", "--panel", str(FIXTURES / "research_panel.toml")
    )
    assert not [p for p in tmp_path.iterdir() if p != path]


def _audit_inputs(
    tmp_path: Path,
    *,
    phase_set: str,
    second_gt: str = "0|1",
    undeclared_deepvariant: bool = False,
    delayed_reference: bool = False,
) -> tuple[Path, Path, Path]:
    panel = {
        "schema": "wgsextract.panel/1",
        "id": "test-panel",
        "name": "Synthetic assay",
        "version": "1",
        "build": "GRCh38",
        "defaults": {
            "max_af": 0.01,
            "qualify": [
                {"impacts": ["HIGH"]},
                {"impacts": ["MODERATE"], "min_revel": 0.5, "min_cadd_phred": 20},
            ],
        },
        "groups": [{"id": "group", "genes": ["MTHFR"], "recessive": ["MTHFR"]}],
        "sites": [
            {"id": "reference", "locus": "GRCh38:chr1:11796325:G>A"},
            {"id": "gap", "locus": "GRCh38:chr1:11796340:G>A"},
            {"id": "low", "locus": "GRCh38:chr1:11796335:C>A"},
        ],
        "haplotypes": [
            {
                "id": "phase",
                "gene": "MTHFR",
                "sites": ["GRCh38:chr1:11796321:G", "GRCh38:chr1:11796322:C"],
                "alleles": {"left": ["A", "C"], "right": ["G", "T"]},
            }
        ],
    }
    header = """##fileformat=VCFv4.2
##contig=<ID=chr1,length=248956422>
##INFO=<ID=CSQ,Number=.,Type=String,Description="Format: Allele|Consequence|IMPACT|SYMBOL">
##INFO=<ID=GNOMAD_AF,Number=A,Type=Float,Description="Frequency">
##INFO=<ID=REVEL,Number=A,Type=Float,Description="REVEL">
##INFO=<ID=CADD_PHRED,Number=A,Type=Float,Description="CADD">
##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">
##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">
##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">
##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">
##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allelic depths">
##FORMAT=<ID=PS,Number=1,Type=Integer,Description="Phase Set">
"""
    end_header = '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">\n'
    if undeclared_deepvariant:
        header += "##DeepVariant_version=1.5.0\n" + end_header
        gheader = header
        symbolic = "<*>"
    else:
        gheader = header + '##ALT=<ID=NON_REF,Description="Any ALT">\n' + end_header
        symbolic = "<NON_REF>"
    columns = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tTEST\n"
    records = [
        "11796321 . G A 50 PASS CSQ=A|stop_gained|HIGH|MTHFR;GNOMAD_AF=nan GT:DP:GQ:AD:PS 1|0:30:60:15,15:1",
        "11796322 . C T 50 PASS CSQ=T|missense_variant|MODERATE|MTHFR;REVEL=0.9;CADD_PHRED=25;GNOMAD_AF=0.001 GT:DP:GQ:AD:PS "
        + f"{second_gt}:30:60:15,15:{phase_set}",
        "11796323 . A T 50 PASS CSQ=T|missense_variant|MODERATE|MTHFR;CADD_PHRED=25 GT:DP:GQ 1/1:30:60",
        "11796324 . C T 50 PASS CSQ=T|missense_variant|MODERATE|MTHFR;CADD_PHRED=1 GT:DP:GQ 1/1:30:60",
        "11796331 . G T 50 PASS CSQ=T|stop_gained|HIGH|MTHFR;GNOMAD_AF=0.1 GT:DP:GQ 1/1:30:60",
    ]
    calls = "".join("chr1\t" + record.replace(" ", "\t") + "\n" for record in records)
    vcf = tmp_path / "audit.vcf"
    vcf.write_text(header + columns + calls, encoding="utf-8")
    gvcf = tmp_path / "audit.g.vcf"
    preceding_variants = (
        "".join(
            f"chr1\t{pos}\t.\tA\tC,<*>\t30\tPASS\t.\tGT:DP:GQ\t0/1:30:50\n"
            for pos in range(1, 10_001)
        )
        if delayed_reference
        else ""
    )
    gvcf.write_text(
        gheader
        + columns
        + preceding_variants
        + f"chr1\t11796325\t.\tG\t{symbolic}\t.\tPASS\tEND=11796330\tGT:DP:GQ:MIN_DP\t0/0:30:60:30\n"
        + f"chr1\t11796335\t.\tC\tA,{symbolic}\t.\tPASS\t.\tGT:DP:GQ:AD\t0/1:2:5:1,1,0\n",
        encoding="utf-8",
    )
    return _write(tmp_path, panel, ".json"), Path(bgzip_index_fast(vcf)), gvcf


@needs_htslib
def test_1287_audit_never_overwrites_its_panel(tmp_path: Path) -> None:
    panel, vcf, _ = _audit_inputs(tmp_path, phase_set="1")
    original = panel.read_bytes()
    panel = panel.rename(tmp_path / "audit.panel_audit.json")
    result = api.health.panel_audit(
        api.HealthPanelAuditParams(
            panel=panel,
            vcf_input=vcf,
            research_panel=True,
            outdir=tmp_path,
        ),
        check=False,
    )
    assert result.exit_code == 2
    assert panel.read_bytes() == original
    assert not panel.with_suffix(".tsv").exists()


@needs_htslib
def test_1287_one_complete_unphased_heterozygote_is_one_copy(tmp_path: Path) -> None:
    panel, vcf, _ = _audit_inputs(tmp_path, phase_set="1")
    document = json.loads(panel.read_text(encoding="utf-8"))
    document["defaults"]["qualify"] = [{"impacts": ["HIGH"]}]
    del document["sites"], document["haplotypes"]
    _write(tmp_path, document, ".json")
    sample = tmp_path / "unphased.vcf"
    with gzip.open(vcf, "rt", encoding="utf-8") as stream:
        sample.write_text(stream.read().replace("1|0:30:", "1/0:30:"), encoding="utf-8")
    result = api.health.panel_audit(
        api.HealthPanelAuditParams(panel=panel, vcf_input=sample, research_panel=True)
    )
    report = next(o for o in result.outputs if o.role == "panel_audit")
    details = json.loads(Path(report.path).read_text(encoding="utf-8"))
    (gene,) = details["groups"][0]["genes"]
    assert gene["qualifying_allele_copies"] == 1 and gene["phase"] is None
    assert gene["biallelic_state"] == "one_copy"


@needs_htslib
@pytest.mark.parametrize(("ref", "alts"), [("G", "A,T"), ("g", "a,t")])
def test_1287_and_1630_split_watch_preserves_both_alleles(
    tmp_path: Path, ref: str, alts: str
) -> None:
    from wgsextract_cli.core.utils import run_command

    panel, _, _ = _audit_inputs(tmp_path, phase_set="1")
    document = json.loads(panel.read_text(encoding="utf-8"))
    document["sites"] = [{"id": "target", "locus": "GRCh38:chr1:11796321:G>A"}]
    del document["haplotypes"]
    panel = _write(tmp_path, document, ".json")
    raw = tmp_path / "multi.vcf"
    raw.write_text(
        f"""##fileformat=VCFv4.2
##contig=<ID=chr1,length=248956422>
##INFO=<ID=CSQ,Number=A,Type=String,Description="Format: Allele|Consequence|IMPACT|SYMBOL">
##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">
##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">
##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">
##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allelic depths">
#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tTEST
chr1\t11796321\t.\t{ref}\t{alts}\t50\tPASS\tCSQ=A|stop_gained|HIGH|MTHFR,T|stop_gained|HIGH|MTHFR\tGT:DP:GQ:AD\t1/2:40:60:0,20,20
""",
        encoding="utf-8",
    )
    split = tmp_path / "split.vcf.gz"
    run_command(
        [
            "bcftools",
            "norm",
            "-m",
            "-any",
            "--keep-sum",
            "AD",
            "--old-rec-tag",
            "OLD_MULTIALLELIC",
            "-Oz",
            "-o",
            str(split),
            str(raw),
        ]
    )
    run_command(["bcftools", "index", str(split)])
    result = api.health.panel_audit(
        api.HealthPanelAuditParams(panel=panel, vcf_input=split, research_panel=True)
    )
    report = next(o for o in result.outputs if o.role == "panel_audit")
    details = json.loads(Path(report.path).read_text(encoding="utf-8"))
    (watch,) = details["sites"]
    assert (watch["status"], watch["genotype"], watch["query_allele_copies"]) == (
        "confident_call",
        "1/2",
        1,
    )
    (gene,) = details["groups"][0]["genes"]
    assert gene["phase"] == "trans"


def test_1287_audit_requires_explicit_research_opt_in() -> None:
    from wgsextract_cli.core.utils import UsageError

    with pytest.raises(UsageError, match="--research-panel"):
        api.HealthPanelAuditParams(
            panel=Path("panel.toml"), vcf_input=Path("sample.vcf.gz")
        )


@needs_htslib
@pytest.mark.parametrize("weighted", [False, True])
def test_1287_1617_null_applies_the_same_filters_to_callable_panel_and_controls(
    tmp_path: Path,
    weighted: bool,
) -> None:
    panel, vcf, gvcf = _audit_inputs(tmp_path, phase_set="1")
    header = ""
    observed = []
    with gzip.open(vcf, "rt", encoding="utf-8") as stream:
        for line in stream:
            if line.startswith("#"):
                header += line
            else:
                observed.append(line)
    control = [
        "chr1\t923930\t.\tC\tG\t50\tPASS\tCSQ=G|stop_gained|HIGH|SAMD11\tGT:DP:GQ\t1/1:30:60\n",
        "chr1\t944210\t.\tA\tT\t50\tPASS\tCSQ=T|stop_gained|HIGH|NOC2L\tGT:DP:GQ\t1/1:30:60\n",
    ]
    if weighted:
        # The target's trans hits (0.1 + 0.2) × 0.5 tie one control exactly.
        # The other control shares the presentation bin but has zero burden.
        control[1] = control[1].replace(
            "CSQ=T|stop_gained|HIGH|NOC2L\tGT:DP:GQ\t1/1",
            "CSQ=T|synonymous_variant|LOW|NOC2L\tGT:DP:GQ\t0/1",
        )
        document = json.loads(panel.read_text(encoding="utf-8"))
        document["defaults"]["qualify"] = [
            {"impacts": ["HIGH"], "weight": 0.1},
            {"impacts": ["MODERATE"], "min_revel": 0.75, "weight": 0.2},
            {"impacts": ["LOW"], "weight": 0.3},
        ]
        document["groups"][0]["dosage"] = {"trans": 0.5, "het": 0.5}
        panel.write_text(json.dumps(document), encoding="utf-8")
    counts = tmp_path / "combined.vcf"
    counts.write_text(header + "".join(control + observed), encoding="utf-8")
    indexed = Path(bgzip_index_fast(counts))
    gheader = gvcf.read_text(encoding="utf-8").split("#CHROM")[0]
    blocks = [
        (923931, 923939, 30, 60),
        (944211, 944219, 30, 60),
        (1013500, 1013509, 30, 60),
        (1020125, 1020134, 2, 3),
        (11796325, 11796330, 30, 60),
    ]
    grows = (
        control
        + observed[:4]
        + [
            f"chr1\t{start}\t.\tA\t<NON_REF>\t.\tPASS\tEND={end}\tGT:DP:GQ:MIN_DP\t0/0:{dp}:{gq}:{dp}\n"
            for start, end, dp, gq in blocks
        ]
    )
    gvcf.write_text(
        gheader
        + "#CHROM"
        + header.split("#CHROM")[1]
        + "".join(sorted(grows, key=lambda row: int(row.split("\t")[1]))),
        encoding="utf-8",
    )
    model = tmp_path / "exons.tsv"
    model.write_text(
        "#contig\tchr1\t248956422\n"
        "gene\ttranscript\ttag\tstrand\texon\texons\tchrom\tstart\tend\tcds_start\tcds_end\tlimitations\n"
        + "".join(
            f"{gene}\tNM_{gene}\tMANE Select\t+\t1\t1\tchr1\t{start}\t{start + 9}\t"
            f"{start}\t{start + 9}\t{mask}\n"
            for gene, start, mask in (
                ("MTHFR", 11796321, ""),
                ("NOC2L", 944210, ""),
                ("ISG15", 1013500, ""),
                ("AGRN", 1020125, ""),
                ("SAMD11", 923930, "segmental_duplication:923930-923934"),
            )
        ),
        encoding="utf-8",
    )

    def audit(
        directory: str, reference: Path | None
    ) -> tuple[dict[str, Any], set[str]]:
        result = api.health.panel_audit(
            api.HealthPanelAuditParams(
                panel=panel,
                vcf_input=indexed,
                gvcf=reference,
                exons=model,
                research_panel=True,
                null_sets=100,
                seed=7,
                outdir=tmp_path / directory,
            )
        )
        report = next(o for o in result.outputs if o.role == "panel_audit")
        return json.loads(Path(report.path).read_text(encoding="utf-8")), {
            warning.code for warning in result.warnings
        }

    calibrated, warnings = audit("first", gvcf)
    null = calibrated["groups"][0]["calibration"]
    if weighted:
        repeated, _ = audit("repeat", gvcf)
        assert repeated["groups"][0]["calibration"] == null
    assert null["basis"] == "callable_cds_bp"
    assert null["observed_allele_copies"] == 2
    assert null["observed_matched_bp"] == null["null_mean_matched_bp"] == 10
    assert null["control_genes"] == 2
    histogram = null["null_histogram"]
    if weighted:
        assert null["observed_weighted_allele_copies"] == 0.15
        assert null["statistic"] == "weighted_allele_copies"
        assert histogram == {"0": 100}
        assert null["null_mean"] == pytest.approx(
            0.15 * null["null_mean_allele_copies"]
        )
        ties = round(null["null_mean_allele_copies"] * 100)
        assert 0 < ties < 100
        assert null["upper_tail_p"] == pytest.approx((ties + 1) / 101)
        assert null["percentile"] == pytest.approx(100 - ties / 2)
    else:
        assert set(histogram) == {"0", "2"} and sum(histogram.values()) == 100
        assert null["upper_tail_p"] == pytest.approx((histogram["2"] + 1) / 101)
    assert "panel_calibration_underpowered" in warnings
    assert calibrated["calibration_universe"]["segmental_duplication_exclusions"] == [
        "SAMD11"
    ]
    if not weighted:
        fallback, _ = audit("fallback", None)
        assert fallback["groups"][0]["calibration"]["basis"] == "cds_bp"
        assert fallback["groups"][0]["calibration"]["control_genes"] == 3
        original = model.read_text(encoding="utf-8")
        model.write_text(
            original.replace("1013509", "1013511").replace("11796330", "11796331"),
            encoding="utf-8",
        )
        in_support, _ = audit("between-control-lengths", None)
        assert in_support["groups"][0]["calibration"]["state"] == "calibrated"
        model.write_text(
            original.replace("11796330", "11796420"),
            encoding="utf-8",
        )
        unmatched, warnings = audit("outside-support", None)
        null = unmatched["groups"][0]["calibration"]
        assert null["reason"] == "outside_control_cds_range"
        assert null["unmatched_targets"] == ["MTHFR"]
        assert "upper_tail_p" not in null
        assert "panel_calibration_underpowered" in warnings


@needs_htslib
@pytest.mark.parametrize(
    ("sex", "nonpar_gt"), [("XY", "1"), ("XY", "1/1"), ("XX", "1/1"), ("", "1/1")]
)
def test_1287_null_matches_x_controls_and_counts_haploid_evidence(
    tmp_path: Path, sex: str, nonpar_gt: str
) -> None:
    from wgsextract_cli.core.reference_evidence import Provenance

    panel, _, gvcf = _audit_inputs(tmp_path, phase_set="1")
    spec = json.loads(panel.read_text(encoding="utf-8"))
    del spec["sites"], spec["haplotypes"]
    spec["groups"] = [
        {"id": "x", "genes": ["PLCXD1", "G6PD"]},
        {"id": "boundary", "genes": ["XG"]},
    ]
    _write(tmp_path, spec, ".json")
    header, remaining = gvcf.read_text(encoding="utf-8").split("#CHROM", 1)
    columns = "#CHROM" + remaining.splitlines()[0] + "\n"
    # Use the same annotated variants in the VCF and the reference evidence.
    header += "##contig=<ID=chrX,length=156040895>\n"
    policy = Provenance(
        "bcftools",
        "1.23",
        "gq",
        ploidy="chrX:2781480-155701382=1" if sex == "XY" else "",
        sex=sex,
    )
    header += policy.header() + "\n"
    coding = [
        ("PLCXD1", 276360, ["1/1"]),
        ("GTPBP6", 304760, ["1/1"]),
        ("XG", 2781475, []),
        ("MECP2", 154021580, ["1/1"]),
        ("G6PD", 154531390, [nonpar_gt, "0/1"]),
    ]
    variants = []
    blocks = []
    for gene, start, calls in coding:
        for pos, gt in enumerate(calls, start):
            variants.append(
                f"chrX\t{pos}\t.\tA\tT\t50\tPASS\tCSQ=T|stop_gained|HIGH|{gene}"
                f"\tGT:DP:GQ:AD\t{gt}:30:60:{'15,15' if gt == '0/1' else '0,30'}\n"
            )
        # DP 6 is below the diploid floor but above the biological haploid
        # floor. The diploid-encoded block must still contribute all its bases.
        depth = 6 if sex == "XY" and gene in {"MECP2", "G6PD"} else 30
        blocks.append(
            f"chrX\t{start + len(calls)}\t.\tA\t<NON_REF>\t.\tPASS\tEND={start + 9}"
            f"\tGT:DP:GQ:MIN_DP\t0/0:{depth}:60:{depth}\n"
        )
    vcf = tmp_path / "x-calls.vcf"
    vcf.write_text(
        "".join(
            line
            for line in header.splitlines(keepends=True)
            if not line.startswith("##ALT=")
        )
        + columns
        + "".join(variants),
        encoding="utf-8",
    )
    # #1886: a companion with unspecified sex must not hide the VCF policy.
    if sex == "XY" and nonpar_gt == "1/1":
        header = header.replace('Sex="XY"', 'Sex=""')
    gvcf.write_text(
        header
        + columns
        + "".join(sorted(variants + blocks, key=lambda row: int(row.split("\t")[1]))),
        encoding="utf-8",
    )
    model = tmp_path / "x-exons.tsv"
    model.write_text(
        "#contig\tchrX\t156040895\n"
        "gene\ttranscript\ttag\tstrand\texon\texons\tchrom\tstart\tend\tcds_start\tcds_end\tlimitations\n"
        + "".join(
            f"{gene}\tNM_{gene}\tMANE Select\t+\t1\t1\tchrX\t{start}\t{start + 9}\t"
            f"{start}\t{start + 9}\t\n"
            for gene, start, _ in coding
        ),
        encoding="utf-8",
    )
    result = api.health.panel_audit(
        api.HealthPanelAuditParams(
            panel=panel,
            vcf_input=Path(bgzip_index_fast(vcf)),
            gvcf=gvcf,
            exons=model,
            research_panel=True,
            null_sets=100,
        )
    )
    report = next(o for o in result.outputs if o.role == "panel_audit")
    groups = json.loads(Path(report.path).read_text(encoding="utf-8"))["groups"]
    null, boundary = (group["calibration"] for group in groups)
    if not sex:
        assert null["reason"] == "no_eligible_target_genes"
        assert null["excluded_targets"] == {
            "PLCXD1": "chromosome_out_of_scope",
            "G6PD": "chromosome_out_of_scope",
        }
        return
    assert null["observed_matched_bp"] == null["null_mean_matched_bp"] == 20
    strata = {
        row["chromosome_class"]: (row["target_genes"], row["control_genes"])
        for row in null["strata"]
    }
    if sex == "XY":
        assert strata == {"X_diploid": (1, 1), "X_haploid": (1, 1)}
        assert null["observed_allele_copies"] == 3
        assert null["null_histogram"] == {"3": 100}
        assert boundary["excluded_targets"] == {"XG": "mixed_x_ploidy"}
    else:
        assert strata == {"X_diploid": (2, 2)}
        assert null["observed_allele_copies"] == 5
        assert null["null_histogram"] == {"4": 100}
        assert boundary["observed_matched_bp"] == 10


@needs_htslib
@pytest.mark.parametrize("end", [11796331, 248956422])
def test_1287_only_incomplete_called_regions_block_null_calibration(
    tmp_path: Path,
    end: int,
) -> None:
    from wgsextract_cli.core.reference_evidence import Provenance

    panel, vcf, _ = _audit_inputs(tmp_path, phase_set="1")
    with gzip.open(vcf, "rt", encoding="utf-8") as stream:
        header, body = stream.read().split("#CHROM", 1)
    start = 1 if end == 248956422 else 11796321
    region = f"chr1:{start}-{end}"
    policy = Provenance("bcftools", "1.23", "gq", region=region)
    restricted = tmp_path / "restricted.vcf"
    restricted.write_text(
        header + policy.header() + "\n#CHROM" + body, encoding="utf-8"
    )
    model = tmp_path / "exons.tsv"
    model.write_text(
        "#contig\tchr1\t248956422\n"
        "gene\ttranscript\ttag\tstrand\texon\texons\tchrom\tstart\tend\tcds_start\tcds_end\tlimitations\n"
        "MTHFR\tNM_005957.5\tMANE Select\t+\t1\t1\tchr1\t11796321\t11796330\t11796321\t11796330\t\n",
        encoding="utf-8",
    )
    result = api.health.panel_audit(
        api.HealthPanelAuditParams(
            panel=panel,
            vcf_input=restricted,
            research_panel=True,
            null_sets=100,
            exons=model,
            outdir=tmp_path / "regional",
        ),
        check=False,
    )
    if start == 1:
        assert result.exit_code == 0 and result.outputs
    else:
        assert result.exit_code == 2
        assert result.error and region in result.error.message
        assert not result.outputs


@needs_htslib
def test_1287_missing_mane_reference_requires_explicit_download(tmp_path: Path) -> None:
    panel, vcf, _ = _audit_inputs(tmp_path, phase_set="1")
    library = tmp_path / "library"
    library.mkdir()
    result = api.health.panel_audit(
        api.HealthPanelAuditParams(
            panel=panel,
            vcf_input=vcf,
            ref=library,
            research_panel=True,
            null_sets=100,
            outdir=tmp_path / "local",
        ),
        check=False,
    )
    assert result.exit_code == 3
    assert result.error and "mane-grch38-v1.tsv.gz" in result.error.message
    assert "--download" in result.error.message
    assert not list(library.iterdir())


def test_1429_expected_counts_cannot_replace_callable_cds(tmp_path: Path) -> None:
    document = _panel()
    document["calibration"]["match_on"] = ["gnomad_expected_syn"]
    with pytest.raises(jsonschema.ValidationError):
        _validate_schema(document, SCHEMA)
    result = _check(_write(tmp_path, document, ".json"))
    assert result.exit_code == 1
    assert result.details is not None
    assert any(
        issue["location"] == "calibration.match_on"
        for issue in result.details["problems"]
    )


def test_panel_bed_accepts_hgnc_ids(tmp_path):
    result = api.health.panel_bed(
        api.HealthPanelBedParams(genes=("HGNC:613",), pad_kb=0, outdir=tmp_path)
    )
    (output,) = result.outputs
    assert Path(output.path).read_text(encoding="utf-8").split() == [
        "chr19",
        "44905795",
        "44909393",
        "APOE",
    ]


def test_3157_large_integer_gets_bound_diagnostic(tmp_path):
    panel = _panel()
    panel["defaults"]["max_af"] = 10**400
    result = _check(_write(tmp_path, panel, ".json"))
    assert result.status == "failed"
    assert "max_af" in str(result.details)


def test_3157_allele_name_cannot_end_with_newline(tmp_path):
    panel = _panel()
    alleles = panel["haplotypes"][0]["alleles"]
    name = next(iter(alleles))
    alleles[name + "\n"] = alleles.pop(name)
    result = _check(_write(tmp_path, panel, ".json"))
    assert result.status == "failed"
    assert "allele name" in str(result.details)
