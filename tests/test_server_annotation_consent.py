"""Inferred annotation resources require consent before the worker opens them."""

import errno
import hashlib
import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.consent_disclosure import record_consent_access
from tests.consent_worker import read_worker_access
from tests.htslib_helpers import needs_tools, write_build_vcf, write_fasta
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
from wgsextract_cli.core import gnomad_sv
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE
from wgsextract_cli.core.ref_library.assets import ReferenceProbe
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.server.online_only_approval import online_only_digest


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    install_fast_server_workers(monkeypatch)
    yield


@pytest.fixture
def annotation_job(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    library = tmp_path / "library"
    genomes = library / "genomes"
    genomes.mkdir(parents=True)
    write_fasta(genomes / "hg38.fa", {"chr1": "A" * 50})
    with get_config_path().open("a", encoding="utf-8") as config:
        config.write(f"reference_library = {json.dumps(str(library))}\n")
    reload_settings()
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tA\tG\t50\tPASS\t.\n",
        encoding="utf-8",
    )
    source = library / "All_SNPs_hg38_ref.tab"
    source.write_text("#CHROM\tPOS\tID\nchr1\t10\trsFixture\n", encoding="utf-8")
    run_command(["bgzip", str(source)])
    table = source.with_suffix(".tab.gz")
    run_command(["tabix", "-s", "1", "-b", "2", "-e", "2", str(table)])
    return table, {"vcf_input": str(vcf), "outdir": str(tmp_path / "out")}


@needs_tools("samtools", "bcftools", "bgzip", "tabix")
@pytest.mark.parametrize("approve", [False, True], ids=["no-consent", "exact-consent"])
def test_annotate_custom_discloses_inferred_table_and_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    annotation_job: tuple[Path, dict[str, str]],
    approve: bool,
) -> None:
    table, params = annotation_job
    index = Path(f"{table}.tbi")
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=[table, index])
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(path.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for path in (table, index)
        },
    )
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        route = "/ops/annotate/custom?wait=30"
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        assert status == 409, refused
        access.assert_disclosed(urls=[f"{client.url}{route}"])
        assert refused["error"]["code"] == "file_online_only"
        review = refused["online_only"]
        disclosed = {table.parent / name for name in review["files"]}
        assert disclosed == {table, index}
        assert not trace.exists()
        if approve:
            status, done = client.request(
                "POST",
                f"{route}&allow_online_only=1&online_only_digest={review['digest']}",
                params,
            )
            assert status == 200 and done["status"] == "succeeded", done
            observed = read_worker_access(trace)
            observed.assert_disclosed(paths=disclosed)
            assert table.resolve() in observed.opened_paths
            out_vcf = Path(params["outdir"], "annotated.vcf.gz")
            assert (
                run_command(
                    ["bcftools", "query", "-f", "%ID\n", str(out_vcf)],
                    capture_output=True,
                ).stdout
                == "rsFixture\n"
            )


@needs_tools("samtools", "bcftools", "bgzip", "tabix")
@pytest.mark.parametrize("sidecar", [False, True], ids=["table", "index"])
def test_annotate_custom_refuses_a_table_dependency_that_goes_online_only_after_admission(
    tmp_path: Path,
    annotation_job: tuple[Path, dict[str, str]],
    sidecar: bool,
) -> None:
    table, params = annotation_job
    path = Path(f"{table}.tbi") if sidecar else table
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=[path])
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        status, done = client.request("POST", "/ops/annotate/custom?wait=30", params)
        assert status == 200 and done["status"] == "failed", done
        assert path.name in done["result"]["error"]["message"]
    read_worker_access(trace).assert_disclosed()


@needs_tools("samtools", "bcftools", "bgzip", "tabix")
@pytest.mark.parametrize(
    ("large_folder", "online_only_index"),
    [(False, False), (True, False), (True, True)],
    ids=["within-budget", "over-budget", "over-budget-local-table"],
)
def test_annotate_custom_discloses_and_reads_tables_in_large_library_folders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    annotation_job: tuple[Path, dict[str, str]],
    large_folder: bool,
    online_only_index: bool,
) -> None:
    table, params = annotation_job
    nested = table.parent / "microarray" / "nested"
    nested.mkdir(parents=True)
    hidden = table.rename(nested / table.name)
    index = Path(f"{table}.tbi").rename(nested / f"{table.name}.tbi")
    if large_folder:
        for number in range(ReferenceProbe().max_entries + 4):
            (nested / f"unrelated-{number}").touch()
    dependency = index if online_only_index else hidden
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=[dependency])
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(dependency.stat()): (
                FILE_ATTRIBUTE_OFFLINE,
                _CLOUD_REPARSE_TAG,
            )
        },
    )
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        route = "/ops/annotate/custom?wait=30"
        status, response = client.request("POST", route, params)
        assert status == 409, response
        assert response["error"]["code"] == "file_online_only"
        assert not trace.exists()
        review = response["online_only"]
        assert review["files"] == [dependency.name]
        assert not review["references"]
        status, done = client.request(
            "POST",
            f"{route}&allow_online_only=1&online_only_digest={review['digest']}",
            params,
        )
        assert status == 200 and done["status"] == "succeeded", done
        access = read_worker_access(trace)
        access.assert_disclosed(paths=[dependency])


@needs_tools("samtools", "bcftools", "bgzip", "tabix")
@pytest.mark.parametrize(
    "online_only_folder", [False, True], ids=["unlistable", "online-only"]
)
def test_annotate_custom_reports_folders_that_cannot_be_listed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    annotation_job: tuple[Path, dict[str, str]],
    online_only_folder: bool,
) -> None:
    table, params = annotation_job
    nested = table.parent / "microarray" / "nested"
    nested.mkdir(parents=True)
    hidden = table.rename(nested / table.name)
    Path(f"{table}.tbi").rename(nested / f"{table.name}.tbi")
    scandir = os.scandir

    def inaccessible_folder(path="."):
        if not isinstance(path, int) and Path(os.fsdecode(path)) == nested:
            # With materialization disabled, macOS can refuse an online-only listing.
            code = errno.EDEADLK if online_only_folder else errno.EACCES
            raise OSError(code, os.strerror(code), path)
        return scandir(path)

    monkeypatch.setattr(os, "scandir", inaccessible_folder)
    trace = tmp_path / "consent-access.json"
    # The worker can list this folder, but its hidden table requires its own consent.
    worker_online_only = [hidden] if online_only_folder else []
    worker = recorded_worker_command(trace, online_only=worker_online_only)
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        route = "/ops/annotate/custom?wait=30"
        status, refused = client.request("POST", route, params)
        assert status == 409, refused
        assert refused["error"]["code"] == "reference_unconfirmed"
        assert "ann_vcf" in refused["error"]["message"]
        assert not trace.exists()
        review = refused["online_only"]
        assert review["references"] == [nested.name]
        assert not review["files"]
        status, done = client.request(
            "POST",
            f"{route}&allow_online_only=1&online_only_digest={review['digest']}",
            params,
        )
        if online_only_folder:
            assert status == 200 and done["status"] == "failed", done
            assert hidden.name in done["result"]["error"]["message"]
        else:
            assert status == 200 and done["status"] == "succeeded", done
        read_worker_access(trace).assert_disclosed()


@needs_tools("bcftools", "bgzip", "tabix")
@pytest.mark.parametrize("short_name", [False, True], ids=["appended-csi", "short-csi"])
@pytest.mark.parametrize("location", ["library", "explicit", "configured"])
def test_annotate_gnomad_sv_discloses_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, short_name: bool, location: str
) -> None:
    library = tmp_path / "library"
    library.mkdir()
    catalogue = gnomad_sv.CATALOGUES["sr", "hg38"]
    table = (
        gnomad_sv.folder(str(library)) / catalogue.table
        if location == "library"
        else tmp_path / "override" / "gnomad.tsv.gz"
    )
    table.parent.mkdir(parents=True)
    source = table.with_suffix("")
    source.write_text(
        "##source=gnomAD-SV\n##build=hg38\n"
        + "\t".join(gnomad_sv.TABLE_COLUMNS)
        + "\nchr1\t10\t20\tDEL\t10\t0.01\t0.02\tsv1\n",
        encoding="utf-8",
    )
    run_command(["bgzip", str(source)])
    # The canonical TBI still exists, as required by the install receipt check.
    tabix = ["tabix", "-s", "1", "-b", "2", "-e", "3", str(table)]
    run_command(tabix)
    run_command(["tabix", "-C", *tabix[1:]])
    index = Path(f"{table}.csi")
    if short_name:
        index = index.rename(table.with_suffix(".csi"))
    gnomad_sv.receipt_path(table).write_text(
        json.dumps(
            {
                "sources": [part.sha256 for part in catalogue.files],
                "sha256": hashlib.sha256(table.read_bytes()).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    sample = write_build_vcf(tmp_path / "sample.vcf")
    params = {
        "vcf_input": str(sample),
        "ref": str(library),
        "outdir": str(tmp_path / "out"),
    }
    if location == "explicit":
        params["gnomad_sv_file"] = str(table)
    elif location == "configured":
        with get_config_path().open("a", encoding="utf-8") as config:
            config.write(f"gnomad_lr_sv_path = {json.dumps(str(table))}\n")
        reload_settings()
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=[index])
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(index.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        route = "/ops/annotate/gnomad-sv?wait=30"
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        assert status == 409, refused
        access.assert_disclosed(urls=[f"{client.url}{route}"])
        assert refused["error"]["code"] == "file_online_only"
        review = refused["online_only"]
        assert review["files"] == [index.name]
        assert not trace.exists()
        status, done = client.request(
            "POST",
            f"{route}&allow_online_only=1&online_only_digest={review['digest']}",
            params,
        )
        assert status == 200 and done["status"] == "succeeded", done
        read_worker_access(trace).assert_disclosed(paths=[index])


@needs_tools("samtools", "bcftools", "bgzip", "tabix")
@pytest.mark.parametrize("op", ["annotate/revel", "annotate/chain"])
def test_annotation_workers_refuse_new_online_only_library_tracks(
    tmp_path: Path, annotation_job: tuple[Path, dict[str, str]], op: str
) -> None:
    table, params = annotation_job
    revel = table.with_name("revel_hg38.tsv.gz")
    table.rename(revel)
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=[revel])
    if op == "annotate/chain":
        params["annotations"] = "revel"
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        status, done = client.request("POST", f"/ops/{op}?wait=30", params)
        assert status == 200 and done["status"] == "failed", done
        assert revel.name in done["result"]["error"]["message"]
    read_worker_access(trace).assert_disclosed()


@needs_tools("samtools", "bcftools", "bgzip", "tabix")
def test_annotate_custom_discloses_the_table_selected_from_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    annotation_job: tuple[Path, dict[str, str]],
) -> None:
    hg38, params = annotation_job
    params["ref"] = str(hg38.parent / "genomes" / "hg38.fa")
    Path(params["vcf_input"]).write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t249000000\t.\tA\tG\t50\tPASS\t.\n",
        encoding="utf-8",
    )
    source = hg38.with_name("All_SNPs_hg19_ref.tab")
    source.write_text("#CHROM\tPOS\tID\nchr1\t249000000\trsHG19\n", encoding="utf-8")
    run_command(["bgzip", str(source)])
    hg19 = source.with_suffix(".tab.gz")
    run_command(["tabix", "-s", "1", "-b", "2", "-e", "2", str(hg19)])
    dependencies = (hg19, Path(f"{hg19}.tbi"))
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=dependencies)
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(path.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for path in dependencies
        },
    )
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        route = "/ops/annotate/custom?wait=30"
        status, refused = client.request("POST", route, params)
        assert status == 409, refused
        assert not trace.exists()
        review = refused["online_only"]
        assert set(review["files"]) == {path.name for path in dependencies}
        status, done = client.request(
            "POST",
            f"{route}&allow_online_only=1&online_only_digest={review['digest']}",
            params,
        )
        assert status == 200 and done["status"] == "succeeded", done
        read_worker_access(trace).assert_disclosed(paths=dependencies)
        out_vcf = Path(params["outdir"], "annotated.vcf.gz")
        assert (
            run_command(
                ["bcftools", "query", "-f", "%ID\n", str(out_vcf)], capture_output=True
            ).stdout
            == "rsHG19\n"
        )


@needs_tools("samtools", "bcftools", "bgzip", "tabix")
def test_2552_annotate_chain_rejects_parent_path_before_disclosure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    annotation_job: tuple[Path, dict[str, str]],
) -> None:
    table, params = annotation_job
    library = table.parent
    track = table.rename(library / "revel_hg38.tsv.gz")
    index = Path(f"{table}.tbi").rename(Path(f"{track}.tbi"))
    params.update(annotations="revel", ref=str(library), dry_run=True)
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=[track, index])
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(path.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for path in (track, index)
        },
    )
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        route = "/ops/annotate/chain?wait=30"
        status, refused = client.request("POST", route, params)
        assert status == 409, refused
        review = refused["online_only"]
        assert review["digest"] == online_only_digest([track, index])
        approved_route = (
            f"{route}&allow_online_only=1&online_only_digest={review['digest']}"
        )
        alternate = {**params, "ref": str(library / "genomes" / "..")}
        status, invalid = client.request("POST", approved_route, alternate)
        assert (status, invalid.get("error", {}).get("code")) == (400, "usage")
        assert invalid["error"]["message"] == "'ref' must not contain a '..' component."
        assert not trace.exists()
        status, done = client.request("POST", approved_route, params)
        assert status == 200 and done["status"] == "succeeded", done
        read_worker_access(trace).assert_disclosed(paths=[track, index])
