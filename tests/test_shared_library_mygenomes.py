"""Round-trip synchronization between Classic My Genomes and New UI Library."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from tests import server_helpers
from tests.fakes.in_process_cli import run_cli_in_process
from tests.server_helpers import _choice, _inventory, _serve
from wgsextract_cli.commands import serve as serve_cmd
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.server.library import _id
from wgsextract_cli.server.library_mygenomes import canonical_dir, canonical_file

_PLAN_HELPER_ZYGOTE_CODE = textwrap.dedent(
    """
    import array, json, os, select, signal, socket, sys, traceback

    # Pre-import plan_helper and My Genomes catalog/scan/plan modules once.
    from wgsextract_cli.server import plan_helper
    import wgsextract_cli.core.mygenomes.catalog
    import wgsextract_cli.core.mygenomes.library
    import wgsextract_cli.core.mygenomes.plan
    import wgsextract_cli.core.mygenomes.scan
    import wgsextract_cli.server.operations

    sock_path = sys.argv[1]
    shim_path = sys.argv[2]
    owner_pid = int(sys.argv[3])
    import time as _time
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock_path)
    server.listen(32)
    server.setblocking(False)
    sys.stdout.write("READY\\n")
    sys.stdout.flush()

    active = {}

    def _owner_alive():
        try:
            os.kill(owner_pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def _reap_finished():
        while active:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if pid == 0:
                break
            conn = active.pop(pid, None)
            if conn is not None:
                rc = os.waitstatus_to_exitcode(status)
                try:
                    conn.sendall((json.dumps({"rc": rc}) + "\\n").encode("utf-8"))
                except OSError:
                    pass
                try:
                    conn.close()
                except OSError:
                    pass

    def _recv_request(conn):
        fds = array.array("i")
        chunks = []
        while True:
            msg, ancdata, _flags, _addr = conn.recvmsg(
                65536, socket.CMSG_SPACE(3 * fds.itemsize)
            )
            for cmsg_level, cmsg_type, cmsg_data in ancdata:
                if cmsg_level == socket.SOL_SOCKET and cmsg_type == socket.SCM_RIGHTS:
                    fds.frombytes(
                        cmsg_data[: len(cmsg_data) - (len(cmsg_data) % fds.itemsize)]
                    )
            if not msg:
                break
            chunks.append(msg)
            if b"\\n" in msg:
                break
        if not chunks:
            for fd in fds:
                os.close(fd)
            return None, []
        raw = b"".join(chunks).split(b"\\n", 1)[0]
        return json.loads(raw.decode("utf-8")), list(fds)

    try:
        last_owner_check = _time.monotonic()
        while True:
            _reap_finished()
            now = _time.monotonic()
            if now - last_owner_check >= 0.05:
                last_owner_check = now
                if not _owner_alive():
                    break
            watch = [server, *active.values()]
            readable, _, _ = select.select(watch, [], [], 0.005)
            for conn in list(active.values()):
                if conn in readable:
                    try:
                        peek = conn.recv(1, socket.MSG_PEEK)
                    except OSError:
                        peek = b""
                    if not peek:
                        for pid, c in list(active.items()):
                            if c is conn:
                                try:
                                    os.kill(pid, signal.SIGKILL)
                                except OSError:
                                    pass
                                try:
                                    conn.close()
                                except OSError:
                                    pass
                                active.pop(pid, None)
                                try:
                                    os.waitpid(pid, 0)
                                except ChildProcessError:
                                    pass
            if server in readable:
                conn, _ = server.accept()
                conn.setblocking(True)
                req, fds = _recv_request(conn)
                if req is None or req.get("shutdown"):
                    for fd in fds:
                        os.close(fd)
                    conn.close()
                    if req and req.get("shutdown"):
                        break
                    continue
                pid = os.fork()
                if pid == 0:
                    try:
                        server.close()
                        conn.close()
                        for other in active.values():
                            other.close()
                        in_fd, out_fd, err_fd = fds[0], fds[1], fds[2]
                        os.dup2(in_fd, 0)
                        os.dup2(out_fd, 1)
                        os.dup2(err_fd, 2)
                        os.close(in_fd)
                        os.close(out_fd)
                        os.close(err_fd)
                        os.chdir(req["cwd"])
                        os.environ.clear()
                        os.environ.update(req["env"])
                        sys.argv[:] = [plan_helper.__file__, *req["argv"]]
                        rc = 0
                        try:
                            rc = int(plan_helper.main() or 0)
                        except SystemExit as exc:
                            if isinstance(exc.code, int):
                                rc = exc.code
                            elif exc.code is None:
                                rc = 0
                            else:
                                sys.stderr.write(f"{exc.code}\\n")
                                rc = 1
                        except BaseException:
                            traceback.print_exc()
                            rc = 1
                        try:
                            sys.stdout.flush()
                        except Exception:
                            pass
                        try:
                            sys.stderr.flush()
                        except Exception:
                            pass
                        os._exit(rc)
                    except BaseException:
                        os._exit(1)
                for fd in fds:
                    os.close(fd)
                conn.sendall((json.dumps({"pid": pid}) + "\\n").encode("utf-8"))
                active[pid] = conn
    finally:
        for pid, conn in list(active.items()):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
        server.close()
        for p in (sock_path, shim_path):
            try:
                os.unlink(p)
            except OSError:
                pass
        try:
            os.rmdir(os.path.dirname(sock_path))
        except OSError:
            pass
    """
)


def _plan_helper_shim_script(real_python: str, sock_path: str) -> str:
    return (
        f"#!{real_python} -S\n"
        "import array, json, os, signal, socket, sys\n"
        f"REAL_PY = {real_python!r}\n"
        f"SOCK = {sock_path!r}\n"
        "args = sys.argv[1:]\n"
        "if len(args) < 2 or args[0] != '-m' or args[1] != 'wgsextract_cli.server.plan_helper':\n"
        "    os.execv(REAL_PY, [REAL_PY, *args])\n"
        "conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
        "conn.connect(SOCK)\n"
        "payload = (json.dumps({'argv': args[2:], 'env': dict(os.environ), 'cwd': os.getcwd()}) + '\\n').encode('utf-8')\n"
        "conn.sendmsg([payload], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array('i', [0, 1, 2]))])\n"
        "devnull = os.open(os.devnull, os.O_RDWR)\n"
        "os.dup2(devnull, 0)\n"
        "os.dup2(devnull, 1)\n"
        "os.dup2(devnull, 2)\n"
        "os.close(devnull)\n"
        "buf = b''\n"
        "while b'\\n' not in buf:\n"
        "    chunk = conn.recv(4096)\n"
        "    if not chunk:\n"
        "        os._exit(1)\n"
        "    buf += chunk\n"
        "first, buf = buf.split(b'\\n', 1)\n"
        "child_pid = int(json.loads(first.decode('utf-8'))['pid'])\n"
        "def _fwd(signum, _frame):\n"
        "    try:\n"
        "        os.kill(child_pid, signum)\n"
        "    except OSError:\n"
        "        pass\n"
        "signal.signal(signal.SIGTERM, _fwd)\n"
        "signal.signal(signal.SIGINT, _fwd)\n"
        "while b'\\n' not in buf:\n"
        "    try:\n"
        "        chunk = conn.recv(4096)\n"
        "    except InterruptedError:\n"
        "        continue\n"
        "    if not chunk:\n"
        "        os._exit(1)\n"
        "    buf += chunk\n"
        "rc = int(json.loads(buf.split(b'\\n', 1)[0].decode('utf-8'))['rc'])\n"
        "conn.close()\n"
        "os._exit(rc)\n"
    )


@pytest.fixture(scope="module", autouse=True)
def _shared_wgsextractd_binary(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    """Build ``wgsextractd`` at most once across xdist workers for this run."""
    orig_ensure = server_helpers.ensure_wgsextractd_binary
    shared_dir = tmp_path_factory.getbasetemp().parent / "shared_wgsextractd_bin"
    shared_dir.mkdir(parents=True, exist_ok=True)
    binary_name = "wgsextractd.exe" if sys.platform == "win32" else "wgsextractd"
    cached_bin = shared_dir / binary_name
    ready_marker = shared_dir / ".ready"

    def _cached_ensure() -> Path:
        if os.environ.get("WGSE_DAEMON_BIN") or os.environ.get("WGSEXTRACTD_BIN"):
            return orig_ensure()
        if not ready_marker.is_file() or not cached_bin.is_file():
            with build_lock(str(shared_dir / ".build.lock")):
                if not ready_marker.is_file() or not cached_bin.is_file():
                    built = orig_ensure()
                    staged = shared_dir / f".{binary_name}.{os.getpid()}.tmp"
                    shutil.copy2(built, staged)
                    staged.replace(cached_bin)
                    ready_marker.write_bytes(b"ok\n")
        return cached_bin

    server_helpers.ensure_wgsextractd_binary = _cached_ensure  # type: ignore[assignment]
    try:
        yield
    finally:
        server_helpers.ensure_wgsextractd_binary = orig_ensure  # type: ignore[assignment]


@pytest.fixture(scope="module")
def _warm_plan_helper_shim(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    if (
        sys.platform == "win32"
        or not hasattr(socket, "AF_UNIX")
        or not hasattr(os, "fork")
    ):
        yield
        return
    shared_dir = tmp_path_factory.getbasetemp().parent / "r67_plan_helper_zygote"
    shared_dir.mkdir(parents=True, exist_ok=True)
    meta_path = shared_dir / "meta.json"
    is_xdist = bool(os.environ.get("PYTEST_XDIST_WORKER"))
    owner_pid = os.getppid() if is_xdist else os.getpid()

    def _try_existing() -> tuple[str, Path] | None:
        if not meta_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            sock_p = str(meta["sock"])
            shim_p = Path(str(meta["shim"]))
            pid = int(meta["pid"])
            os.kill(pid, 0)
            if Path(sock_p).exists() and shim_p.is_file():
                return sock_p, shim_p
        except (OSError, ValueError, KeyError):
            return None
        return None

    proc: subprocess.Popen[str] | None = None
    owned = False
    existing = _try_existing()
    if existing is not None:
        sock_path, shim_path = existing
    else:
        with build_lock(str(shared_dir / ".zygote.lock")):
            existing = _try_existing()
            if existing is not None:
                sock_path, shim_path = existing
            else:
                sock_dir = Path(tempfile.mkdtemp(prefix="wgsph_"))
                sock_path = str(sock_dir / "p.sock")
                shim_path = sock_dir / "pyshim"
                shim_path.write_bytes(
                    _plan_helper_shim_script(sys.executable, sock_path).encode("utf-8")
                )
                shim_path.chmod(shim_path.stat().st_mode | stat.S_IXUSR)
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        _PLAN_HELPER_ZYGOTE_CODE,
                        sock_path,
                        str(shim_path),
                        str(owner_pid),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    start_new_session=is_xdist,
                )
                assert proc.stdout is not None
                ready = proc.stdout.readline()
                proc.stdout.close()
                if ready.strip() != "READY":
                    stderr = proc.stderr.read() if proc.stderr else ""
                    if proc.stderr is not None:
                        proc.stderr.close()
                    proc.kill()
                    shutil.rmtree(sock_dir, ignore_errors=True)
                    raise RuntimeError(f"plan_helper zygote failed to start: {stderr}")
                if proc.stderr is not None:
                    proc.stderr.close()
                staged = shared_dir / f".meta.{os.getpid()}.tmp"
                staged.write_text(
                    json.dumps(
                        {"sock": sock_path, "shim": str(shim_path), "pid": proc.pid}
                    ),
                    encoding="utf-8",
                )
                staged.replace(meta_path)
                owned = not is_xdist

    orig_build = serve_cmd.build_go_daemon_command

    def _build_with_shim(*args: Any, **kwargs: Any) -> list[str]:
        if kwargs.get("python_executable") == sys.executable:
            kwargs["python_executable"] = str(shim_path)
        return orig_build(*args, **kwargs)

    serve_cmd.build_go_daemon_command = _build_with_shim  # type: ignore[assignment]
    try:
        yield
    finally:
        serve_cmd.build_go_daemon_command = orig_build  # type: ignore[assignment]
        if owned:
            with contextlib.suppress(OSError):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                    conn.connect(sock_path)
                    conn.sendall(b'{"shutdown": true}\n')
            if proc is not None:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=3)
                if proc.poll() is None:
                    proc.kill()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=2)
            shutil.rmtree(Path(sock_path).parent, ignore_errors=True)


def _cli(*argv: str) -> tuple[int, dict[str, Any]]:
    code, text, _ = run_cli_in_process(argv)
    return code, (json.loads(text) if text.strip().startswith("{") else {})


def _mg(library: Path, *argv: str) -> dict[str, Any]:
    code, result = _cli(
        "--json", "mygenomes", *argv, "--mygenomes-library", str(library)
    )
    assert code == 0, result
    details = result["details"]
    assert isinstance(details, dict)
    return details


def _raw(path: Path, vendor: str = "23andMe") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = "".join(f"rs{100 + i}\t1\t{1000 + i}\tAG\n" for i in range(20))
    path.write_text(
        f"# This data file generated by {vendor}\n"
        "# rsid\tchromosome\tposition\tgenotype\n" + rows,
        encoding="utf-8",
    )
    return path


def _vcf(path: Path, sample: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n"
        f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample}\n",
        encoding="utf-8",
    )
    return path


def test_classic_mygenomes_entries_appear_in_new_library_and_sync_edits(
    tmp_path: Path, _warm_plan_helper_shim: None
) -> None:
    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    lab = tmp_path / "external_lab"
    bam = lab / "JB12345.bam"
    bam.parent.mkdir(parents=True)
    bam.write_bytes(b"synthetic-bam")
    vcf = _vcf(lab / "JB12345.vcf", "JB12345")
    sibling_secret = lab / "unrelated_secret.txt"
    sibling_secret.write_text("private", encoding="utf-8")
    singlet_raw = _raw(tmp_path / "chips" / "23andMe_Ann_Smith.txt")

    _mg(mygenomes, "add", str(lab), "--name", "Joe Bloggs")
    _mg(mygenomes, "add", str(singlet_raw))
    _mg(mygenomes, "add", "--name", "Empty Tester")
    _mg(mygenomes, "set", "Joe Bloggs", "--sex", "Male")

    # External lab folder is NOT in roots or browse_roots — only mygenomes is.
    with _serve(tmp_path, [mygenomes], mygenomes_root=mygenomes) as client:
        inventory = _inventory(client, including_unlisted=True)
        by_name = {person["name"]: person for person in inventory["people"]}
        assert set(by_name) == {"Joe Bloggs", "Ann Smith", "Empty Tester"}

        joe = by_name["Joe Bloggs"]
        assert {file["name"] for file in joe["files"]} == {"JB12345.bam", "JB12345.vcf"}
        assert joe["sex_evidence"]["value"] == "Male"
        assert joe["sex_evidence"]["declared"] is True

        ann = by_name["Ann Smith"]
        assert [file["name"] for file in ann["files"]] == ["23andMe_Ann_Smith.txt"]
        assert by_name["Empty Tester"]["files"] == []

        # Catalogued external file is allowed by server guard, while unrelated siblings stay denied.
        status_allowed, allowed_body = client.request(
            "POST",
            "/estimate",
            {
                "op": "info",
                "params": {"input": str(bam), "outdir": str(mygenomes / "Joe Bloggs")},
            },
        )
        assert status_allowed == 200, allowed_body
        status_denied, denied_body = client.request(
            "POST",
            "/estimate",
            {
                "op": "info",
                "params": {
                    "input": str(sibling_secret),
                    "outdir": str(mygenomes / "Joe Bloggs"),
                },
            },
        )
        assert (status_denied, denied_body["error"]["code"]) == (
            403,
            "path_not_allowed",
        )
        # /v1/jobs?source=... also allows catalogued external files and denies siblings.
        status_jobs_ok, jobs_ok = client.request(
            "GET", f"/jobs?{urlencode({'source': str(bam)})}"
        )
        assert status_jobs_ok == 200 and jobs_ok == {"jobs": []}
        status_jobs_denied, _ = client.request(
            "GET", f"/jobs?{urlencode({'source': str(sibling_secret)})}"
        )
        assert status_jobs_denied == 403

        # Classic rename, file removal, and entry removal immediately reflect in New Library.
        _mg(mygenomes, "set", "Joe Bloggs", "--name", "Joseph Bloggs")
        _mg(mygenomes, "remove", "Joe Bloggs", "--file", str(vcf))
        _mg(mygenomes, "remove", "Empty Tester")

        refreshed = _inventory(client, including_unlisted=True)
        names = {person["name"]: person for person in refreshed["people"]}
        assert set(names) == {"Joseph Bloggs", "Ann Smith"}
        assert [file["name"] for file in names["Joseph Bloggs"]["files"]] == [
            "JB12345.bam"
        ]


def test_new_library_mutations_persist_to_classic_mygenomes(tmp_path: Path) -> None:
    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    browse = tmp_path / "browse"
    bam = browse / "jane.bam"
    bam.parent.mkdir(parents=True)
    bam.write_bytes(b"jane-bam")
    vcf = _vcf(browse / "jane.vcf", "Jane")

    with _serve(
        tmp_path,
        [mygenomes, browse],
        browse_roots=[browse],
        mygenomes_root=mygenomes,
    ) as client:
        _, listing = client.request("GET", "/browse")
        root = listing["entries"][0]["root"]

        # 1. Register new person in New UI -> appears in Classic My Genomes.
        initial = _inventory(client)
        choice_bam = _choice(client, root, "jane.bam")
        status, reg1 = client.request(
            "POST",
            "/library/register",
            {**choice_bam, "name": "Jane Doe", "version": initial["version"]},
        )
        assert status == 200
        after_reg1 = _inventory(client)
        assert reg1["version"] == after_reg1["version"]

        listed = _mg(mygenomes, "list")
        assert [entry["name"] for entry in listed["entries"]] == ["Jane Doe"]
        shown = _mg(mygenomes, "show", listed["entries"][0]["id"])
        assert [Path(f["path"]).name for f in shown["file_list"]] == ["jane.bam"]
        assert Path(shown["primary"]["alignment"]).name == "jane.bam"

        # 2. Add second file to existing person in New UI -> added to same Classic entry.
        choice_vcf = _choice(client, root, "jane.vcf")
        status, reg2 = client.request(
            "POST",
            "/library/register",
            {
                **choice_vcf,
                "person_id": reg1["person_id"],
                "version": after_reg1["version"],
            },
        )
        assert status == 200
        assert reg2["person_id"] == reg1["person_id"]
        after_reg2 = _inventory(client)
        assert reg2["version"] == after_reg2["version"]

        shown2 = _mg(mygenomes, "show", listed["entries"][0]["id"])
        assert {Path(f["path"]).name for f in shown2["file_list"]} == {
            "jane.bam",
            "jane.vcf",
        }

        # 3. Edit person (rename, note, relationship) in New UI -> Classic sees rename,
        #    and a subsequent Classic rename is not shadowed by library.json.
        status, edited = client.request(
            "POST",
            f"/library/people/{reg1['person_id']}",
            {
                "version": after_reg2["version"],
                "name": "Jane Smith",
                "note": "WGS sample",
                "relationship": "mother",
            },
        )
        assert status == 200
        after_edit = _inventory(client)
        assert edited["version"] == after_edit["version"]
        assert after_edit["people"][0]["name"] == "Jane Smith"
        assert after_edit["people"][0]["note"] == "WGS sample"
        assert after_edit["people"][0]["relationship"] == "mother"
        assert [entry["name"] for entry in _mg(mygenomes, "list")["entries"]] == [
            "Jane Smith"
        ]

        _mg(mygenomes, "set", listed["entries"][0]["id"], "--name", "Jane Classic")
        after_classic_rename = _inventory(client)
        assert after_classic_rename["people"][0]["name"] == "Jane Classic"

        # 4. Unlist & restore file in New UI -> hidden & restored in Classic too.
        vcf_id = reg2["file_id"]
        status, unlisted = client.request(
            "POST",
            f"/library/files/{vcf_id}/visibility",
            {
                "version": after_classic_rename["version"],
                "confirmed": True,
                "listed": False,
            },
        )
        assert status == 200
        shown_unlisted = _mg(mygenomes, "show", listed["entries"][0]["id"])
        assert [Path(f["path"]).name for f in shown_unlisted["file_list"]] == [
            "jane.bam"
        ]

        after_unlist = _inventory(client, including_unlisted=True)
        assert [f["id"] for f in after_unlist["unlisted"]] == [vcf_id]
        status, restored = client.request(
            "POST",
            f"/library/files/{vcf_id}/visibility",
            {
                "version": after_unlist["version"],
                "confirmed": True,
                "listed": True,
            },
        )
        assert status == 200
        shown_restored = _mg(mygenomes, "show", listed["entries"][0]["id"])
        assert {Path(f["path"]).name for f in shown_restored["file_list"]} == {
            "jane.bam",
            "jane.vcf",
        }

        # 5. Remove person in New UI -> removed from Classic without deleting lab files.
        before_remove = _inventory(client)
        status, removed = client.request(
            "POST",
            f"/library/people/{reg1['person_id']}/remove",
            {"version": before_remove["version"], "confirmed": True},
        )
        assert status == 200
        assert _mg(mygenomes, "list")["entries"] == []
        assert bam.is_file() and vcf.is_file()


def test_remove_person_with_in_folder_files_preserves_files_and_hides_in_classic(
    tmp_path: Path,
) -> None:
    mygenomes = tmp_path / "mygenomes"
    reginald = mygenomes / "Reginald"
    reginald.mkdir(parents=True)
    cram = reginald / "reginald.cram"
    cram.write_bytes(b"in-folder-cram")

    with _serve(tmp_path, [mygenomes], mygenomes_root=mygenomes) as client:
        initial = _inventory(client)
        [person] = initial["people"]
        assert person["name"] == "Reginald"
        assert [entry["name"] for entry in _mg(mygenomes, "list")["entries"]] == [
            "Reginald"
        ]

        status, _ = client.request(
            "POST",
            f"/library/people/{person['id']}/remove",
            {"version": initial["version"], "confirmed": True},
        )
        assert status == 200
        assert cram.is_file(), "removing a person must never delete files"
        assert _mg(mygenomes, "list")["entries"] == []

        after = _inventory(client)
        assert after["people"] == []
        assert [f["name"] for f in after["unassigned"]] == ["reginald.cram"]


def test_startup_migrates_legacy_library_json_to_mygenomes(tmp_path: Path) -> None:
    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    gordon_dir = mygenomes / "Gordon"
    gordon_dir.mkdir()
    (gordon_dir / "gordon.bam").write_bytes(b"gordon")
    external = tmp_path / "external" / "helen.bam"
    external.parent.mkdir(parents=True)
    external.write_bytes(b"helen")

    resolved_external = canonical_file(external)
    assert resolved_external is not None
    helen_path, _ = resolved_external
    helen_id = _id(helen_path)
    gordon_id = _id(canonical_dir(gordon_dir))

    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "library.json").write_text(
        json.dumps(
            {
                "revision": "legacy-rev",
                "assignments": {
                    helen_id: {
                        "person": "11111111111111111111111111111111",
                        "name": "Helen Legacy",
                        "fingerprint": "legacy",
                        "location": str(helen_path),
                    }
                },
                "people": {
                    "11111111111111111111111111111111": {
                        "name": "Helen Migrated",
                        "note": "Migrated note",
                        "relationship": "aunt",
                    },
                    gordon_id: {"relationship": "father"},
                },
                "visibility": {},
                "registration": None,
            }
        ),
        encoding="utf-8",
    )

    with _serve(tmp_path, [mygenomes], mygenomes_root=mygenomes) as client:
        listed = _mg(mygenomes, "list")
        assert {entry["name"] for entry in listed["entries"]} == {
            "Gordon",
            "Helen Migrated",
        }
        inventory = _inventory(client)
        by_name = {person["name"]: person for person in inventory["people"]}
        assert by_name["Gordon"]["relationship"] == "father"
        assert by_name["Helen Migrated"]["note"] == "Migrated note"
        assert by_name["Helen Migrated"]["relationship"] == "aunt"
        assert [f["name"] for f in by_name["Helen Migrated"]["files"]] == ["helen.bam"]


def test_external_subfolder_generated_files_skip_fixes_and_top_level_allows_index(
    tmp_path: Path,
) -> None:
    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    lab = tmp_path / "external_lab"
    top_bam = lab / "lab_original.bam"
    top_bam.parent.mkdir(parents=True)
    top_bam.write_bytes(b"top-level-bam")
    sub_bam = lab / "WGSEv6" / "unmapped.bam"
    sub_bam.parent.mkdir(parents=True)
    sub_bam.write_bytes(b"generated-subfolder-bam")

    _mg(mygenomes, "add", str(lab), "--name", "Subfolder Tester")

    # External lab folder is not in writable roots — only mygenomes is.
    with _serve(tmp_path, [mygenomes], mygenomes_root=mygenomes) as client:
        inventory = _inventory(client, including_unlisted=True)
        [person] = inventory["people"]
        by_name = {file["name"]: file for file in person["files"]}

        sub = by_name["unmapped.bam"]
        assert sub["folder"] == "WGSEv6"
        assert sub["status"] != "needs_fix"
        assert "repairs" not in sub
        assert "index_blocker" not in (sub.get("readiness") or {})

        top = by_name["lab_original.bam"]
        assert not top.get("folder")
        blocker = (top.get("readiness") or {}).get("index_blocker", "")
        assert "isn't allowed for writes" not in blocker
        # Missing reference genome must never be offered as a repair fix.
        assert not any(
            repair.get("op") == "ref/library" for repair in top.get("repairs", [])
        )


def test_folder_scan_modes_import_origin_toggle_and_person_move(
    tmp_path: Path, _warm_plan_helper_shim: None
) -> None:
    import gzip
    import os

    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()

    # Folder with two tester subfolders, each having top-level originals + nested generated files.
    batch = tmp_path / "family_drive"
    alice = batch / "Alice"
    bob = batch / "Bob"
    (alice / "custom_work").mkdir(parents=True)
    bob.mkdir(parents=True)

    _vcf(alice / "AL12345.vcf", "AL12345")
    alice_sub = alice / "custom_work" / "subset_chrM.bam"
    alice_sub.write_bytes(b"synthetic-subset")
    alice_raw_gz = alice / "AL12345_raw.txt.gz"
    with gzip.open(alice_raw_gz, "wt", encoding="utf-8") as stream:
        stream.write("# This data file generated by 23andMe\n")
        stream.write("# rsid\tchromosome\tposition\tgenotype\n")
        for i in range(10):
            stream.write(f"rs{100 + i}\t1\t{1000 + i}\tAG\n")
    # Uncompressed original FASTQ vs gzipped original FASTQ
    alice_fq_plain = alice / "AL12345_R1.fastq"
    alice_fq_plain.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    alice_fq_gz = alice / "AL12345_R2.fastq.gz"
    with gzip.open(alice_fq_gz, "wt", encoding="utf-8") as stream:
        stream.write("@r2\nACGT\n+\nIIII\n")

    bob_vcf = _vcf(bob / "BO98765.vcf", "BO98765")
    bob_wgse_gen = bob / "BO98765_1%_hs38.bam"
    bob_wgse_gen.write_bytes(b"wgse-generated-top-level")

    # Also test a stale index on a top-level BAM
    bob_bam = bob / "BO98765.bam"
    bob_bam.write_bytes(b"synthetic-bam")
    bob_bai = bob / "BO98765.bam.bai"
    bob_bai.write_bytes(b"stale-index")
    old = bob_bam.stat().st_mtime - 600
    os.utime(bob_bai, (old, old))

    with _serve(
        tmp_path, [mygenomes], browse_roots=[batch], mygenomes_root=mygenomes
    ) as client:
        # 1. Scan with subfolders-per-tester + top-lab-subfolders-generated.
        status, scanned = client.request(
            "POST",
            "/library/scan",
            {
                "path": str(batch),
                "layout": "subfolders-per-tester",
                "origin_mode": "top-lab-subfolders-generated",
            },
        )
        assert status == 200, scanned
        by_name = {item["name"]: item for item in scanned["entries"]}
        assert set(by_name) == {"Alice", "Bob"}

        alice_files = {f["name"]: f for f in by_name["Alice"]["files"]}
        assert alice_files["AL12345.vcf"]["origin"] == "lab"
        assert alice_files["subset_chrM.bam"]["origin"] == "generated"
        assert alice_files["AL12345_raw.txt.gz"]["origin"] == "lab"
        assert alice_files["AL12345_raw.txt.gz"]["role"] == "microarray"

        # 2. Scan Bob with single-tester + mixed: WGSE pattern at top-level is generated.
        status_bob, scanned_bob = client.request(
            "POST",
            "/library/scan",
            {"path": str(bob), "layout": "single-tester", "origin_mode": "mixed"},
        )
        assert status_bob == 200, scanned_bob
        assert len(scanned_bob["entries"]) == 1
        bob_files = {f["name"]: f for f in scanned_bob["entries"][0]["files"]}
        assert bob_files["BO98765.vcf"]["origin"] == "lab"
        assert bob_files["BO98765_1%_hs38.bam"]["origin"] == "generated"

        # 3. Import the scanned family plan into the shared library.
        initial = _inventory(client, including_unlisted=True)
        status_imp, imported = client.request(
            "POST",
            "/library/import",
            {"version": initial["version"], "plan": scanned},
        )
        assert status_imp == 200, imported
        after = _inventory(client, including_unlisted=True)
        people = {p["name"]: p for p in after["people"]}
        assert set(people) == {"Alice", "Bob"}

        alice_lib = {f["name"]: f for f in people["Alice"]["files"]}
        assert alice_lib["AL12345.vcf"]["origin"] == "lab"
        assert alice_lib["subset_chrM.bam"]["origin"] == "generated"
        assert alice_lib["AL12345_raw.txt.gz"]["kind"] == "RAW"
        # Original uncompressed FASTQ is flagged; gzipped FASTQ is ready.
        assert alice_lib["AL12345_R1.fastq"]["status"] == "needs_fix"
        assert alice_lib["AL12345_R1.fastq"]["readiness"]["fastq_uncompressed"] is True
        assert alice_lib["AL12345_R2.fastq.gz"]["status"] == "ready"

        # Stale index on original BAM is flagged as "stale".
        bob_lib = {f["name"]: f for f in people["Bob"]["files"]}
        assert bob_lib["BO98765.bam"]["readiness"]["index"] == "stale"

        # 4. Toggle origin on AL12345_R1.fastq to "generated" -> no longer flagged, synced to Classic.
        fq_id = alice_lib["AL12345_R1.fastq"]["id"]
        status_org, org_res = client.request(
            "POST",
            f"/library/files/{fq_id}/origin",
            {"version": after["version"], "origin": "generated"},
        )
        assert status_org == 200, org_res
        after_org = _inventory(client, including_unlisted=True)
        alice_after_org = {
            f["name"]: f
            for f in next(p for p in after_org["people"] if p["name"] == "Alice")[
                "files"
            ]
        }
        assert alice_after_org["AL12345_R1.fastq"]["origin"] == "generated"
        assert alice_after_org["AL12345_R1.fastq"]["status"] == "ready"

        # 5. Move BO98765.vcf from Bob to Alice -> synced to Classic My Genomes.
        bob_vcf_id = bob_lib["BO98765.vcf"]["id"]
        alice_id = people["Alice"]["id"]
        status_mv, mv_res = client.request(
            "POST",
            f"/library/files/{bob_vcf_id}/person",
            {"version": after_org["version"], "person_id": alice_id},
        )
        assert status_mv == 200, mv_res
        assert mv_res["person_id"] == alice_id
        after_mv = _inventory(client, including_unlisted=True)
        alice_names = {
            f["name"]
            for f in next(p for p in after_mv["people"] if p["name"] == "Alice")[
                "files"
            ]
        }
        bob_names = {
            f["name"]
            for f in next(p for p in after_mv["people"] if p["name"] == "Bob")["files"]
        }
        assert "BO98765.vcf" in alice_names
        assert "BO98765.vcf" not in bob_names
        # Classic My Genomes sees the move immediately too.
        assert bob_vcf.name in {
            Path(f["path"]).name for f in _mg(mygenomes, "show", "Alice")["file_list"]
        }


def test_security_and_data_safety_guards_for_catalog_and_import(
    tmp_path: Path, _warm_plan_helper_shim: None
) -> None:
    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    secret_dir = tmp_path / "secret_dir"
    secret_dir.mkdir()
    secret_file = secret_dir / "private.txt"
    secret_file.write_text("top-secret-not-microarray", encoding="utf-8")

    lab = tmp_path / "lab"
    bam = lab / "SM12345.bam"
    lab.mkdir()
    bam.write_bytes(b"synthetic-bam")
    plain_txt = lab / "notes.txt"
    plain_txt.write_text("not-a-microarray-file", encoding="utf-8")
    # Symlink sidecar pointing to a disallowed directory must never widen PathGuard.
    (lab / "SM12345.bam.bai").symlink_to(secret_dir)

    _mg(mygenomes, "add", str(lab), "--name", "Guard Tester")

    # Also create an in-folder entry, unlist its file, then remove the person:
    # the file on disk must NEVER be deleted.
    in_folder = mygenomes / "KeepMe"
    in_folder.mkdir()
    keep_cram = in_folder / "keep.cram"
    keep_cram.write_bytes(b"precious-cram")

    with _serve(
        tmp_path, [mygenomes], browse_roots=[lab], mygenomes_root=mygenomes
    ) as client:
        # 1. Symlink sidecar escape is blocked, and scanning outside allowed roots is 403.
        status_esc, esc_body = client.request(
            "POST",
            "/estimate",
            {
                "op": "info",
                "params": {"input": str(secret_file), "outdir": str(mygenomes)},
            },
        )
        assert (status_esc, esc_body["error"]["code"]) == (403, "path_not_allowed")
        status_scan_esc, scan_esc_body = client.request(
            "POST",
            "/library/scan",
            {"path": str(secret_dir)},
        )
        assert (status_scan_esc, scan_esc_body["error"]["code"]) == (
            403,
            "path_not_allowed",
        )

        # 2. Importing outside allowed roots is rejected with 403, and role-spoofing
        #    non-microarray files inside an allowed root never whitelists them.
        inv = _inventory(client, including_unlisted=True)
        status_imp_out, imp_out_body = client.request(
            "POST",
            "/library/import",
            {
                "version": inv["version"],
                "plan": {
                    "schema": "wgsextract.mygenomes-plan/1",
                    "entries": [
                        {
                            "name": "Outside",
                            "include": True,
                            "files": [
                                {
                                    "path": str(secret_file),
                                    "role": "microarray",
                                    "origin": "lab",
                                    "include": True,
                                }
                            ],
                        }
                    ],
                    "singlets": [],
                },
            },
        )
        assert (status_imp_out, imp_out_body["error"]["code"]) == (
            403,
            "path_not_allowed",
        )
        status_imp, _ = client.request(
            "POST",
            "/library/import",
            {
                "version": inv["version"],
                "plan": {
                    "schema": "wgsextract.mygenomes-plan/1",
                    "entries": [
                        {
                            "name": "Spoofed",
                            "include": True,
                            "files": [
                                {
                                    "path": str(plain_txt),
                                    "role": "microarray",
                                    "origin": "lab",
                                    "include": True,
                                }
                            ],
                        }
                    ],
                    "singlets": [],
                },
            },
        )
        assert status_imp == 200
        status_after, _ = client.request(
            "POST",
            "/estimate",
            {
                "op": "info",
                "params": {"input": str(plain_txt), "outdir": str(mygenomes)},
            },
        )
        assert status_after == 403

        # 3. Unlisting an in-folder file and then removing the person never deletes the file.
        inv2 = _inventory(client, including_unlisted=True)
        keep_person = next(p for p in inv2["people"] if p["name"] == "KeepMe")
        keep_file_id = keep_person["files"][0]["id"]
        st_u, u_res = client.request(
            "POST",
            f"/library/files/{keep_file_id}/visibility",
            {"version": inv2["version"], "confirmed": True, "listed": False},
        )
        assert st_u == 200
        st_r, _ = client.request(
            "POST",
            f"/library/people/{keep_person['id']}/remove",
            {"version": u_res["version"], "confirmed": True},
        )
        assert st_r == 200
        assert keep_cram.is_file(), "removing a person must never delete excluded files"

        # 4. Choosing "Create new person" (empty merge_into_person_id) creates a new entry
        #    even if the plan carries an auto-matched "existing" field.
        inv3 = _inventory(client, including_unlisted=True)
        st_new, new_res = client.request(
            "POST",
            "/library/import",
            {
                "version": inv3["version"],
                "plan": {
                    "schema": "wgsextract.mygenomes-plan/1",
                    "entries": [
                        {
                            "name": "Brand New Person",
                            "existing": "Guard Tester",
                            "merge_into_person_id": "",
                            "include": True,
                            "files": [
                                {
                                    "path": str(bam),
                                    "role": "alignment",
                                    "origin": "lab",
                                    "include": True,
                                }
                            ],
                        }
                    ],
                    "singlets": [],
                },
            },
        )
        assert st_new == 200, new_res
        assert any(
            item["name"] == "Brand New Person" and item["created"]
            for item in new_res["imported"]
        )

        # 5. Moving an in-folder file to another person keeps it listed on the destination
        #    (even though the source folder now excludes that filename).
        alice_dir = mygenomes / "AliceFolder"
        alice_dir.mkdir()
        alice_bam = alice_dir / "alice.bam"
        alice_bam.write_bytes(b"synthetic-alice-bam")
        inv4 = _inventory(client, including_unlisted=True)
        alice = next(p for p in inv4["people"] if p["name"] == "AliceFolder")
        alice_fid = alice["files"][0]["id"]
        st_mv, mv_res = client.request(
            "POST",
            f"/library/files/{alice_fid}/person",
            {"version": inv4["version"], "name": "BobDestination"},
        )
        assert st_mv == 200, mv_res
        inv5 = _inventory(client, including_unlisted=True)
        bob = next(p for p in inv5["people"] if p["name"] == "BobDestination")
        assert any(f["id"] == alice_fid for f in bob["files"])
        assert all(f["id"] != alice_fid for f in inv5["unlisted"])
