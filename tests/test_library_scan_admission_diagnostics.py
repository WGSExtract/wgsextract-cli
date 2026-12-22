"""Only admitted folder failures carry internal diagnostic provenance."""

from pathlib import Path

import pytest

from wgsextract_cli.server import library_scan_helper as helper
from wgsextract_cli.server.request_errors import RequestError


@pytest.mark.parametrize(
    "raw", ["relative", "~/Downloads", r"\\server\genomes", "/outside/file"]
)
def test_text_refusals_do_not_touch_filesystem(
    monkeypatch, tmp_path: Path, raw: str
) -> None:
    def forbidden(*args, **kwargs):
        pytest.fail("text-only refusal accessed the filesystem")

    with monkeypatch.context() as patch:
        patch.setattr(helper, "pin_folder", forbidden)
        patch.setattr(helper.os, "stat", forbidden)
        patch.setattr(helper.os, "lstat", forbidden)
        patch.setattr(helper.os, "open", forbidden)
        with pytest.raises(RequestError) as caught:
            helper._walk_allowed_path(raw, (tmp_path,), (), want_dir=True)
        assert caught.value.code == "path_not_allowed"
        assert not hasattr(caught.value, "admitted_folder")


def test_admitted_tilde_path_keeps_expansion(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    with pytest.raises(RequestError) as caught:
        helper._walk_allowed_path("~/missing", (tmp_path,), (), want_dir=True)
    assert caught.value.code == "not_found"
    assert caught.value.admitted_folder == {
        "path": str(tmp_path / "missing"),
        "reason": "missing",
    }
    assert "admitted_folder" not in caught.value.to_dict()


def test_admitted_regular_file_keeps_previous_error(tmp_path: Path) -> None:
    path = tmp_path / "file"
    path.write_text("synthetic")
    with pytest.raises(RequestError) as caught:
        helper._walk_allowed_path(str(path), (tmp_path,), (), want_dir=True)
    assert caught.value.code == "usage"
    assert not hasattr(caught.value, "admitted_folder")


def test_bridge_carries_only_server_generated_admission(
    monkeypatch, tmp_path: Path
) -> None:
    from wgsextract_cli.server import plan_helper

    def fail(req, ctx, guard):
        helper._walk_allowed_path("relative", (tmp_path,), (), want_dir=True)

    monkeypatch.setitem(plan_helper._ACTION_HANDLERS, "library_scan_quick", fail)
    response = plan_helper.handle_request(
        {
            "action": "library_scan_quick",
            "admitted_folder": {"path": "/outside", "reason": "link"},
        }
    )
    assert "admitted_folder" not in response["error"]

    def missing(req, ctx, guard):
        helper._walk_allowed_path(
            str(tmp_path / "missing"), (tmp_path,), (), want_dir=True
        )

    monkeypatch.setitem(plan_helper._ACTION_HANDLERS, "library_scan_quick", missing)
    response = plan_helper.handle_request({"action": "library_scan_quick"})
    assert response["error"]["admitted_folder"] == {
        "path": str(tmp_path / "missing"),
        "reason": "missing",
    }
