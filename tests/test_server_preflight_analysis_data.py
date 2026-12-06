"""Operation-specific FASTA and support-data checks through HTTP preflight."""

import json
import sys
import time
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from tests.htslib_helpers import needs_htslib, needs_tools, sam_to_bam, write_fasta
from tests.server_helpers import _serve
from wgsextract_cli.core import haplogrep_trees
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.ref_library.remote_sizes import CACHE_FILE
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.server.job_record import Job, save_record


@needs_tools("samtools")
def test_2110_batch_preflight_does_not_require_a_fasta_for_bam_coverage_or_y(
    tmp_path: Path,
) -> None:
    bam = tmp_path / "reads.bam"
    sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:1\tLN:1000",
            "read\t0\t1\t20\t60\t4M\t*\t0\t0\tAAAA\tIIII",
        ],
        bam,
    )
    run_command(["samtools", "index", bam])
    with _serve(tmp_path, [tmp_path]) as client:
        for op, requires_fasta in (
            ("info/coverage-sample", False),
            ("lineage/y-haplogroup", False),
            ("lineage/mt-haplogroup", True),
            ("qc/ancestry", True),
        ):
            status, body = client.request(
                "POST", "/estimate", {"op": op, "params": {"input": str(bam)}}
            )
            assert status == 200
            assert (
                "reference_unconfirmed" in {r["code"] for r in body["diagnostics"]}
            ) is requires_fasta


@needs_htslib
def test_2110_preflight_identifies_missing_batch_assets_without_installing_them(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    config = get_config_path()
    config.write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls = tmp_path / "calls.vcf"
    calls.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=248956422,assembly=GRCh38>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t2\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    with _serve(tmp_path, [tmp_path], network="off") as client:
        for op, name in (
            ("lineage/mt-haplogroup", "Haplogrep tree"),
            ("lineage/y-haplogroup", "Yleaf"),
            ("microarray", "hg38ToHg19.over.chain.gz"),
        ):
            status, body = client.request(
                "POST",
                "/estimate",
                {"op": op, "params": {"input": str(calls), "network": "off"}},
            )
            assert status == 200 and not body["ready"]
            errors = {r["code"]: r["message"] for r in body["diagnostics"]}
            assert name in errors["analysis_data_missing"]
        assert not list(library.iterdir())
        tree = haplogrep_trees.DEFAULT_TREE.split("@", 1)[0]
        source = haplogrep_trees.MANIFEST["trees"][tree]["url"]
        (library / CACHE_FILE).write_text(
            json.dumps({source: {"bytes": 9182, "fetched_at": time.time()}}),
            encoding="utf-8",
        )
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "lineage/mt-haplogroup",
                "params": {"input": str(calls), "network": "full", "download": True},
            },
        )
        assert status == 200 and not body["ready"]
        assert (
            body["download_bytes"] == 9182 and "download_bytes" not in body["unknown"]
        )
        assert body["params"]["network"] == "off"
        assert list(library.iterdir()) == [library / CACHE_FILE]

        selected = tmp_path / "other-reference"
        selected.mkdir()
        (selected / CACHE_FILE).write_text(
            json.dumps({source: {"bytes": 14520, "fetched_at": time.time()}}),
            encoding="utf-8",
        )
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "lineage/mt-haplogroup",
                "params": {"input": str(calls), "ref": str(selected)},
            },
        )
        assert status == 200 and body["download_bytes"] == 14520
        assert client.request("GET", "/jobs")[1]["jobs"] == []


@needs_tools("samtools")
def test_2110_mt_preflight_accepts_a_mitochondrial_fasta_for_a_whole_genome_bam(
    tmp_path: Path,
) -> None:
    bam = tmp_path / "whole.bam"
    sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:1\tLN:1000",
            "@SQ\tSN:MT\tLN:16569",
            "read\t0\tMT\t20\t60\t4M\t*\t0\t0\tAAAA\tIIII",
        ],
        bam,
    )
    run_command(["samtools", "index", bam])
    mito = write_fasta(tmp_path / "mito.fa", {"MT": "A" * 16569})
    with _serve(tmp_path, [tmp_path]) as client:
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "lineage/mt-haplogroup",
                "params": {"input": str(bam), "ref": str(mito)},
            },
        )
        assert status == 200
        assert not {"reference_unconfirmed", "reference_mismatch"} & {
            row["code"] for row in body["diagnostics"]
        }


@needs_htslib
def test_2110_a_y_vcf_rejects_a_disjoint_fasta_and_accepts_a_contig_alias(
    tmp_path: Path,
) -> None:
    calls = tmp_path / "y.vcf"
    calls.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=Y,length=300>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nY\t2\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    write_fasta(tmp_path / "mito.fa", {"MT": "A" * 300})
    with _serve(tmp_path, [tmp_path]) as client:

        def diagnostics() -> set[str]:
            status, body = client.request(
                "POST",
                "/estimate",
                {"op": "lineage/y-haplogroup", "params": {"input": str(calls)}},
            )
            assert status == 200
            return {row["code"] for row in body["diagnostics"]}

        assert "reference_unconfirmed" in diagnostics()
        write_fasta(tmp_path / "paternal.fa", {"chrY": "A" * 300})
        assert not {"reference_unconfirmed", "reference_mismatch"} & diagnostics()


@needs_htslib
def test_2177_first_run_pgs_preflight_review_and_consented_launch(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls = tmp_path / "sample.vcf"
    calls.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=249250621,assembly=GRCh37>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t2\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    outdir = tmp_path / "out"
    outdir.mkdir()
    worker = [
        sys.executable,
        "-c",
        'import sys; sys.stdin.readline(); print(\'{"event":"result","result":{"status":"ok"}}\')',
    ]
    params = {
        "input": str(calls),
        "outdir": str(outdir),
        "build": "GRCh37",
        "trait": "height",
    }
    with _serve(tmp_path, [tmp_path], worker_command=worker) as client:
        status, preflight = client.request(
            "POST", "/estimate", {"op": "score/pgs", "params": params}
        )
        assert status == 200 and not preflight["ready"]
        missing = next(
            d for d in preflight["diagnostics"] if d["code"] == "analysis_data_missing"
        )
        assert missing["download"] == {
            "kind": "analysis",
            "id": "score/pgs",
            "label": "Polygenic score data",
        }

        status, plan = client.request(
            "POST",
            "/downloads",
            {"kind": "analysis", "id": "score/pgs", "options": params},
        )
        assert status == 200 and plan["kind"] == "public-download"
        assert set(plan["origins"]) == {
            "https://www.pgscatalog.org",
            "https://ftp.ebi.ac.uk",
        }
        assert set(plan["files"]) == {"PGS000297.json", "PGS000297_GRCh37.txt.gz"}
        assert plan["licences"]
        assert not (outdir / "pgs_catalog").exists()

        # Wrong plan is rejected.
        assert (
            client.request(
                "POST",
                "/downloads",
                {
                    "kind": "analysis",
                    "id": "score/pgs",
                    "options": params,
                    "plan": "0" * 64,
                    "network": "full",
                    "allow_large_download": False,
                },
                headers={"X-WGSE-Job-ID": str(uuid4())},
            )[0]
            == 409
        )

        # Approved launch runs directly without a failed job first.
        job_id = str(uuid4())
        origin = {"surface": "tools", "people": ["Fixture"]}
        status, launched = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "score/pgs",
                "options": params,
                "plan": plan["plan"],
                "network": "full",
                "allow_large_download": False,
            },
            headers={
                "X-WGSE-Job-ID": job_id,
                "X-WGSE-Origin": quote(json.dumps(origin)),
            },
        )
        assert status == 202 and launched["id"] == job_id
        _, full = client.request("GET", f"/jobs/{job_id}?wait=10&full=1")
        assert full["status"] == "succeeded"
        assert full["params"]["download"] is True
        assert full["params"]["network"] == "full"
        assert full["origin"] == {"surface": "tools"}

    # Offline listener policy refuses consented download launch.
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        status, plan = client.request(
            "POST",
            "/downloads",
            {"kind": "analysis", "id": "score/pgs", "options": params},
        )
        assert status == 200
        status, refused = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "score/pgs",
                "options": params,
                "plan": plan["plan"],
                "network": "full",
                "allow_large_download": False,
            },
            headers={"X-WGSE-Job-ID": str(uuid4())},
        )
        assert (status, refused["error"]["code"]) == (403, "download_network_blocked")


@needs_htslib
def test_2202_preflight_and_review_cover_lineage_microarray_and_annotations(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls = tmp_path / "calls.vcf"
    calls.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=248956422,assembly=GRCh38>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t2\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    kit = tmp_path / "kit.txt"
    kit.write_text(
        "# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t100\tAA\n", encoding="utf-8"
    )

    # Save a failed Y-haplogroup job to verify rerun review works too.
    jobs_dir = tmp_path / "state" / "jobs"
    jobs_dir.mkdir(parents=True)
    failed_y = Job(
        id="failed-y-run",
        op="lineage/y-haplogroup",
        kind="job",
        status="failed",
        params={"input": str(calls), "outdir": str(tmp_path), "network": "off"},
    )
    save_record(jobs_dir, failed_y.record())

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # Lineage, ancestry (including RAW kit), microarray, and liftover report analysis download targets.
        for op, req_params, expected_id in (
            ("lineage/mt-haplogroup", {"input": str(calls)}, "lineage/mt-haplogroup"),
            ("lineage/y-haplogroup", {"input": str(calls)}, "lineage/y-haplogroup"),
            ("microarray", {"input": str(calls)}, "microarray"),
            ("qc/ancestry", {"input": str(kit)}, "qc/ancestry"),
            (
                "microarray/liftover",
                {"input": str(kit), "source_build": "37", "target": "38"},
                "microarray/liftover",
            ),
        ):
            status, body = client.request(
                "POST", "/estimate", {"op": op, "params": req_params}
            )
            assert status == 200 and not body["ready"], (op, body)
            missing = next(
                d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
            )
            assert missing["download"]["kind"] == "analysis"
            assert missing["download"]["id"] == expected_id

            status, plan = client.request(
                "POST",
                "/downloads",
                {"kind": "analysis", "id": expected_id, "options": req_params},
            )
            assert status == 200 and plan["kind"] == "public-download", (op, plan)
            assert plan["origins"] and plan["files"] and plan["folders"]
            assert plan["licences"]

        # Failed Y-haplogroup rerun review works via GET /jobs/<id>/rerun?download=1.
        status, rerun_plan = client.request(
            "GET", f"/jobs/{failed_y.id}/rerun?download=1"
        )
        assert status == 200 and rerun_plan["kind"] == "public-download"
        assert rerun_plan["download_bytes"] and rerun_plan["licences"]

        # Annotation tools report scoped resource download targets and review via POST /downloads.
        for op, extra, expected_resource, expected_options in (
            ("vcf/clinvar", {}, "clinvar", None),
            ("vcf/revel", {}, "revel", None),
            ("vcf/phylop", {}, "phylop", {"build": "hg38"}),
            ("vcf/spliceai", {}, "spliceai", None),
            ("vcf/gtex", {}, "gtex", None),
            ("vcf/regulatory", {}, "regulatory", None),
        ):
            status, body = client.request(
                "POST",
                "/estimate",
                {"op": op, "params": {"vcf_input": str(calls), **extra}},
            )
            assert status == 200 and not body["ready"], (op, body)
            missing = next(
                d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
            )
            assert missing["download"]["kind"] == "resource"
            assert missing["download"]["id"] == expected_resource
            assert missing["download"].get("options") == expected_options

            review_body: dict[str, object] = {
                "kind": "resource",
                "id": expected_resource,
            }
            if expected_options:
                review_body["options"] = expected_options
            status, plan = client.request("POST", "/downloads", review_body)
            assert status == 200 and plan["kind"] == "public-download", (op, plan)
            assert plan["origins"] and plan["files"] and plan["folders"]
            assert plan["licences"]

        # Explicit user-supplied annotation file skips missing public-data diagnostic.
        custom = tmp_path / "custom_clinvar.vcf.gz"
        custom.write_bytes(b"")
        status, custom_body = client.request(
            "POST",
            "/estimate",
            {
                "op": "vcf/clinvar",
                "params": {"vcf_input": str(calls), "clinvar_file": str(custom)},
            },
        )
        assert status == 200
        assert not any(
            d["code"] == "analysis_data_missing" for d in custom_body["diagnostics"]
        )

        # Unapproved analysis ops (or custom Y tree files) are refused.
        assert (
            client.request(
                "POST",
                "/downloads",
                {
                    "kind": "analysis",
                    "id": "vcf/clinvar",
                    "options": {"vcf_input": str(calls)},
                },
            )[0]
            == 409
        )
        assert not list(library.iterdir())
