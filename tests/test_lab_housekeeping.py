import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from tests.fake_tool_launchers import python_tool

LAB_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts" / "installlab"
DAY = 86400
GIT = shutil.which("git")
posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="the lab runs `ps` by name"
)
_MISSING = object()


@pytest.fixture(scope="module")
def _hk_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Any, Path, Path, Path, Path, Path, tuple[Path, ...]]]:
    root = tmp_path_factory.mktemp("hk-template")
    script = root / "repo" / "scripts" / "installlab" / "housekeeping.py"
    script.parent.mkdir(parents=True)
    shutil.copy2(LAB_SCRIPTS / "housekeeping.py", script)
    if GIT:  # its own repository, even where tmp_path is inside another
        subprocess.run([GIT, "init", "-q", str(script.parents[2])], check=True)
    spec = importlib.util.spec_from_file_location("housekeeping", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    saved = sys.modules.get("housekeeping", _MISSING)
    sys.modules["housekeeping"] = module
    try:
        spec.loader.exec_module(module)
        orig_lab = module.LAB
        assert orig_lab == root / "repo" / "out" / "installlab"
        orig_win_dirs = tuple(module.WIN_DIRS)
        bindir = root / "bin"
        ps_file = bindir / "ps.txt"
        fake_ps = python_tool(bindir, "ps", f"print(open({str(ps_file)!r}).read())")
        ps_file.write_text("", encoding="utf-8")
        # Shadows the OrbStack fallback, so a developer's daemon is never reached.
        fake_docker = python_tool(bindir, "docker", "import sys; sys.exit(1)")
        yield (
            module,
            bindir,
            ps_file,
            fake_ps.resolve(),
            fake_docker.resolve(),
            orig_lab,
            orig_win_dirs,
        )
    finally:
        if saved is _MISSING:
            sys.modules.pop("housekeeping", None)
        else:
            sys.modules["housekeeping"] = saved  # type: ignore[assignment]


@pytest.fixture
def hk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _hk_template: tuple[Any, Path, Path, Path, Path, Path, tuple[Path, ...]],
) -> Iterator[Any]:
    """housekeeping.py as run from a checkout in tmp_path, so its lab is that
    checkout's out/installlab, on a host with none of the tools it manages
    (Tart, Docker, Pixi, Homebrew) and no running QEMU: only `bin` is on PATH,
    and its `ps` lists ``bin/ps.txt``."""
    module, bindir, ps_lines, fake_ps, fake_docker, orig_lab, orig_win_dirs = (
        _hk_template
    )
    repo = tmp_path / "repo"
    lab = repo / "out" / "installlab"
    win_dirs = tuple(
        lab / d.relative_to(orig_lab) if d.is_relative_to(orig_lab) else d
        for d in orig_win_dirs
    )
    monkeypatch.setitem(sys.modules, "housekeeping", module)
    monkeypatch.setattr(module, "REPO", repo)
    monkeypatch.setattr(module, "LAB", lab)
    monkeypatch.setattr(module, "WIN_DIRS", win_dirs)
    monkeypatch.setattr(
        module, "WIN", win_dirs[0], raising=False
    )  # the ARM64 images, which most tests use
    monkeypatch.setattr(module, "LEDGER", lab / "last-used.json")
    ps_lines.write_text("", encoding="utf-8")
    monkeypatch.setattr(module, "ps_lines", ps_lines, raising=False)
    monkeypatch.setenv("PATH", str(bindir))
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))

    real_run = module.subprocess.run

    def _run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if (
            not args
            and not kwargs.get("shell")
            and not kwargs.get("check")
            and kwargs.get("input") is None
            and kwargs.get("stdin") in (None, subprocess.DEVNULL)
            and isinstance(cmd, (list, tuple))
            and cmd
            and isinstance(cmd[0], str)
        ):
            env = kwargs.get("env")
            if env is None or isinstance(env, Mapping):
                executable = cmd[0]
                path_env = (
                    env.get("PATH") if env is not None else os.environ.get("PATH")
                )
                located = (
                    executable
                    if os.path.isabs(executable)
                    or os.sep in executable
                    or (os.altsep and os.altsep in executable)
                    else shutil.which(executable, path=path_env)
                )
                if located is not None:
                    try:
                        resolved = Path(located).resolve()
                    except OSError:
                        resolved = None
                    if resolved == fake_docker:
                        text_mode = bool(kwargs.get("text") or kwargs.get("encoding"))
                        empty: str | bytes = "" if text_mode else b""
                        return subprocess.CompletedProcess(cmd, 1, empty, empty)
                    if resolved == fake_ps:
                        text_mode = bool(kwargs.get("text") or kwargs.get("encoding"))
                        content = ps_lines.read_text(encoding="utf-8") + "\n"
                        out: str | bytes = (
                            content if text_mode else content.encode("utf-8")
                        )
                        err: str | bytes = "" if text_mode else b""
                        return subprocess.CompletedProcess(cmd, 0, out, err)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(module.subprocess, "run", _run)
    try:
        yield module
    finally:
        ps_lines.write_text("", encoding="utf-8")


def make(path: Path, age_days: float, size: int = 10) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix:
        path.write_bytes(b"x" * size)
    else:
        path.mkdir(exist_ok=True)
        (path / "f").write_bytes(b"x" * size)
    stamp = time.time() - age_days * DAY
    for p in (path, *path.rglob("*")):
        os.utime(p, (stamp, stamp))
    return path


def test_runs_expire_and_serve_goes_after_a_day(hk):
    old = make(hk.LAB / "runs" / "linux-install-old", 20)
    recent = make(hk.LAB / "runs" / "linux-install-recent", 2)
    serve = make(recent / "serve", 2)
    fresh = make(hk.LAB / "runs" / "linux-install-fresh", 0.1)
    fresh_serve = make(fresh / "serve", 0.1)
    old_log = make(hk.LAB / "run1.log", 20)

    hk.collect_garbage(verbose=False)

    assert not old.exists() and not old_log.exists() and not serve.exists()
    assert recent.exists() and fresh_serve.exists()


def test_last_use_is_what_counts_not_age(hk):
    base = make(hk.WIN / "base.qcow2", 90)
    make(hk.WIN / "base-vars.fd", 90)
    base.chmod(0o444)
    hk.mark_used(hk.lab_key(base))

    hk.collect_garbage(verbose=False)
    assert base.exists()

    hk.LEDGER.unlink()
    hk.collect_garbage(verbose=False)
    assert not base.exists() and not (hk.WIN / "base-vars.fd").exists()


def test_only_named_expired_ocr_helpers_are_collected_and_evidence_survives(hk):
    tools = hk.LAB / "macos-policy" / "tools"
    tools.mkdir(parents=True)
    old = tools / ("macos-policy-ocr-" + "a" * 64)
    reused = tools / ("macos-policy-ocr-" + "b" * 64)
    fresh = tools / ("macos-policy-ocr-" + "c" * 64)
    unrelated = tools / "macos-policy-ocr-not-a-helper"
    evidence = make(hk.LAB / "macos-policy" / "policy-before.json", 90)
    unfinished = make(tools / "build-in-progress", 90)
    for path in (old, reused, fresh, unrelated):
        path.write_bytes(b"ocr")
        stamp = time.time() - 90 * DAY
        os.utime(path, (stamp, stamp))
    os.utime(fresh, None)
    hk.mark_used(hk.lab_key(reused))

    hk.collect_garbage(images_days=7, verbose=False)

    assert not old.exists()
    assert reused.exists() and fresh.exists()
    assert evidence.exists() and unrelated.exists() and unfinished.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX symlinks")
def test_ocr_helper_symlink_is_not_collected_and_target_keeps_permissions(hk):
    tools = hk.LAB / "macos-policy" / "tools"
    tools.mkdir(parents=True)
    target = make(hk.LAB / "outside.bin", 90)
    target.chmod(0o600)
    link = tools / ("macos-policy-ocr-" + "d" * 64)
    link.symlink_to(target)

    hk.collect_garbage(images_days=7, verbose=False)

    assert link.is_symlink()
    assert target.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX symlinks")
@pytest.mark.parametrize("linked", ["macos-policy", "macos-policy/tools"])
def test_ocr_helper_directory_symlink_is_not_followed(hk, linked):
    outside = hk.LAB.parent / "outside-lab"
    target_tools = outside / "tools" if linked == "macos-policy" else outside
    target_tools.mkdir(parents=True)
    helper = target_tools / ("macos-policy-ocr-" + "e" * 64)
    helper.write_bytes(b"ocr")
    stamp = time.time() - 90 * DAY
    os.utime(helper, (stamp, stamp))
    helper.chmod(0o600)
    link = hk.LAB / linked
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside if linked == "macos-policy" else target_tools)

    hk.collect_garbage(images_days=7, verbose=False)

    assert helper.exists()
    assert helper.stat().st_mode & 0o777 == 0o600


def test_base_outlives_the_gui_base_built_on_it(hk):
    base = make(hk.WIN / "base.qcow2", 90)
    gui_base = make(hk.WIN / "gui-base.qcow2", 90)
    hk.mark_used(hk.lab_key(gui_base))

    hk.collect_garbage(verbose=False)

    assert base.exists() and gui_base.exists()


@posix_only
def test_leftovers_of_killed_runs_go_unless_still_running(hk):
    dead = make(hk.WIN / "runs" / "wgse-lab-dead0001", 0.1)
    live = make(hk.WIN / "runs" / "wgse-lab-live0001", 0.1)
    young = make(hk.WIN / "runs" / "wgse-lab-young001", 0.01)
    qmp = make(Path(tempfile.gettempdir()) / "wgse-qmp-abc", 0.1)
    live_qmp = make(Path(tempfile.gettempdir()) / "wgse-qmp-live", 0.1)
    hk.ps_lines.write_text(
        f"qemu -drive file={live}/disk.qcow2 -qmp unix:{live_qmp},server\n",
        encoding="utf-8",
    )

    hk.collect_garbage(verbose=False)

    assert not dead.exists() and not qmp.exists()
    assert live.exists() and young.exists() and live_qmp.exists()


def test_downloads_expire_sooner_than_images(hk):
    iso = make(hk.WIN / "win11-arm64.iso", 10)
    cache = make(hk.LAB / "cache", 10)

    hk.collect_garbage(verbose=False)

    assert not iso.exists() and cache.exists()


def test_x64_windows_images_are_collected_too(hk):
    x64 = hk.LAB / "windows-x64"
    iso = make(x64 / "win11-amd64.iso", 10)
    base = make(x64 / "base.qcow2", 90)
    make(x64 / "base-vars.fd", 90)
    fresh = make(x64 / "MicrosoftEdgeWebView2RuntimeInstallerX64.exe", 1)

    hk.collect_garbage(verbose=False)

    assert not iso.exists() and not base.exists() and fresh.exists()


def test_dry_run_removes_nothing(hk, capsys):
    old = make(hk.LAB / "runs" / "linux-install-old", 20, size=4096)

    freed = hk.collect_garbage(dry_run=True)

    assert old.exists() and freed > 0
    assert "would remove" in capsys.readouterr().out


@pytest.mark.skipif(not GIT, reason="git not installed")
def test_worktrees_share_the_main_checkouts_lab(hk, tmp_path, monkeypatch):
    # A linked worktree's out/ goes with the worktree; base images must not.
    monkeypatch.setenv("PATH", os.path.dirname(GIT))
    main = tmp_path / "main"
    git = [GIT, "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q", str(main)], check=True)
    subprocess.run([*git, "-C", str(main), "commit", "-q", "--allow-empty", "-m", "x"],
                   check=True)  # fmt: skip
    linked = tmp_path / "linked"
    subprocess.run([*git, "-C", str(main), "worktree", "add", "-q", str(linked)],
                   check=True)  # fmt: skip

    assert hk._main_checkout(linked).resolve() == main.resolve()
    assert hk._main_checkout(main).resolve() == main.resolve()
    assert hk._main_checkout(tmp_path / "not-a-repo") == tmp_path / "not-a-repo"


def test_3155_null_ledger_timestamp(tmp_path, monkeypatch):
    from scripts.installlab import housekeeping

    ledger = tmp_path / "last-used.json"
    ledger.write_text('{"broken": null, "valid": 123}')
    monkeypatch.setattr(housekeeping, "LEDGER", ledger)
    assert housekeeping._ledger() == {"valid": 123.0}


def test_3155_concurrent_ledger_touches_keep_both_keys(tmp_path):
    import os
    import subprocess
    import sys

    from scripts.installlab import housekeeping

    # Delay each read after taking its snapshot. Without a transaction lock,
    # both writers read the old ledger and the last replacement loses a key.
    program = """
import sys, time
from pathlib import Path
from scripts.installlab import housekeeping as h
h.LEDGER = Path(sys.argv[1])
original = h._ledger
def read():
    data = original()
    Path(sys.argv[2]).touch()
    time.sleep(1)
    return data
h._ledger = read
h.mark_used(sys.argv[3])
"""
    ledger = tmp_path / "ledger.json"
    first = subprocess.Popen(
        [sys.executable, "-c", program, str(ledger), str(tmp_path / "read"), "first"],
        env={**os.environ, "PYTHONPATH": str(housekeeping.REPO)},
    )
    import time

    deadline = time.monotonic() + 10
    while not (tmp_path / "read").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert (tmp_path / "read").exists()
    second = subprocess.Popen(
        [sys.executable, "-c", program, str(ledger), str(tmp_path / "read2"), "second"],
        env={**os.environ, "PYTHONPATH": str(housekeeping.REPO)},
    )
    assert first.wait(timeout=15) == 0
    assert second.wait(timeout=15) == 0
    assert set(json.loads(ledger.read_text())) == {"first", "second"}
