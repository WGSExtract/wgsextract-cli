"""Schema validation and cross-layer (Python / Go / TS) parity tests for policy/."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import jsonschema
import pytest

from wgsextract_cli.policy import (
    SUPPORTED_LOCALES,
    SUPPORTED_REGIONS,
    canonical_policy_json,
    default_policy_root,
    detect_policy_region,
    load_policy,
    normalize_policy_locale,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
POLICY_ROOT = REPO_ROOT / "policy"
SCHEMA_PATH = POLICY_ROOT / "schemas" / "policy.1.schema.json"
PARITY_PAIRS = (
    ("default", "en"),
    ("US", "en"),
    ("EU", "de"),
    ("GB", "en"),
)


def _policy_json_files() -> list[Path]:
    files = sorted(
        path
        for folder in ("defaults", "regions", "locales")
        for path in (POLICY_ROOT / folder).glob("*.json")
    )
    assert files, "No policy JSON files found under policy/"
    return files


def test_policy_schema_validates_every_policy_json_file() -> None:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema)

    seen_defaults = {p.name for p in (POLICY_ROOT / "defaults").glob("*.json")}
    assert seen_defaults == {
        "clinical.json",
        "licenses.json",
        "network_links.json",
        "protection.json",
        "privacy_redaction.json",
        "limits.json",
    }
    assert {p.stem for p in (POLICY_ROOT / "regions").glob("*.json")} == set(
        SUPPORTED_REGIONS
    )
    assert {p.stem for p in (POLICY_ROOT / "locales").glob("*.json")} == set(
        SUPPORTED_LOCALES
    )

    for path in _policy_json_files():
        document = json.loads(path.read_text(encoding="utf-8"))
        errors = sorted(validator.iter_errors(document), key=lambda err: list(err.path))
        assert not errors, f"{path} failed schema validation: {errors[0].message}"


def test_owner_approved_canonical_defaults_and_cascade() -> None:
    assert default_policy_root() == POLICY_ROOT
    resolved = load_policy(region="default", locale="en")
    assert len(resolved.digest) == 64

    # Call 1: Problem-report strict GitHub URL + redaction + external network gate.
    pr = resolved.privacy_redaction.problem_report
    assert pr.allowed_url_scheme == "https"
    assert pr.allowed_url_host == "github.com"
    assert pr.max_title_length == 200
    assert pr.max_url_length == 8000
    assert pr.redact_home_dir is True
    assert pr.redact_username is True
    assert pr.require_network_activity == "external"

    # Call 2: HealthGate consent_version + #2652 narrow scope (panel-audit/roh ungated).
    hg = resolved.clinical.health_gate
    assert hg.consent_version >= 1
    assert resolved.clinical.consent_versions.health_gate == hg.consent_version
    assert resolved.clinical.consent_versions.gene_iobio == 2
    assert "panel-audit" not in hg.gated_tasks
    assert "roh" not in hg.gated_tasks
    assert set(hg.ungated_advanced_tasks) == {"panel-audit", "roh"}

    # Call 3: Region-neutral default wording; regional overlays supply accreditation examples.
    assert (
        resolved.region.clinical_lab_accreditation == "accredited clinical laboratory"
    )
    assert "CLIA/CAP" not in resolved.resolved_disclaimers["confidence"]
    assert (
        "accredited clinical laboratory" in resolved.resolved_disclaimers["confidence"]
    )

    us = load_policy(region="US", locale="en")
    eu_de = load_policy(region="EU", locale="de")
    gb = load_policy(region="GB", locale="en")
    assert "CLIA/CAP-certified" in us.resolved_disclaimers["confidence"]
    assert "ISO 15189-accredited" in eu_de.resolved_disclaimers["confidence"]
    assert "akkreditierten klinischen Labor" in eu_de.resolved_disclaimers["confidence"]
    assert "UKAS / ISO 15189-accredited" in gb.resolved_disclaimers["confidence"]

    # Call 4: YFull + HRAS + FTDNA lineage templates.
    assert [t.id for t in resolved.network_links.lineage_links.y_templates] == [
        "yfull",
        "hras",
        "ftdna",
    ]
    assert [t.id for t in resolved.network_links.lineage_links.mt_templates] == [
        "yfull",
        "hras",
        "ftdna",
    ]

    # Call 5: rights.json-aligned ancestry licence summary (no CC0-free-for-any-use drift).
    ancestry_lic = resolved.licenses.resource_licenses["ancestry"]
    assert "derived components unspecified" in ancestry_lic.license
    assert "free for any use" not in ancestry_lic.summary.lower()

    # Call 6: wgse.bio canonical host, zero stale wgsextract.github.io anywhere in policy/.
    assert (
        resolved.network_links.docs.site_base_url == "https://wgse.bio/wgsextract-cli"
    )
    for path in _policy_json_files():
        assert "wgsextract.github.io" not in path.read_text(encoding="utf-8")

    # Call 7: Y-DNA sex-gate asymmetry preserved (block_unless_forced vs warn_only).
    sex_gate = resolved.protection.y_dna_sex_gate
    assert set(sex_gate.block_unless_forced_commands) == {
        "lineage y",
        "lineage y-str",
        "lineage y-private",
    }
    assert set(sex_gate.warn_only_commands) == {"extract"}
    assert set(sex_gate.warn_only_targets) == {"y", "ymt"}

    # Call 8: Cohort disclosure minimums 21 / 10 / 10 / 0.09.
    cd = resolved.protection.cohort_disclosure
    assert (
        cd.min_samples,
        cd.min_allele_count,
        cd.min_carriers,
        cd.min_relatedness,
    ) == (
        21,
        10,
        10,
        0.09,
    )

    # Call 9: Remote-access auth/session defaults 8 / 5 per 15m / 30d / 64.
    auth = resolved.limits.auth
    assert auth.min_remote_password_length == 8
    assert auth.max_attempts_per_ip == 5
    assert auth.rate_limit_window_seconds == 900
    assert auth.session_lifetime_seconds == 2_592_000
    assert auth.max_active_sessions == 64


@pytest.mark.parametrize(
    ("os_locale", "override", "expected_region"),
    [
        ("en_US.UTF-8", None, "US"),
        ("en-GB", None, "GB"),
        ("de_DE.UTF-8", None, "EU"),
        ("fr-FR", None, "EU"),
        ("pt_BR.UTF-8", None, "default"),
        ("zh-Hans-CN", None, "default"),
        ("C", None, "default"),
        ("en_US.UTF-8", "GB", "GB"),
        ("en_US.UTF-8", "DE", "EU"),
        ("en_US.UTF-8", "default", "default"),
    ],
)
def test_offline_region_detection_and_locale_normalization(
    os_locale: str, override: str | None, expected_region: str
) -> None:
    assert detect_policy_region(os_locale, policy_region=override) == expected_region


def test_invalid_policy_region_override_rejected() -> None:
    with pytest.raises(ValueError, match="Unsupported policy_region"):
        detect_policy_region("en_US.UTF-8", policy_region="MARS")


@pytest.mark.parametrize(
    ("raw_locale", "expected"),
    [
        ("en_US.UTF-8", "en"),
        ("de_AT.UTF-8", "de"),
        ("fr-CA", "fr"),
        ("pt_BR.UTF-8", "pt-BR"),
        ("pt-PT", "pt-BR"),
        ("ja_JP.UTF-8", "en"),
        ("POSIX", "en"),
    ],
)
def test_locale_normalization(raw_locale: str, expected: str) -> None:
    assert normalize_policy_locale(raw_locale) == expected


def test_regional_cohort_floor_raises_defaults(tmp_path: Path) -> None:
    policy_copy = tmp_path / "policy"
    shutil.copytree(POLICY_ROOT, policy_copy)
    eu_path = policy_copy / "regions" / "EU.json"
    eu_doc = json.loads(eu_path.read_text(encoding="utf-8"))
    eu_doc["cohort_disclosure_floor"] = {
        "min_samples": 30,
        "min_allele_count": 15,
        "min_carriers": None,
        "min_relatedness": 0.12,
    }
    eu_path.write_text(json.dumps(eu_doc), encoding="utf-8")

    resolved = load_policy(region="EU", locale="de", policy_root=policy_copy)
    cd = resolved.protection.cohort_disclosure
    assert (
        cd.min_samples,
        cd.min_allele_count,
        cd.min_carriers,
        cd.min_relatedness,
    ) == (
        30,
        15,
        10,
        0.12,
    )


def test_python_and_go_policy_parity() -> None:
    if shutil.which("go") is None:
        pytest.skip("go toolchain not installed on PATH")

    env = {**os.environ, "CGO_ENABLED": "0", "WGSE_POLICY_PARITY_DUMP": "1"}
    proc = subprocess.run(
        [
            "go",
            "test",
            "-v",
            "-count=1",
            "-run",
            "^TestCrossLayerParityDump$",
            "./internal/policy",
        ],
        cwd=REPO_ROOT / "daemon",
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    marker = "POLICY_PARITY_JSON="
    json_lines = [
        line.split(marker, 1)[1] for line in proc.stdout.splitlines() if marker in line
    ]
    assert len(json_lines) == 1, f"Expected parity output from Go test:\n{proc.stdout}"
    go_snapshots = json.loads(json_lines[0])
    assert len(go_snapshots) == len(PARITY_PAIRS)

    for (region, locale), go_snap in zip(PARITY_PAIRS, go_snapshots, strict=True):
        py_policy = load_policy(region=region, locale=locale)
        py_canonical = canonical_policy_json(py_policy)

        assert go_snap["region"] == py_policy.region.region_code
        assert go_snap["locale"] == py_policy.locale
        assert go_snap["canonical_json"] == py_canonical, (
            f"Canonical JSON mismatch for ({region}, {locale})"
        )
        assert go_snap["digest"] == py_policy.digest, (
            f"Digest mismatch for ({region}, {locale}): "
            f"go={go_snap['digest']} py={py_policy.digest}"
        )
        assert (
            go_snap["confidence_disclaimer"]
            == py_policy.resolved_disclaimers["confidence"]
        )
        assert (
            go_snap["health_gate_title"]
            == py_policy.resolved_texts[py_policy.clinical.health_gate.title_text_key]
        )
        assert (
            go_snap["health_gate_version"]
            == py_policy.clinical.health_gate.consent_version
        )
        assert (
            go_snap["ancestry_license"]
            == py_policy.licenses.resource_licenses["ancestry"].license
        )
        assert (
            go_snap["min_samples"] == py_policy.protection.cohort_disclosure.min_samples
        )
        assert (
            go_snap["min_password_length"]
            == py_policy.limits.auth.min_remote_password_length
        )


def test_python_and_typescript_policy_parity() -> None:
    if shutil.which("node") is None:
        pytest.skip("node runtime not installed on PATH")
    dist_module = REPO_ROOT / "gui" / "app" / "dist" / "shared" / "policy.js"
    ts_module = (
        dist_module
        if dist_module.is_file()
        else REPO_ROOT / "gui" / "app" / "shared" / "policy.ts"
    )

    script = r"""
import { readFileSync } from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const [policyRoot, modulePath] = process.argv.slice(1);
const mod = await import(pathToFileURL(modulePath).href);
const readJson = (rel) => JSON.parse(readFileSync(path.join(policyRoot, rel), "utf8"));

const sources = {
    defaults: {
        clinical: readJson("defaults/clinical.json"),
        licenses: readJson("defaults/licenses.json"),
        network_links: readJson("defaults/network_links.json"),
        protection: readJson("defaults/protection.json"),
        privacy_redaction: readJson("defaults/privacy_redaction.json"),
        limits: readJson("defaults/limits.json"),
    },
    regions: {
        default: readJson("regions/default.json"),
        US: readJson("regions/US.json"),
        EU: readJson("regions/EU.json"),
        GB: readJson("regions/GB.json"),
    },
    locales: {
        en: readJson("locales/en.json"),
        de: readJson("locales/de.json"),
        fr: readJson("locales/fr.json"),
        "pt-BR": readJson("locales/pt-BR.json"),
    },
};

const pairs = [["default", "en"], ["US", "en"], ["EU", "de"], ["GB", "en"]];
const out = [];
for (const [policyRegion, locale] of pairs) {
    const resolved = await mod.resolvePolicyWithDigest(sources, { policyRegion, locale });
    out.push({
        region: resolved.region.region_code,
        locale: resolved.locale,
        digest: resolved.digest,
        canonical_json: mod.canonicalPolicyJson(resolved),
        confidence_disclaimer: resolved.resolved_disclaimers.confidence,
    });
}
process.stdout.write(JSON.stringify(out));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script, str(POLICY_ROOT), str(ts_module)],
        capture_output=True,
        text=True,
        check=True,
    )
    ts_snapshots = json.loads(proc.stdout)
    assert len(ts_snapshots) == len(PARITY_PAIRS)

    for (region, locale), ts_snap in zip(PARITY_PAIRS, ts_snapshots, strict=True):
        py_policy = load_policy(region=region, locale=locale)
        assert ts_snap["region"] == py_policy.region.region_code
        assert ts_snap["locale"] == py_policy.locale
        assert ts_snap["canonical_json"] == canonical_policy_json(py_policy)
        assert ts_snap["digest"] == py_policy.digest
        assert (
            ts_snap["confidence_disclaimer"]
            == py_policy.resolved_disclaimers["confidence"]
        )
