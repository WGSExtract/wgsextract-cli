"""Catalog recommendations must follow the active library catalog."""

from wgsextract_cli.server import library_catalog


def test_3161_catalog_match_refreshes_after_catalog_change(monkeypatch):
    rows = []
    monkeypatch.setattr(library_catalog, "get_available_genomes", lambda: rows)
    signature = "3161-catalog-generation"
    assert library_catalog.match_catalog(signature, "") is None
    rows.append(
        {
            "md5": signature,
            "code": "custom",
            "final": "custom.fa",
            "url": "https://example.org/custom.fa",
        }
    )
    match = library_catalog.match_catalog(signature, "")
    assert match is not None
    assert match.named.code == "custom"
