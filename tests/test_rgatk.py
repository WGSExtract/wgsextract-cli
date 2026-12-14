"""Tests for Rust rgatk engine resolution, managed install specs, and GATK integration (#2689)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from wgsextract_cli.commands.vcf import callers
from wgsextract_cli.core import (
    dependencies,
    gatk_engines,
    managed_binaries,
    optional_tools,
    windows_arm64,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.utils import UsageError


def test_2689_rgatk_managed_binary_covers_all_six_platforms() -> None:
    specs = managed_binaries.MANAGED_BINARIES["rgatk"]
    expected = {
        "linux-64",
        "linux-aarch64",
        "osx-arm64",
        "osx-64",
        "win-64",
        "win-arm64",
    }
    assert set(specs) == expected
    for plat, spec in specs.items():
        assert spec.version == "0.1.0"
        assert len(spec.sha256) == 64
        assert spec.large is False
        assert spec.license is None
        assert spec.executable.endswith(
            "rgatk.exe" if plat.startswith("win-") else "rgatk"
        )


def test_2689_parse_gatk_version_handles_rgatk_and_java_gatk() -> None:
    assert gatk_engines.is_rgatk_banner("rgatk 0.1.0\n")
    assert not gatk_engines.is_rgatk_banner(
        "The Genome Analysis Toolkit (GATK) v4.6.2.0"
    )
    assert gatk_engines.parse_gatk_version("rgatk 0.1.0\n") == "rgatk 0.1.0"
    assert (
        gatk_engines.parse_gatk_version(
            "The Genome Analysis Toolkit (GATK) v4.6.2.0\nHTSJDK Version: 4.2.0\n"
        )
        == "4.6.2.0"
    )


def test_2689_resolve_gatk_tool_modes_and_java_pairhmm_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Auto prefers rgatk when installed, else falls back to Java gatk.
    monkeypatch.setattr(
        dependencies,
        "get_tool_path",
        lambda name, **_: "/opt/rgatk" if name == "rgatk" else "/opt/gatk",
    )
    monkeypatch.setitem(settings, "gatk_engine", "auto")
    assert gatk_engines.resolve_gatk_tool() == ("rgatk", True)
    # Java-only PairHMM flags force Java gatk in auto mode and fail in explicit rgatk mode.
    assert gatk_engines.resolve_gatk_tool(require_java_gatk=True) == ("gatk", False)
    monkeypatch.setitem(settings, "gatk_engine", "rgatk")
    with pytest.raises(UsageError, match="rgatk does not use Java PairHMM"):
        gatk_engines.resolve_gatk_tool(require_java_gatk=True)

    # Without rgatk installed, auto falls back to Java gatk (detecting rgatk symlink banner).
    monkeypatch.setattr(
        dependencies,
        "get_tool_path",
        lambda name, **_: "/opt/gatk" if name == "gatk" else None,
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.dependency_checks.get_tool_version",
        lambda tool, **_: "The Genome Analysis Toolkit (GATK) v4.6.2.0",
    )
    monkeypatch.setitem(settings, "gatk_engine", "auto")
    assert gatk_engines.resolve_gatk_tool() == ("gatk", False)

    # User-placed rgatk symlink named `gatk` on PATH is still recognized as rgatk.
    monkeypatch.setattr(
        "wgsextract_cli.core.dependency_checks.get_tool_version",
        lambda tool, **_: "rgatk 0.1.0",
    )
    assert gatk_engines.resolve_gatk_tool() == ("gatk", True)


def test_2689_rgatk_executable_setting_and_thread_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "rgatk"
    fake.write_bytes(b"#!/bin/sh\necho rgatk 0.1.0\n")
    monkeypatch.setitem(settings, "rgatk_executable", str(fake))
    assert dependencies.get_tool_path("rgatk") == str(fake)
    assert gatk_engines.rgatk_thread_args(8, is_rgatk=True) == ["--RGATK_THREADS", "8"]
    assert gatk_engines.rgatk_thread_args(8, is_rgatk=False) == []
    assert gatk_engines.rgatk_thread_args(0, is_rgatk=True) == []


def test_2689_command_tools_uses_rgatk_when_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        dependencies,
        "get_tool_path",
        lambda name, **_: "/opt/rgatk" if name == "rgatk" else None,
    )
    monkeypatch.setitem(settings, "gatk_engine", "auto")
    args = SimpleNamespace(_command="call small", caller="gatk", gpu=False)
    # Pass the real registration optional-tool list containing "gatk" to prove
    # _chosen() does not leave both "gatk" and "rgatk" in the required list.
    tools = optional_tools.command_tools(
        "call small",
        args,
        ("samtools", "tabix"),
        ("bcftools", "freebayes", "gatk", "run_deepvariant"),
    )
    assert "rgatk" in tools and "gatk" not in tools


def test_2689_windows_arm64_guard_does_not_recurse_when_only_gatk_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        windows_arm64,
        "windows_native_machine",
        lambda: windows_arm64.IMAGE_FILE_MACHINE_ARM64,
    )
    monkeypatch.setattr(
        dependencies,
        "get_tool_path",
        lambda name, **_: "C:\\gatk" if name == "gatk" else None,
    )
    monkeypatch.setitem(settings, "gatk_engine", "auto")
    reason = windows_arm64.unsupported_windows_arm64_tool("gatk")
    assert reason is not None and "rgatk" in reason


def test_2689_explicit_rgatk_missing_refuses_ultima_samtools_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.commands.alignment import backends
    from wgsextract_cli.core.utils import MissingDependencyError

    monkeypatch.setitem(settings, "gatk_engine", "rgatk")
    monkeypatch.setattr(backends, "get_tool_path", lambda name, **_: None)
    monkeypatch.setattr(backends, "require_native_tool", lambda tool: None)
    setup = SimpleNamespace(
        threads=2,
        sort_budget="1G",
        ref=str(tmp_path / "ref.fa"),
        outdir=str(tmp_path),
        stem="sample",
        compression_threads=2,
    )
    with pytest.raises(MissingDependencyError, match="rgatk is required"):
        backends._sort_and_mark_ultima(
            [["bwa", "mem"]],
            str(tmp_path / "out.bam"),
            setup,
            "BAM",
            str(tmp_path),
        )


def test_2689_platform_support_resolves_rgatk_on_linux_arm64(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wgsextract_cli.api import _platform_support

    monkeypatch.setattr(
        dependencies,
        "get_tool_path",
        lambda name, **_: "/opt/rgatk" if name == "rgatk" else None,
    )
    monkeypatch.setitem(settings, "gatk_engine", "auto")
    checked: list[str] = []
    monkeypatch.setattr(_platform_support, "require_native_tool", checked.append)
    _platform_support.verify_platform_support(
        SimpleNamespace(_command="call small", caller="gatk", gpu=False)
    )
    _platform_support.verify_platform_support(
        SimpleNamespace(_command="reads align", platform="ultima", gpu=False)
    )
    assert checked == ["rgatk", "rgatk"]


def test_2689_call_partitioned_allows_cram31_for_rgatk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.api.vcf_specs.calling import VcfGatkParams
    from wgsextract_cli.commands.vcf import caller_ploidy

    cram = tmp_path / "sample.cram"
    cram.write_bytes(b"CRAM\x03\x01" + b"\x00" * 20)
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\nACGT\n>chrX\nACGT\n", encoding="utf-8")
    intervals = (
        SimpleNamespace(chrom="chr1", start=0, end=4, ploidy=2),
        SimpleNamespace(chrom="chrX", start=0, end=4, ploidy=1),
    )
    monkeypatch.setattr(caller_ploidy, "calling_ploidy", lambda *a, **k: intervals)
    monkeypatch.setattr(
        "wgsextract_cli.core.dependency_checks.verify_dependencies",
        lambda tools: None,
    )
    params = VcfGatkParams(input=cram, outdir=tmp_path)
    setup = callers.CallerSetup(
        threads="2",
        outdir=str(tmp_path),
        ref=str(ref),
        lib=SimpleNamespace(build="hg38"),  # type: ignore[arg-type]
        platform="illumina",
    )
    # Without allows_cram31 (Java GATK), whole-genome CRAM 3.1 partitioned call refuses.
    with pytest.raises(Exception, match="CRAM 3.1"):
        caller_ploidy.call_partitioned(
            params, setup, "gatk", lambda *a, **k: None, allows_cram31=False
        )
    # With allows_cram31=True (rgatk), it proceeds past the CRAM 3.1 guard into partitions.
    seen_ploidies: list[int] = []

    def stop_at_run(_p, ploidy, *_a, **_k):
        seen_ploidies.append(ploidy)
        raise RuntimeError("reached_partition")

    with pytest.raises(RuntimeError, match="reached_partition"):
        caller_ploidy.call_partitioned(
            params, setup, "gatk", stop_at_run, allows_cram31=True
        )
    assert seen_ploidies == [1]


def test_2689_rgatk_allows_direct_regional_cram31_and_windows_arm64(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cram = tmp_path / "sample.cram"
    cram.write_bytes(b"CRAM\x03\x01" + b"\x00" * 20)
    crai = tmp_path / "sample.cram.crai"
    crai.write_bytes(b"\x1f\x8b")
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr20\nACGT\n", encoding="utf-8")
    (tmp_path / "ref.fa.fai").write_text("chr20\t4\t7\t4\t5\n", encoding="utf-8")
    monkeypatch.setattr(callers, "usable_htsjdk_crai", lambda path: f"{path}.crai")
    assert callers._direct_regional_cram_index(
        str(cram), "chr20", str(ref), is_rgatk=True
    ) == str(crai)
    assert (
        callers._direct_regional_cram_index(
            str(cram), "chr20", str(ref), is_rgatk=False
        )
        is None
    )

    # Native Windows ARM64 allows GATK when rgatk is resolved.
    monkeypatch.setattr(
        windows_arm64,
        "windows_native_machine",
        lambda: windows_arm64.IMAGE_FILE_MACHINE_ARM64,
    )
    monkeypatch.setattr(
        dependencies,
        "get_tool_path",
        lambda name, **_: "C:\\rgatk.exe" if name == "rgatk" else None,
    )
    monkeypatch.setitem(settings, "gatk_engine", "auto")
    assert windows_arm64.unsupported_windows_arm64_tool("gatk") is None
    assert managed_binaries.host_platform() in {
        "linux-64",
        "linux-aarch64",
        "osx-arm64",
        "osx-64",
        "win-64",
        "win-arm64",
    }
