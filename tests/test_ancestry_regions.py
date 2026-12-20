"""`ancestry admixture`'s regional view: a supervised mixture of named
regions, from an optional second reference file pinned to the first."""

from __future__ import annotations

import csv
import json
import shutil
from contextvars import Context
from pathlib import Path

import jsonschema
import numpy as np
import pytest

from tests.ancestry_helpers import (
    build,
    painting_file,
    raw_23andme,
    reads_bam,
    regions_file,
)
from tests.htslib_helpers import needs_htslib
from tests.microarray_template_cache import (
    packaged_templates as packaged_templates,
)
from wgsextract_cli import api
from wgsextract_cli.core import ancestry_reference, personal_report
from wgsextract_cli.core.result_card import render_card

TRUTH = [0.6, 0.3, 0.1, 0.0, 0.0, 0.0, 0.0]


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    return build(tmp_path_factory.mktemp("regions"), TRUTH, sites_per_contig=1100)


@pytest.fixture(scope="module")
def _prebuilt_regions(sample):
    staged = sample["reflib"].parent / "_regions_v1.npz"
    sha = regions_file(sample, staged)
    return staged, sha


@pytest.fixture
def regions(sample, _prebuilt_regions, monkeypatch):
    """The regional file installed beside the test reference, removed after."""
    staged, sha = _prebuilt_regions
    monkeypatch.setattr(ancestry_reference, "SHA256", sample["sha256"])
    dest = sample["reflib"] / "ancestry" / ancestry_reference.REGIONS_NAME
    shutil.copyfile(staged, dest)
    monkeypatch.setattr(ancestry_reference, "REGIONS_SHA256", sha)
    yield dest
    dest.unlink(missing_ok=True)


@pytest.fixture
def no_regions(sample, monkeypatch):
    monkeypatch.setattr(ancestry_reference, "SHA256", sample["sha256"])
    (sample["reflib"] / "ancestry" / ancestry_reference.REGIONS_NAME).unlink(
        missing_ok=True
    )


@pytest.fixture
def run_admixture(packaged_templates: Context):
    def invoke(fixture: dict, input: Path, **kwargs):
        params = api.AncestryAdmixtureParams(
            input=input,
            ref=kwargs.pop("ref", fixture["fasta"]),
            build=kwargs.pop("build", "hg38"),
            bootstrap=kwargs.pop("bootstrap", 0),
            threads=2,
            outdir=kwargs.pop("outdir"),
            **kwargs,
        )
        return packaged_templates.copy().run(
            api.ancestry.admixture, params, check=False
        )

    return invoke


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
def test_installed_regions_are_fitted_reported_and_carded(
    tmp_path, sample, regions, run_admixture
):
    raw = raw_23andme(sample, tmp_path / "kit.txt")
    result = run_admixture(sample, raw, bootstrap=20, outdir=tmp_path / "out")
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
    tmp_path, sample, no_regions, run_admixture
):
    raw = raw_23andme(sample, tmp_path / "kit.txt")
    result = run_admixture(sample, raw, outdir=tmp_path / "out")
    assert result.exit_code == 0, result.error
    table = tmp_path / "out" / "kit.ancestry.tsv"
    assert not _rows(table, "regions")
    manifest = json.loads(Path(result.manifest).read_text(encoding="utf-8"))
    assert manifest["metrics"]["ancestry_regions_version"] is None
    assert not any(k.startswith("ancestry_regions_") and k != "ancestry_regions_version"
                   for k in manifest["metrics"])  # fmt: skip


@needs_htslib
def test_regional_file_not_matching_its_pin_is_refused(
    tmp_path, sample, regions, monkeypatch, run_admixture
):
    monkeypatch.setattr(ancestry_reference, "REGIONS_SHA256", "0" * 64)
    raw = raw_23andme(sample, tmp_path / "kit.txt")
    result = run_admixture(sample, raw, outdir=tmp_path / "out")
    assert result.exit_code != 0
    assert result.error and "regional ancestry reference" in result.error.message


@needs_htslib
def test_regional_file_built_for_another_base_is_skipped(
    tmp_path, sample, regions, monkeypatch, caplog, run_admixture
):
    other = dict(sample, sha256="f" * 64)
    monkeypatch.setattr(
        ancestry_reference, "REGIONS_SHA256", regions_file(other, regions)
    )
    raw = raw_23andme(sample, tmp_path / "kit.txt")
    result = run_admixture(sample, raw, outdir=tmp_path / "out")
    assert result.exit_code == 0, result.error
    assert not _rows(tmp_path / "out" / "kit.ancestry.tsv", "regions")
    assert "built for another version" in caplog.text


@needs_htslib
def test_download_installs_both_files_and_a_failed_regional_download_is_not_fatal(
    tmp_path, sample, monkeypatch, run_admixture
):
    monkeypatch.setattr(ancestry_reference, "SHA256", sample["sha256"])
    staged = tmp_path / "staged" / ancestry_reference.REGIONS_NAME
    monkeypatch.setattr(
        ancestry_reference, "REGIONS_SHA256", regions_file(sample, staged)
    )
    base = sample["reflib"] / "ancestry" / ancestry_reference.NAME
    # Painting's own file, built from a v1-style (row-for-row) regional view.
    v1 = tmp_path / "staged" / "regions-v1.npz"
    regions_file(sample, v1)
    painting = tmp_path / "staged" / ancestry_reference.PAINTING_NAME
    monkeypatch.setattr(
        ancestry_reference, "PAINTING_SHA256", painting_file(v1, painting, base)
    )
    published = {
        ancestry_reference.URL: base,
        ancestry_reference.REGIONS_URL: staged,
        ancestry_reference.PAINTING_URL: painting,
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
    result = run_admixture(sample, raw, ref=library, build=None, download=True,
                           outdir=tmp_path / "out")  # fmt: skip
    assert result.exit_code == 0, result.error
    assert fetched == [ancestry_reference.URL, ancestry_reference.REGIONS_URL]
    assert _rows(tmp_path / "out" / "kit.ancestry.tsv", "regions")

    fetched.clear()
    serve_regions = False
    library = tmp_path / "library2"
    result = run_admixture(sample, raw, ref=library, build=None, download=True,
                           outdir=tmp_path / "out2")  # fmt: skip
    assert result.exit_code == 0, result.error
    assert fetched == [ancestry_reference.URL, ancestry_reference.REGIONS_URL]
    assert not _rows(tmp_path / "out2" / "kit.ancestry.tsv", "regions")

    # data get ancestry installs all three, and removes the painting
    # files development builds used.
    fetched.clear()
    serve_regions = True
    library = tmp_path / "library3"
    (library / "ancestry").mkdir(parents=True)
    for name in ancestry_reference.OBSOLETE_NAMES:
        (library / "ancestry" / name).write_bytes(b"old")
    installed = api.data.get(api.DataGetParams(dataset="ancestry", ref=library))
    assert installed.exit_code == 0, installed.error
    assert (library / "ancestry" / ancestry_reference.REGIONS_NAME).is_file()
    assert (library / "ancestry" / ancestry_reference.PAINTING_NAME).is_file()
    assert not ancestry_reference.obsolete_paths(str(library))
    assert fetched == [
        ancestry_reference.URL,
        ancestry_reference.REGIONS_URL,
        ancestry_reference.PAINTING_URL,
    ]


@needs_htslib
def test_a_file_with_its_own_sites_is_fitted_on_the_shared_ones(
    tmp_path, sample, monkeypatch, run_admixture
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
        result = run_admixture(sample, raw, outdir=tmp_path / "out")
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
    tmp_path, sample, monkeypatch, caplog, run_admixture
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
        result = run_admixture(sample, raw, outdir=tmp_path / "out")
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


@needs_htslib
def test_ref_status_lists_and_verifies_the_regional_file(sample, regions):
    reflib = sample["reflib"]

    def status(**fields):
        return api.ref.status(api.RefStatusParams(ref=reflib, **fields))

    listed = status(inventory_only=True).details["ancestry"]["regions"]
    assert listed == {"installed": True, "file": str(regions)}
    verified = api.data.check(api.DataCheckParams(dataset="ancestry", ref=reflib))
    assert verified.details["status"] == "verified"

    regions.write_bytes(regions.read_bytes() + b"tampered")
    with pytest.raises(api.CommandFailed, match="pinned SHA-256"):
        api.data.check(api.DataCheckParams(dataset="ancestry", ref=reflib))


@needs_htslib
def test_personal_report_shows_the_regions_largest_first(
    tmp_path, sample, regions, run_admixture
):
    folder = tmp_path / "genome"
    folder.mkdir()
    (folder / "genome-config.toml").write_text("", encoding="utf-8")
    bam = reads_bam(sample, folder / "s.bam", depth=10)
    result = run_admixture(sample, bam, bootstrap=20, outdir=None)
    assert result.exit_code == 0, result.error

    report = api.report.make(api.ReportMakeParams(workspace=folder))
    jsonschema.validate(report.details, personal_report.load_schema())
    section = report.details["sections"]["ancestry"]
    assert {c["k"] for c in section["components"]} == {7, 12}
    shares = [r["proportion"] for r in section["regions"]]
    assert len(shares) == 10 and shares == sorted(shares, reverse=True)
    assert section["regions"][0]["name"] == "Region 1"
    html = next(folder.glob("*_personal_report.html")).read_text(encoding="utf-8")
    assert "<h3>Regions</h3>" in html
    markdown = next(folder.glob("*_personal_report.md")).read_text(encoding="utf-8")
    assert "Regions:" in markdown


@needs_htslib
def test_cancelling_the_regional_download_cancels_the_run(
    tmp_path, sample, monkeypatch
):
    monkeypatch.setattr(ancestry_reference, "SHA256", sample["sha256"])
    token = api.CancelToken()
    published = sample["reflib"] / "ancestry" / ancestry_reference.NAME

    def download(url, dest, *_args, **_kwargs):
        if url == ancestry_reference.REGIONS_URL:
            token.cancel()
            return False
        Path(dest).write_bytes(published.read_bytes())
        return True

    monkeypatch.setattr(ancestry_reference, "download_file", download)
    raw = raw_23andme(sample, tmp_path / "kit.txt")
    params = api.AncestryAdmixtureParams(
        input=raw, ref=tmp_path / "library", bootstrap=0, threads=2,
        outdir=tmp_path / "out", download=True,
    )  # fmt: skip
    result = api.ancestry.admixture(params, cancel=token, check=False)
    assert (result.status, result.exit_code) == ("cancelled", 130)
    assert not (tmp_path / "out" / "kit.ancestry.tsv").exists()
