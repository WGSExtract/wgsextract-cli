"""Release catalogs must cover the releasing app, not only the content."""

import copy
import json

import pytest

from scripts import data_catalog as builder
from tests.test_data_catalog import _sample_catalog


@pytest.mark.parametrize("newer", [False, True])
def test_release_does_not_reuse_incompatible_entries(monkeypatch, newer):
    current = _sample_catalog()
    existing = copy.deepcopy(current)
    for entry in [*existing["data_packs"].values(), *existing["genomes"]]:
        entry["min_app_version"] = "0.19.0"
    if newer:
        existing["data_packs"]["bootstrap"]["version"] = "9.0.0"
        existing["genomes"][0]["revision"] = 2
    monkeypatch.setattr(builder, "build_catalog", lambda **kwargs: current)
    status, created, _ = builder.sync_release_catalog(
        tag="v0.18.1", existing_bytes=json.dumps(existing).encode()
    )
    assert status == "create"
    assert (
        created["data_packs"]["bootstrap"]["version"]
        == current["data_packs"]["bootstrap"]["version"]
    )
    assert created["genomes"][0].get("revision", 1) == 1
    assert all(
        builder.data_catalog.is_app_compatible(e, app_version="0.18.1")
        for e in [*created["data_packs"].values(), *created["genomes"]]
    )
    status, _, _ = builder.sync_release_catalog(
        tag="v0.19.1", existing_bytes=json.dumps(existing).encode()
    )
    assert status == "reuse"
