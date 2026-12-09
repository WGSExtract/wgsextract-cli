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


def test_machine_references_ignore_relative_paths_and_non_machine_hosts() -> None:
    assert not list(
        machine_references(
            "https://example.org/home/page ./home/fixture ~/home/files "
            "out/home/generated /home/<user> $HOME/refs https://localhost:8000 "
            "row.local && published/ui.viewer.local my-action@v3"
        )
    )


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
