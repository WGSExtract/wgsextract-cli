"""Offline transfer-size disclosure for pinned reference genomes and resources."""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path

import pytest

from wgsextract_cli import api
from wgsextract_cli.api._params import Params
from wgsextract_cli.api._ref_genomes import (
    RefLibraryListParams,
    RefLibraryParams,
    RefTestGenomeParams,
)
from wgsextract_cli.api._ref_resources import (
    RefAlphamissenseParams,
    RefCaddParams,
    RefClinvarParams,
    RefDbsnpParams,
    RefGerpParams,
    RefGnomadParams,
    RefGtexParams,
    RefPharmgkbParams,
    RefPhylopParams,
    RefRevelParams,
    RefSpliceaiParams,
)
from wgsextract_cli.api._ref_ybrowse import RefYbrowseParams
from wgsextract_cli.api._specs._examples_catalog import EXAMPLES
from wgsextract_cli.api._specs.examples import ExampleGenomeDownloadParams
from wgsextract_cli.api._specs.health import HealthPgsParams
from wgsextract_cli.api._specs.ref import (
    RefAadrParams,
    RefAncestryParams,
    RefBootstrapParams,
    RefCytobandsParams,
    RefGeneMapParams,
    RefHaplogrepParams,
    RefRegulatoryParams,
    RefYleafParams,
)
from wgsextract_cli.api._specs.vep import VepDownloadParams
from wgsextract_cli.core import (
    aadr_resources,
    ancestry_reference,
    cytobands,
    dbsnp_paths,
    mini_genome,
    pgs_reference,
)
from wgsextract_cli.core.ref_library.catalog import (
    FALLBACK_GENOMES,
    PET_GENOMES,
    PINNED_GENOME_SIZES,
    get_available_genomes,
)
from wgsextract_cli.server.catalog_sizes import transfer_bytes
from wgsextract_cli.server.job_rerun_plan import public_download_plan
from wgsextract_cli.server.path_guard import PathGuard
from wgsextract_cli.server.preflight_downloads import estimate_downloads


def _forbid_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _blocked(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Offline size planning must not make network requests")

    monkeypatch.setattr(urllib.request, "urlopen", _blocked)


def test_all_github_release_genomes_have_pinned_byte_sizes() -> None:
    """Every GitHub release genome in seed_genomes.csv, FALLBACK_GENOMES and
    PET_GENOMES carries an exact positive integer byte size."""
    catalog = get_available_genomes()
    github_urls = {
        row["url"]
        for row in (*catalog, *FALLBACK_GENOMES, *PET_GENOMES)
        if row.get("source") == "GitHub" and row.get("url")
    }
    assert github_urls == set(PINNED_GENOME_SIZES)
    assert len(PINNED_GENOME_SIZES) == 30
    for row in (*catalog, *FALLBACK_GENOMES, *PET_GENOMES):
        url = row.get("url") or ""
        if url in PINNED_GENOME_SIZES:
            assert row["size"] == PINNED_GENOME_SIZES[url]
            assert type(row["size"]) is int and row["size"] > 0


@pytest.mark.parametrize(
    ("code", "expected_bytes"),
    [
        ("hg38", 986_299_547),
        ("hg19", 951_822_138),
        ("T2Tv20", 980_387_317),
        ("T2Tv20u", 981_185_361),
        ("hs37d5", 892_326_179),
        ("hs38", 791_434_568),
        ("hs38DH", 820_495_369),
        ("Dog_UU_GSD", 797_803_745),
        ("Cat_Fca126", 787_220_705),
    ],
)
def test_ref_library_download_plan_reports_exact_pinned_size_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    expected_bytes: int,
) -> None:
    """Multi-mirror catalog genomes disclose the pinned GitHub mirror byte size
    offline without probing upstream alternative mirrors."""
    _forbid_network(monkeypatch)
    guard = PathGuard([tmp_path])
    params = RefLibraryParams(install=code, ref=tmp_path)

    plan = public_download_plan(params, guard)
    assert plan["download_bytes"] == expected_bytes
    assert estimate_downloads(params, guard, set(), installer=True) == expected_bytes


def test_unpinned_external_only_genome_stays_unknown_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_network(monkeypatch)
    guard = PathGuard([tmp_path])
    plan = public_download_plan(RefLibraryParams(install="hg37", ref=tmp_path), guard)
    assert plan["download_bytes"] is None


def test_transfer_bytes_precedence_mirror_fallback_and_validation() -> None:
    hg38_github = "https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-genomes-1/hg38.fa.gz"
    hg38_ucsc = "https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.fa.gz"

    # Pinned primary mirror sizes the asset even when an alt mirror is unsized.
    assert transfer_bytes([hg38_github, hg38_ucsc], {}) == 986_299_547
    hs37d5_github = "https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-genomes-1/hs37d5.fa.gz"
    assert transfer_bytes([hs37d5_github], {}) == 796_478_636

    # Cached sizes override pinned sizes; multiple known mirrors take max.
    assert transfer_bytes([hg38_github, hg38_ucsc], {hg38_github: 123_456}) == 123_456
    assert (
        transfer_bytes([hg38_github, hg38_ucsc], {hg38_ucsc: 990_000_000})
        == 990_000_000
    )

    # Unknown or invalid sizes return None.
    unknown = "https://example.invalid/unpinned.fa.gz"
    assert transfer_bytes([unknown], {}) is None
    assert transfer_bytes([unknown], {unknown: 0}) is None
    assert transfer_bytes([unknown], {unknown: -10}) is None
    assert transfer_bytes([unknown], {unknown: 2**53}) is None
    assert transfer_bytes([unknown], {unknown: True}) is None
    assert transfer_bytes([], {}) is None


def test_pinned_reference_resources_report_offline_download_sizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_network(monkeypatch)
    guard = PathGuard([tmp_path])

    exact_cases: list[tuple[Params, int]] = [
        (
            RefDbsnpParams(ref=tmp_path),
            sum(dbsnp_paths.DBSNP_SIZES.values()),
        ),
        (
            RefDbsnpParams(build="hg38", ref=tmp_path),
            dbsnp_paths.DBSNP_SIZES[dbsnp_paths.DBSNP_SOURCES["hg38"][0]]
            + dbsnp_paths.DBSNP_SIZES[f"{dbsnp_paths.DBSNP_SOURCES['hg38'][0]}.tbi"],
        ),
        (
            RefDbsnpParams(build="hg19", ref=tmp_path),
            dbsnp_paths.DBSNP_SIZES[dbsnp_paths.DBSNP_SOURCES["hg19"][0]]
            + dbsnp_paths.DBSNP_SIZES[f"{dbsnp_paths.DBSNP_SOURCES['hg19'][0]}.tbi"],
        ),
        (
            RefCytobandsParams(build="hg38", download=True, ref=tmp_path),
            cytobands.CYTOBAND_SIZES[cytobands.CYTOBAND_SOURCES["hg38"][0]],
        ),
        (
            RefCytobandsParams(build="hg19", download=True, ref=tmp_path),
            cytobands.CYTOBAND_SIZES[cytobands.CYTOBAND_SOURCES["hg19"][0]],
        ),
        (
            RefAadrParams(ref=tmp_path),
            aadr_resources.AADR_2M_SIZE,
        ),
        (
            RefTestGenomeParams(install=True, mygenomes_library=tmp_path),
            mini_genome.SIZE,
        ),
    ]
    for params, expected in exact_cases:
        plan = public_download_plan(params, guard)
        assert plan["download_bytes"] == expected, params.COMMAND

    # All mirror-manifested and manifest-pinned resources remain positive offline.
    for params in (
        RefBootstrapParams(ref=tmp_path),
        RefGeneMapParams(ref=tmp_path),
        RefAncestryParams(ref=tmp_path),
        RefClinvarParams(ref=tmp_path),
        RefRevelParams(ref=tmp_path),
        RefGnomadParams(download=True, release="2.1.1", ref=tmp_path),
        RefGnomadParams(download=True, release="4.1", ref=tmp_path),
        RefCaddParams(build="hg38", ref=tmp_path),
        RefGerpParams(build="hg38", ref=tmp_path),
        RefPhylopParams(build="hg38", ref=tmp_path),
        RefSpliceaiParams(ref=tmp_path),
        RefAlphamissenseParams(ref=tmp_path),
        RefGtexParams(download=True, ref=tmp_path),
        RefRegulatoryParams(download=True, ref=tmp_path),
        RefYleafParams(ref=tmp_path),
        RefHaplogrepParams(ref=tmp_path),
    ):
        plan = public_download_plan(params, guard)
        assert isinstance(plan["download_bytes"], int) and plan["download_bytes"] > 0, (
            params.COMMAND
        )


def test_mutable_unpinned_resources_stay_unknown_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_network(monkeypatch)
    guard = PathGuard([tmp_path])
    for params in (
        RefYbrowseParams(ref=tmp_path),
        RefPharmgkbParams(ref=tmp_path),
        VepDownloadParams(assembly="GRCh38", engine="vep-rs", vep_cache=tmp_path),
        VepDownloadParams(assembly="GRCh38", engine="ensembl", vep_cache=tmp_path),
    ):
        plan = public_download_plan(params, guard)
        assert plan["download_bytes"] is None, params.COMMAND


def test_all_example_genomes_report_offline_download_sizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_network(monkeypatch)
    guard = PathGuard([tmp_path])
    per_example_total = 0
    for example in EXAMPLES:
        plan = public_download_plan(
            ExampleGenomeDownloadParams(
                example_ids=(example.example_id,), target_root=tmp_path
            ),
            guard,
        )
        size = plan["download_bytes"]
        assert isinstance(size, int) and size > 0, example.example_id
        per_example_total += size

    all_plan = public_download_plan(
        ExampleGenomeDownloadParams(all=True, target_root=tmp_path), guard
    )
    assert all_plan["download_bytes"] == per_example_total


def test_health_pgs_calibration_download_size_is_known_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_network(monkeypatch)
    guard = PathGuard([tmp_path])
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=248956422,assembly=GRCh38>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t2\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    score = tmp_path / "PGS000018.txt"
    score.write_text("chr_name\tchr_position\teffect_allele\teffect_weight\n")
    calibrated_sha = next(iter(pgs_reference.SCORES))
    monkeypatch.setattr(pgs_reference, "file_sha256", lambda _p: calibrated_sha)

    calibrated_plan = public_download_plan(
        HealthPgsParams(
            input=vcf,
            scoring_file=score,
            build="GRCh38",
            ref=tmp_path,
            outdir=tmp_path,
        ),
        guard,
    )
    expected = (
        pgs_reference.SIZE
        + ancestry_reference.APPROX_DOWNLOAD_SIZES[ancestry_reference.URL]
    )
    assert calibrated_plan["download_bytes"] == expected

    # Dynamic PGS Catalog score downloads still report None offline.
    dynamic_plan = public_download_plan(
        HealthPgsParams(
            input=vcf,
            pgs_id="PGS000018",
            build="GRCh38",
            ref=tmp_path,
            outdir=tmp_path,
        ),
        guard,
    )
    assert dynamic_plan["download_bytes"] is None


def test_library_list_reports_pinned_remote_bytes_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_network(monkeypatch)
    result = api.ref.library_list(RefLibraryListParams(ref=tmp_path))
    assert result.details is not None
    genomes = result.details["genomes"]
    assert isinstance(genomes, list)
    by_url = {g["url"]: g["remote_bytes"] for g in genomes}
    hg38_url = "https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-genomes-1/hg38.fa.gz"
    assert by_url[hg38_url] == 986_299_547

    # Local .remote-sizes.json cache overrides pinned size when present.
    cache = tmp_path / ".remote-sizes.json"
    cache.write_text(
        json.dumps({hg38_url: {"bytes": 111_222, "fetched_at": 1}}),
        encoding="utf-8",
    )
    cached = api.ref.library_list(RefLibraryListParams(ref=tmp_path))
    assert cached.details is not None
    cached_genomes = cached.details["genomes"]
    assert isinstance(cached_genomes, list)
    cached_by_url = {g["url"]: g["remote_bytes"] for g in cached_genomes}
    assert cached_by_url[hg38_url] == 111_222
