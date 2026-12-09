"""Validate the local macOS build gate status and pinned weight inputs."""

from __future__ import annotations

import hashlib
import io
import shutil
import subprocess
import sys
import tarfile
from base64 import b64encode
from functools import partial
from pathlib import Path

import pytest

from scripts import ci_certify_macos
from scripts.ci_certifications import publish_certification
from scripts.ci_release_gate import MACOS_BUILD_GATES
from tests.test_github_actions_policy import WORKFLOWS

CI_POLICY = True


@pytest.mark.parametrize("member", ["regular", "symlink", "tampered"])
def test_extract_deepvariant_weights_only_uses_regular_pinned_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str
) -> None:
    monkeypatch.chdir(tmp_path)
    weight = b"fixture model"
    weight_hash = hashlib.sha256(weight).hexdigest()
    pin = ci_certify_macos.WEIGHTS_PIN
    pin.parent.mkdir(parents=True)
    pin.write_text(f"{weight_hash}  wgs.dvw\n{weight_hash}  ont_r104.dvw\n")
    archive = tmp_path / "asset.tar.gz"
    with tarfile.open(archive, "w:gz") as packed:
        data = weight if member != "tampered" else b"unexpected bytes"
        info = tarfile.TarInfo("asset/wgs.dvw")
        if member == "symlink":
            info.type = tarfile.SYMTYPE
            info.linkname = "/outside/archive"
            packed.addfile(info)
        else:
            info.size = len(data)
            packed.addfile(info, io.BytesIO(data))
        packed.addfile(tarfile.TarInfo("../unexpected"))
    output = tmp_path / "weights"
    if member == "regular":
        ci_certify_macos.extract_deepvariant_weights(archive, output, "asset")
        assert list(output.iterdir()) == [output / "wgs.dvw"]
        assert (output / "wgs.dvw").read_bytes() == weight
    else:
        with pytest.raises(ValueError, match="nonregular|SHA-256 mismatch"):
            ci_certify_macos.extract_deepvariant_weights(archive, output, "asset")
    assert not (tmp_path / "unexpected").exists()


@pytest.mark.parametrize("drift", ["none", "converter", "image", "provenance"])
def test_certify_macos_build_gates_reuses_passed_and_checks_deepvariant_provenance(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], drift: str
) -> None:
    repo, sha, built_sha = "WGSExtract/wgsextract-cli", "a" * 40, "b" * 40
    url = f"https://github.com/{repo}/releases/download/macos-deepvariant-5/wgse-deepvariant-weights-1.10.0-wgs.tar.gz"
    aligners, deepvariant, clair3 = MACOS_BUILD_GATES
    hashes = {aligners: "a" * 64, deepvariant: "b" * 64, clair3: "c" * 64}
    monkeypatch.setattr(ci_certify_macos, "build_input_hashes", lambda *_: hashes)
    monkeypatch.setattr(ci_certify_macos, "certified_build_gates", lambda *_: {clair3})
    monkeypatch.setattr(
        ci_certify_macos, "satisfied_build_gates", lambda *_: {aligners: 123}
    )

    def api(endpoint: str):
        path, _, commit = endpoint.removeprefix(f"repos/{repo}/").partition("?ref=")
        if path == "releases?per_page=100":
            return [
                {
                    "tag_name": "macos-deepvariant-5",
                    "body": (
                        ""
                        if drift == "provenance"
                        else f"Built from native/deepvariant at {built_sha} by https://github.com/{repo}/actions/runs/123.\n"
                    ),
                    "target_commitish": "main",
                    "assets": [
                        {"name": url.rsplit("/", 1)[1], "browser_download_url": url}
                    ],
                }
            ]
        if path == "actions/runs/123":
            return {
                "id": 123,
                "head_repository": {"full_name": repo},
                "path": f".github/workflows/{deepvariant}",
                "status": "completed",
                "conclusion": "success",
                "head_sha": built_sha,
                "run_attempt": 1,
            }
        assert commit in (sha, built_sha), endpoint
        if path == "contents/native/deepvariant/convert_weights.py":
            blob = "d" if drift == "converter" and commit == sha else "c"
            return {"sha": blob * 40, "type": "file"}
        assert path == f"contents/.github/workflows/{deepvariant}", endpoint
        digest = "f" if drift == "image" and commit == sha else "e"
        # Changes elsewhere in the workflow must not invalidate the weights.
        source = f"# {commit}\nenv:\n  DEEPVARIANT_IMAGE: model@sha256:{digest * 64}\n"
        return {
            "type": "file",
            "encoding": "base64",
            "content": b64encode(source.encode()).decode(),
        }

    monkeypatch.setattr(ci_certify_macos, "gh_api", api)
    events = []

    def build(
        commit: str, workflow: str, workers: int, *, weights_url: str
    ) -> tuple[str, str]:
        assert commit == sha and workers == 2 and weights_url == url
        events.append(workflow)
        return "14.0", "log"

    def post(repository: str, commit: str, context: str, state: str, description: str):
        assert (repository, commit, context) == (repo, sha, "macos_deepvariant")
        if state == "success":
            assert description == f"sha256:{hashes[deepvariant]} minos:14.0"
        events.append(state)

    monkeypatch.setattr(ci_certify_macos, "run_macos_build_gate", build)
    monkeypatch.setattr(
        ci_certify_macos,
        "publish_certification",
        partial(publish_certification, post=post),
    )
    result = ci_certify_macos.certify_macos_build_gates(
        repo, sha, 2, lambda: events.append("tag")
    )
    console = capsys.readouterr()
    assert f"Skipping {aligners}: successful run 123" in console.out
    assert f"Skipping {clair3}: valid exact-tag status" in console.out
    if drift == "none":
        assert result
        assert events == ["pending", deepvariant, "tag", "success"]
    else:
        assert not result
        assert events == ["pending", "error"]
        assert "hosted CI covers this gate" in console.err
        assert (
            "No unique build provenance"
            if drift == "provenance"
            else "differs from the published WGS weights build"
        ) in console.err


def test_clair3_recipe_rejects_mach_o_without_following_dependency_symlinks() -> None:
    recipe_build = WORKFLOWS.parents[1] / "packaging/wgse-clair3/build.sh"
    source = recipe_build.read_text(encoding="utf-8")
    assert 'file_types=$(find "$PREFIX" -type f -exec file -b {} +)' in source
    assert (
        """if grep 'Mach-O' <<< "$file_types"; then
    echo 'wgse-clair3 must not ship Mach-O files' >&2
    exit 1
fi"""
        in source
    )


@pytest.fixture
def macos_gate_bash() -> str:
    if sys.platform == "win32":
        pytest.skip(
            "macOS gate fixtures need POSIX paths and tools; "
            "Windows bash.exe can be a WSL launcher"
        )
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("macOS gate fixtures require Bash")
    return bash


@pytest.mark.parametrize("mach_o", [False, True])
def test_clair3_build_gate_checks_package_before_reporting_minos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, macos_gate_bash: str, mach_o: bool
) -> None:
    fake_file = tmp_path / "file"
    fake_file.write_text(
        '#!/bin/bash\n[[ $1 == -b && $2 == -E ]] || exit 1\nshift 2\ncat "$@"\n'
    )
    fake_file.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    payload = tmp_path / "shipped-file"
    # The fixture stands in for file(1)'s classification of the extracted file.
    payload.write_text(
        "Mach-O 64-bit arm64 executable\n" if mach_o else "shell script\n"
    )
    out = tmp_path / "output"
    script = """
pixi() {
    shift 5  # Skip the Pixi wrapper and rattler-build executable.
    case $1 in
        build)
            mkdir -p "$out/conda/osx-arm64"
            touch "$out/conda/osx-arm64/wgse-clair3-fixture.conda"
            ;;
        package)
            [[ $2 == extract && $3 == --dest && -f $5 ]] || return 1
            cp "$payload" "$4/"
            ;;
        *) return 1 ;;
    esac
}
payload=$2
source scripts/macos-build/clair3.sh "$1"
"""
    result = subprocess.run(
        [macos_gate_bash, "-c", script, "bash", out.as_posix(), payload.as_posix()],
        capture_output=True,
        text=True,
        check=False,
    )
    report = out / "minos.txt"
    if mach_o:
        assert result.returncode != 0
        assert "wgse-clair3 package must not ship Mach-O files" in result.stderr
        assert not report.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert report.read_text() == "n/a\n"


@pytest.mark.parametrize(
    ("links", "minos", "error"),
    [
        ("/usr/lib/libSystem.B.dylib", "13.0", ""),
        ("/usr/lib/libSystem.B.dylib", "27.0", "exceeds 13.0"),
        ("/usr/lib/libSystem.B.dylib", "", "expected one LC_BUILD_VERSION minos"),
        ("/opt/homebrew/lib/libfoo.dylib", "13.0", "links a non-system library"),
    ],
)
def test_shared_macos_binary_checks_links_and_minimum_os(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    macos_gate_bash: str,
    links: str,
    minos: str,
    error: str,
) -> None:
    fake_otool = tmp_path / "otool"
    fake_otool.write_text(
        r"""#!/bin/bash
case $1 in
    -L) printf 'fixture:\n\t%s (compatibility version 1.0.0)\n' "$FIXTURE_LINKS" ;;
    -l) printf 'Load command 1\n      cmd LC_BUILD_VERSION\n    minos %s\n' "$FIXTURE_MINOS" ;;
    *) exit 1 ;;
esac
"""
    )
    fake_otool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.setenv("FIXTURE_LINKS", links)
    monkeypatch.setenv("FIXTURE_MINOS", minos)
    report = tmp_path / "minos.txt"
    script = """
set -eu -o pipefail
source scripts/macos-build/common.sh
export MACOSX_DEPLOYMENT_TARGET=13.0
check_macos_binary fixture "$1"
"""
    result = subprocess.run(
        [macos_gate_bash, "-c", script, "bash", report.as_posix()],
        capture_output=True,
        text=True,
        check=False,
    )
    if error:
        assert result.returncode != 0
        assert error in result.stderr
        assert not report.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert report.read_text() == "13.0\n"
