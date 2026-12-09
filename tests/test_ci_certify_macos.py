"""Validate the local macOS build gate status and pinned weight inputs."""

from __future__ import annotations

import hashlib
import io
import tarfile
from pathlib import Path

import pytest

from scripts import ci_certify_macos
from scripts.ci_release_gate import MACOS_BUILD_GATES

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


def test_certify_macos_build_gates_reuses_passed_and_attests_only_after_tag_recheck(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, sha = "owner/repo", "a" * 40
    aligners, deepvariant, clair3 = MACOS_BUILD_GATES
    hashes = {aligners: "a" * 64, deepvariant: "b" * 64, clair3: "c" * 64}
    monkeypatch.setattr(ci_certify_macos, "build_input_hashes", lambda *_: hashes)
    monkeypatch.setattr(ci_certify_macos, "certified_build_gates", lambda *_: {clair3})
    monkeypatch.setattr(
        ci_certify_macos, "satisfied_build_gates", lambda *_: {aligners: 123}
    )
    monkeypatch.setattr(
        ci_certify_macos, "deepvariant_weights_url", lambda _: "fixture-url"
    )
    events = []

    def build(
        commit: str, workflow: str, workers: int, *, weights_url: str
    ) -> tuple[str, str]:
        assert commit == sha and workers == 2 and weights_url == "fixture-url"
        events.append(workflow)
        return "14.0", "log"

    def publish(repository: str, commit: str, context: str, operation):
        assert repository == repo and commit == sha
        summary, log = operation()
        events.append(context)
        assert summary == f"sha256:{hashes[deepvariant]} minos:14.0"
        return summary, log

    monkeypatch.setattr(ci_certify_macos, "run_macos_build_gate", build)
    monkeypatch.setattr(ci_certify_macos, "publish_certification", publish)
    assert ci_certify_macos.certify_macos_build_gates(
        repo, sha, 2, lambda: events.append("tag")
    )
    assert events == [deepvariant, "tag", "macos_deepvariant"]
    console = capsys.readouterr().out
    assert f"Skipping {aligners}: successful run 123" in console
    assert f"Skipping {clair3}: valid exact-tag status" in console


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
    tmp_path: Path, links: str, minos: str, error: str
) -> None:
    import shutil
    import subprocess

    if not shutil.which("bash"):
        pytest.skip("shared macOS build scripts require Bash")
    report = tmp_path / "minos.txt"
    script = """
set -eu -o pipefail
source scripts/macos-build/common.sh
export MACOSX_DEPLOYMENT_TARGET=13.0
otool() {
    if [[ $1 == -L ]]; then
        printf 'fixture:\\n\\t%s (compatibility version 1.0.0)\\n' "$links"
    else
        printf 'Load command 1\\n      cmd LC_BUILD_VERSION\\n    minos %s\\n' "$minos"
    fi
}
links=$1 minos=$2 check_macos_binary fixture "$3"
"""
    result = subprocess.run(
        ["bash", "-c", script, "bash", links, minos, report.as_posix()],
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
