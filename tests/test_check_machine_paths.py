from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.check_machine_paths import (
    ALLOWLIST,
    ROOT,
    find_machine_references,
    machine_references,
    main,
)

CI_POLICY = True
REPOSITORY_GUARD = True
FIXTURE_HOME = "/" + "home/fixture"


def test_machine_path_allowlist_matches_current_tracked_text() -> None:
    assert main() == 0


def test_machine_references_detect_home_paths_and_private_hostnames() -> None:
    source = (
        "/home/fixture/file\nfile:///Users/fixture/file\n"
        r'"C:\\Users\\Fixture Account\\file"'
        "\n"
        '"d:/users/fixture/file"\n'
        '"https://fixture-host.local:9090"\n'
        "server.lan\n"
        "ssh builder@fixture-host\n"
        '"fixture-host.tail1234.ts.net."\n'
        r'"\\fixture-nas\share\file"'
    )
    assert list(machine_references(source)) == [
        (1, "/home/fixture"),
        (2, "/Users/fixture"),
        (3, "c:/users/fixture account"),
        (4, "d:/users/fixture"),
        (5, "fixture-host.local"),
        (6, "server.lan"),
        (7, "fixture-host"),
        (8, "fixture-host.tail1234.ts.net"),
        (9, "fixture-nas"),
    ]


def test_machine_references_detect_dotted_unc_hosts() -> None:
    # Assemble fixture hostnames so the tracked-text guard doesn't flag the test itself.
    server = "fixture-nas"
    local = f"{server}.local"
    tailnet = f"{server}.tail1234.ts.net"
    fqdn = f"{server}.example.org"
    source = (
        rf'"\\{local}\share\file"'
        "\n"
        rf'"\\\\{tailnet}\\share\\file"'
        "\n"
        rf'"\\{fqdn}\share\file"'
    )
    assert list(machine_references(source)) == [(1, local), (2, tailnet), (3, fqdn)]


def test_machine_references_detect_shell_remotes_and_alternate_home_layouts() -> None:
    source = (
        "ssh fixture-host.local\n"
        "rsync out/ fixture-host.local:/data\n"
        "scp f fixture-host:/tmp\n"
        "run: ssh fixture-host\n"
        "$ ssh builder@fixture-host.local\n"
        "/mnt/c/Users/fixture/Documents\n"
        "/var/home/fixture/documents\n"
        "https://u:pw@fixture-host:8000/path"
    )
    assert list(machine_references(source)) == [
        (1, "fixture-host.local"),
        (2, "fixture-host.local"),
        (3, "fixture-host"),
        (4, "fixture-host"),
        (5, "fixture-host.local"),
        (6, "/mnt/c/Users/fixture"),
        (7, "/var/home/fixture"),
        (8, "fixture-host"),
    ]


def test_machine_references_detect_home_relative_shell_remotes() -> None:
    host = "fixture-host"
    source = (
        f"scp {host}:reports/ out/\n"
        f"rsync out/ builder@{host}:data\n"
        f"rsync out/ builder@{host}:~/data\n"
        f"scp out/ 'builder@{host}:../reports/'\n"
    )
    assert list(machine_references(source)) == [
        (line, "fixture-host") for line in range(1, 5)
    ]


def test_machine_references_skip_ssh_options_before_destination() -> None:
    local = "fixture-host" + ".local"
    source = (
        "ssh -p 2222 fixture-host\n"
        "ssh -o X=y builder@fixture-host\n"
        f"ssh -i key {local}\n"
        'ssh -v -i "key file" -oX=y -p2222 -- fixture-host\n'
        "ssh -voparity=value fixture-host\n"
        "ssh -i key-without-destination\n"
    )
    assert list(machine_references(source)) == [
        (1, "fixture-host"),
        (2, "fixture-host"),
        (3, local),
        (4, "fixture-host"),
        (5, "fixture-host"),
    ]


def test_machine_references_ignore_relative_paths_and_non_machine_hosts() -> None:
    assert not list(
        machine_references(
            "https://example.org/home/page ./home/fixture ~/home/files "
            "out/home/generated /home/<user> $HOME/refs https://localhost:8000 "
            "row.local && published/ui.viewer.local my-action@v3 "
            "https://u:pw@host.org/path https://test-user:pw@host.org/path "
            "https://x/path http://host:8000 https://mock/path "
            "https://example.org/var/home/fixture ./mnt/c/Users/fixture\n"
            "rsync rsync://example.org/path out/\n"
            r"scp C:\temp D:reports e:/scripts out/"
        )
    )


def test_machine_references_ignore_public_urls_with_userinfo() -> None:
    source = (
        "https://alice:password@example.org/data\n"
        "https://test-user:pw@example.org:8443/data\n"
        "https://alice@example.org/data"
    )
    assert not list(machine_references(source))


def test_machine_path_exceptions_are_file_and_occurrence_specific(
    tmp_path: Path,
) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    example = tmp_path / "example with spaces.md"
    other = tmp_path / "other.txt"
    binary = tmp_path / "binary.dat"
    sample = "/home/fixture/reads\n"
    example.write_text(sample, encoding="utf-8")
    other.write_text(sample, encoding="utf-16")
    binary.write_bytes(b"\0" + sample.encode("utf-8"))
    (tmp_path / "local.txt").write_text(sample, encoding="utf-8")
    subprocess.run(
        ["git", "add", example.name, other.name, binary.name], cwd=tmp_path, check=True
    )
    allowlist = {example.name: {"/home/fixture": 1}}
    assert find_machine_references(tmp_path, allowlist) == [
        "other.txt:1: machine-specific path or host: /home/fixture",
    ]
    example.write_text(sample * 2, encoding="utf-8")
    assert find_machine_references(tmp_path, allowlist) == [
        "example with spaces.md:2: machine-specific path or host: /home/fixture",
        "other.txt:1: machine-specific path or host: /home/fixture",
    ]


def test_stale_machine_path_allowances_must_shrink_or_disappear(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "example.md").write_text("/home/fixture/file\n", encoding="utf-8")
    subprocess.run(["git", "add", "example.md"], cwd=tmp_path, check=True)
    allowlist = {
        "example.md": {"/home/fixture": 2},
        "deleted.md": {"/Users/fixture": 1},
    }
    assert find_machine_references(tmp_path, allowlist) == [
        "example.md: stale allowance for /home/fixture: 1 sites (allowed 2); lower to 1",
        "deleted.md: stale allowance for /Users/fixture: 0 sites (allowed 1); remove the entry",
    ]


@pytest.fixture
def checker_repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    script = Path("scripts/check_machine_paths.py")
    (tmp_path / script).parent.mkdir()
    shutil.copyfile(ROOT / script, tmp_path / script)
    (tmp_path / ALLOWLIST).write_text("{}", encoding="utf-8")
    return tmp_path


def _run_checker(root: Path, *paths: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "scripts/check_machine_paths.py", "--changed", "--", *paths],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "control", ["scripts/check_machine_paths.py", ALLOWLIST.as_posix()]
)
def test_changed_scan_falls_back_to_all_files_when_rules_change(
    checker_repo: Path, control: str
) -> None:
    (checker_repo / "unchanged.txt").write_text(
        f"{FIXTURE_HOME}/file\n", encoding="utf-8"
    )
    (checker_repo / "-changed file.txt").write_text("portable/path\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=checker_repo, check=True)

    assert _run_checker(checker_repo, "-changed file.txt").returncode == 0
    result = _run_checker(checker_repo, control)
    assert result.returncode == 1
    assert (
        f"unchanged.txt:1: machine-specific path or host: {FIXTURE_HOME}"
        in result.stdout
    )


def test_changed_scan_detects_a_violation_and_stale_allowance_on_rename(
    checker_repo: Path,
) -> None:
    old = checker_repo / "old.txt"
    old.write_text(f"{FIXTURE_HOME}/file\n", encoding="utf-8")
    (checker_repo / ALLOWLIST).write_text(
        json.dumps({old.name: {FIXTURE_HOME: 1}}), encoding="utf-8"
    )
    subprocess.run(["git", "add", "."], cwd=checker_repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=unused-hooks",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--no-gpg-sign",
            "-qm",
            "Initial files",
        ],
        cwd=checker_repo,
        check=True,
    )
    new = "new name.txt"
    subprocess.run(["git", "mv", old.name, new], cwd=checker_repo, check=True)
    # A file recreated in the worktree after staging its removal is not tracked.
    old.write_text(f"{FIXTURE_HOME}/file\n", encoding="utf-8")

    result = _run_checker(checker_repo, new)
    assert result.returncode == 1
    assert f"{new}:1: machine-specific path or host: {FIXTURE_HOME}" in result.stdout
    assert f"old.txt: stale allowance for {FIXTURE_HOME}" in result.stdout


def test_remote_arguments_end_at_unquoted_shell_separator():
    from scripts.check_machine_paths import _host_references

    assert list(_host_references("rsync a out/; echo note:done")) == []
    assert list(_host_references("rsync $(ls | head -1) out/; echo note:done")) == []
    assert list(
        _host_references('rsync "privatebox:dir;name" out/; echo note:done')
    ) == ["privatebox"]


@pytest.mark.parametrize(
    "command",
    [
        "rsync a out/; rsync b {host}:dir",
        "rsync a out/ && scp out/x {host}:dir",
        "scp <bundle> {host}:dir",
        "rsync -a 2>/dev/null src {host}:dir",
        "rsync a out/; sudo rsync b {host}:dir",
        "rsync a out/ && (scp b {host}:dir)",
        "rsync -a $(ls | head -1) {host}:dir",
        "rsync -a $(printf '%s' \"$(ls | head -1)\") {host}:dir",
        "rsync -a $(printf ')'; ls | head -1) {host}:dir",
    ],
)
def test_remote_paths_after_separators_and_redirections(command):
    from scripts.check_machine_paths import _host_references

    assert list(_host_references(command.format(host="privatebox"))) == ["privatebox"]
