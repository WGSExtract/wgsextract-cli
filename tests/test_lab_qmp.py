"""QMP response framing and error handling against a real Unix socket."""

import json
import os
import socket
import threading

import pytest

from scripts.installlab import windows_vm


@pytest.mark.skipif(os.name == "nt", reason="QEMU control uses Unix sockets")
def test_3155_qmp_error_after_event_is_failure(tmp_path):
    # Keep the socket under macOS's 104-byte pathname limit.
    path = windows_vm.qmp_socket()
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(path))
    server.listen()

    def serve():
        with server, server.accept()[0] as client, client.makefile("rb") as stream:
            client.sendall(b'{"QMP": {}}\r\n')
            json.loads(stream.readline())
            client.sendall(b'{"return": {}}\r\n')
            json.loads(stream.readline())
            client.sendall(
                b'{"event": "STOP"}\r\n{"error": {"class": "GenericError", "desc": "cannot open screenshot"}}\r\n'
            )

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        with pytest.raises(RuntimeError, match="cannot open screenshot"):
            windows_vm.screenshot(path, tmp_path / "missing/screen.png")
    finally:
        thread.join(timeout=15)
        path.unlink(missing_ok=True)
        path.parent.rmdir()
    assert not thread.is_alive()


@pytest.mark.skipif(os.name == "nt", reason="QEMU host uses Unix sockets")
def test_3155_prepare_failure_reaps_vm_and_removes_staging(tmp_path, monkeypatch):
    import subprocess
    import sys

    for name, filename in (
        ("WIN_DIR", ""),
        ("ISO", "windows.iso"),
        ("VIRTIO_ISO", "virtio.iso"),
        ("BASE", "base.qcow2"),
        ("BASE_VARS", "base-vars.fd"),
    ):
        monkeypatch.setattr(windows_vm, name, tmp_path / filename)
    windows_vm.ISO.touch()
    windows_vm.VIRTIO_ISO.touch()
    firmware = tmp_path / "firmware"
    firmware.touch()
    monkeypatch.setattr(windows_vm, "fetch_virtio", lambda: None)
    monkeypatch.setattr(windows_vm, "mark_used", lambda key: None)
    monkeypatch.setattr(
        windows_vm, "build_unattend_iso", lambda path, **kw: path.touch()
    )
    monkeypatch.setattr(windows_vm, "firmware", lambda: (firmware, firmware))
    monkeypatch.setattr(
        windows_vm,
        "qemu_command",
        lambda *args: [sys.executable, "-c", "import time; time.sleep(60)"],
    )
    original_run = subprocess.run

    def run(command, **kwargs):
        if command[0] == "qemu-img":
            (tmp_path / "base-building.qcow2").touch()
            return subprocess.CompletedProcess(command, 0)
        return original_run(command, **kwargs)

    monkeypatch.setattr(windows_vm.subprocess, "run", run)
    original_wait = windows_vm.wait_for_ssh
    monkeypatch.setattr(
        windows_vm,
        "wait_for_ssh",
        lambda user, port, timeout, vm: original_wait(user, port, 0, vm),
    )
    path = windows_vm.qmp_socket()
    monkeypatch.setattr(windows_vm, "qmp_socket", lambda: path)
    try:
        with pytest.raises(SystemExit, match="SSH.*did not come up"):
            windows_vm.prepare(use_apt_cache=False)
        assert not (tmp_path / "base-building.qcow2").exists()
        assert not (tmp_path / "base-building-vars.fd").exists()
        assert not (tmp_path / "unattend.iso").exists()
        assert not path.parent.exists()
    finally:
        import shutil

        shutil.rmtree(path.parent, ignore_errors=True)
