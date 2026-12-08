"""Operation-specific FASTA and support-data checks through HTTP preflight."""

import hashlib
import json
import sys
import time
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import pytest

from tests.htslib_helpers import needs_htslib, needs_tools, sam_to_bam, write_fasta
from tests.server_helpers import _serve
from wgsextract_cli.core import (
    aadr_resources,
    ancestry_reference,
    gnomad_af,
    haplogrep_trees,
    pgs_reference,
    pharmgkb,
    resource_mirrors,
)
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.constants import REF_GENOME_FILENAMES
from wgsextract_cli.core.ref_library.assets import reference_dict_path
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
            ("lineage/y", False),
            ("lineage/mt", True),
            ("ancestry/admixture", True),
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
            ("lineage/mt", "Haplogrep tree"),
            ("lineage/y", "Yleaf"),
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
                "op": "lineage/mt",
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
                "op": "lineage/mt",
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
                "op": "lineage/mt",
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
    # #2291: the worker uses the only FASTA beside the input, once a library is set.
    (tmp_path / "refs").mkdir()
    with get_config_path().open("a", encoding="utf-8") as settings_file:
        settings_file.write(
            f"\nreference_library = {json.dumps(str(tmp_path / 'refs'))}\n"
        )
    reload_settings()
    mito = write_fasta(tmp_path / "mito.fa", {"MT": "A" * 300})
    with _serve(tmp_path, [tmp_path]) as client:

        def diagnostics() -> set[str]:
            status, body = client.request(
                "POST",
                "/estimate",
                {"op": "lineage/y", "params": {"input": str(calls)}},
            )
            assert status == 200
            return {row["code"] for row in body["diagnostics"]}

        assert "reference_mismatch" in diagnostics()
        mito.unlink()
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
            "POST", "/estimate", {"op": "health/pgs", "params": params}
        )
        assert status == 200 and not preflight["ready"]
        missing = next(
            d for d in preflight["diagnostics"] if d["code"] == "analysis_data_missing"
        )
        assert missing["download"] == {
            "kind": "analysis",
            "id": "health/pgs",
            "label": "Polygenic score data",
        }

        status, plan = client.request(
            "POST",
            "/downloads",
            {"kind": "analysis", "id": "health/pgs", "options": params},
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
                    "id": "health/pgs",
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
                "id": "health/pgs",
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
            {"kind": "analysis", "id": "health/pgs", "options": params},
        )
        assert status == 200
        status, refused = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "health/pgs",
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
        op="lineage/y",
        kind="job",
        status="failed",
        params={"input": str(calls), "outdir": str(tmp_path), "network": "off"},
    )
    save_record(jobs_dir, failed_y.record())

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # Lineage, ancestry (including RAW kit), microarray, and liftover report analysis download targets.
        for op, req_params, expected_id in (
            ("lineage/mt", {"input": str(calls)}, "lineage/mt"),
            ("lineage/y", {"input": str(calls)}, "lineage/y"),
            ("microarray", {"input": str(calls)}, "microarray"),
            ("ancestry/admixture", {"input": str(kit)}, "ancestry/admixture"),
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


def _write_vcf(path: Path, build: str = "GRCh38") -> Path:
    length = 248956422 if build == "GRCh38" else 249250621
    path.write_text(
        f"##fileformat=VCFv4.2\n##contig=<ID=1,length={length},assembly={build}>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t2\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    return path


@needs_htslib
def test_2224_pgs_calibration_prerequisites_follow_checksum_eligibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls = _write_vcf(tmp_path / "calls.vcf", "GRCh38")
    outdir = tmp_path / "out"
    outdir.mkdir()

    custom = tmp_path / "custom_score.txt"
    custom.write_text(
        "#genome_build=GRCh38\nchr_name\tchr_position\teffect_allele\teffect_weight\n1\t2\tG\t0.1\n",
        encoding="utf-8",
    )

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # Custom GRCh38 scoring file (not in pgs_reference.SCORES) stays runnable offline.
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "health/pgs",
                "params": {
                    "input": str(calls),
                    "outdir": str(outdir),
                    "build": "GRCh38",
                    "scoring_file": str(custom),
                },
            },
        )
        assert status == 200
        assert not any(
            d["code"] == "analysis_data_missing" for d in body["diagnostics"]
        )

        # Uncalibrated Catalog score on GRCh38 requires Catalog files only, not calibration refs.
        uncalibrated = {
            "input": str(calls),
            "outdir": str(outdir),
            "build": "GRCh38",
            "pgs_id": "PGS000001",
        }
        status, body = client.request(
            "POST", "/estimate", {"op": "health/pgs", "params": uncalibrated}
        )
        assert status == 200 and not body["ready"]
        missing = next(
            d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
        )
        assert "PGS calibration reference" not in missing["message"]
        assert "HGDP+1KG ancestry reference" not in missing["message"]
        status, plan = client.request(
            "POST",
            "/downloads",
            {"kind": "analysis", "id": "health/pgs", "options": uncalibrated},
        )
        assert status == 200
        assert set(plan["files"]) == {"PGS000001.json", "PGS000001_GRCh38.txt.gz"}

        # Calibrated curated score on GRCh38 requires Catalog + calibration + ancestry refs.
        calibrated = {
            "input": str(calls),
            "outdir": str(outdir),
            "build": "GRCh38",
            "trait": "height",
        }
        status, body = client.request(
            "POST", "/estimate", {"op": "health/pgs", "params": calibrated}
        )
        assert status == 200 and not body["ready"]
        missing = next(
            d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
        )
        assert "PGS calibration reference" in missing["message"]
        assert "HGDP+1KG ancestry reference" in missing["message"]
        status, plan = client.request(
            "POST",
            "/downloads",
            {"kind": "analysis", "id": "health/pgs", "options": calibrated},
        )
        assert status == 200
        assert {
            "PGS000297.json",
            "PGS000297_GRCh38.txt.gz",
            pgs_reference.NAME,
            ancestry_reference.NAME,
        } <= set(plan["files"])

        # Custom scoring file whose SHA-256 IS in pgs_reference.SCORES requires calibration refs.
        digest = hashlib.sha256(custom.read_bytes()).hexdigest()
        monkeypatch.setitem(pgs_reference.SCORES, digest, "PGS000297")
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "health/pgs",
                "params": {
                    "input": str(calls),
                    "outdir": str(outdir),
                    "build": "GRCh38",
                    "scoring_file": str(custom),
                },
            },
        )
        assert status == 200 and not body["ready"]
        missing = next(
            d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
        )
        assert "PGS calibration reference" in missing["message"]


@needs_htslib
def test_2224_annotation_resolution_matches_runner_extensions_builds_roots_and_overrides(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    downloads = library / "downloads"
    downloads.mkdir(parents=True)
    standalone = tmp_path / "standalone"
    standalone.mkdir()
    fasta = write_fasta(standalone / "hs38.fa", {"chr1": "ACGT" * 20})
    override_revel = tmp_path / "override_revel.tsv.gz"
    override_revel.write_bytes(b"")

    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n"
        f"revel_tsv_path = {json.dumps(str(override_revel))}\n",
        encoding="utf-8",
    )
    reload_settings()
    calls = _write_vcf(tmp_path / "calls.vcf", "GRCh38")

    # Install GERP .bigWig (runner accepts .bw and .bigWig).
    (downloads / "gerp_hg38.bigWig").write_bytes(b"")
    # Install hg19 ClinVar only and CADD indel table only — neither satisfies hg38 SNV checks.
    (downloads / "clinvar_hg19.vcf.gz").write_bytes(b"")
    (downloads / "cadd_indel_hg38.tsv.gz").write_bytes(b"")
    # Install AlphaMissense beside the standalone FASTA (beside_fasta root).
    (standalone / "alphamissense_hg38.tsv.gz").write_bytes(b"")
    # Place a decoy regulatory file beside the standalone FASTA; regulatory only checks library root.
    (standalone / "encode_screen_ccres_hg38.bed.gz").write_bytes(b"")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # GERP .bigWig satisfies vcf/gerp.
        status, body = client.request(
            "POST", "/estimate", {"op": "vcf/gerp", "params": {"vcf_input": str(calls)}}
        )
        assert status == 200
        assert not any(
            d["code"] == "analysis_data_missing" for d in body["diagnostics"]
        )

        # hg19 ClinVar does NOT satisfy hg38 vcf/clinvar.
        status, body = client.request(
            "POST",
            "/estimate",
            {"op": "vcf/clinvar", "params": {"vcf_input": str(calls)}},
        )
        assert status == 200 and any(
            d["code"] == "analysis_data_missing" for d in body["diagnostics"]
        )

        # cadd_indel_hg38.tsv.gz does NOT satisfy vcf/cadd SNV prerequisite.
        status, body = client.request(
            "POST", "/estimate", {"op": "vcf/cadd", "params": {"vcf_input": str(calls)}}
        )
        assert status == 200 and any(
            d["code"] == "analysis_data_missing" for d in body["diagnostics"]
        )
        (downloads / "cadd_hg38.tsv.gz").write_bytes(b"")
        status, body = client.request(
            "POST", "/estimate", {"op": "vcf/cadd", "params": {"vcf_input": str(calls)}}
        )
        assert status == 200 and not any(
            d["code"] == "analysis_data_missing" for d in body["diagnostics"]
        )

        # AlphaMissense beside standalone FASTA is found for both single and chain runs.
        for op, extra in (
            ("vcf/alphamissense", {}),
            ("vcf/chain-annotate", {"annotations": "alphamissense"}),
        ):
            status, body = client.request(
                "POST",
                "/estimate",
                {
                    "op": op,
                    "params": {"vcf_input": str(calls), "ref": str(fasta), **extra},
                },
            )
            assert status == 200 and not any(
                d["code"] == "analysis_data_missing" for d in body["diagnostics"]
            ), (op, body)

        # Regulatory keeps its dedicated library-root lookup (ignores beside_fasta).
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "vcf/regulatory",
                "params": {"vcf_input": str(calls), "ref": str(fasta)},
            },
        )
        assert status == 200 and any(
            d["code"] == "analysis_data_missing" for d in body["diagnostics"]
        )

        # Chain honors config.toml annotation overrides (revel_tsv_path).
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "vcf/chain-annotate",
                "params": {"vcf_input": str(calls), "annotations": "revel"},
            },
        )
        assert status == 200 and not any(
            d["code"] == "analysis_data_missing" for d in body["diagnostics"]
        )


@needs_htslib
def test_2224_resource_download_carries_guarded_explicit_library_destination(
    tmp_path: Path,
) -> None:
    allowed = tmp_path / "allowed"
    default_lib = allowed / "default-lib"
    custom_lib = allowed / "custom-lib"
    outside_lib = tmp_path / "outside-lib"
    for folder in (default_lib, custom_lib, outside_lib):
        folder.mkdir(parents=True)
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(default_lib))}\n", encoding="utf-8"
    )
    reload_settings()
    calls = _write_vcf(allowed / "calls.vcf", "GRCh38")
    worker = [
        sys.executable,
        "-c",
        'import sys; sys.stdin.readline(); print(\'{"event":"result","result":{"status":"ok"}}\')',
    ]

    with _serve(tmp_path, [allowed], worker_command=worker) as client:
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "vcf/clinvar",
                "params": {"vcf_input": str(calls), "ref": str(custom_lib)},
            },
        )
        assert status == 200 and not body["ready"]
        missing = next(
            d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
        )
        assert missing["download"] == {
            "kind": "resource",
            "id": "clinvar",
            "label": "NCBI ClinVar",
            "options": {"ref": str(custom_lib)},
        }

        selector = {
            "kind": "resource",
            "id": "clinvar",
            "options": {"ref": str(custom_lib)},
        }
        status, plan = client.request("POST", "/downloads", selector)
        assert status == 200 and plan["folders"] == [str(custom_lib / "downloads")]

        # Unguarded destination is refused with 403.
        status, refused = client.request(
            "POST",
            "/downloads",
            {"kind": "resource", "id": "clinvar", "options": {"ref": str(outside_lib)}},
        )
        assert (status, refused["error"]["code"]) == (403, "path_not_allowed")

        # Switching destination after review invalidates the plan.
        status, changed = client.request(
            "POST",
            "/downloads",
            {
                "kind": "resource",
                "id": "clinvar",
                "options": {"ref": str(default_lib)},
                "plan": plan["plan"],
                "network": "full",
                "allow_large_download": False,
            },
            headers={"X-WGSE-Job-ID": str(uuid4())},
        )
        assert (status, changed["error"]["code"]) == (409, "download_plan_changed")

        # Approved launch targets custom_lib.
        job_id = str(uuid4())
        status, launched = client.request(
            "POST",
            "/downloads",
            {
                **selector,
                "plan": plan["plan"],
                "network": "full",
                "allow_large_download": False,
            },
            headers={"X-WGSE-Job-ID": job_id},
        )
        assert status == 202
        _, full = client.request("GET", f"/jobs/{job_id}?wait=10&full=1")
        assert full["status"] == "succeeded"
        assert full["params"]["ref"] == str(custom_lib)


@needs_htslib
def test_2224_aadr_prerequisites_only_gate_2m_and_check_hg38_projection_chain(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls_38 = _write_vcf(tmp_path / "calls38.vcf", "GRCh38")
    calls_37 = _write_vcf(tmp_path / "calls37.vcf", "GRCh37")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # Shipped AADR panels run completely offline on GRCh37 (no 2M metadata, no chain).
        for fmt in ("aadr_ho", "aadr_1240k", "aadr_1240k+ho"):
            status, body = client.request(
                "POST",
                "/estimate",
                {
                    "op": "microarray",
                    "params": {"input": str(calls_37), "formats": fmt},
                },
            )
            assert status == 200
            assert not any(
                d["code"] == "analysis_data_missing" for d in body["diagnostics"]
            ), (fmt, body)

        # On GRCh38, shipped AADR panels still do NOT require 2M metadata,
        # but DO require hg19ToHg38.over.chain.gz via a chain-only microarray download.
        for fmt in ("aadr_ho", "aadr_1240k", "aadr_1240k+ho"):
            status, body = client.request(
                "POST",
                "/estimate",
                {
                    "op": "microarray",
                    "params": {"input": str(calls_38), "formats": fmt},
                },
            )
            assert status == 200 and not body["ready"], (fmt, body)
            missing = next(
                d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
            )
            assert "hg19ToHg38.over.chain.gz" in missing["message"]
            assert "AADR 2M" not in missing["message"]
            assert missing["download"] == {
                "kind": "analysis",
                "id": "microarray",
                "label": "Microarray liftOver chain",
            }

        # GRCh37 aadr_2m requires only AADR 2M metadata (no hg19ToHg38 chain).
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray",
                "params": {"input": str(calls_37), "formats": "aadr_2m"},
            },
        )
        assert status == 200
        missing = next(
            d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
        )
        assert missing["download"]["id"] == "aadr"
        assert "hg19ToHg38.over.chain.gz" not in missing["message"]

        # Install 2M metadata: GRCh37 is satisfied, but GRCh38 still needs hg19ToHg38 chain.
        aadr_file = aadr_resources.aadr_2m_path(str(library))
        aadr_file.parent.mkdir(parents=True, exist_ok=True)
        aadr_file.write_text("rs1 1 0.0 100 A G\n", encoding="utf-8")

        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray",
                "params": {"input": str(calls_37), "formats": "aadr_2m"},
            },
        )
        assert status == 200 and not any(
            d["code"] == "analysis_data_missing" for d in body["diagnostics"]
        )

        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray",
                "params": {"input": str(calls_38), "formats": "aadr_2m"},
            },
        )
        assert status == 200
        missing = next(
            d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
        )
        assert "hg19ToHg38.over.chain.gz" in missing["message"]
        assert missing["download"] == {
            "kind": "resource",
            "id": "aadr",
            "label": "AADR 2M SNP metadata",
        }

        # Installing hg19ToHg38 chain satisfies GRCh38 aadr_2m completely.
        (library / "hg19ToHg38.over.chain.gz").write_bytes(b"")
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray",
                "params": {"input": str(calls_38), "formats": "aadr_2m"},
            },
        )
        assert status == 200 and not any(
            d["code"] == "analysis_data_missing" for d in body["diagnostics"]
        )


@needs_htslib
def test_2224_chain_annotate_keeps_optional_tracks_warnings_and_mandatory_errors(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    downloads = library / "downloads"
    downloads.mkdir(parents=True)
    (downloads / "revel_hg38.tsv.gz").write_bytes(b"")
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls = _write_vcf(tmp_path / "calls.vcf", "GRCh38")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # Installed REVEL + missing gnomAD: warning only, run stays ready without continue_on_error.
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "vcf/chain-annotate",
                "params": {"vcf_input": str(calls), "annotations": "revel,gnomad"},
            },
        )
        assert status == 200 and body["ready"]
        missing = [
            d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
        ]
        assert len(missing) == 1
        assert missing[0]["severity"] == "warning"
        assert missing[0]["download"]["id"] == "gnomad"

        # Missing regulatory or GTEx remain errors unless continue_on_error is set.
        for mandatory in ("regulatory", "gtex"):
            status, body = client.request(
                "POST",
                "/estimate",
                {
                    "op": "vcf/chain-annotate",
                    "params": {
                        "vcf_input": str(calls),
                        "annotations": f"revel,{mandatory}",
                    },
                },
            )
            assert status == 200 and not body["ready"]
            diag = next(
                d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
            )
            assert diag["severity"] == "error" and diag["download"]["id"] == mandatory

            status, body_cont = client.request(
                "POST",
                "/estimate",
                {
                    "op": "vcf/chain-annotate",
                    "params": {
                        "vcf_input": str(calls),
                        "annotations": f"revel,{mandatory}",
                        "continue_on_error": True,
                    },
                },
            )
            assert status == 200 and body_cont["ready"]
            diag_cont = next(
                d
                for d in body_cont["diagnostics"]
                if d["code"] == "analysis_data_missing"
            )
            assert diag_cont["severity"] == "warning"


@needs_htslib
def test_2224_mtdna_licence_disclosure_and_config_default_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n"
        'haplogrep_tree = "mitotree-rcrs"\n',
        encoding="utf-8",
    )
    reload_settings()
    calls = _write_vcf(tmp_path / "calls.vcf", "GRCh38")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # Preflight honors haplogrep_tree from config.toml.
        status, body = client.request(
            "POST",
            "/estimate",
            {"op": "lineage/mt", "params": {"input": str(calls)}},
        )
        assert status == 200 and not body["ready"]
        missing = next(
            d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
        )
        assert "mitotree-rcrs@" in missing["message"]

        # Review returns audited licence/terms metadata, never just the tree display name.
        for tree_id, expected_substring in (
            ("phylotree-fu-rcrs", "LICENSE"),
            ("phylotree-rcrs", "see source"),
            ("mitotree-rcrs", "CC-BY-NC-ND-4.0"),
        ):
            status, plan = client.request(
                "POST",
                "/downloads",
                {
                    "kind": "analysis",
                    "id": "lineage/mt",
                    "options": {"input": str(calls), "tree": tree_id},
                },
            )
            assert status == 200
            tree_name = haplogrep_trees.MANIFEST["trees"][tree_id]["name"]
            assert plan["licences"] != [tree_name]
            assert expected_substring in plan["licences"][0]

        # Unknown licence falls back to "licence: see source", not display name.
        copy = {k: {**v} for k, v in haplogrep_trees.MANIFEST["trees"].items()}
        copy["phylotree-rcrs"].pop("license", None)
        monkeypatch.setitem(haplogrep_trees.MANIFEST, "trees", copy)
        status, plan = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "lineage/mt",
                "options": {"input": str(calls), "tree": "phylotree-rcrs"},
            },
        )
        assert status == 200 and plan["licences"] == ["licence: see source"]


def test_2224_gnomad_v41_and_pharmgkb_download_sizes_and_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # gnomAD 4.1 sums all 24 per-contig part transfers.
        status, plan = client.request(
            "POST",
            "/downloads",
            {"kind": "resource", "id": "gnomad", "options": {"release": "4.1"}},
        )
        assert status == 200
        assert plan["files"] == sorted(
            f"{contig}.tsv.gz" for contig in gnomad_af.GNOMAD_V4_CONTIGS
        )
        catalog = resource_mirrors.resources()
        contig_sizes = [
            catalog[gnomad_af.GNOMAD_V4_URL.format(contig=c)]["size"]
            for c in gnomad_af.GNOMAD_V4_CONTIGS
        ]
        assert plan["download_bytes"] == sum(contig_sizes)
        assert plan["download_bytes"] > max(contig_sizes)

        # Missing any gnomAD 4.1 contig size reports unknown (None).
        partial_catalog = dict(catalog)
        partial_catalog.pop(gnomad_af.GNOMAD_V4_URL.format(contig="chrY"))
        monkeypatch.setattr(
            "wgsextract_cli.server.catalog_sizes.resources", lambda: partial_catalog
        )
        status, unknown_plan = client.request(
            "POST",
            "/downloads",
            {"kind": "resource", "id": "gnomad", "options": {"release": "4.1"}},
        )
        assert status == 200 and unknown_plan["download_bytes"] is None

        # PharmGKB maps each archive to its source_manifest_keys filename and sums both sizes.
        pharm_catalog = {
            pharmgkb.CLINICAL_URL: {"size": 1_200_000},
            pharmgkb.VARIANTS_URL: {"size": 3_400_000},
        }
        monkeypatch.setattr(
            "wgsextract_cli.server.catalog_sizes.resources", lambda: pharm_catalog
        )
        status, pharm_plan = client.request(
            "POST", "/downloads", {"kind": "resource", "id": "pharmgkb"}
        )
        assert status == 200
        expected_keys = pharmgkb.source_manifest_keys(library / "downloads")
        assert set(pharm_plan["files"]) == {
            expected_keys["clinical"].name,
            expected_keys["variants"].name,
        }
        assert pharm_plan["download_bytes"] == 4_600_000


def _buildless_y_vcf_estimate(tmp_path: Path, chr_y: int) -> list[dict[str, str]]:
    """lineage/y's /estimate for a VCF whose only ##contig is chrY (no build
    in its header), with only hg38 installed."""
    library = tmp_path / "refs"
    library.mkdir()
    hg38 = library / REF_GENOME_FILENAMES["hg38"]
    hg38.write_text(">chr1\nACGT\n", encoding="utf-8")
    lengths = {"chr1": 248956422, "chrY": 57227415}
    Path(f"{hg38}.fai").write_text(
        "".join(f"{name}\t{ln}\t6\t60\t61\n" for name, ln in lengths.items()),
        encoding="utf-8",
    )
    Path(reference_dict_path(hg38)).write_text(
        "".join(f"@SQ\tSN:{name}\tLN:{ln}\n" for name, ln in lengths.items()),
        encoding="utf-8",
    )
    calls = tmp_path / "y.vcf"
    calls.write_text(
        f"##fileformat=VCFv4.2\n##contig=<ID=chrY,length={chr_y}>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chrY\t2781480\t.\tG\tA\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    with get_config_path().open("a", encoding="utf-8") as settings_file:
        settings_file.write(f"\nreference_library = {json.dumps(str(library))}\n")
    reload_settings()
    with _serve(tmp_path, [tmp_path]) as client:
        status, body = client.request(
            "POST",
            "/estimate",
            {"op": "lineage/y", "params": {"input": str(calls)}},
        )
    assert status == 200
    return [
        row
        for row in body["diagnostics"]
        if row["code"].startswith(("reference_", "assembly_mismatch"))
    ]


@needs_tools("bcftools")
def test_2291_a_buildless_hg19_y_vcf_is_checked_against_the_guessed_hg38_fasta(
    tmp_path: Path,
) -> None:
    # hg19's chrY: execution keeps hg38, as nothing it reads names hg19.
    rows = _buildless_y_vcf_estimate(tmp_path, 59373566)

    assert {(row["code"], row["severity"]) for row in rows} == {
        ("reference_unconfirmed", "warning"),
        ("reference_mismatch", "error"),
    }


@needs_tools("bcftools")
def test_2291_a_buildless_y_vcf_fitting_the_guessed_fasta_only_warns(
    tmp_path: Path,
) -> None:
    rows = _buildless_y_vcf_estimate(tmp_path, 57227415)

    assert [(row["code"], row["severity"]) for row in rows] == [
        ("reference_unconfirmed", "warning")
    ]
    assert "needs the VCF's records" in rows[0]["message"]
    assert rows[0]["path"].endswith(REF_GENOME_FILENAMES["hg38"])
