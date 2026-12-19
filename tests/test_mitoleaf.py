"""Issue 2167: opt-in, pinned installation of the published mitoLEAF table."""

import hashlib
import json
from pathlib import Path

import pytest

from wgsextract_cli import api
from wgsextract_cli.api.data import (
    DataCheckParams,
    DataGetParams,
    DataRemoveParams,
)
from wgsextract_cli.commands.ref.status import _mitoleaf_status
from wgsextract_cli.core import mitoleaf
from wgsextract_cli.core.execution_context import bound
from wgsextract_cli.core.network_policy import DownloadRequired
from wgsextract_cli.core.utils import WGSExtractError


@pytest.fixture
def synthetic_table(monkeypatch):
    """Installer tests need bytes, not a redistributed copy of the dataset."""
    payload = b"synthetic mitoLEAF reference payload\n"
    monkeypatch.setattr(mitoleaf, "SIZE", len(payload))
    monkeypatch.setattr(mitoleaf, "SHA256", hashlib.sha256(payload).hexdigest())
    return payload


def test_mitoleaf_missing_table_requires_download_permission(tmp_path):
    with bound(allow_downloads=False):
        with pytest.raises(DownloadRequired, match="data get mitoleaf"):
            mitoleaf.ensure_table(tmp_path)
    assert not (tmp_path / "mitoleaf").exists()


def test_mitoleaf_get_check_remove_and_offline_reuse(
    tmp_path, monkeypatch, synthetic_table
):
    downloads = []

    def download(url, dest, **kwargs):
        downloads.append(url)
        Path(dest).write_bytes(synthetic_table)
        return True

    monkeypatch.setattr(mitoleaf, "download_file", download)
    installed = api.data.get(DataGetParams(dataset="mitoleaf", ref=tmp_path))
    assert installed.exit_code == 0
    path = mitoleaf.table_path(tmp_path)
    assert path.read_bytes() == synthetic_table
    assert downloads == [mitoleaf.URL]
    assert _mitoleaf_status(str(tmp_path))["installed"] is True
    with bound(allow_downloads=False):
        assert mitoleaf.ensure_table(tmp_path) == path
    assert downloads == [mitoleaf.URL]
    checked = api.data.check(DataCheckParams(dataset="mitoleaf", ref=tmp_path))
    assert checked.exit_code == 0
    removed = api.data.remove(DataRemoveParams(dataset="mitoleaf", ref=tmp_path))
    assert removed.exit_code == 0
    assert not path.exists()
    assert _mitoleaf_status(str(tmp_path))["installed"] is False


def test_mitoleaf_corrupt_table_is_not_repaired_without_permission(
    tmp_path, synthetic_table
):
    path = mitoleaf.table_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"!" * len(synthetic_table))
    with bound(allow_downloads=False):
        with pytest.raises(DownloadRequired):
            mitoleaf.ensure_table(tmp_path)
    assert path.read_bytes() == b"!" * len(synthetic_table)
    result = api.data.check(
        DataCheckParams(dataset="mitoleaf", ref=tmp_path), check=False
    )
    assert result.exit_code != 0
    assert result.error is not None
    assert "SHA-256" in result.error.message


def test_mitoleaf_failed_download_does_not_claim_installation(tmp_path, monkeypatch):
    monkeypatch.setattr(mitoleaf, "download_file", lambda *a, **k: False)
    with bound(allow_downloads=True):
        with pytest.raises(WGSExtractError, match="Cannot download"):
            mitoleaf.ensure_table(tmp_path)
    assert _mitoleaf_status(str(tmp_path))["installed"] is False


def test_mitoleaf_bad_download_fails_verification(tmp_path, monkeypatch):
    def download(url, dest, **kwargs):
        Path(dest).write_bytes(b"invalid spreadsheet")
        return True

    monkeypatch.setattr(mitoleaf, "download_file", download)
    with bound(allow_downloads=True):
        with pytest.raises(WGSExtractError, match="failed verification"):
            mitoleaf.ensure_table(tmp_path)


def test_mitoleaf_rights_identify_pinned_version_and_credit():
    rights = (
        Path(__file__).parents[1]
        / "src/wgsextract_cli/assets/resource_terms/rights.json"
    )
    record = next(
        r
        for r in json.loads(rights.read_text())["records"]
        if r["catalog"] == "mitoleaf"
    )
    assert record["entries"] == [mitoleaf.VERSION]
    assert record["license"] == "CC-BY-4.0"
    assert mitoleaf.VERSION in record["source_url"]
    assert "15124030" in mitoleaf.CREDIT
    assert "Huber" in record["attribution"]
