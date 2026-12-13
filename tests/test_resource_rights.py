"""Issue 864: released resource catalogs retain source-rights records."""

import csv
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

from wgsextract_cli import api
from wgsextract_cli.api.ref import RefLibraryListParams
from wgsextract_cli.core.ref_library.catalog import get_available_genomes

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src/wgsextract_cli"
ASSETS = PACKAGE / "assets"


def test_864_reference_listing_distinguishes_assembly_terms_from_mirror(tmp_path):
    result = api.ref.library_list(RefLibraryListParams(ref=tmp_path))
    genomes = result.details["genomes"]
    for row in genomes:
        assert row["terms"]["license"], row["code"]
        assert row["terms"]["license_url"].startswith("https://"), row["code"]
    t2t = next(row for row in genomes if row["code"] == "T2Tv20u")
    assert "/releases/download/" in t2t["url"]
    assert "marbl/CHM13" in t2t["terms"]["source_url"]
    assert t2t["terms"]["license"] == "CC0-1.0"
    t2t["terms"]["license"] = "locally edited"
    fresh = api.ref.library_list(RefLibraryListParams(ref=tmp_path))
    assert (
        next(
            row["terms"]["license"]
            for row in fresh.details["genomes"]
            if row["code"] == "T2Tv20u"
        )
        == "CC0-1.0"
    )
    t2t_masked = next(row for row in genomes if row["code"] == "T2Tv20")
    assert t2t_masked["url"] == (
        "https://github.com/WGSExtract/wgsextract-cli/releases/download/"
        "reference-genomes-1/chm13v2.0_maskedY.fa.gz"
    )
    assert "marbl/CHM13" in t2t_masked["terms"]["source_url"]
    assert t2t_masked["terms"]["license"] == "CC0-1.0"
    hla = next(row for row in genomes if row["code"] == "hs38DH")
    assert hla["terms"]["license"] == "unspecified"
    assert "HLA" in hla["terms"]["reason"]


def test_864_concurrent_reference_listings_both_have_terms(tmp_path, monkeypatch):
    get_available_genomes.cache_clear()
    reading_terms, resume = Event(), Event()
    real_open = Path.open

    def open_path(path, *args, **kwargs):
        if path.name == "rights.json" and not reading_terms.is_set():
            reading_terms.set()
            assert resume.wait(10)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_path)
    params = RefLibraryListParams(ref=tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(api.ref.library_list, params)
        try:
            assert reading_terms.wait(10)
            second = pool.submit(api.ref.library_list, params).result(timeout=10)
        finally:
            resume.set()
        for result in (first.result(timeout=10), second):
            assert all(row["terms"]["license_url"] for row in result.details["genomes"])


def test_864_missing_resource_rights_records() -> None:
    rights = json.loads(
        (ASSETS / "resource_terms/rights.json").read_text(encoding="utf-8")
    )
    covered: dict[str, set[str]] = {}
    for row in rights["records"]:
        label = f"{row['catalog']}: {row['entries']}"
        for field in (
            "source_url",
            "license",
            "license_url",
            "attribution",
            "restrictions",
        ):
            assert row[field].strip(), f"{label} lacks {field}"
        for field in ("source_url", "license_url"):
            url = urlsplit(row[field])
            assert url.scheme == "https" and url.netloc, f"{label}: invalid {field}"
        if "unspecified" in row["license"].lower():
            assert row.get("reason", "").strip(), f"{label} lacks an uncertainty reason"
        entries = set(row["entries"])
        assert entries, f"{label} has no catalog entries"
        seen = covered.setdefault(row["catalog"], set())
        assert not seen & entries, f"{label} has conflicting rights records"
        seen.update(entries)

    yleaf = PACKAGE / "ydna/yleaf_native"
    trees = json.loads((yleaf / "trees.json").read_text(encoding="utf-8"))["trees"]
    ont = json.loads(
        (ROOT / "docs/data/ont_hg002_manifest.json").read_text(encoding="utf-8")
    )
    with (ASSETS / "reference/seed_genomes.csv").open(
        newline="", encoding="utf-8"
    ) as file:
        genomes = {row["Pyth Code"] for row in csv.DictReader(file)}
    for catalog, entries in {
        "reference": genomes,
        "clair3": set(
            json.loads((ASSETS / "clair3/models.json").read_text(encoding="utf-8"))[
                "models"
            ]
        ),
        "yleaf-archive": set(
            json.loads((yleaf / "data_manifest.json").read_text(encoding="utf-8"))[
                "archives"
            ]
        ),
        "yleaf-tree": {
            entry
            for name, tree in trees.items()
            for entry in (f"{name}/{module}" for module in tree.get("modules", {}))
        }
        | {name for name, tree in trees.items() if tree["data"] == "yleaf"},
        "report-gene-list": set(
            json.loads((ASSETS / "report/gene_lists.json").read_text(encoding="utf-8"))[
                "lists"
            ]
        ),
        "ont-hg002": {
            ont["source"]["name"],
            Path(urlsplit(ont["source"]["index"]).path).name,
            *(item["name"] for item in ont["assets"] + ont["truth"]),
        },
    }.items():
        assert not entries - covered[catalog], (
            f"{catalog}: missing rights for {entries - covered[catalog]}"
        )

    mirrors = json.loads((ASSETS / "resource_mirrors.json").read_text(encoding="utf-8"))
    for row in mirrors["resources"]:
        for field in (
            "upstream_url",
            "licence",
            "licence_url",
            "attribution",
            "reason",
        ):
            assert row[field].strip(), f"{row['id']} lacks {field}"
