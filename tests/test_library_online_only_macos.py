"""macOS dataless files must not be opened by library scans or imports."""

from __future__ import annotations

import builtins
import ctypes
import errno
import gzip
import io
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from threading import local
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from tests.library_scan_helpers import _files, _scan, _scan_server, _until_done
from tests.server_helpers import _serve
from tests.test_mygenomes import _mg
from tests.test_online_only_files import _DecoratedScandir, _forbid_reads
from tests.test_shared_library_mygenomes import _inventory, _raw, _vcf
from tests.vep_pgs_helpers import BGZF_EOF, bgzf_block
from wgsextract_cli.api import ExtractRegionParams
from wgsextract_cli.api._specs.mygenomes import MyGenomesImportParams
from wgsextract_cli.commands.mygenomes import run_import
from wgsextract_cli.core import dataless_io, execution_context, paths
from wgsextract_cli.core.mygenomes.catalog import create_entry
from wgsextract_cli.core.mygenomes.facts import file_facts_from_stream
from wgsextract_cli.core.mygenomes.plan import add_files, catalog_file
from wgsextract_cli.core.mygenomes.scan import PLAN_SCHEMA
from wgsextract_cli.core.online_only import local_reads_only, reference_read
from wgsextract_cli.core.pinned_folder import PinnedFolder
from wgsextract_cli.core.raw.dfasta_info import analyze_dfasta_file
from wgsextract_cli.core.raw.reader import DiploidFastaReader
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.server import library_mygenomes
from wgsextract_cli.server.job_paths import online_only_input_entries
from wgsextract_cli.server.library import _id
from wgsextract_cli.server.operations import PathGuard

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Simulates macOS on POSIX")

_SF_DATALESS = 0x40000000
_UF_COMPRESSED = 0x00000020


def _patch_macos_stat_flags(
    monkeypatch: pytest.MonkeyPatch, flags_by_path: dict[Path, int]
) -> None:
    flags_by_inode = {
        path.stat().st_ino: flags for path, flags in flags_by_path.items()
    }
    real_stat = os.stat
    real_scandir = os.scandir

    def decorate(info: Any, inode: int) -> Any:
        if inode not in flags_by_inode:
            return info
        fields = {
            name: getattr(info, name) for name in dir(info) if name.startswith("st_")
        }
        fields["st_flags"] = flags_by_inode[inode]
        return SimpleNamespace(**fields)

    def stat_with_flags(*args: Any, **kwargs: Any) -> Any:
        info = real_stat(*args, **kwargs)
        return decorate(info, info.st_ino)

    def stat_entry(entry: os.DirEntry[str], follow_symlinks: bool) -> Any:
        info = entry.stat(follow_symlinks=follow_symlinks)
        return decorate(info, info.st_ino)

    def wrapped_scandir(path: Any = ".") -> _DecoratedScandir:
        return _DecoratedScandir(real_scandir(path), stat_entry)

    macos = SimpleNamespace(platform="darwin")
    monkeypatch.setattr(paths, "sys", macos)
    monkeypatch.setattr(library_mygenomes, "sys", macos)
    monkeypatch.setattr(os, "stat", stat_with_flags)
    monkeypatch.setattr(os, "scandir", wrapped_scandir)
    monkeypatch.setattr(os, "supports_fd", os.supports_fd | {wrapped_scandir})


@pytest.mark.parametrize(
    "flag_fields", [{}, {"st_flags": None}], ids=["missing", "none"]
)
def test_is_cloud_offline_treats_unavailable_macos_flags_as_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag_fields: dict[str, None]
) -> None:
    sample = tmp_path / "sample.vcf"
    sample.touch()
    info = SimpleNamespace(st_mode=sample.stat().st_mode, **flag_fields)
    monkeypatch.setattr(paths, "sys", SimpleNamespace(platform="darwin"))

    assert not paths.is_cloud_offline(info)


def test_is_cloud_offline_path_checks_macos_dataless_not_compression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = tmp_path / "sample.vcf"
    sample.touch()
    compressed = tmp_path / "compressed.vcf"
    compressed.touch()
    folder = tmp_path / "folder"
    folder.mkdir()
    link = tmp_path / "link.vcf"
    link.symlink_to(sample)
    _patch_macos_stat_flags(
        monkeypatch,
        {sample: _SF_DATALESS, compressed: _UF_COMPRESSED, folder: _SF_DATALESS},
    )
    attempts = _forbid_reads(monkeypatch, {sample, compressed})

    assert paths.is_cloud_offline_path(sample, follow_symlinks=False)
    assert not paths.is_cloud_offline_path(compressed)
    assert not paths.is_cloud_offline_path(folder)
    assert paths.is_cloud_offline_path(link)
    assert not paths.is_cloud_offline_path(link, follow_symlinks=False)
    monkeypatch.setattr(paths, "sys", SimpleNamespace(platform="linux"))
    assert not paths.is_cloud_offline(sample.stat())
    assert not paths.is_cloud_offline_path(sample)
    assert attempts == []


def test_get_library_lists_managed_macos_placeholder_without_opening_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    managed = tmp_path / "managed"
    sample = managed / "Alice" / "genome_Alice.txt"
    sample.parent.mkdir(parents=True)
    sample.write_text("# This data file generated by 23andMe\n", encoding="utf-8")
    _patch_macos_stat_flags(monkeypatch, {sample: _SF_DATALESS})
    attempts = _forbid_reads(monkeypatch, {sample})

    with _serve(tmp_path, [managed], mygenomes_root=managed) as client:
        [person] = _inventory(client)["people"]
        [file] = person["files"]
        assert file["name"] == sample.name
        assert file["status"] == "online_only"

    assert attempts == []


@pytest.mark.parametrize("depth", ["quick", "deep"])
def test_library_scan_with_origin_marks_and_import_do_not_open_macos_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, depth: str
) -> None:
    managed = tmp_path / "managed"
    managed.mkdir()
    intake = tmp_path / "intake"
    sample = _vcf(intake / "Alice" / "LAB1234.vcf", "LAB1234")
    state = tmp_path / "state"
    state.mkdir()
    # A mark on a different path exercises the fallback canonical lookup for sample.
    (state / "library.json").write_text(
        json.dumps(
            {
                "revision": "test",
                "assignments": {},
                "people": {},
                "visibility": {},
                "origins": {_id(intake / "a-different.vcf"): "generated"},
            }
        ),
        encoding="utf-8",
    )
    _patch_macos_stat_flags(monkeypatch, {sample: _SF_DATALESS})
    attempts = _forbid_reads(monkeypatch, {sample})

    with _serve(
        tmp_path, [managed], browse_roots=[intake], mygenomes_root=managed
    ) as client:
        status, response = client.request(
            "POST", "/library/scan", {"path": str(intake), "depth": depth}
        )
        scan_id = None
        if depth == "deep":
            assert status == 202, response
            scan_id = response["scan_id"]
            view = _until_done(client, scan_id)
            assert view["state"] == "done", view
            plan = view["plan"]
        else:
            assert status == 200, response
            plan = response
        [proposal] = plan["entries"]
        [file] = proposal["files"]
        assert file["name"] == sample.name
        assert file["online_only"] is True
        assert file["include"] is False

        version = _inventory(client)["version"]
        # Only the quick plan can be reviewed and submitted without releasing
        # the retained deep plan. Exercise skipping on the quick path.
        if scan_id is None:
            status, skipped = client.request(
                "POST", "/library/import", {"version": version, "plan": plan}
            )
            assert status == 200, skipped
            assert skipped["imported"] == []
            file["include"] = True
            review = {"plan": plan}
        else:
            review = {
                "scan_id": scan_id,
                "decisions": [{"key": proposal["key"], "lab": [file["id"]]}],
            }
        status, refused = client.request(
            "POST", "/library/import", {"version": version, **review}
        )
        assert (status, refused["error"]["code"]) == (409, "online_only")
        assert _inventory(client)["people"] == []

    assert attempts == []


def test_load_mygenomes_catalog_keeps_macos_placeholder_without_opening_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    managed = tmp_path / "managed"
    sample = _vcf(tmp_path / "intake" / "sample.vcf", "LAB1234")
    entry = create_entry("Alice", "genome", managed)
    add_files(entry, [catalog_file(sample, managed)])
    entry.save()
    _patch_macos_stat_flags(monkeypatch, {sample: _SF_DATALESS})
    attempts = _forbid_reads(monkeypatch, {sample})

    snapshot = library_mygenomes.load_mygenomes_catalog(managed, PathGuard([managed]))

    [(file, _)] = snapshot.files.values()
    assert file["name"] == sample.name
    assert file["status"] == "online_only"
    assert attempts == []


@pytest.mark.parametrize(
    ("on_disk_name", "alias_name"),
    [("Sample.vcf", "sample.vcf"), ("Jose\u0301.vcf", "José.vcf")],
    ids=["case", "unicode-normalization"],
)
def test_canonical_file_keeps_the_on_disk_spelling_when_macos_file_becomes_dataless(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on_disk_name: str, alias_name: str
) -> None:
    sample = _vcf(tmp_path.resolve() / on_disk_name, "LAB1234")
    alias = sample.with_name(alias_name)
    has_alias = alias.exists()
    before = library_mygenomes.canonical_file(
        alias if has_alias and sys.platform == "darwin" else sample
    )
    assert before is not None
    # Simulate the alias lookup on volumes that do not recognize it natively.
    if not has_alias:
        real_stat = os.stat

        def stat_with_alias(path: Any, *args: Any, **kwargs: Any) -> Any:
            return real_stat(sample if path == alias else path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", stat_with_alias)
    _patch_macos_stat_flags(monkeypatch, {sample: _SF_DATALESS})
    attempts = _forbid_reads(monkeypatch, {sample, alias})

    after = library_mygenomes.canonical_file(alias)

    assert after is not None
    assert after[0] == before[0] == sample
    assert attempts == []


def test_mygenomes_scan_and_add_leave_macos_placeholders_unselected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    managed = tmp_path / "managed"
    intake = tmp_path / "intake"
    local = _vcf(intake / "LAB1234.vcf", "LAB1234")
    offline = _vcf(intake / "LAB5678.vcf", "LAB5678")
    _patch_macos_stat_flags(monkeypatch, {offline: _SF_DATALESS})
    attempts = _forbid_reads(monkeypatch, {offline})

    plan = _mg(managed, "scan", str(intake))
    files = {f["name"]: f for item in plan["entries"] for f in item["files"]}
    assert files[offline.name]["online_only"] is True
    assert files[offline.name]["include"] is False

    result = _mg(managed, "add", str(intake))
    [entry] = result["changed"]
    assert entry["added"] == [str(local)]
    assert attempts == []


def test_mygenomes_import_lists_selected_macos_placeholders_before_saving_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    managed = tmp_path / "managed"
    local = _vcf(tmp_path / "LAB1234.vcf", "LAB1234")
    offline = _vcf(tmp_path / "LAB5678.vcf", "LAB5678")
    also_offline = _vcf(tmp_path / "LAB9012.vcf", "LAB9012")
    unselected = _vcf(tmp_path / "LAB3456.vcf", "LAB3456")
    plan = tmp_path / "plan.json"
    plan.write_text(
        json.dumps(
            {
                "schema": PLAN_SCHEMA,
                "entries": [
                    {"files": [{"path": str(local)}]},
                    {"files": [{"path": str(offline)}, {"path": str(also_offline)}]},
                    {"files": [{"path": str(unselected), "include": False}]},
                ],
            }
        ),
        encoding="utf-8",
    )
    placeholders = {offline, also_offline, unselected}
    _patch_macos_stat_flags(monkeypatch, dict.fromkeys(placeholders, _SF_DATALESS))
    attempts = _forbid_reads(monkeypatch, placeholders)

    with pytest.raises(UsageError, match="Nothing imported") as caught:
        run_import(MyGenomesImportParams(plan=plan, mygenomes_library=managed))

    assert str(offline) in str(caught.value)
    assert str(also_offline) in str(caught.value)
    assert str(unselected) not in str(caught.value)
    assert not managed.exists()
    assert attempts == []


@pytest.mark.parametrize("offline_file", ["plan.json", "sample.vcf"])
def test_mygenomes_import_refuses_macos_placeholder_before_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offline_file: str
) -> None:
    managed = tmp_path / "managed"
    sample = _vcf(tmp_path / "sample.vcf", "LAB1234")
    plan = tmp_path / "plan.json"
    plan.write_text(
        json.dumps(
            {"schema": PLAN_SCHEMA, "entries": [{"files": [{"path": str(sample)}]}]}
        ),
        encoding="utf-8",
    )
    placeholder = tmp_path / offline_file
    _patch_macos_stat_flags(monkeypatch, {placeholder: _SF_DATALESS})
    attempts = _forbid_reads(monkeypatch, {placeholder})

    with pytest.raises(UsageError, match=r"available on this device"):
        run_import(MyGenomesImportParams(plan=plan, mygenomes_library=managed))

    assert not managed.exists()
    assert attempts == []


@pytest.fixture
def mac_thread_io_policy(monkeypatch: pytest.MonkeyPatch) -> Any:
    state = local()

    def get_policy(policy_type: int, scope: int) -> int:
        assert (policy_type, scope) == (3, 1)
        return getattr(state, "policy", 2)

    def set_policy(policy_type: int, scope: int, policy: int) -> int:
        assert (policy_type, scope) == (3, 1)
        state.policy = policy
        return 0

    libc = SimpleNamespace(
        getiopolicy_np=Mock(side_effect=get_policy),
        setiopolicy_np=Mock(side_effect=set_policy),
    )
    loader = Mock(return_value=libc)
    monkeypatch.setattr(dataless_io, "IS_DARWIN", True)
    monkeypatch.setattr(paths, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(ctypes, "CDLL", loader)
    return SimpleNamespace(current=lambda: get_policy(3, 1), loader=loader)


def _refuse_open_after_stat(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    policy: Any,
    *,
    after: int = 0,
    include_string_opens: bool = False,
) -> list[Path]:
    attempts: list[Path] = []
    original = Path.open

    def evicted(target: Path, *args: Any, **kwargs: Any) -> Any:
        nonlocal after
        if target == path:
            if after:
                after -= 1
            else:
                attempts.append(target)
                assert policy.current() == 1
                raise OSError(errno.EDEADLK, os.strerror(errno.EDEADLK), str(target))
        return original(target, *args, **kwargs)

    monkeypatch.setattr(Path, "open", evicted)
    if include_string_opens:
        builtin_open = builtins.open

        def evicted_string(target: Any, *args: Any, **kwargs: Any) -> Any:
            if target == str(path):
                return evicted(path, *args, **kwargs)
            return builtin_open(target, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", evicted_string)
    return attempts


def _refuse_read_after_open(
    monkeypatch: pytest.MonkeyPatch, path: Path, policy: Any
) -> list[Path]:
    attempts: list[Path] = []
    info = path.stat()
    original = os.fdopen

    class DatalessStream(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            attempts.append(path)
            assert policy.current() == 1
            raise OSError(errno.EDEADLK, os.strerror(errno.EDEADLK), str(path))

    def evicted(fd: int, *args: Any, **kwargs: Any) -> Any:
        stream = original(fd, *args, **kwargs)
        if not os.path.samestat(info, os.fstat(fd)):
            return stream
        stream.close()
        return DatalessStream(b"\0" * 64)

    monkeypatch.setattr(os, "fdopen", evicted)
    return attempts


def _refuse_os_open_after_stat(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    policy: Any,
    *,
    on_refusal: Callable[[], None] | None = None,
) -> list[Path]:
    attempts: list[Path] = []
    original = os.open
    parent_info = path.parent.stat()

    def evicted(target: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        dir_fd = kwargs.get("dir_fd")
        if target == str(path) or (
            target == path.name
            and dir_fd is not None
            and os.path.samestat(os.fstat(dir_fd), parent_info)
        ):
            attempts.append(path)
            assert policy.current() == 1
            if on_refusal is not None:
                on_refusal()
            raise OSError(errno.EDEADLK, os.strerror(errno.EDEADLK), str(path))
        return original(target, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", evicted)
    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {evicted})
    return attempts


def test_dataless_io_restores_the_previous_thread_policy_even_on_error(
    mac_thread_io_policy: Any,
) -> None:
    with pytest.raises(ValueError, match="scan failed"):
        with dataless_io.without_dataless_materialization():
            assert mac_thread_io_policy.current() == 1
            with dataless_io.without_dataless_materialization():
                assert mac_thread_io_policy.current() == 1
            assert mac_thread_io_policy.current() == 1
            raise ValueError("scan failed")
    assert mac_thread_io_policy.current() == 2
    mac_thread_io_policy.loader.assert_called_with(None, use_errno=True)
    libc = mac_thread_io_policy.loader.return_value
    assert libc.getiopolicy_np.argtypes == [ctypes.c_int, ctypes.c_int]
    assert libc.getiopolicy_np.restype is ctypes.c_int
    assert libc.setiopolicy_np.argtypes == [ctypes.c_int, ctypes.c_int, ctypes.c_int]
    assert libc.setiopolicy_np.restype is ctypes.c_int


def test_approved_reference_read_can_materialize_inside_unapproved_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_thread_io_policy: Any
) -> None:
    outer = tmp_path / "local"
    cloud = tmp_path / "approved"
    cloud.write_bytes(b"reference")
    _patch_macos_stat_flags(monkeypatch, {cloud: _SF_DATALESS})
    original = Path.open

    def cloud_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == cloud and mac_thread_io_policy.current() == 1:
            raise OSError(errno.EDEADLK, os.strerror(errno.EDEADLK), str(path))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", cloud_open)
    with execution_context.bound(
        server_job=True,
        approved_online_only=frozenset({execution_context.online_only_key(cloud)}),
    ):
        with reference_read(outer):
            assert mac_thread_io_policy.current() == 1
            with reference_read(cloud):
                assert cloud.read_bytes() == b"reference"
            assert mac_thread_io_policy.current() == 1
            with pytest.raises(ValueError, match="read failed"), reference_read(cloud):
                raise ValueError("read failed")
            assert mac_thread_io_policy.current() == 1
            with local_reads_only(), pytest.raises(dataless_io.OnlineOnlyError):
                with reference_read(cloud):
                    cloud.read_bytes()
    assert mac_thread_io_policy.current() == 2


@pytest.mark.parametrize("suffix", [".fai", ".gzi"])
@pytest.mark.parametrize("approved", [True, False], ids=["approved", "unapproved"])
def test_indexed_fasta_read_materializes_only_approved_indexes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mac_thread_io_policy: Any,
    suffix: str,
    approved: bool,
) -> None:
    # Keep the older implementation collectable for the red-green replay.
    from wgsextract_cli.core.online_only import indexed_fasta_read

    fasta = tmp_path / "reference.fa.gz"
    payload = bgzf_block(b">chr1\nACGT\n") + BGZF_EOF
    fasta.write_bytes(payload)
    index = Path(f"{fasta}{suffix}")
    index.write_bytes(b"index")
    _patch_macos_stat_flags(monkeypatch, {index: _SF_DATALESS})
    original = Path.open
    materialized = False

    class DatalessIndex(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            nonlocal materialized
            if mac_thread_io_policy.current() == 1:
                raise OSError(errno.EDEADLK, os.strerror(errno.EDEADLK), str(index))
            materialized = True
            return super().read(size)

    def cloud_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == index and not materialized:
            return DatalessIndex(b"index")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", cloud_open)
    approvals = frozenset(
        {execution_context.online_only_key(index)} if approved else ()
    )
    with execution_context.bound(cli_run=True, approved_online_only=approvals):
        if approved:
            with indexed_fasta_read(fasta):
                assert mac_thread_io_policy.current() == 1
                assert fasta.read_bytes() == payload
                assert index.read_bytes() == b"index"
        else:
            with (
                pytest.raises(dataless_io.OnlineOnlyError, match=index.name),
                indexed_fasta_read(fasta),
            ):
                pytest.fail("Entered the combined read with an unapproved index")
    assert materialized is approved
    assert mac_thread_io_policy.current() == 2


def test_dataless_io_does_not_load_the_policy_on_other_platforms(
    monkeypatch: pytest.MonkeyPatch, mac_thread_io_policy: Any
) -> None:
    monkeypatch.setattr(dataless_io, "IS_DARWIN", False)
    monkeypatch.setattr(sys, "platform", "darwin")
    with (
        dataless_io.without_dataless_materialization(),
        dataless_io.with_dataless_materialization(),
    ):
        assert mac_thread_io_policy.current() == 2
    mac_thread_io_policy.loader.assert_not_called()


def test_get_library_keeps_a_catalogued_file_evicted_after_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_thread_io_policy: Any
) -> None:
    managed = tmp_path / "managed"
    sample = _raw(tmp_path / "intake" / "sample.txt").resolve()
    entry = create_entry("Alice", "genome", managed)
    add_files(entry, [catalog_file(sample, managed)])
    entry.save()
    attempts = _refuse_open_after_stat(monkeypatch, sample, mac_thread_io_policy)

    # The external file is found only by loading the My Genomes catalog.
    with _serve(tmp_path, [managed], mygenomes_root=managed) as client:
        [person] = _inventory(client)["people"]
        [file] = person["files"]
        assert file["name"] == sample.name
        assert file["status"] == "online_only"

    assert attempts


@pytest.mark.parametrize(("suffix", "kind"), [("vcf", "VCF"), ("txt", "unknown")])
def test_browse_lists_a_file_whose_open_is_refused_as_online_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mac_thread_io_policy: Any,
    suffix: str,
    kind: str,
) -> None:
    intake = tmp_path.resolve() / "intake"
    sample = _raw(intake / f"sample.{suffix}")
    attempts = _refuse_os_open_after_stat(monkeypatch, sample, mac_thread_io_policy)

    with _serve(tmp_path, [intake], browse_roots=[intake]) as client:
        status, body = client.request("GET", f"/browse?root={_id(intake)}")
        assert status == 200, body
        [entry] = body["entries"]
        assert entry["name"] == sample.name
        assert entry["kind"] == kind
        assert entry["online_only"] is True
        assert "file_version" not in entry
    assert attempts == [sample]


def _write_legacy_registry(
    tmp_path: Path,
    locations: dict[Path, dict[str, str]],
    *,
    people: dict[str, dict[str, str]] | None = None,
) -> Path:
    state = tmp_path / "state"
    state.mkdir()
    registry = state / "library.json"
    registry.write_text(
        json.dumps(
            {
                "revision": "legacy",
                "assignments": {
                    _id(sample): {
                        "person": "1" * 32,
                        "name": "Alice",
                        "fingerprint": "legacy",
                        **location,
                    }
                    for sample, location in locations.items()
                },
                "people": people or {},
                "visibility": {},
            }
        ),
        encoding="utf-8",
    )
    return registry


@pytest.mark.parametrize("durable", [True, False], ids=["absolute", "root-relative"])
def test_get_library_keeps_a_registry_assignment_evicted_before_fingerprinting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mac_thread_io_policy: Any,
    durable: bool,
) -> None:
    managed = tmp_path / "managed"
    managed.mkdir()
    intake = tmp_path.resolve() / "intake"
    sample = _vcf(intake / "sample.vcf", "LAB1234")
    location = (
        {"location": str(sample)}
        if durable
        else {"root": _id(intake), "path": sample.name}
    )
    _write_legacy_registry(tmp_path, {sample: location})
    attempts = _refuse_os_open_after_stat(
        monkeypatch,
        sample,
        mac_thread_io_policy,
        on_refusal=lambda: _patch_macos_stat_flags(monkeypatch, {sample: _SF_DATALESS}),
    )

    with _serve(tmp_path, [managed], browse_roots=[intake]) as client:
        [person] = _inventory(client, including_unlisted=True)["people"]
        assert person["name"] == "Alice"
        [file] = person["files"]
        assert file["name"] == sample.name
        assert file["status"] == "online_only"
        assert "selection" not in file
    assert attempts == [sample]


def test_create_person_inventory_keeps_a_registry_assignment_evicted_after_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_thread_io_policy: Any
) -> None:
    managed = tmp_path / "managed"
    managed.mkdir()
    intake = tmp_path.resolve() / "intake"
    sample = _vcf(intake / "sample.vcf", "LAB1234")
    _write_legacy_registry(tmp_path, {sample: {"location": str(sample)}})

    with _serve(tmp_path, [managed], browse_roots=[intake]) as client:
        with monkeypatch.context() as patches:
            _patch_macos_stat_flags(patches, {sample: _SF_DATALESS})
            initial = _inventory(client)
        # It looks local again until the mutation's inventory tries to open it.
        attempts = _refuse_os_open_after_stat(
            monkeypatch,
            sample,
            mac_thread_io_policy,
            on_refusal=lambda: _patch_macos_stat_flags(
                monkeypatch, {sample: _SF_DATALESS}
            ),
        )
        status, body = client.request(
            "POST", "/library/people", {"version": initial["version"], "name": "Bob"}
        )
        assert status == 200, body
        after = _inventory(client)
        assert body["version"] == after["version"]
        alice, bob = after["people"]
        assert bob["id"] == body["person_id"]
        [file] = alice["files"]
        assert file["status"] == "online_only"
    assert attempts == [sample]


def test_startup_migration_guards_catalog_reads_and_canonical_file_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_thread_io_policy: Any
) -> None:
    managed = tmp_path.resolve() / "managed"
    sample = _vcf(tmp_path.resolve() / "intake" / "sample.vcf", "LAB1234")
    entry = create_entry("Bob", "genome", managed)
    entry.save()
    bob_id = _id(entry.folder)
    registry = _write_legacy_registry(
        tmp_path,
        {sample: {"location": str(sample)}},
        people={bob_id: {"note": "legacy note"}},
    )
    original = Path.open
    catalog_reads = []

    def guarded_catalog_read(target: Path, *args: Any, **kwargs: Any) -> Any:
        if target == entry.config_path:
            assert mac_thread_io_policy.current() == 1
            catalog_reads.append(target)
        return original(target, *args, **kwargs)

    with monkeypatch.context() as patches:
        patches.setattr(library_mygenomes, "sys", SimpleNamespace(platform="darwin"))
        patches.setattr(Path, "open", guarded_catalog_read)
        attempts = _refuse_os_open_after_stat(
            patches,
            sample,
            mac_thread_io_policy,
            on_refusal=lambda: _patch_macos_stat_flags(patches, {sample: _SF_DATALESS}),
        )
        with _serve(tmp_path, [managed], mygenomes_root=managed):
            assert mac_thread_io_policy.current() == 2

    assert attempts == [sample]
    assert catalog_reads
    assert "legacy note" in entry.config_path.read_text(encoding="utf-8")
    persisted = json.loads(registry.read_text(encoding="utf-8"))
    assert _id(sample) in persisted["assignments"]
    assert bob_id not in persisted["people"]


@pytest.mark.parametrize("placeholder_flag", [True, False], ids=["flagged", "raced"])
def test_startup_migration_keeps_a_person_with_an_evicted_file_together(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mac_thread_io_policy: Any,
    placeholder_flag: bool,
) -> None:
    managed = tmp_path / "managed"
    intake = tmp_path.resolve() / "intake"
    local = _vcf(intake / "local.vcf", "LAB1234")
    evicted = _vcf(intake / "evicted.vcf", "LAB1234")
    edit = {"name": "Alice edited", "note": "legacy note"}
    registry = _write_legacy_registry(
        tmp_path,
        {path: {"location": str(path)} for path in (local, evicted)},
        people={"1" * 32: edit},
    )
    before = registry.read_bytes()
    with monkeypatch.context() as patches:
        if placeholder_flag:
            _patch_macos_stat_flags(patches, {evicted: _SF_DATALESS})
            # Simulate the flag without substituting Darwin path lookups on Linux.
            patches.setattr(library_mygenomes, "sys", sys)
            attempts = _forbid_reads(patches, {evicted})
        else:
            attempts = _refuse_open_after_stat(patches, evicted, mac_thread_io_policy)
        with _serve(tmp_path, [managed], mygenomes_root=managed):
            pass
        assert attempts == ([] if placeholder_flag else [evicted])
        assert not list(managed.rglob("genome-config.toml"))
        assert registry.read_bytes() == before

    with _serve(tmp_path, [managed], mygenomes_root=managed) as client:
        [person] = _inventory(client)["people"]
        assert person["name"] == edit["name"]
        assert person["note"] == edit["note"]
        assert {file["name"] for file in person["files"]} == {local.name, evicted.name}
    [config] = managed.rglob("genome-config.toml")
    assert config.is_file()
    persisted = json.loads(registry.read_text(encoding="utf-8"))
    assert persisted["assignments"] == {}
    assert persisted["people"] == {}


def test_get_library_keeps_a_catalogued_fastq_evicted_before_readiness_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_thread_io_policy: Any
) -> None:
    managed = tmp_path / "managed"
    intake = tmp_path / "intake"
    intake.mkdir()
    sample = (intake / "sample.fastq").resolve()
    sample.write_bytes(b"@read\nACGT\n+\nIIII\n")
    entry = create_entry("Alice", "genome", managed)
    add_files(entry, [catalog_file(sample, managed)])
    entry.save()
    attempts = _refuse_open_after_stat(monkeypatch, sample, mac_thread_io_policy)

    with _serve(
        tmp_path, [managed], browse_roots=[intake], mygenomes_root=managed
    ) as client:
        [person] = _inventory(client)["people"]
        [file] = person["files"]
        assert file["name"] == sample.name
        assert file["status"] == "online_only"

    assert attempts == [sample]


def test_get_library_keeps_a_vcf_evicted_during_readiness_header_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_thread_io_policy: Any
) -> None:
    root = tmp_path.resolve() / "library"
    sample = _vcf(root / "Alice" / "LAB1234.vcf", "LAB1234")
    attempts = _refuse_open_after_stat(monkeypatch, sample, mac_thread_io_policy)

    with _serve(tmp_path, [root], browse_roots=[root]) as client:
        [person] = _inventory(client, including_unlisted=True)["people"]
        [file] = person["files"]
        assert file["name"] == sample.name
        assert file["status"] == "online_only"
        assert "selection" not in file
    assert attempts == [sample]


def test_get_library_keeps_a_dfasta_evicted_during_readiness_header_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_thread_io_policy: Any
) -> None:
    root = tmp_path.resolve() / "library"
    sample = root / "Alice" / "sample.dfna"
    sample.parent.mkdir(parents=True)
    sample.write_bytes(b">chr1 [format=wgse-diploid-fasta/1]\nACGT\n")
    attempts = _refuse_open_after_stat(monkeypatch, sample, mac_thread_io_policy)

    with _serve(tmp_path, [root], browse_roots=[root]) as client:
        [person] = _inventory(client, including_unlisted=True)["people"]
        [file] = person["files"]
        assert file["name"] == sample.name
        assert file["status"] == "online_only"
        assert "selection" not in file
    assert attempts == [sample]


@pytest.mark.parametrize("read", ["bgzf", "gzip", "order"])
def test_get_library_recovers_a_vcf_evicted_after_readiness_header_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mac_thread_io_policy: Any,
    read: str,
) -> None:
    root = tmp_path.resolve() / "library"
    suffix = ".vcf.gz" if read == "gzip" else ".vcf"
    sample = _vcf(root / "Alice" / ("LAB1234" + suffix), "LAB1234")
    if read == "gzip":
        sample.write_bytes(gzip.compress(sample.read_bytes()))

    with _serve(tmp_path, [root], browse_roots=[root]) as client:
        with monkeypatch.context() as patches:
            if read == "bgzf":
                original = builtins.open
                attempts = []

                def evicted(path: Any, *args: Any, **kwargs: Any) -> Any:
                    if path == str(sample):
                        attempts.append(sample)
                        assert mac_thread_io_policy.current() == 1
                        raise OSError(errno.EDEADLK, os.strerror(errno.EDEADLK), path)
                    return original(path, *args, **kwargs)

                patches.setattr(builtins, "open", evicted)
            else:
                # Leave the two Path.open calls in probe_vcf_header alone.
                attempts = _refuse_open_after_stat(
                    patches, sample, mac_thread_io_policy, after=2
                )
            [person] = _inventory(client, including_unlisted=True)["people"]
            [file] = person["files"]
            assert file["status"] == "online_only"
            assert "selection" not in file
        assert attempts == [sample]

        # The same path and stamp must not retain a cached refusal or blocker.
        [person] = _inventory(client, including_unlisted=True)["people"]
        [file] = person["files"]
        assert file["status"] == "ready"
        assert file["readiness"]["quick_compress"] is True
        assert "selection" in file


def test_get_library_marks_a_file_evicted_during_selection_online_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_thread_io_policy: Any
) -> None:
    root = tmp_path.resolve() / "library"
    sample = _vcf(root / "Alice" / "LAB1234.vcf", "LAB1234")
    attempts = _refuse_os_open_after_stat(monkeypatch, sample, mac_thread_io_policy)

    with _serve(tmp_path, [root], browse_roots=[root]) as client:
        [person] = _inventory(client, including_unlisted=True)["people"]
        [file] = person["files"]
        assert file["name"] == sample.name
        assert file["status"] == "online_only"
        assert "selection" not in file
    assert attempts == [sample]


def test_get_library_keeps_a_vcf_evicted_during_sex_header_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_thread_io_policy: Any
) -> None:
    root = tmp_path.resolve() / "library"
    sample = _vcf(root / "Alice" / "LAB1234.vcf", "LAB1234")
    local = _vcf(sample.with_name("LAB5678.vcf"), "LAB5678")
    SampleWorkspace(sample.parent).set_overrides({"sex": "Female"}, sample)

    with _serve(tmp_path, [root], browse_roots=[root]) as client:
        # Warm readiness facts so the refused open is in the sex header check.
        [person] = _inventory(client, including_unlisted=True)["people"]
        before = {file["name"]: file for file in person["files"]}
        assert before[sample.name]["sex_evidence"]["declared"]
        assert "selection" in before[sample.name]
        attempts = _refuse_open_after_stat(monkeypatch, sample, mac_thread_io_policy)

        [person] = _inventory(client, including_unlisted=True)["people"]
        after = {file["name"]: file for file in person["files"]}
        assert after[sample.name]["status"] == "online_only"
        assert after[sample.name]["generation"] == before[sample.name]["generation"]
        assert "selection" not in after[sample.name]
        assert after[local.name]["status"] == "ready"
        assert after[local.name]["selection"] == before[local.name]["selection"]
    assert attempts == [sample]


def test_catalogued_allowed_paths_does_not_materialize_a_file_evicted_after_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_thread_io_policy: Any
) -> None:
    managed = tmp_path / "managed"
    sample = _raw(tmp_path / "intake" / "sample.txt").resolve()
    entry = create_entry("Alice", "genome", managed)
    add_files(entry, [catalog_file(sample, managed)])
    entry.save()
    attempts = _refuse_open_after_stat(monkeypatch, sample, mac_thread_io_policy)

    assert library_mygenomes.catalogued_allowed_paths(managed) == {str(sample)}
    assert attempts == [sample]
    assert mac_thread_io_policy.current() == 2


@pytest.mark.parametrize("suffix", ["vcf", "dfna", "dfna.gz", "dfna.bgz"])
def test_mygenomes_scan_and_catalog_file_handle_eviction_after_stat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mac_thread_io_policy: Any,
    suffix: str,
) -> None:
    managed = tmp_path / "managed"
    sample = tmp_path.resolve() / "intake" / f"LAB1234.{suffix}"
    if suffix == "vcf":
        _vcf(sample, "LAB1234")
    else:
        sample.parent.mkdir()
        header = b">chr1 [name=LAB1234] [format=wgse-diploid-fasta/1]\nACGT\n"
        sample.write_bytes(header if suffix == "dfna" else gzip.compress(header))

    with monkeypatch.context() as patches:
        scan_opens = _refuse_os_open_after_stat(patches, sample, mac_thread_io_policy)
        plan = _mg(managed, "scan", str(sample.parent))
    [proposal] = plan["entries"]
    [file] = proposal["files"]
    assert file["online_only"] is True
    assert file["include"] is False
    assert scan_opens == [sample]

    catalog_opens = _refuse_open_after_stat(monkeypatch, sample, mac_thread_io_policy)
    with pytest.raises(UsageError, match="available on this device") as refused:
        catalog_file(sample, managed)
    assert sample.name in str(refused.value)
    assert catalog_opens == [sample]
    assert mac_thread_io_policy.current() == 2


def test_mygenomes_scan_reports_a_file_evicted_during_its_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_thread_io_policy: Any
) -> None:
    managed = tmp_path / "managed"
    sample = _vcf(tmp_path / "intake" / "LAB1234.vcf", "LAB1234")
    attempts = _refuse_read_after_open(monkeypatch, sample, mac_thread_io_policy)

    plan = _mg(managed, "scan", str(sample.parent))
    [proposal] = plan["entries"]
    [file] = proposal["files"]
    assert file["online_only"] is True
    assert file["include"] is False
    assert attempts == [sample]
    assert mac_thread_io_policy.current() == 2


@pytest.mark.parametrize("depth", ["quick", "deep"])
@pytest.mark.parametrize("suffix", ["vcf", "dfna", "zip"])
def test_library_scan_reports_a_file_evicted_during_its_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mac_thread_io_policy: Any,
    depth: str,
    suffix: str,
) -> None:
    managed = tmp_path / "managed"
    managed.mkdir()
    intake = tmp_path / "intake"
    intake.mkdir()
    # The FASTQ identifies the test even when the ZIP's role can't be sniffed.
    (intake / "LAB1234.fastq").touch()
    sample = intake / f"LAB1234.{suffix}"
    sample.touch()
    attempts = _refuse_read_after_open(monkeypatch, sample, mac_thread_io_policy)

    with _serve(
        tmp_path, [managed], browse_roots=[intake], mygenomes_root=managed
    ) as client:
        status, response = client.request(
            "POST", "/library/scan", {"path": str(intake), "depth": depth}
        )
        if depth == "deep":
            assert status == 202, response
            view = _until_done(client, response["scan_id"])
            assert view["state"] == "done", view
            plan = view["plan"]
        else:
            assert status == 200, response
            plan = response
        [proposal] = plan["entries"]
        file = next(f for f in proposal["files"] if f["name"] == sample.name)
        assert file["online_only"] is True
        assert file["include"] is False

    assert attempts == [sample]


@pytest.mark.parametrize("compressed", [False, True], ids=["plain", "bgzf"])
@pytest.mark.parametrize("cached", [False, True], ids=["new-handle", "cached-handle"])
def test_dfasta_indexed_read_refuses_eviction_after_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mac_thread_io_policy: Any,
    compressed: bool,
    cached: bool,
) -> None:
    raw = b">chr1\nACGT\n"
    sample = tmp_path / ("sample.dfna.gz" if compressed else "sample.dfna")
    payload = bgzf_block(raw) + BGZF_EOF if compressed else raw
    sample.write_bytes(payload)
    Path(f"{sample}.fai").write_bytes(b"chr1\t4\t6\t4\t5\n")
    if compressed:
        Path(f"{sample}.gzi").write_bytes(b"\0" * 8)

    evicted = not cached
    original_open = Path.open

    class DatalessStream(io.BytesIO):
        def seek(self, offset: int, whence: int = 0) -> int:
            assert mac_thread_io_policy.current() == 1
            return super().seek(offset, whence)

        def read(self, size: int = -1) -> bytes:
            assert mac_thread_io_policy.current() == 1
            if evicted:
                raise OSError(errno.EDEADLK, os.strerror(errno.EDEADLK), str(sample))
            return super().read(size)

    def open_body(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == sample:
            return DatalessStream(payload)
        return original_open(path, *args, **kwargs)

    with execution_context.bound(server_job=True), DiploidFastaReader(sample) as reader:
        # The probes see a resident file; body opens still succeed after eviction.
        monkeypatch.setattr(Path, "open", open_body)
        if cached:
            assert reader.fetch_region("chr1", 1, 2).sequence == "AC"
            evicted = True
        with pytest.raises(dataless_io.OnlineOnlyError, match="Make sample"):
            reader.fetch_region("chr1", 3, 4)
    assert mac_thread_io_policy.current() == 2


@pytest.mark.parametrize("metadata", [".fai", ".dict", "manifest.json", "description"])
def test_dfasta_admission_marks_metadata_evicted_before_open_unconfirmed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mac_thread_io_policy: Any,
    metadata: str,
) -> None:
    source = tmp_path / "sample.dfna"
    source.write_bytes(b">chr1 [format=wgse-diploid-fasta/1]\nACGT\n")
    library = tmp_path / "library"
    library.mkdir()
    fasta = (tmp_path if metadata == "manifest.json" else library) / "neutral.fa"
    fasta.write_bytes(b">chr1 Human chromosome 1\nACGT\n")
    index = Path(f"{fasta}.fai")
    index.write_bytes(b"chr1\t4\t26\t4\t5\n")
    dictionary = fasta.with_suffix(".dict")
    dictionary.write_bytes(b"@SQ\tSN:chr1\tLN:4\n")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"files": {"ref": fasta.name}}), encoding="utf-8")
    evicted = {
        ".fai": index,
        ".dict": dictionary,
        "manifest.json": manifest,
        "description": fasta,
    }[metadata]
    attempts = _refuse_open_after_stat(
        monkeypatch, evicted, mac_thread_io_policy, include_string_opens=True
    )
    params = ExtractRegionParams(
        input=source, ref=library, target="autox", formats="vcf"
    )
    with execution_context.bound(
        server_job=True,
        approved_online_only=frozenset({execution_context.online_only_key(evicted)}),
    ):
        planned = online_only_input_entries(
            "extract/region", params, params.to_dict(), PathGuard([str(tmp_path)])
        )
    assert planned.unconfirmed_references == (evicted,)
    assert evicted in attempts
    assert mac_thread_io_policy.current() == 2


def test_raw_info_refuses_eviction_before_the_worker_bgzf_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_thread_io_policy: Any
) -> None:
    sample = tmp_path / "sample.dfna.gz"
    sample.write_bytes(bgzf_block(b">chr1\nACGT\n") + BGZF_EOF)
    Path(f"{sample}.fai").write_bytes(b"chr1\t4\t6\t4\t5\n")
    Path(f"{sample}.gzi").write_bytes(b"\0" * 8)
    attempts = _refuse_open_after_stat(
        monkeypatch, sample, mac_thread_io_policy, after=2, include_string_opens=True
    )

    with execution_context.bound(server_job=True):
        with pytest.raises(dataless_io.OnlineOnlyError, match="Make sample"):
            analyze_dfasta_file(sample)
    assert attempts == [sample]
    assert mac_thread_io_policy.current() == 2


def test_dfasta_stream_facts_propagate_a_dataless_read_refusal(
    mac_thread_io_policy: Any,
) -> None:
    class DatalessStream(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            assert mac_thread_io_policy.current() == 1
            raise OSError(errno.EDEADLK, os.strerror(errno.EDEADLK))

    with DatalessStream() as stream, dataless_io.without_dataless_materialization():
        with pytest.raises(OSError) as refused:
            file_facts_from_stream(stream, "sample.dfna", "fasta")
    assert refused.value.errno == errno.EDEADLK
    assert mac_thread_io_policy.current() == 2


def test_mygenomes_import_refuses_a_plan_evicted_after_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_thread_io_policy: Any
) -> None:
    plan = tmp_path / "plan.json"
    plan.touch()
    attempts = _refuse_open_after_stat(monkeypatch, plan, mac_thread_io_policy)

    with pytest.raises(UsageError, match=r"Make plan\.json available on this device"):
        run_import(
            MyGenomesImportParams(plan=plan, mygenomes_library=tmp_path / "managed")
        )
    assert attempts == [plan]
    assert mac_thread_io_policy.current() == 2


@pytest.mark.parametrize("depth", ["quick", "deep"])
def test_folder_scan_keeps_a_refused_file_unticked_and_the_local_file_selected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mac_thread_io_policy: Any,
    depth: str,
) -> None:
    intake = tmp_path / "intake"
    offline = _vcf(intake / "LAB1234.vcf", "LAB1234").resolve()
    ready = _vcf(intake / "BO2345.vcf", "BO2345")
    attempts: list[Path] = []
    real_open = PinnedFolder.open

    def evicted(folder: PinnedFolder, name: str, flags: int, mode: int = 0o666) -> int:
        if folder.path / name == offline:
            attempts.append(offline)
            assert mac_thread_io_policy.current() == 1
            raise OSError(errno.EDEADLK, os.strerror(errno.EDEADLK), str(offline))
        return real_open(folder, name, flags, mode)

    monkeypatch.setattr(PinnedFolder, "open", evicted)
    with _scan_server(tmp_path, intake) as client:
        status, result = _scan(client, intake, depth=depth)
        if depth == "deep":
            assert status == 202, result
            done = _until_done(client, result["scan_id"])
            assert done["state"] == "done", done
            result = done["plan"]
        else:
            assert status == 200, result
        files = _files(result)
        assert files[offline.name]["online_only"] is True
        assert files[offline.name]["include"] is False
        assert files[offline.name]["role"] == "vcf"
        assert "file_version" not in files[offline.name]
        assert "stats" not in files[offline.name]
        assert files[ready.name]["include"] is True
        assert "online_only" not in files[ready.name]
    assert attempts == [offline]


def test_library_import_returns_online_only_when_header_open_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_thread_io_policy: Any
) -> None:
    managed = tmp_path / "managed"
    managed.mkdir()
    intake = tmp_path / "intake"
    sample = _vcf(intake / "LAB1234.vcf", "LAB1234").resolve()

    with _serve(
        tmp_path, [managed], browse_roots=[intake], mygenomes_root=managed
    ) as client:
        status, plan = client.request("POST", "/library/scan", {"path": str(intake)})
        assert status == 200, plan
        version = _inventory(client)["version"]
        attempts: list[Path] = []
        real_open = PinnedFolder.open

        def evicted(
            folder: PinnedFolder, name: str, flags: int, mode: int = 0o666
        ) -> int:
            target = folder.path / name
            if target == sample:
                attempts.append(target)
                assert mac_thread_io_policy.current() == 1
                raise OSError(errno.EDEADLK, os.strerror(errno.EDEADLK), str(target))
            return real_open(folder, name, flags, mode)

        monkeypatch.setattr(PinnedFolder, "open", evicted)
        status, refused = client.request(
            "POST", "/library/import", {"version": version, "plan": plan}
        )
        assert (status, refused["error"]["code"]) == (409, "online_only")
        assert _inventory(client)["people"] == []
    assert attempts == [sample]


@pytest.mark.parametrize("suffix", ["vcf", "cram", "txt", "zip"])
def test_catalog_file_refuses_a_dataless_read_after_open_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mac_thread_io_policy: Any,
    suffix: str,
) -> None:
    sample = tmp_path / f"LAB1234.{suffix}"
    sample.touch()
    original = Path.open

    class DatalessStream(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            assert mac_thread_io_policy.current() == 1
            raise OSError(errno.EDEADLK, os.strerror(errno.EDEADLK), str(sample))

    def open_without_materializing(target: Path, *args: Any, **kwargs: Any) -> Any:
        if target == sample:
            return DatalessStream(b"\0" * 64)
        return original(target, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_without_materializing)
    with pytest.raises(UsageError, match="available on this device"):
        catalog_file(sample, tmp_path / "managed")
    assert mac_thread_io_policy.current() == 2


def test_2644_snapshot_keeps_no_materialization_policy_during_live_enrichment_cold_and_warm(
    tmp_path: Path, mac_thread_io_policy: Any
) -> None:
    import time

    from wgsextract_cli.server.library_registry import LibraryRegistry

    root = tmp_path.resolve() / "library"
    alice = root / "Alice"
    sample = _vcf(alice / "LAB1234.vcf", "LAB1234")
    bam = alice / "LAB1234.bam"
    bam.write_bytes(b"B" * 8192)
    old_ns = time.time_ns() - 5_000_000_000
    for item in (sample, bam, alice, root):
        os.utime(item, ns=(old_ns, old_ns))

    observed_policies: list[int] = []

    def coverage_probe(identities: Any) -> dict[Any, Any]:
        for identity in identities:
            observed_policies.append(mac_thread_io_policy.current())
            with Path(identity.path).open("rb") as stream:
                stream.read(16)
        return {}

    guard = PathGuard([root])
    reg = LibraryRegistry(tmp_path / "state" / "library.json")
    try:
        assert mac_thread_io_policy.current() == 2
        # Cold GET: snapshot builds and caches, live enrichment sees OFF policy (1).
        cold = reg.snapshot(
            guard,
            guard,
            include_unlisted=True,
            results=lambda _: (),
            coverage=coverage_probe,
        )
        assert mac_thread_io_policy.current() == 2
        assert True in reg._snapshot_cache
        assert observed_policies == [1]

        # Warm GET: snapshot hits cache, live enrichment STILL sees OFF policy (1).
        warm = reg.snapshot(
            guard,
            guard,
            include_unlisted=True,
            results=lambda _: (),
            coverage=coverage_probe,
        )
        assert mac_thread_io_policy.current() == 2
        assert warm["version"] == cold["version"]
        assert observed_policies == [1, 1]
    finally:
        reg.close()


def test_2644_transient_dataless_refusal_does_not_poison_raw_scan_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_thread_io_policy: Any
) -> None:
    import time

    root = tmp_path.resolve() / "library"
    sample = _raw(root / "Alice" / "genome_Alice.txt")
    old_ns = time.time_ns() - 5_000_000_000
    for item in (sample, sample.parent, root):
        os.utime(item, ns=(old_ns, old_ns))

    with _serve(tmp_path, [root], browse_roots=[root]) as client:
        with monkeypatch.context() as patches:
            attempts = _refuse_open_after_stat(patches, sample, mac_thread_io_policy)
            [person] = _inventory(client)["people"]
            [file] = person["files"]
            assert file["status"] == "online_only"
        assert attempts == [sample]

        # Next GET on the same server must not reuse a raw scan poisoned by the refusal.
        [person] = _inventory(client)["people"]
        [file] = person["files"]
        assert file["status"] == "ready"


@pytest.mark.parametrize("refusal_kind", ["path_open", "os_open"])
def test_2644_warm_cached_snapshot_detects_macos_eviction_without_stat_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mac_thread_io_policy: Any,
    refusal_kind: str,
) -> None:
    import time

    from wgsextract_cli.server.library_registry import LibraryRegistry

    root = tmp_path.resolve() / "library"
    sample = _vcf(root / "Alice" / "LAB1234.vcf", "LAB1234")
    local = _vcf(sample.with_name("LAB5678.vcf"), "LAB5678")
    old_ns = time.time_ns() - 5_000_000_000
    for item in (sample, local, sample.parent, root):
        os.utime(item, ns=(old_ns, old_ns))

    guard = PathGuard([root])
    reg = LibraryRegistry(tmp_path / "state" / "library.json")
    try:
        before_snap = reg.snapshot(
            guard, guard, include_unlisted=True, results=lambda _: ()
        )
        assert True in reg._snapshot_cache
        before = {item["name"]: item for item in before_snap["people"][0]["files"]}
        assert before[sample.name]["status"] == "ready"
        assert "selection" in before[sample.name]

        if refusal_kind == "path_open":
            attempts = _refuse_open_after_stat(
                monkeypatch, sample, mac_thread_io_policy
            )
        else:
            attempts = _refuse_os_open_after_stat(
                monkeypatch, sample, mac_thread_io_policy
            )

        after_snap = reg.snapshot(
            guard, guard, include_unlisted=True, results=lambda _: ()
        )
        after = {item["name"]: item for item in after_snap["people"][0]["files"]}
        assert after[sample.name]["status"] == "online_only"
        assert after[sample.name]["generation"] == before[sample.name]["generation"]
        assert "selection" not in after[sample.name]
        assert after[local.name]["status"] == "ready"
        assert after[local.name]["selection"] == before[local.name]["selection"]
        assert attempts == [sample]
    finally:
        reg.close()
