"""Safety guards on shared My Genomes catalog writes from the New UI Library."""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from tests.server_helpers import TOKEN, Client, _serve
from tests.test_server_library import _choice, _inventory
from wgsextract_cli.core.config import get_config_path
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
from wgsextract_cli.core.mygenomes.catalog import load_entry
from wgsextract_cli.server import library_mygenomes_writes
from wgsextract_cli.server.http_api import Server
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.operations import PathGuard


def _register(client: Client, root: str, relative: str, name: str) -> dict[str, Any]:
    status, receipt = client.request(
        "POST",
        "/library/register",
        {
            **_choice(client, root, relative),
            "name": name,
            "version": _inventory(client)["version"],
        },
    )
    assert status == 200, receipt
    return receipt


def _entry_folder(mygenomes: Path) -> Path:
    [config] = mygenomes.glob(f"*/{GENOME_CONFIG_NAME}")
    return config.parent


def _set_origin(client: Client, file_id: str, origin: str) -> tuple[int, Any]:
    return client.request(
        "POST",
        f"/library/files/{file_id}/origin",
        {"version": _inventory(client)["version"], "origin": origin},
    )


@pytest.fixture
def shared(tmp_path: Path) -> tuple[Path, Path]:
    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    browse = tmp_path / "browse"
    (browse / "wgse").mkdir(parents=True)
    (browse / "wgse" / "sample.bam").write_bytes(b"sample-bam")
    return mygenomes, browse


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink")
def test_origin_write_refuses_symlinked_shared_catalog(
    tmp_path: Path, shared: tuple[Path, Path]
) -> None:
    mygenomes, browse = shared
    with _serve(
        tmp_path, [mygenomes, browse], browse_roots=[browse], mygenomes_root=mygenomes
    ) as client:
        root = client.request("GET", "/browse")[1]["entries"][0]["root"]
        receipt = _register(client, root, "wgse/sample.bam", "Jane")
        config = _entry_folder(mygenomes) / GENOME_CONFIG_NAME
        outside = tmp_path / "outside.toml"
        outside.write_bytes(config.read_bytes())
        config.unlink()
        os.symlink(outside, config)
        before = outside.read_bytes()

        status, reply = _set_origin(client, receipt["file_id"], "lab")

    assert (status, reply["error"]["code"]) == (403, "path_not_allowed")
    assert outside.read_bytes() == before


def test_origin_write_refuses_online_only_shared_catalog(
    tmp_path: Path, shared: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    mygenomes, browse = shared
    with _serve(
        tmp_path, [mygenomes, browse], browse_roots=[browse], mygenomes_root=mygenomes
    ) as client:
        root = client.request("GET", "/browse")[1]["entries"][0]["root"]
        receipt = _register(client, root, "wgse/sample.bam", "Jane")
        config = _entry_folder(mygenomes) / GENOME_CONFIG_NAME
        before = config.read_bytes()
        config_inode = config.stat().st_ino
        monkeypatch.setattr(
            library_mygenomes_writes,
            "is_cloud_offline",
            lambda info: info.st_ino == config_inode,
        )

        status, reply = _set_origin(client, receipt["file_id"], "lab")

    assert (status, reply["error"]["code"]) == (409, "online_only")
    assert config.read_bytes() == before


def test_registering_to_another_person_keeps_catalogued_lab_origin(
    tmp_path: Path, shared: tuple[Path, Path]
) -> None:
    mygenomes, browse = shared
    sample = browse / "wgse" / "sample.bam"
    with _serve(
        tmp_path, [mygenomes, browse], browse_roots=[browse], mygenomes_root=mygenomes
    ) as client:
        root = client.request("GET", "/browse")[1]["entries"][0]["root"]
        first = _register(client, root, "wgse/sample.bam", "Jane")
        assert _set_origin(client, first["file_id"], "lab")[0] == 200

        second = _register(client, root, "wgse/sample.bam", "Bob")
        people = {person["name"]: person for person in _inventory(client)["people"]}

    assert second["person_id"] != first["person_id"]
    assert [item["origin"] for item in people["Bob"]["files"]] == ["lab"]
    bob = load_entry(mygenomes / "Bob", "Bob")
    record = bob.find(sample)
    assert record is not None and record.origin == "lab"


def test_removing_a_shared_person_keeps_external_file_provenance(
    tmp_path: Path, shared: tuple[Path, Path]
) -> None:
    mygenomes, browse = shared
    sample = browse / "wgse" / "sample.bam"
    with _serve(
        tmp_path, [mygenomes, browse], browse_roots=[browse], mygenomes_root=mygenomes
    ) as client:
        root = client.request("GET", "/browse")[1]["entries"][0]["root"]
        receipt = _register(client, root, "wgse/sample.bam", "Jane")
        assert _set_origin(client, receipt["file_id"], "lab")[0] == 200
        status, _ = client.request(
            "POST",
            f"/library/people/{receipt['person_id']}/remove",
            {"version": _inventory(client)["version"], "confirmed": True},
        )
        assert status == 200
        inventory = _inventory(client)

    assert "Jane" not in {person["name"] for person in inventory["people"]}
    listed = [
        item
        for person in inventory["people"]
        for item in person["files"]
        if item["id"] == receipt["file_id"]
    ]
    assert [item["origin"] for item in listed] == ["lab"]
    jane = load_entry(mygenomes / "Jane", "Jane")
    assert jane.removed
    record = jane.find(sample)
    assert record is not None and record.origin == "lab"
    assert sample.is_file()


def test_shared_catalog_routes_refuse_a_remote_server(tmp_path: Path) -> None:
    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    manager = JobManager(
        tmp_path / "state" / "jobs", config_path=get_config_path(), allowed=[mygenomes]
    )
    server = Server(
        0,
        TOKEN,
        manager,
        PathGuard([mygenomes]),
        browse_guard=PathGuard([mygenomes]),
        mygenomes_root=mygenomes,
    )
    server.loopback = False
    server.allowed_hosts = frozenset({server.bind_url.removeprefix("http://")})
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        client = Client(server.url)
        file_route = f"/library/files/{'0' * 64}"
        for route, body in (
            ("/library/scan", {"path": str(mygenomes)}),
            ("/library/import", {"version": "0" * 64, "plan": {}}),
            (f"{file_route}/origin", {"version": "0" * 64, "origin": "lab"}),
            (f"{file_route}/person", {"version": "0" * 64, "name": "Remote"}),
        ):
            status, reply = client.request("POST", route, body)
            assert (status, reply["error"]["code"]) == (403, "library_read_only")
    finally:
        server.shutdown()
        server.server_close()
        manager.shutdown()
