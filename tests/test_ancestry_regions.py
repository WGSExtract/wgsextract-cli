"""`ancestry admixture`'s regional view: a supervised mixture of named
regions, from an optional second reference file pinned to the first."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import numpy as np
import pytest

from tests.ancestry_helpers import build, raw_23andme, regions_file
from tests.htslib_helpers import needs_htslib
from wgsextract_cli import api
from wgsextract_cli.core import ancestry_reference
from wgsextract_cli.core.result_card import render_card

TRUTH = [0.6, 0.3, 0.1, 0.0, 0.0, 0.0, 0.0]


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    return build(tmp_path_factory.mktemp("regions"), TRUTH, sites_per_contig=1100)


@pytest.fixture
def regions(sample, monkeypatch):
    """The regional file installed beside the test reference, removed after."""
    monkeypatch.setattr(ancestry_reference, "SHA256", sample["sha256"])
    dest = sample["reflib"] / "ancestry" / ancestry_reference.REGIONS_NAME
    monkeypatch.setattr(
        ancestry_reference, "REGIONS_SHA256", regions_file(sample, dest)
    )
    yield dest
    dest.unlink(missing_ok=True)


@pytest.fixture
def no_regions(sample, monkeypatch):
    monkeypatch.setattr(ancestry_reference, "SHA256", sample["sha256"])
    (sample["reflib"] / "ancestry" / ancestry_reference.REGIONS_NAME).unlink(
        missing_ok=True
    )


def _run(fixture: dict, input: Path, **kwargs):
    params = api.AncestryAdmixtureParams(
        input=input,
        ref=kwargs.pop("ref", fixture["fasta"]),
        build=kwargs.pop("build", "hg38"),
        bootstrap=kwargs.pop("bootstrap", 20),
        threads=2,
        outdir=kwargs.pop("outdir"),
        **kwargs,
    )
    return api.ancestry.admixture(params, check=False)


def _rows(table: Path, view: str) -> dict[str, tuple[float, float, float, str]]:
    with table.open(encoding="utf-8") as f:
        return {
            row["component"]: (
                float(row["proportion"]),
                float(row["lower_95"]),
                float(row["upper_95"]),
                row["reference_populations"],
            )
            for row in csv.DictReader(f, delimiter="\t")
            if row["k"] == view
        }


@needs_htslib
def test_installed_regions_are_fitted_reported_and_carded(tmp_path, sample, regions):
    raw = raw_23andme(sample, tmp_path / "kit.txt")
    result = _run(sample, raw, outdir=tmp_path / "out")
    assert result.exit_code == 0, result.error
    table = tmp_path / "out" / "kit.ancestry.tsv"
    rows = _rows(table, "regions")
    assert len(rows) == 10
    assert sum(v[0] for v in rows.values()) == pytest.approx(1.0, abs=1e-3)
    # The first seven regions are the K=7 components, so the shares follow
    # the person's K=7 truth.
    for j, truth in enumerate(TRUTH):
        assert abs(rows[f"Region {j + 1}"][0] - truth) <= 0.08, (j, rows)
    assert rows["Region 1"][3] == "Pop0"
    # K=7 and K=12 are unchanged beside it.
    assert len(_rows(table, "7")) == 7 and len(_rows(table, "12")) == 12
    manifest = json.loads(Path(result.manifest).read_text(encoding="utf-8"))
    metrics = manifest["metrics"]
    assert metrics["ancestry_regions_region_1"] == pytest.approx(
        rows["Region 1"][0], abs=1e-4
    )
    assert "ancestry_regions_region_1_lower" in metrics
    assert metrics["ancestry_regions_version"] == 1
    assert manifest["details"]["reference_populations"][
        "ancestry_regions_region_1"
    ] == ["Pop0"]
    roles = {record["role"] for record in manifest["inputs"]}
    assert "ancestry_regions_reference" in roles
    card = render_card(result)
    assert "<h2>Regions</h2>" in card and "Pop0 (10)" in card


@needs_htslib
def test_without_the_regional_file_the_run_has_k7_and_k12_only(
    tmp_path, sample, no_regions
):
    raw = raw_23andme(sample, tmp_path / "kit.txt")
    result = _run(sample, raw, outdir=tmp_path / "out")
    assert result.exit_code == 0, result.error
    table = tmp_path / "out" / "kit.ancestry.tsv"
    assert not _rows(table, "regions")
    manifest = json.loads(Path(result.manifest).read_text(encoding="utf-8"))
    assert manifest["metrics"]["ancestry_regions_version"] is None
    assert not any(k.startswith("ancestry_regions_") and k != "ancestry_regions_version"
                   for k in manifest["metrics"])  # fmt: skip


@needs_htslib
def test_regional_file_not_matching_its_pin_is_refused(
    tmp_path, sample, regions, monkeypatch
):
    monkeypatch.setattr(ancestry_reference, "REGIONS_SHA256", "0" * 64)
    raw = raw_23andme(sample, tmp_path / "kit.txt")
    result = _run(sample, raw, outdir=tmp_path / "out")
    assert result.exit_code != 0
    assert result.error and "regional ancestry reference" in result.error.message


@needs_htslib
def test_regional_file_built_for_another_base_is_refused(
    tmp_path, sample, regions, monkeypatch
):
    other = dict(sample, sha256="f" * 64)
    monkeypatch.setattr(
        ancestry_reference, "REGIONS_SHA256", regions_file(other, regions)
    )
    raw = raw_23andme(sample, tmp_path / "kit.txt")
    result = _run(sample, raw, outdir=tmp_path / "out")
    assert result.exit_code != 0
    assert result.error and "another version" in result.error.message


@needs_htslib
def test_download_installs_both_files_and_a_failed_regional_download_is_not_fatal(
    tmp_path, sample, monkeypatch
):
    monkeypatch.setattr(ancestry_reference, "SHA256", sample["sha256"])
    staged = tmp_path / "staged" / ancestry_reference.REGIONS_NAME
    monkeypatch.setattr(
        ancestry_reference, "REGIONS_SHA256", regions_file(sample, staged)
    )
    published = {
        ancestry_reference.URL: sample["reflib"] / "ancestry" / ancestry_reference.NAME,
        ancestry_reference.REGIONS_URL: staged,
    }
    fetched: list[str] = []
    serve_regions = True

    def download(url, dest, *_args, **_kwargs):
        fetched.append(url)
        if url == ancestry_reference.REGIONS_URL and not serve_regions:
            return False
        Path(dest).write_bytes(published[url].read_bytes())
        return True

    monkeypatch.setattr(ancestry_reference, "download_file", download)
    raw = raw_23andme(sample, tmp_path / "kit.txt")

    library = tmp_path / "library"
    result = _run(sample, raw, ref=library, build=None, download=True,
                  outdir=tmp_path / "out")  # fmt: skip
    assert result.exit_code == 0, result.error
    assert fetched == [ancestry_reference.URL, ancestry_reference.REGIONS_URL]
    assert _rows(tmp_path / "out" / "kit.ancestry.tsv", "regions")

    fetched.clear()
    serve_regions = False
    library = tmp_path / "library2"
    result = _run(sample, raw, ref=library, build=None, download=True,
                  outdir=tmp_path / "out2")  # fmt: skip
    assert result.exit_code == 0, result.error
    assert fetched == [ancestry_reference.URL, ancestry_reference.REGIONS_URL]
    assert not _rows(tmp_path / "out2" / "kit.ancestry.tsv", "regions")

    # ref ancestry --install installs both.
    fetched.clear()
    serve_regions = True
    library = tmp_path / "library3"
    installed = api.ref.ancestry(api.RefAncestryParams(ref=library))
    assert installed.exit_code == 0, installed.error
    assert (library / "ancestry" / ancestry_reference.REGIONS_NAME).is_file()
    assert fetched == [ancestry_reference.URL, ancestry_reference.REGIONS_URL]


@needs_htslib
def test_a_file_with_its_own_sites_is_fitted_on_the_shared_ones(
    tmp_path, sample, monkeypatch
):
    """From v2 the regional file holds only the sites it shares with the base
    reference and names them itself, so the fit intersects them with the
    sample's rather than assuming they line up row for row."""
    monkeypatch.setattr(ancestry_reference, "SHA256", sample["sha256"])
    # The fixture reference is far smaller than the real one, so halving it
    # leaves fewer sites than a real run needs; the threshold has its own test.
    monkeypatch.setattr("wgsextract_cli.commands.ancestry.admixture.MIN_SITES", 100)
    monkeypatch.setattr("wgsextract_cli.commands.ancestry.admixture.WARN_SITES", 100)
    dest = sample["reflib"] / "ancestry" / ancestry_reference.REGIONS_NAME
    with np.load(sample["reflib"] / "ancestry" / ancestry_reference.NAME) as data:
        total = len(data["P7"])
    # Every other site, so the file is half the base panel's length.
    shared = range(0, total, 2)
    monkeypatch.setattr(
        ancestry_reference, "REGIONS_SHA256", regions_file(sample, dest, rows=shared)
    )
    try:
        raw = raw_23andme(sample, tmp_path / "kit.txt")
        result = _run(sample, raw, outdir=tmp_path / "out")
        assert result.exit_code == 0, result.error
        table = tmp_path / "out" / "kit.ancestry.tsv"
        rows = _rows(table, "regions")
        assert len(rows) == 10
        assert sum(v[0] for v in rows.values()) == pytest.approx(1.0, abs=1e-3)
        # The first seven regions are still the K=7 components, so the shares
        # follow the person's truth even though half the sites are gone.
        for j, truth in enumerate(TRUTH):
            assert abs(rows[f"Region {j + 1}"][0] - truth) <= 0.12, (j, rows)
        manifest = json.loads(Path(result.manifest).read_text(encoding="utf-8"))
        assert manifest["metrics"]["ancestry_regions_version"] == 2
        # K=7 and K=12 still use every site they have.
        assert len(_rows(table, "7")) == 7 and len(_rows(table, "12")) == 12
    finally:
        dest.unlink(missing_ok=True)


@needs_htslib
def test_too_few_shared_sites_drops_the_regional_view_but_keeps_the_others(
    tmp_path, sample, monkeypatch, caplog
):
    """A regional file sharing too little with the input is skipped rather than
    fitted on a handful of sites, and the K views still run."""
    monkeypatch.setattr(ancestry_reference, "SHA256", sample["sha256"])
    monkeypatch.setattr("wgsextract_cli.commands.ancestry.admixture.MIN_SITES", 10)
    dest = sample["reflib"] / "ancestry" / ancestry_reference.REGIONS_NAME
    monkeypatch.setattr(
        ancestry_reference,
        "REGIONS_SHA256",
        regions_file(sample, dest, rows=range(5)),
    )
    try:
        raw = raw_23andme(sample, tmp_path / "kit.txt")
        result = _run(sample, raw, outdir=tmp_path / "out")
        assert result.exit_code == 0, result.error
        table = tmp_path / "out" / "kit.ancestry.tsv"
        assert _rows(table, "regions") == {}
        assert len(_rows(table, "7")) == 7 and len(_rows(table, "12")) == 12
        manifest = json.loads(Path(result.manifest).read_text(encoding="utf-8"))
        assert not any(
            k.startswith("ancestry_regions_region") for k in manifest["metrics"]
        )
    finally:
        dest.unlink(missing_ok=True)
