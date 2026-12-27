"""Offline Git and Pixi fixtures for certification tests."""

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts import ci_certify, ci_certify_macos
from scripts.ci_certifications import MACOS_CERTIFIER_INPUTS, MACOS_TEST_INPUTS


def mark_environments_present(repo: Path, *names: str) -> None:
    with (repo / ".git/info/exclude").open("a", encoding="utf-8") as exclude:
        exclude.write("\n.pixi/\n")
    for name in names:
        marker = repo / ".pixi/envs" / name / "conda-meta/pixi"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()


def build_tree(changed: str = "") -> dict[str, Any]:
    paths = (
        *MACOS_CERTIFIER_INPUTS,
        *MACOS_TEST_INPUTS,
        ".github/workflows/verify-macos-build.yml",
        ".github/workflows/glimpse2.yml",
        ".github/workflows/mimalloc.yml",
    )
    return {
        "truncated": False,
        "tree": [
            {
                "path": path,
                "type": "tree" if path == ".github/actions" else "blob",
                "sha": ("a" if path == changed else "b") * 40,
            }
            for path in paths
        ],
    }


class ReleaseCheckout:
    repository = "owner/repo"
    tag = "v1.2.3"

    def __init__(self, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.path = path
        self.statuses: list[dict[str, str]] = []
        self.events: list[str] = []
        self.git("init", "-q")
        (path / ".gitignore").write_text(".pixi/\nout/\n", encoding="utf-8")
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "Previous release")
        self.git("commit", "--allow-empty", "-qm", "Release candidate")
        self.sha = self.git("rev-parse", "HEAD")
        self.git("tag", "-am", "Release", self.tag)
        self.remote = path / ".git" / "upstream.git"
        self.git("clone", "-q", "--bare", ".", str(self.remote))
        monkeypatch.chdir(path)
        monkeypatch.setattr("platform.system", lambda: "Darwin")
        monkeypatch.setattr("platform.machine", lambda: "arm64")
        monkeypatch.setattr(ci_certify, "certification_repository", self.repo)
        monkeypatch.setattr(ci_certify, "gh_api", self.api)
        monkeypatch.setattr(
            ci_certify_macos, "certify_macos_build_gates", lambda *_: True
        )
        run = subprocess.run
        which = shutil.which
        monkeypatch.setattr(
            shutil,
            "which",
            lambda name, *a, **kw: (
                name if name in {"bash", "pwsh"} else which(name, *a, **kw)
            ),
        )

        def run_fixture_command(
            command: list[str], **kwargs: Any
        ) -> subprocess.CompletedProcess[Any]:
            if command[0] == "bash" and command[-1] == 'printf %s "$OSTYPE"':
                kwargs["stdout"].write(b"msys")
                return subprocess.CompletedProcess(command, 0)
            if command[0] == "pwsh":
                kwargs["stdout"].write(b"7.6.11")
                return subprocess.CompletedProcess(command, 0)
            if command[0] == "pixi" and "go" in command and "list" in command:
                # This dependency-free release fixture has no daemon modules.
                return subprocess.CompletedProcess(command, 0)
            if command == ["bash", "scripts/test_install_sh.sh"]:
                # The simulated macOS runner must not depend on the host's Bash.
                return subprocess.CompletedProcess(command, 0)
            if command[:2] != ["gh", "api"]:
                return run(command, **kwargs)
            assert command[2] == f"repos/{self.repository}/statuses/{self.sha}"
            status = dict(option.split("=", 1) for option in command[4::2])
            self.statuses.append(status)
            self.events.append(status["state"])
            return subprocess.CompletedProcess(command, 0)

        monkeypatch.setattr(subprocess, "run", run_fixture_command)
        monkeypatch.setattr(sys, "argv", ["ci_certify.py", "--release-tag", self.tag])

    def git(self, *args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "user.name=CI", "-c", "user.email=ci@example.invalid", *args],
            cwd=self.path,
            text=True,
            encoding="utf-8",
        ).strip()

    def repo(self) -> str:
        return self.repository

    def api(self, endpoint: str) -> dict[str, Any]:
        if endpoint == "user":
            return {"login": "certifier"}
        prefix = f"repos/{self.repository}"
        if endpoint == f"{prefix}/collaborators/certifier/permission":
            return {"permission": "write"}
        if endpoint == f"{prefix}/git/ref/tags/{self.tag}":
            self.events.append(
                "tag after smoke"
                if (self.path / "out/smoke-finished").is_file()
                else "tag"
            )
            ref = f"refs/tags/{self.tag}"
        else:
            assert endpoint.startswith(f"{prefix}/git/tags/")
            ref = endpoint.rsplit("/", 1)[-1] + "^{}"
        sha = self.git("--git-dir", str(self.remote), "rev-parse", ref)
        kind = self.git("--git-dir", str(self.remote), "cat-file", "-t", sha)
        return {"object": {"sha": sha, "type": kind}}

    def prepare_commands(self, outcome: str) -> None:
        # A dependency-free Pixi project runs the real command loop without release data.
        args = f"{json.dumps(Path(sys.executable).as_posix())} release_suite.py"
        (self.path / "pixi.toml").write_text(
            "[workspace]\nname = 'release-cert-test'\nchannels = []\n"
            "platforms = ['linux-64', 'linux-aarch64', 'osx-64', 'osx-arm64', 'win-64']\n"
            "[environments]\ndev = []\nvep-rs = []\nfastvep = []\ndelly = []\nimputation = []\n"
            "[tasks]\npython = 'echo fixture checks'\nbash = 'echo fixture tools'\n"
            f"pytest = {json.dumps(args)}\n"
            "package-smoke = 'echo fixture package'\nwgsextract = 'echo fixture benchmark'\n",
            encoding="utf-8",
        )
        (self.path / "release_suite.py").write_text(
            "from pathlib import Path\nimport subprocess\nimport sys\n"
            "report = next((arg.split('=', 1)[1] for arg in sys.argv "
            "if arg.startswith('--junitxml=')), None)\n"
            "if 'tests/test_smoke_real_full.py' not in sys.argv:\n"
            "    if report:\n"
            "        Path(report).write_text('<testsuite><testcase/></testsuite>')\n"
            "    sys.exit(0)\n"
            "Path('out/smoke-finished').touch()\n"
            f"outcome = {outcome!r}\n"
            "if outcome == 'tag moved':\n"
            "    subprocess.run(['git', '--git-dir=.git/upstream.git', 'update-ref', "
            f"'refs/tags/{self.tag}', 'HEAD^'], check=True)\n"
            "assert report is not None\n"
            "failure = '<failure/>' if outcome == 'command failed' else ''\n"
            "Path(report).write_text(f'<testsuite><testcase>{failure}</testcase></testsuite>')\n"
            "sys.exit(bool(failure))\n",
            encoding="utf-8",
        )
        environments = ("default", "dev", "vep-rs", "fastvep", "delly", "imputation")
        subprocess.run(["pixi", "lock"], check=True)
        # With no packages to install, seed only the installed-environment markers.
        for name in environments:
            metadata = self.path / ".pixi" / "envs" / name / "conda-meta"
            metadata.mkdir(parents=True)
            (metadata / "pixi").touch()
        self.git("add", ".")
        self.git("commit", "-qm", "Add offline release tasks")
        self.sha = self.git("rev-parse", "HEAD")
        self.git("tag", "-fam", "Release", self.tag)
        self.git("push", "-qf", str(self.remote), "HEAD", f"refs/tags/{self.tag}")
