"""Slice 4 regressions: centralized legal/licence gates, zero drift with rights.json, and GUI references."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import tomllib

from wgsextract_cli.commands.health import cyp2d6, paraphase
from wgsextract_cli.core import managed_binaries, pgs, pharmgkb
from wgsextract_cli.core.command_messages import info as info_messages
from wgsextract_cli.core.readiness import model as readiness_model
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.policy import (
    SUPPORTED_LOCALES,
    canonical_resource_license_id,
    cyrius_license_policy,
    dorado_license_policy,
    gene_iobio_license_policy,
    is_pgs_author_license,
    licenses_policy,
    load_default_policy,
    load_policy,
    paraphase_license_policy,
    pgs_catalog_policy,
    readiness_terms_notice,
    resource_license,
    resource_license_summary,
)
from wgsextract_cli.ydna.yleaf_native import trees as yleaf_trees

REPO_ROOT = Path(__file__).resolve().parents[1]
RIGHTS_JSON = (
    REPO_ROOT / "src" / "wgsextract_cli" / "assets" / "resource_terms" / "rights.json"
)
YLEAF_TREES_JSON = (
    REPO_ROOT / "src" / "wgsextract_cli" / "ydna" / "yleaf_native" / "trees.json"
)
BUILTIN_STRINGS_DIR = REPO_ROOT / "gui" / "resources" / "BuiltinStrings"


def _rights_record_by_entry() -> dict[str, dict[str, object]]:
    payload = json.loads(RIGHTS_JSON.read_text(encoding="utf-8"))
    by_entry: dict[str, dict[str, object]] = {}
    for record in payload["records"]:
        for entry_id in record["entries"]:
            by_entry[entry_id] = record
    return by_entry


def test_python_tool_and_resource_licence_gates_match_central_policy() -> None:
    policy = load_default_policy()
    lic = licenses_policy()
    assert lic == policy.licenses

    # Dorado licence gate (managed_binaries.py).
    dorado = dorado_license_policy()
    assert managed_binaries.DORADO_LICENSE.name == dorado.name
    assert managed_binaries.DORADO_LICENSE.terms == dorado.terms
    assert managed_binaries.DORADO_LICENSE.url == dorado.url
    assert dorado.consent_version == policy.clinical.consent_versions.dorado_license
    for spec in managed_binaries.MANAGED_BINARIES["dorado"].values():
        assert spec.license == managed_binaries.DORADO_LICENSE
        with pytest.raises(UsageError, match="--accept-license"):
            managed_binaries.install("dorado", spec, accept_license=False)

    # Paraphase dual-licence engine & PL:PACBIO enforcement.
    para = paraphase_license_policy()
    assert paraphase.BSD_LICENSE == para.bsd_license
    assert paraphase.PACBIO_LICENSE == para.pacbio_license
    assert paraphase.PACBIO_REQUIRED_PLATFORM_TAG == para.pacbio_required_platform_tag
    assert paraphase.PINNED_VERSION == para.pinned_bsd_version
    with pytest.raises(UsageError, match=f"PL:{para.pacbio_required_platform_tag}"):
        paraphase._platform("@HD\tVN:1.6\n@RG\tID:rg1\tPL:ONT\tSM:s1\n", licensed=True)

    # Cyrius PolyForm Strict non-bundling constraint.
    cyrius = cyrius_license_policy()
    assert cyrius.bundle_allowed is False
    assert cyrius.noncommercial_only is True
    assert cyp2d6.LICENSE_NOTE == f" ({cyrius.note.rstrip('.')})"

    # PGS Catalog author-licence rules & curated non-NC score map.
    pgs_pol = pgs_catalog_policy()
    assert pgs.CATALOG_DEFAULT_LICENSE == pgs_pol.default_license
    assert pgs.CATALOG_ORIGIN == pgs_pol.catalog_origin
    assert pgs.WEIGHTS_ROOT == pgs_pol.weights_root
    assert pgs.ATTRIBUTION_LICENSE.pattern == pgs_pol.attribution_license_regex
    assert pgs.CURATED == dict(pgs_pol.curated_scores)
    assert pgs.CURATED["bmi"] == "PGS005198"
    assert "PGS000027" not in pgs.CURATED.values()

    # PharmGKB / ClinPGx.
    pharmgkb_pol = resource_license("pharmgkb")
    assert pharmgkb.POLICY_URL == pharmgkb_pol.license_url
    assert pharmgkb.ATTRIBUTION == pharmgkb_pol.attribution
    assert pharmgkb.LICENSE == f"{pharmgkb_pol.license} ({pharmgkb_pol.license_url})"

    # gene.iobio CLI help and consent alignment.
    iobio = gene_iobio_license_policy()
    assert iobio.license_summary in info_messages.CLI_HELP["cmd_info-gene"]
    assert iobio.consent_version == policy.clinical.consent_versions.gene_iobio
    assert (
        iobio.consent_version
        == policy.network_links.external_tools.gene_iobio_consent_version
    )

    # Readiness terms notice.
    assert readiness_model.TERMS_NOTICE == readiness_terms_notice()
    assert (
        readiness_model.TERMS_NOTICE
        == policy.resolved_texts[lic.readiness_terms_notice_key]
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (None, False),
        ("", False),
        ("   ", False),
        (
            "PGS obtained from the Catalog should be cited appropriately, and used "
            "in accordance with any licensing restrictions set by the authors.",
            False,
        ),
        ("Creative Commons Attribution 4.0 International (CC BY 4.0).", False),
        ("Creative Commons Attribution 4.0 (CC BY 4.0)", False),
        ("CC-BY-4.0", False),
        ("Freely available to the academic community for research use.", True),
        ("Creative Commons Attribution-NonCommercial 4.0 (CC BY-NC 4.0).", True),
        ("Creative Commons Attribution-ShareAlike 4.0 (CC BY-SA 4.0)", True),
        ("CC BY 4.0. Commercial use needs the authors' permission.", True),
    ],
)
def test_pgs_author_license_policy_parity(text: str | None, expected: bool) -> None:
    assert is_pgs_author_license(text) is expected
    assert pgs.author_license(text) is expected


def test_rights_json_and_yleaf_trees_have_zero_drift_with_licenses_json() -> None:
    rights = _rights_record_by_entry()

    # Ancestry & AADR exact alignment with rights.json (Owner-approved #5).
    ancestry = resource_license("ancestry")
    for entry_id in (
        "ancestry-ref-1",
        "ancestry-regions-1",
        "ancestry-painting-1",
        "ancestry-painting-2",
    ):
        assert ancestry.license == rights[entry_id]["license"]
        assert ancestry.license_url == rights[entry_id]["license_url"]
        assert "unspecified" in ancestry.summary.casefold()
        assert "free for any use" not in ancestry.summary.casefold()

    aadr = resource_license("aadr")
    assert aadr.license == rights["ancestry-regions-2"]["license"]
    assert aadr.license_url == rights["ancestry-regions-2"]["license_url"]
    assert "unspecified" in aadr.summary.casefold()

    # MitoTree exact alignment with rights.json.
    mitotree = resource_license("mitotree-rcrs")
    assert mitotree.license == rights["mitotree"]["license"]
    assert mitotree.license_url == rights["mitotree"]["license_url"]
    assert mitotree.attribution == rights["mitotree"]["attribution"]
    assert mitotree.restrictions == rights["mitotree"]["restrictions"]
    assert mitotree.redistributable is False

    # PharmGKB / ClinPGx alignment with rights.json.
    pharmgkb_entry = resource_license("pharmgkb")
    clinpgx_rights = rights["clinpgx-clinicalAnnotations"]
    assert "CC-BY-SA-4.0" in pharmgkb_entry.license
    assert "CC-BY-SA-4.0" in str(clinpgx_rights["license"])
    assert "no sale" in pharmgkb_entry.license.casefold()
    assert "no sale" in str(clinpgx_rights["restrictions"]).casefold()
    assert pharmgkb_entry.redistributable is False

    # Cyrius alignment with rights.json.
    cyrius = cyrius_license_policy()
    cyrius_rights = rights["cyrius-pypi-1.1.1"]
    assert cyrius.pinned_version in str(cyrius_rights["attribution"])
    assert "PolyForm Strict" in str(cyrius_rights["license"])
    assert cyrius.bundle_allowed is False

    # PGS curated BMI score uses CC-BY-4.0 PGS005198, not academic-only PGS000027.
    assert rights[pgs_catalog_policy().curated_scores["bmi"]]["license"] == "CC-BY-4.0"
    assert (
        "academic-research-only" in str(rights["PGS000027"]["restrictions"]).casefold()
    )

    # Yleaf tree modules align across licenses.json, trees.json, rights.json, and runtime assets.
    trees_manifest = json.loads(YLEAF_TREES_JSON.read_text(encoding="utf-8"))["trees"]
    yfull_tree = resource_license("yleaf_yfull_tree")
    ybrowse_pos = resource_license("yleaf_ybrowse_positions")
    assert yfull_tree.license == trees_manifest["yfull"]["modules"]["tree"]["license"]
    assert yfull_tree.license == rights["yfull/tree"]["license"]
    assert (
        ybrowse_pos.license
        == trees_manifest["yfull"]["modules"]["positions"]["license"]
    )
    assert (
        ybrowse_pos.license == trees_manifest["ftdna"]["modules"]["polarity"]["license"]
    )
    assert (
        ybrowse_pos.license == trees_manifest["isogg"]["modules"]["polarity"]["license"]
    )
    assert "cc by-sa" in str(rights["yfull/positions"]["license"]).casefold()

    yfull_assets = yleaf_trees.tree_download_assets(
        "yfull", "hg38", Path("/tmp/reflib")
    )
    asset_licences = {
        asset.label: asset.licenses for asset in yfull_assets if "yfull" in asset.label
    }
    assert asset_licences["yfull tree"] == (yfull_tree.license,)
    assert asset_licences["yfull positions"] == (ybrowse_pos.license,)


def test_resource_license_aliases_localized_summaries_and_no_builtin_strings_drift() -> (
    None
):
    assert canonical_resource_license_id("gene-map") == "gene_map"
    assert canonical_resource_license_id("microarray-targets") == "microarray"
    assert resource_license("gene-map") == resource_license("gene_map")
    assert resource_license("microarray-targets") == resource_license("microarray")

    with pytest.raises(KeyError, match="Unknown resource license"):
        resource_license("no_such_resource")
    with pytest.raises(KeyError, match="Unknown resource license"):
        resource_license_summary("no_such_resource")

    # Every resource in licenses.json must match policy/locales/en.json verbatim and
    # resolve to non-empty translations in all 4 supported locales.
    en_policy = load_policy(region="default", locale="en")
    for res_id, entry in en_policy.licenses.resource_licenses.items():
        assert resource_license_summary(res_id, locale="en") == entry.summary
        assert (
            en_policy.resolved_texts[f"licenses.resource.{res_id}.summary"]
            == entry.summary
        )
        for locale in SUPPORTED_LOCALES:
            resolved = resource_license_summary(res_id, locale=locale)
            assert resolved.strip(), f"empty summary for {res_id} in {locale}"

    # Owner-approved #5: ancestry never claims "free for any use" in any locale,
    # and no parallel next.references.meta.*.license entries remain in BuiltinStrings.
    forbidden_ancestry = {
        "en": "free for any use",
        "de": "frei für jede Verwendung",
        "fr": "libre pour tout usage",
        "pt-BR": "livre para qualquer uso",
    }
    for locale, forbidden in forbidden_ancestry.items():
        summary = resource_license_summary("ancestry", locale=locale)
        assert forbidden not in summary

        toml_path = BUILTIN_STRINGS_DIR / f"strings.{locale}.toml"
        with toml_path.open("rb") as handle:
            table = tomllib.load(handle)
        stale_keys = [
            key
            for key in table
            if key.startswith("next.references.meta.") and key.endswith(".license")
        ]
        assert stale_keys == [], (
            f"{toml_path.name} still carries parallel licence keys: {stale_keys}"
        )
