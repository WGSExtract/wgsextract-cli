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
        with pytest.raises(OSError, match="cannot open screenshot"):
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


@pytest.fixture
def qmp_peer():
    from contextlib import contextmanager

    @contextmanager
    def peer(actions, greeting=b'{"QMP": {}}\r\n'):
        path = windows_vm.qmp_socket()
        server = socket.socket(socket.AF_UNIX)
        server.bind(str(path))
        server.listen()
        server.settimeout(10)
        errors = []

        def serve():
            try:
                with server:
                    for action in actions:
                        with (
                            server.accept()[0] as client,
                            client.makefile("rb") as stream,
                        ):
                            client.settimeout(10)
                            client.sendall(greeting)
                            if not greeting.startswith(b'{"QMP"'):
                                continue
                            assert (
                                json.loads(stream.readline())["execute"]
                                == "qmp_capabilities"
                            )
                            client.sendall(b'{"return": {}}\r\n')
                            request = json.loads(stream.readline())
                            reply = action(request)
                            if reply is not None:
                                client.sendall(json.dumps(reply).encode() + b"\r\n")
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=serve)
        thread.start()
        failed = False
        try:
            yield path
        except BaseException:
            failed = True
            raise
        finally:
            thread.join(timeout=15)
            path.unlink(missing_ok=True)
            if path.parent.exists():
                path.parent.rmdir()
            assert not thread.is_alive()
            if not failed:
                assert not errors, errors

    return peer


@pytest.mark.skipif(os.name == "nt", reason="QEMU control uses Unix sockets")
def test_3155_destroy_cleans_up_after_quit_eof(tmp_path, qmp_peer):
    import subprocess
    import sys

    vm = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])

    def quit_vm(request):
        assert request["execute"] == "quit"
        vm.terminate()
        # QEMU may close without replying to quit.
        return None

    try:
        with qmp_peer([quit_vm]) as path:
            machine = object.__new__(windows_vm.QemuWindowsMachine)
            machine.vm = vm
            machine.qmp = path
            machine.workdir = tmp_path / "overlay"
            machine.workdir.mkdir()
            (machine.workdir / "disk.qcow2").touch()
            machine.destroy()
            assert vm.returncode is not None
            assert not machine.workdir.exists()
            assert not path.parent.exists()
    finally:
        if vm.poll() is None:
            vm.kill()
        vm.wait(timeout=10)


@pytest.mark.skipif(os.name == "nt", reason="QEMU control uses Unix sockets")
def test_3155_recorder_retries_after_qmp_error(tmp_path, qmp_peer):
    from scripts.installlab import windows_gui_vm

    requests = []

    def screenshot(request):
        requests.append(request)
        if len(requests) == 1:
            return {"error": {"desc": "display not ready"}}
        from pathlib import Path

        Path(request["arguments"]["filename"]).write_bytes(b"screen")
        return {"return": {}}

    class Recording:
        polls = 0

        def wait(self, seconds):
            assert seconds == 60
            self.polls += 1
            return self.polls > 2

    with qmp_peer([screenshot, screenshot]) as path:
        machine = object.__new__(windows_gui_vm.QemuWindowsGuiMachine)
        machine.qmp = path
        machine.screens = tmp_path
        machine.recording = Recording()
        machine.record_screen()
    assert len(requests) == 2
    assert next(tmp_path.glob("*.png")).read_bytes() == b"screen"


@pytest.mark.skipif(os.name == "nt", reason="QEMU control uses Unix sockets")
@pytest.mark.parametrize("greeting", [b"", b"not json\r\n"])
def test_3155_qmp_bad_greeting_is_oserror(qmp_peer, greeting):
    with qmp_peer([None], greeting) as path:
        with pytest.raises(OSError):
            windows_vm.qmp_command(path, "quit")
