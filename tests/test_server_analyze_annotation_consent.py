"""The comprehensive analysis journal must not open undisclosed dataset inputs."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.consent_disclosure import record_consent_access
from tests.consent_worker import read_worker_access
from tests.htslib_helpers import bgzip_index, needs_htslib, write_build_vcf, write_fasta
from tests.server_fast_runtime import (
    install_fast_server_workers,
    recorded_worker_command,
)
from tests.server_helpers import _serve
from tests.test_online_only_files import (
    _CLOUD_REPARSE_TAG,
    _cloud_stat_key,
    _patch_cloud_stats,
)
from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE
from wgsextract_cli.core.ref_library.download_manifest import (
    manifest_path,
    stage_derived_manifest,
)
from wgsextract_cli.core.utils import run_command


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    install_fast_server_workers(monkeypatch)
    yield


@pytest.fixture
def analyze_annotations(tmp_path: Path) -> tuple[dict[str, object], tuple[Path, ...]]:
    library = tmp_path / "library"
    write_fasta(library / "genomes" / "hg38.fa", {"1": "A" * 50})
    tracks = tuple(
        Path(bgzip_index(write_build_vcf(library / f"{track}_hg38.vcf")))
        for track in ("clinvar", "gnomad")
    )
    # The short CSI name is also an HTSlib candidate. A dry run just checks access.
    run_command(["tabix", "-C", "-p", "vcf", str(tracks[1])])
    index = Path(f"{tracks[1]}.csi").rename(tracks[1].with_suffix(".csi"))
    Path(f"{tracks[1]}.tbi").unlink()
    sample = write_build_vcf(tmp_path / "sample_sv.vcf")
    return {
        "vcf_inputs": [str(sample)],
        "ref": str(library),
        "outdir": str(tmp_path / "out"),
        "dry_run": True,
    }, (*tracks, index)


@needs_htslib
def test_analyze_comprehensive_discloses_inferred_tracks_and_indexes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    analyze_annotations: tuple[dict[str, object], tuple[Path, ...]],
) -> None:
    params, paths = analyze_annotations
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=paths)
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(path.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for path in paths
        },
    )
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        route = "/ops/analyze/comprehensive?wait=30"
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        assert status == 409, refused
        access.assert_disclosed(urls=[f"{client.url}{route}"])
        review = refused["online_only"]
        assert set(review["files"]) == {path.name for path in paths}
        assert not trace.exists()
        status, done = client.request(
            "POST",
            f"{route}&allow_online_only=1&online_only_digest={review['digest']}",
            params,
        )
        assert status == 200 and done["status"] == "succeeded", done
        read_worker_access(trace).assert_disclosed(paths=paths)


@pytest.fixture
def analyze_cadd(tmp_path: Path) -> tuple[dict[str, object], tuple[Path, ...]]:
    library = tmp_path / "library"
    write_fasta(library / "genomes" / "hg38.fa", {"1": "A" * 50})
    tracks = []
    for track, alt, score in (("cadd", "G", 24), ("cadd_indel", "AT", 31)):
        source = library / f"{track}_hg38.tsv"
        source.write_text(
            f"#Chrom\tPos\tRef\tAlt\tRawScore\tPHRED\n1\t2\tA\t{alt}\t1\t{score}\n",
            encoding="utf-8",
        )
        run_command(["bgzip", str(source)])
        table = source.with_suffix(".tsv.gz")
        run_command(["tabix", "-s", "1", "-b", "2", "-e", "2", str(table)])
        tracks.append(table)
    snv_index = Path(f"{tracks[0]}.tbi")
    stage_derived_manifest(snv_index, [], None)
    sample = tmp_path / "sample.vcf"
    sample.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=50,assembly=GRCh38>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t2\t.\tA\tG\t.\tPASS\t.\n"
        "1\t2\t.\tA\tAT\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    return {
        "vcf_inputs": [str(sample)],
        "ref": str(library),
        "outdir": str(tmp_path / "out"),
    }, (tracks[1], manifest_path(snv_index))


@needs_htslib
def test_analyze_comprehensive_discloses_cadd_indels_and_verification_receipts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    analyze_cadd: tuple[dict[str, object], tuple[Path, ...]],
) -> None:
    params, paths = analyze_cadd
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=paths)
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(path.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for path in paths
        },
    )
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        route = "/ops/analyze/comprehensive?wait=30"
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        assert status == 409, refused
        access.assert_disclosed(urls=[f"{client.url}{route}"])
        review = refused["online_only"]
        assert set(review["files"]) == {path.name for path in paths}
        assert not trace.exists()
        status, done = client.request(
            "POST",
            f"{route}&allow_online_only=1&online_only_digest={review['digest']}",
            params,
        )
        assert status == 200 and done["status"] == "succeeded", done
        access = read_worker_access(trace)
        access.assert_disclosed(paths=paths)
        assert paths[0].resolve() in access.opened_paths
        annotated = tmp_path / "out/work_snp-indel_sample/chain_annotated.vcf.gz"
        result = run_command(
            ["bcftools", "query", "-f", "%ALT:%CADD_PHRED\n", str(annotated)],
            capture_output=True,
        )
        assert sorted(result.stdout.splitlines()) == ["AT:31", "G:24"]


@needs_htslib
def test_analyze_comprehensive_guards_cadd_indels_before_dispatch(
    tmp_path: Path,
    analyze_cadd: tuple[dict[str, object], tuple[Path, ...]],
) -> None:
    params, (indel, _) = analyze_cadd
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=[indel])
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        status, done = client.request(
            "POST", "/ops/analyze/comprehensive?wait=30", params
        )
        assert status == 200 and done["status"] == "failed", done
        assert indel.name in done["result"]["error"]["message"]
    read_worker_access(trace).assert_disclosed()


@needs_htslib
@pytest.mark.parametrize("dependency", [0, 1, 2], ids=["clinvar", "gnomad", "index"])
def test_analyze_comprehensive_checks_dataset_access_before_fingerprinting(
    tmp_path: Path,
    analyze_annotations: tuple[dict[str, object], tuple[Path, ...]],
    dependency: int,
) -> None:
    params, paths = analyze_annotations
    params["dry_run"] = False
    path = paths[dependency]
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=[path])
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        status, done = client.request(
            "POST", "/ops/analyze/comprehensive?wait=30", params
        )
        assert status == 200, done
        read_worker_access(trace).assert_disclosed()
        assert done["status"] == "failed", done
        assert path.name in done["result"]["error"]["message"]
