"""Inferred annotation resources require consent before the worker opens them."""

import hashlib
import json
from pathlib import Path

import pytest

from tests.consent_disclosure import record_consent_access
from tests.consent_worker import read_worker_access, recorded_worker
from tests.htslib_helpers import needs_tools, write_build_vcf, write_fasta
from tests.server_helpers import _serve
from tests.test_online_only_files import _CLOUD_REPARSE_TAG, _patch_cloud_stats
from wgsextract_cli.core import gnomad_sv
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE
from wgsextract_cli.core.utils import run_command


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
def test_vcf_annotate_discloses_inferred_table_and_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    annotation_job: tuple[Path, dict[str, str]],
    approve: bool,
) -> None:
    table, params = annotation_job
    index = Path(f"{table}.tbi")
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker(trace, online_only=[table, index])
    _patch_cloud_stats(
        monkeypatch,
        {
            path.stat().st_ino: (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for path in (table, index)
        },
    )
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        route = "/ops/vcf/annotate?wait=30"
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
def test_vcf_annotate_refuses_a_table_dependency_that_goes_online_only_after_admission(
    tmp_path: Path,
    annotation_job: tuple[Path, dict[str, str]],
    sidecar: bool,
) -> None:
    table, params = annotation_job
    path = Path(f"{table}.tbi") if sidecar else table
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker(trace, online_only=[path])
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        status, done = client.request("POST", "/ops/vcf/annotate?wait=30", params)
        assert status == 200 and done["status"] == "failed", done
        assert path.name in done["result"]["error"]["message"]
    read_worker_access(trace).assert_disclosed()


@needs_tools("samtools", "bcftools", "bgzip", "tabix")
@pytest.mark.parametrize(
    "large_folder", [False, True], ids=["within-budget", "over-budget"]
)
def test_vcf_annotate_bounds_the_recursive_table_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    annotation_job: tuple[Path, dict[str, str]],
    large_folder: bool,
) -> None:
    table, params = annotation_job
    nested = table.parent / "microarray" / "nested"
    nested.mkdir(parents=True)
    hidden = table.rename(nested / table.name)
    if large_folder:
        for number in range(260):
            (nested / f"unrelated-{number}").touch()
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker(trace, online_only=[hidden])
    _patch_cloud_stats(
        monkeypatch,
        {hidden.stat().st_ino: (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        status, response = client.request("POST", "/ops/vcf/annotate?wait=30", params)
        if large_folder:
            # Admission didn't complete its bounded search. The worker can
            # locate the table, but must still refuse before reading it.
            assert status == 200 and response["status"] == "failed", response
            assert hidden.name in response["result"]["error"]["message"]
            read_worker_access(trace).assert_disclosed()
        else:
            assert status == 409, response
            assert response["online_only"]["files"] == [hidden.name]
            assert not trace.exists()


@needs_tools("bcftools", "bgzip", "tabix")
@pytest.mark.parametrize("short_name", [False, True], ids=["appended-csi", "short-csi"])
def test_vcf_sv_freq_discloses_inferred_gnomad_sv_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, short_name: bool
) -> None:
    library = tmp_path / "library"
    catalogue = gnomad_sv.CATALOGUES["sr", "hg38"]
    table = gnomad_sv.folder(str(library)) / catalogue.table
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
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker(trace, online_only=[index])
    _patch_cloud_stats(
        monkeypatch, {index.stat().st_ino: (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)}
    )
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        route = "/ops/vcf/sv-freq?wait=30"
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
@pytest.mark.parametrize("op", ["vcf/revel", "vcf/chain-annotate"])
def test_annotation_workers_refuse_new_online_only_library_tracks(
    tmp_path: Path, annotation_job: tuple[Path, dict[str, str]], op: str
) -> None:
    table, params = annotation_job
    revel = table.with_name("revel_hg38.tsv.gz")
    table.rename(revel)
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker(trace, online_only=[revel])
    if op == "vcf/chain-annotate":
        params["annotations"] = "revel"
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        status, done = client.request("POST", f"/ops/{op}?wait=30", params)
        assert status == 200 and done["status"] == "failed", done
        assert revel.name in done["result"]["error"]["message"]
    read_worker_access(trace).assert_disclosed()
