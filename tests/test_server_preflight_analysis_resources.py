"""Preflight and review of installable analysis reference resources."""

import contextlib
import gzip
import hashlib
import json
import os
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from tests import server_preflight_helpers
from tests.consent_downloads import assert_reviewed_download
from tests.consent_worker import recorded_worker
from tests.htslib_helpers import needs_htslib, write_build_vcf, write_fasta
from tests.http_server import serving
from tests.server_helpers import _serve
from wgsextract_cli.api.vcf_specs.annotations import AnnotateCaddParams
from wgsextract_cli.commands import serve as serve_cmd
from wgsextract_cli.core import (
    aadr_resources,
    annotation_resources,
    config,
    gnomad_af,
    pharmgkb,
    resource_mirrors,
)
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.microarray.targets import HG19_TO_HG38_CHAIN
from wgsextract_cli.server.preflight_analysis_data import missing_analysis_data

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _ensure_shared_wgsextractd_binary(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Share a single compiled ``wgsextractd`` binary across xdist workers."""
    if not os.environ.get("PYTEST_XDIST_WORKER"):
        return
    if (
        server_preflight_helpers._CACHED_DAEMON is not None
        and server_preflight_helpers._CACHED_DAEMON.is_file()
    ):
        return
    if any(
        os.environ.get(key, "").strip()
        for key in ("WGSE_DAEMON_BIN", "WGSEXTRACTD_BIN")
    ):
        return
    if serve_cmd.find_wgsextractd() is not None:
        return

    from tests.vep_pgs_helpers import shared_basetemp_cache

    checkout_key = hashlib.sha256(str(_REPO_ROOT).encode("utf-8")).hexdigest()[:16]
    cache_dir = shared_basetemp_cache(
        tmp_path_factory, f"wgsextractd_bin_{checkout_key}"
    )
    cache_dir.mkdir(parents=True, exist_ok=True)
    binary_name = "wgsextractd.exe" if sys.platform == "win32" else "wgsextractd"
    cached_bin = cache_dir / binary_name
    ready_path = cache_dir / ".ready"
    if ready_path.exists() and cached_bin.is_file():
        server_preflight_helpers._CACHED_DAEMON = cached_bin
        return
    with build_lock(str(cache_dir / "build.lock")):
        if ready_path.exists() and cached_bin.is_file():
            server_preflight_helpers._CACHED_DAEMON = cached_bin
            return
        built = server_preflight_helpers.ensure_wgsextractd_binary()
        tmp_bin = cache_dir / f"{binary_name}.tmp.{os.getpid()}"
        tmp_ready = cache_dir / f".ready.tmp.{os.getpid()}"
        shutil.copy2(built, tmp_bin)
        os.replace(tmp_bin, cached_bin)
        tmp_ready.write_bytes(b"ok\n")
        os.replace(tmp_ready, ready_path)
        server_preflight_helpers._CACHED_DAEMON = cached_bin


@pytest.fixture(scope="module")
def _offline_native_daemon(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Any, Path, Path]]:
    """Module-scoped native ``wgsextractd`` daemon shared across offline estimate tests."""
    _ensure_shared_wgsextractd_binary(tmp_path_factory)
    shared_root = tmp_path_factory.mktemp("preflight_native_daemon")
    shared_config = shared_root / "config.toml"
    shared_config.write_text("", encoding="utf-8")
    with config.scoped_config(shared_config):
        with _serve(shared_root, [shared_root], network="off") as client:
            yield client, shared_root, shared_config


@contextlib.contextmanager
def _daemon_case(
    daemon: tuple[Any, Path, Path],
) -> Iterator[tuple[Any, Path, Path]]:
    client, shared_root, shared_config = daemon
    case_dir = shared_root / f"case_{uuid4().hex}"
    case_dir.mkdir()
    shared_config.write_text("", encoding="utf-8")
    try:
        yield client, case_dir, shared_config
    finally:
        shared_config.write_text("", encoding="utf-8")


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


@pytest.mark.xdist_group("preflight_native_daemon")
@needs_htslib
def test_2224_annotation_resolution_matches_runner_extensions_builds_roots_and_overrides(
    _offline_native_daemon: tuple[Any, Path, Path],
) -> None:
    with _daemon_case(_offline_native_daemon) as (client, case_dir, shared_config):
        library = case_dir / "reference"
        downloads = library / "downloads"
        downloads.mkdir(parents=True)
        standalone = case_dir / "standalone"
        standalone.mkdir()
        fasta = write_fasta(standalone / "hs38.fa", {"chr1": "ACGT" * 20})
        override_revel = case_dir / "override_revel.tsv.gz"
        override_revel.write_bytes(b"")

        shared_config.write_text(
            f"reference_library = {json.dumps(str(library))}\n"
            f"revel_tsv_path = {json.dumps(str(override_revel))}\n",
            encoding="utf-8",
        )
        calls = write_build_vcf(case_dir / "calls.vcf", "GRCh38")

        # Install GERP .bigWig (runner accepts .bw and .bigWig).
        (downloads / "gerp_hg38.bigWig").write_bytes(b"")
        # Install hg19 ClinVar only and CADD indel table only — neither satisfies hg38 SNV checks.
        (downloads / "clinvar_hg19.vcf.gz").write_bytes(b"")
        (downloads / "cadd_indel_hg38.tsv.gz").write_bytes(b"")
        # Install AlphaMissense beside the standalone FASTA (beside_fasta root).
        (standalone / "alphamissense_hg38.tsv.gz").write_bytes(b"")
        # Place a decoy regulatory file beside the standalone FASTA; regulatory only checks library root.
        (standalone / "encode_screen_ccres_hg38.bed.gz").write_bytes(b"")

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


@pytest.mark.xdist_group("preflight_native_daemon")
@needs_htslib
def test_2224_aadr_prerequisites_only_gate_2m(
    _offline_native_daemon: tuple[Any, Path, Path],
) -> None:
    """Shipped AADR panels need nothing downloaded on either build; AADR 2M
    needs only its metadata. The GRCh38 projection chain ships with the
    reference bootstrap: missing, it blocks the run but is never offered as
    a download (#2609)."""
    with _daemon_case(_offline_native_daemon) as (client, case_dir, shared_config):
        library = case_dir / "reference"
        library.mkdir()
        shared_config.write_text(
            f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
        )
        calls_38 = write_build_vcf(case_dir / "calls38.vcf", "GRCh38")
        calls_37 = write_build_vcf(case_dir / "calls37.vcf", "GRCh37")

        def missing(calls: Path, fmt: str) -> list[dict]:
            status, body = client.request(
                "POST",
                "/estimate",
                {"op": "microarray", "params": {"input": str(calls), "formats": fmt}},
            )
            assert status == 200, body
            return [
                d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
            ]

        # Without the bootstrap's chain a GRCh38 AADR run is blocked, with
        # no download offered: the chain comes with `ref bootstrap`.
        for fmt in ("aadr_ho", "aadr_2m"):
            blocked = [
                d for d in missing(calls_38, fmt) if "ref bootstrap" in d["message"]
            ]
            assert len(blocked) == 1 and "download" not in blocked[0], fmt
        (library / HG19_TO_HG38_CHAIN.name).write_bytes(b"chain")
        for calls in (calls_37, calls_38):
            for fmt in ("aadr_ho", "aadr_1240k", "aadr_1240k+ho"):
                assert missing(calls, fmt) == [], (calls, fmt)
            (needed,) = missing(calls, "aadr_2m")
            assert needed["download"]["id"] == "aadr"
            assert "chain" not in needed["message"]

        aadr_file = aadr_resources.aadr_2m_path(str(library))
        aadr_file.parent.mkdir(parents=True, exist_ok=True)
        aadr_file.write_text("rs1 1 0.0 100 A G\n", encoding="utf-8")
        for calls in (calls_37, calls_38):
            assert missing(calls, "aadr_2m") == []


@pytest.mark.xdist_group("preflight_native_daemon")
@needs_htslib
def test_2224_chain_annotate_keeps_optional_tracks_warnings_and_mandatory_errors(
    _offline_native_daemon: tuple[Any, Path, Path],
) -> None:
    with _daemon_case(_offline_native_daemon) as (client, case_dir, shared_config):
        library = case_dir / "reference"
        downloads = library / "downloads"
        downloads.mkdir(parents=True)
        (downloads / "revel_hg38.tsv.gz").write_bytes(b"")
        shared_config.write_text(
            f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
        )
        calls = write_build_vcf(case_dir / "calls.vcf", "GRCh38")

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


def test_2224_gnomad_v41_and_pharmgkb_download_sizes_and_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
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


def test_2609_vendor_kits_and_raw_liftover_are_blocked_until_bootstrap_v1(
    tmp_path: Path,
) -> None:
    """Review: dropping the chain download offers left no readiness check, so
    a run against an empty or v0.4 library looked ready, then failed."""
    from wgsextract_cli.api._specs.microarray import (
        MicroarrayLiftoverParams,
        MicroarrayParams,
    )
    from wgsextract_cli.core.constants import BOOTSTRAP_VERSION

    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls = write_build_vcf(tmp_path / "calls.vcf", "GRCh37")
    kit = MicroarrayParams(input=calls, formats="23andme_v5", ref=library)
    lift = MicroarrayLiftoverParams(
        input=calls, target="GRCh38", source_build="GRCh37", ref=library
    )

    def blocked(params: object) -> list[str]:
        found = missing_analysis_data(params, "hg19")  # type: ignore[arg-type]
        assert all(asset.download_target() is None for asset in found)
        return [asset.label for asset in found]

    (vendor,) = blocked(kit)
    assert "bootstrap v1" in vendor and "no reference bootstrap" in vendor
    (library / ".bootstrap-0.4.0").write_text("", encoding="utf-8")
    (vendor,) = blocked(kit)
    assert "bootstrap v0.4.0" in vendor
    (chains,) = blocked(lift)
    assert "GRCh37_to_GRCh38.chain.gz" in chains and "ref bootstrap" in chains

    (library / f".bootstrap-{BOOTSTRAP_VERSION}").write_text("", encoding="utf-8")
    (library / "GRCh37_to_GRCh38.chain.gz").write_bytes(b"chain")
    assert blocked(kit) == []
    assert blocked(lift) == []


def test_public_download_plan_expands_known_redirect_origins(tmp_path: Path) -> None:
    from wgsextract_cli.server.job_rerun_plan import public_download_plan
    from wgsextract_cli.server.operation_specs import find_spec
    from wgsextract_cli.server.path_guard import PathGuard, params_from_json

    library = tmp_path / "reference"
    library.mkdir()
    guard = PathGuard([library])

    aadr_plan = public_download_plan(
        params_from_json(find_spec("ref/aadr"), {"ref": str(library)}), guard
    )
    assert set(aadr_plan["origins"]) == {
        "https://dataverse.harvard.edu",
        "https://dvn-cloud-iqss.s3.amazonaws.com",
        "https://dvn-cloud.s3.amazonaws.com",
    }

    pharmgkb_plan = public_download_plan(
        params_from_json(find_spec("ref/pharmgkb"), {"ref": str(library)}), guard
    )
    assert set(pharmgkb_plan["origins"]) == {
        "https://api.clinpgx.org",
        "https://s3.pgkb.org",
    }

    bootstrap_plan = public_download_plan(
        params_from_json(find_spec("ref/bootstrap"), {"ref": str(library)}), guard
    )
    assert set(bootstrap_plan["origins"]) == {
        "https://github.com",
        "https://api.github.com",
        "https://release-assets.githubusercontent.com",
        "https://objects.githubusercontent.com",
    }

    regulatory_plan = public_download_plan(
        params_from_json(
            find_spec("ref/regulatory"), {"ref": str(library), "download": True}
        ),
        guard,
    )
    assert regulatory_plan["origins"] == ["https://downloads.wenglab.org"]
