"""Preflight and review of installable analysis reference resources."""

import contextlib
import gzip
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from tests.consent_downloads import assert_reviewed_download
from tests.consent_worker import recorded_worker
from tests.htslib_helpers import needs_htslib, write_build_vcf, write_fasta
from tests.http_server import serving
from tests.server_helpers import _serve
from wgsextract_cli.api.vcf_specs.annotations import AnnotateCaddParams
from wgsextract_cli.core import (
    aadr_resources,
    annotation_resources,
    gnomad_af,
    pharmgkb,
    resource_mirrors,
)
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.server.preflight_analysis_data import missing_analysis_data


def test_2270_annotation_build_hint_ignores_oversized_fai(tmp_path: Path) -> None:
    fasta = write_fasta(tmp_path / "hs38.fa", {"chr1": "ACGT"})
    fai = Path(f"{fasta}.fai")
    fai.write_text("chr1\t249250621\t6\t4\t5\n", encoding="utf-8")
    params = AnnotateCaddParams(vcf_input=tmp_path / "sample.vcf", ref=fasta)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "downloads" / "cadd_hg38.tsv.gz").touch()

    # The normal index takes precedence over the name. Once it exceeds 8 MiB,
    # the filename hint identifies the already installed hg38 track instead.
    (missing,) = missing_analysis_data(params, build=None)
    assert dict(missing.download_options)["build"] == "hg19"
    os.truncate(fai, (8 << 20) + 1)
    assert missing_analysis_data(params, build=None) == []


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
    calls = write_build_vcf(tmp_path / "calls.vcf", "GRCh38")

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
        # GERP .bigWig satisfies annotate/gerp.
        status, body = client.request(
            "POST",
            "/estimate",
            {"op": "annotate/gerp", "params": {"vcf_input": str(calls)}},
        )
        assert status == 200
        assert not any(
            d["code"] == "analysis_data_missing" for d in body["diagnostics"]
        )

        # hg19 ClinVar does NOT satisfy hg38 annotate/clinvar.
        status, body = client.request(
            "POST",
            "/estimate",
            {"op": "annotate/clinvar", "params": {"vcf_input": str(calls)}},
        )
        assert status == 200 and any(
            d["code"] == "analysis_data_missing" for d in body["diagnostics"]
        )

        # cadd_indel_hg38.tsv.gz does NOT satisfy annotate/cadd SNV prerequisite.
        status, body = client.request(
            "POST",
            "/estimate",
            {"op": "annotate/cadd", "params": {"vcf_input": str(calls)}},
        )
        assert status == 200 and any(
            d["code"] == "analysis_data_missing" for d in body["diagnostics"]
        )
        (downloads / "cadd_hg38.tsv.gz").write_bytes(b"")
        status, body = client.request(
            "POST",
            "/estimate",
            {"op": "annotate/cadd", "params": {"vcf_input": str(calls)}},
        )
        assert status == 200 and not any(
            d["code"] == "analysis_data_missing" for d in body["diagnostics"]
        )

        # AlphaMissense beside standalone FASTA is found for both single and chain runs.
        for op, extra in (
            ("annotate/alphamissense", {}),
            ("annotate/chain", {"annotations": "alphamissense"}),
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
                "op": "annotate/regulatory",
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
                "op": "annotate/chain",
                "params": {"vcf_input": str(calls), "annotations": "revel"},
            },
        )
        assert status == 200 and not any(
            d["code"] == "analysis_data_missing" for d in body["diagnostics"]
        )


@needs_htslib
def test_2224_resource_download_carries_guarded_explicit_library_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
    calls = write_build_vcf(allowed / "calls.vcf", "GRCh38")
    calls37 = write_build_vcf(allowed / "calls37.vcf", "GRCh37")
    files = {
        "clinvar38.vcf.gz": gzip.compress(calls.read_bytes()),
        "clinvar19.vcf.gz": gzip.compress(calls37.read_bytes()),
    }
    default_clinvar = default_lib / "downloads" / "clinvar_hg38.vcf.gz"
    default_clinvar.parent.mkdir()
    default_clinvar.touch()
    trace = tmp_path / "consent-access.json"
    with contextlib.ExitStack() as stack:
        source = stack.enter_context(serving(data=None, files=files))
        urls = {
            "hg38": source.url_for("clinvar38.vcf.gz"),
            "hg19": source.url_for("clinvar19.vcf.gz"),
        }
        for build_id, url in urls.items():
            monkeypatch.setitem(annotation_resources.CLINVAR_URLS, build_id, url)
        worker = recorded_worker(
            trace,
            "from wgsextract_cli.core.annotation_resources import CLINVAR_URLS\n"
            f"CLINVAR_URLS.update({urls!r})",
            online_only=[default_clinvar],
        )
        client = stack.enter_context(_serve(tmp_path, [allowed], worker_command=worker))
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "annotate/clinvar",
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
        with monkeypatch.context() as changed_url:
            changed_url.setitem(
                annotation_resources.CLINVAR_URLS,
                "hg38",
                source.url_for("other/clinvar38.vcf.gz"),
            )
            status, changed_plan = client.request("POST", "/downloads", selector)
        assert status == 200 and changed_plan["plan"] != plan["plan"]
        assert {**changed_plan, "plan": plan["plan"]} == plan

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

        # Approved launch targets custom_lib; review and the refused launch were offline.
        assert not source.raw_requests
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
        assert full["status"] == "succeeded", full
        assert_reviewed_download(
            trace, origins=plan["origins"], fixture_urls=urls.values()
        )
        assert full["params"]["ref"] == str(custom_lib)
        assert (custom_lib / "downloads" / "clinvar_hg38.vcf.gz.tbi").is_file()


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
    calls_38 = write_build_vcf(tmp_path / "calls38.vcf", "GRCh38")
    calls_37 = write_build_vcf(tmp_path / "calls37.vcf", "GRCh37")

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
    calls = write_build_vcf(tmp_path / "calls.vcf", "GRCh38")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # Installed REVEL + missing gnomAD: warning only, run stays ready without continue_on_error.
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "annotate/chain",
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
                    "op": "annotate/chain",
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
                    "op": "annotate/chain",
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
