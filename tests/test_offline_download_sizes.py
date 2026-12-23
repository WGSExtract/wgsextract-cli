"""Offline transfer-size disclosure for pinned reference genomes and resources."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.network_helpers import blocked_network as blocked_network
from wgsextract_cli import api
from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs._examples_catalog import (
    COLLECTION_DIR,
    EXAMPLES,
    PINNED_EXAMPLE_FILE_SIZES,
)
from wgsextract_cli.api._specs.annotate import AnnotatePharmgkbParams
from wgsextract_cli.api._specs.data import DataGetParams
from wgsextract_cli.api._specs.health import HealthPgsParams
from wgsextract_cli.api._specs.library import LibraryExamplesParams
from wgsextract_cli.api._specs.ref import (
    RefGetParams,
    RefListParams,
)
from wgsextract_cli.core import (
    aadr_resources,
    ancestry_reference,
    cytobands,
    dbsnp_paths,
    mini_genome,
    pgs_reference,
    pharmgkb,
    prebuilt_indexes,
)
from wgsextract_cli.core.ref_library.catalog import (
    FALLBACK_GENOMES,
    PET_GENOMES,
    PINNED_GENOME_SIZES,
    get_available_genomes,
    library_mirrors,
)
from wgsextract_cli.core.ref_library.remote_sizes import CACHE_FILE
from wgsextract_cli.server.analysis_downloads import analysis_transfer_size
from wgsextract_cli.server.catalog_sizes import MAX_SAFE_INT, transfer_bytes
from wgsextract_cli.server.job_rerun_plan import public_download_plan
from wgsextract_cli.server.path_guard import PathGuard
from wgsextract_cli.server.preflight_analysis_data import (
    analysis_data_diagnostics,
    missing_analysis_data,
)
from wgsextract_cli.server.preflight_downloads import estimate_downloads


def test_all_github_release_genomes_have_pinned_byte_sizes() -> None:
    """Every GitHub release genome in seed_genomes.csv, FALLBACK_GENOMES and
    PET_GENOMES (plus JHU's upstream-only THG1243v3 FTP genome) carries an
    exact positive integer byte size."""
    catalog = get_available_genomes()
    github_urls = {
        row["url"]
        for row in (*catalog, *FALLBACK_GENOMES, *PET_GENOMES)
        if row.get("source") == "GitHub" and row.get("url")
    }
    pinned_ftp_urls = {
        "ftp://ftp.ccb.jhu.edu/pub/data/Homo_sapiens/PR1/v3.0/Assembly/PR1.fa.gz"
    }
    assert github_urls | pinned_ftp_urls == set(PINNED_GENOME_SIZES)
    assert len(PINNED_GENOME_SIZES) == 31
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
        ("THG1243v3", 894_597_914),
        ("hs37d5", 892_326_179),
        ("hs38", 791_434_568),
        ("hs38DH", 820_495_369),
        ("Dog_UU_GSD", 797_803_745),
        ("Cat_Fca126", 787_220_705),
    ],
)
def test_ref_library_download_plan_reports_exact_pinned_size_offline(
    tmp_path: Path,
    blocked_network: list[tuple[object, ...]],
    code: str,
    expected_bytes: int,
) -> None:
    """Multi-mirror catalog genomes disclose the pinned GitHub mirror byte size
    (plus any pinned prebuilt sidecar bundle) offline without probing upstream."""
    guard = PathGuard([tmp_path])
    params = RefGetParams(genome=code, ref=tmp_path)
    primary = library_mirrors(code)[0]
    sidecar_pin = prebuilt_indexes.lookup_genome_sidecars(
        source=primary.get("source"),
        fasta_sha256=primary.get("sha256"),
        final=str(primary.get("final") or ""),
        fasta_url=str(primary.get("url") or ""),
    )
    expected_total = expected_bytes + (
        sidecar_pin.size if sidecar_pin and sidecar_pin.size else 0
    )

    plan = public_download_plan(params, guard)
    assert plan["download_bytes"] == expected_total
    assert estimate_downloads(params, guard, set(), installer=True) == expected_total
    assert not blocked_network


def test_unpinned_external_only_genome_stays_unknown_offline(
    tmp_path: Path, blocked_network: list[tuple[object, ...]]
) -> None:
    guard = PathGuard([tmp_path])
    plan = public_download_plan(RefGetParams(genome="hg37", ref=tmp_path), guard)
    assert plan["download_bytes"] is None
    assert not blocked_network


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
    assert transfer_bytes([unknown], {unknown: MAX_SAFE_INT + 1}) is None
    assert transfer_bytes([unknown], {unknown: True}) is None
    assert transfer_bytes([], {}) is None


def test_pinned_reference_resources_report_offline_download_sizes(
    tmp_path: Path, blocked_network: list[tuple[object, ...]]
) -> None:
    guard = PathGuard([tmp_path])

    def _dbsnp_sqlite_bytes(build: str) -> int:
        pin = dbsnp_paths.dbsnp_sqlite_pin(build)
        return pin.size if pin and pin.size else 0

    exact_cases: list[tuple[Params, int]] = [
        (
            DataGetParams(dataset="dbsnp", ref=tmp_path),
            sum(dbsnp_paths.DBSNP_SIZES.values())
            + sum(_dbsnp_sqlite_bytes(b) for b in dbsnp_paths.DBSNP_BUILDS),
        ),
        (
            DataGetParams(dataset="dbsnp", build="hg38", ref=tmp_path),
            dbsnp_paths.DBSNP_SIZES[dbsnp_paths.DBSNP_SOURCES["hg38"][0]]
            + dbsnp_paths.DBSNP_SIZES[f"{dbsnp_paths.DBSNP_SOURCES['hg38'][0]}.tbi"]
            + _dbsnp_sqlite_bytes("hg38"),
        ),
        (
            DataGetParams(dataset="dbsnp", build="hg19", ref=tmp_path),
            dbsnp_paths.DBSNP_SIZES[dbsnp_paths.DBSNP_SOURCES["hg19"][0]]
            + dbsnp_paths.DBSNP_SIZES[f"{dbsnp_paths.DBSNP_SOURCES['hg19'][0]}.tbi"]
            + _dbsnp_sqlite_bytes("hg19"),
        ),
        (
            DataGetParams(dataset="cytobands", build="hg38", ref=tmp_path),
            cytobands.CYTOBAND_SIZES[cytobands.CYTOBAND_SOURCES["hg38"][0]],
        ),
        (
            DataGetParams(dataset="cytobands", build="hg19", ref=tmp_path),
            cytobands.CYTOBAND_SIZES[cytobands.CYTOBAND_SOURCES["hg19"][0]],
        ),
        (
            DataGetParams(dataset="aadr", ref=tmp_path),
            aadr_resources.AADR_2M_SIZE,
        ),
        (
            LibraryExamplesParams(
                test_genome=True, install=True, mygenomes_library=tmp_path
            ),
            mini_genome.SIZE,
        ),
    ]
    for params, expected in exact_cases:
        plan = public_download_plan(params, guard)
        assert plan["download_bytes"] == expected, params.COMMAND

    # All mirror-manifested and manifest-pinned resources remain positive offline.
    for params in (
        DataGetParams(dataset="bootstrap", ref=tmp_path),
        DataGetParams(dataset="gene-map", ref=tmp_path),
        DataGetParams(dataset="ancestry", ref=tmp_path),
        DataGetParams(dataset="clinvar", ref=tmp_path),
        DataGetParams(dataset="revel", ref=tmp_path),
        DataGetParams(dataset="gnomad", release="2.1.1", ref=tmp_path),
        DataGetParams(dataset="gnomad", release="4.1", ref=tmp_path),
        DataGetParams(dataset="cadd", build="hg38", ref=tmp_path),
        DataGetParams(dataset="gerp", build="hg38", ref=tmp_path),
        DataGetParams(dataset="phylop", build="hg38", ref=tmp_path),
        DataGetParams(dataset="spliceai", ref=tmp_path),
        DataGetParams(dataset="alphamissense", ref=tmp_path),
        DataGetParams(dataset="gtex", ref=tmp_path),
        DataGetParams(dataset="regulatory", ref=tmp_path),
        DataGetParams(dataset="yleaf", ref=tmp_path),
        DataGetParams(dataset="haplogrep", ref=tmp_path),
    ):
        plan = public_download_plan(params, guard)
        assert isinstance(plan["download_bytes"], int) and plan["download_bytes"] > 0, (
            params.COMMAND
        )
    assert not blocked_network


def test_mutable_unpinned_resources_stay_unknown_offline(
    tmp_path: Path, blocked_network: list[tuple[object, ...]]
) -> None:
    guard = PathGuard([tmp_path])
    for params in (
        DataGetParams(dataset="ybrowse", ref=tmp_path),
        DataGetParams(dataset="pharmgkb", ref=tmp_path),
        DataGetParams(
            dataset="vep", assembly="GRCh38", engine="vep-rs", vep_cache=tmp_path
        ),
        DataGetParams(
            dataset="vep", assembly="GRCh38", engine="ensembl", vep_cache=tmp_path
        ),
    ):
        plan = public_download_plan(params, guard)
        assert plan["download_bytes"] is None, params.COMMAND
    assert not blocked_network


def test_pharmgkb_estimate_requires_both_archives_and_sums_them(
    tmp_path: Path, blocked_network: list[tuple[object, ...]]
) -> None:
    """PharmGKB requires both clinical and variants archives (not alternative
    mirrors): /estimate stays None when only one is sized and sums both when
    both are sized, while grouping them into one missing-data diagnostic."""
    guard = PathGuard([tmp_path])
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=248956422,assembly=GRCh38>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t2\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    params = AnnotatePharmgkbParams(vcf_input=vcf, ref=tmp_path)
    missing = missing_analysis_data(params, "hg38")
    assert len(missing) == 2
    assert {url for asset in missing for url in asset.urls} == {
        pharmgkb.CLINICAL_URL,
        pharmgkb.VARIANTS_URL,
    }
    diagnostics = analysis_data_diagnostics("annotate/pharmgkb", "ref", missing, {})
    assert len(diagnostics) == 1
    assert diagnostics[0]["download"]["id"] == "pharmgkb"

    # Neither archive cached -> unknown.
    assert estimate_downloads(params, guard, set(missing), installer=False) is None

    # Only 1 of 2 archives cached -> still unknown (not a mirror fallback).
    cache = tmp_path / CACHE_FILE
    cache.write_text(
        json.dumps({pharmgkb.CLINICAL_URL: {"bytes": 1_200_000, "fetched_at": 1}}),
        encoding="utf-8",
    )
    assert estimate_downloads(params, guard, set(missing), installer=False) is None

    # Both archives cached -> exact sum (not max).
    cache.write_text(
        json.dumps(
            {
                pharmgkb.CLINICAL_URL: {"bytes": 1_200_000, "fetched_at": 1},
                pharmgkb.VARIANTS_URL: {"bytes": 3_400_000, "fetched_at": 1},
            }
        ),
        encoding="utf-8",
    )
    assert estimate_downloads(params, guard, set(missing), installer=False) == 4_600_000
    assert not blocked_network


def test_all_example_genomes_report_offline_download_sizes(
    tmp_path: Path, blocked_network: list[tuple[object, ...]]
) -> None:
    guard = PathGuard([tmp_path])
    per_example_total = 0
    for example in EXAMPLES:
        plan = public_download_plan(
            LibraryExamplesParams(
                download=True,
                example_ids=(example.example_id,),
                mygenomes_library=tmp_path,
            ),
            guard,
        )
        size = plan["download_bytes"]
        assert isinstance(size, int) and size > 0, example.example_id
        per_example_total += size

    all_plan = public_download_plan(
        LibraryExamplesParams(download=True, all=True, mygenomes_library=tmp_path),
        guard,
    )
    assert all_plan["download_bytes"] == per_example_total
    assert len(PINNED_EXAMPLE_FILE_SIZES) == 24  # 12 Phase 3 files x (HTTPS + FASP)
    assert not blocked_network


def test_example_genome_estimate_and_downloads_agree_across_states(
    tmp_path: Path, blocked_network: list[tuple[object, ...]]
) -> None:
    """/estimate and /downloads agree for an empty library, an existing VCF with
    a missing .tbi index, and repeated example IDs."""
    guard = PathGuard([tmp_path])
    single = LibraryExamplesParams(
        download=True, example_ids=("phase3-chrmt-vcf",), mygenomes_library=tmp_path
    )

    # 1. Empty library: both sum VCF (206,142) + .tbi (119).
    empty_plan = public_download_plan(single, guard)["download_bytes"]
    empty_est = estimate_downloads(single, guard, set(), installer=True)
    assert empty_plan == empty_est == 206_142 + 119

    # 2. Repeated example ID: deduplicated in both /downloads and /estimate.
    repeated = LibraryExamplesParams(
        download=True,
        example_ids=("phase3-chrmt-vcf", "phase3-chrmt-vcf"),
        mygenomes_library=tmp_path,
    )
    rep_plan = public_download_plan(repeated, guard)["download_bytes"]
    rep_est = estimate_downloads(repeated, guard, set(), installer=True)
    assert rep_plan == rep_est == 206_142 + 119

    # 3. Existing VCF with missing .tbi: both count only the missing .tbi (119).
    example_dir = tmp_path / COLLECTION_DIR / "phase3-chrmt-vcf"
    example_dir.mkdir(parents=True)
    (
        example_dir / "ALL.chrMT.phase3_callmom-v0_4.20130502.genotypes.vcf.gz"
    ).write_bytes(b"vcf")
    partial_plan = public_download_plan(single, guard)["download_bytes"]
    partial_est = estimate_downloads(single, guard, set(), installer=True)
    assert partial_plan == partial_est == 119

    # With force=True, both count both files again.
    forced = LibraryExamplesParams(
        download=True,
        example_ids=("phase3-chrmt-vcf",),
        mygenomes_library=tmp_path,
        force=True,
    )
    assert (
        public_download_plan(forced, guard)["download_bytes"]
        == estimate_downloads(forced, guard, set(), installer=True)
        == 206_142 + 119
    )
    assert not blocked_network


def test_health_pgs_calibration_download_size_is_known_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    blocked_network: list[tuple[object, ...]],
) -> None:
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
    assert not blocked_network


def test_analysis_transfer_size_rejects_sum_above_max_safe_int(
    tmp_path: Path,
) -> None:
    vcf = tmp_path / "sample.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")
    params = HealthPgsParams(
        input=vcf,
        scoring_file=vcf,
        build="GRCh38",
        ref=tmp_path,
        outdir=tmp_path,
    )
    files = [
        ("https://example.invalid/a.npz", tmp_path / "a.npz"),
        ("https://example.invalid/b.npz", tmp_path / "b.npz"),
    ]
    huge = {
        "https://example.invalid/a.npz": MAX_SAFE_INT,
        "https://example.invalid/b.npz": 1,
    }
    assert analysis_transfer_size(params, files, huge) is None


def test_library_list_reports_pinned_remote_bytes_offline(
    tmp_path: Path, blocked_network: list[tuple[object, ...]]
) -> None:
    result = api.ref.list(RefListParams(ref=tmp_path))
    assert result.details is not None
    genomes = result.details["genomes"]
    assert isinstance(genomes, list)
    by_url = {g["url"]: g["remote_bytes"] for g in genomes}
    hg38_url = "https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-genomes-1/hg38.fa.gz"
    assert by_url[hg38_url] == 986_299_547

    # Local .remote-sizes.json cache overrides pinned size when present.
    cache = tmp_path / CACHE_FILE
    cache.write_text(
        json.dumps({hg38_url: {"bytes": 111_222, "fetched_at": 1}}),
        encoding="utf-8",
    )
    cached = api.ref.list(RefListParams(ref=tmp_path))
    assert cached.details is not None
    cached_genomes = cached.details["genomes"]
    assert isinstance(cached_genomes, list)
    cached_by_url = {g["url"]: g["remote_bytes"] for g in cached_genomes}
    assert cached_by_url[hg38_url] == 111_222
    assert not blocked_network
