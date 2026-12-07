"""A folder scan and import inside the My Genomes library propose and record
each file's current origin, never "generated" just for being in the library."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.server_helpers import _serve
from tests.test_server_library import _inventory
from wgsextract_cli.core.mygenomes.catalog import create_entry, load_entry
from wgsextract_cli.core.mygenomes.library import entries
from wgsextract_cli.core.mygenomes.plan import add_files, apply_plan, catalog_file
from wgsextract_cli.core.mygenomes.scan import scan


def _legacy_lab_bam(library: Path) -> Path:
    """An older --genome folder (no catalog) holding the lab's BAM."""
    bam = library / "Jane" / "Jane.bam"
    bam.parent.mkdir(parents=True)
    bam.write_bytes(b"jane-bam")
    return bam


def _proposed(plan: dict[str, Any]) -> dict[str, str]:
    return {
        Path(f["path"]).name: f["origin"]
        for item in plan["entries"] + plan["singlets"]
        for f in item["files"]
    }


def test_scan_inside_the_library_proposes_current_origins(tmp_path: Path) -> None:
    library = tmp_path / "library"
    _legacy_lab_bam(library)
    made = create_entry("Bob", "genome", library)
    lab_output = made.folder / "wgse" / "bob_lab.bam"
    lab_output.parent.mkdir()
    lab_output.write_bytes(b"bob-bam")
    output = made.folder / "bob_made.vcf.gz"
    output.write_bytes(b"bob-vcf")
    add_files(made, [catalog_file(lab_output, library, origin="lab")])
    made.save()

    plan = scan([library / "Jane", made.folder], entries(library), library)

    assert _proposed(plan) == {
        "Jane.bam": "lab",
        "bob_lab.bam": "lab",
        "bob_made.vcf.gz": "generated",
    }


def test_import_without_an_origin_keeps_the_current_origin(tmp_path: Path) -> None:
    library = tmp_path / "library"
    bam = _legacy_lab_bam(library)
    plan = {
        "schema": "wgsextract.mygenomes-plan/1",
        "entries": [{"name": "Bob", "files": [{"path": str(bam), "role": ""}]}],
    }

    apply_plan(plan, library)

    record = load_entry(library / "Bob", "Bob").find(bam)
    assert record is not None and record.origin == "lab"


def test_new_ui_scan_and_import_keep_a_legacy_lab_file_lab(tmp_path: Path) -> None:
    library = tmp_path / "mygenomes"
    bam = _legacy_lab_bam(library)
    with _serve(
        tmp_path, [library], browse_roots=[library], mygenomes_root=library
    ) as client:
        status, scanned = client.request(
            "POST", "/library/scan", {"path": str(library / "Jane")}
        )
        assert status == 200, scanned
        assert _proposed(scanned) == {"Jane.bam": "lab"}
        for item in scanned["entries"]:
            item["name"] = "Bob"
        status, imported = client.request(
            "POST",
            "/library/import",
            {"version": _inventory(client)["version"], "plan": scanned},
        )
        assert status == 200, imported
        people = {p["name"]: p for p in _inventory(client)["people"]}

    assert [f["origin"] for f in people["Bob"]["files"]] == ["lab"]
    record = load_entry(library / "Bob", "Bob").find(bam)
    assert record is not None and record.origin == "lab"
