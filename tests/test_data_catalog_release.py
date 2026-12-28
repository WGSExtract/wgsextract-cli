"""Release catalogs must cover the releasing app, not only the content."""

import copy
import json

import pytest

from scripts import data_catalog as builder
from tests.test_data_catalog import _sample_catalog


@pytest.mark.parametrize("newer", [False, True])
def test_release_does_not_reuse_incompatible_entries(monkeypatch, newer):
    current = _sample_catalog()
    existing = copy.deepcopy(current)
    for entry in [*existing["data_packs"].values(), *existing["genomes"]]:
        entry["min_app_version"] = "0.19.0"
    if newer:
        existing["data_packs"]["bootstrap"]["version"] = "9.0.0"
        existing["genomes"][0]["revision"] = 2
    monkeypatch.setattr(builder, "build_catalog", lambda **kwargs: current)
    status, created, _ = builder.sync_release_catalog(
        tag="v0.18.1", existing_bytes=json.dumps(existing).encode()
    )
    assert status == "create"
    assert (
        created["data_packs"]["bootstrap"]["version"]
        == current["data_packs"]["bootstrap"]["version"]
    )
    assert created["genomes"][0].get("revision", 1) == 1
    assert all(
        builder.data_catalog.is_app_compatible(e, app_version="0.18.1")
        for e in [*created["data_packs"].values(), *created["genomes"]]
    )
    status, _, _ = builder.sync_release_catalog(
        tag="v0.19.1", existing_bytes=json.dumps(existing).encode()
    )
    assert status == "reuse"


@pytest.mark.parametrize("direction", ["newer", "older"])
@pytest.mark.parametrize("allow_removals", [False, True])
def test_sync_release_preserves_rolling_catalog_audience(
    tmp_path, monkeypatch, direction, allow_removals
):
    current = _sample_catalog()
    existing = copy.deepcopy(current)
    if direction == "newer":
        existing["data_packs"]["bootstrap"].update(
            version="9.0.0", min_app_version="0.19.0"
        )
        existing["genomes"][0].update(revision=2, min_app_version="0.19.0")
        tag = "v0.18.3"
    else:
        old_pack = existing["data_packs"].pop("dbsnp-hg38")
        old_pack["max_app_version"] = "0.18.9"
        existing["data_packs"]["dbsnp-hg38"] = old_pack
        del current["data_packs"]["dbsnp-hg38"]
        existing["genomes"][0]["max_app_version"] = "0.18.9"
        current["genomes"] = []
        current["data_packs"]["bootstrap"]["version"] = "1.0.100"
        tag = "v0.19.0"
    monkeypatch.setattr(builder, "build_catalog", lambda **kwargs: current)
    stored = tmp_path / "rolling.json"
    stored.write_text(json.dumps(existing))
    original = stored.read_bytes()
    release = tmp_path / "release-assets/data-catalog.json"
    output = tmp_path / "github-output"
    summary = tmp_path / "summary.md"
    reference = tmp_path / "release-assets/data-catalog-ref.json"
    arguments = [
        "sync-release",
        "--tag",
        tag,
        "--existing",
        str(stored),
        "--output",
        str(release),
        "--github-output",
        str(output),
        "--ref-output",
        str(reference),
        "--github-summary",
        str(summary),
    ]
    if allow_removals:
        arguments.append("--allow-rolling-removals")
    assert builder.main(arguments) == 0
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert outputs["action"] == "create"
    assert outputs["update_rolling"] == str(allow_removals).lower()
    assert stored.read_bytes() == original
    published = json.loads(release.read_text())
    assert all(
        builder.data_catalog.is_app_compatible(entry, app_version=tag)
        for entry in [*published["data_packs"].values(), *published["genomes"]]
    )
    assert json.loads(reference.read_text())["release_asset_url"].endswith(
        f"/{tag}/data-catalog.json"
    )
    warning = summary.read_text()
    assert "Warning" in warning
    assert ("bootstrap" if direction == "newer" else "dbsnp-hg38") in warning
    assert "T2TV99" in warning
    assert ("explicitly allowed" if allow_removals else "not updated") in warning


@pytest.mark.parametrize("bound", ["min_app_version", "max_app_version"])
def test_rolling_catalog_reports_narrowed_compatibility(bound):
    existing = _sample_catalog()
    created = copy.deepcopy(existing)
    created["data_packs"]["bootstrap"][bound] = "0.18.0"
    blockers = builder.rolling_update_blockers(existing, created)
    assert any("bootstrap" in reason and bound in reason for reason in blockers)


def test_rolling_catalog_allows_preserved_content():
    existing = _sample_catalog()
    assert builder.rolling_update_blockers(existing, copy.deepcopy(existing)) == []
    assert builder.rolling_update_blockers(None, existing) == []


def test_release_workflow_gates_only_rolling_upload():
    from pathlib import Path

    import yaml

    workflow = yaml.load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/release.yml"
        ).read_text(),
        Loader=yaml.BaseLoader,
    )
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert inputs["allow_rolling_catalog_removals"]["default"] == "false"
    steps = workflow["jobs"]["publish"]["steps"]
    resolve = next(step for step in steps if step.get("id") == "data_catalog")
    assert (
        resolve["env"]["ALLOW_ROLLING_REMOVALS"]
        == "${{ inputs.allow_rolling_catalog_removals }}"
    )
    assert 'if [ "$ALLOW_ROLLING_REMOVALS" = true ]; then' in resolve["run"]
    assert "--allow-rolling-removals" in resolve["run"]
    assert '--github-summary "$GITHUB_STEP_SUMMARY"' in resolve["run"]
    rolling = next(
        step for step in steps if step.get("name", "").startswith("Update rolling")
    )
    assert (
        rolling["if"]
        == "steps.data_catalog.outputs.action == 'create' && steps.data_catalog.outputs.update_rolling == 'true'"
    )
    assert "release-assets/data-catalog.json" in rolling["run"]
    draft = next(
        step
        for step in steps
        if step.get("name") == "Stage the validated draft and its app"
    )
    assert "if" not in draft
    assert 'gh release upload "$TAG" release-assets/*' in draft["run"]


@pytest.mark.parametrize("mode", ["initial", "upgrade", "reuse"])
def test_sync_release_rolling_output_for_preserved_entries(tmp_path, monkeypatch, mode):
    current = _sample_catalog()
    existing = copy.deepcopy(current)
    if mode == "upgrade":
        current["data_packs"]["bootstrap"]["version"] = "1.0.100"
    monkeypatch.setattr(builder, "build_catalog", lambda **kwargs: current)
    output = tmp_path / "github-output"
    args = [
        "sync-release",
        "--tag",
        "v0.18.3",
        "--output",
        str(tmp_path / "release/data-catalog.json"),
        "--github-output",
        str(output),
    ]
    if mode != "initial":
        previous = tmp_path / "previous.json"
        previous.write_text(json.dumps(existing))
        args.extend(["--existing", str(previous)])
    assert builder.main(args) == 0
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert outputs["update_rolling"] == ("false" if mode == "reuse" else "true")


@pytest.mark.parametrize("change", ["added-genome", "pack-version"])
def test_real_catalog_forward_release_preserves_unchanged_compatibility(
    tmp_path, monkeypatch, change
):
    existing = builder.build_catalog(
        catalog_version="v0.19.0", min_app_version="0.19.0"
    )
    if change == "added-genome":
        read_genomes = builder.load_genomes_from_csv
        extra = next(
            copy.deepcopy(row)
            for row in read_genomes(str(builder._ASSETS / "reference/seed_genomes.csv"))
            if builder._valid_sha256(row.get("sha256")) and row.get("url")
        )
        extra.update(code="ADDEDGENOME", final="added-genome.fa.gz")
        monkeypatch.setattr(
            builder, "load_genomes_from_csv", lambda path: [*read_genomes(path), extra]
        )
    else:
        version = builder.BOOTSTRAP_VERSION.split(".")
        version[-1] = str(int(version[-1]) + 1)
        monkeypatch.setattr(builder, "BOOTSTRAP_VERSION", ".".join(version))
    previous = tmp_path / "previous.json"
    previous.write_text(json.dumps(existing))
    generated = tmp_path / "data-catalog.json"
    output = tmp_path / "github-output"
    assert (
        builder.main(
            [
                "sync-release",
                "--tag",
                "v0.19.1",
                "--existing",
                str(previous),
                "--output",
                str(generated),
                "--github-output",
                str(output),
            ]
        )
        == 0
    )
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert outputs["action"] == "create"
    assert outputs["update_rolling"] == (
        "true" if change == "added-genome" else "false"
    )
    created = json.loads(generated.read_text())
    for name, entry in existing["data_packs"].items():
        if change == "pack-version" and name == "bootstrap":
            continue
        assert created["data_packs"][name] == entry
    created_genomes = {(g["code"], g["source"]): g for g in created["genomes"]}
    for entry in existing["genomes"]:
        assert created_genomes[(entry["code"], entry["source"])] == entry
    blockers = builder.rolling_update_blockers(existing, created)
    if change == "added-genome":
        assert blockers == []
        assert (
            created_genomes[(extra["code"], extra["source"])]["min_app_version"]
            == "0.19.1"
        )
    else:
        assert blockers == ["pack bootstrap: min_app_version increased"]


def test_published_tag_manual_catalog_recovery(tmp_path):
    import hashlib
    import os
    import shutil
    import subprocess
    import sys

    existing = builder.build_catalog(
        catalog_version="v0.20.0", min_app_version="0.20.0"
    )
    existing["data_packs"]["bootstrap"]["version"] = "1.0.999"
    previous = tmp_path / "existing.json"
    previous.write_text(json.dumps(existing))
    original = previous.read_bytes()
    # Published release artifacts are not replaced by this catalog-only recovery.
    published = tmp_path / "published/data-catalog.json"
    published.parent.mkdir()
    published.write_bytes(b"published release asset")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    helper = scratch / "data_catalog.py"
    shutil.copyfile(builder.__file__, helper)
    output = tmp_path / "out/data-catalog.json"
    github_output = tmp_path / "github-output"
    summary = tmp_path / "summary.md"
    result = subprocess.run(
        [
            sys.executable,
            str(helper),
            "sync-release",
            "--tag",
            "v0.19.1",
            "--existing",
            str(previous),
            "--output",
            str(output),
            "--github-output",
            str(github_output),
            "--github-summary",
            str(summary),
            "--allow-rolling-removals",
        ],
        env={**os.environ, "PYTHONPATH": str(builder.SRC)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    outputs = dict(
        line.split("=", 1) for line in github_output.read_text().splitlines()
    )
    assert outputs["action"] == "create"
    assert outputs["update_rolling"] == "true"
    assert "explicitly allowed" in summary.read_text()
    assert "pack bootstrap" in summary.read_text()
    assert outputs["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert (
        output.with_name("data-catalog.json.sha256").read_text()
        == f"{outputs['sha256']}  data-catalog.json\n"
    )
    assert builder.validate_file(output)["catalog_version"] == "v0.19.1"
    assert previous.read_bytes() == original
    assert published.read_bytes() == b"published release asset"
