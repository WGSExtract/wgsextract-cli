"""`tools list`, `tools get` and `tools remove`, behind the desktop app's
Tools page, and the missing optional tools `tools needs` names so the app can
offer "Install and Continue" before a run, as it does for a missing genome."""

import json
import os
import platform
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fake_tool_launchers import HOST_IS_WINDOWS, python_tool
from tests.fakes.pixi import _read_checkout_sizes
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from tests.vcf_pipeline_helpers import install_cached_build_parser
from wgsextract_cli.core import pixi_lock, pixi_tools, runtime, windows_arm64
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.managed_binaries import MANAGED_BINARIES, managed_binary
from wgsextract_cli.core.optional_tools import MANAGED_JAR_TOOLS
from wgsextract_cli.core.runtime import source_checkout_root
from wgsextract_cli.core.tool_catalog import (
    INSTALL_HINTS,
    PIXI_TOOL_ENVS,
    host_is_arm64,
    optional_dependency_tools,
    platform_unavailable_tools,
)
from wgsextract_cli.main import main


def _echo_tool(bindir: Path, name: str, output: str) -> Path:
    """Fast POSIX shell stand-in for single-line version probes, Python on Windows."""
    if not HOST_IS_WINDOWS:
        bindir.mkdir(parents=True, exist_ok=True)
        path = bindir / name
        path.write_text(
            f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(output)}\n", encoding="utf-8"
        )
        path.chmod(0o755)
        return path
    return python_tool(bindir, name, f"print({output!r})")


def _java_tool(bindir: Path, jar_output: str, version_output: str) -> Path:
    """Fast POSIX shell stand-in for fake ``java`` probes, Python on Windows."""
    if not HOST_IS_WINDOWS:
        bindir.mkdir(parents=True, exist_ok=True)
        path = bindir / "java"
        path.write_text(
            "#!/bin/sh\n"
            'for arg in "$@"; do\n'
            '  if [ "$arg" = "-jar" ]; then\n'
            f"    printf '%s\\n' {shlex.quote(jar_output)}\n"
            "    exit 0\n"
            "  fi\n"
            "done\n"
            f"printf '%s\\n' {shlex.quote(version_output)}\n",
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path
    return python_tool(
        bindir,
        "java",
        f"import sys; print({jar_output!r} if '-jar' in sys.argv else {version_output!r})",
    )


# Finding a tool in another environment sends pixi a multi-line `python -c`
# argument, which a batch-file pixi stand-in can't pass on.
posix_pixi = pytest.mark.skipif(
    sys.platform == "win32", reason="a batch file can't take a multi-line argument"
)


@pytest.fixture(autouse=True)
def _x64_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # Windows ARM64 hosts accept only qualified native tools, not batch files.
    checkout = source_checkout_root()
    read_sizes = pixi_lock.read_locked_environment_sizes

    def load_sizes(path: Path) -> dict[tuple[str, str], int]:
        if checkout is not None and path == checkout / "pixi.lock":
            return _read_checkout_sizes(path)
        return read_sizes(path)

    monkeypatch.setattr(pixi_lock, "read_locked_environment_sizes", load_sizes)
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0x8664)
    install_cached_build_parser(monkeypatch)


@pytest.fixture
def host(fake_pixi, monkeypatch):
    """The CLI in the default environment, which has none of the tools; the
    host's own programs folder alone on PATH."""
    prefix = fake_pixi.env("default")
    monkeypatch.setenv("PIXI_ENVIRONMENT_NAME", "default")
    monkeypatch.setattr(sys, "prefix", str(prefix))
    return fake_pixi.host_bin


@pytest.fixture
def multiqc_env(fake_pixi):
    """MultiQC's own environment, in the lockfile but not installed."""
    prefix = fake_pixi.env("multiqc", locked=("multiqc",), installed=False)
    _echo_tool(prefix / "bin", "multiqc", "multiqc, version 1.33")
    return prefix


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


def test_list_names_the_commands_that_use_each_tool(host, capsys):
    """The desktop app hides, in Basic mode, tools only Advanced commands use."""
    _, document = _json(capsys, "tools", "list")

    assert "qc vcf" in _row(document, "discvrseq")["used_by"]
    assert "vcf index" in _row(document, "bcftools")["used_by"]
    assert all(isinstance(row["used_by"], list) for row in document["details"]["tools"])


def test_list_succeeds_where_check_fails_on_a_missing_mandatory_tool(host, capsys):
    """The Tools page shows what's missing rather than an error."""
    check, _ = _json(capsys, "tools", "check")
    code, document = _json(capsys, "tools", "list")

    assert check == 3
    assert code == 0
    samtools = _row(document, "samtools")
    assert samtools["group"] == "mandatory" and samtools["status"] == "missing"
    assert not samtools["can_install"] and not samtools["can_uninstall"]


def test_tools_shipped_with_the_cli_are_preinstalled(host, monkeypatch, capsys):
    """fastp in the CLI's own environment can't be removed on its own, so the
    Tools page labels it pre-installed; the same kind of tool on PATH isn't."""
    shipped = Path(sys.prefix, "bin")
    _echo_tool(shipped, "fastp", "fastp 1.4.0")
    _echo_tool(host, "fastqc", "FastQC v0.13.0")
    monkeypatch.setenv("PATH", f"{shipped}{os.pathsep}{os.environ['PATH']}")
    clear_tool_caches()

    _, document = _json(capsys, "tools", "list")

    fastp, fastqc = _row(document, "fastp"), _row(document, "fastqc")
    assert fastp["status"] == "installed" and fastp["preinstalled"]
    assert not fastp["can_uninstall"]
    assert fastqc["status"] == "installed" and not fastqc["preinstalled"]


def test_list_tells_how_to_install_a_tool_the_app_cannot(host, capsys):
    manual = [
        tool
        for tool in INSTALL_HINTS
        if tool in optional_dependency_tools()
        and tool not in PIXI_TOOL_ENVS
        and tool not in MANAGED_JAR_TOOLS
        and not managed_binary(tool)
    ]
    if not manual:
        pytest.skip("WGS Extract installs every tool this host can have")
    _, document = _json(capsys, "tools", "list")

    row = _row(document, manual[0])
    assert row["status"] == "missing" and not row["can_install"]
    assert row["note"] == INSTALL_HINTS[manual[0]]


@pytest.mark.parametrize(
    ("tool", "code", "fact"),
    [
        ("samtools", 2, "mandatory"),
        ("fastp", 1, "default Pixi environment"),
        ("no-such-tool", 2, "tools list"),
    ],
)
def test_install_refuses_what_it_cannot_install(host, capsys, tool, code, fact):
    exit_code, document = _json(capsys, "tools", "get", tool)

    assert exit_code == code
    assert fact in document["error"]["message"]


def test_uninstall_never_removes_the_environment_the_cli_runs_in(
    host, fake_pixi, monkeypatch, capsys
):
    fake_pixi.env("multiqc", locked=("multiqc",))
    monkeypatch.setenv("PIXI_ENVIRONMENT_NAME", "multiqc")

    code, document = _json(capsys, "tools", "remove", "multiqc")

    assert code == 1
    assert "runs in the Pixi environment 'multiqc'" in document["error"]["message"]
    assert fake_pixi.installed("multiqc")


@posix_pixi
def test_install_then_uninstall_an_optional_tool(host, fake_pixi, multiqc_env, capsys):
    _, before = _json(capsys, "tools", "list")
    assert _row(before, "multiqc")["can_install"]

    code, installed = _json(capsys, "tools", "get", "multiqc")
    assert code == 0 and fake_pixi.installed("multiqc")
    assert installed["details"]["environment"] == "multiqc"
    clear_tool_caches()  # as the app's next CLI process starts afresh

    _, after = _json(capsys, "tools", "list")
    row = _row(after, "multiqc")
    assert row["status"] == "installed" and row["can_uninstall"]
    assert row["environment_tools"] == ["multiqc"]

    code, _ = _json(capsys, "tools", "remove", "multiqc")
    assert code == 0 and not fake_pixi.installed("multiqc")
    clear_tool_caches()
    assert _row(_json(capsys, "tools", "list")[1], "multiqc")["status"] == "missing"


def test_a_tool_on_path_is_the_users_not_uninstallable(host, fake_pixi, capsys):
    """Only the copy in its own environment is the app's to remove."""
    fake_pixi.env("multiqc", locked=("multiqc",), installed=False)
    _echo_tool(host, "multiqc", "multiqc, version 1.33")

    _, document = _json(capsys, "tools", "list")

    row = _row(document, "multiqc")
    assert row["status"] == "installed"
    assert not row["can_install"] and not row["can_uninstall"]


def _needs(capsys, *command: str) -> list[dict]:
    capsys.readouterr()
    main(["--json", "tools", "needs", "--", *command])
    return json.loads(capsys.readouterr().out)["details"]["missing"]


def test_needs_names_a_missing_tool_with_its_install(host, multiqc_env, capsys):
    (item,) = _needs(capsys, "qc", "multiqc", "-i", ".")

    assert item["kind"] == "tool" and item["name"] == "multiqc"
    assert item["installArguments"] == ["tools", "get", "multiqc"]
    assert _needs(capsys, "qc", "multiqc", "--metrics-only", "-i", ".") == []


def test_needs_names_a_tool_an_option_asks_for(host, multiqc_env, capsys):
    """`qc fastqc --multiqc` needs MultiQC too; without the flag it doesn't."""
    _echo_tool(host, "fastqc", "FastQC v0.13.0")

    with_flag = _needs(capsys, "qc", "fastqc", "--multiqc", "-i", "x.bam")
    without = _needs(capsys, "qc", "fastqc", "-i", "x.bam")

    assert [item["name"] for item in with_flag] == ["multiqc"]
    assert without == []


def test_needs_leaves_a_tool_the_user_installs_to_them(host, capsys):
    """Dorado's licence must be accepted, which tools needs never does for the
    user: the app asks the user to install it (the Tools page asks first)."""
    (item,) = _needs(capsys, "reads", "basecall", "--input", "pod5")

    assert item["name"] == "dorado" and item["installArguments"] is None


_PLINK2_CHECK = (
    "health", "pgs", "--build", "GRCh38", "--pgs-id", "PGS000001",
    "--plink2-check", "--input", "x.vcf.gz",
)  # fmt: skip


@pytest.mark.skipif(sys.platform == "win32", reason="Windows downloads plink2")
def test_plink2_installs_from_its_own_environment(host, fake_pixi, capsys):
    """health pgs --plink2-check offers plink2's Pixi environment (Linux, macOS)."""
    fake_pixi.env("plink2", locked=("plink2",), installed=False)

    row = _row(_json(capsys, "tools", "list")[1], "plink2")
    (item,) = _needs(capsys, *_PLINK2_CHECK)

    assert row["status"] == "missing" and row["can_install"]
    assert row["environment"] == "plink2"
    assert item["installArguments"] == ["tools", "get", "plink2"]


@posix_pixi
def test_running_the_reported_install_satisfies_the_check(host, multiqc_env, capsys):
    (item,) = _needs(capsys, "qc", "multiqc", "-i", ".")

    main(item["installArguments"])
    clear_tool_caches()

    assert _needs(capsys, "qc", "multiqc", "-i", ".") == []


# Review of the Tools page PR: uninstall must not remove what isn't the
# app's, and `tools needs` must ask for what the run will really use.


def test_uninstall_refuses_the_environment_running_the_cli_by_prefix(
    host, fake_pixi, monkeypatch, capsys
):
    """Started as .pixi/envs/multiqc/bin/wgsextract, Pixi names no environment;
    the running Python's prefix still shows it."""
    prefix = fake_pixi.env("multiqc", locked=("multiqc",))
    monkeypatch.delenv("PIXI_ENVIRONMENT_NAME")
    monkeypatch.setattr(sys, "prefix", str(prefix))

    code, document = _json(capsys, "tools", "remove", "multiqc")

    assert code == 1 and "runs in the Pixi environment" in document["error"]["message"]
    assert fake_pixi.installed("multiqc")


def test_management_needs_this_installations_own_manifest(
    host, fake_pixi, monkeypatch, capsys
):
    """Without one, Pixi would act on whatever workspace the current folder
    is in, another project's included."""
    fake_pixi.env("multiqc", locked=("multiqc",))
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: None)

    code, document = _json(capsys, "tools", "remove", "multiqc")

    assert code != 0 and "pixi.toml" in document["error"]["message"]
    assert fake_pixi.installed("multiqc")


def test_a_copy_in_another_environment_is_not_uninstallable(
    host, fake_pixi, monkeypatch, capsys
):
    """MultiQC from the active (dev) environment is reported as Pixi's, but
    cleaning the multiqc environment wouldn't remove it."""
    fake_pixi.env("multiqc", locked=("multiqc",))
    _echo_tool(host, "multiqc", "multiqc, version 1.33")
    monkeypatch.setenv("PIXI_PREFIX", str(host.parent))

    _, document = _json(capsys, "tools", "list")

    row = _row(document, "multiqc")
    assert row["status"] == "installed" and not row["can_uninstall"]


def test_an_unanswered_lockfile_query_does_not_make_a_tool_unavailable(
    host, fake_pixi, capsys
):
    fake_pixi.env("multiqc", locked=("multiqc",), installed=False)
    fake_pixi.set(list_stdout="", list_returncode=1)

    _, document = _json(capsys, "tools", "list")

    row = _row(document, "multiqc")
    assert row["status"] == "missing" and row["can_install"]


def test_windows_java17_and_discvrseq_stay_installable_with_a_stale_lock_1725(
    host: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Pixi on win-64 returns [] in frozen mode with a pre-Java lockfile.
    pixi = python_tool(
        host.parent / "stale-pixi",
        "pixi",
        "import sys\n"
        "if sys.argv[1] != 'list' or 'java17' not in sys.argv: sys.exit(1)\n"
        "if '--locked' in sys.argv: sys.exit('Error: lock file not up-to-date with the workspace')\n"
        "print('[]')",
    )
    pixi_exe = os.path.normcase(os.path.abspath(pixi))
    real_capture = pixi_tools.run_captured

    def stale_capture(command, **kwargs):
        if command and os.path.normcase(os.path.abspath(command[0])) == pixi_exe:
            kwargs["checkpoint"]()
            args = list(command[1:])
            if not args or args[0] != "list" or "java17" not in args:
                result = subprocess.CompletedProcess(command, 1, "", "")
            elif "--locked" in args:
                result = subprocess.CompletedProcess(
                    command,
                    1,
                    "",
                    "Error: lock file not up-to-date with the workspace\n",
                )
            else:
                result = subprocess.CompletedProcess(command, 0, "[]\n", "")
            kwargs["checkpoint"]()
            return result
        return real_capture(command, **kwargs)

    monkeypatch.setattr(pixi_tools, "run_captured", stale_capture)
    monkeypatch.setenv("PIXI_EXE", str(pixi))
    _, document = _json(capsys, "tools", "list")
    for tool in ("java17", "discvrseq"):
        row = _row(document, tool)
        assert row["status"] == "missing" and row["can_install"]


# Tools with a Pixi environment and a native release the user installs.
MANUAL_ELSEWHERE = [tool for tool in INSTALL_HINTS if tool in PIXI_TOOL_ENVS]


@pytest.mark.parametrize("tool", MANUAL_ELSEWHERE)
def test_a_native_release_without_a_pixi_build_is_installed_by_hand(
    host, fake_pixi, capsys, tool
):
    """wgse-deepvariant on Apple Silicon has no Pixi build there, but a
    release the user installs: missing, with how, not unavailable."""
    if tool not in optional_dependency_tools():
        pytest.skip(f"{tool} isn't supported on this host")
    if managed_binary(tool):
        pytest.skip(f"tools get downloads {tool}'s release on this host")
    fake_pixi.env(PIXI_TOOL_ENVS[tool], locked=(), installed=False)

    _, document = _json(capsys, "tools", "list")

    row = _row(document, tool)
    assert row["status"] == "missing" and not row["can_install"]
    assert row["note"] == INSTALL_HINTS[tool]


def test_needs_ignores_a_path_named_like_a_tool(host, fake_pixi, capsys):
    """`qc multiqc --input fastqc` reads a folder called fastqc; it doesn't
    need FastQC."""
    _echo_tool(host, "multiqc", "multiqc, version 1.33")

    assert _needs(capsys, "qc", "multiqc", "--input", "fastqc") == []


@posix_pixi
def test_needs_matches_a_caller_whatever_its_case(host, fake_pixi, capsys):
    """--caller expansionhunter runs ExpansionHunter."""
    fake_pixi.env("expansionhunter", locked=("expansionhunter",), installed=False)

    missing = _needs(
        capsys, "health", "repeats", "--caller", "expansionhunter", "--input", "x.bam"
    )

    assert [item["name"] for item in missing] == ["ExpansionHunter"]


def test_needs_follows_the_vep_engine_chosen(host, fake_pixi, capsys):
    """Ensembl VEP's cache is a download; vep-rs builds its own."""
    fake_pixi.env("vep-rs", locked=("vep-rs",), installed=False)

    ensembl = _needs(capsys, "data", "get", "vep", "--engine", "ensembl")
    vep_rs = _needs(capsys, "data", "get", "vep", "--engine", "vep-rs")

    assert "vep-cache-builder" not in [item["name"] for item in ensembl]
    assert "vep-cache-builder" in [item["name"] for item in vep_rs]


def test_needs_glimpse2_only_to_impute_from_reads(host, fake_pixi, capsys):
    if "GLIMPSE2_phase" in platform_unavailable_tools():
        pytest.skip("no GLIMPSE2 build for this platform")
    fake_pixi.env("imputation", locked=("glimpse-bio",), installed=False)

    from_reads = _needs(capsys, "call", "impute", "--input", "x.bam")
    from_vcf = _needs(capsys, "call", "impute", "--vcf-input", "x.vcf.gz")

    assert {"GLIMPSE2_phase", "GLIMPSE2_ligate"} <= {i["name"] for i in from_reads}
    assert not {"GLIMPSE2_phase", "GLIMPSE2_ligate"} & {i["name"] for i in from_vcf}


@posix_pixi
def test_needs_whatshap_when_no_phaser_is_installed(host, fake_pixi, capsys):
    if "whatshap" in platform_unavailable_tools():
        pytest.skip("no WhatsHap build for this platform")
    fake_pixi.env("phasing", locked=("whatshap", "longphase"), installed=False)

    missing = _needs(capsys, "call", "phase", "--input", "x.bam")

    assert "whatshap" in [item["name"] for item in missing]


def test_needs_pharmcats_own_environment(host, fake_pixi, capsys):
    fake_pixi.env("pharmcat", locked=("pandas",), installed=False)

    missing = _needs(capsys, "health", "pgx", "--vcf-input", "x.vcf.gz")

    (item,) = [item for item in missing if item["name"] == "pharmcat_python"]
    assert item["installArguments"] == ["tools", "get", "pharmcat_python"]


def test_needs_trusts_an_executable_the_user_named(host, capsys):
    """reads basecall --dorado-path is checked by basecall itself."""
    named = _needs(
        capsys, "reads", "basecall", "--dorado-path", "dorado", "--input", "pod5"
    )
    unnamed = _needs(capsys, "reads", "basecall", "--input", "pod5")

    assert "dorado" not in [item["name"] for item in named]
    assert "dorado" in [item["name"] for item in unnamed]


def test_no_install_offer_where_the_cli_cannot_manage_pixi(
    host, fake_pixi, monkeypatch, capsys
):
    """A CLI without its own pixi.toml (pip-installed) can't run `deps
    install`: the Tools page and the dialog send the user to install it."""
    fake_pixi.env("multiqc", locked=("multiqc",), installed=False)
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: None)

    _, document = _json(capsys, "tools", "list")
    (item,) = _needs(capsys, "qc", "multiqc", "-i", ".")

    assert not _row(document, "multiqc")["can_install"]
    assert item["name"] == "multiqc" and item["installArguments"] is None


def test_deleting_imputation_panels_needs_no_glimpse2(host, fake_pixi, capsys):
    if "GLIMPSE2_chunk" in platform_unavailable_tools():
        pytest.skip("no GLIMPSE2 build for this platform")
    fake_pixi.env("imputation", locked=("glimpse-bio",), installed=False)

    deleting = _needs(capsys, "data", "remove", "imputation", "--chromosomes", "chr20")
    installing = _needs(capsys, "data", "get", "imputation", "--chromosomes", "chr20")

    assert deleting == []
    assert "GLIMPSE2_chunk" in [item["name"] for item in installing]


def test_discvrseq_install_and_uninstall_managed_jar(
    host, fake_pixi, tmp_path, monkeypatch, capsys
):
    """discvrseq installs as a managed JAR into jar_directory, tools needs offers
    both java17 and discvrseq for Install and Continue, and discvrseq uninstalls cleanly."""
    from pathlib import Path

    from wgsextract_cli.core.optional_tools import MANAGED_JAR_TOOLS

    fake_pixi.env("java17", locked=("openjdk",), installed=False)
    jar_dir = tmp_path / "jartools"
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'jar_directory = "{jar_dir.as_posix()}"\n', encoding="utf-8")
    _java_tool(host, "Version: 1.3.92", 'openjdk version "25.0.2"')
    clear_tool_caches()

    # Before install: both java17 and discvrseq are missing and installable, and
    # tools needs asks for BOTH for VariantQC.
    _, before = _json(capsys, "--config", str(cfg), "tools", "list")
    row = _row(before, "discvrseq")
    assert (
        row["status"] == "missing" and row["can_install"] and not row["can_uninstall"]
    )
    assert row["environment"] == "jartools"
    java17_row = _row(before, "java17")
    assert java17_row["status"] == "missing" and java17_row["can_install"]

    missing = _needs(
        capsys,
        "--config",
        str(cfg),
        "qc",
        "vcf",
        "--engine",
        "variantqc",
        "--vcf-input",
        "x.vcf.gz",
    )
    by_name = {item["name"]: item for item in missing}
    assert by_name["java17"]["installArguments"][-3:] == ["tools", "get", "java17"]
    assert by_name["discvrseq"]["installArguments"][-3:] == [
        "tools",
        "get",
        "discvrseq",
    ]

    # Mock only the network download boundary to place the JAR file.
    def fake_download(url, dest, **_kwargs):
        assert url == MANAGED_JAR_TOOLS["discvrseq"].url
        Path(dest).write_bytes(b"PK\x03\x04fake-discvrseq-jar")
        return True

    monkeypatch.setattr(
        "wgsextract_cli.core.ref_library.downloads.download_file", fake_download
    )

    code, installed = _json(capsys, "--config", str(cfg), "tools", "get", "discvrseq")
    assert code == 0
    jar_path = Path(installed["details"]["jar_path"])
    assert jar_path.is_file() and jar_path.parent == jar_dir
    clear_tool_caches()

    # After install: installed, version probed, uninstallable, and tools needs satisfied.
    _, after = _json(capsys, "--config", str(cfg), "tools", "list")
    row = _row(after, "discvrseq")
    assert (
        row["status"] == "installed" and row["can_uninstall"] and not row["can_install"]
    )
    assert row["version"] == "Version: 1.3.92"
    assert not any(
        item["name"] == "discvrseq"
        for item in _needs(
            capsys,
            "--config",
            str(cfg),
            "qc",
            "vcf",
            "--engine",
            "variantqc",
            "--vcf-input",
            "x.vcf.gz",
        )
    )

    # Uninstall removes only the managed JAR.
    code, removed = _json(capsys, "--config", str(cfg), "tools", "remove", "discvrseq")
    assert code == 0 and not jar_path.exists()
    assert removed["details"]["jar_path"] == str(jar_path)
    clear_tool_caches()
    assert (
        _row(_json(capsys, "--config", str(cfg), "tools", "list")[1], "discvrseq")[
            "status"
        ]
        == "missing"
    )


def test_user_configured_discvrseq_jar_is_not_uninstallable(host, tmp_path, capsys):
    """A user-supplied discvrseq_jar outside managed_jar_dir() is never removed."""
    managed = tmp_path / "managed"
    custom = tmp_path / "custom" / "DISCVRSeq.jar"
    custom.parent.mkdir()
    custom.write_bytes(b"PK\x03\x04custom")
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'jar_directory = "{managed.as_posix()}"\n'
        f'discvrseq_jar = "{custom.as_posix()}"\n',
        encoding="utf-8",
    )
    _java_tool(host, "Version: 1.3.92", "openjdk 25")
    clear_tool_caches()

    _, document = _json(capsys, "--config", str(cfg), "tools", "list")
    row = _row(document, "discvrseq")
    assert row["status"] == "installed"
    assert not row["can_install"] and not row["can_uninstall"]

    code, _ = _json(capsys, "--config", str(cfg), "tools", "remove", "discvrseq")
    assert code == 1 and custom.is_file()


def test_needs_offers_granite_install_for_vcf_granite_qc(host, fake_pixi, capsys):
    """Granite QC reports granite as a missing installable tool on Unix."""
    if "granite" in platform_unavailable_tools():
        pytest.skip("granite isn't built for this platform")
    fake_pixi.env("granite", locked=("granite_suite",), installed=False)

    _, before = _json(capsys, "tools", "list")
    row = _row(before, "granite")
    assert row["status"] == "missing" and row["can_install"]
    assert row["environment"] == "granite"

    (item,) = _needs(
        capsys, "qc", "vcf", "--engine", "granite", "--vcf-input", "x.vcf.gz"
    )
    assert item["name"] == "granite"
    assert item["installArguments"] == ["tools", "get", "granite"]


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows plink2 release")
def test_plink2_installs_and_uninstalls_from_its_windows_release(
    host, fake_pixi, tmp_path, monkeypatch, capsys
):
    """Bioconda has no win-64 plink2: tools get unpacks the official
    Windows build into the managed tools folder, and uninstall removes it."""
    import os
    import zipfile
    from pathlib import Path

    # tools list runs what it finds: a Windows program that runs anywhere
    # stands in for plink2.exe.
    runnable = Path(os.environ["SystemRoot"], "System32", "whoami.exe").read_bytes()

    fake_pixi.env("plink2", locked=(), installed=False)
    jar_dir = tmp_path / "jartools"
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'jar_directory = "{jar_dir.as_posix()}"\n', encoding="utf-8")
    release = MANAGED_BINARIES["plink2"]["win-64"]

    _, before = _json(capsys, "--config", str(cfg), "tools", "list")
    row = _row(before, "plink2")
    assert row["status"] == "missing" and row["can_install"]
    assert release.version in row["note"]
    (item,) = _needs(capsys, "--config", str(cfg), *_PLINK2_CHECK)
    assert item["installArguments"][-3:] == ["tools", "get", "plink2"]
    # The repair hint offers the release, not a Pixi build Windows lacks.
    code, check = _json(
        capsys, "--config", str(cfg), "tools", "check", "--tool", "plink2"
    )
    assert code != 0
    assert "Run: wgsextract tools get plink2" in json.dumps(check)

    # Mock only the network download boundary: the release's zip holds more
    # programs than plink2, which alone is unpacked.
    def fake_download(url, dest, **kwargs):
        assert url == release.url and kwargs["expected_sha256"] == release.sha256
        with zipfile.ZipFile(dest, "w") as bundle:
            bundle.writestr("plink2.exe", runnable)
            bundle.writestr("ldsc.exe", b"MZ-ldsc")
        return True

    monkeypatch.setattr(
        "wgsextract_cli.core.ref_library.downloads.download_file", fake_download
    )
    code, installed = _json(capsys, "--config", str(cfg), "tools", "get", "plink2")
    assert code == 0
    assert Path(installed["details"]["path"]).parent == jar_dir / "plink2"
    assert sorted(p.name for p in (jar_dir / "plink2").iterdir()) == ["plink2.exe"]
    clear_tool_caches()

    row = _row(_json(capsys, "--config", str(cfg), "tools", "list")[1], "plink2")
    assert row["status"] == "installed" and row["can_uninstall"]
    assert _needs(capsys, "--config", str(cfg), *_PLINK2_CHECK) == []

    # Uninstall removes what it unpacked, never the user's files beside it.
    users = jar_dir / "plink2" / "scores.txt"
    users.write_text("mine", encoding="utf-8")
    code, _ = _json(capsys, "--config", str(cfg), "tools", "remove", "plink2")
    assert code == 0 and users.is_file()
    assert not (jar_dir / "plink2" / "plink2.exe").exists()
    clear_tool_caches()
    row = _row(_json(capsys, "--config", str(cfg), "tools", "list")[1], "plink2")
    assert row["status"] == "missing" and row["can_install"]


DANGLING = ("libcudnn.so", "/etc/alternatives/libcudnn_so")


def _runnable_dorado(release, archive: str) -> None:
    """Write ``release``'s archive at ``archive``: a dorado that prints its
    version, a file outside the release folder and, where symlinks need no
    privilege (not Windows, whose release has none), a library link and a
    link to the build machine, as ONT's Linux releases carry."""
    import io
    import os
    import tarfile
    import zipfile
    from pathlib import Path

    top = release.unpack
    member = top + "bin/" + release.executable.rsplit("/", 1)[-1]
    if sys.platform == "win32":
        exe = Path(os.environ["SystemRoot"], "System32", "whoami.exe").read_bytes()
    else:
        exe = b"#!/bin/sh\necho 2.2.0+test\n"
    if archive.endswith(".zip"):
        with zipfile.ZipFile(archive, "w") as bundle:
            entry = zipfile.ZipInfo(member)
            entry.external_attr = 0o100755 << 16
            bundle.writestr(entry, exe)
            bundle.writestr(f"{top}lib/libtorch.so.2", b"lib")
            bundle.writestr("README-outside.txt", b"not unpacked")
            if sys.platform == "win32":
                return
            for name, target in (("libtorch.so", "libtorch.so.2"), DANGLING):
                link = zipfile.ZipInfo(f"{top}lib/{name}")
                link.external_attr = 0o120777 << 16
                bundle.writestr(link, target)
        return
    with tarfile.open(archive, "w:gz") as bundle:
        for name, data in (
            (member, exe),
            (f"{top}lib/libtorch.so.2", b"x"),
        ):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755
            bundle.addfile(info, io.BytesIO(data))
        for name, target in (("libtorch.so", "libtorch.so.2"), DANGLING):
            link = tarfile.TarInfo(f"{top}lib/{name}")
            link.type, link.linkname = tarfile.SYMTYPE, target
            bundle.addfile(link)


def test_dorado_installs_only_once_its_licence_is_accepted(
    host, tmp_path, monkeypatch, capsys
):
    """Dorado's research-only licence is shown and must be accepted before
    tools get downloads it; uninstall removes only the release folder."""
    from pathlib import Path

    release = managed_binary("dorado")
    if release is None:
        pytest.skip("no Dorado release for this host")
    jar_dir = tmp_path / "jartools"
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'jar_directory = "{jar_dir.as_posix()}"\n', encoding="utf-8")
    downloads = []

    def fake_download(url, dest, **kwargs):  # the network boundary
        assert url == release.url and kwargs["expected_sha256"] == release.sha256
        downloads.append(url)
        _runnable_dorado(release, dest)
        return True

    monkeypatch.setattr(
        "wgsextract_cli.core.ref_library.downloads.download_file", fake_download
    )

    row = _row(_json(capsys, "--config", str(cfg), "tools", "list")[1], "dorado")
    assert row["can_install"] and row["license_acceptance_required"]
    assert row["license"]["name"] == release.license.name
    assert "research" in row["note"] and release.license.name in row["note"]

    code, refused = _json(capsys, "--config", str(cfg), "tools", "get", "dorado")
    assert code == 2 and downloads == []
    assert "--accept-license" in refused["error"]["message"]

    code, installed = _json(
        capsys, "--config", str(cfg), "tools", "get", "dorado", "--accept-license"
    )
    assert code == 0 and installed["details"]["license"]["url"] == release.license.url
    folder = jar_dir / "dorado"
    assert Path(installed["details"]["path"]) == folder / release.executable
    assert sorted(p.name for p in folder.iterdir()) == [release.installed]
    if sys.platform != "win32":  # links inside the release only
        lib = folder / release.installed / "lib"
        assert (lib / "libtorch.so").resolve() == (lib / "libtorch.so.2").resolve()
        assert not (lib / "libcudnn.so").is_symlink()
    clear_tool_caches()

    row = _row(_json(capsys, "--config", str(cfg), "tools", "list")[1], "dorado")
    assert row["status"] == "installed" and row["can_uninstall"]

    # A reinstall replaces the release in place.
    code, _ = _json(
        capsys, "--config", str(cfg), "tools", "get", "dorado", "--accept-license"
    )
    assert code == 0 and sorted(p.name for p in folder.iterdir()) == ["release"]

    (folder / "my-models").mkdir()
    code, _ = _json(capsys, "--config", str(cfg), "tools", "remove", "dorado")
    assert code == 0
    assert [p.name for p in folder.iterdir()] == ["my-models"]


def test_dorado_pins_a_verified_release_for_each_supported_platform():
    """One pinned, licence-gated Dorado release per platform ONT builds for."""
    releases = MANAGED_BINARIES["dorado"]

    assert sorted(releases) == ["linux-64", "linux-aarch64", "osx-arm64", "win-64"]
    for release in releases.values():
        assert release.url.startswith("https://cdn.oxfordnanoportal.com/")
        assert len(release.sha256) == 64 and release.license is not None
        assert release.executable.startswith(release.installed + "/")


def test_a_release_that_writes_outside_its_folder_is_refused(
    host, tmp_path, monkeypatch, capsys
):
    """A member path escaping the release folder stops the install; nothing
    is written outside."""
    import zipfile

    release = managed_binary("dorado")
    if release is None or not release.url.endswith(".zip"):
        pytest.skip("this host's Dorado release isn't a zip")
    jar_dir = tmp_path / "jartools"
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'jar_directory = "{jar_dir.as_posix()}"\n', encoding="utf-8")

    def fake_download(url, dest, **_kwargs):  # the network boundary
        with zipfile.ZipFile(dest, "w") as bundle:
            bundle.writestr(f"{release.unpack}../../escaped.txt", b"no")
        return True

    monkeypatch.setattr(
        "wgsextract_cli.core.ref_library.downloads.download_file", fake_download
    )
    code, document = _json(
        capsys, "--config", str(cfg), "tools", "get", "dorado", "--accept-license"
    )

    assert code != 0 and "unsafe path" in document["error"]["message"]
    assert not (tmp_path / "escaped.txt").exists()
    assert not (jar_dir / "escaped.txt").exists()


def test_2682_parallel_check_all_dependencies_preserves_order_and_emits_progress(
    host, tmp_path, monkeypatch
):
    """Parallel tool probes preserve exact deterministic order even when later
    tools complete first, and emit structured progress updates."""
    from wgsextract_cli.core import dependency_checks, execution_context
    from wgsextract_cli.core.operation_signals import ProgressEvent

    # Model parallel admission even when the test itself has a one-core lease.
    monkeypatch.setattr(os, "cpu_count", lambda: 2)
    mandatory = ["samtools", "bcftools", "bwa"]
    optional = ["minimap2", "fastp", "fastqc", "delly"]
    all_probed = [*mandatory, *optional]
    samtools_started = tmp_path / "samtools.started"
    delly_done = tmp_path / "delly.done"

    # Real child processes prove concurrent execution across workers: samtools
    # announces its start and waits for delly to finish, so delly completes
    # before samtools yet output order remains deterministic.
    python_tool(
        host,
        "samtools",
        "import pathlib, time\n"
        f"pathlib.Path({str(samtools_started)!r}).write_text('1', encoding='utf-8')\n"
        f"marker = pathlib.Path({str(delly_done)!r})\n"
        "deadline = time.monotonic() + 10\n"
        "while not marker.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.005)\n"
        "assert marker.exists(), 'delly did not run concurrently with samtools'\n"
        "print('samtools 1.24')\n",
    )
    python_tool(
        host,
        "delly",
        "import pathlib, time\n"
        f"started = pathlib.Path({str(samtools_started)!r})\n"
        "deadline = time.monotonic() + 10\n"
        "while not started.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.005)\n"
        f"pathlib.Path({str(delly_done)!r}).write_text('1', encoding='utf-8')\n"
        "print('Delly version: v2.8.2')\n",
    )
    for tool in ("bcftools", "bwa", "minimap2", "fastp", "fastqc"):
        _echo_tool(host, tool, f"{tool} 1.0")
    clear_tool_caches()

    events: list[ProgressEvent] = []
    with execution_context.bound(progress=events.append):
        results = dependency_checks.check_all_dependencies(mandatory, optional)

    assert [row["name"] for row in results["mandatory"]] == [
        "WGSExtract-cli",
        "Python Runtime",
        *mandatory,
    ]
    assert [row["name"] for row in results["optional"]] == optional
    assert results["mandatory"][2]["version"] == "samtools 1.24"
    assert results["optional"][-1]["version"] == "Delly version: v2.8.2"
    assert events
    assert all(event.stage == "probe" for event in events)
    assert all(event.step in {"mandatory", "optional"} for event in events)
    fractions = [event.fraction for event in events if event.fraction is not None]
    assert fractions == sorted(fractions)
    assert fractions[-1] == pytest.approx(1.0)
    assert f"({len(all_probed)}/{len(all_probed)})" in events[-1].message


def test_2682_parallel_check_all_dependencies_isolates_timeouts_and_errors(
    host, monkeypatch
):
    """A single tool probe timeout or OSError marks only that tool as an error
    without failing or reordering the remaining probes."""
    from wgsextract_cli.core import dependency_checks, process_registry

    for tool in ("samtools", "bcftools", "bwa", "minimap2"):
        _echo_tool(host, tool, f"{tool} 1.24")
    clear_tool_caches()

    real_run = process_registry.run_captured_pipes

    def flaky_probe(cmd, **kwargs):
        exe = Path(cmd[0]).stem.lower()
        if exe == "bcftools":
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 60))
        if exe == "bwa":
            raise OSError("permission denied")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(process_registry, "run_captured_pipes", flaky_probe)

    results = dependency_checks.check_all_dependencies(
        ["samtools", "bcftools", "bwa"], ["minimap2"]
    )

    by_name = {row["name"]: row for row in results["mandatory"] + results["optional"]}
    assert list(by_name) == [
        "WGSExtract-cli",
        "Python Runtime",
        "samtools",
        "bcftools",
        "bwa",
        "minimap2",
    ]
    assert by_name["samtools"]["path"] is not None
    assert by_name["samtools"]["version"] == "samtools 1.24"
    assert by_name["bcftools"]["path"] is None
    assert by_name["bcftools"]["runtime"] == "missing"
    assert by_name["bcftools"]["version"].startswith("Error: bcftools")
    assert by_name["bwa"]["path"] is None
    assert by_name["bwa"]["runtime"] == "missing"
    assert by_name["bwa"]["version"] == "Error: permission denied"
    assert by_name["minimap2"]["path"] is not None
    assert by_name["minimap2"]["version"] == "minimap2 1.24"


@pytest.mark.parametrize(
    ("tool", "reason"),
    [
        (
            "pharmcat_python",
            "the PharmCAT Pixi environment does not provide it for this platform",
        ),
        (
            "cyrius",
            "the Cyrius Pixi environment does not provide it for this platform",
        ),
    ],
)
def test_2964_environment_excluding_host_is_not_offered_for_install(
    host, fake_pixi, capsys, monkeypatch, tool, reason
):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    env = PIXI_TOOL_ENVS[tool]
    fake_pixi.env(env, installed=False)
    fake_pixi.set(
        info_stdout=json.dumps(
            {
                "platform": "linux-aarch64",
                "environments_info": [
                    {
                        "name": env,
                        "platforms": [{"name": "linux-64", "subdir": "linux-64"}],
                    }
                ],
            }
        ),
        list_stdout="unsupported-platform",
        list_returncode=1,
    )

    assert pixi_tools.locked_for_platform(tool) is False
    host_is_arm64.cache_clear()
    try:
        _, document = _json(capsys, "tools", "list")
    finally:
        host_is_arm64.cache_clear()
    row = _row(document, tool)
    assert row["status"] == "unavailable"
    assert row["can_install"] is False
    assert row["note"] == f"{tool} isn't available on Linux ARM64: {reason}."


def test_2966_linux_arm_optional_tools_are_offered_from_shipped_lock(
    host, fake_pixi, capsys, monkeypatch
):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    tools = ("pharmcat_python", "cyrius", "sniffles")
    envs = [PIXI_TOOL_ENVS[tool] for tool in tools]
    for env in envs:
        fake_pixi.env(env, installed=False)
    fake_pixi.set(
        info_stdout=json.dumps(
            {
                "platform": "linux-aarch64",
                "environments_info": [
                    {
                        "name": env,
                        "platforms": [
                            {"name": "linux-aarch64", "subdir": "linux-aarch64"}
                        ],
                    }
                    for env in envs
                ],
            }
        ),
    )
    for tool in tools:
        assert pixi_tools.locked_for_platform(tool) is True
    host_is_arm64.cache_clear()
    try:
        _, document = _json(capsys, "tools", "list")
    finally:
        host_is_arm64.cache_clear()
    for tool in tools:
        row = _row(document, tool)
        assert row["status"] != "unavailable"
        assert row["can_install"] is True


@pytest.fixture
def lock_longphase(tmp_path, host, fake_pixi, monkeypatch):
    """A Linux ARM64 workspace whose uninstalled phasing environment locks
    WhatsHap and the given LongPhase build."""
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "pixi.toml").write_text("", encoding="utf-8")
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: root)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    prefix = fake_pixi.env("phasing", locked=("whatshap", "longphase"), installed=False)
    fake_pixi.set(
        manifest=str(root / "pixi.toml"),
        info_stdout=json.dumps(
            {
                "platform": "linux-aarch64",
                "environments_info": [
                    {
                        "name": "phasing",
                        "prefix": str(prefix),
                        "platforms": [
                            {"name": "linux-aarch64", "subdir": "linux-aarch64"}
                        ],
                    }
                ],
            }
        ),
    )

    def write(version: str, build: str) -> None:
        channel = "https://conda.anaconda.org/bioconda"
        (root / "pixi.lock").write_text(
            "version: 7\n"
            "environments:\n"
            "  phasing:\n"
            "    packages:\n"
            "      linux-64:\n"
            f"      - conda: {channel}/linux-64/longphase-2.1.1-h02b7777_0.conda\n"
            "      linux-aarch64:\n"
            f"      - conda: {channel}/linux-aarch64/longphase-{version}-{build}.conda\n"
            f"      - conda: {channel}/linux-aarch64/whatshap-2.8-py313_1.conda\n"
            "packages: []\n",
            encoding="utf-8",
        )

    host_is_arm64.cache_clear()
    yield write
    host_is_arm64.cache_clear()


def test_2971_the_locked_broken_longphase_is_not_offered_for_install(
    lock_longphase, fake_pixi, capsys
):
    lock_longphase("2.1.1", "h02b7777_0")

    _, document = _json(capsys, "tools", "list")
    row = _row(document, "longphase")
    assert (row["status"], row["can_install"]) == ("unavailable", False)
    assert "build h02b7777_0 is unavailable on Linux ARM64" in row["note"]
    assert row["note"].endswith("/issues/2971.")
    assert _row(document, "whatshap")["can_install"] is True

    code, refused = _json(capsys, "tools", "get", "longphase")
    assert code != 0
    assert row["note"] in json.dumps(refused)
    assert not fake_pixi.installed("phasing")


@pytest.mark.parametrize(
    ("version", "build"), [("2.1.1", "h02b7777_1"), ("2.1.2", "h02b7777_0")]
)
def test_2971_a_relocked_longphase_is_offered_again(
    lock_longphase, capsys, version, build
):
    lock_longphase("2.1.1", "h02b7777_0")
    _json(capsys, "tools", "list")
    lock_longphase(version, build)

    _, document = _json(capsys, "tools", "list")
    row = _row(document, "longphase")
    assert (row["status"], row["can_install"]) == ("missing", True)


posix_path_tool = pytest.mark.skipif(
    HOST_IS_WINDOWS, reason="PATH lookup as Linux can't find a batch file"
)


@posix_path_tool
def test_2971_a_longphase_installed_between_reports_is_found(lock_longphase, host):
    from wgsextract_cli.core.dependency_checks import check_all_dependencies

    def report() -> dict:
        return check_all_dependencies([], ["longphase"])["optional"][0]

    lock_longphase("2.1.1", "h02b7777_0")
    assert report()["path"] is None
    # No cache clearing: a server process outlives an install in a terminal.
    working = _echo_tool(host, "longphase", "LongPhase Ver 2.1.1")

    row = report()
    assert (row["path"], row["version"]) == (str(working), "LongPhase Ver 2.1.1")


@posix_path_tool
def test_2971_a_working_longphase_does_not_unlock_the_broken_install(
    lock_longphase, host, fake_pixi, capsys
):
    from wgsextract_cli.commands.call.phasing import choose_phaser

    lock_longphase("2.1.1", "h02b7777_0")
    working = _echo_tool(host, "longphase", "LongPhase Ver 2.1.1")
    clear_tool_caches()

    code, refused = _json(capsys, "tools", "get", "longphase")
    assert "build h02b7777_0 is unavailable on Linux ARM64" in json.dumps(refused)
    assert "/issues/2971." in json.dumps(refused)
    assert code != 0 and not fake_pixi.installed("phasing")

    _, document = _json(capsys, "tools", "list")
    row = _row(document, "longphase")
    assert (row["status"], row["path"]) == ("installed", str(working))
    assert choose_phaser(None, "ont") == "longphase"


def _conda_longphase(prefix: Path, build: str) -> Path:
    """LongPhase in ``prefix`` as conda installs it, with its package record."""
    record = prefix / "conda-meta" / f"longphase-2.1.1-{build}.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(
        json.dumps(
            {
                "name": "longphase",
                "version": "2.1.1",
                "build": build,
                "subdir": "linux-aarch64",
            }
        ),
        encoding="utf-8",
    )
    return _echo_tool(prefix / "bin", "longphase", "LongPhase Ver 2.1.1")


@posix_path_tool
def test_2971_a_broken_longphase_on_path_is_reported_after_a_repaired_install(
    lock_longphase, host, fake_pixi, tmp_path, capsys, monkeypatch
):
    from wgsextract_cli.commands.call.phasing import choose_phaser
    from wgsextract_cli.core.errors import WGSExtractError

    lock_longphase("2.1.1", "h02b7777_1")
    _conda_longphase(fake_pixi.root / "envs" / "phasing", "h02b7777_1")
    broken = _conda_longphase(tmp_path / "conda", "h02b7777_0")
    monkeypatch.setenv("PATH", os.pathsep.join([str(broken.parent), str(host)]))
    clear_tool_caches()

    _, document = _json(capsys, "tools", "list")
    row = _row(document, "longphase")
    assert row["path"] is None and "h02b7777_0" in row["version"]
    assert (row["status"], row["can_install"]) == ("missing", True)

    code, conflict = _json(capsys, "tools", "get", "longphase")
    assert code != 0 and fake_pixi.installed("phasing")
    message = conflict["error"]["message"]
    assert str(broken) in message and "/issues/2971." in message
    assert "off PATH" in message
    with pytest.raises(WGSExtractError, match="h02b7777_0 is unavailable"):
        choose_phaser(None, "ont")

    # The remedy the message names.
    monkeypatch.setenv("PATH", str(host))
    clear_tool_caches()
    code, installed = _json(capsys, "tools", "get", "longphase")
    assert code == 0 and "-e phasing" in installed["details"]["path"]
    assert choose_phaser(None, "ont") == "longphase"


@posix_path_tool
@pytest.mark.parametrize("build", ["h02b7777_0", "h02b7777_1"])
@pytest.mark.parametrize("lock", [None, "not: [a lock"])
def test_2971_an_unknown_lock_ignores_the_installed_longphase(
    lock_longphase, host, tmp_path, monkeypatch, lock, build
):
    from wgsextract_cli.core.optional_tools import unavailable_reason

    if lock is not None:
        (tmp_path / "checkout" / "pixi.lock").write_text(lock, encoding="utf-8")
    executable = _conda_longphase(tmp_path / "conda", build)
    monkeypatch.setenv("PATH", os.pathsep.join([str(executable.parent), str(host)]))
    clear_tool_caches()

    assert unavailable_reason("longphase") is None
