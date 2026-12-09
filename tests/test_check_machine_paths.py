from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

from scripts.check_machine_paths import (
    find_machine_references,
    machine_references,
    main,
)

if TYPE_CHECKING:
    from pathlib import Path

CI_POLICY = True
REPOSITORY_GUARD = True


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
