"""Operation-specific FASTA and support-data checks through HTTP preflight."""

import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import pytest

from tests.htslib_helpers import (
    needs_htslib,
    needs_tools,
    sam_to_bam,
    write_build_vcf,
    write_fasta,
)
from tests.server_contract_validation import validate
from tests.server_helpers import _serve
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.core import (
    ancestry_reference,
    haplogrep_trees,
    pgs_reference,
)
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.constants import REF_GENOME_FILENAMES
from wgsextract_cli.core.ref_library.assets import reference_dict_path
from wgsextract_cli.core.ref_library.remote_sizes import CACHE_FILE
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.server.job_record import Job, save_record

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


@pytest.fixture(autouse=True)
def _fast_analysis_data_probes(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    install_session_probe_cache(monkeypatch, tmp_path_factory)


def _indexed_bam(
    path: Path, contigs: list[tuple[str, int]], read_contig_idx: int
) -> None:
    if _pysam is not None:
        header = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [{"SN": name, "LN": length} for name, length in contigs],
        }
        with _pysam.AlignmentFile(str(path), "wb", header=header) as out:
            seg = _pysam.AlignedSegment(out.header)
            seg.query_name = "read"
            seg.flag = 0
            seg.reference_id = read_contig_idx
            seg.reference_start = 19
            seg.mapping_quality = 60
            seg.cigar = ((0, 4),)
            seg.query_sequence = "AAAA"
            seg.query_qualities = _pysam.qualitystring_to_array("IIII")
            out.write(seg)
        _pysam.index(str(path))
        return
    contig_name = contigs[read_contig_idx][0]
    sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            *(f"@SQ\tSN:{name}\tLN:{length}" for name, length in contigs),
            f"read\t0\t{contig_name}\t20\t60\t4M\t*\t0\t0\tAAAA\tIIII",
        ],
        path,
    )
    run_command(["samtools", "index", path])


@needs_tools("samtools")
def test_2110_batch_preflight_does_not_require_a_fasta_for_bam_coverage_or_y(
    tmp_path: Path,
) -> None:
    bam = tmp_path / "reads.bam"
    _indexed_bam(bam, [("1", 1000)], 0)
    with _serve(tmp_path, [tmp_path]) as client:
        for op, requires_fasta in (
            ("qc/coverage", False),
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
    _indexed_bam(bam, [("1", 1000), ("MT", 16569)], 1)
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
        validate(preflight, "Estimate")
        assert missing["download"] == {
            "kind": "analysis",
            "id": "health/pgs",
            "label": "Polygenic score data",
        }

        status, plan = client.request(
            "POST",
            "/data/downloads",
            {"kind": "analysis", "id": "health/pgs", "options": params},
        )
        assert status == 200 and plan["kind"] == "public-download"
        validate(plan, "DownloadRerun")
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
                "/data/downloads",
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
            "/data/downloads",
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
        assert full["origin"] == {"surface": "tools", "people": ["Fixture"]}

    # Offline listener policy refuses consented download launch (both real wgsextractd and harness).
    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, plan = client.request(
            "POST",
            "/data/downloads",
            {"kind": "analysis", "id": "health/pgs", "options": params},
        )
        assert status == 200
        status, refused = client.request(
            "POST",
            "/data/downloads",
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
        # Lineage and ancestry (including RAW kit) report analysis download
        # targets; microarray chains ship with the reference bootstrap (#2609).
        for op, req_params, expected_id in (
            ("lineage/mt", {"input": str(calls)}, "lineage/mt"),
            ("lineage/y", {"input": str(calls)}, "lineage/y"),
            ("ancestry/admixture", {"input": str(kit)}, "ancestry/admixture"),
        ):
            status, body = client.request(
                "POST", "/estimate", {"op": op, "params": req_params}
            )
            assert status == 200 and not body["ready"], (op, body)
            missing = next(
                d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
            )
            validate(body, "Estimate")
            assert missing["download"]["kind"] == "analysis"
            assert missing["download"]["id"] == expected_id

            status, plan = client.request(
                "POST",
                "/data/downloads",
                {"kind": "analysis", "id": expected_id, "options": req_params},
            )
            assert status == 200 and plan["kind"] == "public-download", (op, plan)
            validate(plan, "DownloadRerun")
            assert plan["origins"] and plan["files"] and plan["folders"]
            assert plan["licences"]

        # Failed Y-haplogroup rerun review works via GET /jobs/<id>/rerun?download=1.
        status, rerun_plan = client.request(
            "GET", f"/jobs/{failed_y.id}/rerun?download=1"
        )
        assert status == 200 and rerun_plan["kind"] == "public-download"
        validate(rerun_plan, "DownloadRerun")
        assert rerun_plan["download_bytes"] and rerun_plan["licences"]

        # Annotation tools report scoped resource download targets and review via POST /data/downloads.
        for op, extra, expected_resource, expected_options in (
            ("annotate/clinvar", {}, "clinvar", None),
            ("annotate/revel", {}, "revel", None),
            ("annotate/phylop", {}, "phylop", {"build": "hg38"}),
            ("annotate/spliceai", {}, "spliceai", None),
            ("annotate/gtex", {}, "gtex", None),
            ("annotate/regulatory", {}, "regulatory", None),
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
            validate(body, "Estimate")
            assert missing["download"]["kind"] == "resource"
            assert missing["download"]["id"] == expected_resource
            assert missing["download"].get("options") == expected_options

            review_body: dict[str, object] = {
                "kind": "resource",
                "id": expected_resource,
            }
            if expected_options:
                review_body["options"] = expected_options
            status, plan = client.request("POST", "/data/downloads", review_body)
            assert status == 200 and plan["kind"] == "public-download", (op, plan)
            validate(plan, "DownloadRerun")
            assert plan["origins"] and plan["files"] and plan["folders"]
            assert plan["licences"]

        # Explicit user-supplied annotation file skips missing public-data diagnostic.
        custom = tmp_path / "custom_clinvar.vcf.gz"
        custom.write_bytes(b"")
        status, custom_body = client.request(
            "POST",
            "/estimate",
            {
                "op": "annotate/clinvar",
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
                "/data/downloads",
                {
                    "kind": "analysis",
                    "id": "annotate/clinvar",
                    "options": {"vcf_input": str(calls)},
                },
            )[0]
            == 409
        )
        assert not list(library.iterdir())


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
    calls = write_build_vcf(tmp_path / "calls.vcf", "GRCh38")
    outdir = tmp_path / "out"
    outdir.mkdir()

    custom = tmp_path / "custom_score.txt"
    custom.write_text(
        "#genome_build=GRCh38\nchr_name\tchr_position\teffect_allele\teffect_weight\n1\t2\tG\t0.1\n",
        encoding="utf-8",
    )

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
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
            "/data/downloads",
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
            "/data/downloads",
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
    calls = write_build_vcf(tmp_path / "calls.vcf", "GRCh38")

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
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
            ("yfull-mtree-rcrs", "CC-BY-4.0"),
        ):
            status, plan = client.request(
                "POST",
                "/data/downloads",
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
            "/data/downloads",
            {
                "kind": "analysis",
                "id": "lineage/mt",
                "options": {"input": str(calls), "tree": "phylotree-rcrs"},
            },
        )
        assert status == 200
        assert plan["licences"] == ["licence: see source"]


def _buildless_y_vcf_estimate(
    tmp_path: Path, contig: str, contig_length: int
) -> list[dict[str, str]]:
    """lineage/y's /estimate for a VCF with one ##contig and only hg38 installed."""
    library = tmp_path / "refs"
    library.mkdir()
    hg38 = library / REF_GENOME_FILENAMES["hg38"]
    hg38.write_text(">chr1\nACGT\n", encoding="utf-8")
    lengths = {"chr1": 248956422, "chr22": 50818468, "chrY": 57227415}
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
        f"##fileformat=VCFv4.2\n##contig=<ID={contig},length={contig_length}>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        f"{contig}\t2781480\t.\tG\tA\t.\tPASS\t.\n",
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
    # A contig length that does not name a build keeps the guessed hg38 FASTA
    # and reports both reference_unconfirmed and reference_mismatch.
    rows = _buildless_y_vcf_estimate(tmp_path, "chr22", 51304566)

    assert {(row["code"], row["severity"]) for row in rows} == {
        ("reference_unconfirmed", "warning"),
        ("reference_mismatch", "error"),
    }


@needs_tools("bcftools")
def test_2291_a_buildless_y_vcf_fitting_the_guessed_fasta_only_warns(
    tmp_path: Path,
) -> None:
    rows = _buildless_y_vcf_estimate(tmp_path, "chr22", 50818468)

    assert [(row["code"], row["severity"]) for row in rows] == [
        ("reference_unconfirmed", "warning")
    ]
    assert "needs the VCF's records" in rows[0]["message"]
    assert rows[0]["path"].endswith(REF_GENOME_FILENAMES["hg38"])


def test_yleaf_missing_reports_only_mismatched_module_when_legacy_tree_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When pre-#2676 yfull-tree/<version> matches SHA-256 while yfull-ybrowse-positions/<version>
    has older mismatched sizes, preflight, ref status, and tools needs agree; bad bytes of equal
    size in a legacy folder are still flagged as missing."""
    import argparse

    from wgsextract_cli.api._specs.lineage import LineageYParams
    from wgsextract_cli.commands.ref.library_status import _yleaf_status
    from wgsextract_cli.core.ref_library.needs import yleaf_need
    from wgsextract_cli.server.preflight_analysis_data import _yleaf_missing
    from wgsextract_cli.ydna.yleaf_native import data, trees

    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()

    # Populate Yleaf prediction tables with matching sizes.
    manifest = data.manifest()
    pred_root = data.archive_root(manifest, library)
    for name, meta in manifest["archives"]["hg_prediction_tables"]["files"].items():
        path = pred_root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"0" * int(meta["size"]))

    # Populate legacy yfull-tree/<version> with exact matching sizes (initially bad bytes).
    yfull_meta = trees.tree_metadata("yfull")
    legacy_tree = trees.legacy_module_root("yfull", "tree", library)
    assert legacy_tree is not None
    tree_files = yfull_meta["modules"]["tree"]["files"]
    for name, meta in tree_files.items():
        path = legacy_tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"t" * int(meta["size"]))

    # Populate legacy yfull-ybrowse-positions/<version> with mismatched sizes from an older revision.
    legacy_pos = trees.legacy_module_root("yfull", "positions", library)
    assert legacy_pos is not None
    pos_files = yfull_meta["modules"]["positions"]["files"]
    for name in pos_files:
        path = legacy_pos / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"old-short-payload")

    sample = tmp_path / "sample.vcf"
    sample.write_text("", encoding="utf-8")
    need_args = argparse.Namespace(
        input=str(sample),
        ref=str(library),
        build="hg38",
        tree="yfull",
        download=False,
        tree_file=None,
        pos_file=None,
    )

    # 1. Equal-size wrong bytes in legacy yfull-tree must still be flagged as missing
    #    by preflight, ref status, and tools needs (even when yfull positions is present).
    corrupt_missing = _yleaf_missing(LineageYParams(input=sample, build="hg38"), "hg38")
    assert [asset.label for asset in corrupt_missing] == [
        "yfull tree",
        "yfull positions",
    ]
    pos_root = trees.module_root("yfull", "positions", library)
    for name, meta in pos_files.items():
        path = pos_root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"p" * int(meta["size"]))

    assert [
        asset.label
        for asset in _yleaf_missing(LineageYParams(input=sample, build="hg38"), "hg38")
    ] == ["yfull tree"]
    assert "yfull" not in _yleaf_status(str(library))["installedTrees"]
    assert [item.id for item in yleaf_need("lineage y", need_args)] == ["yleaf-tables"]

    # 2. Once legacy yfull-tree content matches SHA-256:
    #    - with positions removed, only yfull positions is reported missing;
    #    - with positions installed, preflight, ensure_module, ref status, and tools needs all agree.
    expected_by_path = {
        (legacy_tree / name).resolve(): meta["sha256"]
        for name, meta in tree_files.items()
    }
    monkeypatch.setattr(
        data, "file_sha256", lambda p: expected_by_path.get(p.resolve(), "")
    )
    assert _yleaf_missing(LineageYParams(input=sample, build="hg38"), "hg38") == []
    assert "yfull" in _yleaf_status(str(library))["installedTrees"]
    assert yleaf_need("lineage y", need_args) == []

    monkeypatch.setattr(
        trees,
        "download_file",
        lambda *_a, **_kw: pytest.fail("should not download verified legacy module"),
    )
    assert trees.ensure_module("yfull", "tree", library) == legacy_tree

    # Remove SHA-256 positions root so only legacy mismatched positions remains.
    for name in pos_files:
        (pos_root / name).unlink()
    missing = _yleaf_missing(LineageYParams(input=sample, build="hg38"), "hg38")
    assert [asset.label for asset in missing] == ["yfull positions"]
    assert missing[0].download_target() == {
        "kind": "analysis",
        "id": "lineage/y",
        "label": "Yleaf tree and marker tables",
    }


def test_3161_cadd_missing_snv_itemizes_installer_downloads(tmp_path):
    from wgsextract_cli.server.preflight_analysis_data import _track_missing

    assets = _track_missing("cadd", str(tmp_path), [str(tmp_path)], "hg38")
    assert len(assets) == 4
    assert all(len(asset.urls) == 1 for asset in assets)
    assert sum(asset.urls[0].endswith(".tbi") for asset in assets) == 2


@pytest.mark.parametrize("indexed", [False, True], ids=["unindexed", "indexed"])
def test_3161_cadd_snv_table_is_sufficient(tmp_path, indexed):
    from wgsextract_cli.server.preflight_analysis_data import _track_missing

    snv = tmp_path / "cadd_hg38.tsv.gz"
    snv.touch()
    if indexed:
        Path(f"{snv}.tbi").touch()
    assert _track_missing("cadd", str(tmp_path), [str(tmp_path)], "hg38") == []


def test_3161_cadd_tables_do_not_require_downloaded_indexes(tmp_path):
    from wgsextract_cli.server.preflight_analysis_data import _track_missing

    for name in ("cadd_hg38.tsv.gz", "cadd_indel_hg38.tsv.gz"):
        (tmp_path / name).touch()
    assert _track_missing("cadd", str(tmp_path), [str(tmp_path)], "hg38") == []


def test_3161_cadd_explicit_indel_does_not_require_library_copy(tmp_path):
    from wgsextract_cli.api._specs.annotate import AnnotateCaddParams
    from wgsextract_cli.server.preflight_analysis_data import missing_analysis_data

    library = tmp_path / "library"
    library.mkdir()
    (library / "cadd_hg38.tsv.gz").touch()
    indel = tmp_path / "custom-indel.tsv.gz"
    indel.touch()
    params = AnnotateCaddParams(
        input=tmp_path / "calls.vcf", ref=library, cadd_indel_file=indel
    )
    assert missing_analysis_data(params, "hg38") == []


def test_3161_cadd_unknown_build_does_not_select_hg38(tmp_path):
    from wgsextract_cli.server.preflight_analysis_data import _track_missing

    for name in ("cadd_hg38.tsv.gz", "cadd_indel_hg38.tsv.gz"):
        for suffix in ("", ".tbi"):
            (tmp_path / f"{name}{suffix}").touch()
    assets = _track_missing("cadd", str(tmp_path), [str(tmp_path)], None)
    assert len(assets) == 4
    assert all(len(asset.urls) == 1 for asset in assets)


@pytest.mark.parametrize(
    ("location", "expected_files"),
    [
        ("root", 4),
        ("beside", 4),
        ("configured", 4),
        ("alias", 4),
        ("downloads", 2),
        ("ref", 2),
    ],
)
def test_3161_cadd_indel_estimate_uses_installer_location(
    tmp_path, monkeypatch, location, expected_files
):
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.server.preflight_analysis_data import _track_missing

    library = tmp_path / "library"
    beside = tmp_path / "beside"
    directories = {
        "root": library,
        "beside": beside,
        "configured": tmp_path / "custom",
        "alias": library / "downloads",
        "downloads": library / "downloads",
        "ref": library / "ref",
    }
    name = (
        "cadd_indel_GRCh38.tsv.gz" if location == "alias" else "cadd_indel_hg38.tsv.gz"
    )
    indel = directories[location] / name
    indel.parent.mkdir(parents=True)
    indel.touch()
    Path(f"{indel}.tbi").touch()
    if location == "configured":
        monkeypatch.setitem(settings, "cadd_indel_tsv_path", str(indel))
    assets = _track_missing("cadd", str(library), [str(library), str(beside)], "hg38")
    assert len(assets) == expected_files
    assert all(len(asset.urls) == 1 for asset in assets)
    assert (
        sum("gnomad" in asset.urls[0].lower() for asset in assets) == expected_files - 2
    )
