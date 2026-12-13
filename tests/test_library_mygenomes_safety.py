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
from wgsextract_cli.core.mygenomes.catalog import Entry, create_entry, load_entry
from wgsextract_cli.core.mygenomes.library import entries as mygenomes_entries
from wgsextract_cli.core.mygenomes.plan import add_files, catalog_file
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.server import library_mygenomes, library_mygenomes_writes
from wgsextract_cli.server.http_api import Server
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.library import _id
from wgsextract_cli.server.library_registry import Registry
from wgsextract_cli.server.operations import PathGuard, RequestError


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


def _people(client: Client) -> dict[str, dict[str, Any]]:
    return {person["name"]: person for person in _inventory(client)["people"]}


def _assert_registered_lab_stays_protected(
    client: Client, receipt: dict[str, Any], sample: Path, catalog: Path
) -> None:
    """``sample``, registered to Bob, stays lab in his catalog and in removals."""
    [listed] = _people(client)["Bob"]["files"]
    assert listed["origin"] == "lab"
    bob = load_entry(catalog, "Bob")
    record = bob.find(sample)
    assert record is not None and record.origin == "lab"
    person_id = receipt["person_id"]
    status, preview = client.request(
        "GET", f"/library/people/{person_id}/removable-outputs"
    )
    assert status == 200
    assert preview["files"] == []
    status, refused = client.request(
        "POST",
        f"/library/people/{person_id}/remove",
        {
            "version": preview["version"],
            "confirmed": True,
            "delete_outputs": True,
            "delete_file_ids": [listed["id"]],
        },
    )
    assert (status, refused["error"]["code"]) == (403, "lab_file_protected")
    assert sample.is_file()


def test_registering_a_legacy_folder_lab_file_keeps_it_lab(tmp_path: Path) -> None:
    mygenomes = tmp_path / "mygenomes"
    sample = mygenomes / "Jane" / "Jane.bam"
    sample.parent.mkdir(parents=True)
    sample.write_bytes(b"jane-bam")
    with _serve(
        tmp_path,
        [mygenomes],
        browse_roots=[mygenomes],
        mygenomes_root=mygenomes,
        allow_destructive=True,
    ) as client:
        [jane_file] = _people(client)["Jane"]["files"]
        assert jane_file["origin"] == "lab"
        root = client.request("GET", "/browse")[1]["entries"][0]["root"]

        receipt = _register(client, root, "Jane/Jane.bam", "Bob")

        _assert_registered_lab_stays_protected(
            client, receipt, sample, mygenomes / "Bob"
        )


def test_registering_a_registry_only_lab_mark_keeps_it_lab(
    tmp_path: Path, shared: tuple[Path, Path]
) -> None:
    mygenomes, browse = shared
    sample = browse / "wgse" / "sample.bam"
    with _serve(
        tmp_path,
        [mygenomes, browse],
        browse_roots=[browse],
        mygenomes_root=mygenomes,
        allow_destructive=True,
    ) as client:
        # The browse root is a folder person with no catalog of its own.
        [scanned] = _people(client)["Browse"]["files"]
        assert scanned["origin"] == "generated"
        status, _ = client.request(
            "POST",
            "/library/files/origin",
            {
                "version": _inventory(client)["version"],
                "file_ids": [scanned["id"]],
                "origin": "lab",
            },
        )
        assert status == 200
        assert not list(tmp_path.rglob(GENOME_CONFIG_NAME))
        root = client.request("GET", "/browse")[1]["entries"][0]["root"]

        receipt = _register(client, root, "wgse/sample.bam", "Bob")

        _assert_registered_lab_stays_protected(
            client, receipt, sample, mygenomes / "Bob"
        )


def test_migrating_a_registry_only_lab_mark_keeps_it_lab(
    shared: tuple[Path, Path],
) -> None:
    mygenomes, browse = shared
    sample = browse / "wgse" / "sample.bam"
    file_id = "f" * 64
    registry = Registry(
        assignments={
            file_id: {
                "person": "p" * 32,
                "name": "Bob",
                "fingerprint": "unused",
                "location": str(sample),
            }
        },
        origins={file_id: "lab"},
    )

    assert library_mygenomes_writes.migrate_registry_to_mygenomes(mygenomes, registry)

    assert registry.assignments == {}
    record = load_entry(mygenomes / "Bob", "Bob").find(sample)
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


def _config_only_person(folder: Path, body: str) -> str:
    """A person whose entry folder holds only its catalog; returns its ID."""
    folder.mkdir(parents=True)
    (folder / GENOME_CONFIG_NAME).write_text(body, encoding="utf-8")
    return _id(library_mygenomes.canonical_dir(folder))


def _remove_person(mygenomes: Path, person_id: str) -> None:
    library_mygenomes_writes.edit_person_in_mygenomes(
        mygenomes, person_id, {"removed": True}
    )


def test_removing_a_person_keeps_an_online_only_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mygenomes = tmp_path / "mygenomes"
    person_id = _config_only_person(mygenomes / "Jane", '[entry]\nname = "Jane"\n')
    config = mygenomes / "Jane" / GENOME_CONFIG_NAME
    config_inode = config.stat().st_ino
    monkeypatch.setattr(
        library_mygenomes_writes,
        "is_cloud_offline",
        lambda info: info.st_ino == config_inode,
    )

    with pytest.raises(RequestError) as refused:
        _remove_person(mygenomes, person_id)

    assert (refused.value.status, refused.value.code) == (409, "online_only")
    assert config.is_file()


def test_removing_a_person_keeps_a_structurally_invalid_catalog(
    tmp_path: Path,
) -> None:
    mygenomes = tmp_path / "mygenomes"
    body = 'files = true\n[entry]\nname = "Jane"\n'
    person_id = _config_only_person(mygenomes / "Jane", body)

    with pytest.raises(RequestError) as refused:
        _remove_person(mygenomes, person_id)

    assert (refused.value.status, refused.value.code) == (409, "conflict")
    assert (mygenomes / "Jane" / GENOME_CONFIG_NAME).read_text() == body


def test_removing_a_person_keeps_an_unparseable_catalog(tmp_path: Path) -> None:
    mygenomes = tmp_path / "mygenomes"
    body = '[entry\nname = "Jane"\n'
    person_id = _config_only_person(mygenomes / "Jane", body)

    # The route maps this to a 409 (catalog_error).
    with pytest.raises(WGSExtractError):
        _remove_person(mygenomes, person_id)

    assert (mygenomes / "Jane" / GENOME_CONFIG_NAME).read_text() == body


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink")
def test_removing_a_person_keeps_a_symlinked_catalog(tmp_path: Path) -> None:
    mygenomes = tmp_path / "mygenomes"
    outside = tmp_path / "outside.toml"
    outside.write_text('[entry]\nname = "Jane"\n', encoding="utf-8")
    (mygenomes / "Jane").mkdir(parents=True)
    os.symlink(outside, mygenomes / "Jane" / GENOME_CONFIG_NAME)
    person_id = _id(library_mygenomes.canonical_dir(mygenomes / "Jane"))

    with pytest.raises(RequestError) as refused:
        _remove_person(mygenomes, person_id)

    assert (refused.value.status, refused.value.code) == (403, "path_not_allowed")
    assert (mygenomes / "Jane" / GENOME_CONFIG_NAME).is_symlink()
    assert outside.is_file()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink")
def test_removing_a_person_does_not_follow_a_symlinked_entry_folder(
    tmp_path: Path,
) -> None:
    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    outside = tmp_path / "outside" / "Jane"
    _config_only_person(outside, '[entry]\nname = "Jane"\n')
    os.symlink(outside, mygenomes / "Jane", target_is_directory=True)
    [entry] = mygenomes_entries(mygenomes)
    person_id = _id(library_mygenomes.canonical_dir(entry.folder))

    with pytest.raises(RequestError) as refused:
        _remove_person(mygenomes, person_id)

    assert (refused.value.status, refused.value.code) == (403, "path_not_allowed")
    assert (outside / GENOME_CONFIG_NAME).is_file()


def _lab_record_in_alice(mygenomes: Path, sample: Path) -> Path:
    """Alice's catalog records the external ``sample`` as lab; returns her folder."""
    alice = create_entry("Alice", "genome", mygenomes)
    add_files(alice, [catalog_file(sample, mygenomes, origin="lab")])
    alice.save()
    return alice.folder


def _alice_origin(folder: Path, sample: Path) -> str | None:
    record = load_entry(folder, "Alice").find(sample)
    return record.origin if record is not None else None


def _alice_online_only(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    config_inode = (folder / GENOME_CONFIG_NAME).stat().st_ino
    monkeypatch.setattr(
        library_mygenomes_writes,
        "is_cloud_offline",
        lambda info: info.st_ino == config_inode,
    )


def test_registration_saves_the_new_owner_before_releasing_the_old_record(
    shared: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    mygenomes, browse = shared
    sample = browse / "wgse" / "sample.bam"
    alice = _lab_record_in_alice(mygenomes, sample)
    bob = create_entry("Bob", "genome", mygenomes)
    bob_id = _id(library_mygenomes.canonical_dir(bob.folder))
    save = Entry.save

    def save_failing_for_bob(entry: Entry) -> None:
        if entry.folder.name == "Bob":
            raise OSError("disk full")
        save(entry)

    monkeypatch.setattr(Entry, "save", save_failing_for_bob)
    with pytest.raises(RequestError) as failed:
        library_mygenomes_writes.register_in_mygenomes(
            mygenomes, sample, person_id=bob_id, name="Bob"
        )

    assert (failed.value.status, failed.value.code) == (500, "catalog_save_failed")
    assert _alice_origin(alice, sample) == "lab"


def test_registering_to_a_new_person_checks_every_catalog_first(
    shared: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    mygenomes, browse = shared
    sample = browse / "wgse" / "sample.bam"
    alice = _lab_record_in_alice(mygenomes, sample)
    _alice_online_only(monkeypatch, alice)

    with pytest.raises(RequestError) as refused:
        library_mygenomes_writes.register_in_mygenomes(
            mygenomes, sample, person_id=None, name="Carol"
        )

    assert (refused.value.status, refused.value.code) == (409, "online_only")
    assert not (mygenomes / "Carol").exists()
    assert _alice_origin(alice, sample) == "lab"


def test_moving_to_a_new_person_checks_the_source_catalog_first(
    shared: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    mygenomes, browse = shared
    sample = browse / "wgse" / "sample.bam"
    alice = _lab_record_in_alice(mygenomes, sample)
    _alice_online_only(monkeypatch, alice)
    file_id = _id(library_mygenomes.canonical_dir(sample.parent) / sample.name)

    with pytest.raises(RequestError) as refused:
        library_mygenomes_writes.move_mygenomes_file_person(
            mygenomes, file_id, new_name="Carol"
        )

    assert (refused.value.status, refused.value.code) == (409, "online_only")
    assert not (mygenomes / "Carol").exists()
    assert _alice_origin(alice, sample) == "lab"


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
        cases = (
            ("/library/scan", {"path": str(mygenomes)}),
            ("/library/import", {"version": "0" * 64, "plan": {}}),
            (f"{file_route}/origin", {"version": "0" * 64, "origin": "lab"}),
            (f"{file_route}/person", {"version": "0" * 64, "name": "Remote"}),
        )
        # Repeat across connections so unread POST bodies cannot trigger TCP RST
        # on Windows before the client reads the 403 (#2336).
        for _ in range(8):
            for route, body in cases:
                status, reply = client.request("POST", route, body)
                assert (status, reply["error"]["code"]) == (403, "library_read_only")
    finally:
        server.shutdown()
        server.server_close()
        manager.shutdown()


def test_an_unreadable_shared_catalog_lists_the_rest_and_blocks_deletion(
    tmp_path: Path,
) -> None:
    mygenomes = tmp_path / "mygenomes"
    jane = create_entry("Jane", "genome", mygenomes)
    (jane.folder / "jane.bam").write_bytes(b"jane-bam")
    broken = mygenomes / "Broken"
    broken.mkdir()
    output = broken / "wgse" / "broken_out.vcf.gz"
    output.parent.mkdir()
    output.write_bytes(b"broken-vcf")
    (broken / GENOME_CONFIG_NAME).write_text("[entry\n", encoding="utf-8")
    with _serve(
        tmp_path,
        [mygenomes],
        browse_roots=[mygenomes],
        mygenomes_root=mygenomes,
        allow_destructive=True,
    ) as client:
        people = _people(client)
        assert [f["name"] for f in people["Jane"]["files"]] == ["jane.bam"]
        assert "catalog_unreadable" not in people["Jane"]
        assert people["Broken"]["catalog_unreadable"] is True
        [listed] = people["Broken"]["files"]
        person_id = people["Broken"]["id"]
        status, preview = client.request(
            "GET", f"/library/people/{person_id}/removable-outputs"
        )
        assert status == 200
        assert preview["destructive_allowed"] is False
        status, refused = client.request(
            "POST",
            f"/library/people/{person_id}/remove",
            {
                "version": preview["version"],
                "confirmed": True,
                "delete_outputs": True,
                "delete_file_ids": [listed["id"]],
            },
        )

    assert (status, refused["error"]["code"]) == (409, "provenance_incomplete")
    assert output.is_file()
    assert (broken / GENOME_CONFIG_NAME).read_text(encoding="utf-8") == "[entry\n"


def test_each_shared_catalog_edit_returns_the_version_the_next_edit_needs(
    tmp_path: Path, shared: tuple[Path, Path]
) -> None:
    mygenomes, browse = shared
    with _serve(
        tmp_path, [mygenomes, browse], browse_roots=[browse], mygenomes_root=mygenomes
    ) as client:
        root = client.request("GET", "/browse")[1]["entries"][0]["root"]
        receipt = _register(client, root, "wgse/sample.bam", "Jane")
        version = receipt["version"]
        # Each edit changes display fields (a generated external file's folder
        # label, a person's main files) that the next edit's version check sees.
        for path, body in (
            ("/library/files/origin", {"origin": "generated"}),
            ("/library/files/origin", {"origin": "lab"}),
            ("/library/files/visibility", {"listed": False, "confirmed": True}),
            ("/library/files/visibility", {"listed": True, "confirmed": True}),
        ):
            status, reply = client.request(
                "POST",
                path,
                {**body, "version": version, "file_ids": [receipt["file_id"]]},
            )
            assert status == 200, (path, body, reply)
            version = reply["version"]
            assert version == _inventory(client)["version"]


def test_a_shared_catalog_save_never_drops_tables_it_cannot_read(
    tmp_path: Path,
) -> None:
    mygenomes = tmp_path / "mygenomes"
    body = 'files = true\n[entry]\nname = "Jane"\n'
    _config_only_person(mygenomes / "Jane", body)
    jane = load_entry(mygenomes / "Jane", "Jane")
    jane.note = "renamed in the New UI"

    with pytest.raises(RequestError) as refused:
        library_mygenomes_writes.save_entry(jane)

    assert (refused.value.status, refused.value.code) == (409, "conflict")
    assert (mygenomes / "Jane" / GENOME_CONFIG_NAME).read_text() == body


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink")
def test_2654_catalog_writes_and_reads_fail_closed_when_mygenomes_root_is_replaced(
    tmp_path: Path, shared: tuple[Path, Path]
) -> None:
    mygenomes, browse = shared
    outside = tmp_path / "outside"
    outside.mkdir()
    sample = browse / "wgse" / "sample.bam"

    with _serve(
        tmp_path, [mygenomes, browse], browse_roots=[browse], mygenomes_root=mygenomes
    ) as client:
        root = client.request("GET", "/browse")[1]["entries"][0]["root"]
        choice = _choice(client, root, "wgse/sample.bam")
        version = _inventory(client)["version"]

        # Replace the approved My Genomes root with a symlink to outside after startup.
        mygenomes.rmdir()
        os.symlink(outside, mygenomes, target_is_directory=True)

        status, reply = client.request(
            "POST",
            "/library/register",
            {**choice, "name": "Jane", "version": version},
        )
        assert (status, reply["error"]["code"]) == (403, "path_not_allowed")
        assert list(outside.iterdir()) == []
        assert library_mygenomes.catalogued_allowed_paths(mygenomes) == frozenset()

    # Direct write helpers also refuse a replaced root and any UNC write root.
    with pytest.raises(RequestError) as refused_replaced:
        library_mygenomes_writes.register_in_mygenomes(
            mygenomes, sample, person_id=None, name="Jane"
        )
    assert (refused_replaced.value.status, refused_replaced.value.code) == (
        403,
        "path_not_allowed",
    )
    assert list(outside.iterdir()) == []

    unc_root = Path(r"\\server\share\mygenomes")
    with pytest.raises(RequestError) as refused_unc:
        library_mygenomes_writes.register_in_mygenomes(
            unc_root, sample, person_id=None, name="Jane"
        )
    assert (refused_unc.value.status, refused_unc.value.code) == (
        403,
        "path_not_allowed",
    )
    with pytest.raises(RequestError) as refused_create:
        library_mygenomes_writes.create_person_in_mygenomes(unc_root, {"name": "Jane"})
    assert (refused_create.value.status, refused_create.value.code) == (
        403,
        "path_not_allowed",
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_2645_catalogued_symlink_escape_and_file_as_root_escalation_refused(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.api.vcf import VcfExportParams
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.folder_scope import FolderScope
    from wgsextract_cli.core.mygenomes.catalog import CatalogFile

    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    secret_dir = tmp_path / "secret"
    secret_dir.mkdir()
    secret_file = secret_dir / "private.txt"
    secret_file.write_text("top-secret", encoding="utf-8")

    external = tmp_path / "external"
    external.mkdir()
    bam = (external / "sample.bam").resolve()
    bam.write_bytes(b"synthetic-bam")
    sibling = external / "sibling.bam"
    sibling.write_bytes(b"sibling-bam")

    # Catalogue through a symlinked parent directory so raw_abs != canon_path.
    parent_link = tmp_path / "parent_alias"
    parent_link.symlink_to(external, target_is_directory=True)
    alias_bam = parent_link / "sample.bam"
    entry_folder = mygenomes / "Alice"
    entry_folder.mkdir()
    Entry(
        "Alice",
        entry_folder,
        "Alice",
        files=[CatalogFile(alias_bam, "alignment", "lab")],
    ).save()

    # Warm the catalog cache before any symlinks exist at absent sidecars.
    allowed = library_mygenomes.catalogued_allowed_paths(mygenomes)
    assert str(bam) in allowed
    assert str(alias_bam) not in allowed

    guard = PathGuard([mygenomes], catalog_root=mygenomes)
    assert guard.refusal(bam) is None
    assert guard.refusal(sibling) == "outside"
    assert guard.refusal(external) == "outside"

    # Catalogued external files are read inputs only, never output destinations.
    with pytest.raises(RequestError) as output_refused:
        guard.check_request(VcfExportParams(vcf_input=bam, outdir=bam))
    assert (output_refused.value.status, output_refused.value.code) == (
        403,
        "path_not_allowed",
    )

    # 1. Absent sidecar turned into symlink to outside file/root AFTER cache hit.
    csi_escape = external / "sample.bam.csi"
    csi_escape.symlink_to(secret_dir, target_is_directory=True)
    bai_escape = external / "sample.bam.bai"
    bai_escape.symlink_to(secret_file)
    # Also create a real directory at the short sidecar path.
    dir_sidecar = external / "sample.csi"
    dir_sidecar.mkdir()
    (dir_sidecar / "nested.txt").write_text("nested", encoding="utf-8")

    assert guard.refusal(csi_escape) == "outside"
    assert guard.refusal(csi_escape / "private.txt") == "outside"
    assert guard.refusal(bai_escape) == "outside"
    assert guard.refusal(dir_sidecar) == "outside"
    assert guard.refusal(dir_sidecar / "nested.txt") == "outside"

    # 2. Retargeting the symlinked parent directory must not bypass PathGuard.
    parent_link.unlink()
    parent_link.symlink_to(secret_dir, target_is_directory=True)
    (secret_dir / "sample.bam").write_bytes(b"secret-bam")
    assert guard.refusal(alias_bam) == "outside"

    # 3. Worker read_scope and JobManager keep directory roots separate from files.
    manager = JobManager(
        tmp_path / "state" / "jobs",
        config_path=get_config_path(),
        allowed=[mygenomes],
        catalog_root=mygenomes,
    )
    try:
        catalogued = manager._catalogued_files()
        assert str(bam) in catalogued
        assert str(bam) not in (manager.allowed or ())
        scope = FolderScope([mygenomes], files=catalogued)
        assert scope.allows(bam)
        assert not scope.allows(csi_escape)
        assert not scope.allows(csi_escape / "private.txt")
        assert not scope.allows(bai_escape)
        assert not scope.allows(dir_sidecar)
        assert not scope.allows(dir_sidecar / "nested.txt")
        assert not scope.allows(sibling)
        assert not scope.allows(external)

        with read_scope.limited_to_folders([mygenomes], files=catalogued):
            assert read_scope.may_follow(bam)
            assert not read_scope.may_follow(csi_escape / "private.txt")
            assert not read_scope.may_follow(dir_sidecar / "nested.txt")
            cli_args = read_scope.child_args()
        assert cli_args[0] == "--read-scope"
        with read_scope.from_argument(cli_args[1]):
            assert read_scope.may_follow(bam)
            assert not read_scope.may_follow(csi_escape / "private.txt")
            assert not read_scope.may_follow(dir_sidecar / "nested.txt")
    finally:
        manager.shutdown()

    # 4. HTTP server refuses symlinked sidecars and replaced catalogued files with 403,
    #    while still accepting the legitimate catalogued file.
    with _serve(tmp_path, [mygenomes], mygenomes_root=mygenomes) as client:
        ok_status, _ = client.request(
            "POST",
            "/estimate",
            {"op": "info", "params": {"input": str(bam), "outdir": str(mygenomes)}},
        )
        assert ok_status == 200
        for bad_target in (
            csi_escape,
            csi_escape / "private.txt",
            bai_escape,
            dir_sidecar,
            dir_sidecar / "nested.txt",
            alias_bam,
        ):
            status, body = client.request(
                "POST",
                "/estimate",
                {
                    "op": "info",
                    "params": {"input": str(bad_target), "outdir": str(mygenomes)},
                },
            )
            assert (status, body["error"]["code"]) == (403, "path_not_allowed"), (
                bad_target,
                body,
            )

        # Replacing the catalogued BAM itself with a symlink without touching
        # genome-config.toml must also be refused immediately.
        bam.unlink()
        bam.symlink_to(secret_file)
        status, body = client.request(
            "POST",
            "/estimate",
            {"op": "info", "params": {"input": str(bam), "outdir": str(mygenomes)}},
        )
        assert (status, body["error"]["code"]) == (403, "path_not_allowed"), body


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_2645_exact_file_scope_rejects_parent_traversal_and_unlisted_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core.folder_scope import FolderScope

    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    external = (tmp_path / "external").resolve()
    external.mkdir()
    bam = external / "sample.bam"
    bam.write_bytes(b"bam-data")
    secret_dir = (tmp_path / "secret").resolve()
    secret_dir.mkdir()
    secret_bam = secret_dir / "sample.bam"
    secret_bam.write_bytes(b"secret-bam")
    nested = secret_dir / "sub"
    nested.mkdir()
    sublink = external / "sublink"
    sublink.symlink_to(nested, target_is_directory=True)

    scope = FolderScope([mygenomes], files=[str(bam)])
    assert scope.allows(bam)

    traversal = f"{external}/sublink/../sample.bam"
    assert Path(traversal).resolve() == secret_bam

    # POSIX symlink + '..' changes meaning if normpath runs before checking disk;
    # exact-file authorization must reject '..' and unlisted paths before any stat.
    probed: list[str] = []
    real_lstat = os.lstat
    real_realpath = os.path.realpath

    def spy_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        probed.append(f"lstat:{os.fspath(path)}")
        return real_lstat(path, *args, **kwargs)

    def spy_realpath(path: Any, *args: Any, **kwargs: Any) -> Any:
        probed.append(f"realpath:{os.fspath(path)}")
        return real_realpath(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", spy_lstat)
    monkeypatch.setattr(os.path, "realpath", spy_realpath)

    assert not scope.allows(traversal)
    assert not scope.allows(f"{bam}/")
    assert not scope.allows(str(secret_bam))
    assert probed == []


def test_2645_exact_file_scope_distinguishes_case_variants_without_normcase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core.folder_scope import FolderScope
    from wgsextract_cli.core.mygenomes.catalog import CatalogFile

    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    external = (tmp_path / "external").resolve()
    external.mkdir()
    upper = external / "Sample.bam"
    upper.write_bytes(b"catalogued-upper")
    lower = external / "sample.bam"
    if lower.exists() and os.path.samefile(upper, lower):
        pytest.skip("case-insensitive filesystem cannot hold distinct case siblings")
    lower.write_bytes(b"unlisted-lower")

    entry_folder = mygenomes / "Alice"
    entry_folder.mkdir()
    Entry(
        "Alice",
        entry_folder,
        "Alice",
        files=[CatalogFile(upper, "alignment", "lab")],
    ).save()

    # Simulate Windows os.path.normcase folding case on a case-sensitive NTFS folder.
    monkeypatch.setattr(os.path, "normcase", str.lower)
    scope = FolderScope([mygenomes], files=[str(upper), f"{upper}.bai"])
    assert scope.allows(str(upper))
    assert not scope.allows(str(lower))
    assert scope.allows(f"{upper}.bai")
    assert not scope.allows(f"{lower}.bai")

    guard = PathGuard([mygenomes], catalog_root=mygenomes)
    assert guard.allows(str(upper))
    assert not guard.allows(str(lower))
    assert guard.allows(f"{upper}.bai")
    assert not guard.allows(f"{lower}.bai")


def test_2645_derived_writes_require_root_or_explicit_index_repair_permission(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.api.reads import ReadsIndexParams, ReadsUnindexParams
    from wgsextract_cli.api.vcf import (
        VcfCompressParams,
        VcfIndexParams,
        VcfUnindexParams,
    )
    from wgsextract_cli.core.mygenomes.catalog import CatalogFile
    from wgsextract_cli.server.index_access import index_access_problem

    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    external = (tmp_path / "external").resolve()
    external.mkdir()
    vcf = external / "sample.vcf.gz"
    vcf.write_bytes(b"fake-bgzf-vcf")
    plain_vcf = external / "plain.vcf"
    plain_vcf.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")
    bam = external / "sample.bam"
    bam.write_bytes(b"fake-bam")
    uncatalogued = external / "other.vcf.gz"
    uncatalogued.write_bytes(b"other-vcf")

    entry_folder = mygenomes / "Alice"
    entry_folder.mkdir()
    Entry(
        "Alice",
        entry_folder,
        "Alice",
        files=[
            CatalogFile(vcf, "vcf", "lab"),
            CatalogFile(plain_vcf, "vcf", "lab"),
            CatalogFile(bam, "alignment", "lab"),
        ],
    ).save()

    # 1. Read-only exact-file grant never authorizes derived writes beside the input.
    read_only = PathGuard(
        [mygenomes],
        files=[str(vcf), f"{vcf}.tbi", f"{vcf}.csi", str(bam), f"{bam}.bai"],
    )
    assert read_only.allows(vcf)
    assert index_access_problem(vcf, "vcf", read_only) is not None
    assert index_access_problem(bam, "bam", read_only) is not None
    for params in (
        VcfIndexParams(vcf_input=vcf),
        ReadsIndexParams(input=bam),
    ):
        with pytest.raises(RequestError) as refused:
            read_only.check_request(params)
        assert (refused.value.status, refused.value.code) == (403, "path_not_allowed")

    # 2. Catalog-backed guard without explicit adjacent index repair also refuses writes.
    catalog_ro = PathGuard([mygenomes], catalog_root=mygenomes)
    assert catalog_ro.allows(vcf)
    assert index_access_problem(vcf, "vcf", catalog_ro) is not None
    with pytest.raises(RequestError) as refused:
        catalog_ro.check_request(VcfIndexParams(vcf_input=vcf))
    assert (refused.value.status, refused.value.code) == (403, "path_not_allowed")

    # 3. Explicit narrow adjacent index repair allows only catalogued index writes,
    #    never unindex deletes, new-copy writes, or uncatalogued siblings.
    repair = PathGuard(
        [mygenomes],
        catalog_root=mygenomes,
        allow_destructive=True,
        allow_adjacent_index_repair=True,
    )
    assert index_access_problem(vcf, "vcf", repair) is None
    assert index_access_problem(bam, "bam", repair) is None
    repair.check_request(VcfIndexParams(vcf_input=vcf))
    repair.check_request(ReadsIndexParams(input=bam))

    for forbidden in (
        VcfUnindexParams(vcf_input=vcf),
        ReadsUnindexParams(input=bam),
        VcfIndexParams(vcf_input=uncatalogued),
    ):
        with pytest.raises(RequestError) as refused:
            repair.check_request(forbidden)
        assert (refused.value.status, refused.value.code) == (403, "path_not_allowed")

    with pytest.raises(RequestError) as copy_refused:
        repair.check_implied_locations(
            VcfCompressParams(vcf_input=plain_vcf, new_copy=True)
        )
    assert (copy_refused.value.status, copy_refused.value.code) == (
        403,
        "path_not_allowed",
    )
