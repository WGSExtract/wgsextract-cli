"""Tests for Rust rgatk engine resolution, managed install specs, and GATK integration (#2689)."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from wgsextract_cli.commands.call import gatk
from wgsextract_cli.core import (
    dependencies,
    gatk_engines,
    managed_binaries,
    optional_tools,
    windows_arm64,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.results import CommandResult, collecting
from wgsextract_cli.core.utils import UsageError


@pytest.mark.parametrize("path", [None, "/opt/rgatk"])
def test_rgatk_tools_note_before_and_after_install(
    monkeypatch: pytest.MonkeyPatch, path: str | None
) -> None:
    monkeypatch.setattr(optional_tools, "installable", lambda tool: True)
    row = optional_tools.tool_row({"name": "rgatk", "path": path}, "optional")
    assert "Experimental" in row["note"]
    if not path:
        assert row["can_install"] and row["download_size"] in row["note"]


@pytest.mark.parametrize("rust", [True, False])
def test_gatk_caller_certifies_the_actual_engine_once_per_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rust: bool
) -> None:
    from wgsextract_cli.api._specs.call_variants import VcfGatkParams
    from wgsextract_cli.commands.call.setup import CallerSetup
    from wgsextract_cli.core import ultima

    monkeypatch.setattr(gatk, "verify_dependencies", lambda tools: None)
    monkeypatch.setattr(gatk, "require_native_tool", lambda tool: None)
    monkeypatch.setattr(gatk, "preflight_resources", lambda estimate: None)
    monkeypatch.setattr(
        ultima, "alignment_flow_data", lambda *_: SimpleNamespace(flow_aware=False)
    )
    monkeypatch.setattr(gatk, "configured_temp_directory", lambda: str(tmp_path))
    monkeypatch.setattr(gatk, "read_fai_lengths", lambda ref: {"chr1": 10})
    monkeypatch.setattr(gatk, "run_command", lambda cmd: None)
    monkeypatch.setattr(gatk, "called_vcf_output", nullcontext)
    params = VcfGatkParams(input=tmp_path / "sample.bam", outdir=tmp_path)
    setup = CallerSetup(
        threads="2",
        outdir=str(tmp_path),
        ref=str(tmp_path / "ref.fa"),
        lib=SimpleNamespace(dict_file="ref.dict"),  # type: ignore[arg-type]
        platform="illumina",
    )
    result = CommandResult(command="call small", certification="Validated")
    with collecting(result):
        for ploidy in (1, 2):
            # A binary named gatk can be the Rust compatibility launcher.
            gatk._run_gatk(
                params, ploidy, setup, record=False, gatk_tool="gatk", is_rgatk=rust
            )
    assert result.certification == ("Experimental" if rust else "Validated")
    assert [w.code for w in result.warnings] == (["rgatk_experimental"] if rust else [])


def test_ultima_rgatk_notice_for_an_already_experimental_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.commands.alignment import backends
    from wgsextract_cli.commands.alignment.common import _AlignSetup

    monkeypatch.setitem(settings, "gatk_engine", "rgatk")
    monkeypatch.setattr(backends, "get_tool_path", lambda name: name)
    monkeypatch.setattr(backends, "require_native_tool", lambda tool: None)
    monkeypatch.setattr(backends, "get_sam_sort_cmd", lambda *a, **kw: ["sort"])
    monkeypatch.setattr(backends, "run_pipeline", lambda *a, **kw: None)
    monkeypatch.setattr(backends, "safe_output", nullcontext)

    def stop_at_command(argv: list[str]) -> None:
        raise RuntimeError(argv[1])

    monkeypatch.setattr(backends, "run_command", stop_at_command)
    setup = _AlignSetup("2", "1G", str(tmp_path), "ref.fa", "sample", "reads.bam")
    result = CommandResult(command="reads align", certification="Experimental")
    with collecting(result), pytest.raises(RuntimeError, match="MarkDuplicates"):
        backends._sort_and_mark_ultima(
            [["bwa", "mem"]], str(tmp_path / "out.bam"), setup, "BAM", str(tmp_path)
        )
    assert "rgatk_experimental" in [w.code for w in result.warnings]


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
    monkeypatch.setattr(_platform_support.sys, "platform", "linux")
    monkeypatch.setattr(_platform_support, "require_native_tool", checked.append)
    _platform_support.verify_platform_support(
        SimpleNamespace(_command="call small", caller="gatk", gpu=False)
    )
    _platform_support.verify_platform_support(
        SimpleNamespace(_command="reads align", platform="ultima", gpu=False)
    )
    assert checked == ["rgatk", "rgatk"]
    # Even when rgatk is installed on PATH, --gpu does not use rgatk and still
    # checks native Java GATK support before Parabricks/input setup.
    checked.clear()
    _platform_support.verify_platform_support(
        SimpleNamespace(_command="call small", caller="gatk", gpu=True)
    )
    assert checked[:1] == ["gatk"]


def test_2689_call_partitioned_allows_cram31_for_rgatk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.api._specs.call_variants import VcfGatkParams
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
    setup = gatk.CallerSetup(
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
    monkeypatch.setattr(gatk, "usable_htsjdk_crai", lambda path: f"{path}.crai")
    assert gatk._direct_regional_cram_index(
        str(cram), "chr20", str(ref), is_rgatk=True
    ) == str(crai)
    assert (
        gatk._direct_regional_cram_index(str(cram), "chr20", str(ref), is_rgatk=False)
        is None
    )

    # Native Windows ARM64 rejects literal Java GATK unconditionally, while
    # verify_platform_support resolves rgatk and allows it when installed.
    from wgsextract_cli.api import _platform_support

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
    assert windows_arm64.unsupported_windows_arm64_tool("gatk") is not None
    assert windows_arm64.unsupported_windows_arm64_tool("rgatk") is None
    monkeypatch.setattr(_platform_support.sys, "platform", "win32")
    monkeypatch.setattr(_platform_support, "assert_native_windows_python", lambda: None)
    _platform_support.verify_platform_support(
        SimpleNamespace(_command="call small", caller="gatk", gpu=False)
    )
    assert managed_binaries.host_platform() in {
        "linux-64",
        "linux-aarch64",
        "osx-arm64",
        "osx-64",
        "win-64",
        "win-arm64",
    }


def test_2689_scatter_omits_java_options_for_rgatk_and_keeps_them_for_java(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.commands.call import gatk_scatter

    shards = [
        [("chr20", 1, 1000)],
        [("chr20", 1001, 2000)],
    ]
    rgatk_tmp = tmp_path / "tmp_rgatk"
    rgatk_tmp.mkdir()
    rgatk_cmds, _ = gatk_scatter.scatter_worker_commands(
        ["/opt/rgatk", "HaplotypeCaller", "-R", "ref.fa"],
        shards,
        tmp_path,
        str(rgatk_tmp),
        is_rgatk=True,
    )
    assert len(rgatk_cmds) == 2
    for argv in rgatk_cmds:
        assert argv[0] == "/opt/rgatk"
        assert argv[1] == "HaplotypeCaller"
        assert "--java-options" not in argv
        assert "--RGATK_THREADS" in argv
        assert argv[argv.index("--RGATK_THREADS") + 1] == "1"

    java_tmp = tmp_path / "tmp_java"
    java_tmp.mkdir()
    java_cmds, _ = gatk_scatter.scatter_worker_commands(
        ["gatk", "HaplotypeCaller", "-R", "ref.fa"],
        shards,
        tmp_path,
        str(java_tmp),
        is_rgatk=False,
    )
    assert len(java_cmds) == 2
    for argv in java_cmds:
        assert argv[0] == "gatk"
        assert argv[1] == "--java-options"
        assert "--native-pair-hmm-threads" in argv
        assert "--RGATK_THREADS" not in argv


def test_2689_configured_rgatk_executable_is_launched_instead_of_path_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path_dir = tmp_path / "path_bin"
    path_dir.mkdir()
    path_rgatk = path_dir / "rgatk"
    path_rgatk.write_text("#!/bin/sh\necho path-copy\n", encoding="utf-8")
    path_rgatk.chmod(0o755)

    cfg_dir = tmp_path / "custom_bin"
    cfg_dir.mkdir()
    cfg_rgatk = cfg_dir / "rgatk"
    cfg_rgatk.write_text("#!/bin/sh\necho configured-copy\n", encoding="utf-8")
    cfg_rgatk.chmod(0o755)

    monkeypatch.setenv("PATH", str(path_dir))
    dependencies.clear_tool_caches()
    monkeypatch.setitem(settings, "rgatk_executable", str(cfg_rgatk))
    assert gatk_engines.gatk_invocation("rgatk") == [str(cfg_rgatk.resolve())]

    # Relative configured path (`./rgatk`) must also return an absolute path so
    # PATH cannot shadow it.
    monkeypatch.chdir(cfg_dir)
    monkeypatch.setitem(settings, "rgatk_executable", "./rgatk")
    dependencies.clear_tool_caches()
    assert gatk_engines.gatk_invocation("rgatk") == [str(cfg_rgatk.resolve())]


def test_2689_managed_binary_refuses_symlinked_tool_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    keep = outside / ".old-victim"
    keep.write_text("must not be deleted", encoding="utf-8")
    fake_exe = outside / "release" / "rgatk"
    fake_exe.parent.mkdir()
    fake_exe.write_bytes(b"bin")

    jartools = tmp_path / "jartools"
    jartools.mkdir()
    (jartools / "rgatk").symlink_to(outside)
    monkeypatch.setitem(settings, "jar_directory", str(jartools))

    assert managed_binaries.managed_executable("rgatk") is None
    spec = managed_binaries.MANAGED_BINARIES["rgatk"]["linux-64"]
    with pytest.raises(Exception, match="symlinked tool directory"):
        managed_binaries.install("rgatk", spec, accept_license=True)
    with pytest.raises(Exception, match="symlinked tool directory"):
        managed_binaries.uninstall("rgatk", spec)
    assert keep.exists(), "symlinked tool dir must never be swept"

    # Symlinked jar_directory itself must fail BEFORE creating any lock file.
    lock_target = tmp_path / "lock_target"
    lock_target.mkdir()
    symlinked_parent = tmp_path / "jartools_link"
    symlinked_parent.symlink_to(lock_target)
    monkeypatch.setitem(settings, "jar_directory", str(symlinked_parent))
    with pytest.raises(Exception, match="symbolic link"):
        managed_binaries.install("rgatk", spec, accept_license=True)
    with pytest.raises(Exception, match="symbolic link"):
        managed_binaries.uninstall("rgatk", spec)
    assert list(lock_target.iterdir()) == [], "lock guard must not be written"

    # Malformed non-directory `rgatk/release` file must report absent, not crash.
    bad_jars = tmp_path / "bad_jars"
    (bad_jars / "rgatk").mkdir(parents=True)
    (bad_jars / "rgatk" / "release").write_text("not a dir", encoding="utf-8")
    monkeypatch.setitem(settings, "jar_directory", str(bad_jars))
    assert managed_binaries.managed_executable("rgatk") is None
