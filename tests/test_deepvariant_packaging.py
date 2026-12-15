"""Exercise native launcher extraction without building the scientific image."""

import os
import runpy
import shlex
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

PATCHER = (
    Path(__file__).resolve().parents[1]
    / "packaging"
    / "deepvariant-arm64"
    / "patch_launchers.py"
)


@pytest.fixture(scope="module")
def patch_release_script():
    return runpy.run_path(str(PATCHER))["patch_release_script"]


def _parse_nul_command_log(path: Path) -> list[list[str]]:
    raw = path.read_bytes()
    if not raw:
        return []
    tokens = raw.split(b"\0")
    assert tokens[-1] == b""
    tokens = tokens[:-1]
    commands: list[list[str]] = []
    idx = 0
    while idx < len(tokens):
        argc = int(tokens[idx].decode("ascii"))
        idx += 1
        assert idx + argc <= len(tokens)
        commands.append([tok.decode("utf-8") for tok in tokens[idx : idx + argc]])
        idx += argc
    return commands


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("unzip") is None,
    reason="native Linux extractor requires POSIX unzip/symlinks",
)
@pytest.mark.parametrize("valid_archive", [True, False])
def test_native_extractor_handles_spaces_symlinks_and_errors(
    tmp_path, valid_archive, patch_release_script
):
    patch = patch_release_script
    source = (
        "import os, sys\n"
        "zip_path, dest_dir = sys.argv[1:]\n"
        'os.system("unzip -qq " + zip_path + " -d " + dest_dir)\n'
    )
    launcher = tmp_path / "launcher.py"
    launcher.write_text(patch(source), encoding="utf-8")
    archive = tmp_path / "model runfiles.zip"
    destination = tmp_path / "my results"
    if valid_archive:
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("payload", "model")
            link = zipfile.ZipInfo("native module")
            link.create_system = 3
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            bundle.writestr(link, "payload")
    else:
        archive.write_text("invalid zip", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, str(launcher), str(archive), str(destination)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if valid_archive:
        assert result.returncode == 0, result.stderr
        assert (destination / "native module").is_symlink()
        assert (destination / "native module").read_text(encoding="utf-8") == "model"
    else:
        assert result.returncode != 0
        assert "CalledProcessError" in result.stderr


def test_native_extractor_rejects_changed_upstream_scaffold(patch_release_script):
    patch = patch_release_script
    with pytest.raises(ValueError, match="audit before building"):
        patch("unknown upstream extractor")


@pytest.mark.skipif(
    sys.platform != "linux", reason="native Linux build requires GNU host tools"
)
def test_native_build_uses_one_loaded_multistage_image(tmp_path, monkeypatch):
    commands = tmp_path / "docker-commands.bin"
    tools = tmp_path / "tools"
    tools.mkdir()
    stub = tools / "stub"
    stub.write_bytes(
        (
            "#!/bin/sh\n"
            "set -eu\n"
            "tool=${0##*/}\n"
            f"log={shlex.quote(str(commands))}\n"
            'case "$tool" in\n'
            "  uname)\n"
            '    [ "$#" -eq 1 ] || exit 2\n'
            '    case "$1" in\n'
            "      -s) printf 'Linux\\n' ;;\n"
            "      -m) printf 'aarch64\\n' ;;\n"
            "      *) exit 2 ;;\n"
            "    esac\n"
            "    ;;\n"
            "  git)\n"
            '    [ "$#" -ge 1 ] || exit 2\n'
            '    case "$1" in\n'
            "      clone)\n"
            '        [ "$#" -ge 2 ] || exit 2\n'
            '        for arg in "$@"; do dest=$arg; done\n'
            '        mkdir -p "$dest/scripts/build"\n'
            '        : > "$dest/scripts/build/build-prereq-arm64.sh"\n'
            "        printf '%s' 'os.system(\"unzip -qq \" + zip_path + \" -d \" + dest_dir)' "
            '> "$dest/scripts/build/build_release_binaries_arm64.sh"\n'
            "        ;;\n"
            "      rev-parse)\n"
            '        [ "$#" -eq 2 ] || exit 2\n'
            '        case "$2" in\n'
            "          HEAD) printf 'ff2a2a949c8dd244908499ceb6a9fda381fcccf6\\n' ;;\n"
            "          FETCH_HEAD) printf 'd6b15e21323d9d15b347083f1d256ad62998c4cf\\n' ;;\n"
            "          *) exit 2 ;;\n"
            "        esac\n"
            "        ;;\n"
            "      fetch|restore|diff)\n"
            '        [ "$#" -ge 2 ] || exit 2\n'
            "        ;;\n"
            "      *)\n"
            "        exit 2\n"
            "        ;;\n"
            "    esac\n"
            "    ;;\n"
            "  docker)\n"
            '    [ "$#" -ge 1 ] || exit 2\n'
            '    printf \'%s\\0\' "$#" "$@" >> "$log"\n'
            '    case "$1" in\n'
            "      info)\n"
            '        [ "$#" -eq 3 ] && [ "$2" = "--format" ] && [ "$3" = "{{.Architecture}}" ] || exit 2\n'
            "        printf 'aarch64\\n'\n"
            "        ;;\n"
            "      build)\n"
            '        [ "$#" -ge 2 ] || exit 2\n'
            "        ;;\n"
            "      image)\n"
            '        [ "$#" -eq 5 ] && [ "$2" = "inspect" ] && [ "$3" = "--format" ] || exit 2\n'
            '        case "$4" in\n'
            "          '{{.Id}}') printf 'sha256:local-build\\n' ;;\n"
            "          '{{.Os}}/{{.Architecture}}') printf 'linux/arm64\\n' ;;\n"
            "          *) exit 2 ;;\n"
            "        esac\n"
            "        ;;\n"
            "      *)\n"
            "        exit 2\n"
            "        ;;\n"
            "    esac\n"
            "    ;;\n"
            "  *)\n"
            "    exit 2\n"
            "    ;;\n"
            "esac\n"
        ).encode()
    )
    stub.chmod(0o755)
    for tool in ("git", "uname", "docker"):
        (tools / tool).symlink_to(stub)
    (tools / "python3").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])
    work = tmp_path / "build context"
    result = subprocess.run(
        ["bash", str(PATCHER.with_name("build.sh")), str(work)],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    builds = [args for args in _parse_nul_command_log(commands) if args[0] == "build"]
    (build,) = builds
    assert "--load" in build
    assert build[build.index("-t") + 1] == (
        "localhost/wgsextract-deepvariant:1.10.0-arm64"
    )
    dockerfile = Path(build[build.index("-f") + 1])
    assert [
        line
        for line in dockerfile.read_text(encoding="utf-8").splitlines()
        if line.startswith("FROM ")
    ] == ["FROM arm64v8/ubuntu:24.04 AS builder", "FROM builder AS runtime"]
    assert (work / "image-id.txt").read_text(
        encoding="utf-8"
    ).strip() == "sha256:local-build"
