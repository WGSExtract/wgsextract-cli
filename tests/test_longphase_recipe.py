"""LongPhase dependency declarations shared by the two Linux ARM64 locks."""

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

RECIPE = Path(__file__).resolve().parents[1] / "packaging/longphase/recipe.yaml"


@pytest.fixture(scope="module")
def longphase_recipe() -> dict[str, Any]:
    return yaml.safe_load(RECIPE.read_text(encoding="utf-8"))


def test_3244_longphase_declares_openssl3_host_dependency(longphase_recipe):
    # Bundled HTSlib links crypto directly; libcurl's transitive dependency
    # does not provide LongPhase with OpenSSL's runtime export.
    assert "openssl ==3.6.5" in longphase_recipe["requirements"]["host"]


def test_3244_longphase_accepts_both_openmp_providers(longphase_recipe):
    requirements = longphase_recipe["requirements"]
    runtime = requirements.get("run", [])
    assert "_openmp_mutex >=4.5" in runtime
    # Clair3 supplies libgomp.so.1 through LLVM, not the GNU libgomp package.
    assert not any(spec.split()[0] == "libgomp" for spec in runtime)


def test_3244_longphase_rejects_undeclared_linked_libraries(longphase_recipe):
    linking = longphase_recipe["build"].get("dynamic_linking", {})
    assert linking.get("overlinking_behavior") == "error"


@pytest.fixture
def configure_longphase(tmp_path):
    """Exercise build.sh at its configure boundary, without compiling anything."""
    header = tmp_path / "jemalloc/include/jemalloc/internal/jemalloc_internal_defs.h"
    header.parent.mkdir(parents=True)
    configure = tmp_path / "configure"
    configure.write_text(
        "#!/usr/bin/env bash\n"
        "set -eu\n"
        'printf "%s\\n" "$@" > configure-arguments.txt\n'
        "if [[ -f header-override ]]; then\n"
        "  cp header-override jemalloc/include/jemalloc/internal/jemalloc_internal_defs.h\n"
        "else\n"
        "  page=12\n"
        '  for arg in "$@"; do\n'
        "    if [[ $arg == --with-lg-page=16 ]]; then page=16; fi\n"
        "  done\n"
        '  printf "#define LG_PAGE %s\\n#define LG_HUGEPAGE 21\\n" "$page" '
        "> jemalloc/include/jemalloc/internal/jemalloc_internal_defs.h\n"
        "fi\n",
        encoding="utf-8",
    )
    configure.chmod(0o755)

    def run(target, generated_header=None):
        if generated_header is not None:
            (tmp_path / "header-override").write_text(
                generated_header, encoding="utf-8"
            )
        result = subprocess.run(
            [
                "bash",
                "-c",
                "sed() { :; }; patch() { :; }; autoreconf() { :; }; "
                "make() { touch make-called; }; install() { touch install-called; }; "
                'export -f sed patch autoreconf make install; exec bash "$1"',
                "longphase-build-test",
                str(RECIPE.parent / "build.sh"),
            ],
            cwd=tmp_path,
            env={
                **os.environ,
                "target_platform": target,
                "PREFIX": str(tmp_path / "prefix"),
                "RECIPE_DIR": str(RECIPE.parent),
                "CPU_COUNT": "1",
                "CC": "unused",
                "CXX": "unused",
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
        arguments = (
            (tmp_path / "configure-arguments.txt")
            .read_text(encoding="utf-8")
            .splitlines()
        )
        return result, arguments, (tmp_path / "make-called").exists()

    return run


@pytest.mark.skipif(os.name == "nt", reason="Linux recipe shell boundary")
def test_3244_arm64_configures_64k_and_logs_huge_pages(configure_longphase):
    result, arguments, built = configure_longphase("linux-aarch64")
    assert result.returncode == 0, result.stderr
    assert "--with-lg-page=16" in arguments
    assert not any(arg.startswith("--with-lg-hugepage") for arg in arguments)
    assert "LG_PAGE=16" in result.stdout
    assert "LG_HUGEPAGE=21" in result.stdout
    assert built


@pytest.mark.skipif(os.name == "nt", reason="Linux recipe shell boundary")
def test_3244_x86_keeps_upstream_page_configuration(configure_longphase):
    result, arguments, built = configure_longphase("linux-64", "#define LG_PAGE 12\n")
    assert result.returncode == 0, result.stderr
    assert not any(arg.startswith("--with-lg-page") for arg in arguments)
    assert not any(arg.startswith("--with-lg-hugepage") for arg in arguments)
    assert built


@pytest.mark.skipif(os.name == "nt", reason="Linux recipe shell boundary")
@pytest.mark.parametrize("huge_page", [16, 29])
def test_3244_arm64_retains_valid_detected_huge_page_size(
    configure_longphase, huge_page
):
    result, _, built = configure_longphase(
        "linux-aarch64", f"#define LG_PAGE 16\n#define LG_HUGEPAGE {huge_page}\n"
    )
    assert result.returncode == 0, result.stderr
    assert f"LG_HUGEPAGE={huge_page}" in result.stdout
    assert built


@pytest.mark.skipif(os.name == "nt", reason="Linux recipe shell boundary")
@pytest.mark.parametrize(
    "header",
    [
        "#define LG_PAGE 12\n#define LG_HUGEPAGE 21\n",
        "#define LG_PAGE 16\n#define LG_HUGEPAGE 15\n",
        "#define LG_PAGE 16\n#define LG_HUGEPAGE 0\n",
        "#define LG_HUGEPAGE 21\n",
        "#define LG_PAGE 16\n",
        "#define LG_PAGE sixteen\n#define LG_HUGEPAGE 21\n",
        "#define LG_PAGE 16\n#define LG_HUGEPAGE unknown\n",
        "#define LG_PAGE 16\n#define LG_PAGE 16\n#define LG_HUGEPAGE 21\n",
    ],
    ids=[
        "wrong-base",
        "too-small-huge",
        "zero-huge",
        "missing-base",
        "missing-huge",
        "malformed-base",
        "malformed-huge",
        "duplicate-base",
    ],
)
def test_3244_arm64_rejects_invalid_generated_page_header(configure_longphase, header):
    result, _, built = configure_longphase("linux-aarch64", header)
    assert result.returncode != 0
    assert "Invalid ARM64 jemalloc page configuration" in result.stderr
    assert not built
