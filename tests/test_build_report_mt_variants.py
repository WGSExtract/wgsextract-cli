"""ClinVar input integrity in the mtDNA report table builder."""

import hashlib
import io
from pathlib import Path

import pytest

from scripts import build_report_mt_variants as builder


def test_build_rejects_clinvar_bytes_that_disagree_with_sidecar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(builder, "_fetch", lambda _: "0" * 32 + "  clinvar.vcf.gz")
    monkeypatch.setattr(
        builder.urllib.request, "urlopen", lambda *_, **__: io.BytesIO(b"new release")
    )
    monkeypatch.setattr(
        builder,
        "clinvar_records",
        lambda _: pytest.fail("unverified ClinVar reached bcftools"),
    )
    with pytest.raises(ValueError, match="MD5 mismatch"):
        builder.build("20261115")


def test_build_queries_the_downloaded_clinvar_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = b"pinned release"
    digest = hashlib.md5(data).hexdigest()
    monkeypatch.setattr(builder, "_fetch", lambda _: digest + "  clinvar.vcf.gz")
    monkeypatch.setattr(
        builder.urllib.request, "urlopen", lambda *_, **__: io.BytesIO(data)
    )
    queried = []

    def query(path):
        local = Path(path)
        queried.append(local)
        assert local.read_bytes() == data
        raise RuntimeError("stop after verified query")

    monkeypatch.setattr(builder, "clinvar_records", query)
    with pytest.raises(RuntimeError, match="stop after verified query"):
        builder.build("20261115")
    assert len(queried) == 1
    assert not queried[0].exists()
