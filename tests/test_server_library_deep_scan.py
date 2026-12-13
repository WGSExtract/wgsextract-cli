"""Deep library scan jobs over HTTP and imports of their retained plans."""

from __future__ import annotations

import gc
import gzip
import json
import os
import sys
import threading
import time
import weakref
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO, cast

import pytest

from tests.library_scan_helpers import (
    _files,
    _library,
    _scan,
    _scan_server,
    _until_done,
    _write_fastq,
    _write_raw_kit,
    _write_vcf,
)
from tests.server_helpers import TOKEN, Client
from wgsextract_cli.core import paths, pinned_folder, windows_no_reparse
from wgsextract_cli.core.config import get_config_path
from wgsextract_cli.core.mygenomes import scan as scan_module
from wgsextract_cli.core.mygenomes import walk as walk_module
from wgsextract_cli.core.mygenomes.files import Role
from wgsextract_cli.core.mygenomes.walk import FolderWalk, ScanCancelled, ScanLimits
from wgsextract_cli.server import library_scan_http, library_scan_jobs
from wgsextract_cli.server.http_api import Server
from wgsextract_cli.server.http_request import MAX_BODY_BYTES
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.library_scan_jobs import LibraryScans
from wgsextract_cli.server.operations import PathGuard, RequestError


def _decisions(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Every proposal as scanned: its ticked files by origin, as a new person."""
    return [
        {
            "key": item["key"],
            "name": item["name"] or item["sample_id"],
            **{
                origin: [
                    f["id"]
                    for f in item["files"]
                    if f["include"] and f["origin"] == origin
                ]
                for origin in ("lab", "generated")
            },
        }
        for item in [*plan["entries"], *plan["singlets"]]
    ]


def test_deep_scan_runs_in_the_background_with_progress_and_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intake = tmp_path / "intake"
    for index in range(3):
        _write_fastq(intake / f"level{index}" / f"S{index}_R1.fastq")
    _write_fastq(intake / "a" / "b" / "c" / "deep_R1.fastq")
    started = threading.Event()
    release = threading.Event()
    real_keep = FolderWalk.keep

    def held_keep(self: FolderWalk) -> bool:
        started.set()
        assert release.wait(30)
        return real_keep(self)

    with _scan_server(tmp_path, intake) as client:
        monkeypatch.setattr(
            library_scan_http, "QUICK_LIMITS", ScanLimits(1, None, None)
        )
        version = _library(client)["version"]
        status, quick = _scan(client, intake)
        assert status == 200
        assert quick["limited"]["reason"] == "depth"
        assert "deep_R1.fastq" not in _files(quick)

        # A held deep scan reports progress until it is cancelled
        monkeypatch.setattr(FolderWalk, "keep", held_keep)
        status, running = _scan(client, intake, depth="deep")
        assert status == 202, running
        scan_id = running["scan_id"]
        assert running["state"] == "running"
        assert started.wait(30)
        status, progress = client.request("GET", f"/library/scan/{scan_id}")
        assert status == 200
        assert progress["state"] == "running"
        assert progress["progress"]["folders"] >= 1
        assert progress["progress"]["entries"] >= 1
        assert "plan" not in progress
        status, cancelling = client.request("DELETE", f"/library/scan/{scan_id}")
        assert status == 200, cancelling
        release.set()
        cancelled = _until_done(client, scan_id)
        assert cancelled["state"] == "cancelled"
        assert "plan" not in cancelled

        status, restored = client.request(
            "POST",
            "/library/import",
            {
                "version": version,
                "scan_id": quick["scan_id"],
                "decisions": _decisions(quick),
            },
        )
        assert status == 200, restored
        assert sum(len(item["added"]) for item in restored["imported"]) == 3

        # An unheld deep scan finishes past the quick limit with its plan
        monkeypatch.setattr(FolderWalk, "keep", real_keep)
        status, second = _scan(client, intake, depth="deep")
        assert status == 202
        status, gone = client.request("GET", f"/library/scan/{scan_id}")
        assert (status, gone["error"]["code"]) == (404, "not_found")
        done = _until_done(client, second["scan_id"])
        assert done["state"] == "done", done
        plan = done["plan"]
        assert plan["depth"] == "deep"
        assert "limited" not in plan
        assert "deep_R1.fastq" in _files(plan)
        assert done["progress"]["files"] == 4

        # The deep plan stays on the server and imports by its scan ID with
        # the user's decisions: ticked file IDs, origins and person
        status, imported = client.request(
            "POST",
            "/library/import",
            {
                "version": _library(client)["version"],
                "scan_id": second["scan_id"],
                "decisions": [
                    decision
                    for decision in _decisions(plan)
                    if _files(plan)["deep_R1.fastq"]["id"] in decision["lab"]
                ],
            },
        )
        assert status == 200, imported
        assert sum(len(item["added"]) for item in imported["imported"]) == 1
        # An imported plan is gone
        status, gone = client.request("GET", f"/library/scan/{second['scan_id']}")
        assert (status, gone["error"]["code"]) == (404, "not_found")

        status, unknown = client.request("DELETE", f"/library/scan/{'f' * 32}")
        assert (status, unknown["error"]["code"]) == (404, "not_found")


def test_a_new_deep_scan_cancels_a_running_one_and_waits_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intake = tmp_path / "intake"
    for index in range(3):
        _write_fastq(intake / f"level{index}" / f"S{index}_R1.fastq")
    held: list[FolderWalk] = []
    first_entered = threading.Event()
    release = threading.Event()
    real_keep = FolderWalk.keep

    def held_keep(self: FolderWalk) -> bool:
        if self not in held:
            held.append(self)
            first_entered.set()
        assert release.wait(30)
        return real_keep(self)

    monkeypatch.setattr(FolderWalk, "keep", held_keep)
    with _scan_server(tmp_path, intake) as client:
        status, first = _scan(client, intake, depth="deep")
        assert status == 202, first
        assert first_entered.wait(30)
        [first_walk] = held

        status, second = _scan(client, intake, depth="deep")
        assert status == 202, second
        assert first_walk.cancel is not None and first_walk.cancel.is_set()
        status, gone = client.request("GET", f"/library/scan/{first['scan_id']}")
        assert (status, gone["error"]["code"]) == (404, "not_found")
        # While the cancelled first scan is still held, the replacement waits
        # before starting its own walk.
        status, waiting = client.request("GET", f"/library/scan/{second['scan_id']}")
        assert waiting["state"] == "running"
        assert waiting["progress"]["folders"] == 0
        assert held == [first_walk]

        release.set()
        done = _until_done(client, second["scan_id"])
        assert done["state"] == "done", done
        assert set(_files(done["plan"])) == {f"S{i}_R1.fastq" for i in range(3)}
        assert len(held) == 2
        # The replaced scan's ID imports nothing
        status, replaced = client.request(
            "POST",
            "/library/import",
            {
                "version": _library(client)["version"],
                "scan_id": first["scan_id"],
                "decisions": _decisions(done["plan"]),
            },
        )
        assert (status, replaced["error"]["code"]) == (404, "not_found")


def test_a_deep_plan_too_large_to_send_imports_by_scan_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intake = tmp_path / "intake"
    _write_vcf(intake / "Alice" / "AL123.vcf", sample="AL123")
    _write_fastq(intake / "Bob" / "BO456_R1.fastq")
    real_scan = library_scan_http.scan

    def padded_scan(*args: Any, **kwargs: Any) -> dict[str, Any]:
        """The real plan with thousands of long-named proposals after it."""
        plan = real_scan(*args, **kwargs)
        name = "p" * 200
        plan["singlets"] = [
            *plan["singlets"],
            *(
                {
                    "key": f"pad{n}",
                    "kind": "microarray",
                    "name": f"Pad {n}",
                    "folder": str(intake),
                    "files": [
                        {
                            "path": str(intake / f"{name}{n}.txt"),
                            "name": f"{name}{n}.txt",
                            "role": "microarray",
                            "size": 1,
                        }
                    ],
                }
                for n in range(5000)
            ),
        ]
        return plan

    monkeypatch.setattr(library_scan_http, "scan", padded_scan)
    with _scan_server(tmp_path, intake) as client:
        status, started = _scan(client, intake, depth="deep")
        assert status == 202, started
        scan_id = started["scan_id"]
        plan = _until_done(client, scan_id)["plan"]
        version = _library(client)["version"]
        # Sent whole, the plan is over the request cap
        whole = {"version": version, "plan": plan}
        assert len(json.dumps(whole).encode()) > MAX_BODY_BYTES

        [alice] = [e for e in plan["entries"] if e["sample_id"] == "AL123"]
        [bob] = [e for e in plan["entries"] if e is not alice]
        [alice_vcf] = [f["id"] for f in alice["files"]]
        [bob_fastq] = [f["id"] for f in bob["files"]]
        for refused in (
            [{"key": alice["key"], "lab": [alice_vcf, alice_vcf]}],
            [{"key": alice["key"], "lab": [alice_vcf]}, {"key": alice["key"]}],
            [{"key": alice["key"], "lab": [str(alice_vcf)]}],
            [{"key": alice["key"], "lab": [10**6]}],
            [{"key": "missing", "lab": [alice_vcf]}],
            [{"key": alice["key"], "lab": [alice_vcf], "path": "/etc/passwd"}],
        ):
            status, problem = client.request(
                "POST",
                "/library/import",
                {"version": version, "scan_id": scan_id, "decisions": refused},
            )
            assert (status, problem["error"]["code"]) == (400, "usage"), refused
        status, stale = client.request(
            "POST",
            "/library/import",
            {"version": "0" * 64, "scan_id": scan_id, "decisions": []},
        )
        assert (status, stale["error"]["code"]) == (409, "library_changed")

        # Ticked IDs only, with Bob's file moved to Alice as generated
        body = {
            "version": version,
            "scan_id": scan_id,
            "decisions": [
                {
                    "key": alice["key"],
                    "name": "Alice",
                    "lab": [alice_vcf],
                    "generated": [bob_fastq],
                }
            ],
        }
        assert len(json.dumps(body).encode()) < 1024
        status, imported = client.request("POST", "/library/import", body)
        assert status == 200, imported
        [entry] = imported["imported"]
        assert (entry["name"], entry["created"]) == ("Alice", True)
        assert {Path(p).name for p in entry["added"]} == {
            "AL123.vcf",
            "BO456_R1.fastq",
        }
        status, again = client.request(
            "POST",
            "/library/import",
            {**body, "version": imported["version"]},
        )
        assert (status, again["error"]["code"]) == (404, "not_found")

        # Cancelling a finished deep scan discards its plan
        status, second = _scan(client, intake, depth="deep")
        assert status == 202
        assert _until_done(client, second["scan_id"])["state"] == "done"
        status, cancelled = client.request(
            "DELETE", f"/library/scan/{second['scan_id']}"
        )
        assert status == 200
        assert cancelled["state"] == "cancelled"
        assert "plan" not in cancelled
        status, nothing = client.request(
            "POST",
            "/library/import",
            {
                "version": imported["version"],
                "scan_id": second["scan_id"],
                "decisions": [],
            },
        )
        assert (status, nothing["error"]["code"]) == (409, "conflict")


def _import_by_id(
    client: Client, scan_id: str, decisions: list[dict[str, Any]]
) -> tuple[int, Any]:
    body = {
        "version": _library(client)["version"],
        "scan_id": scan_id,
        "decisions": decisions,
    }
    return client.request("POST", "/library/import", body)


def _deep_plan(client: Client, folder: Path) -> tuple[str, dict[str, Any]]:
    status, started = _scan(client, folder, depth="deep")
    assert status == 202, started
    done = _until_done(client, started["scan_id"])
    assert done["state"] == "done", done
    return started["scan_id"], done["plan"]


def _retained_plan(
    client: Client, folder: Path, depth: str
) -> tuple[str, dict[str, Any]]:
    if depth == "deep":
        return _deep_plan(client, folder)
    status, plan = _scan(client, folder, depth=depth)
    assert status == 200, plan
    return plan["scan_id"], plan


@pytest.mark.parametrize("depth", ["quick", "deep"])
def test_import_by_scan_id_requires_the_scan_start_version(
    tmp_path: Path, depth: str
) -> None:
    intake = tmp_path / "intake"
    _write_fastq(intake / "AL123_R1.fastq")
    with _scan_server(tmp_path, intake) as client:
        version = _library(client)["version"]
        old_id, old_plan = _retained_plan(client, intake, depth)
        status, created = client.request(
            "POST", "/library/people", {"version": version, "name": "Bob"}
        )
        assert status == 200, created
        assert created["version"] != version

        status, refused = _import_by_id(client, old_id, _decisions(old_plan))
        assert (status, refused["error"]["code"]) == (409, "library_changed")

        fresh_id, fresh_plan = _retained_plan(client, intake, depth)
        status, imported = _import_by_id(client, fresh_id, _decisions(fresh_plan))
        assert status == 200, imported
        [entry] = imported["imported"]
        assert [Path(path).name for path in entry["added"]] == ["AL123_R1.fastq"]


@pytest.mark.parametrize(
    ("depth", "method"),
    [
        ("quick", "POST"),
        ("quick", "DELETE"),
        ("deep", "GET"),
        ("deep", "POST"),
        ("deep", "DELETE"),
    ],
)
def test_retained_scan_plan_expires_on_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, depth: str, method: str
) -> None:
    now = 100.0
    monkeypatch.setattr(library_scan_jobs, "monotonic", lambda: now)
    intake = tmp_path / "intake"
    _write_fastq(intake / "AL123_R1.fastq")
    with _scan_server(tmp_path, intake) as client:
        scan_id, plan = _retained_plan(client, intake, depth)
        now += 30 * 60
        if method == "POST":
            status, refused = _import_by_id(client, scan_id, _decisions(plan))
        else:
            status, refused = client.request(method, f"/library/scan/{scan_id}")
        assert (status, refused["error"]["code"]) == (404, "not_found")


def _proposal(plan: dict[str, Any], sample_id: str) -> dict[str, Any]:
    [item] = [e for e in plan["entries"] if e["sample_id"] == sample_id]
    return item


def _ids(item: dict[str, Any]) -> list[int]:
    return [f["id"] for f in item["files"]]


@pytest.mark.parametrize("suffix", [".dfna", ".dfna.gz"])
def test_deep_scan_imports_dfasta_by_id(tmp_path: Path, suffix: str) -> None:
    intake = tmp_path / "intake"
    intake.mkdir()
    dfasta = intake / f"AL123{suffix}"
    payload = (
        b">chr1 [LN=8] [name=AL123] [reference=hs38] "
        b"[caller=deepvariant] [format=wgse-diploid-fasta/1]\nACGTACGT\n"
    )
    dfasta.write_bytes(gzip.compress(payload) if suffix.endswith(".gz") else payload)

    with _scan_server(tmp_path, intake) as client:
        scan_id, plan = _deep_plan(client, intake)
        [proposal] = plan["entries"]
        [file] = proposal["files"]
        assert file["name"] == dfasta.name
        assert file["role"] == "fasta"
        assert file["include"]

        status, imported = _import_by_id(client, scan_id, _decisions(plan))
        assert status == 200, imported
        [person] = _library(client)["people"]
        [file] = person["files"]
        assert file["name"] == dfasta.name
        assert file["kind"] == "dFASTA"
        assert file["build"] == "hg38"
        assert file["ref"] == "hs38"
        assert file["caller"] == "DeepVariant"
        # Ordinary gzip (unlike BGZF) does not support indexing.
        expected_index = "missing" if suffix == ".dfna" else None
        assert file.get("readiness", {}).get("index") == expected_index


def test_an_import_by_scan_id_merges_into_a_chosen_person_or_refuses_an_unknown_one(
    tmp_path: Path,
) -> None:
    intake = tmp_path / "intake"
    _write_vcf(intake / "Alice" / "AL123.vcf", sample="AL123")
    _write_fastq(intake / "Bob" / "BO456_R1.fastq")
    with _scan_server(tmp_path, intake) as client:
        scan_id, plan = _deep_plan(client, intake)
        alice = _proposal(plan, "AL123")
        status, imported = _import_by_id(
            client,
            scan_id,
            [{"key": alice["key"], "name": "Alice", "lab": _ids(alice)}],
        )
        assert status == 200, imported
        [person] = [p for p in _library(client)["people"] if p["name"] == "Alice"]

        scan_id, plan = _deep_plan(client, intake)
        bob = _proposal(plan, "BO456")
        status, unknown = _import_by_id(
            client,
            scan_id,
            [{"key": bob["key"], "person_id": "f" * 32, "lab": _ids(bob)}],
        )
        assert (status, unknown["error"]["code"]) == (404, "not_found")
        status, merged = _import_by_id(
            client,
            scan_id,
            [{"key": bob["key"], "person_id": person["id"], "lab": _ids(bob)}],
        )
        assert status == 200, merged
        [entry] = merged["imported"]
        assert entry["created"] is False
        [person] = [p for p in _library(client)["people"] if p["id"] == person["id"]]
        assert {f["name"] for f in person["files"]} == {"AL123.vcf", "BO456_R1.fastq"}


@pytest.mark.skipif(
    sys.platform == "win32", reason="symbolic links need privileges on Windows"
)
def test_an_import_by_scan_id_rechecks_each_file_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kept plan's paths are checked again at import: a link swapped in
    or the scanned folder removed since the scan is refused, an import names
    at most ``MAX_IMPORT_FILES`` files, and each folder on the way is listed
    once however many files it holds."""
    intake = tmp_path / "intake"
    alice = intake / "Alice"
    for name in ("AL123.vcf", "AL123.g.vcf"):
        _write_vcf(alice / name, sample="AL123")
    _write_fastq(alice / "AL123_R1.fastq")
    elsewhere = tmp_path / "elsewhere"
    for name in ("AL123.vcf", "AL123.g.vcf"):
        _write_vcf(elsewhere / name, sample="AL123")
    _write_fastq(elsewhere / "AL123_R1.fastq")
    with _scan_server(tmp_path, intake) as client:
        scan_id, plan = _deep_plan(client, intake)
        item = _proposal(plan, "AL123")
        decisions = [{"key": item["key"], "name": "Alice", "lab": _ids(item)}]
        assert len(_ids(item)) == 3

        alice.rename(tmp_path / "Alice-moved")
        alice.symlink_to(elsewhere, target_is_directory=True)
        status, linked = _import_by_id(client, scan_id, decisions)
        assert (status, linked["error"]["code"]) == (403, "path_not_allowed")
        alice.unlink()
        (tmp_path / "Alice-moved").rename(alice)

        intake.rename(tmp_path / "intake-moved")
        status, removed = _import_by_id(client, scan_id, decisions)
        assert (status, removed["error"]["code"]) == (403, "path_not_allowed")
        (tmp_path / "intake-moved").rename(intake)

        monkeypatch.setattr(library_scan_http, "MAX_IMPORT_FILES", 2)
        status, capped = _import_by_id(client, scan_id, decisions)
        assert (status, capped["error"]["code"]) == (400, "usage")
        monkeypatch.undo()

        listed: list[str] = []
        real_scandir = os.scandir

        def counted(path: Any = ".") -> Any:
            listed.append(os.fspath(path) if not isinstance(path, int) else "")
            return real_scandir(path)

        monkeypatch.setattr(os, "scandir", counted)
        status, imported = _import_by_id(client, scan_id, decisions)
        assert status == 200, imported
        assert len(imported["imported"][0]["added"]) == 3
        assert listed.count(os.path.realpath(alice)) == 1

        # A file its name says is no genome file is left out unlisted
        notes = intake / "docs" / "readme.pdf"
        notes.parent.mkdir()
        notes.write_text("not a genome file", encoding="utf-8")
        status, skipped = client.request(
            "POST",
            "/library/import",
            {
                "version": imported["version"],
                "plan": {
                    "schema": scan_module.PLAN_SCHEMA,
                    "entries": [{"name": "Notes", "files": [{"path": str(notes)}]}],
                    "singlets": [],
                },
            },
        )
        assert (status, skipped["imported"]) == (200, [])
        assert os.path.realpath(notes.parent) not in listed


@pytest.mark.parametrize(
    "by_path",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                sys.platform != "win32", reason="Windows path fallback"
            ),
        ),
    ],
)
def test_windows_stat_and_fstat_metadata_differences_do_not_block_scan_or_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, by_path: bool
) -> None:
    intake = tmp_path / "intake"
    sample = intake / "Alice" / "AL123.vcf"
    _write_vcf(sample, sample="AL123")
    named = sample.stat()
    fstat = os.fstat

    def descriptor_stat(fd: int) -> os.stat_result:
        info = fstat(fd)
        if info.st_ino != named.st_ino:
            return info
        simulated = SimpleNamespace(
            **{
                name: getattr(info, name)
                for name in dir(info)
                if name.startswith("st_")
            }
        )
        simulated.st_dev = named.st_dev ^ 1
        simulated.st_ctime_ns = named.st_ctime_ns + 1_000_000_000
        simulated.st_birthtime_ns = getattr(named, "st_birthtime_ns", named.st_ctime_ns)
        return cast(os.stat_result, simulated)

    # Simulate Windows only at the scan's stat checks. The library inventory
    # still needs real descriptor metadata for the host's canonical file lookup.
    scan_os = SimpleNamespace(**(vars(os) | {"fstat": descriptor_stat}))
    monkeypatch.setattr(walk_module, "os", scan_os)
    monkeypatch.setattr(paths, "os", SimpleNamespace(**(vars(os) | {"name": "nt"})))
    if by_path:
        monkeypatch.setattr(windows_no_reparse, "on_local_drive", lambda path: False)
        monkeypatch.setattr(pinned_folder, "os", scan_os)
    with _scan_server(tmp_path, intake) as client:
        scan_id, plan = _deep_plan(client, intake)
        assert set(_files(plan)) == {sample.name}
        status, imported = _import_by_id(client, scan_id, _decisions(plan))
        assert status == 200, imported
        [person] = _library(client)["people"]
        assert {f["name"] for f in person["files"]} == {sample.name}


@pytest.mark.parametrize("depth", ["quick", "deep"])
@pytest.mark.parametrize("suffix", ["vcf", "fastq"])
@pytest.mark.parametrize("swap", ["symlink", "regular", "symlink_at_apply"])
def test_import_by_scan_id_refuses_a_file_swapped_after_scanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, depth: str, suffix: str, swap: str
) -> None:
    if swap.startswith("symlink") and sys.platform == "win32":
        pytest.skip("symbolic links need privileges on Windows")
    intake = tmp_path / "intake"
    sample = intake / "Alice" / f"AL123.{suffix}"
    outside = tmp_path / "outside" / f"secret.{suffix}"
    write = _write_fastq if suffix == "fastq" else _write_vcf
    write(sample)
    write(outside)
    with _scan_server(tmp_path, intake) as client:
        if depth == "deep":
            scan_id, plan = _deep_plan(client, intake)
        else:
            status, plan = _scan(client, intake)
            assert status == 200, plan
            scan_id = plan["scan_id"]
        assert "fingerprints" not in plan

        def replace_sample() -> None:
            sample.rename(tmp_path / "original.vcf")
            if swap == "regular":
                outside.replace(sample)
            else:
                sample.symlink_to(outside)

        if swap == "symlink_at_apply":
            real_apply = library_scan_http.apply_plan

            def swap_then_apply(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                replace_sample()
                return real_apply(*args, **kwargs)

            monkeypatch.setattr(library_scan_http, "apply_plan", swap_then_apply)
        else:
            replace_sample()

        status, refused = _import_by_id(client, scan_id, _decisions(plan))
        assert (status, refused["error"]["code"]) == (403, "path_not_allowed")
        assert _library(client)["people"] == []


@pytest.mark.skipif(
    sys.platform == "win32", reason="symbolic links need privileges on Windows"
)
def test_import_rechecks_an_ancestor_swapped_between_file_validations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intake = tmp_path / "intake"
    alice = intake / "Alice"
    kit = alice / "genome.txt"
    vcf = alice / "AL123.vcf"
    outside = tmp_path / "outside"
    _write_raw_kit(kit)
    _write_vcf(vcf)
    _write_vcf(outside / vcf.name, sample="OUTSIDE")
    real_classify = library_scan_http.classify_stream

    def swap_after_classifying_kit(stream: BinaryIO, name: str) -> tuple[Role, bool]:
        result = real_classify(stream, name)
        if name == kit.name:
            alice.rename(tmp_path / "Alice-moved")
            alice.symlink_to(outside, target_is_directory=True)
        return result

    with _scan_server(tmp_path, intake) as client:
        version = _library(client)["version"]
        monkeypatch.setattr(
            library_scan_http, "classify_stream", swap_after_classifying_kit
        )
        status, result = client.request(
            "POST",
            "/library/import",
            {
                "version": version,
                "plan": {
                    "schema": scan_module.PLAN_SCHEMA,
                    "entries": [
                        {
                            "name": "Alice",
                            "files": [{"path": str(p)} for p in (kit, vcf)],
                        }
                    ],
                },
            },
        )
        assert alice.is_symlink()
        assert (status, result["error"]["code"] if "error" in result else result) == (
            403,
            "path_not_allowed",
        )
        assert _library(client)["people"] == []


def test_a_deep_scan_lets_its_walk_go_once_it_ends(tmp_path: Path) -> None:
    """Done, cancelled or failed, a deep scan drops its walk and the paths
    the walk listed; only its last progress stays."""
    folder = tmp_path / "intake"
    for index in range(3):
        _write_fastq(folder / f"S{index}_R1.fastq")
    slot = LibraryScans()
    for outcome in ("done", "cancelled", "failed"):
        walks: list[weakref.ref[FolderWalk]] = []

        def run(
            walk: FolderWalk,
            outcome: str = outcome,
            walks: list[weakref.ref[FolderWalk]] = walks,
        ) -> dict[str, Any]:
            assert len(list(walk.walk([folder]))) == 3
            walks.append(weakref.ref(walk))
            if outcome == "cancelled":
                assert walk.cancel is not None and walk.cancel.wait(30)
                walk.check_cancel()
            if outcome == "failed":
                raise RequestError(409, "conflict", "The folder changed.")
            return {"entries": [], "singlets": []}

        scan_id = slot.start(run, version="test-version")["scan_id"]
        deadline = time.monotonic() + 30
        while not walks and time.monotonic() < deadline:
            time.sleep(0.01)
        if outcome == "cancelled":
            slot.cancel(scan_id)
        while walks[0]() is not None and time.monotonic() < deadline:
            gc.collect()
            time.sleep(0.01)
        assert walks[0]() is None, outcome
        view = slot.status(scan_id)
        assert view["state"] == outcome
        assert view["progress"] == {"folders": 1, "entries": 3, "files": 0}
    slot.close()


def test_server_close_cancels_the_deep_scan_and_refuses_new_ones(
    tmp_path: Path,
) -> None:
    managed = tmp_path / "managed"
    managed.mkdir()
    manager = JobManager(
        tmp_path / "state" / "jobs", config_path=get_config_path(), allowed=[managed]
    )
    server = Server(0, TOKEN, manager, PathGuard([managed]), mygenomes_root=managed)

    def run(walk: FolderWalk) -> dict[str, Any]:
        assert walk.cancel is not None and walk.cancel.wait(30)
        raise ScanCancelled

    try:
        started = server.library_scans.start(run, version="test-version")
        server.server_close()
        deadline = time.monotonic() + 30
        while server.library_scans.status(started["scan_id"])["state"] == "running":
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert server.library_scans.status(started["scan_id"])["state"] == "cancelled"
        with pytest.raises(RequestError) as refused:
            server.library_scans.start(run, version="test-version")
        assert (refused.value.status, refused.value.code) == (503, "stopping")
    finally:
        server.server_close()
        manager.shutdown()


def test_2294_deep_scan_cancel_racing_completion_never_publishes_plan() -> None:
    """If cancel() arrives after run(walk) has computed its plan but before
    LibraryScans publishes it, the scan ends cancelled and exposes no plan."""
    slot = LibraryScans()
    plan_computed = threading.Event()
    allow_return = threading.Event()
    worker_threads: list[threading.Thread] = []

    def run(walk: FolderWalk) -> dict[str, Any]:
        worker_threads.append(threading.current_thread())
        plan_computed.set()
        assert allow_return.wait(5)
        # Deliberately return a completed plan without re-checking walk.cancel
        # to hit the post-run lock race in LibraryScans._run.
        return {"entries": [], "singlets": [], "depth": "deep"}

    try:
        started = slot.start(run, version="v1")
        scan_id = started["scan_id"]
        assert plan_computed.wait(5)

        cancelling = slot.cancel(scan_id)
        assert cancelling["state"] == "running"

        allow_return.set()
        assert len(worker_threads) == 1
        worker_threads[0].join(5)
        assert not worker_threads[0].is_alive()

        view = slot.status(scan_id)
        assert view["state"] == "cancelled"
        assert "plan" not in view
        with pytest.raises(RequestError) as refused:
            slot.plan(scan_id)
        assert (refused.value.status, refused.value.code) == (409, "conflict")
    finally:
        allow_return.set()
        slot.close()
        for thread in worker_threads:
            if thread.is_alive():
                thread.join(5)


def test_2294_chained_deep_scan_replacements_never_overlap_walks() -> None:
    """Starting scan 2 and then scan 3 while scan 1 is still active cancels
    both earlier scans, skips scan 2's walk completely, and runs scan 3 only
    after scan 1 has exited."""
    slot = LibraryScans()
    run1_entered = threading.Event()
    release_run1 = threading.Event()
    run3_entered = threading.Event()
    worker_threads: list[threading.Thread] = []
    events: list[tuple[str, int]] = []
    active = 0
    max_active = 0
    state_lock = threading.Lock()

    def run1(walk: FolderWalk) -> dict[str, Any]:
        nonlocal active, max_active
        worker_threads.append(threading.current_thread())
        with state_lock:
            active += 1
            max_active = max(max_active, active)
            events.append(("enter", 1))
        run1_entered.set()
        assert release_run1.wait(5)
        with state_lock:
            events.append(("exit", 1))
            active -= 1
        raise ScanCancelled

    def run2(walk: FolderWalk) -> dict[str, Any]:
        with state_lock:
            events.append(("enter", 2))
        return {"entries": [], "singlets": [], "depth": "deep"}

    def run3(walk: FolderWalk) -> dict[str, Any]:
        nonlocal active, max_active
        worker_threads.append(threading.current_thread())
        with state_lock:
            active += 1
            max_active = max(max_active, active)
            events.append(("enter", 3))
        run3_entered.set()
        with state_lock:
            events.append(("exit", 3))
            active -= 1
        return {"entries": [], "singlets": [], "depth": "deep"}

    try:
        first = slot.start(run1, version="v1")
        assert run1_entered.wait(5)

        second = slot.start(run2, version="v2")
        third = slot.start(run3, version="v3")
        assert first["scan_id"] != second["scan_id"] != third["scan_id"]
        assert events == [("enter", 1)]

        release_run1.set()
        assert run3_entered.wait(5)
        for thread in list(worker_threads):
            thread.join(5)
            assert not thread.is_alive()

        assert max_active == 1
        assert events == [("enter", 1), ("exit", 1), ("enter", 3), ("exit", 3)]
        final = slot.status(third["scan_id"])
        assert final["state"] == "done"
        assert slot.plan(third["scan_id"])[0] == "v3"
    finally:
        release_run1.set()
        slot.close()
        for thread in list(worker_threads):
            if thread.is_alive():
                thread.join(5)
