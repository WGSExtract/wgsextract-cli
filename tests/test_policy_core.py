"""Schema validation and cross-layer (Python / Go / TS) parity tests for policy/."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import jsonschema
import pytest

from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.core.file_lock import build_lock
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
GO_EMBEDDED_POLICY_ROOT = REPO_ROOT / "daemon" / "internal" / "policy" / "embedded"
TS_POLICY_SOURCE = REPO_ROOT / "gui" / "app" / "shared" / "policy.ts"
TS_POLICY_BUNDLE = (
    REPO_ROOT / "gui" / "app" / "shared" / "generated" / "policy-bundle.ts"
)
TS_POLICY_BUILD_SCRIPT = (
    REPO_ROOT / "gui" / "app" / "scripts" / "build-policy-bundle.mjs"
)
TS_APP_CONFIG = REPO_ROOT / "gui" / "app" / "tsconfig.json"
TAURI_CONFIG_PATH = (
    REPO_ROOT / "gui" / "app" / "web" / "packagers" / "tauri" / "tauri.conf.json"
)
PARITY_PAIRS = (
    ("default", "en"),
    ("US", "en"),
    ("EU", "de"),
    ("GB", "en"),
)
_GO_CACHE_ENV = {
    key: os.environ.get(key)
    for key in ("GOCACHE", "HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_CACHE_HOME")
}


def _policy_json_files(
    root: Path = POLICY_ROOT, *, include_schemas: bool = False
) -> list[Path]:
    folders = (
        ("defaults", "regions", "locales", "schemas")
        if include_schemas
        else ("defaults", "regions", "locales")
    )
    files = sorted(
        path for folder in folders for path in (root / folder).glob("*.json")
    )
    assert files, f"No policy JSON files found under {root}"
    return files


@pytest.fixture(scope="module")
def fresh_ts_policy_module(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Compile gui/app/shared/policy.ts fresh once per test run (never uses stale dist/)."""
    if shutil.which("node") is None:
        pytest.skip("node runtime not installed on PATH")
    app_root = TS_POLICY_SOURCE.parents[1]
    tsc_bin = (
        app_root
        / "node_modules"
        / ".bin"
        / ("tsc.cmd" if sys.platform.startswith("win") else "tsc")
    )
    if not tsc_bin.is_file():
        pytest.skip("TypeScript compiler not installed")

    cache_dir = shared_basetemp_cache(tmp_path_factory, "policy-ts-fresh")
    out_dir = cache_dir / "bundle"
    compiled = out_dir / "dist" / "shared" / "policy.js"
    marker = out_dir / "complete"
    if marker.is_file() and compiled.is_file():
        return compiled

    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(cache_dir / "build.lock")):
        if marker.is_file() and compiled.is_file():
            return compiled
        staging = cache_dir / f"staging.{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        try:
            tsconfig_path = staging / "tsconfig.json"
            tsconfig_path.write_text(
                json.dumps(
                    {
                        "extends": str(TS_APP_CONFIG),
                        "compilerOptions": {
                            "rootDir": str(app_root),
                            "outDir": str(staging / "dist"),
                            "typeRoots": [str(app_root / "node_modules" / "@types")],
                            "noEmit": False,
                        },
                        "include": [
                            str(TS_POLICY_SOURCE),
                            str(TS_POLICY_BUNDLE),
                        ],
                    }
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [str(tsc_bin), "-p", str(tsconfig_path)],
                cwd=app_root,
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, f"tsc failed:\n{proc.stdout}\n{proc.stderr}"
            staged_compiled = staging / "dist" / "shared" / "policy.js"
            assert staged_compiled.is_file(), (
                f"Expected freshly compiled TS module at {staged_compiled}"
            )
            (staging / "complete").touch()
            if out_dir.exists():
                shutil.rmtree(out_dir)
            staging.rename(out_dir)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
    assert compiled.is_file(), f"Expected freshly compiled TS module at {compiled}"
    return compiled


@pytest.fixture(scope="module")
def go_policy_test_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Compile the Go policy test binary once per test run with CGO_ENABLED=0."""
    go = shutil.which("go")
    if go is None:
        pytest.skip("go toolchain not installed on PATH")
    cache_dir = shared_basetemp_cache(tmp_path_factory, "policy-go-test-bin")
    bin_name = "policy_test.exe" if sys.platform.startswith("win") else "policy_test"
    bin_path = cache_dir / bin_name
    if bin_path.is_file():
        return bin_path

    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(cache_dir / "build.lock")):
        if bin_path.is_file():
            return bin_path
        # Reuse compiled packages from daemon setup without passing developer
        # settings to the parity binary or retaining a stale test executable.
        cache_env = {k: v for k, v in os.environ.items() if k not in _GO_CACHE_ENV}
        cache_env.update({k: v for k, v in _GO_CACHE_ENV.items() if v is not None})
        cache_env["GOPROXY"] = "off"
        cache = subprocess.run(
            [go, "env", "GOCACHE"],
            cwd=REPO_ROOT / "daemon",
            env=cache_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        cache_path = cache.stdout.strip()
        if cache.returncode != 0 or not Path(cache_path).is_absolute():
            cache_path = str(cache_dir / "gocache")
        tmp_bin = cache_dir / f"{bin_name}.{os.getpid()}.tmp"
        try:
            subprocess.run(
                [
                    go,
                    "test",
                    "-trimpath",
                    "-c",
                    "-o",
                    str(tmp_bin),
                    "./internal/policy",
                ],
                cwd=REPO_ROOT / "daemon",
                env={
                    **os.environ,
                    "CGO_ENABLED": "0",
                    "GOPROXY": "off",
                    "GOCACHE": cache_path,
                },
                capture_output=True,
                text=True,
                check=True,
            )
            os.replace(tmp_bin, bin_path)
        finally:
            tmp_bin.unlink(missing_ok=True)
    return bin_path


def _run_go_parity_dump(
    go_binary: Path,
    *,
    policy_dir: Path | None = None,
    pairs: tuple[tuple[str, str], ...] = PARITY_PAIRS,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "WGSE_POLICY_PARITY_DUMP": "1",
        "WGSE_POLICY_PAIRS": ",".join(
            f"{region_code}:{locale_code}" for region_code, locale_code in pairs
        ),
    }
    if policy_dir is not None:
        env["WGSE_POLICY_DIR"] = str(policy_dir)
    else:
        env.pop("WGSE_POLICY_DIR", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [str(go_binary), "-test.v", "-test.run=^TestCrossLayerParityDump$"],
        cwd=cwd or (REPO_ROOT / "daemon"),
        env=env,
        capture_output=True,
        text=True,
        check=check,
    )


def _extract_go_snapshots(
    proc: subprocess.CompletedProcess[str],
) -> list[dict[str, object]]:
    marker = "POLICY_PARITY_JSON="
    json_lines = [
        line.split(marker, 1)[1] for line in proc.stdout.splitlines() if marker in line
    ]
    assert len(json_lines) == 1, (
        f"Expected parity output from Go test:\n{proc.stdout}\n{proc.stderr}"
    )
    return json.loads(json_lines[0])


def _run_ts_policy_script(
    ts_module: Path,
    *,
    policy_dir: Path | None = None,
    pairs: tuple[tuple[str, str], ...] = PARITY_PAIRS,
    use_bundled_default: bool = False,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    script = r"""
import { readFileSync } from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const [modulePath, mode, policyRoot, pairsJson] = process.argv.slice(1);
const mod = await import(pathToFileURL(modulePath).href);
const pairs = JSON.parse(pairsJson);

let sources = null;
if (mode === "dir") {
    const readJson = (rel) => JSON.parse(readFileSync(path.join(policyRoot, rel), "utf8"));
    sources = {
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
}

const out = [];
for (const [policyRegion, locale] of pairs) {
    const opts = {};
    if (policyRegion !== "") opts.policyRegion = policyRegion;
    if (locale !== "") opts.locale = locale;
    let resolved;
    try {
        resolved = mode === "default"
            ? await mod.resolveDefaultPolicyWithDigest(opts)
            : await mod.resolvePolicyWithDigest(sources, opts);
    } catch (error) {
        process.stdout.write("POLICY_VALIDATION_REJECTED\n");
        process.stderr.write(String(error));
        process.exit(42);
    }
    out.push({
        region: resolved.region.region_code,
        locale: resolved.locale,
        digest: resolved.digest,
        canonical_json: mod.canonicalPolicyJson(resolved),
        confidence_disclaimer: resolved.resolved_disclaimers.confidence,
        redact_username: resolved.privacy_redaction.problem_report.redact_username,
        min_samples: resolved.protection.cohort_disclosure.min_samples,
    });
}
process.stdout.write(JSON.stringify(out));
"""
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    mode = "default" if use_bundled_default else "dir"
    return subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            script,
            str(ts_module),
            mode,
            str(policy_dir or POLICY_ROOT),
            json.dumps([list(pair) for pair in pairs]),
        ],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=check,
    )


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


def test_embedded_go_and_generated_ts_bundles_match_canonical_policy() -> None:
    # Go embedded bundle must be byte-for-byte identical to policy/.
    canonical_rel = {
        p.relative_to(POLICY_ROOT).as_posix()
        for p in _policy_json_files(POLICY_ROOT, include_schemas=True)
    }
    embedded_rel = {
        p.relative_to(GO_EMBEDDED_POLICY_ROOT).as_posix()
        for p in _policy_json_files(GO_EMBEDDED_POLICY_ROOT, include_schemas=True)
    }
    assert embedded_rel == canonical_rel, (
        f"Go embedded policy files drifted from policy/: "
        f"extra={embedded_rel - canonical_rel}, missing={canonical_rel - embedded_rel}"
    )
    for rel in sorted(canonical_rel):
        assert (GO_EMBEDDED_POLICY_ROOT / rel).read_bytes() == (
            POLICY_ROOT / rel
        ).read_bytes(), f"Go embedded file {rel} drifted from policy/{rel}"

    # Tauri desktop packaging must include both compiled app/dist and canonical policy/.
    tauri_config = json.loads(TAURI_CONFIG_PATH.read_text(encoding="utf-8"))
    resources = tauri_config["bundle"]["resources"]
    assert resources.get("../../../dist") == "app/dist"
    assert resources.get("../../../../../policy") == "policy"

    # TS generated offline bundle must match fresh generation from policy/ byte-for-byte.
    if shutil.which("node") is not None:
        proc = subprocess.run(
            [
                "node",
                str(TS_POLICY_BUILD_SCRIPT),
                "--check",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout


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

    # Call 4: YFull + HRAS + FTDNA + TheYtree + ISOGG lineage templates.
    assert [t.id for t in resolved.network_links.lineage_links.y_templates] == [
        "yfull",
        "hras",
        "ftdna",
        "theytree",
        "isogg",
    ]
    assert [t.id for t in resolved.network_links.lineage_links.mt_templates] == [
        "yfull",
        "hras",
        "ftdna",
        "phylotree",
        "mitoleaf",
        "theytree",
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


def test_invalid_policy_region_override_and_malformed_locale_rejected(
    fresh_ts_policy_module: Path,
) -> None:
    with pytest.raises(ValueError, match="Unsupported policy_region"):
        detect_policy_region("en_US.UTF-8", policy_region="MARS")

    malformed_tags = (
        "../../etc/passwd",
        r"..\..\windows\system32",
        "en/US",
        "en.",
        ".en",
        "en..UTF-8",
        "constructor",
    )
    for bad in malformed_tags:
        with pytest.raises(ValueError, match="Malformed locale tag"):
            normalize_policy_locale(bad)
        with pytest.raises(ValueError, match="Malformed locale tag"):
            detect_policy_region(bad)
        with pytest.raises(ValueError, match="Malformed locale tag"):
            load_policy(locale=bad)

    # Verify TS also rejects every malformed tag and accepts well-formed unsupported tags safely.
    ts_check = r"""
import { pathToFileURL } from "node:url";
const [modPath, badJson] = process.argv.slice(1);
const mod = await import(pathToFileURL(modPath).href);
for (const bad of JSON.parse(badJson)) {
    let threw = false;
    try { mod.normalizePolicyLocale(bad); } catch { threw = true; }
    if (!threw) throw new Error(`TS normalizePolicyLocale accepted ${bad}`);
    threw = false;
    try { mod.detectPolicyRegion(bad); } catch { threw = true; }
    if (!threw) throw new Error(`TS detectPolicyRegion accepted ${bad}`);
}
if (mod.normalizePolicyLocale("ja_JP.UTF-8") !== "en") throw new Error("ja_JP fallback failed");
if (mod.normalizePolicyLocale("toString") !== "en") throw new Error("toString prototype lookup leaked");
"""
    proc = subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            ts_check,
            str(fresh_ts_policy_module),
            json.dumps(list(malformed_tags)),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


@pytest.mark.parametrize(
    ("raw_locale", "expected"),
    [
        ("en_US.UTF-8", "en"),
        ("de_AT.UTF-8", "de"),
        ("de_DE@euro", "de"),
        ("fr-CA", "fr"),
        ("pt_BR.UTF-8", "pt-BR"),
        ("pt-PT", "pt-BR"),
        ("ja_JP.UTF-8", "en"),
        ("zh-Hans-CN", "en"),
        ("es-419", "en"),
        ("POSIX", "en"),
    ],
)
def test_locale_normalization(raw_locale: str, expected: str) -> None:
    assert normalize_policy_locale(raw_locale) == expected


def test_python_and_go_policy_parity(go_policy_test_binary: Path) -> None:
    proc = _run_go_parity_dump(go_policy_test_binary)
    go_snapshots = _extract_go_snapshots(proc)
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


def test_python_and_typescript_policy_parity(fresh_ts_policy_module: Path) -> None:
    # Verify BOTH bundled offline default resolution and explicit source resolution
    # using the freshly compiled TS source (never a stale dist/ artifact).
    for use_bundled in (True, False):
        proc = _run_ts_policy_script(
            fresh_ts_policy_module,
            use_bundled_default=use_bundled,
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


def test_consistent_implicit_os_locale_across_python_go_and_ts(
    go_policy_test_binary: Path,
    fresh_ts_policy_module: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    monkeypatch.setenv("LC_MESSAGES", "fr_FR.UTF-8")
    monkeypatch.setenv("LANG", "en_US.UTF-8")

    py_policy = load_policy()
    assert (py_policy.region.region_code, py_policy.locale) == ("EU", "de")

    go_proc = _run_go_parity_dump(
        go_policy_test_binary,
        pairs=(("", ""),),
        extra_env={
            "LC_ALL": "de_DE.UTF-8",
            "LC_MESSAGES": "fr_FR.UTF-8",
            "LANG": "en_US.UTF-8",
        },
    )
    go_snap = _extract_go_snapshots(go_proc)[0]
    assert (go_snap["region"], go_snap["locale"]) == ("EU", "de")
    assert go_snap["digest"] == py_policy.digest

    ts_proc = _run_ts_policy_script(
        fresh_ts_policy_module,
        pairs=(("", ""),),
        use_bundled_default=True,
        extra_env={
            "LC_ALL": "de_DE.UTF-8",
            "LC_MESSAGES": "fr_FR.UTF-8",
            "LANG": "en_US.UTF-8",
        },
    )
    ts_snap = json.loads(ts_proc.stdout)[0]
    assert (ts_snap["region"], ts_snap["locale"]) == ("EU", "de")
    assert ts_snap["digest"] == py_policy.digest


def test_canonical_digest_vectors_sparse_floor_small_numbers_and_unicode(
    tmp_path: Path,
    go_policy_test_binary: Path,
    fresh_ts_policy_module: Path,
) -> None:
    """Shared byte-level canonicalization vectors across Python, Go, and TS."""
    policy_copy = tmp_path / "policy"
    shutil.copytree(POLICY_ROOT, policy_copy)

    # 1. Sparse floor containing ONLY min_samples (other 3 optional fields omitted).
    eu_path = policy_copy / "regions" / "EU.json"
    eu_doc = json.loads(eu_path.read_text(encoding="utf-8"))
    eu_doc["cohort_disclosure_floor"] = {"min_samples": 30}
    eu_path.write_text(json.dumps(eu_doc), encoding="utf-8")

    # 2. Small numbers (0.00001, 0.000001, 1e-7) + zero/one edge fractions.
    limits_path = policy_copy / "defaults" / "limits.json"
    limits_doc = json.loads(limits_path.read_text(encoding="utf-8"))
    limits_doc["quality_thresholds"]["ancestry_min_shown_fraction"] = 0.00001
    limits_doc["quality_thresholds"]["qc_max_contamination"] = 1e-7
    limits_doc["quality_thresholds"]["pgs_min_match"] = 0.000001
    limits_path.write_text(json.dumps(limits_doc), encoding="utf-8")

    # 3. Rich Unicode text + HTML-sensitive chars (<, >, &) in locale string.
    de_path = policy_copy / "locales" / "de.json"
    de_doc = json.loads(de_path.read_text(encoding="utf-8"))
    de_doc["strings"]["clinical.report_research_only"] = (
        "Nur für Forschung — äöüß éèêçœ ãõç “Quotation” <0.00001 & >0 🧬"
    )
    de_path.write_text(json.dumps(de_doc, ensure_ascii=False), encoding="utf-8")

    py_policy = load_policy(region="EU", locale="de", policy_root=policy_copy)
    py_canonical = canonical_policy_json(py_policy)

    assert (
        '"cohort_disclosure_floor":{"min_allele_count":null,"min_carriers":null,"min_relatedness":null,"min_samples":30}'
        in py_canonical
    )
    assert '"ancestry_min_shown_fraction":0.00001' in py_canonical
    assert '"pgs_min_match":0.000001' in py_canonical
    assert '"qc_max_contamination":1e-7' in py_canonical
    assert (
        "Nur für Forschung — äöüß éèêçœ ãõç “Quotation” <0.00001 & >0 🧬"
        in py_canonical
    )

    go_proc = _run_go_parity_dump(
        go_policy_test_binary, policy_dir=policy_copy, pairs=(("EU", "de"),)
    )
    go_snap = _extract_go_snapshots(go_proc)[0]
    assert go_snap["canonical_json"] == py_canonical
    assert go_snap["digest"] == py_policy.digest

    ts_proc = _run_ts_policy_script(
        fresh_ts_policy_module,
        policy_dir=policy_copy,
        pairs=(("EU", "de"),),
        use_bundled_default=False,
    )
    ts_snap = json.loads(ts_proc.stdout)[0]
    assert ts_snap["canonical_json"] == py_canonical
    assert ts_snap["digest"] == py_policy.digest


def _mutate_omitted_redact_username(root: Path) -> tuple[str, str]:
    path = root / "defaults" / "privacy_redaction.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    del doc["problem_report"]["redact_username"]
    path.write_text(json.dumps(doc), encoding="utf-8")
    return ("default", "en")


def _mutate_unknown_nested_field(root: Path) -> tuple[str, str]:
    path = root / "defaults" / "privacy_redaction.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["problem_report"]["unexpected_nested_flag"] = True
    path.write_text(json.dumps(doc), encoding="utf-8")
    return ("default", "en")


def _mutate_wrong_schema_version(root: Path) -> tuple[str, str]:
    path = root / "defaults" / "clinical.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["schema_version"] = 2
    path.write_text(json.dumps(doc), encoding="utf-8")
    return ("default", "en")


def _mutate_out_of_range_floor_min_samples(root: Path) -> tuple[str, str]:
    path = root / "regions" / "EU.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["cohort_disclosure_floor"] = {"min_samples": 0}
    path.write_text(json.dumps(doc), encoding="utf-8")
    return ("EU", "de")


def _mutate_out_of_range_floor_min_relatedness(root: Path) -> tuple[str, str]:
    path = root / "regions" / "EU.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["cohort_disclosure_floor"] = {"min_relatedness": 1.5}
    path.write_text(json.dumps(doc), encoding="utf-8")
    return ("EU", "de")


def _mutate_omitted_required_floor_key(root: Path) -> tuple[str, str]:
    path = root / "regions" / "EU.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    del doc["cohort_disclosure_floor"]
    path.write_text(json.dumps(doc), encoding="utf-8")
    return ("EU", "de")


def _mutate_wrong_region_identity(root: Path) -> tuple[str, str]:
    shutil.copyfile(root / "regions" / "US.json", root / "regions" / "EU.json")
    return ("EU", "en")


def _mutate_wrong_base_locale_identity(root: Path) -> tuple[str, str]:
    shutil.copyfile(root / "locales" / "de.json", root / "locales" / "en.json")
    return ("default", "en")


def _mutate_wrong_target_locale_identity(root: Path) -> tuple[str, str]:
    shutil.copyfile(root / "locales" / "fr.json", root / "locales" / "de.json")
    return ("EU", "de")


def _mutate_missing_health_gate_body_key(root: Path) -> tuple[str, str]:
    path = root / "locales" / "en.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    del doc["strings"]["clinical.health_gate_body"]
    path.write_text(json.dumps(doc), encoding="utf-8")
    return ("default", "en")


def _mutate_missing_lab_protected_key(root: Path) -> tuple[str, str]:
    path = root / "locales" / "en.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    del doc["strings"]["protection.lab_file_protected"]
    path.write_text(json.dumps(doc), encoding="utf-8")
    return ("default", "en")


NEGATIVE_FIXTURES: list[tuple[str, Callable[[Path], tuple[str, str]]]] = [
    ("omitted_redact_username", _mutate_omitted_redact_username),
    ("unknown_nested_field", _mutate_unknown_nested_field),
    ("wrong_schema_version", _mutate_wrong_schema_version),
    ("out_of_range_floor_min_samples", _mutate_out_of_range_floor_min_samples),
    ("out_of_range_floor_min_relatedness", _mutate_out_of_range_floor_min_relatedness),
    ("omitted_required_floor_key", _mutate_omitted_required_floor_key),
    ("wrong_region_identity", _mutate_wrong_region_identity),
    ("wrong_base_locale_identity", _mutate_wrong_base_locale_identity),
    ("wrong_target_locale_identity", _mutate_wrong_target_locale_identity),
    ("missing_health_gate_body_key", _mutate_missing_health_gate_body_key),
    ("missing_lab_protected_key", _mutate_missing_lab_protected_key),
]


@pytest.mark.parametrize(
    ("fixture_name", "mutator"),
    NEGATIVE_FIXTURES,
    ids=[name for name, _ in NEGATIVE_FIXTURES],
)
def test_negative_fixtures_rejected_across_python_go_and_ts(
    fixture_name: str,
    mutator: Callable[[Path], tuple[str, str]],
    tmp_path: Path,
    go_policy_test_binary: Path,
    fresh_ts_policy_module: Path,
) -> None:
    policy_copy = tmp_path / fixture_name
    shutil.copytree(POLICY_ROOT, policy_copy)
    region, locale = mutator(policy_copy)

    # 1. Python must fail closed.
    with pytest.raises(ValueError):
        load_policy(region=region, locale=locale, policy_root=policy_copy)

    # 2. Go must fail closed.
    go_proc = _run_go_parity_dump(
        go_policy_test_binary,
        policy_dir=policy_copy,
        pairs=((region, locale),),
        check=False,
    )
    assert go_proc.returncode == 1 and f"Load({region}, {locale}):" in go_proc.stdout, (
        f"Go loader unexpectedly accepted negative fixture {fixture_name}:\n{go_proc.stdout}"
    )

    # 3. TypeScript must fail closed.
    ts_proc = _run_ts_policy_script(
        fresh_ts_policy_module,
        policy_dir=policy_copy,
        pairs=((region, locale),),
        use_bundled_default=False,
        check=False,
    )
    assert (
        ts_proc.returncode == 42 and ts_proc.stdout == "POLICY_VALIDATION_REJECTED\n"
    ), (
        f"TS loader unexpectedly accepted negative fixture {fixture_name}:\n{ts_proc.stdout}"
    )


def test_installed_go_binary_and_desktop_artifact_ignore_conflicting_cwd_policy(
    tmp_path: Path,
    go_policy_test_binary: Path,
    fresh_ts_policy_module: Path,
) -> None:
    """Verify both built Go binary and staged desktop TS artifact outside the checkout."""
    expected = load_policy(region="default", locale="en")

    # Prepare an outside-checkout working directory containing a valid conflicting ./policy.
    outside_cwd = tmp_path / "outside_launch"
    conflicting = outside_cwd / "policy"
    shutil.copytree(POLICY_ROOT, conflicting)
    priv_path = conflicting / "defaults" / "privacy_redaction.json"
    priv_doc = json.loads(priv_path.read_text(encoding="utf-8"))
    priv_doc["problem_report"]["redact_username"] = False
    priv_path.write_text(json.dumps(priv_doc), encoding="utf-8")

    # Confirm explicit load sees the conflicting file, so the test proves isolation.
    explicit_conflict = load_policy(
        region="default", locale="en", policy_root=conflicting
    )
    assert explicit_conflict.privacy_redaction.problem_report.redact_username is False
    assert explicit_conflict.digest != expected.digest

    # 1. Staged desktop TS artifact copied to an installed-style app/dist layout outside repo.
    staged_desktop = tmp_path / "installed_desktop"
    shutil.copytree(fresh_ts_policy_module.parents[1], staged_desktop / "app" / "dist")
    shutil.copytree(POLICY_ROOT, staged_desktop / "policy")
    staged_ts_module = staged_desktop / "app" / "dist" / "shared" / "policy.js"
    ts_proc = _run_ts_policy_script(
        staged_ts_module,
        pairs=(("default", "en"),),
        use_bundled_default=True,
        cwd=outside_cwd,
    )
    ts_snap = json.loads(ts_proc.stdout)[0]
    assert ts_snap["digest"] == expected.digest
    assert ts_snap["redact_username"] is True

    # 2. Compiled Go binary executed from outside_cwd with conflicting ./policy.
    run_proc = _run_go_parity_dump(
        go_policy_test_binary,
        pairs=(("default", "en"),),
        cwd=outside_cwd,
    )
    go_snap = _extract_go_snapshots(run_proc)[0]
    assert go_snap["digest"] == expected.digest
    assert go_snap["canonical_json"] == canonical_policy_json(expected)


def test_schema_integer_bounds_preserve_large_integers():
    from wgsextract_cli.policy.schema import _validate_node

    node = {"type": "integer", "minimum": 1}
    _validate_node(node, node, 10**400, "value")
