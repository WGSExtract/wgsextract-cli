"""The comprehensive analysis journal must not open undisclosed dataset inputs."""

from pathlib import Path

import pytest

from tests.consent_disclosure import record_consent_access
from tests.consent_worker import read_worker_access, recorded_worker
from tests.htslib_helpers import bgzip_index, needs_htslib, write_build_vcf, write_fasta
from tests.server_helpers import _serve
from tests.test_online_only_files import (
    _CLOUD_REPARSE_TAG,
    _cloud_stat_key,
    _patch_cloud_stats,
)
from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE
from wgsextract_cli.core.utils import run_command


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
    worker = recorded_worker(trace, online_only=paths)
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
    worker = recorded_worker(trace, online_only=[path])
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        status, done = client.request(
            "POST", "/ops/analyze/comprehensive?wait=30", params
        )
        assert status == 200, done
        read_worker_access(trace).assert_disclosed()
        assert done["status"] == "failed", done
        assert path.name in done["result"]["error"]["message"]
