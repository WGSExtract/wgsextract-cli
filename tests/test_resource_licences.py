"""Issue 2615: enforce docs/standards/resource-licences.md against resource registries."""

from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit

from wgsextract_cli.api._specs._examples_catalog import EXAMPLES
from wgsextract_cli.api._specs._target_cnv_data import ASSEMBLIES as TARGET_CNV_BUILDS
from wgsextract_cli.api._specs.reads import DORADO_MODELS
from wgsextract_cli.core import (
    _acmg_data_plan,
    aadr_resources,
    ancestry_reference,
    annotation_resources,
    benchmark_models,
    bigwig_resources,
    bwa_mem2,
    cytobands,
    dbsnp,
    gene_map,
    gnomad_af,
    gnomad_sv,
    imputation_panel,
    managed_binaries,
    methylation_annotations,
    mini_genome,
    native_deepvariant,
    optional_tools,
    panel_reference,
    pgs,
    pgs_reference,
    pharmcat_resources,
    pharmgkb,
    regulatory_data,
    somalier_resources,
    ybrowse,
    ybrowse_grch37,
)
from wgsextract_cli.core.microarray import raw_liftover_chains
from wgsextract_cli.core.ref_library.catalog import (
    FALLBACK_GENOMES,
    PET_GENOMES,
)
from wgsextract_cli.core.ref_library.needs import ANNOTATION_COMMANDS
from wgsextract_cli.server.reference_resources import RESOURCE_INSTALLS

ROOT = Path(__file__).resolve().parents[1]
STANDARD_DOC = ROOT / "docs/standards/resource-licences.md"
RESOURCE_MIRRORS_JSON = ROOT / "src/wgsextract_cli/assets/resource_mirrors.json"
SEED_GENOMES_CSV = ROOT / "src/wgsextract_cli/assets/reference/seed_genomes.csv"
YLEAF_TREES_JSON = ROOT / "src/wgsextract_cli/ydna/yleaf_native/trees.json"
YLEAF_MANIFEST_JSON = ROOT / "src/wgsextract_cli/ydna/yleaf_native/data_manifest.json"
HAPLOGREP_TREES_JSON = ROOT / "src/wgsextract_cli/core/haplogrep_trees.json"
CLAIR3_MODELS_JSON = ROOT / "src/wgsextract_cli/assets/clair3/models.json"
GENE_LISTS_JSON = ROOT / "src/wgsextract_cli/assets/report/gene_lists.json"
CPIC_JSON = ROOT / "src/wgsextract_cli/assets/report/cpic.json"
RIGHTS_JSON = ROOT / "src/wgsextract_cli/assets/resource_terms/rights.json"

EXPECTED_HEADERS = (
    "ID",
    "Category",
    "Upstream source",
    "Licence summary",
    "allowed_use",
    "Commercial licence required",
    "Source location",
)
VALID_CATEGORIES = frozenset(
    {
        "annotation",
        "clinical-pgx",
        "lineage-tree",
        "reference-genome",
        "liftover-chain",
        "microarray",
        "ancestry-population",
        "variant-model",
        "managed-tool",
        "bundled-dataset",
        "external-service",
        "example-benchmark",
    }
)
VALID_USE_TYPES = frozenset({"personal", "academic", "commercial"})
VALID_COMMERCIAL_FLAGS = frozenset({"no", "yes", "unverified"})
_MARKDOWN_LINK = re.compile(r"\[[^\]]+\]\((https://[^)\s]+)\)")
_BACKTICK = re.compile(r"`([^`]+)`")


@dataclass(frozen=True)
class LicenceEntry:
    resource_id: str
    category: str
    upstream_source: str
    licence_summary: str
    allowed_use_raw: str
    allowed_use: frozenset[str] | None  # None when marked unverified
    commercial_licence_required: str
    source_location: str


def _strip_code(cell: str) -> str:
    text = cell.strip()
    if len(text) >= 2 and text.startswith("`") and text.endswith("`"):
        return text[1:-1].strip()
    return text


def _split_row(line: str) -> list[str]:
    stripped = line.strip()
    assert stripped.startswith("|") and stripped.endswith("|"), f"Malformed row: {line}"
    return [cell.strip() for cell in stripped[1:-1].split("|")]


@cache
def load_register() -> dict[str, LicenceEntry]:
    """Parse the source-of-truth Markdown table from resource-licences.md."""
    text = STANDARD_DOC.read_text(encoding="utf-8")
    lines = text.splitlines()
    start: int | None = None
    for index, line in enumerate(lines):
        if line.strip() == "## Resource licence register":
            start = index + 1
            break
    assert start is not None, "Missing '## Resource licence register' section"

    table_lines: list[str] = []
    for line in lines[start:]:
        stripped = line.strip()
        if not stripped:
            if table_lines:
                break
            continue
        if stripped.startswith("|"):
            table_lines.append(stripped)
        elif table_lines:
            break

    assert len(table_lines) >= 3, "Resource licence register table has no data rows"
    headers = tuple(_split_row(table_lines[0]))
    assert headers == EXPECTED_HEADERS, f"Unexpected table headers: {headers}"
    separator = _split_row(table_lines[1])
    assert len(separator) == len(EXPECTED_HEADERS) and all(
        set(cell) <= {"-", ":"} and "-" in cell for cell in separator
    ), f"Malformed separator row: {table_lines[1]}"

    entries: dict[str, LicenceEntry] = {}
    for raw_line in table_lines[2:]:
        cells = _split_row(raw_line)
        assert len(cells) == len(EXPECTED_HEADERS), (
            f"Expected {len(EXPECTED_HEADERS)} columns, got {len(cells)}: {raw_line}"
        )
        resource_id = _strip_code(cells[0])
        assert resource_id, f"Empty ID in row: {raw_line}"
        assert resource_id not in entries, f"Duplicate resource ID: {resource_id}"

        allowed_raw = _strip_code(cells[4])
        if allowed_raw == "unverified":
            allowed_use: frozenset[str] | None = None
        else:
            parts = [part.strip() for part in allowed_raw.split(",") if part.strip()]
            assert parts, f"{resource_id}: empty allowed_use"
            assert len(parts) == len(set(parts)), (
                f"{resource_id}: duplicate allowed_use values in {allowed_raw!r}"
            )
            unknown = set(parts) - VALID_USE_TYPES
            assert not unknown, f"{resource_id}: invalid allowed_use {unknown}"
            allowed_use = frozenset(parts)

        entries[resource_id] = LicenceEntry(
            resource_id=resource_id,
            category=_strip_code(cells[1]),
            upstream_source=cells[2],
            licence_summary=cells[3],
            allowed_use_raw=allowed_raw,
            allowed_use=allowed_use,
            commercial_licence_required=_strip_code(cells[5]),
            source_location=cells[6],
        )
    return entries


def test_2615_register_schema_consistency_and_source_paths() -> None:
    register = load_register()
    assert register, "Resource licence register must not be empty"

    for entry in register.values():
        assert entry.category in VALID_CATEGORIES, (
            f"{entry.resource_id}: invalid category {entry.category!r}"
        )
        links = _MARKDOWN_LINK.findall(entry.upstream_source)
        assert links, (
            f"{entry.resource_id}: upstream source lacks https:// link: "
            f"{entry.upstream_source!r}"
        )
        for link in links:
            parsed = urlsplit(link)
            assert parsed.scheme == "https" and parsed.netloc, (
                f"{entry.resource_id}: malformed URL {link!r}"
            )
        assert entry.licence_summary.strip(), (
            f"{entry.resource_id}: empty licence summary"
        )
        assert entry.commercial_licence_required in VALID_COMMERCIAL_FLAGS, (
            f"{entry.resource_id}: invalid commercial_licence_required "
            f"{entry.commercial_licence_required!r}"
        )
        if entry.allowed_use is None:
            assert entry.commercial_licence_required in {"unverified", "yes"}, (
                f"{entry.resource_id}: unverified allowed_use cannot claim "
                "commercial_licence_required='no'"
            )
            summary_lower = entry.licence_summary.casefold()
            assert any(
                token in summary_lower
                for token in ("unverified", "unspecified", "unresolved")
            ), (
                f"{entry.resource_id}: unverified entry must explain why in "
                "licence summary"
            )
        elif "commercial" in entry.allowed_use:
            assert entry.commercial_licence_required == "no", (
                f"{entry.resource_id}: commercial allowed_use must have "
                "commercial_licence_required='no'"
            )
        else:
            assert entry.commercial_licence_required == "yes", (
                f"{entry.resource_id}: non-commercial allowed_use must have "
                "commercial_licence_required='yes'"
            )

        paths = _BACKTICK.findall(entry.source_location)
        assert paths, f"{entry.resource_id}: source_location lacks repo paths"
        for rel in paths:
            assert (ROOT / rel).exists(), (
                f"{entry.resource_id}: source_location path does not exist: {rel}"
            )


def test_2615_server_installers_and_annotation_registries_covered() -> None:
    register = load_register()

    installer_to_ids: dict[str, tuple[str, ...]] = {
        "bootstrap": ("bootstrap",),
        "gene-map": ("gene-map",),
        "dbsnp": ("dbsnp",),
        "cytobands": ("cytobands",),
        "microarray-targets": ("microarray-targets",),
        "aadr": ("aadr-2m",),
        "ancestry": ("ancestry-ref",),
        "pgs": ("pgs-ref-2", "pgs-catalog-scores"),
        "ybrowse": ("ybrowse",),
        "test-genome": ("test-genome",),
        "clinvar": ("clinvar",),
        "revel": ("revel",),
        "gnomad": ("gnomad-v2.1.1", "gnomad-v4.1"),
        "cadd": ("cadd",),
        "gerp": ("gerp-hg38", "gerp-hg19"),
        "phylop": ("phylop",),
        "spliceai": ("spliceai",),
        "alphamissense": ("alphamissense",),
        "pharmgkb": ("pharmgkb",),
        "gtex": ("gtex-v10",),
        "regulatory": ("regulatory-screen",),
        "vep": ("vep-cache",),
    }
    missing_installers = set(RESOURCE_INSTALLS) - set(installer_to_ids)
    assert not missing_installers, (
        f"RESOURCE_INSTALLS keys missing from licence register mapping: "
        f"{sorted(missing_installers)}"
    )
    for installer, ids in installer_to_ids.items():
        assert installer in RESOURCE_INSTALLS, f"Stale installer key: {installer}"
        for resource_id in ids:
            assert resource_id in register, (
                f"Installer {installer!r} references missing register ID {resource_id!r}"
            )

    for command, spec in ANNOTATION_COMMANDS.items():
        assert spec.resource in installer_to_ids, (
            f"ANNOTATION_COMMANDS[{command!r}] resource {spec.resource!r} uncovered"
        )

    assert annotation_resources.CLINVAR_URLS and "clinvar" in register
    assert annotation_resources.REVEL_URLS and "revel" in register
    assert annotation_resources.GNOMAD_URLS and "gnomad-v2.1.1" in register
    assert annotation_resources.SPLICEAI_URLS and "spliceai" in register
    assert annotation_resources.ALPHAMISSENSE_URLS and "alphamissense" in register
    assert annotation_resources.CADD_FILES and "cadd" in register
    assert bigwig_resources.PHYLOP_URLS and "phylop" in register
    assert set(bigwig_resources.GERP_URLS) == {"hg38", "hg19"}
    assert {"gerp-hg38", "gerp-hg19"} <= set(register)
    assert gnomad_af.GNOMAD_V4_URL and "gnomad-v4.1" in register
    assert gnomad_sv.CATALOGUES and "gnomad-sv" in register
    assert dbsnp.DBSNP_SOURCES and "dbsnp" in register
    assert cytobands.CYTOBAND_SOURCES and "cytobands" in register
    assert gene_map.GENE_MAP_URLS and "gene-map" in register
    assert pharmgkb.CLINICAL_URL and pharmgkb.VARIANTS_URL and "pharmgkb" in register
    assert regulatory_data.URL and "regulatory-screen" in register
    assert ybrowse.SOURCE_URL and "ybrowse" in register
    assert aadr_resources.AADR_2M_URL and "aadr-2m" in register
    assert ancestry_reference.URL and "ancestry-ref" in register
    assert imputation_panel.PANEL_ID and {
        "imputation-1kgp-panel",
        "imputation-glimpse-maps",
    } <= set(register)
    assert somalier_resources.SITES and {
        "somalier-sites-labels",
        "somalier-sketches",
    } <= set(register)
    assert panel_reference.PANEL_RELEASE and "panel-reference" in register
    assert pharmcat_resources.REFERENCE_URL and {
        "pharmcat-reference",
        "pharmcat-pipeline",
    } <= set(register)
    assert methylation_annotations.UCSC_HG38 and "methylation-cpg-hg38" in register
    assert bwa_mem2.PREBUILT_INDEXES and "bwa-mem2-hs38dh-index" in register
    assert TARGET_CNV_BUILDS and "target-cnv-giab-v3.5" in register
    assert mini_genome.URL and "test-genome" in register


def _mirror_id_to_register_id(mirror_id: str) -> str | None:
    if mirror_id in {"gtex-hg38", "gtex-pairs-hg38"}:
        return "gtex-v10"
    if mirror_id.startswith("clinvar-"):
        return "clinvar"
    if mirror_id.startswith("revel-"):
        return "revel"
    if mirror_id.startswith("phylop-"):
        return "phylop"
    if mirror_id in {"gnomad-hg38", "gnomad-hg19"}:
        return "gnomad-v2.1.1"
    if mirror_id.startswith("gnomad-v4-"):
        return "gnomad-v4.1"
    if mirror_id.startswith("spliceai-"):
        return "spliceai"
    if mirror_id.startswith("alphamissense-"):
        return "alphamissense"
    if mirror_id in {"gerp-hg38", "gerp-hg19"}:
        return mirror_id
    if mirror_id.startswith("gene-map-"):
        return "gene-map"
    if mirror_id.startswith("cadd-"):
        return "cadd"
    if mirror_id.startswith("pharmgkb-"):
        return "pharmgkb"
    if mirror_id.startswith("gene-list-acmg-sf-"):
        return "acmg-sf-gene-lists"
    if mirror_id == "bootstrap-current":
        return "bootstrap"
    if mirror_id == "benchmark-mini":
        return "test-genome"
    if mirror_id.startswith("benchmark-real-1x-"):
        return "benchmark-real-1x"
    if mirror_id.startswith("benchmark-real-30x-"):
        return "benchmark-real-30x"
    if mirror_id == "ensembl-grch38-to-grch37-chain":
        return "chain:ensembl-assembly-mapping"
    return None


def test_2615_resource_mirrors_catalog_completely_covered() -> None:
    register = load_register()
    mirrors = json.loads(RESOURCE_MIRRORS_JSON.read_text(encoding="utf-8"))
    uncovered: list[str] = []
    for row in mirrors["resources"]:
        mirror_id = row["id"]
        target = _mirror_id_to_register_id(mirror_id)
        if target is None or target not in register:
            uncovered.append(mirror_id)
    assert not uncovered, (
        f"resource_mirrors.json entries missing from resource-licences.md: {uncovered}"
    )


def test_2615_acmg_sources_covered_and_restricted_flags_match() -> None:
    register = load_register()
    acmg_to_id = {
        "clinvar": "clinvar",
        "clinvar_protein": "clinvar",
        "gnomad": "gnomad-v4.1",
        "gnomad_genes": "gnomad-v4.1",
        "omim": "acmg-clingen",
        "revel": "revel",
        "spliceai": "spliceai",
        "phylop": "phylop",
        "repeatmasker": "acmg-repeatmasker",
        "lcr": "acmg-region-masks",
        "segdup": "acmg-region-masks",
    }
    for source in _acmg_data_plan.SOURCES:
        assert source.key in acmg_to_id, (
            f"ACMG source {source.key!r} missing from licence register mapping"
        )
        entry = register[acmg_to_id[source.key]]
        if source.restricted:
            assert entry.commercial_licence_required == "yes", (
                f"Restricted ACMG source {source.key!r} must require a commercial licence"
            )
            assert entry.allowed_use is None or "commercial" not in entry.allowed_use, (
                f"Restricted ACMG source {source.key!r} must not allow commercial use"
            )
    region_masks = register["acmg-region-masks"]
    assert region_masks.allowed_use is None
    assert region_masks.commercial_licence_required == "unverified"


def test_2615_reference_genomes_and_chains_completely_covered() -> None:
    register = load_register()
    genome_rows = [
        entry for entry in register.values() if entry.category == "reference-genome"
    ]
    documented_codes: set[str] = set()
    for row in genome_rows:
        documented_codes.update(_BACKTICK.findall(row.licence_summary))

    with SEED_GENOMES_CSV.open(newline="", encoding="utf-8") as handle:
        seed_codes = {row["Pyth Code"].strip() for row in csv.DictReader(handle)}
    catalog_codes = (
        seed_codes
        | {row["code"] for row in FALLBACK_GENOMES}
        | {row["code"] for row in PET_GENOMES}
    )
    missing_genomes = catalog_codes - documented_codes
    assert not missing_genomes, (
        f"Reference genome codes missing from resource-licences.md: "
        f"{sorted(missing_genomes)}"
    )

    chain_to_id = {
        "NCBI36_to_GRCh37.chain.gz": "chain:ensembl-assembly-mapping",
        "GRCh37_to_NCBI36.chain.gz": "chain:ensembl-assembly-mapping",
        "GRCh37_to_GRCh38.chain.gz": "chain:ensembl-assembly-mapping",
        "GRCh38_to_GRCh37.chain.gz": "chain:ensembl-assembly-mapping",
        "NCBI36_to_GRCh38.chain.gz": "chain:ensembl-assembly-mapping",
        "GRCh38_to_NCBI36.chain.gz": "chain:ensembl-assembly-mapping",
        "hg19-chm13v2.chain.gz": "chain:t2t-chm13",
        "chm13v2-hg19.chain.gz": "chain:t2t-chm13",
        "grch38-chm13v2.chain.gz": "chain:t2t-chm13",
        "chm13v2-grch38.chain.gz": "chain:t2t-chm13",
        ybrowse_grch37.CHAIN_NAME: "chain:ensembl-assembly-mapping",
    }
    registered_chains = {
        chain.name for chain in raw_liftover_chains.CHAINS.values()
    } | {ybrowse_grch37.CHAIN_NAME}
    missing_chains = registered_chains - set(chain_to_id)
    assert not missing_chains, (
        f"Registered liftover chains missing from licence register: "
        f"{sorted(missing_chains)}"
    )
    for chain_name, register_id in chain_to_id.items():
        assert register_id in register, (
            f"Chain {chain_name!r} maps to missing register ID {register_id!r}"
        )


def test_2615_trees_models_gene_lists_pgs_tools_and_examples_covered() -> None:
    register = load_register()

    yleaf_trees = json.loads(YLEAF_TREES_JSON.read_text(encoding="utf-8"))["trees"]
    yleaf_tree_map = {
        "yfull": ("yleaf:yfull-tree", "yleaf:yfull-positions"),
        "theytree": ("yleaf:theytree",),
        "yfull_v10": ("yleaf:yfull-v10",),
        "ftdna": ("yleaf:ftdna", "yleaf:yfull-positions"),
        "isogg": ("yleaf:isogg", "yleaf:yfull-positions"),
    }
    assert not (set(yleaf_trees) - set(yleaf_tree_map)), (
        f"Uncovered yleaf trees: {sorted(set(yleaf_trees) - set(yleaf_tree_map))}"
    )
    for ids in yleaf_tree_map.values():
        assert set(ids) <= set(register)

    yleaf_archives = json.loads(YLEAF_MANIFEST_JSON.read_text(encoding="utf-8"))[
        "archives"
    ]
    archive_row = register["yleaf:archives"]
    documented_archives = set(_BACKTICK.findall(archive_row.licence_summary))
    assert not (set(yleaf_archives) - documented_archives), (
        f"Uncovered yleaf archives: {sorted(set(yleaf_archives) - documented_archives)}"
    )

    haplogrep_trees = json.loads(HAPLOGREP_TREES_JSON.read_text(encoding="utf-8"))[
        "trees"
    ]
    for tree_id in haplogrep_trees:
        assert f"haplogrep:{tree_id}" in register, (
            f"Haplogrep tree {tree_id!r} missing from resource-licences.md"
        )

    clair3_models = json.loads(CLAIR3_MODELS_JSON.read_text(encoding="utf-8"))["models"]
    for model_id, meta in clair3_models.items():
        url = meta["url"]
        if "/clair3_models_pytorch/" in url:
            assert "clair3-models-hku" in register
        elif "/clair3_models_rerio_pytorch/" in url:
            assert "clair3-models-rerio" in register
        else:
            raise AssertionError(
                f"Clair3 model {model_id!r} from unmapped source URL: {url}"
            )

    dv_summary_tokens = set(
        _BACKTICK.findall(register["deepvariant-weights"].licence_summary)
    )
    missing_dv = set(native_deepvariant.WEIGHTS_SHA256) - dv_summary_tokens
    assert not missing_dv, f"Uncovered DeepVariant models: {sorted(missing_dv)}"

    dorado_models = register["dorado-models"]
    dorado_tokens = set(_BACKTICK.findall(dorado_models.licence_summary))
    missing_dorado = set(DORADO_MODELS) - dorado_tokens
    assert not missing_dorado, (
        f"Uncovered Dorado model complexes: {sorted(missing_dorado)}"
    )
    assert dorado_models.allowed_use is None
    assert dorado_models.commercial_licence_required != "no"

    gene_lists = json.loads(GENE_LISTS_JSON.read_text(encoding="utf-8"))["lists"]
    acmg_sf_tokens = set(
        _BACKTICK.findall(register["acmg-sf-gene-lists"].licence_summary)
    )
    assert not (set(gene_lists) - acmg_sf_tokens), (
        f"Uncovered built-in gene lists: {sorted(set(gene_lists) - acmg_sf_tokens)}"
    )
    cpic = json.loads(CPIC_JSON.read_text(encoding="utf-8"))
    assert cpic["url"] and "cpic" in register

    assert pgs.CURATED and pgs_reference.URL
    assert {
        "pgs-score:PGS005198",
        "pgs-score:PGS000027",
        "pgs-catalog-scores",
        "pgs-ref-2",
    } <= set(register)

    for tool_name, specs in managed_binaries.MANAGED_BINARIES.items():
        reg_id = f"tool:{tool_name}"
        assert reg_id in register, f"Managed binary {tool_name!r} missing from register"
        if any(spec.license is not None for spec in specs.values()):
            assert register[reg_id].commercial_licence_required == "yes"
            assert (
                register[reg_id].allowed_use is None
                or "commercial" not in register[reg_id].allowed_use
            )
    for jar_tool in optional_tools.MANAGED_JAR_TOOLS:
        assert f"tool:{jar_tool}" in register, (
            f"Managed JAR tool {jar_tool!r} missing from register"
        )

    for example in EXAMPLES:
        if "giab" in example.tags:
            assert "examples-giab-hg008" in register
        else:
            assert "examples-1kg-hgsvc2" in register
    benchmark_to_id = {
        "real": "test-genome",
        "real-1x": "benchmark-real-1x",
        "real-30x": "benchmark-real-30x",
    }
    for tag in benchmark_models.REAL_BENCHMARK_DATASETS:
        assert tag in benchmark_to_id, (
            f"New benchmark dataset {tag!r} missing from resource-licences.md"
        )
        assert benchmark_to_id[tag] in register


def test_2615_known_use_type_restrictions_and_rights_json_alignment() -> None:
    register = load_register()

    non_commercial_ids = (
        "cadd",
        "revel",
        "spliceai",
        "pharmgkb",
        "haplogrep:mitotree-rcrs",
        "web:gene-iobio",
        "tool:dorado",
        "tool:cyrius",
        "benchmark-ont-hg002",
    )
    for resource_id in non_commercial_ids:
        entry = register[resource_id]
        assert entry.allowed_use == frozenset({"personal", "academic"}), (
            f"{resource_id}: expected personal + academic only, got {entry.allowed_use}"
        )
        assert entry.commercial_licence_required == "yes"

    # Legacy BMI score distinguishes academic research from personal use.
    pgs000027 = register["pgs-score:PGS000027"]
    assert pgs000027.allowed_use == frozenset({"academic"})
    assert pgs000027.commercial_licence_required == "yes"

    unrestricted_ids = (
        "clinvar",
        "alphamissense",
        "gnomad-v4.1",
        "gnomad-sv",
        "dbsnp",
        "gene-map",
        "cytobands",
        "phylop",
        "gerp-hg38",
        "regulatory-screen",
        "vep-cache",
        "acmg-clingen",
        "cpic",
        "pgs-score:PGS005198",
        "yleaf:yfull-tree",
        "yleaf:theytree",
        "ybrowse",
        "ref-genome:t2t-chm13",
        "ref-genome:t2t-hg002",
        "ref-genome:igsr-ncbi",
        "ref-genome:ensembl",
        "chain:t2t-chm13",
        "chain:ensembl-assembly-mapping",
        "aadr-2m",
        "imputation-1kgp-panel",
        "somalier-sketches",
        "tool:plink2",
        "tool:paraphase",
    )
    for resource_id in unrestricted_ids:
        entry = register[resource_id]
        assert entry.allowed_use == VALID_USE_TYPES, (
            f"{resource_id}: expected all use types, got {entry.allowed_use}"
        )
        assert entry.commercial_licence_required == "no"

    # Cross-check against rights.json: any genome/tree/model marked 'unspecified'
    # there must stay unverified (never silently promoted to commercial='no').
    rights = json.loads(RIGHTS_JSON.read_text(encoding="utf-8"))
    unspecified_refs = {
        code
        for row in rights["records"]
        if row["catalog"] == "reference" and "unspecified" in row["license"].lower()
        for code in row["entries"]
    }
    for entry in register.values():
        if entry.category != "reference-genome":
            continue
        codes = set(_BACKTICK.findall(entry.licence_summary))
        if codes & unspecified_refs:
            assert entry.allowed_use is None, (
                f"{entry.resource_id} contains unspecified rights.json genomes "
                f"{sorted(codes & unspecified_refs)} and must stay unverified"
            )
            assert entry.commercial_licence_required != "no"
