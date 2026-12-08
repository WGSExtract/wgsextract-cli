"""Regression tests for preflight/disclosure parity with command runners."""

import contextlib
import gzip
import json
import sys
import threading
from pathlib import Path
from uuid import uuid4

import pytest

from tests.htslib_helpers import needs_htslib, needs_tools, write_fasta
from tests.server_helpers import _serve
from wgsextract_cli.commands import microarray as microarray_command
from wgsextract_cli.commands._microarray import outputs as microarray_outputs
from wgsextract_cli.core import (
    aadr_resources,
    ancestry_reference,
    pgs_reference,
    regulatory_data,
)
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.microarray.targets import (
    HG18_TO_HG19_CHAIN,
    HG19_TO_HG38_CHAIN,
    HG38_TO_HG19_CHAIN,
    build_genome_wide_target,
)
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.server import public_downloads
from wgsextract_cli.server.analysis_downloads import can_review
from wgsextract_cli.server.job_ids import require_job
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.operations import RequestError
from wgsextract_cli.ydna.yleaf_native import data as yleaf_data
from wgsextract_cli.ydna.yleaf_native import trees as yleaf_trees


def _write_vcf(path: Path, build: str = "GRCh38") -> Path:
    length = 248956422 if build == "GRCh38" else 249250621
    path.write_text(
        f"##fileformat=VCFv4.2\n##contig=<ID=1,length={length},assembly={build}>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t2\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    return path


def _populate_files(root: Path, files: dict[str, dict[str, object]]) -> None:
    for relpath, meta in files.items():
        size = meta["size"]
        assert isinstance(size, int)
        target = root / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\0" * size)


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
    calls = _write_vcf(tmp_path / "calls.vcf", "GRCh38")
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
            assert meta["license"] in plan["licences"]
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


@needs_tools("samtools")
def test_2224_liftover_uses_runner_destination_and_search_directories(
    tmp_path: Path,
) -> None:
    default_lib = tmp_path / "default-lib"
    other_lib = tmp_path / "other-lib"
    other_genomes = other_lib / "genomes"
    default_lib.mkdir()
    other_genomes.mkdir(parents=True)
    fasta_in_other_lib = write_fasta(other_genomes / "hs38.fa", {"chr1": "ACGT" * 20})

    get_config_path().write_text(
        f"reference_library = {json.dumps(str(default_lib))}\n", encoding="utf-8"
    )
    reload_settings()

    kit = tmp_path / "kit37.txt"
    kit.write_text(
        "# This data file generated by 23andMe\n"
        "# human reference build 37\n"
        "# rsid\tchromosome\tposition\tgenotype\n"
        "rs1\t1\t100\tAA\n",
        encoding="utf-8",
    )

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # FASTA inside another library's genomes/ downloads into the configured library.
        status, plan = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "microarray/liftover",
                "options": {
                    "input": str(kit),
                    "source_build": "37",
                    "target": "38",
                    "ref": str(fasta_in_other_lib),
                },
            },
        )
        assert status == 200 and plan["folders"] == [str(default_lib.resolve())]

        # Explicit directory ref downloads into that explicit directory.
        status, dir_plan = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "microarray/liftover",
                "options": {
                    "input": str(kit),
                    "source_build": "37",
                    "target": "38",
                    "ref": str(other_lib),
                },
            },
        )
        assert status == 200 and dir_plan["folders"] == [str(other_lib.resolve())]

        # Chain installed in configured library satisfies preflight even with explicit ref dir.
        (default_lib / HG19_TO_HG38_CHAIN.name).write_bytes(b"chain")
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray/liftover",
                "params": {
                    "input": str(kit),
                    "source_build": "37",
                    "target": "38",
                    "ref": str(other_lib),
                },
            },
        )
        assert status == 200
        assert not any(
            d["code"] == "analysis_data_missing" for d in body["diagnostics"]
        )


def test_2224_liftover_omitted_source_build_detects_kit_build(tmp_path: Path) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    # Install only a T2T->GRCh38 chain: must NOT satisfy a GRCh37 kit targeting GRCh38.
    (library / "chm13v2-grch38.chain").write_bytes(b"chain")
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()

    kit37 = tmp_path / "kit37.txt"
    kit37.write_text(
        "# This data file generated by 23andMe\n"
        "# human reference build 37\n"
        "# rsid\tchromosome\tposition\tgenotype\n"
        "rs1\t1\t100\tAA\n",
        encoding="utf-8",
    )

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # Omitted source_build detects hg19 and reports hg19ToHg38.over.chain.gz missing.
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray/liftover",
                "params": {"input": str(kit37), "target": "38"},
            },
        )
        assert status == 200 and not body["ready"]
        missing = next(
            d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
        )
        assert HG19_TO_HG38_CHAIN.name in missing["message"]
        assert missing["download"] == {
            "kind": "analysis",
            "id": "microarray/liftover",
            "label": "LiftOver chains",
        }

        # Review discloses only the detected hg19->hg38 route and UCSC licence.
        status, plan = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "microarray/liftover",
                "options": {"input": str(kit37), "target": "38"},
            },
        )
        assert status == 200
        assert plan["files"] == [HG19_TO_HG38_CHAIN.name]
        assert len(plan["licences"]) == 1 and "UCSC" in plan["licences"][0]

        # Targeting the same detected build (37) does not offer a download.
        status, same_body = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray/liftover",
                "params": {"input": str(kit37), "target": "37"},
            },
        )
        assert status == 200
        assert not any(
            d["code"] == "analysis_data_missing" for d in same_body["diagnostics"]
        )

        # T2T alias (chm13) discloses T2T chain and T2T licence.
        status, t2t_plan = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "microarray/liftover",
                "options": {"input": str(kit37), "target": "chm13"},
            },
        )
        assert status == 200
        assert t2t_plan["files"] == ["hg19-chm13v2.chain"]
        assert any("T2T" in term for term in t2t_plan["licences"])


@needs_htslib
def test_2224_aadr_shipped_panels_offer_chain_only_install_on_grch38(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    outdir = tmp_path / "out"
    library.mkdir()
    outdir.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls38 = _write_vcf(tmp_path / "calls38.vcf", "GRCh38")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        for fmt in ("aadr_ho", "aadr_1240k", "aadr_1240k+ho"):
            params = {
                "input": str(calls38),
                "outdir": str(outdir),
                "formats": fmt,
            }
            status, body = client.request(
                "POST", "/estimate", {"op": "microarray", "params": params}
            )
            assert status == 200 and not body["ready"], (fmt, body)
            missing = next(
                d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
            )
            assert HG19_TO_HG38_CHAIN.name in missing["message"]
            assert "AADR 2M" not in missing["message"]
            assert missing["download"] == {
                "kind": "analysis",
                "id": "microarray",
                "label": "Microarray liftOver chain",
            }

            # Reviewed plan is chain-only in outdir (no 2M metadata, no legacy chains).
            status, plan = client.request(
                "POST",
                "/downloads",
                {"kind": "analysis", "id": "microarray", "options": params},
            )
            assert status == 200 and plan["kind"] == "public-download", (fmt, plan)
            assert plan["files"] == [HG19_TO_HG38_CHAIN.name]
            assert plan["folders"] == [str(outdir.resolve())]
            assert any("UCSC" in term for term in plan["licences"])

        # aadr_2m alone is not reviewed as an analysis download (uses ref/aadr resource).
        status, refused = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "microarray",
                "options": {
                    "input": str(calls38),
                    "outdir": str(outdir),
                    "formats": "aadr_2m",
                },
            },
        )
        assert (
            status == 409
            and refused["error"]["code"] == "analysis_download_unavailable"
        )

        # Installing the chain in outdir clears shipped AADR preflight, but NOT aadr_2m.
        aadr_file = aadr_resources.aadr_2m_path(str(library))
        aadr_file.parent.mkdir(parents=True, exist_ok=True)
        aadr_file.write_text("rs1 1 0.0 100 A G\n", encoding="utf-8")
        (outdir / HG19_TO_HG38_CHAIN.name).write_bytes(b"chain")

        for fmt in ("aadr_ho", "aadr_1240k", "aadr_1240k+ho"):
            status, body = client.request(
                "POST",
                "/estimate",
                {
                    "op": "microarray",
                    "params": {
                        "input": str(calls38),
                        "outdir": str(outdir),
                        "formats": fmt,
                    },
                },
            )
            assert status == 200
            assert not any(
                d["code"] == "analysis_data_missing" for d in body["diagnostics"]
            ), (fmt, body)

        status, body_2m = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray",
                "params": {
                    "input": str(calls38),
                    "outdir": str(outdir),
                    "formats": "aadr_2m",
                },
            },
        )
        assert status == 200 and not body_2m["ready"]
        missing_2m = next(
            d for d in body_2m["diagnostics"] if d["code"] == "analysis_data_missing"
        )
        assert missing_2m["download"]["id"] == "aadr"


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
    calls38 = _write_vcf(tmp_path / "calls38.vcf", "GRCh38")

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
    calls = _write_vcf(tmp_path / "calls.vcf", "GRCh38")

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
def test_2224_microarray_grch37_ftdna_v2y_and_target_chains(tmp_path: Path) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls37 = _write_vcf(tmp_path / "calls37.vcf", "GRCh37")
    calls38 = _write_vcf(tmp_path / "calls38.vcf", "GRCh38")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # GRCh37 requesting ftdna_v2y needs hg38ToHg19.over.chain.gz for target generation.
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray",
                "params": {"input": str(calls37), "formats": "ftdna_v2y"},
            },
        )
        assert status == 200 and not body["ready"], body
        missing = next(
            d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
        )
        assert HG38_TO_HG19_CHAIN.name in missing["message"]
        assert missing["download"] == {
            "kind": "analysis",
            "id": "microarray",
            "label": "Microarray liftOver chains",
        }

        status, plan = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "microarray",
                "options": {"input": str(calls37), "formats": "ftdna_v2y"},
            },
        )
        assert status == 200 and HG38_TO_HG19_CHAIN.name in plan["files"]

        # GRCh37 requesting default formats without FTDNA_V1_Affy needs no chain offline.
        status, body_all = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray",
                "params": {"input": str(calls37), "formats": "all"},
            },
        )
        assert status == 200
        assert not any(
            d["code"] == "analysis_data_missing" for d in body_all["diagnostics"]
        )

        # Installing hg38ToHg19 satisfies GRCh37 ftdna_v2y, while GRCh38 still needs hg19ToHg38
        # to build All_SNPs_hg38_ref.tab.gz from templates.
        (library / HG38_TO_HG19_CHAIN.name).write_bytes(b"chain")
        status, body_ready = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray",
                "params": {"input": str(calls37), "formats": "ftdna_v2y"},
            },
        )
        assert status == 200
        assert not any(
            d["code"] == "analysis_data_missing" for d in body_ready["diagnostics"]
        )

        status, body38 = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray",
                "params": {"input": str(calls38), "formats": "all"},
            },
        )
        assert status == 200 and not body38["ready"]
        missing38 = next(
            d for d in body38["diagnostics"] if d["code"] == "analysis_data_missing"
        )
        assert HG19_TO_HG38_CHAIN.name in missing38["message"]
        assert missing38["download"] == {
            "kind": "analysis",
            "id": "microarray",
            "label": "Microarray liftOver chains",
        }

        (library / HG19_TO_HG38_CHAIN.name).write_bytes(b"chain")
        status, body38_ready = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray",
                "params": {"input": str(calls38), "formats": "all"},
            },
        )
        assert status == 200
        assert not any(
            d["code"] == "analysis_data_missing" for d in body38_ready["diagnostics"]
        )


@needs_tools("samtools")
def test_2224_microarray_external_fasta_sibling_templates_discloses_target_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    external = tmp_path / "external"
    templates_body = external / "microarray" / "raw_file_templates" / "body"
    library.mkdir()
    templates_body.mkdir(parents=True)
    # Minimal NCBI36 template body triggers HG18_TO_HG19_CHAIN in target build.
    with gzip.open(
        templates_body / "FTDNA_V1_Affy.csv.gz", "wt", encoding="utf-8"
    ) as stream:
        stream.write("rs1\t1\t100\n")

    ext_fasta = write_fasta(external / "hs38.fa", {"chr1": "ACGT" * 20})
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls38 = _write_vcf(tmp_path / "calls38.vcf", "GRCh38")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, plan = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "microarray",
                "options": {
                    "input": str(calls38),
                    "ref": str(ext_fasta),
                    "formats": "all",
                },
            },
        )
        assert status == 200 and plan["kind"] == "public-download", plan

    # Verify runner's _target_root and build_genome_wide_target write destinations match plan["folders"].
    lib = ReferenceLibrary(str(ext_fasta), None, input_path=str(calls38))
    runner_target = microarray_command._target_root(lib)
    assert runner_target is not None
    assert Path(runner_target).resolve() == external.resolve()
    assert sorted(plan["folders"]) == sorted(
        [str(library.resolve()), str(external.resolve())]
    )

    written: list[Path] = []

    def fake_download_chain(_source: object, dest: str) -> bool:
        written.append(Path(dest).resolve())
        Path(dest).write_bytes(b"")
        return False

    monkeypatch.setattr(
        "wgsextract_cli.core.microarray.targets.download_chain", fake_download_chain
    )
    with pytest.raises(WGSExtractError):
        build_genome_wide_target(
            runner_target,
            "hg38",
            microarray_outputs._template_search_roots(str(ext_fasta), lib),
            lib.resource_roots,
        )
    assert written and written[0].name == HG18_TO_HG19_CHAIN.name
    assert str(written[0].parent) in plan["folders"]


@needs_htslib
def test_2224_microarray_preflight_uses_shared_template_search_roots(
    tmp_path: Path,
) -> None:
    configured_lib = tmp_path / "configured-lib"
    other_lib = tmp_path / "other-lib"
    configured_templates = configured_lib / "microarray" / "raw_file_templates" / "body"
    configured_templates.mkdir(parents=True)
    other_lib.mkdir()
    # NCBI36 template lives only in the configured library while --ref names other_lib.
    with gzip.open(
        configured_templates / "FTDNA_V1_Affy.csv.gz", "wt", encoding="utf-8"
    ) as stream:
        stream.write("rs1\t1\t100\n")

    get_config_path().write_text(
        f"reference_library = {json.dumps(str(configured_lib))}\n", encoding="utf-8"
    )
    reload_settings()
    calls37 = _write_vcf(tmp_path / "calls37.vcf", "GRCh37")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray",
                "params": {
                    "input": str(calls37),
                    "ref": str(other_lib),
                    "formats": "all",
                },
            },
        )
        assert status == 200 and not body["ready"], body
        missing = next(
            d for d in body["diagnostics"] if d["code"] == "analysis_data_missing"
        )
        assert HG18_TO_HG19_CHAIN.name in missing["message"]


@needs_htslib
def test_2224_yleaf_legacy_ucsc_licences_and_omitted_build_detection(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls37 = _write_vcf(tmp_path / "calls37.vcf", "GRCh37")
    calls38 = _write_vcf(tmp_path / "calls38.vcf", "GRCh38")
    assets = yleaf_data.manifest()
    archives = assets["archives"]
    ucsc_licence = assets["third_party"]["hg19/hg38ToHg19.over.chain.gz"]["license"]
    polarity_size = yleaf_trees.tree_metadata("ftdna")["modules"]["polarity"]["size"]

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # Omitted build on GRCh37 VCF detects hg19: only hg19 archive + UCSC licence.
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
        assert ucsc_licence in plan37["licences"]
        assert Path(archives["hg19"]["url"]).name in plan37["files"]
        assert Path(archives["hg38"]["url"]).name not in plan37["files"]
        assert Path(archives["t2t"]["url"]).name not in plan37["files"]

        # Omitted build on GRCh38 VCF detects hg38: only hg38 archive, no UCSC chain bundled.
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
        assert ucsc_licence not in plan38["licences"]
        assert Path(archives["hg38"]["url"]).name in plan38["files"]
        assert Path(archives["hg19"]["url"]).name not in plan38["files"]

        # Explicit t2t includes UCSC chain licence for bundled hg38ToHs1.over.chain.gz.
        status, plant2t = client.request(
            "POST",
            "/downloads",
            {
                "kind": "analysis",
                "id": "lineage/y",
                "options": {"input": str(calls38), "tree": "ftdna", "build": "t2t"},
            },
        )
        assert status == 200 and ucsc_licence in plant2t["licences"]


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


@needs_htslib
def test_2224_launch_reserves_job_id_before_plan_and_releases_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls = _write_vcf(tmp_path / "calls.vcf", "GRCh38")
    selector = {
        "kind": "analysis",
        "id": "ancestry/admixture",
        "options": {"input": str(calls)},
    }
    worker = [
        sys.executable,
        "-c",
        'import sys; sys.stdin.readline(); print(\'{"event":"result","result":{"status":"ok"}}\')',
    ]

    with _serve(tmp_path, [tmp_path], worker_command=worker) as client:
        status, plan = client.request("POST", "/downloads", selector)
        assert status == 200 and plan["kind"] == "public-download"

        entered = threading.Event()
        release = threading.Event()
        real_plan = public_downloads.public_download_plan

        def slow_plan(*args: object, **kwargs: object) -> object:
            entered.set()
            assert release.wait(timeout=10)
            return real_plan(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(public_downloads, "public_download_plan", slow_plan)
        job_id = str(uuid4())
        first_result: list[tuple[int, dict[str, object]]] = []

        def launch_with_stale_plan() -> None:
            first_result.append(
                client.request(
                    "POST",
                    "/downloads",
                    {
                        **selector,
                        "plan": "0" * 64,
                        "network": "full",
                        "allow_large_download": False,
                    },
                    headers={"X-WGSE-Job-ID": job_id},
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
                headers={"X-WGSE-Job-ID": job_id},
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

        ok_status, launched = client.request(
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
        assert ok_status == 202 and launched["id"] == job_id
        _, done = client.request("GET", f"/jobs/{job_id}?wait=10&full=1")
        assert done["status"] == "succeeded"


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


def test_2202_download_plans_show_pinned_sizes_and_only_missing_chains(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    (library / HG18_TO_HG19_CHAIN.name).write_bytes(b"chain")
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    kits = {}
    for build in ("36", "37"):
        kits[build] = tmp_path / f"kit{build}.txt"
        kits[build].write_text(
            "# This data file generated by 23andMe\n"
            f"# human reference build {build}\n"
            "# rsid\tchromosome\tposition\tgenotype\n"
            "rs1\t1\t100\tAA\n",
            encoding="utf-8",
        )
    calls = _write_vcf(tmp_path / "calls.vcf", "GRCh38")

    def review(kind: str, identifier: str, options: dict[str, str]) -> dict:
        status, plan = client.request(
            "POST", "/downloads", {"kind": kind, "id": identifier, "options": options}
        )
        assert status == 200, plan
        return plan

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # NCBI36 -> GRCh38 goes through GRCh37; the installed first chain is not listed.
        routed = review(
            "analysis",
            "microarray/liftover",
            {"input": str(kits["36"]), "target": "38"},
        )
        assert routed["files"] == [HG19_TO_HG38_CHAIN.name]
        assert routed["download_bytes"] == HG19_TO_HG38_CHAIN.size

        t2t = review(
            "analysis",
            "microarray/liftover",
            {"input": str(kits["37"]), "target": "chm13"},
        )
        assert t2t["download_bytes"] == 6_249_927
        assert any("CC0-1.0" in term for term in t2t["licences"])

        admixture = review("analysis", "ancestry/admixture", {"input": str(calls)})
        assert admixture["download_bytes"] == ancestry_reference.APPROX_BYTES

        regulatory = review("resource", "regulatory", {})
        assert regulatory["download_bytes"] == regulatory_data.SIZE
