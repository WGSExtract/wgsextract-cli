"""Regression tests for workspace Pixi lockfile resolution and tool environments."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from packaging.version import Version

from scripts.ci_certify import platform_commands, required_environments
from wgsextract_cli.core.tool_catalog import PIXI_TOOL_ENVS

ROOT = Path(__file__).resolve().parents[1]
LOCKFILE = ROOT / "pixi.lock"


LockEnvironments = dict[str, dict[str, list[dict[str, str]]]]


@pytest.fixture(scope="module")
def lock_data() -> dict[str, Any]:
    """Parse the committed lockfile once; these contract checks only read it."""
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    with LOCKFILE.open("rb") as stream:
        data: dict[str, Any] = yaml.load(stream, Loader=loader)
    return data


@pytest.fixture(scope="module")
def lock_environments(lock_data: dict[str, Any]) -> LockEnvironments:
    return {
        env: spec["packages"]
        for env, spec in lock_data["environments"].items()
        if isinstance(spec, dict) and isinstance(spec.get("packages"), dict)
    }


@pytest.mark.parametrize("env", ["default", "ci-policy"])
@pytest.mark.parametrize(
    "platform", ["osx-arm64", "osx-64", "linux-64", "linux-aarch64", "win-64"]
)
def test_3296_editable_build_uses_locked_environment(
    env: str,
    platform: str,
    lock_data: dict[str, Any],
    lock_environments: LockEnvironments,
) -> None:
    """The local editable build must not resolve a separate unlocked backend."""
    manifest = tomllib.loads((ROOT / "pixi.toml").read_text(encoding="utf-8"))
    environment = manifest["environments"][env]
    feature_tables = [manifest["feature"][name] for name in environment["features"]]
    if not environment.get("no-default-feature", False):
        feature_tables.append(manifest)
    option_tables = [manifest["workspace"], *feature_tables]
    non_isolated: set[str] = set()
    for table in option_tables:
        packages = table.get("pypi-options", {}).get("no-build-isolation", [])
        assert isinstance(packages, list), "Disable isolation per package, not globally"
        non_isolated.update(packages)
    assert "wgsextract-cli" in non_isolated, f"{env} leaves the editable build isolated"

    records = {
        record.get("conda", record.get("pypi")): record
        for record in lock_data["packages"]
    }
    selected = {}
    for entry in lock_environments[env][platform]:
        url = entry.get("conda", entry.get("pypi", ""))
        record = records[url]
        name = (
            url.rsplit("/", 1)[-1].rsplit("-", 2)[0]
            if "conda" in entry
            else record["name"]
        )
        selected[name.replace("_", "-")] = record

    # Include Hatchling's transitive backend requirements and PEP 660 helper,
    # not just the project's declared build-system requirements.
    build_requirements = {
        "hatchling",
        "editables",
        "packaging",
        "pathspec",
        "pluggy",
        "tomlkit",
        "trove-classifiers",
        "platformdirs",
        "psutil",
        "pyliftover",
        "tomli-w",
    }
    assert build_requirements <= selected.keys(), (
        f"Incomplete build closure: {env}/{platform}"
    )
    for name in build_requirements:
        assert re.fullmatch(r"[0-9a-f]{64}", selected[name].get("sha256", "")), name


def _conda_versions(entries: list[dict[str, str]]) -> dict[str, tuple[str, str]]:
    """Map conda package name -> (version, build) for one environment/platform."""
    result: dict[str, tuple[str, str]] = {}
    for entry in entries:
        url = entry.get("conda")
        if not isinstance(url, str):
            continue
        filename = url.rsplit("/", 1)[-1]
        for suffix in (".conda", ".tar.bz2"):
            if filename.endswith(suffix):
                parts = filename.removesuffix(suffix).rsplit("-", 2)
                if len(parts) == 3:
                    result[parts[0]] = (parts[1], parts[2])
                break
    return result


@pytest.mark.parametrize(
    ("env", "platform"),
    [
        ("default", "linux-64"),
        ("default", "linux-aarch64"),
        ("dev", "linux-64"),
        ("dev", "linux-aarch64"),
        ("mcp", "linux-64"),
        ("mcp", "linux-aarch64"),
        ("pacbio", "linux-64"),
        ("pacbio", "linux-aarch64"),
        ("parquet", "linux-64"),
        ("parquet", "linux-aarch64"),
    ],
)
def test_2763_linux_bio_environments_lock_htslib_125_and_exclude_delly(
    env: str, platform: str, lock_environments: LockEnvironments
) -> None:
    """Linux caller environments must lock htslib/samtools >= 1.25 and keep Delly isolated."""
    environments = lock_environments
    packages = _conda_versions(environments[env][platform])

    assert Version(packages["htslib"][0]) >= Version("1.25")
    assert Version(packages["samtools"][0]) >= Version("1.25")
    bcftools_version, bcftools_build = packages["bcftools"]
    assert Version(bcftools_version) >= Version("1.25")
    if Version(bcftools_version) == Version("1.25"):
        assert not bcftools_build.endswith("_0")
    assert "delly" not in packages


def test_2763_linux_pharmcat_locks_htslib_125(
    lock_environments: LockEnvironments,
) -> None:
    """Linux PharmCAT environment must lock htslib >= 1.25 and non-1.24 bcftools."""
    environments = lock_environments
    packages = _conda_versions(environments["pharmcat"]["linux-64"])

    assert Version(packages["htslib"][0]) >= Version("1.25")
    bcftools_version, bcftools_build = packages["bcftools"]
    assert Version(bcftools_version) >= Version("1.25")
    if Version(bcftools_version) == Version("1.25"):
        assert not bcftools_build.endswith("_0")


def test_2763_delly_environment_is_isolated_across_unix_platforms(
    lock_environments: LockEnvironments,
) -> None:
    """Delly resolves from its own Pixi environment on Linux and macOS alike."""
    environments = lock_environments
    delly_platforms = environments["delly"]
    assert set(delly_platforms) == {
        "linux-64",
        "linux-aarch64",
        "osx-64",
        "osx-arm64",
    }
    for platform, entries in delly_platforms.items():
        packages = _conda_versions(entries)
        assert "delly" in packages, f"delly missing from delly:{platform}"
        assert Version(packages["delly"][0]) >= Version("2.7")

    assert PIXI_TOOL_ENVS["delly"] == "delly"
    for host in ("linux-x64", "linux-arm64", "macos-arm64", "macos-x64"):
        assert "delly" in required_environments(
            host, host, True, ["tests/test_structural.py"]
        )
        commands = platform_commands(host, ["tests/test_structural.py"], False)
        assert any("'delly'" in part for cmd in commands for part in cmd)


def test_cnvpytor_and_spectre_environments_are_locked_across_unix_platforms(
    lock_environments: LockEnvironments,
) -> None:
    """CNVpytor and Spectre resolve in isolated Pixi envs across Linux and macOS."""
    unix_platforms = {"linux-64", "linux-aarch64", "osx-64", "osx-arm64"}
    assert set(lock_environments["cnvpytor"]) == unix_platforms
    assert set(lock_environments["spectre"]) == unix_platforms
    for platform in unix_platforms:
        cnvpytor_pkgs = _conda_versions(lock_environments["cnvpytor"][platform])
        assert "cnvpytor" in cnvpytor_pkgs
        spectre_pkgs = _conda_versions(lock_environments["spectre"][platform])
        assert "mosdepth" in spectre_pkgs
        assert any(
            isinstance(entry.get("pypi"), str) and "spectre_cnv" in entry["pypi"]
            for entry in lock_environments["spectre"][platform]
        )
    assert PIXI_TOOL_ENVS["cnvpytor"] == "cnvpytor"
    assert PIXI_TOOL_ENVS["spectre"] == "spectre"
    assert PIXI_TOOL_ENVS["mosdepth"] == "spectre"


def test_2967_verifybamid2_apple_silicon_has_its_openmp_runtime(
    lock_environments: LockEnvironments,
) -> None:
    packages = _conda_versions(lock_environments["verifybamid2"]["osx-arm64"])
    assert "verifybamid2" in packages
    assert "llvm-openmp" in packages
    assert Version("23.1.7") <= Version(packages["llvm-openmp"][0]) < Version("24")


@pytest.mark.parametrize("env", ["pharmcat", "cyrius", "pacbio"])
def test_2966_linux_arm_optional_environments_match_x64_tool_versions(
    env: str, lock_environments: LockEnvironments
) -> None:
    arm = lock_environments[env]["linux-aarch64"]
    x64 = lock_environments[env]["linux-64"]
    arm_conda = _conda_versions(arm)
    x64_conda = _conda_versions(x64)
    if env == "pharmcat":
        for package in ("python", "openjdk", "bcftools", "htslib"):
            assert arm_conda[package][0] == x64_conda[package][0]
    elif env == "cyrius":
        cyrius = [entry for entry in arm if "cyrius-1.1.1-" in entry.get("pypi", "")]
        assert len(cyrius) == 1
        assert cyrius[0] in x64
        assert any("pysam-0.24.1-" in entry.get("pypi", "") for entry in arm)
    else:
        assert arm_conda["sniffles"][0] == x64_conda["sniffles"][0] == "2.8.1"
        assert arm_conda["psutil"][0] == x64_conda["psutil"][0] == "7.2.2"
        assert "pbmm2" not in arm_conda
        assert "pbsv" not in arm_conda
