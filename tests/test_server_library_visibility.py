"""Registry edit recovery and platform-specific file identity over the HTTP API."""

import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from tests.server_helpers import Client, _serve
from tests.server_helpers import work as work
from tests.test_server_library import _choice, _inventory
from tests.test_server_library import client as client


@pytest.mark.skipif(sys.platform != "darwin", reason="Native APFS root aliases")
def test_1994_macos_alias_cannot_relist_a_hidden_file(
    tmp_path: Path, work: Path
) -> None:
    sample = work / "Sample"
    sample.mkdir()
    (sample / "fixture.bam").touch()
    alias = work / "sAMpLe"
    if not alias.is_dir():
        pytest.skip("This folder is case-sensitive")
    with _serve(tmp_path, [alias]) as client:
        initial = _inventory(client)
        [file] = initial["people"][0]["files"]
        route = f"/library/files/{file['id']}/visibility"
        assert (
            client.request(
                "POST",
                route,
                {"version": initial["version"], "confirmed": True, "listed": False},
            )[0]
            == 200
        )
    with _serve(tmp_path, [work]) as client:
        assert not any(person["files"] for person in _inventory(client)["people"])
        assert (
            _inventory(client, including_unlisted=True)["unlisted"][0]["id"]
            == file["id"]
        )


def test_1994_undo_after_a_truncated_scan_does_not_override_automatic_grouping(
    tmp_path: Path, work: Path
) -> None:
    sample, noise = work / "sample", work / "noise"
    sample.mkdir()
    noise.mkdir()
    (sample / "fixture.bam").touch()
    with _serve(tmp_path, [sample, noise]) as client:
        initial = _inventory(client)
        [person] = initial["people"]
        [file] = person["files"]
        route = f"/library/files/{file['id']}/visibility"
        assert (
            client.request(
                "POST",
                route,
                {"version": initial["version"], "confirmed": True, "listed": False},
            )[0]
            == 200
        )
        for index in range(2_050):
            (noise / f"{index}.bam").touch()
        limited = _inventory(client, including_unlisted=True)
        assert limited["truncated"]
        assert limited["unlisted"][0]["id"] == file["id"]
        assert (
            client.request(
                "POST",
                route,
                {"version": limited["version"], "confirmed": True, "listed": True},
            )[0]
            == 200
        )
        assert [item["id"] for item in _inventory(client)["unassigned"]] == [file["id"]]
    with _serve(tmp_path, [sample]) as client:
        assert _inventory(client)["people"] == [person]


def test_1994_new_person_does_not_reuse_a_renamed_person(
    client: Client, work: Path
) -> None:
    genome = work / "fixture.bam"
    genome.touch()
    _, listing = client.request("GET", "/browse")
    choice = _choice(client, listing["entries"][0]["root"], genome.name)

    def create() -> tuple[int, Any]:
        return client.request(
            "POST",
            "/library/register",
            {
                **choice,
                "name": "Original name",
                "version": _inventory(client)["version"],
            },
        )

    status, first = create()
    assert status == 200
    assert (
        client.request(
            "POST",
            f"/library/people/{first['person_id']}",
            {"version": _inventory(client)["version"], "name": "Renamed", "note": ""},
        )[0]
        == 200
    )
    status, second = create()
    assert status == 200
    assert second["person_id"] != first["person_id"]
    assert _inventory(client)["people"][0]["name"] == "Original name"


@pytest.mark.skipif(os.name != "nt", reason="Native Windows case aliases")
def test_1994_windows_alias_cannot_leave_a_second_library_row(
    client: Client, work: Path
) -> None:
    folder = work / "Sample"
    folder.mkdir()
    (folder / "synthetic.bam").touch()
    if not (work / "sAMpLe").is_dir():
        pytest.skip("This folder is case-sensitive")
    _, listing = client.request("GET", "/browse")
    choice = _choice(client, listing["entries"][0]["root"], "sAMpLe/synthetic.bam")
    status, registered = client.request(
        "POST",
        "/library/register",
        {**choice, "name": "Assigned once", "version": _inventory(client)["version"]},
    )
    assert status == 200
    inventory = _inventory(client)
    assert [
        file["id"] for person in inventory["people"] for file in person["files"]
    ] == [registered["file_id"]]
    assert (
        client.request(
            "POST",
            f"/library/files/{registered['file_id']}/visibility",
            {"version": inventory["version"], "confirmed": True, "listed": False},
        )[0]
        == 200
    )
    assert not any(person["files"] for person in _inventory(client)["people"])


def test_1994_stale_edits_and_replaced_files_do_not_get_overwritten(
    client: Client, work: Path
) -> None:
    genome = work / "synthetic.cram"
    genome.write_bytes(b"old")
    first = _inventory(client)
    [person] = first["people"]
    [file] = person["files"]
    edit_route = f"/library/people/{person['id']}"

    def rename(name: str) -> tuple[int, Any]:
        return client.request(
            "POST", edit_route, {"version": first["version"], "name": name, "note": ""}
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        edits = list(pool.map(rename, ["One", "Two"]))
    assert sorted(status for status, _ in edits) == [200, 409]
    assert (
        next(reply for status, reply in edits if status == 409)["error"]["code"]
        == "library_changed"
    )
    current = _inventory(client)
    assert current["people"][0]["name"] == ("One" if edits[0][0] == 200 else "Two")
    genome.write_bytes(b"replacement")
    status, conflict = client.request(
        "POST",
        f"/library/files/{file['id']}/visibility",
        {"version": current["version"], "confirmed": True, "listed": False},
    )
    assert (status, conflict["error"]["code"]) == (409, "library_changed")
    assert (
        _inventory(client, including_unlisted=True)["people"][0]["files"][0][
            "size_bytes"
        ]
        == 11
    )


def test_1994_library_edits_cannot_write_state_in_an_allowed_folder(work: Path) -> None:
    (work / "synthetic.bam").touch()
    with _serve(work, [work]) as client:
        inventory = _inventory(client)
        [person] = inventory["people"]
        status, reply = client.request(
            "POST",
            f"/library/people/{person['id']}",
            {"version": inventory["version"], "name": "Example", "note": ""},
        )
        assert (status, reply["error"]["code"]) == (403, "library_read_only")
    assert not (work / "state" / "library.json").exists()
