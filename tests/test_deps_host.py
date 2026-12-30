"""`tools list`'s account of the computer it runs on, for the desktop app's
Tools page: the OS and CPU named as people say them, why a tool can't be had
here, and the computer's memory and disks."""

import json
import os
import platform
import subprocess
import sys

import pytest

from tests.fakes.pixi import FakePixi
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from wgsextract_cli.core import windows_arm64
from wgsextract_cli.core.tool_catalog import (
    HOST_ONLY_TOOLS,
    PLATFORM_ONLY_TOOLS,
    UNAVAILABLE_WHY,
    host_is_arm64,
    host_label,
    platform_unavailable_tools,
)
from wgsextract_cli.main import main


@pytest.fixture(autouse=True)
def _x64_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # Windows ARM64 hosts accept only qualified native tools, not batch files.
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0x8664)


@pytest.fixture
def host(fake_pixi, monkeypatch):
    """The CLI in the default environment, which has none of the tools."""
    prefix = fake_pixi.env("default")
    monkeypatch.setenv("PIXI_ENVIRONMENT_NAME", "default")
    monkeypatch.setattr(sys, "prefix", str(prefix))
    return fake_pixi.host_bin


def _json(capsys, *argv: str) -> tuple[int, dict]:
    capsys.readouterr()
    try:
        main(["--json", *argv])
        code = 0
    except SystemExit as exit_:
        code = int(exit_.code or 0)
    return code, json.loads(capsys.readouterr().out)


def _row(document: dict, tool: str) -> dict:
    return next(row for row in document["details"]["tools"] if row["name"] == tool)


def test_list_describes_the_computer(host, capsys):
    """The Tools page shows the computer the CLI runs on."""
    _, document = _json(capsys, "tools", "list")

    computer = document["details"]["host"]
    assert computer["architecture"] in {"x64", "ARM64"}
    assert computer["os"] and "win32" not in computer["os"]
    assert computer["cpu_threads"] >= 1
    assert 0 < computer["memory_available"] <= computer["memory_total"]
    assert computer["disks"]
    assert "workspace" in [p for disk in computer["disks"] for p in disk["used_for"]]
    assert all(0 <= disk["free"] <= disk["total"] for disk in computer["disks"])


def test_list_reports_the_disks_holding_the_genome_libraries(host, capsys, tmp_path):
    """Reference genomes and My Genomes can sit on their own drive."""
    cfg = tmp_path / "config.toml"
    genomes = (tmp_path / "g").as_posix()
    cfg.write_text(f'reference_genome_library = "{genomes}"\n', encoding="utf-8")
    _, document = _json(capsys, "--config", str(cfg), "tools", "list")

    disks = document["details"]["host"]["disks"]
    places = [p for disk in disks for p in disk["used_for"]]
    assert "reference genomes" in places
    assert "My Genomes" in places


def test_list_still_lists_tools_when_the_computer_wont_describe_itself(
    host, capsys, monkeypatch
):
    import psutil

    def refuse():
        raise psutil.AccessDenied()

    monkeypatch.setattr(psutil, "virtual_memory", refuse)
    code, document = _json(capsys, "tools", "list")

    assert code == 0
    assert document["details"]["host"] == {}
    assert document["details"]["tools"]


def test_list_marks_tools_this_platform_cannot_have(host, fake_pixi, capsys):
    """A tool not built for this OS, or whose environment's lockfile lacks it
    here (PacBio ships pbmm2 for Linux only), is "unavailable", with why."""
    fake_pixi.env("pacbio", locked=("sniffles",), installed=False)

    _, document = _json(capsys, "tools", "list")

    pbmm2 = _row(document, "pbmm2")
    assert pbmm2["status"] == "unavailable" and not pbmm2["can_install"]
    assert pbmm2["note"] == (
        f"pbmm2 isn't available on {host_label()}: "
        "PacBio publishes it on Bioconda for Linux x64 only."
    )
    for tool in platform_unavailable_tools():
        row = _row(document, tool)
        assert row["status"] == "unavailable" and not row["can_install"], tool
        assert row["note"].startswith(f"{tool} isn't available on {host_label()}: ")


def test_every_platform_limited_tool_says_why():
    """The Tools page explains "not available" with the reason, not just the
    platform, so every tool some computer can't have needs one."""
    limited = {
        tool
        for tool, platforms in PLATFORM_ONLY_TOOLS.items()
        if set(platforms) != {"linux", "darwin", "win32"}
    } | set(HOST_ONLY_TOOLS)
    assert limited <= set(UNAVAILABLE_WHY)


@pytest.mark.parametrize(
    ("system", "machine", "label"),
    [
        ("win32", "AMD64", "Windows"),
        ("win32", "ARM64", "Windows ARM64"),
        ("darwin", "arm64", "macOS on Apple silicon"),
        ("darwin", "x86_64", "macOS on Intel"),
        ("linux", "x86_64", "Linux x64"),
        ("linux", "aarch64", "Linux ARM64"),
    ],
)
def test_host_label_names_the_computer_as_people_do(
    monkeypatch, system, machine, label
):
    """WGS Extract is 64-bit only, so Windows is never "win32". The computer's
    own CPU counts, so emulated x64 Python on ARM64 still says ARM64."""
    arm = machine.lower() in {"arm64", "aarch64"}
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(
        windows_arm64, "windows_native_machine", lambda: 0xAA64 if arm else 0x8664
    )
    # macOS asks sysctl for the CPU: x86-64 Python under Rosetta reports x86_64.
    monkeypatch.setattr(
        "wgsextract_cli.core.native_host.run_captured",
        lambda args, **_: subprocess.CompletedProcess(args, 0, "1\n" if arm else "0\n"),
    )
    if system == "linux":
        monkeypatch.setattr(platform, "machine", lambda: machine)
    host_is_arm64.cache_clear()
    assert host_label() == label
    host_is_arm64.cache_clear()


def test_list_includes_wgsextract_cli_first_as_mandatory(host, capsys):
    """WGSExtract-cli appears as the first mandatory tool with its version."""
    from wgsextract_cli import __version__

    code, document = _json(capsys, "tools", "list")

    assert code == 0
    first = document["details"]["tools"][0]
    assert first["name"] == "WGSExtract-cli"
    assert first["group"] == "mandatory"
    assert first["status"] == "installed"
    assert first["version"] == f"wgsextract {__version__}"
    assert not first["can_install"] and not first["can_uninstall"]


def test_deps_list_reports_offline_download_sizes_from_pixi_lock_and_catalog(
    tmp_path, monkeypatch
):
    from wgsextract_cli.core import (
        managed_binaries,
        optional_tools,
        pixi_tools,
        runtime,
    )
    from wgsextract_cli.core.pixi_lock import (
        locked_environment_download_bytes,
        read_locked_environment_sizes,
    )

    non_v7 = tmp_path / "old.lock"
    non_v7.write_text("# comment\nversion: 6\nenvironments: {}\n", encoding="utf-8")
    assert read_locked_environment_sizes(non_v7) == {}

    default_entries = "".join(
        f"      {plat}:\n"
        f"      - conda: https://example.org/a-1.0-0.conda\n"
        f"      - pypi: https://example.org/b-1.0.whl\n"
        for plat in ("osx-arm64", "osx-64", "linux-64", "linux-aarch64", "win-64")
    )
    lock = tmp_path / "pixi.lock"
    lock.write_text(
        "# Pixi lockfile with leading comment\n"
        "version: 7\n"
        "environments:\n"
        "  default:\n"
        "    packages:\n"
        f"{default_entries}"
        "  deepvariant:\n"
        "    packages:\n"
        "      linux-64-cuda:\n"
        "      - conda: https://example.org/dv-1.0-0.conda\n"
        "packages:\n"
        "- conda: https://example.org/a-1.0-0.conda\n"
        "  size: 100000000\n"
        "- pypi: https://example.org/b-1.0.whl\n"
        "  size: 250000000\n"
        "- conda: https://example.org/dv-1.0-0.conda\n"
        "  size: 1500000000\n",
        encoding="utf-8",
    )
    sizes = read_locked_environment_sizes(lock)
    assert sizes[("default", "osx-arm64")] == 350_000_000
    assert sizes[("deepvariant", "linux-64-cuda")] == 1_500_000_000

    monkeypatch.setattr(runtime, "source_checkout_root", lambda: tmp_path)
    pixi_tools.clear_pixi_caches()
    assert locked_environment_download_bytes("deepvariant", "linux-64") == 1_500_000_000
    assert locked_environment_download_bytes("default", "osx-arm64") == 350_000_000

    pixi_samtools = optional_tools.tool_row(
        {
            "name": "samtools",
            "path": "/env/bin/samtools",
            "runtime": "pixi",
            "version": "1.21",
            "alt_env": None,
        },
        "mandatory",
    )
    assert pixi_samtools["download_size"] == "Included"

    native_samtools = optional_tools.tool_row(
        {
            "name": "samtools",
            "path": "/usr/bin/samtools",
            "runtime": "native",
            "version": "1.21",
            "alt_env": None,
        },
        "mandatory",
    )
    assert native_samtools["download_size"] is None

    discvr = optional_tools.tool_row(
        {
            "name": "discvrseq",
            "path": None,
            "runtime": None,
            "version": None,
            "alt_env": None,
        },
        "optional",
    )
    assert discvr["download_size"] == "~419 MB"

    from wgsextract_cli.core import managed_binary_catalog

    monkeypatch.setattr(managed_binaries, "host_platform", lambda: "osx-arm64")
    monkeypatch.setattr(managed_binary_catalog, "host_platform", lambda: "osx-arm64")
    dorado = optional_tools.tool_row(
        {
            "name": "dorado",
            "path": None,
            "runtime": None,
            "version": None,
            "alt_env": None,
        },
        "optional",
    )
    assert dorado["download_size"] and dorado["download_size"].startswith("~")
    host_dorado = optional_tools.tool_row(
        {
            "name": "dorado",
            "path": "/usr/local/bin/dorado",
            "runtime": "native",
            "version": "dorado 2.2.0",
            "alt_env": None,
        },
        "optional",
    )
    assert host_dorado["download_size"] is None
    unavail = optional_tools.unavailable_row("sambamba")
    assert unavail["download_size"] is None
    pixi_tools.clear_pixi_caches()


def test_2682_lockfile_summary_parses_once_for_packages_and_sizes(
    tmp_path, monkeypatch
):
    """Reading both locked packages and environment download sizes parses a
    Pixi v7 lockfile only once for identical bytes, even with a new stamp."""
    import yaml

    from wgsextract_cli.core import pixi_lock

    lock = tmp_path / "pixi.lock"
    lock.write_text(
        "version: 7\n"
        "environments:\n"
        "  gatk:\n"
        "    packages:\n"
        "      linux-64:\n"
        "      - conda: https://example.invalid/noarch/gatk4-4.6.2.0-0.conda\n"
        "packages:\n"
        "- conda: https://example.invalid/noarch/gatk4-4.6.2.0-0.conda\n"
        "  size: 123456789\n",
        encoding="utf-8",
    )
    load_calls = 0
    real_yaml_load = yaml.load

    def counting_yaml_load(stream, *args, **kwargs):
        nonlocal load_calls
        load_calls += 1
        return real_yaml_load(stream, *args, **kwargs)

    monkeypatch.setattr(yaml, "load", counting_yaml_load)
    pixi_lock.clear_lock_caches()
    stamp = pixi_lock.file_stamp(lock)
    assert stamp is not None

    packages = pixi_lock.cached_locked_packages(lock, stamp)
    sizes = pixi_lock.cached_locked_environment_sizes(lock, stamp)

    assert packages[("gatk", "linux-64")] == frozenset({"gatk4"})
    assert sizes[("gatk", "linux-64")] == 123456789
    assert load_calls == 1

    os.utime(lock, ns=(stamp[3], stamp[3] + 2_000_000_000))
    new_stamp = pixi_lock.file_stamp(lock)
    assert new_stamp is not None and new_stamp != stamp
    assert pixi_lock.cached_locked_packages(lock, new_stamp) == packages
    assert pixi_lock.cached_locked_environment_sizes(lock, new_stamp) == sizes
    assert pixi_lock.cached_locked_conda_files(lock, new_stamp)[
        ("gatk", "linux-64")
    ] == {"gatk4-4.6.2.0-0.conda"}
    assert load_calls == 1

    # The caller's stamp is only a hint, not the parsed-content identity.
    lock.write_text(
        lock.read_text(encoding="utf-8").replace("gatk4", "other"), encoding="utf-8"
    )
    assert pixi_lock.cached_locked_packages(lock, stamp)[("gatk", "linux-64")] == {
        "other"
    }
    assert load_calls == 2
    lock.unlink()
    assert pixi_lock.cached_locked_packages(lock, stamp) == {}


@pytest.mark.parametrize(
    ("native_machine", "process_machine", "arm_locked", "expected"),
    [
        (0x8664, "AMD64", True, "~100 MB"),
        (0xAA64, "ARM64", True, "~250 MB"),
        (0xAA64, "AMD64", True, "~250 MB"),
        (0xAA64, "ARM64", False, None),
    ],
)
def test_tools_download_size_uses_native_windows_architecture(
    tmp_path, monkeypatch, native_machine, process_machine, arm_locked, expected
):
    """ARM64 tool rows must not advertise the x64 environment's download size."""
    from wgsextract_cli.core import optional_tools, runtime

    arm_entry = (
        "      win-arm64:\n      - conda: https://example.org/native-1.0-0.conda\n"
        if arm_locked
        else ""
    )
    (tmp_path / "pixi.lock").write_text(
        "version: 7\nenvironments:\n  testenv:\n    packages:\n"
        "      win-64:\n"
        "      - conda: https://example.org/x64-1.0-0.conda\n"
        f"{arm_entry}"
        "packages:\n"
        "- conda: https://example.org/x64-1.0-0.conda\n  size: 100000000\n"
        "- conda: https://example.org/native-1.0-0.conda\n  size: 250000000\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: tmp_path)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(platform, "machine", lambda: process_machine)
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: native_machine)
    assert optional_tools._download_size_for_pixi_env("testenv") == expected


@pytest.mark.parametrize(
    ("tool", "reason"),
    [
        (
            "sambamba",
            "WGS Extract packages it for Linux x64 only; "
            "samtools handles BAM indexing and conversion elsewhere",
        ),
    ],
)
def test_2959_linux_arm64_unavailable_tools_explain_packaged_platforms(
    monkeypatch: pytest.MonkeyPatch, tool: str, reason: str
) -> None:
    from wgsextract_cli.core.optional_tools import unavailable_row

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    host_is_arm64.cache_clear()
    try:
        row = unavailable_row(tool)
        assert row["status"] == "unavailable"
        assert row["can_install"] is False
        assert row["note"] == f"{tool} isn't available on Linux ARM64: {reason}."
    finally:
        host_is_arm64.cache_clear()


def test_3021_native_deepvariant_is_never_offered_for_install_on_linux_arm64(
    fake_pixi: FakePixi, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core.optional_tools import tool_row

    fake_pixi.env("deepvariant", locked=(), installed=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    host_is_arm64.cache_clear()
    try:
        row = tool_row(
            {"name": "wgse-deepvariant", "path": None, "runtime": None}, "optional"
        )
    finally:
        host_is_arm64.cache_clear()
    assert (row["status"], row["can_install"]) == ("missing", False)
    assert "Linux ARM64" in row["note"]


@pytest.mark.parametrize("tool", ["delly", "vep"])
def test_2968_unix_only_pixi_tools_are_unavailable_on_windows(
    fake_pixi, monkeypatch, tool
):
    from wgsextract_cli.core.optional_tools import tool_row

    fake_pixi.env(tool, installed=False)
    fake_pixi.set(
        info_stdout=json.dumps(
            {
                "platform": "win-64",
                "environments_info": [
                    {
                        "name": tool,
                        "platforms": [{"name": "linux-64", "subdir": "linux-64"}],
                    }
                ],
            }
        ),
        list_returncode=1,
    )
    monkeypatch.setattr(sys, "platform", "win32")
    host_is_arm64.cache_clear()
    try:
        row = tool_row({"name": tool, "path": None, "runtime": None}, "optional")
    finally:
        host_is_arm64.cache_clear()
    assert row["status"] == "unavailable"
    assert row["can_install"] is False
    assert row["note"] == (
        f"{tool} isn't available on Windows: Bioconda, its package source, "
        "builds it for Linux and macOS only."
    )
