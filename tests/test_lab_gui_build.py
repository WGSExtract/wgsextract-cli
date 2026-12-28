import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

from scripts.installlab import app_source, gui_build, lab

LAB_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts" / "installlab"


def test_801_pinned_contract_checkout_matches_resolved_installer_revision() -> None:
    workflow = LAB_SCRIPTS.parents[1] / ".github" / "workflows" / "install_lab.yml"
    text = workflow.read_text(encoding="utf-8")
    for name in ("linux-app", "macos-app", "windows-app", "windows-judge"):
        job = re.split(r"\n  \S", text.split(f"\n  {name}:\n", 1)[1], maxsplit=1)[0]
        steps = job.split("      - ")
        checkout = next(
            step for step in steps if "\n          path: out/app-contract\n" in step
        )
        # contract: downloaded app and plan/judge must share the trusted source
        # resolved by app-source, never a guest artifact's suggested revision.
        assert "repository: ${{ needs.app-source.outputs.repo }}" in checkout
        assert "ref: ${{ needs.app-source.outputs.revision }}" in checkout
        assert "persist-credentials: false" in checkout
        if name != "windows-judge":
            assert "if: matrix.cli == 'pinned'" in checkout
        assert "--app-contract out/app-contract" in job or (
            '"--app-contract", "out/app-contract"' in job
        )


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch"])
def test_cache_poisoning_accepts_only_the_invoking_commit(monkeypatch, event):
    revision = "a" * 40
    run = {
        "head_repository": {"full_name": "WGSExtract/wgsextract-cli"},
        "path": ".github/workflows/gui-distribution.yml",
        "event": event,
        "status": "completed",
        "conclusion": "success",
        "head_sha": revision,
    }
    monkeypatch.setattr(app_source, "github_json", lambda endpoint: run)
    assert (
        app_source.resolve_revision("WGSExtract/wgsextract-cli", "123", "", revision)
        == revision
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"head_sha": "b" * 40},
        {"head_repository": {"full_name": "outsider/fork"}},
        {"path": ".github/workflows/untrusted.yml"},
        {"event": "pull_request"},
        {"event": "pull_request_target"},
        {"status": "in_progress"},
        {"conclusion": "failure"},
        {"head_sha": None},
    ],
)
def test_cache_poisoning_rejects_untrusted_app_runs(monkeypatch, changes):
    revision = "a" * 40
    run = {
        "head_repository": {"full_name": "WGSExtract/wgsextract-cli"},
        "path": ".github/workflows/gui-distribution.yml",
        "event": "workflow_dispatch",
        "status": "completed",
        "conclusion": "success",
        "head_sha": revision,
        **changes,
    }
    monkeypatch.setattr(app_source, "github_json", lambda endpoint: run)
    with pytest.raises(ValueError, match="successful first-party"):
        app_source.resolve_revision("WGSExtract/wgsextract-cli", "123", "", revision)


def test_app_source_rejects_an_app_run_with_an_app_release(monkeypatch):
    monkeypatch.setattr(
        app_source, "github_json", lambda endpoint: pytest.fail("queried app source")
    )
    with pytest.raises(ValueError, match="not both"):
        app_source.resolve_revision(
            "WGSExtract/wgsextract-cli", "5678", "v1.0", "a" * 40
        )


@pytest.mark.skipif(sys.platform == "win32", reason="the step runs in Linux bash")
def test_install_lab_rejects_app_run_with_app_release_before_resolving(tmp_path):
    # The run name shows app_release, but app_run would be tested (#2449).
    workflow = LAB_SCRIPTS.parents[1] / ".github" / "workflows" / "install_lab.yml"
    steps = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]["app-source"][
        "steps"
    ]
    script = next(step["run"] for step in steps if step.get("id") == "resolve")
    called = tmp_path / "called"
    for tool in ("gh", "git", "python3"):
        stub = tmp_path / tool
        stub.write_text(f"#!/bin/sh\necho {tool} >> '{called}'\nexit 1\n")
        stub.chmod(0o755)
    result = subprocess.run(
        ["bash", "-e", "-c", script],
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "APP_RUN": "5678",
            "APP_RELEASE": "run 1234 (candidate)",
            "CANDIDATE": "true",
            "GITHUB_REPOSITORY": "WGSExtract/wgsextract-cli",
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1
    assert "app_run or app_release, not both" in result.stdout
    assert not called.exists()
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("annotated", [False, True])
def test_cache_poisoning_pins_published_release_sources(monkeypatch, annotated):
    repository = "WGSExtract/wgsextract-cli"
    revision = "a" * 40
    commit = {"type": "commit", "sha": revision}
    responses = {
        f"repos/{repository}/releases/tags/v1.0": {
            "tag_name": "v1.0",
            "draft": False,
        },
        f"repos/{repository}/git/ref/tags/v1.0": {
            "object": {"type": "tag", "sha": "b" * 40} if annotated else commit
        },
        f"repos/{repository}/git/tags/{'b' * 40}": {"object": commit},
    }
    monkeypatch.setattr(app_source, "github_json", responses.__getitem__)
    assert app_source.resolve_revision(repository, "", "v1.0", "c" * 40) == revision


def test_801_legacy_release_is_rejected_before_selecting_an_app_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        app_source, "github_json", lambda endpoint: pytest.fail("queried legacy source")
    )
    with pytest.raises(ValueError, match="Legacy app releases.*unsupported"):
        app_source.resolve_revision("WGSExtract/gui-for-cli", "", "v0.4.4", "a" * 40)


def test_cache_poisoning_refuses_unpublished_app_sources(monkeypatch):
    monkeypatch.setattr(
        app_source,
        "github_json",
        lambda endpoint: {"tag_name": "v1.0", "draft": True},
    )
    with pytest.raises(ValueError, match="published"):
        app_source.resolve_revision("WGSExtract/wgsextract-cli", "", "v1.0", "a" * 40)


@pytest.fixture
def dmg_lab(tmp_path, monkeypatch):
    gui = tmp_path / "gui"
    gui.mkdir()
    dmg = tmp_path / "test.dmg"
    dmg.write_bytes(b"DMG fixture")
    serve = tmp_path / "serve"
    serve.mkdir()
    mount = tmp_path / "mounted"
    mount.mkdir()
    resources = mount / "WGSExtract.app" / "Contents" / "Resources"
    resources.mkdir(parents=True)
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        if command[:2] == ["hdiutil", "detach"]:
            shutil.rmtree(mount / "WGSExtract.app")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(gui_build, "run", run)
    monkeypatch.setattr(gui_build.tempfile, "mkdtemp", lambda **kwargs: str(mount))
    monkeypatch.setattr(
        gui_build.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, "", "Authority=Developer ID Application: Test"
        ),
    )
    return gui_build, gui, dmg, serve, resources, commands


def test_tauri_dmg_uses_its_packaged_go_daemon_without_node_or_swift(dmg_lab):
    build, gui, dmg, serve, resources, commands = dmg_lab
    daemon = resources.parent / "MacOS/wgsextractd"
    daemon.parent.mkdir(parents=True, exist_ok=True)
    daemon.touch()

    assert build.build_gui_artifacts(gui, dmg, serve) == (True, "tauri")
    assert (serve / "WGSExtract.dmg").read_bytes() == dmg.read_bytes()
    assert not (serve / "gui-runner.tar.gz").exists()
    assert all(command[0] != "swift" for command in commands)


def test_tauri_dmg_accepts_legacy_resources_go_daemon_without_node_or_swift(dmg_lab):
    build, gui, dmg, serve, resources, commands = dmg_lab
    daemon = resources / "daemon/wgsextractd"
    daemon.parent.mkdir(parents=True)
    daemon.touch()

    assert build.build_gui_artifacts(gui, dmg, serve) == (True, "tauri")
    assert (serve / "WGSExtract.dmg").read_bytes() == dmg.read_bytes()
    assert not (serve / "gui-runner.tar.gz").exists()
    assert all(command[0] != "swift" for command in commands)


def test_tauri_dmg_uses_its_packaged_runner_without_swift(dmg_lab):
    build, gui, dmg, serve, resources, commands = dmg_lab
    node = resources / "node/bin/node"
    node.parent.mkdir(parents=True)
    node.touch()
    runner = resources / "app/dist/web/src/server/bundle-test-cli.js"
    runner.parent.mkdir(parents=True)
    runner.touch()

    assert build.build_gui_artifacts(gui, dmg, serve) == (True, "tauri")
    assert (serve / "WGSExtract.dmg").read_bytes() == dmg.read_bytes()
    assert not (serve / "gui-runner.tar.gz").exists()
    assert all(command[0] != "swift" for command in commands)


def test_incomplete_tauri_dmg_fails_and_is_detached(dmg_lab):
    build, gui, dmg, serve, resources, commands = dmg_lab
    node = resources / "node/bin/node"
    node.parent.mkdir(parents=True)
    node.touch()

    with pytest.raises(FileNotFoundError, match="bundle-test runner"):
        build.build_gui_artifacts(gui, dmg, serve)
    assert commands[-1][:2] == ["hdiutil", "detach"]


def test_released_swiftui_dmg_keeps_its_matching_external_runner(dmg_lab):
    build, gui, dmg, serve, resources, commands = dmg_lab
    release = gui / "platform/apple/.build/release"
    release.mkdir(parents=True)
    for name in ("gui-for-cli", "gui-for-cli_GUIForCLICore.bundle"):
        (release / name).touch()

    assert build.build_gui_artifacts(gui, dmg, serve) == (True, "swiftui")
    assert ["swift", "build", "-c", "release", "--product", "gui-for-cli"] in commands
    with tarfile.open(serve / "gui-runner.tar.gz") as archive:
        assert archive.getnames() == ["gui-for-cli", "gui-for-cli_GUIForCLICore.bundle"]


@pytest.mark.parametrize(
    ("target", "mode", "installer"),
    [
        ("windows-host", "install", "setup.exe"),
        ("linux", "install", "app.deb"),
        ("windows", "control", "setup.exe"),
        ("windows", "install", None),
    ],
)
def test_test_sign_only_on_a_disposable_windows_vm(
    monkeypatch, target, mode, installer
):
    # --test-sign makes the machine trust a new root; only the throwaway VM may.
    monkeypatch.setattr(lab, "run_scenario", lambda *a, **k: pytest.fail("ran"))
    args = lab.argparse.Namespace(
        target=target,
        mode=mode,
        gui_repo=None,
        gui_installer=Path(installer) if installer else None,
        test_sign=True,
    )
    with pytest.raises(SystemExit, match="--test-sign"):
        lab.cmd_run(args)


@pytest.mark.skipif(sys.platform == "win32", reason="container builds require Unix")
def test_container_source_archive_includes_about_licences(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    gui = repo / "gui"
    gui.mkdir(parents=True)
    files = {
        "gui/next/src/AboutLicences.svelte": "import '../../../LICENSE?raw'; import '../../../NOTICE?raw';",
        "gui/LICENSE": "Desktop licence",
        "daemon/go.mod": "module example.test/daemon",
        "LICENSE": "Root licence",
        "NOTICE": "Root notices",
        "src/wgsextract_cli/policy/example.json": "{}",
        "unrelated.txt": "Not a build input",
    }
    for name, content in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    monkeypatch.setattr(gui_build, "mark_used", lambda *a: None)
    monkeypatch.setattr(gui_build.windows_vm, "docker", lambda: "docker")
    monkeypatch.setattr(gui_build.apt_cache, "run_with_apt", lambda *a, **k: None)
    gui_build.in_container(gui, tmp_path, "true", "gui", (), use_apt_cache=False)
    with tarfile.open(tmp_path / "src.tar.gz") as archive:
        assert set(archive.getnames()) == set(files) - {"unrelated.txt"}
        for name in ("LICENSE", "NOTICE", "gui/LICENSE"):
            assert archive.extractfile(name).read().decode() == files[name]


@pytest.mark.skipif(sys.platform == "win32", reason="the host target needs Unix")
def test_3104_host_run_takes_back_owner_only_results(tmp_path, monkeypatch) -> None:
    """The scenario's account owns the step journal (mode 0600), so the runner
    couldn't copy or upload the evidence of a passing macOS run."""
    calls: list[list[str]] = []

    def run(command, **_kwargs):
        calls.append([str(part) for part in command])
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(lab.subprocess, "run", run)
    results = tmp_path / "results"

    lab.HostMachine("lab", results, tmp_path / "guest").destroy()

    owner = f"{os.getuid()}:{os.getgid()}"
    assert calls[0] == ["sudo", "chown", "-R", owner, str(results)]
    assert len(calls) > 1


def test_app_source_null_repository_is_rejected(monkeypatch):
    monkeypatch.setattr(
        app_source, "github_json", lambda endpoint: {"head_repository": None}
    )
    with pytest.raises(ValueError, match="successful first-party"):
        app_source.resolve_revision("WGSExtract/wgsextract-cli", "123", "", "a" * 40)


@pytest.mark.skipif(os.name == "nt", reason="hdiutil requires macOS")
def test_3155_failed_dmg_attach_removes_mountpoint(tmp_path, monkeypatch):
    if sys.platform != "darwin":
        pytest.skip("real hdiutil attach failure requires macOS")
    dmg = tmp_path / "corrupt.dmg"
    dmg.write_bytes(b"not a disk image")
    serve = tmp_path / "serve"
    serve.mkdir()
    mount = tmp_path / "mount"
    mount.mkdir()
    monkeypatch.setattr(gui_build.tempfile, "mkdtemp", lambda **kwargs: str(mount))
    with pytest.raises(subprocess.CalledProcessError):
        gui_build.build_gui_artifacts(tmp_path, dmg, serve)
    assert not mount.exists()


@pytest.mark.skipif(os.name == "nt", reason="container source uses POSIX symlinks")
def test_3155_container_keeps_dangling_symlink(tmp_path, monkeypatch):
    gui = tmp_path / "gui"
    gui.mkdir()
    (gui / "alias").symlink_to("generated")
    subprocess.run(["git", "init", "-q", str(gui)], check=True)
    subprocess.run(["git", "-C", str(gui), "add", "."], check=True)
    monkeypatch.setattr(gui_build, "mark_used", lambda *a: None)
    monkeypatch.setattr(gui_build.windows_vm, "docker", lambda: "docker")
    monkeypatch.setattr(gui_build.apt_cache, "run_with_apt", lambda *a, **k: None)
    gui_build.in_container(gui, tmp_path, "true", "gui", (), use_apt_cache=False)
    with tarfile.open(tmp_path / "src.tar.gz") as archive:
        assert archive.getmember("alias").issym()
