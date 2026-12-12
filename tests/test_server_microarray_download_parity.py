"""#2609: liftOver chains and microarray targets ship with reference
bootstrap v1, so the server offers no download for them (it once offered
UCSC chains for microarray, microarray liftover and AADR runs)."""

import json
from contextvars import Context
from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import needs_tools, write_build_vcf
from tests.server_helpers import _serve
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.server.http_api import Server

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


@pytest.fixture(autouse=True)
def _reuse_packaged_templates(
    packaged_templates: Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = Server.process_request_thread

    def with_templates(self: Server, request: Any, client_address: Any) -> None:
        packaged_templates.copy().run(original, self, request, client_address)

    monkeypatch.setattr(Server, "process_request_thread", with_templates)


@needs_tools("samtools")
@pytest.mark.parametrize("build", ["GRCh37", "GRCh38"])
def test_2609_microarray_offers_no_chain_download(tmp_path: Path, build: str) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls = write_build_vcf(tmp_path / "calls.vcf", build)

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray",
                "params": {"input": str(calls), "formats": "23andme_v3,ftdna_v2y"},
            },
        )
        assert status == 200, body
        assert not any(d.get("download") for d in body.get("diagnostics", [])), body
        for kind, op in (
            ("analysis", "microarray"),
            ("analysis", "microarray/liftover"),
        ):
            status, plan = client.request(
                "POST",
                "/downloads",
                {"kind": kind, "id": op, "options": {"input": str(calls)}},
            )
            assert status >= 400, plan


def test_2609_saved_microarray_jobs_drop_their_retired_download_flag():
    from wgsextract_cli.server.operations import find

    saved = {"input": "s.bam", "download": False, "network": "off"}
    assert find("microarray").without_retired(saved) == {
        "input": "s.bam",
        "network": "off",
    }
    # Operations that still download keep the flag.
    pgs = {"input": "s.vcf", "download": False}
    assert find("health/pgs").without_retired(pgs) == pgs
