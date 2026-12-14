"""Regression tests for preflight/disclosure parity with command runners."""

import contextlib
import json
import shutil
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest

from tests.ancestry_helpers import build, painting_file, raw_23andme, regions_file
from tests.consent_downloads import assert_reviewed_download
from tests.htslib_helpers import needs_htslib, write_build_vcf
from tests.http_server import serving
from tests.server_fast_runtime import (
    install_fast_server_workers,
    recorded_worker_command,
)
from tests.server_helpers import _serve
from tests.tool_version_cache import install_tool_version_cache
from wgsextract_cli.core import (
    ancestry_reference,
    pgs_reference,
)
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.server import public_downloads
from wgsextract_cli.server.analysis_downloads import can_review
from wgsextract_cli.server.job_ids import require_job
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.operations import RequestError
from wgsextract_cli.ydna.yleaf_native import data as yleaf_data
from wgsextract_cli.ydna.yleaf_native import trees as yleaf_trees


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    install_fast_server_workers(monkeypatch)
    install_tool_version_cache(monkeypatch)
    yield


def _populate_files(root: Path, files: dict[str, dict[str, object]]) -> None:
    for relpath, meta in files.items():
        size = meta["size"]
        assert isinstance(size, int)
        target = root / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as handle:
            handle.truncate(size)


@needs_htslib
def test_2224_yleaf_legacy_trees_check_and_disclose_polarity_module(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls = write_build_vcf(tmp_path / "calls.vcf", "GRCh38")
    custom_pos = tmp_path / "custom_positions.txt"
    custom_pos.write_text("chrY\t100\tM1\tA\tG\n", encoding="utf-8")

    # Install legacy Yleaf prediction and hg38 archives, leaving polarity absent.
    assets = yleaf_data.manifest()
    archives = assets["archives"]
    data_root = yleaf_data.archive_root(assets, library)
    _populate_files(data_root, archives["hg_prediction_tables"]["files"])
    _populate_files(data_root, archives["hg38"]["files"])

    with _serve(tmp_path, [tmp_path], network="off") as client:
        for tree_id in ("ftdna", "isogg"):
            meta = yleaf_trees.tree_metadata(tree_id)
            polarity_spec = meta["modules"]["polarity"]
            polarity_archive = yleaf_trees.module_archive_path(
                tree_id, "polarity", library
            )

            # With built-in marker panel, missing polarity is detected independently.
            status, body = client.request(
                "POST",
                "/estimate",
                {
                    "op": "lineage/y",
                    "params": {"input": str(calls), "tree": tree_id, "build": "hg38"},
                },
            )
            assert status == 200 and not body["ready"], (tree_id, body)
            missing = next(
                d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
            )
            assert f"{tree_id} polarity" in missing["message"]
            assert missing["download"] == {
                "kind": "analysis",
                "id": "lineage/y",
                "label": "Yleaf tree and marker tables",
            }

            # Review discloses polarity archive, folder, combined size and CC-BY-SA licence.
            status, plan = client.request(
                "POST",
                "/downloads",
                {
                    "kind": "analysis",
                    "id": "lineage/y",
                    "options": {
                        "input": str(calls),
                        "tree": tree_id,
                        "build": "hg38",
                    },
                },
            )
            assert status == 200 and plan["kind"] == "public-download"
            assert polarity_archive.name in plan["files"]
            assert str(polarity_archive.parent.resolve()) in plan["folders"]
            expected_bytes = (
                archives["hg_prediction_tables"]["size"]
                + archives["hg38"]["size"]
                + polarity_spec["size"]
            )
            assert plan["download_bytes"] == expected_bytes
            assert (
                f"{meta['name']} {meta['version']}: {meta['license']}"
                in plan["licences"]
            )
            assert polarity_spec["license"] in plan["licences"]

            # With --pos-file, polarity module is neither required nor disclosed.
            status, pos_body = client.request(
                "POST",
                "/estimate",
                {
                    "op": "lineage/y",
                    "params": {
                        "input": str(calls),
                        "tree": tree_id,
                        "build": "hg38",
                        "pos_file": str(custom_pos),
                    },
                },
            )
            assert status == 200
            assert not any(
                d["code"] == "analysis_data_missing" for d in pos_body["diagnostics"]
            )
            status, pos_plan = client.request(
                "POST",
                "/downloads",
                {
                    "kind": "analysis",
                    "id": "lineage/y",
                    "options": {
                        "input": str(calls),
                        "tree": tree_id,
                        "build": "hg38",
                        "pos_file": str(custom_pos),
                    },
                },
            )
            assert status == 200
            assert polarity_archive.name not in pos_plan["files"]
            assert polarity_spec["license"] not in pos_plan["licences"]
            assert pos_plan["download_bytes"] == (
                archives["hg_prediction_tables"]["size"] + archives["hg38"]["size"]
            )

        # Installing the shared polarity module satisfies both ftdna and isogg.
        polarity_spec = yleaf_trees.tree_metadata("ftdna")["modules"]["polarity"]
        _populate_files(
            yleaf_trees.module_root("ftdna", "polarity", library),
            polarity_spec["files"],
        )
        for tree_id in ("ftdna", "isogg"):
            status, ready_body = client.request(
                "POST",
                "/estimate",
                {
                    "op": "lineage/y",
                    "params": {"input": str(calls), "tree": tree_id, "build": "hg38"},
                },
            )
            assert status == 200
            assert not any(
                d["code"] == "analysis_data_missing" for d in ready_body["diagnostics"]
            )


def test_ancestry_paint_download_review_includes_all_reference_assets(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    base = ancestry_reference.path(str(library))
    base.parent.mkdir(parents=True)
    base.touch()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls = write_build_vcf(tmp_path / "calls.vcf", "GRCh38")
    options = {"input": str(calls), "paint": "continental"}

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, body = client.request(
            "POST", "/estimate", {"op": "ancestry/admixture", "params": options}
        )
        assert status == 200 and not body["ready"], body
        missing = next(
            item
            for item in body["diagnostics"]
            if item["code"] == "analysis_data_missing"
        )
        assert missing["download"] == {
            "kind": "analysis",
            "id": "ancestry/admixture",
            "label": "HGDP+1KG regional ancestry reference",
        }
        status, plan = client.request(
            "POST",
            "/downloads",
            {"kind": "analysis", "id": "ancestry/admixture", "options": options},
        )
        assert status == 200, plan
        assert set(plan["files"]) == {
            ancestry_reference.NAME,
            ancestry_reference.REGIONS_NAME,
            ancestry_reference.PAINTING_NAME,
        }
        assert plan["download_bytes"] == 50_500_000

        status, install_plan = client.request(
            "POST", "/downloads", {"kind": "resource", "id": "ancestry"}
        )
        assert status == 200, install_plan
        assert install_plan["files"] == plan["files"]
        assert install_plan["download_bytes"] == plan["download_bytes"]


def test_2539_ancestry_preflight_requires_painting_reference_only_when_painting(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    base = ancestry_reference.path(str(library))
    base.parent.mkdir(parents=True)
    base.touch()
    ancestry_reference.regions_path(str(library)).touch()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls = write_build_vcf(tmp_path / "calls.vcf", "GRCh38")
    params = {"input": str(calls)}
    painting_params = {**params, "paint": "continental"}

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, body = client.request(
            "POST", "/estimate", {"op": "ancestry/admixture", "params": params}
        )
        assert status == 200 and body["ready"], body

        status, body = client.request(
            "POST", "/estimate", {"op": "ancestry/admixture", "params": painting_params}
        )
        assert status == 200 and not body["ready"], body
        missing = next(
            item
            for item in body["diagnostics"]
            if item["code"] == "analysis_data_missing"
        )
        assert ancestry_reference.PAINTING_NAME in missing["message"]
        assert missing["download"] == {
            "kind": "analysis",
            "id": "ancestry/admixture",
            "label": "Chromosome painting reference",
        }

        ancestry_reference.painting_path(str(library)).touch()
        status, body = client.request(
            "POST", "/estimate", {"op": "ancestry/admixture", "params": painting_params}
        )
        assert status == 200 and body["ready"], body


@needs_htslib
def test_2224_pgs_calibrated_id_with_cached_non_pinned_weights_plans_calibration_for_refresh(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    outdir = tmp_path / "out"
    pgs_dir = outdir / "pgs_catalog"
    library.mkdir()
    pgs_dir.mkdir(parents=True)
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls38 = write_build_vcf(tmp_path / "calls38.vcf", "GRCh38")

    # Cached metadata and non-pinned weights for a calibrated Catalog ID (PGS000297).
    (pgs_dir / "PGS000297.json").write_text("{}", encoding="utf-8")
    (pgs_dir / "PGS000297_GRCh38.txt.gz").write_bytes(b"non-pinned-weights")

    worker = [
        sys.executable,
        "-c",
        'import sys; sys.stdin.readline(); print(\'{"event":"result","result":{"status":"ok"}}\')',
    ]
    params = {
        "input": str(calls38),
        "outdir": str(outdir),
        "build": "GRCh38",
        "trait": "height",
    }
    with _serve(tmp_path, [tmp_path], worker_command=worker) as client:
        # Offline preflight retains checksum-only eligibility for cached non-pinned weights.
        status, offline = client.request(
            "POST", "/estimate", {"op": "health/pgs", "params": params}
        )
        assert status == 200
        assert not any(
            d["code"] == "analysis_data_missing" for d in offline["diagnostics"]
        ), offline

        # Review accounts for pgs.catalog_file() refreshing weights on approved runs.
        status, plan = client.request(
            "POST",
            "/downloads",
            {"kind": "analysis", "id": "health/pgs", "options": params},
        )
        assert status == 200 and plan["kind"] == "public-download"
        assert pgs_reference.NAME in plan["files"]
        assert ancestry_reference.NAME in plan["files"]
        assert "https://github.com" in plan["origins"]
        assert ancestry_reference.SOURCE in plan["licences"]
        assert any("set their own terms" in term for term in plan["licences"])

        # Approved launch produces the exact same plan hash and runs cleanly.
        job_id = str(uuid4())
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
            headers={"X-WGSE-Job-ID": job_id},
        )
        assert status == 202 and launched["id"] == job_id
        _, full = client.request("GET", f"/jobs/{job_id}?wait=10&full=1")
        assert full["status"] == "succeeded"

        # Custom --scoring-file is never refreshed, so non-pinned custom files stay uncalibrated.
        custom = tmp_path / "custom.txt"
        custom.write_text("rsID\teffect_allele\teffect_weight\nrs1\tA\t0.1\n")
        status, custom_refused = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "health/pgs",
                "options": {
                    "input": str(calls38),
                    "outdir": str(outdir),
                    "build": "GRCh38",
                    "scoring_file": str(custom),
                },
            },
        )
        assert (
            status == 409
            and custom_refused["error"]["code"] == "analysis_download_unavailable"
        )


def test_2224_analysis_download_rejects_non_string_tree_with_400(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls = write_build_vcf(tmp_path / "calls.vcf", "GRCh38")

    bad_trees: tuple[object, ...] = ([], {})
    for op in ("lineage/y", "lineage/mt"):
        for bad_tree in bad_trees:
            assert can_review(op, {"tree": bad_tree}) is False

    with _serve(tmp_path, [tmp_path], network="off") as client:
        for op in ("lineage/y", "lineage/mt"):
            for bad_tree in bad_trees:
                status, body = client.request(
                    "POST",
                    "/downloads",
                    {
                        "kind": "analysis",
                        "id": op,
                        "options": {"input": str(calls), "tree": bad_tree},
                    },
                )
                assert status == 400 and body["error"]["code"] == "usage", (
                    op,
                    bad_tree,
                    status,
                    body,
                )


@needs_htslib
def test_2224_default_yfull_download_discloses_bundled_dataset_licences(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls = write_build_vcf(tmp_path / "calls.vcf", "GRCh38")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, plan = client.request(
            "POST",
            "/downloads",
            {"kind": "analysis", "id": "lineage/y", "options": {"input": str(calls)}},
        )

    assert status == 200, plan
    expected = {
        "CC-BY-4.0",
        "CC-BY-SA (version not stated)",
        "YFull YTree 10.01.0: unspecified for the exact legacy snapshot",
    }
    for tree_id in ("ftdna", "isogg"):
        entry = yleaf_trees.tree_metadata(tree_id)
        expected.add(f"{entry['name']} {entry['version']}: {entry['license']}")
    assert set(plan["licences"]) == expected


@needs_htslib
def test_2224_yleaf_build_detection_and_no_chain_licence(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls37 = write_build_vcf(tmp_path / "calls37.vcf", "GRCh37")
    calls38 = write_build_vcf(tmp_path / "calls38.vcf", "GRCh38")
    assets = yleaf_data.manifest()
    archives = assets["archives"]
    polarity_size = yleaf_trees.tree_metadata("ftdna")["modules"]["polarity"]["size"]

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # Omitted build on GRCh37 VCF detects hg19: only the hg19 archive.
        status, plan37 = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "lineage/y",
                "options": {"input": str(calls37), "tree": "ftdna"},
            },
        )
        assert status == 200, plan37
        assert plan37["download_bytes"] == (
            archives["hg_prediction_tables"]["size"]
            + archives["hg19"]["size"]
            + polarity_size
        )
        assert not any("UCSC" in licence for licence in plan37["licences"])
        assert Path(archives["hg19"]["url"]).name in plan37["files"]
        assert Path(archives["hg38"]["url"]).name not in plan37["files"]
        assert Path(archives["t2t"]["url"]).name not in plan37["files"]

        # Omitted build on GRCh38 VCF detects hg38: only the hg38 archive.
        status, plan38 = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "lineage/y",
                "options": {"input": str(calls38), "tree": "isogg"},
            },
        )
        assert status == 200, plan38
        assert plan38["download_bytes"] == (
            archives["hg_prediction_tables"]["size"]
            + archives["hg38"]["size"]
            + polarity_size
        )
        assert Path(archives["hg38"]["url"]).name in plan38["files"]
        assert Path(archives["hg19"]["url"]).name not in plan38["files"]

        # Explicit t2t: the packs carry no chains, so no chain licence (#2609).
        status, plant2t = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "lineage/y",
                "options": {"input": str(calls38), "tree": "ftdna", "build": "t2t"},
            },
        )
        assert status == 200, plant2t
        assert Path(archives["t2t"]["url"]).name in plant2t["files"]
        assert not any("UCSC" in licence for licence in plant2t["licences"])


def test_2224_analysis_download_empty_plan_uses_analysis_message(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    # Kit with no build marker so resolve_source_build fails -> empty analysis_files.
    ambiguous_kit = tmp_path / "mystery_kit.txt"
    ambiguous_kit.write_text("not a microarray kit\n", encoding="utf-8")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, refused = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "microarray/liftover",
                "options": {"input": str(ambiguous_kit), "target": "hg38"},
            },
        )
        assert status == 409, refused
        assert refused["error"]["code"] == "analysis_download_unavailable"
        assert "original tool" not in refused["error"]["message"].lower()


@pytest.fixture(scope="module")
def _ancestry_download_fixture(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, object]:
    root = tmp_path_factory.mktemp("ancestry_download_parity")
    sample = build(
        root / "fixture", [0.6, 0.3, 0.1, 0.0, 0.0, 0.0, 0.0], sites_per_contig=1100
    )
    base = ancestry_reference.path(str(sample["reflib"]))
    regions = ancestry_reference.regions_path(str(sample["reflib"]))
    regional_pin = regions_file(sample, regions)
    fixture_painting = ancestry_reference.painting_path(str(sample["reflib"]))
    painting_pin = painting_file(regions, fixture_painting, base)
    calls = raw_23andme(sample, root / "calls.txt")
    return {
        "sample": sample,
        "base": base,
        "regions": regions,
        "regional_pin": regional_pin,
        "fixture_painting": fixture_painting,
        "painting_pin": painting_pin,
        "calls": calls,
    }


@needs_htslib
@pytest.mark.parametrize("paint", [False, True], ids=["global", "continental-paint"])
def test_2224_launch_reserves_job_id_before_plan_and_releases_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _ancestry_download_fixture: dict[str, object],
    paint: bool,
) -> None:
    sample = _ancestry_download_fixture["sample"]
    assert isinstance(sample, dict)
    base = _ancestry_download_fixture["base"]
    regions = _ancestry_download_fixture["regions"]
    regional_pin = _ancestry_download_fixture["regional_pin"]
    fixture_painting = _ancestry_download_fixture["fixture_painting"]
    painting_pin = _ancestry_download_fixture["painting_pin"]
    fixture_calls = _ancestry_download_fixture["calls"]
    assert isinstance(base, Path)
    assert isinstance(regions, Path)
    assert isinstance(regional_pin, str)
    assert isinstance(fixture_painting, Path)
    assert isinstance(painting_pin, str)
    assert isinstance(fixture_calls, Path)
    library = tmp_path / "reference"
    painting = ancestry_reference.painting_path(str(library))
    painting.parent.mkdir(parents=True)
    # The old v1 regional view is not used by continental painting. Without
    # painting, even the current painting file must not be read.
    decoys = [painting.with_name(name) for name in ancestry_reference.OBSOLETE_NAMES]
    if not paint:
        decoys.append(painting)
    for decoy in decoys:
        decoy.touch()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls = tmp_path / "calls.txt"
    shutil.copyfile(fixture_calls, calls)
    options = {
        "input": str(calls),
        "bootstrap": 0,
        "threads": 1,
    }
    assets = [("", base, sample["sha256"]), ("REGIONS_", regions, regional_pin)]
    if paint:
        options["paint"] = "continental"
        assets.append(("PAINTING_", fixture_painting, painting_pin))
    else:
        options["outdir"] = str(tmp_path)
    selector = {"kind": "analysis", "id": "ancestry/admixture", "options": options}
    trace = tmp_path / "consent-access.json"
    files = {path.name: path.read_bytes() for _, path, _ in assets}
    with contextlib.ExitStack() as stack:
        source = stack.enter_context(serving(data=None, files=files))
        urls = [source.url_for(path.name) for _, path, _ in assets]
        setup = ["from wgsextract_cli.core import ancestry_reference"]
        for (prefix, _, pin), url in zip(assets, urls, strict=True):
            monkeypatch.setattr(ancestry_reference, f"{prefix}URL", url)
            setup.append(f"ancestry_reference.{prefix}URL = {url!r}")
            setup.append(f"ancestry_reference.{prefix}SHA256 = {pin!r}")
        worker = recorded_worker_command(trace, "\n".join(setup), online_only=decoys)
        client = stack.enter_context(
            _serve(tmp_path, [tmp_path], worker_command=worker)
        )
        status, plan = client.request("POST", "/downloads", selector)
        assert status == 200 and plan["kind"] == "public-download"
        assert set(plan["files"]) == files.keys()
        with monkeypatch.context() as changed_url:
            changed_url.setattr(
                ancestry_reference, "URL", source.url_for(f"other/{base.name}")
            )
            status, changed_plan = client.request("POST", "/downloads", selector)
        assert status == 200 and changed_plan["plan"] != plan["plan"]
        assert {**changed_plan, "plan": plan["plan"]} == plan

        entered = threading.Event()
        release = threading.Event()
        real_plan = public_downloads.public_download_plan

        def slow_plan(*args: object, **kwargs: object) -> object:
            entered.set()
            assert release.wait(timeout=10)
            return real_plan(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(public_downloads, "public_download_plan", slow_plan)
        job_id = str(uuid4())
        headers = {"X-WGSE-Job-ID": job_id}
        if paint:
            headers["X-WGSE-Origin"] = '{"surface":"guided"}'
        first_result: list[tuple[int, dict[str, object]]] = []

        def launch_with_stale_plan() -> None:
            first_result.append(
                client.request(
                    "POST",
                    "/downloads",
                    {
                        **selector,
                        "plan": changed_plan["plan"],
                        "network": "full",
                        "allow_large_download": False,
                    },
                    headers=headers,
                )
            )

        thread = threading.Thread(target=launch_with_stale_plan)
        thread.start()
        try:
            assert entered.wait(timeout=5)
            # Recovery lookup sees job_submitting (409), NOT unknown_job (404).
            lookup_status, lookup_body = client.request("GET", f"/jobs/{job_id}")
            assert (lookup_status, lookup_body["error"]["code"]) == (
                409,
                "job_submitting",
            )
            # Duplicate launch with the same job ID is refused while plan is in flight.
            dup_status, dup_body = client.request(
                "POST",
                "/downloads",
                {
                    **selector,
                    "plan": plan["plan"],
                    "network": "full",
                    "allow_large_download": False,
                },
                headers=headers,
            )
            assert (dup_status, dup_body["error"]["code"]) == (409, "job_id_in_use")
        finally:
            release.set()
            thread.join(timeout=10)

        assert first_result and first_result[0][0] == 409
        assert first_result[0][1]["error"]["code"] == "download_plan_changed"

        # After the failed launch releases the reservation, GET returns 404 unknown_job
        # and the job ID can be used cleanly.
        monkeypatch.setattr(public_downloads, "public_download_plan", real_plan)
        missing_status, missing_body = client.request("GET", f"/jobs/{job_id}")
        assert (missing_status, missing_body["error"]["code"]) == (404, "unknown_job")

        assert not source.raw_requests
        ok_status, launched = client.request(
            "POST",
            "/downloads",
            {
                **selector,
                "plan": plan["plan"],
                "network": "full",
                "allow_large_download": False,
            },
            headers=headers,
        )
        assert ok_status == 202 and launched["id"] == job_id
        _, done = client.request("GET", f"/jobs/{job_id}?wait=15&full=1")
        assert done["status"] == "succeeded", done
        assert_reviewed_download(trace, origins=plan["origins"], fixture_urls=urls)
        if paint:
            assert (
                tmp_path
                / "WGSEv6"
                / f"ancestry-{job_id}"
                / "calls.ancestry.painting.tsv"
            ).is_file()


def test_2224_job_lookup_during_admission_never_reports_unknown_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = JobManager(
        tmp_path / "state",
        config_path=get_config_path(),
        worker_command=[sys.executable, "-c", "raise SystemExit(1)"],
    )
    job_id = str(uuid4())
    admission = contextlib.ExitStack()
    admission.enter_context(manager.reserve_job_id(job_id))
    real_get = manager.get

    def get_as_admission_releases(identifier: str) -> object:
        job = real_get(identifier)
        # Admission adds the job and releases the reservation right after the lookup.
        admission.close()
        return job

    monkeypatch.setattr(manager, "get", get_as_admission_releases)
    try:
        with pytest.raises(RequestError) as lookup:
            require_job(manager, job_id)
        # Recovery retries a 409; a 404 would let it launch a second job.
        assert (lookup.value.status, lookup.value.code) == (409, "job_submitting")
    finally:
        admission.close()
        manager.shutdown()


def test_2224_resource_download_refuses_symlinked_ref_escaping_allowed_root(
    tmp_path: Path,
) -> None:
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    default_lib = allowed / "default-lib"
    default_lib.mkdir(parents=True)
    outside.mkdir()
    escape = allowed / "escape-lib"
    try:
        escape.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Directory symlinks are unavailable")
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(default_lib))}\n", encoding="utf-8"
    )
    reload_settings()

    with _serve(tmp_path, [allowed], network="off") as client:
        status, refused = client.request(
            "POST",
            "/downloads",
            {"kind": "resource", "id": "clinvar", "options": {"ref": str(escape)}},
        )
        assert (status, refused["error"]["code"]) == (403, "path_not_allowed")
