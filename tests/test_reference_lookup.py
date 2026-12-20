"""CRAM references are looked up only on this computer (#636).

A tool decoding a CRAM it wasn't given the reference for searches REF_PATH,
whose http entries (and, before htslib 1.22, its default) are a reference
server. A local HTTP server stands in for EBI's.
"""

import hashlib
import os
import secrets
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from functools import cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.fake_tool_launchers import python_tool, require_bare_name_fakes
from tests.fakes.docker import FakeDocker
from tests.fixture_cache_paths import shared_basetemp_cache
from tests.htslib_helpers import needs_htslib, write_fasta
from tests.http_server import serving
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import atomic_fixture_cache
from wgsextract_cli import api
from wgsextract_cli.core import containers
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.network_policy import network_options
from wgsextract_cli.core.process_registry import run_captured
from wgsextract_cli.core.ref_library.lookup import local_ref_path
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.main import main

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_THIS_FILE = Path(__file__).resolve()
SEQUENCE = "ACGTTGCAAGGCTTAC" * 125


class _ReferenceServer(ThreadingHTTPServer):
    requests: list[str]
    # Only requests under this unguessable prefix are the test's: other
    # software on the host may probe any new listening port (#987).
    prefix: str


class _Handler(BaseHTTPRequestHandler):
    server: _ReferenceServer

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith(self.server.prefix):
            self.server.requests.append(self.path)
        self.send_response(404)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(scope="module")
def _reference_server_daemon() -> Iterator[_ReferenceServer]:
    server = _ReferenceServer(("127.0.0.1", 0), _Handler)
    server.requests = []
    server.prefix = f"/{secrets.token_hex(8)}/"
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield server
    server.shutdown()
    thread.join(timeout=10)
    server.server_close()


@pytest.fixture
def reference_server(
    _reference_server_daemon: _ReferenceServer,
) -> _ReferenceServer:
    _reference_server_daemon.requests.clear()
    _reference_server_daemon.prefix = f"/{secrets.token_hex(8)}/"
    return _reference_server_daemon


def _server_url(server: _ReferenceServer) -> str:
    # htslib's REF_PATH keeps a URL's host:port together.
    return f"http://127.0.0.1:{server.server_address[1]}{server.prefix}%s"


@pytest.fixture(scope="module")
def _orphan_cram_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path]:
    """Session-cached indexed CRAM whose @SQ UR: names a deleted reference."""
    samtools = get_tool_path("samtools")
    assert samtools is not None

    def _build(staging: Path) -> None:
        ref = write_fasta(staging / "gone" / "ref.fa", {"chr1": SEQUENCE})
        sam = staging / "reads.sam"
        reads = [
            f"r{i}\t0\tchr1\t{i * 50 + 1}\t60\t50M\t*\t0\t0\t"
            f"{SEQUENCE[i * 50 : i * 50 + 50]}\t{'I' * 50}"
            for i in range(30)
        ]
        sam.write_text(
            "\n".join(["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:2000", *reads])
            + "\n",
            encoding="utf-8",
        )
        cram = staging / "reads.cram"
        run_command([samtools, "view", "-C", "-T", str(ref), "-o", str(cram), str(sam)])
        run_command([samtools, "index", str(cram)])
        for path in ref.parent.iterdir():
            path.unlink()
        ref.parent.rmdir()
        sam.unlink()

    root = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "reference-lookup-orphan-cram"),
        SEQUENCE.encode("ascii"),
        source_files=(_THIS_FILE,),
        tools=(samtools,),
        names=("reads.cram", "reads.cram.crai"),
        build=_build,
    )
    return (root / "reads.cram", root / "reads.cram.crai")


@pytest.fixture
def orphan_cram(tmp_path: Path, _orphan_cram_template: tuple[Path, Path]) -> Path:
    """An indexed CRAM whose @SQ UR: names a reference that has been deleted."""
    src_cram, src_crai = _orphan_cram_template
    cram = tmp_path / "reads.cram"
    shutil.copy2(src_cram, cram)
    shutil.copy2(src_crai, Path(f"{cram}.crai"))
    return cram


@cache
def _samtools_has_libcurl(samtools: str) -> bool:
    version = run_command(
        [samtools, "--version"], capture_output=True, check=False
    ).stdout
    return "libcurl=yes" in version


def _samtools_fetches_http_references() -> bool:
    # Windows' REF_PATH splits on ';' and its build resolves URL entries
    # differently, so this positive control runs where htslib has libcurl.
    if sys.platform == "win32":
        return False
    samtools = get_tool_path("samtools")
    return bool(samtools and _samtools_has_libcurl(samtools))


@needs_htslib
def test_reference_server_records_htslib_lookups_but_not_host_probes_987(
    request: pytest.FixtureRequest,
) -> None:
    """The server's path filter (#987) must keep htslib's lookups, or the
    "never asks a server" tests below would pass vacuously."""
    import urllib.error
    import urllib.request

    if not _samtools_fetches_http_references():
        pytest.skip("samtools here does not fetch http REF_PATH entries")
    orphan_cram: Path = request.getfixturevalue("orphan_cram")
    reference_server: _ReferenceServer = request.getfixturevalue("reference_server")
    port = reference_server.server_address[1]
    probe = urllib.request.Request(
        f"http://127.0.0.1:{port}/", headers={"Range": "bytes=0-16383"}
    )
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(probe, timeout=10)

    env = {**os.environ, "REF_PATH": _server_url(reference_server)}
    env.pop("REF_CACHE", None)
    samtools = get_tool_path("samtools")
    assert samtools
    # This positive control exercises the server, not the CLI's network guard.
    result = subprocess.run(
        [samtools, "view", str(orphan_cram)],
        capture_output=True,
        check=False,
        env=env,
        timeout=10,
    )
    assert result.returncode != 0
    md5 = hashlib.md5(SEQUENCE.encode(), usedforsecurity=False).hexdigest()
    assert reference_server.requests == [reference_server.prefix + md5]


@needs_htslib
def test_cli_cram_without_its_reference_fails_without_asking_a_server(
    tmp_path, orphan_cram, reference_server, monkeypatch, capfd
):
    monkeypatch.setenv("REF_PATH", _server_url(reference_server))

    with pytest.raises(SystemExit) as exit_:
        main(
            [
                "reads",
                "convert",
                "--to",
                "bam",
                "-i",
                str(orphan_cram),
                "-o",
                str(tmp_path / "out"),
            ]
        )

    assert exit_.value.code == 1
    assert "Unable to fetch reference" in capfd.readouterr().err
    assert reference_server.requests == []


@needs_htslib
def test_api_cram_without_its_reference_fails_without_asking_a_server(
    tmp_path, orphan_cram, reference_server, monkeypatch
):
    monkeypatch.setenv("REF_PATH", _server_url(reference_server))

    result = api.reads.convert(
        api.ReadsConvertParams(to="bam", input=orphan_cram, outdir=tmp_path / "out"),
        check=False,
    )

    assert result.exit_code == 1
    assert reference_server.requests == []


@needs_htslib
@pytest.mark.parametrize(
    ("mode", "bulk", "allowed"),
    [
        ("off", False, False),
        ("low", False, False),
        ("low", True, True),
        ("full", False, True),
    ],
)
def test_1741_managed_samtools_remote_url_obeys_network_mode(
    mode: str, bulk: bool, allowed: bool
) -> None:
    if not _samtools_fetches_http_references():
        pytest.skip("samtools here does not fetch http reference paths")
    samtools = get_tool_path("samtools")
    assert samtools
    with serving(b"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:30\n") as server:
        url = server.url_for("reads.sam")
        command = [*_tool_command_parts(samtools), "view", "-H", url]
        with network_options(mode, bulk):
            result = run_captured(command, timeout=10)
        if allowed:
            assert result.returncode == 0
            assert "@SQ" in result.stdout
            assert "reads.sam" in server.get_paths
        else:
            assert result.returncode != 0
            assert not server.requests


@needs_htslib
@pytest.mark.parametrize("launcher", ["SAMTOOLS-MIMALLOC.EXE", "PIXI.CMD", "Pixi.bat"])
def test_1741_samtools_wrapper_blocks_implicit_but_allows_explicit_remote_reads(
    tmp_path, monkeypatch, launcher, request
):
    if not _samtools_fetches_http_references():
        pytest.skip("samtools here does not fetch http reference paths")
    require_bare_name_fakes()
    samtools = shutil.which("samtools")
    if not samtools:
        pytest.skip("requires a native samtools executable on PATH")
    orphan_cram: Path = request.getfixturevalue("orphan_cram")
    reference_server: _ReferenceServer = request.getfixturevalue("reference_server")
    if launcher.endswith(".EXE"):
        renamed = tmp_path / launcher
        renamed.symlink_to(Path(samtools).resolve())
        prefix = [str(renamed)]
    else:
        shim = python_tool(
            tmp_path,
            launcher,
            f"import os, sys\nos.execv({samtools!r}, [{samtools!r}, *sys.argv[4:]])",
        )
        prefix = [str(shim), "run", "--", "samtools"]
    monkeypatch.setenv("REF_PATH", _server_url(reference_server))
    with pytest.raises(subprocess.CalledProcessError):
        run_command([*prefix, "view", str(orphan_cram)], capture_output=True)
    assert not reference_server.requests

    with serving(orphan_cram.read_bytes()) as server:
        url = server.url_for("reads.cram")
        command = [*prefix, "view", "-H", url]
        with (
            network_options("off", False),
            pytest.raises(subprocess.CalledProcessError),
        ):
            run_command(command, capture_output=True)
        assert not server.requests
        with network_options("full", False):
            result = run_command(command, capture_output=True)
        assert "@SQ" in result.stdout
        assert "reads.cram" in server.get_paths
        assert not reference_server.requests


@needs_htslib
def test_a_local_reference_cache_in_ref_path_still_decodes(
    tmp_path, orphan_cram, reference_server, monkeypatch
):
    cache = tmp_path / "cache"
    cache.mkdir()
    md5 = hashlib.md5(SEQUENCE.encode()).hexdigest()
    (cache / md5).write_text(SEQUENCE, encoding="utf-8")
    remote = _server_url(reference_server)
    monkeypatch.setenv("REF_PATH", f"{remote}{os.pathsep}{cache}/%s")

    out = tmp_path / "out"
    main(["reads", "convert", "--to", "bam", "-i", str(orphan_cram), "-o", str(out)])

    view = run_command(
        [get_tool_path("samtools"), "view", "-c", str(out / "reads.bam")],
        capture_output=True,
    )
    assert view.stdout.strip() == "30"
    assert reference_server.requests == []


@pytest.mark.parametrize("host", ["http://refs.example:8080/%s:/srv/refs/%s", None])
def test_containers_get_a_local_ref_path_of_their_own(tmp_path, monkeypatch, host):
    # #636: the image's htslib may be old enough to ask EBI when REF_PATH is
    # unset; the host's REF_PATH entries don't belong in the container.
    require_bare_name_fakes()  # Windows can't start the fake docker's launcher
    (tmp_path / "bin").mkdir()
    docker = FakeDocker(tmp_path / "bin", tmp_path / "dv")
    docker.add_image("image")
    monkeypatch.setattr(
        containers, "get_tool_path", lambda _tool: str(tmp_path / "bin" / "docker")
    )
    if host is None:
        monkeypatch.delenv("REF_PATH", raising=False)
    else:
        monkeypatch.setenv("REF_PATH", host)

    containers.run_container("image", ["/usr/bin/true"], [str(tmp_path)])

    ref_path = docker.runs()[-1]["env"]["REF_PATH"]
    assert ref_path and "://" not in ref_path
    assert not ref_path.startswith((str(tmp_path), "/srv"))


@pytest.mark.parametrize(
    ("ref_path", "sep", "local"),
    [
        ("https://www.ebi.ac.uk/ena/cram/md5/%s:/srv/a::b/%s", ":", "/srv/a::b/%s"),
        ("https://www.ebi.ac.uk/ena/cram/md5/%s;C:\\refs\\a::b\\%s", ";",
         "C:\\refs\\a::b\\%s"),
    ],
)  # fmt: skip
def test_ref_path_keeps_local_entries_as_written(ref_path, sep, local):
    # #636: '::' escapes a colon only where ':' separates entries.
    assert local_ref_path(ref_path, sep) == local
