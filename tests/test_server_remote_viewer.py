"""#1160: explicit network exposure and guarded, authenticated viewer reads."""

import contextlib
import http.client
import json
import os
import queue
import secrets
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import pytest

from tests.home_isolation import isolate_home, state_directory_setting
from tests.htslib_helpers import write_build_vcf
from tests.server_helpers import Client
from tests.smoke_utils import get_cli_command
from wgsextract_cli.core.config import (
    get_config_path,
    save_config,
    scoped_config,
    typed_settings,
)
from wgsextract_cli.server.http_api import Server
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.operations import PathGuard
from wgsextract_cli.server.viewer_files import safe_viewer_reads

ORIGIN = "https://app.example"
HOST = "genomes.example"
requires_safe_reads = pytest.mark.skipif(
    not safe_viewer_reads(), reason="safe directory-relative viewer reads unavailable"
)


@contextlib.contextmanager
def remote_server(
    tmp_path: Path,
    *,
    enabled: bool = True,
    roots: list[Path] | None = None,
    listen: str = "0.0.0.0",
    max_connections: int = 32,
    header_timeout_seconds: float = 10,
) -> Iterator[Server]:
    manager = JobManager(tmp_path / secrets.token_hex(8), config_path=get_config_path())
    server = Server(
        0,
        secrets.token_urlsafe(32),
        manager,
        PathGuard(roots or [tmp_path]),
        listen=listen,
        allowed_hosts=frozenset({HOST}),
        allowed_origins=frozenset({ORIGIN}),
        viewer_files=enabled,
        public_url=None if listen == "127.0.0.1" else f"https://{HOST}",
        max_connections=max_connections,
        header_timeout_seconds=header_timeout_seconds,
    )
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        manager.shutdown()


def request(
    server: Server,
    path: str,
    *,
    method: str = "GET",
    token: bool = True,
    origin: str | None = ORIGIN,
    host: str | None = None,
    range_header: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    headers = {
        "Host": host or (f"127.0.0.1:{server.server_port}" if server.loopback else HOST)
    }
    if token:
        headers["Authorization"] = f"Bearer {server.token}"
    if origin is not None:
        headers["Origin"] = origin
    if range_header:
        headers["Range"] = range_header
    try:
        connection.request(method, path, headers=headers)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def test_issue_1160_network_listener_refuses_empty_token_before_binding(
    tmp_path: Path,
) -> None:
    manager = JobManager(tmp_path / "jobs", config_path=get_config_path())
    try:
        with pytest.raises(ValueError, match="token"):
            Server(
                0,
                "",
                manager,
                PathGuard([tmp_path]),
                listen="0.0.0.0",
                allowed_hosts=frozenset({HOST}),
            )
        with pytest.raises(ValueError, match="token"):
            Server(0, "", manager, PathGuard([tmp_path]), viewer_files=True)
        with pytest.raises(ValueError, match="allowed_hosts"):
            Server(0, "token", manager, PathGuard([tmp_path]), listen="0.0.0.0")
        with pytest.raises(ValueError, match="wildcards"):
            Server(
                0,
                "token",
                manager,
                PathGuard([tmp_path]),
                listen="0.0.0.0",
                allowed_hosts=frozenset({"*"}),
            )
    finally:
        manager.shutdown()


def test_issue_1160_external_hosts_origins_and_health_need_auth(tmp_path: Path) -> None:
    with remote_server(tmp_path) as server:
        for kwargs, status, code in (
            ({"token": False}, 401, "unauthorized"),
            ({"origin": "https://evil.example"}, 403, "bad_origin"),
            ({"host": "evil.example"}, 403, "bad_host"),
        ):
            actual, _, body = request(server, "/v1/health", **kwargs)
            assert (actual, json.loads(body)["error"]["code"]) == (status, code)
        assert request(server, "/v1/health")[0] == 200


def test_issue_1160_viewer_is_disabled_by_default(tmp_path: Path) -> None:
    with remote_server(tmp_path, enabled=False) as server:
        assert request(server, "/v1/viewer-file?path=" + str(tmp_path))[0] == 404


@pytest.mark.parametrize(
    "range_header,expected_status,expected",
    [
        (None, 200, b"0123456789"),
        ("bytes=2-5", 206, b"2345"),
        ("bytes=6-", 206, b"6789"),
        ("bytes=-3", 206, b"789"),
        ("bytes=8-999", 206, b"89"),
        ("bytes=10-11", 416, b""),
        ("bytes=5-2", 416, b""),
        ("bytes=0-1,3-4", 416, b""),
    ],
)
@requires_safe_reads
def test_issue_1160_viewer_ranges_match_file_bytes(
    tmp_path: Path, range_header: str | None, expected_status: int, expected: bytes
) -> None:
    file = tmp_path / secrets.token_hex(12)
    file.write_bytes(b"0123456789")
    with remote_server(tmp_path) as server:
        target = "/v1/viewer-file?" + urlencode({"path": str(file)})
        status, headers, body = request(server, target, range_header=range_header)
        assert (status, body) == (expected_status, expected)
        assert headers["Access-Control-Allow-Origin"] == ORIGIN
        assert "Access-Control-Allow-Credentials" not in headers
        if status == 206:
            start = b"0123456789".index(expected)
            assert (
                headers["Content-Range"]
                == f"bytes {start}-{start + len(expected) - 1}/10"
            )
        assert (
            request(server, target, method="HEAD", range_header=range_header)[2] == b""
        )
        assert request(server, target, token=False)[0] == 401


def test_issue_1160_viewer_rejects_traversal_and_nonregular(
    tmp_path: Path,
) -> None:
    root = tmp_path / secrets.token_hex(12)
    root.mkdir()
    outside = tmp_path / "outside"
    outside.write_bytes(b"private")
    with remote_server(root) as server:
        for file in (root / ".." / "outside", root):
            status, _, body = request(
                server, "/v1/viewer-file?" + urlencode({"path": str(file)})
            )
            assert status == (403 if safe_viewer_reads() else 503)
            assert b"private" not in body
        if hasattr(os, "mkfifo"):
            fifo = root / "fifo"
            os.mkfifo(fifo)
            assert request(server, "/v1/viewer-file?" + urlencode({"path": str(fifo)}))[
                0
            ] == (403 if safe_viewer_reads() else 503)


def test_issue_1160_viewer_rejects_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / secrets.token_hex(12)
    root.mkdir()
    outside = tmp_path / "outside"
    # #1360: a random secret, since "private" also appears in macOS temp paths.
    secret = secrets.token_hex(16).encode()
    outside.write_bytes(secret)
    link = root / "escape"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are unavailable")
    with remote_server(root) as server:
        status, _, body = request(
            server, "/v1/viewer-file?" + urlencode({"path": str(link)})
        )
        assert status == (403 if safe_viewer_reads() else 503)
        assert secret not in body


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows junctions")
def test_issue_1318_windows_viewer_reads_nested_files_but_not_junctions(
    tmp_path: Path,
) -> None:
    from _winapi import CreateJunction

    root = tmp_path / "allowed"
    nested = root / "nested"
    nested.mkdir(parents=True)
    sample = nested / "sample.bam"
    sample.write_bytes(b"0123456789")
    (tmp_path / "sample.bam").write_bytes(b"private")
    outside = root / "outside-junction"
    inside = root / "inside-junction"
    CreateJunction(str(tmp_path), str(outside))
    CreateJunction(str(nested), str(inside))

    with remote_server(root) as server:
        target = "/v1/viewer-file?" + urlencode({"path": str(sample)})
        status, headers, body = request(server, target, range_header="bytes=2-5")
        assert (status, headers.get("Content-Range"), body) == (
            206,
            "bytes 2-5/10",
            b"2345",
        )
        for junction in (outside, inside):
            target = "/v1/viewer-file?" + urlencode(
                {"path": str(junction / sample.name)}
            )
            status, _, body = request(server, target)
            assert (status, json.loads(body)["error"]["code"]) == (
                403,
                "path_not_allowed",
            )


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows folders")
def test_issue_1318_windows_viewer_reads_the_root_named_in_case_sensitive_folders(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "case"
    parent.mkdir()
    enabled = subprocess.run(
        ["fsutil", "file", "setCaseSensitiveInfo", str(parent), "enable"],
        capture_output=True,
    )
    if enabled.returncode:
        pytest.skip("case-sensitive folders are unavailable")
    upper, lower = parent / "Data", parent / "data"
    for root, content in ((upper, b"upper"), (lower, b"lower")):
        root.mkdir()
        (root / "sample.bam").write_bytes(content)

    with remote_server(tmp_path, roots=[upper, lower]) as server:
        for root, content in ((upper, b"upper"), (lower, b"lower")):
            target = "/v1/viewer-file?" + urlencode({"path": str(root / "sample.bam")})
            assert request(server, target)[::2] == (200, content)

    # With only one case-distinct sibling authorized, the other must be refused.
    with remote_server(tmp_path, roots=[upper]) as server:
        allowed_target = "/v1/viewer-file?" + urlencode(
            {"path": str(upper / "sample.bam")}
        )
        assert request(server, allowed_target)[::2] == (200, b"upper")
        sibling_target = "/v1/viewer-file?" + urlencode(
            {"path": str(lower / "sample.bam")}
        )
        status, _, body = request(server, sibling_target)
        assert (status, json.loads(body)["error"]["code"]) == (
            403,
            "path_not_allowed",
        )
        assert b"lower" not in body
        assert b"upper" not in body


@requires_safe_reads
def test_issue_1160_explicit_large_range_streams_and_fallback_is_bounded(
    tmp_path: Path,
) -> None:
    file = tmp_path / secrets.token_hex(12)
    size = 33 * 1024 * 1024
    with file.open("wb") as output:
        output.truncate(size)
    with remote_server(tmp_path) as server:
        target = "/v1/viewer-file?" + urlencode({"path": str(file)})
        assert request(server, target)[0] == 416
        status, headers, body = request(
            server, target, range_header=f"bytes=0-{size - 1}"
        )
        assert status == 206
        assert len(body) == size
        assert body.count(0) == size
        assert headers["Content-Length"] == str(size)


@requires_safe_reads
def test_issue_1227_unranged_head_reports_size_over_fallback_limit(
    tmp_path: Path,
) -> None:
    file = tmp_path / secrets.token_hex(12)
    size = 33 * 1024 * 1024
    with file.open("wb") as output:
        output.truncate(size)
    with remote_server(tmp_path) as server:
        target = "/v1/viewer-file?" + urlencode({"path": str(file)})
        status, headers, body = request(server, target, method="HEAD")
        assert (status, body) == (200, b"")
        assert headers["Content-Length"] == str(size)
        assert headers["Accept-Ranges"] == "bytes"
        assert "Content-Range" not in headers
        assert request(server, target)[0] == 416
        assert request(server, target, method="HEAD", token=False)[0] == 401


@requires_safe_reads
def test_1711_large_closed_get_range_is_bounded_but_head_reports_size(tmp_path):
    file = tmp_path / secrets.token_hex(12)
    size = 65 * 1024 * 1024
    with file.open("wb") as output:
        output.truncate(size)
    with remote_server(tmp_path, listen="127.0.0.1") as server:
        target = "/v1/viewer-file?" + urlencode({"path": str(file)})
        options = {"range_header": f"bytes=0-{size - 1}", "origin": None}
        assert request(server, target, **options)[0] == 416
        status, headers, body = request(server, target, method="HEAD", **options)
        assert (status, headers["Content-Length"], body) == (206, str(size), b"")


@requires_safe_reads
@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows writer exclusion tested separately"
)
def test_1711_viewer_etag_changes_after_same_size_edit(tmp_path):
    file = tmp_path / secrets.token_hex(12)
    file.write_bytes(b"0123456789")
    with remote_server(tmp_path, listen="127.0.0.1") as server:
        target = "/v1/viewer-file?" + urlencode({"path": str(file)})
        status, headers, _ = request(server, target, method="HEAD", origin=None)
        assert status == 200
        stamps = file.stat()
        with file.open("r+b") as output:
            output.write(b"changed")
        os.utime(file, ns=(stamps.st_atime_ns, stamps.st_mtime_ns + 2_000_000_000))
        status, replaced, _ = request(server, target, method="HEAD", origin=None)
        assert status == 200 and replaced["ETag"] != headers["ETag"]


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows file sharing")
def test_1711_windows_refuses_viewer_file_while_writer_is_open(tmp_path):
    file = tmp_path / secrets.token_hex(12)
    file.write_bytes(b"0123456789")
    with remote_server(tmp_path, listen="127.0.0.1") as server:
        target = "/v1/viewer-file?" + urlencode({"path": str(file)})
        with file.open("r+b") as output:
            output.write(b"changed")
            output.flush()
            status, _, body = request(server, target, origin=None)
            assert (status, json.loads(body)["error"]["code"]) == (409, "file_changed")
        status, _, body = request(server, target, origin=None)
        assert (status, body) == (200, b"changed789")


def test_1711_viewer_preflight_refuses_duplicate_origin(tmp_path):
    with remote_server(tmp_path, listen="127.0.0.1") as server:
        with contextlib.closing(
            http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        ) as connection:
            connection.putrequest("OPTIONS", "/v1/viewer-file")
            connection.putheader("Origin", ORIGIN)
            connection.putheader("Origin", ORIGIN)
            connection.putheader("Access-Control-Request-Method", "GET")
            connection.endheaders()
            with connection.getresponse() as response:
                assert response.status == 400
                assert json.loads(response.read())["error"]["code"] == "bad_headers"
                assert "Access-Control-Allow-Origin" not in response.headers


def test_issue_1160_server_table_config_round_trip(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        '[server]\nlisten="127.0.0.2:1234"\nallowed_hosts=["genomes.example"]\nallowed_origins=["https://app.example"]\nviewer_files=true\n',
        encoding="utf-8",
    )
    with scoped_config(config):
        options = typed_settings().server
        assert options.listen == "127.0.0.2:1234"
        assert options.viewer_files
        save_config({"server": {"viewer_files": False}})
        assert not typed_settings().server.viewer_files
        assert typed_settings().server.listen == "127.0.0.2:1234"
        save_config({"server": {"listen": None}})
        assert typed_settings().server.listen == "127.0.0.1"
        save_config({"server": None})
        assert "server" not in config.read_text(encoding="utf-8")


@requires_safe_reads
def test_issue_1160_allowed_viewer_origin_can_read_errors(tmp_path: Path) -> None:
    missing = tmp_path / secrets.token_hex(12)
    with remote_server(tmp_path) as server:
        target = "/v1/viewer-file?" + urlencode({"path": str(missing)})
        status, headers, body = request(server, target)
        assert status == 404
        assert json.loads(body)["error"]["code"] == "not_found"
        assert headers["Access-Control-Allow-Origin"] == ORIGIN
        status, headers, body = request(server, target, token=False)
        assert status == 401
        assert json.loads(body)["error"]["code"] == "unauthorized"
        assert headers["Access-Control-Allow-Origin"] == ORIGIN
        status, headers, _ = request(server, target, origin="https://evil.example")
        assert status == 403
        assert "Access-Control-Allow-Origin" not in headers


def test_issue_1160_preflight_is_exact_origin_without_general_token(
    tmp_path: Path,
) -> None:
    with remote_server(tmp_path) as server:
        connection = http.client.HTTPConnection(
            "127.0.0.1", server.server_port, timeout=5
        )
        try:
            headers = {
                "Host": HOST,
                "Origin": ORIGIN,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization, range",
            }
            connection.request("OPTIONS", "/v1/viewer-file", headers=headers)
            response = connection.getresponse()
            assert response.status == 200
            assert response.getheader("Access-Control-Allow-Origin") == ORIGIN
            assert response.getheader("Access-Control-Allow-Credentials") is None
            response.read()
            headers["Origin"] = "https://evil.example"
            connection.request("OPTIONS", "/v1/viewer-file", headers=headers)
            response = connection.getresponse()
            assert response.status == 403
            assert response.getheader("Access-Control-Allow-Origin") is None
            response.read()
        finally:
            connection.close()


@pytest.mark.parametrize("listen", ["127.0.0.2", "0.0.0.0"])
def test_issue_1160_cli_listen_override_binds_chosen_interface_and_warns(
    tmp_path: Path, listen: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if listen == "127.0.0.2":
        with socket.socket() as probe:
            try:
                probe.bind((listen, 0))
            except OSError:
                pytest.skip("alternate loopback address is unavailable")
    home = tmp_path / "home"
    isolate_home(monkeypatch, home)
    lab = tmp_path / "lab"
    lab.mkdir()
    vcf = write_build_vcf(lab / "sample.vcf")
    fallback = home / "wgs-extract" / "output"
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + '[server]\nlisten="127.0.0.1"\nallowed_hosts=["genomes.example"]\n'
        + ('public_url="https://genomes.example"\n' if listen == "0.0.0.0" else ""),
        encoding="utf-8",
    )
    with (tmp_path / "server.log").open("w+", encoding="utf-8") as log:
        process = subprocess.Popen(
            [
                *get_cli_command(),
                "--config",
                str(config),
                "serve",
                "--listen",
                listen,
                "--allow",
                str(lab),
                "--ready-json",
            ],
            stdout=subprocess.PIPE,
            stderr=log,
            text=True,
            encoding="utf-8",
        )
        lines: queue.Queue[str] = queue.Queue()
        assert process.stdout is not None
        stdout = process.stdout
        reader = threading.Thread(
            target=lambda: lines.put(stdout.readline()), daemon=True
        )
        reader.start()
        try:
            address = json.loads(lines.get(timeout=30))
            bind = address.get("bind_url", address["url"])
            assert bind.startswith(f"http://{listen}:")
            if listen == "0.0.0.0":
                assert address["url"] == "https://genomes.example/v1"
            port = urlsplit(bind).port
            assert port is not None
            connection = http.client.HTTPConnection(
                "127.0.0.2" if listen == "127.0.0.2" else "127.0.0.1", port, timeout=5
            )
            try:
                connection.request(
                    "GET",
                    "/v1/health",
                    headers={
                        "Host": f"{listen}:{port}" if listen == "127.0.0.2" else HOST,
                        "Authorization": f"Bearer {address['token']}",
                    },
                )
                response = connection.getresponse()
                assert response.status == 200
                assert json.loads(response.read())["ok"]
            finally:
                connection.close()
            if listen == "0.0.0.0":
                client = Client(f"http://127.0.0.1:{port}")
                auth = {"token": address["token"], "headers": {"Host": HOST}}
                _, info = client.request("GET", "", **auth)
                assert str(fallback) not in info["allowed_paths"]
                status, error = client.request(
                    "POST",
                    "/ops/vcf/export",
                    {"vcf_input": str(vcf), "outdir": str(fallback)},
                    **auth,
                )
                assert status == 403 and error["error"]["code"] == "path_not_allowed"
                if os.name == "posix":
                    lab.chmod(0o555)
                    try:
                        status, error = client.request(
                            "POST",
                            "/ops/vcf/export",
                            {"vcf_input": str(vcf)},
                            **auth,
                        )
                        assert (
                            status == 403
                            and error["error"]["code"] == "output_not_writable"
                        )
                    finally:
                        lab.chmod(0o755)
                assert not fallback.exists()
        finally:
            process.terminate()
            process.wait(timeout=30)
            reader.join(timeout=5)
        log.seek(0)
        banner = log.read()
        if listen == "0.0.0.0":
            assert (
                "0.0.0.0" in banner and "entire authenticated HTTP/JSON API" in banner
            )
            assert "unencrypted" in banner


@requires_safe_reads
def test_2654_viewer_refuses_online_only_file_before_open_on_head_and_get(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from wgsextract_cli.core.paths import (
        FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
        FILE_ATTRIBUTE_RECALL_ON_OPEN,
        is_cloud_offline,
    )
    from wgsextract_cli.server import viewer_files

    root = tmp_path / "root"
    root.mkdir()
    placeholder = root / "placeholder.bam"
    placeholder.write_bytes(b"should-never-hydrate")
    placeholder_ino = placeholder.stat().st_ino

    # Verify the shared offline-attribute policy detects recall attributes on regular files.
    base_mode = placeholder.stat().st_mode
    for flag in (FILE_ATTRIBUTE_RECALL_ON_OPEN, FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS):
        fake = SimpleNamespace(st_mode=base_mode, st_file_attributes=flag, st_flags=0)
        assert is_cloud_offline(fake)  # type: ignore[arg-type]

    monkeypatch.setattr(
        viewer_files,
        "is_cloud_offline",
        lambda info: info.st_ino == placeholder_ino,
    )
    opened_leaf: list[str] = []
    real_open = os.open

    def spy_open(path: os.PathLike[str] | str, *args: object, **kwargs: object) -> int:
        text = os.fspath(path)
        if text == placeholder.name or text == str(placeholder):
            opened_leaf.append(text)
        return real_open(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "supports_dir_fd", {*os.supports_dir_fd, spy_open})

    with remote_server(tmp_path, roots=[root]) as server:
        target = "/v1/viewer-file?" + urlencode({"path": str(placeholder)})
        head_status, _, head_body = request(server, target, method="HEAD")
        assert (head_status, head_body) == (409, b"")
        get_status, _, get_body = request(server, target, method="GET")
        assert (get_status, json.loads(get_body)["error"]["code"]) == (
            409,
            "file_online_only",
        )
        assert b"should-never-hydrate" not in get_body
    assert opened_leaf == []


@requires_safe_reads
def test_2654_viewer_fails_closed_when_approved_root_is_replaced_or_unc(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.bam"
    secret.write_bytes(b"top-secret")

    with remote_server(tmp_path, roots=[root]) as server:
        # UNC paths are always refused by the viewer (no handle-pinned no-reparse on SMB).
        unc_target = "/v1/viewer-file?" + urlencode(
            {"path": r"\\server\share\genomes\a.bam"}
        )
        unc_status, _, unc_body = request(server, unc_target)
        assert (unc_status, json.loads(unc_body)["error"]["code"]) == (
            403,
            "path_not_allowed",
        )

        # Replacing the startup-approved root with a symlink fails closed.
        root.rmdir()
        try:
            root.symlink_to(outside, target_is_directory=True)
        except OSError:
            pytest.skip("Symlinks are unavailable")
        target = "/v1/viewer-file?" + urlencode({"path": str(root / "secret.bam")})
        status, _, body = request(server, target)
        assert (status, json.loads(body)["error"]["code"]) == (
            403,
            "path_not_allowed",
        )
        assert b"top-secret" not in body


@requires_safe_reads
def test_2645_viewer_file_refuses_online_only_before_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    from wgsextract_cli.core import paths as core_paths
    from wgsextract_cli.server import viewer_files

    file = tmp_path / secrets.token_hex(12)
    file.write_bytes(b"0123456789")
    file_inode = file.stat().st_ino
    monkeypatch.setattr(core_paths, "sys", type("S", (), {"platform": "darwin"})())
    monkeypatch.setattr(
        core_paths,
        "is_cloud_offline",
        lambda info: info.st_ino == file_inode,
    )
    with remote_server(tmp_path) as server:
        target = "/v1/viewer-file?" + urlencode({"path": str(file)})
        for method in ("GET", "HEAD"):
            status, _, body = request(server, target, method=method)
            assert status == 409, (method, body)
            if method == "GET":
                assert json.loads(body)["error"]["code"] == "file_online_only"

    if sys.platform != "win32":
        monkeypatch.setattr(core_paths, "is_cloud_offline", lambda info: False)
        monkeypatch.setattr(viewer_files, "safe_viewer_reads", lambda: True)
        real_open = os.open

        def deadlk_open(path_arg: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if (
                isinstance(path_arg, (str, bytes, os.PathLike))
                and os.fsdecode(path_arg) == file.name
            ):
                raise OSError(errno.EDEADLK, "dataless read refused")
            return real_open(path_arg, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", deadlk_open)
        monkeypatch.setattr(os, "supports_dir_fd", {*os.supports_dir_fd, deadlk_open})
        with remote_server(tmp_path) as server:
            target = "/v1/viewer-file?" + urlencode({"path": str(file)})
            status, _, body = request(server, target)
            assert (status, json.loads(body)["error"]["code"]) == (
                409,
                "file_online_only",
            )


def test_2645_windows_sharing_violation_maps_to_409_before_permission_error() -> None:
    from wgsextract_cli.server.viewer_files import _windows_open_error

    # Windows maps ERROR_SHARING_VIOLATION (winerror=32) to PermissionError.
    sharing = PermissionError("sharing violation")
    sharing.winerror = 32  # type: ignore[attr-defined]
    busy = _windows_open_error(sharing, (400, "usage"))
    assert (busy.status, busy.code) == (409, "file_changed")

    denied = PermissionError("access denied")
    denied.winerror = 5  # type: ignore[attr-defined]
    unreadable = _windows_open_error(denied, (404, "unreadable"))
    assert (unreadable.status, unreadable.code) == (404, "unreadable")
