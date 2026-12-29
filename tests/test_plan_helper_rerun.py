"""Rerun preflight errors must recommend supported public daemon requests."""

from pathlib import Path

from wgsextract_cli.server import plan_helper


def test_prepare_rerun_download_confirmation_advises_ticket_exchange(
    tmp_path: Path,
) -> None:
    response = plan_helper.handle_request(
        {
            "action": "prepare_rerun",
            "job": {
                "id": "interrupted-download",
                "op": "data/get",
                "status": "interrupted",
                "params": {"dataset": "vep", "network": "full"},
            },
            "offline": True,
            "context": {"allowed": [str(tmp_path)], "network": "off"},
        }
    )
    assert response["ok"] is False
    assert response["error"]["status"] == 403
    assert response["error"]["code"] == "download_confirmation_required"
    # The daemon relays this advice verbatim; it must not recommend download=1.
    assert response["error"]["message"] == (
        "Request this transfer with resume=1, then approve the download."
    )
