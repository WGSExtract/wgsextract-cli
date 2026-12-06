"""Regression tests for preflight/disclosure parity with command runners."""

import json
from pathlib import Path

from tests.htslib_helpers import needs_htslib, write_fasta
from tests.server_helpers import _serve
from wgsextract_cli.core import aadr_resources
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.microarray.targets import HG19_TO_HG38_CHAIN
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
                    "op": "lineage/y-haplogroup",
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
                "id": "lineage/y-haplogroup",
                "label": "Yleaf tree and marker tables",
            }

            # Review discloses polarity archive, folder, combined size and CC-BY-SA licence.
            status, plan = client.request(
                "POST",
                "/downloads",
                {
                    "kind": "analysis",
                    "id": "lineage/y-haplogroup",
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
                    "op": "lineage/y-haplogroup",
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
                    "id": "lineage/y-haplogroup",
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
                    "op": "lineage/y-haplogroup",
                    "params": {"input": str(calls), "tree": tree_id, "build": "hg38"},
                },
            )
            assert status == 200
            assert not any(
                d["code"] == "analysis_data_missing" for d in ready_body["diagnostics"]
            )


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
        assert status == 409 and refused["error"]["code"] == "job_rerun_original_tool"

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
