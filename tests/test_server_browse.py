"""Browse and genome-selection regressions for UNC roots and intra-root symlinks (#2654)."""

from __future__ import annotations

import os
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from tests.server_helpers import Client, _serve
from tests.server_path_cases import _RecordingFlavour
from wgsextract_cli.core.folder_scope import supports_safe_dir_fd_links
from wgsextract_cli.server import library_browse
from wgsextract_cli.server.path_guard import PathGuard, RequestError


def _browse_url(root: str = "", path: str = "") -> str:
    query: dict[str, str] = {}
    if root:
        query["root"] = root
    if path:
        query["path"] = path
    return "/browse" + (f"?{urlencode(query)}" if query else "")


def _inventory(client: Client) -> dict[str, Any]:
    status, body = client.request("GET", "/library")
    assert status == 200, body
    assert isinstance(body, dict)
    return body


def test_2654_browse_lists_explicitly_configured_unc_root() -> None:
    guard = PathGuard(
        [r"\\server\genomes\family", r"\\.\PhysicalDrive0", r"\\server"],
        pathmod=_RecordingFlavour(),
    )
    listing = library_browse.browse(guard, "", "")
    assert [entry["name"] for entry in listing["entries"]] == ["family"]
    assert listing["truncated"] is False


@pytest.mark.skipif(
    not supports_safe_dir_fd_links(),
    reason="intra-root symlink traversal requires dir_fd no-follow link resolution",
)
def test_2654_browse_and_register_allow_intra_root_symlinks_and_block_escapes(
    tmp_path: Path,
) -> None:
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    outside = tmp_path / "outside"
    for folder in (root_a, root_b, outside):
        folder.mkdir()

    real_dir = root_a / "archive"
    real_dir.mkdir()
    real_vcf = real_dir / "v2.vcf"
    real_vcf.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")

    blob_dir = root_a / ".blobs"
    blob_dir.mkdir()
    blob_file = blob_dir / "sha256_deadbeef"
    blob_file.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")

    other_vcf = root_b / "other_root.vcf"
    other_vcf.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")
    secret_vcf = outside / "secret.vcf"
    secret_vcf.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")

    try:
        (root_a / "latest.vcf").symlink_to(real_vcf)
        (root_a / "from_blob.vcf").symlink_to(blob_file)
        (root_a / "alias_dir").symlink_to(real_dir, target_is_directory=True)
        (root_a / "cross_root.vcf").symlink_to(other_vcf)
        (root_a / "escape.vcf").symlink_to(secret_vcf)
        (root_a / "escape_dir").symlink_to(outside, target_is_directory=True)
        (root_a / "broken.vcf").symlink_to(root_a / "missing.vcf")
        (root_a / "loop.vcf").symlink_to(root_a / "loop.vcf")
    except OSError:
        pytest.skip("Symlinks are unavailable")

    with _serve(tmp_path, [root_a, root_b], browse_roots=[root_a, root_b]) as client:
        status, roots = client.request("GET", _browse_url())
        assert status == 200
        root_ids = {entry["name"]: entry["root"] for entry in roots["entries"]}
        root_a_id = root_ids["root_a"]

        # Listing root_a exposes intra-root symlinks and hides escaping/cross-root/broken/loop links.
        status, top = client.request("GET", _browse_url(root_a_id))
        assert status == 200, top
        by_name = {entry["name"]: entry for entry in top["entries"]}
        assert set(by_name) == {"alias_dir", "archive", "from_blob.vcf", "latest.vcf"}
        assert by_name["alias_dir"]["kind"] == "directory"
        assert by_name["latest.vcf"]["kind"] == "VCF"
        assert by_name["from_blob.vcf"]["kind"] == "VCF"

        # Browsing into an intra-root directory symlink lists its files cleanly.
        status, sub = client.request("GET", _browse_url(root_a_id, "alias_dir"))
        assert status == 200, sub
        assert [(e["name"], e["path"], e["kind"]) for e in sub["entries"]] == [
            ("v2.vcf", "alias_dir/v2.vcf", "VCF")
        ]

        # Registering a genome selected through an intra-root symlink succeeds
        # and survives the next inventory refresh via its preserved alias.
        version = _inventory(client)["version"]
        status, reg = client.request(
            "POST",
            "/library/register",
            {
                "root": root_a_id,
                "path": "from_blob.vcf",
                "name": "Alice",
                "version": version,
                "file_version": by_name["from_blob.vcf"]["file_version"],
            },
        )
        assert status == 200, reg

        refreshed = _inventory(client)
        assert refreshed["version"] == reg["version"]
        alice = next(
            (p for p in refreshed["people"] if p["id"] == reg["person_id"]), None
        )
        assert alice is not None
        assert alice["name"] == "Alice"
        assert [(f["id"], f["name"], f["kind"]) for f in alice["files"]] == [
            (reg["file_id"], "from_blob.vcf", "VCF")
        ]

        # Retargeting the alias to a different blob invalidates the durable assignment.
        other_blob = blob_dir / "sha256_other"
        other_blob.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")
        (root_a / "from_blob.vcf").unlink()
        (root_a / "from_blob.vcf").symlink_to(other_blob)
        retargeted = _inventory(client)
        assert all(
            f["id"] != reg["file_id"] for p in retargeted["people"] for f in p["files"]
        )

        # Escaping, cross-root, broken, and looping links are strictly refused.
        for bad_dir in ("escape_dir", "broken.vcf", "loop.vcf"):
            status, body = client.request("GET", _browse_url(root_a_id, bad_dir))
            assert (status, body["error"]["code"]) == (403, "path_not_allowed"), bad_dir

        guard = PathGuard([root_a, root_b])
        for bad_file in (
            "escape.vcf",
            "escape_dir/secret.vcf",
            "cross_root.vcf",
            "broken.vcf",
            "loop.vcf",
        ):
            with pytest.raises(RequestError) as refused:
                with library_browse.opened_genome(guard, root_a_id, bad_file):
                    pass
            assert (refused.value.status, refused.value.code) == (
                403,
                "path_not_allowed",
            ), bad_file


@pytest.mark.skipif(
    not supports_safe_dir_fd_links(),
    reason="intra-root symlink traversal requires dir_fd no-follow link resolution",
)
def test_2654_browse_blocks_symlink_directory_cycles(tmp_path: Path) -> None:
    root = tmp_path / "root"
    dir_a = root / "dir_a"
    dir_b = root / "dir_b"
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)
    (dir_b / "sample.bam").write_bytes(b"synthetic")

    try:
        (root / "self_root").symlink_to(root, target_is_directory=True)
        (dir_a / "back_root").symlink_to(root, target_is_directory=True)
        (dir_a / "to_b").symlink_to(dir_b, target_is_directory=True)
        (dir_b / "to_a").symlink_to(dir_a, target_is_directory=True)
    except OSError:
        pytest.skip("Symlinks are unavailable")

    guard = PathGuard([root])
    [root_entry] = library_browse.browse(guard, "", "")["entries"]
    root_id = root_entry["root"]

    # Self-link to root is omitted from listing and refused if traversed.
    top = library_browse.browse(guard, root_id, "")
    assert {e["name"] for e in top["entries"]} == {"dir_a", "dir_b"}
    with pytest.raises(RequestError) as refused:
        library_browse.browse(guard, root_id, "self_root")
    assert (refused.value.status, refused.value.code) == (403, "path_not_allowed")

    # Traversing dir_a skips back_root (ancestor cycle) while allowing non-cyclic to_b.
    in_a = library_browse.browse(guard, root_id, "dir_a")
    assert [e["name"] for e in in_a["entries"]] == ["to_b"]
    with pytest.raises(RequestError) as refused:
        library_browse.browse(guard, root_id, "dir_a/back_root")
    assert (refused.value.status, refused.value.code) == (403, "path_not_allowed")

    # Traversing dir_a/to_b exposes sample.bam and skips to_a (mutual cycle back to dir_a).
    in_b_via_a = library_browse.browse(guard, root_id, "dir_a/to_b")
    assert [e["name"] for e in in_b_via_a["entries"]] == ["sample.bam"]
    with pytest.raises(RequestError) as refused:
        library_browse.browse(guard, root_id, "dir_a/to_b/to_a")
    assert (refused.value.status, refused.value.code) == (403, "path_not_allowed")


@pytest.mark.skipif(
    not supports_safe_dir_fd_links(),
    reason="intra-root symlink traversal requires dir_fd no-follow link resolution",
)
def test_2654_browse_all_files_handles_intra_root_symlink_without_reading_content(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    real = root / "real.txt"
    real.write_text("metadata only", encoding="utf-8")
    try:
        (root / "alias.txt").symlink_to(real)
    except OSError:
        pytest.skip("Symlinks are unavailable")

    def refuse_open(*args: object, **kwargs: object) -> Any:
        raise AssertionError("all_files browse must stay metadata-only")

    guard = PathGuard([root])
    [root_entry] = library_browse.browse(guard, "", "")["entries"]
    listing = partial(library_browse.browse, open_file=refuse_open)(
        guard, root_entry["root"], "", all_files=True
    )
    assert [(e["name"], e["kind"], e["size_bytes"]) for e in listing["entries"]] == [
        ("alias.txt", "file", len("metadata only")),
        ("real.txt", "file", len("metadata only")),
    ]


def test_2654_browse_never_probes_unconfigured_unc_symlink_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    good = root / "good.vcf"
    good.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")

    evil_file = root / "evil_unc.vcf"
    evil_dir = root / "evil_dir"
    evil_hop = root / "hop.vcf"
    try:
        evil_file.symlink_to(r"\\host\share\secret.vcf")
        evil_dir.symlink_to(r"\\host\share\dir", target_is_directory=True)
        evil_hop.symlink_to(evil_file)
    except OSError:
        pytest.skip("Symlinks are unavailable")

    guard = PathGuard([root])
    [root_entry] = library_browse.browse(guard, "", "")["entries"]
    root_id = root_entry["root"]

    probed: list[str] = []
    real_realpath = os.path.realpath
    real_resolve = Path.resolve
    real_stat = os.stat
    real_lstat = os.lstat
    real_open = os.open

    def spy_realpath(
        path: os.PathLike[str] | str, *args: object, **kwargs: object
    ) -> str:
        probed.append(f"realpath:{os.fspath(path)}")
        return real_realpath(path, *args, **kwargs)  # type: ignore[arg-type]

    def spy_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        if r"\\host\share" in str(self) or self.name in {
            "evil_unc.vcf",
            "evil_dir",
            "hop.vcf",
        }:
            probed.append(f"resolve:{self}")
        return real_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    def spy_stat(
        path: os.PathLike[str] | str, *args: object, **kwargs: object
    ) -> os.stat_result:
        text = os.fspath(path) if isinstance(path, (str, os.PathLike)) else str(path)
        if r"\\host\share" in text:
            probed.append(f"stat:{text}")
        return real_stat(path, *args, **kwargs)  # type: ignore[arg-type]

    def spy_lstat(
        path: os.PathLike[str] | str, *args: object, **kwargs: object
    ) -> os.stat_result:
        text = os.fspath(path)
        if r"\\host\share" in text:
            probed.append(f"lstat:{text}")
        return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

    def spy_open(path: os.PathLike[str] | str, *args: object, **kwargs: object) -> int:
        text = os.fspath(path)
        if r"\\host\share" in text:
            probed.append(f"open:{text}")
        return real_open(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os.path, "realpath", spy_realpath)
    monkeypatch.setattr(Path, "resolve", spy_resolve)
    monkeypatch.setattr(os, "stat", spy_stat)
    monkeypatch.setattr(os, "lstat", spy_lstat)
    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(
        os, "supports_dir_fd", {*os.supports_dir_fd, spy_stat, spy_open}
    )

    listing = library_browse.browse(guard, root_id, "")
    assert [e["name"] for e in listing["entries"]] == ["good.vcf"]
    for bad in ("evil_dir", "evil_unc.vcf", "hop.vcf"):
        with pytest.raises(RequestError) as refused_dir:
            library_browse.browse(guard, root_id, bad)
        assert (refused_dir.value.status, refused_dir.value.code) == (
            403,
            "path_not_allowed",
        )
        with pytest.raises(RequestError) as refused_file:
            with library_browse.opened_genome(guard, root_id, bad):
                pass
        assert (refused_file.value.status, refused_file.value.code) == (
            403,
            "path_not_allowed",
        )
    assert probed == []


def test_2654_browse_fails_closed_when_approved_root_or_ancestor_is_replaced(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "parent"
    root = parent / "allowed"
    root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.vcf").write_text("##fileformat=VCFv4.2\n", encoding="utf-8")

    guard = PathGuard([root])
    [root_entry] = library_browse.browse(guard, "", "")["entries"]
    root_id = root_entry["root"]

    # Case 1: approved root itself is replaced by a symlink.
    root.rmdir()
    try:
        root.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlinks are unavailable")
    with pytest.raises(RequestError) as refused:
        library_browse.browse(guard, root_id, "")
    assert (refused.value.status, refused.value.code) == (403, "path_not_allowed")
    with pytest.raises(RequestError) as refused_open:
        with library_browse.opened_genome(guard, root_id, "secret.vcf"):
            pass
    assert (refused_open.value.status, refused_open.value.code) == (
        403,
        "path_not_allowed",
    )

    # Case 2: an ancestor of the approved root is replaced by a symlink.
    root.unlink()
    parent.rmdir()
    outside_parent = tmp_path / "outside_parent"
    (outside_parent / "allowed").mkdir(parents=True)
    (outside_parent / "allowed" / "secret.vcf").write_text(
        "##fileformat=VCFv4.2\n", encoding="utf-8"
    )
    parent.symlink_to(outside_parent, target_is_directory=True)
    with pytest.raises(RequestError) as refused_ancestor:
        library_browse.browse(guard, root_id, "")
    assert (refused_ancestor.value.status, refused_ancestor.value.code) == (
        403,
        "path_not_allowed",
    )
