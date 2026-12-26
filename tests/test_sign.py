import hashlib
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path, PureWindowsPath

import pytest

from tests.fake_tool_launchers import expose_tool_fakes, python_tool
from tests.fakes.in_process_cli import run_cli_in_process
from wgsextract_cli import api
from wgsextract_cli.commands.sign import NAMESPACE, _manifest_name, _read_manifest
from wgsextract_cli.core.utils import UsageError, WGSExtractError

pytestmark = pytest.mark.skipif(
    not shutil.which("ssh-keygen"), reason="ssh-keygen not installed"
)


def _create(*paths: Path | str, **options: object) -> api.Result:
    return api.sign.create(
        api.SignCreateParams(paths=tuple(map(Path, paths)), **options)
    )


def _verify(manifest: Path, **options: object) -> api.Result:
    return api.sign.verify(api.SignVerifyParams(manifest=manifest, **options))


@pytest.fixture(scope="session")
def ssh_key_pair(tmp_path_factory: pytest.TempPathFactory) -> Path:
    key = tmp_path_factory.mktemp("sign-key") / "id"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
        check=True,
        timeout=120,
    )
    return key


@pytest.fixture
def ssh_key(tmp_path: Path, ssh_key_pair: Path) -> Path:
    key = tmp_path / ssh_key_pair.name
    shutil.copy(ssh_key_pair, key)  # Preserve the private key's restrictive mode.
    shutil.copy(ssh_key_pair.with_suffix(".pub"), key.with_suffix(".pub"))
    return key


@pytest.fixture
def unrelated_public_key(tmp_path: Path) -> Path:
    # RFC 8032 section 7.1 (TEST 1), encoded in OpenSSH public-key format.
    key = tmp_path / "other.pub"
    key.write_text(
        "ssh-ed25519 "
        "AAAAC3NzaC1lZDI1NTE5AAAAINdamAGCsQq31Uv+08lkBzoO4XLz2qYjJa8CGmj3B1Ea\n",
        encoding="ascii",
    )
    return key


@pytest.fixture
def outputs(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    (data / "sub").mkdir(parents=True)
    (data / "a.txt").write_text("alpha\n", encoding="utf-8")
    (data / "sub" / "b name.vcf").write_text("beta\n", encoding="utf-8")
    return data


def test_signed_manifest_verifies_and_detects_tampering(outputs, ssh_key):
    created = _create(outputs, key=ssh_key)
    manifest = outputs / "SHA256SUMS"
    assert manifest.with_suffix(".sig").exists()
    assert created.metrics == {"files": 2, "signed": True}
    # The manifest is GNU coreutils format.
    if shutil.which("sha256sum"):
        subprocess.run(
            ["sha256sum", "--quiet", "-c", "SHA256SUMS"], cwd=outputs, check=True
        )

    public_key = ssh_key.with_suffix(".pub")
    # SSH comments need not have the same encoding as the key fields.
    key_fields = public_key.read_bytes().split()[:2]
    public_key.write_bytes(b" ".join(key_fields) + b" Pr\xe9nom\n")
    _verify(manifest, public_key=public_key)

    (outputs / "sub" / "b name.vcf").write_text("tampered\n", encoding="utf-8")
    with pytest.raises(api.CommandFailed, match=r"changed: sub/b name\.vcf") as failed:
        _verify(manifest, public_key=public_key)
    assert failed.value.result.metrics["changed_files"] == 1


def test_verify_rejects_other_key_and_edited_manifest(
    outputs, ssh_key, unrelated_public_key
):
    _create(outputs, key=ssh_key)
    manifest = outputs / "SHA256SUMS"

    with pytest.raises(api.CommandFailed, match="Signature verification FAILED"):
        _verify(manifest, public_key=unrelated_public_key)

    # Any edit to the signed manifest invalidates the signature.
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace("a.txt", "a.txt "),
        encoding="utf-8",
    )
    with pytest.raises(api.CommandFailed, match="Signature verification FAILED"):
        _verify(manifest, public_key=ssh_key.with_suffix(".pub"))


@pytest.mark.parametrize("contents", ["", "ssh-ed25519\n"])
def test_1247_verify_reports_truncated_public_key_as_usage_error(
    tmp_path, outputs, ssh_key, contents
):
    _create(outputs, key=ssh_key)
    public_key = tmp_path / "truncated.pub"
    public_key.write_text(contents, encoding="utf-8")

    rc, _, stderr = run_cli_in_process(
        ["sign", "verify", str(outputs / "SHA256SUMS"), "--public-key", str(public_key)]
    )

    assert rc == 2
    assert "--public-key" in stderr and "key data" in stderr


def test_1711_verify_rejects_oversized_ssh_public_key(outputs, ssh_key):
    _create(outputs, key=ssh_key)
    public_key = ssh_key.with_suffix(".pub")
    with public_key.open("ab") as stream:
        stream.write(b" " * (64 * 1024))
    rc, _, stderr = run_cli_in_process(
        ["sign", "verify", str(outputs / "SHA256SUMS"), "--public-key", str(public_key)]
    )
    assert rc == 2
    assert "--public-key" in stderr and "64 KiB" in stderr


def test_verify_fails_when_ssh_keygen_never_exits(
    tmp_path, outputs, ssh_key, monkeypatch
):
    _create(outputs, key=ssh_key)
    manifest = outputs / "SHA256SUMS"
    from wgsextract_cli.commands import sign

    tools = tmp_path / "fake"
    if sys.platform == "win32":
        verifier = python_tool(
            tools,
            "ssh-keygen",
            "import sys, time\n"
            "print('incorrect signature', file=sys.stderr, flush=True)\n"
            "time.sleep(60)\n",
        )
        monkeypatch.setattr(sign, "windows_verifier", lambda: verifier)
        timeout = 1.0
    else:
        tools.mkdir(parents=True, exist_ok=True)
        verifier = tools / "ssh-keygen"
        sleep_bin = shlex.quote(shutil.which("sleep") or "/bin/sleep")
        verifier.write_text(
            f"#!/bin/sh\nprintf 'incorrect signature\\n' >&2\nexec {sleep_bin} 60\n",
            encoding="utf-8",
            newline="\n",
        )
        verifier.chmod(0o755)
        expose_tool_fakes(monkeypatch, tools, "ssh-keygen")
        timeout = 0.25
    monkeypatch.setattr(sign, "VERIFY_TIMEOUT_SECONDS", timeout)
    with pytest.raises(api.CommandFailed, match="incorrect signature") as failed:
        _verify(manifest, public_key=ssh_key.with_suffix(".pub"))
    assert "ssh-keygen" in str(failed.value) and "did not finish" in str(failed.value)


def _git_ssh_folder() -> Path:
    for variable in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        if root := os.environ.get(variable):
            folder = Path(root) / "Git" / "usr" / "bin"
            if (folder / "ssh-keygen.exe").is_file():
                return folder
    pytest.skip("Git for Windows' OpenSSH is not in Program Files")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows verifier discovery")
@pytest.mark.parametrize("fallback", [True, False])
def test_1358_verify_skips_openssh_that_hangs_above_8kib(
    tmp_path, outputs, monkeypatch, request, fallback
):
    for index in range(120):
        (outputs / f"part-{index:03d}-chunk.txt").write_text(
            "sample\n", encoding="utf-8"
        )
    _create(outputs)
    manifest = outputs / "SHA256SUMS"
    working = _git_ssh_folder() if fallback else None
    if working:
        signer = working / "ssh-keygen.exe"
        key: Path = request.getfixturevalue("ssh_key")
        subprocess.run(
            [signer, "-Y", "sign", "-n", NAMESPACE, "-f", key, manifest],
            check=True,
            timeout=10,
        )
        public_key = key.with_suffix(".pub")
    else:
        # Discovery must fail before reading the signature, with no real signer.
        manifest.with_suffix(".sig").touch()
        public_key = None
    broken = tmp_path / "broken"
    broken.mkdir()
    for name in ("ssh-keygen.exe", "ssh.exe"):
        (broken / name).touch()
    real_run = subprocess.run

    def run(cmd, **kwargs):
        exe = Path(cmd[0])
        if exe.parent == broken:
            if exe.name == "ssh.exe":
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="OpenSSH_for_Windows_9.5p2\n"
                )
            if len(kwargs["stdin"].read(8193)) > 8192:
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return real_run(cmd, **kwargs)

    folders = [broken]
    if working:
        folders.append(working)
    # Isolate discovery from the host's system installs without changing the
    # environment of the real verifier subprocess.
    from wgsextract_cli.commands import sign

    real_discovery = sign.windows_verifier

    def discover():
        with monkeypatch.context() as isolated:
            isolated.setenv("SystemRoot", str(tmp_path))
            for variable in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
                isolated.delenv(variable, raising=False)
            isolated.setenv("PATH", ";".join(map(str, folders)))
            isolated.setattr(subprocess, "run", run)
            return real_discovery()

    monkeypatch.setattr(sign, "windows_verifier", discover)

    if fallback:
        verified = _verify(manifest, public_key=public_key)
        assert verified.metrics["files"] == 122
        assert not verified.warnings
    else:
        with pytest.raises(
            api.CommandFailed, match=r"No working ssh-keygen\.exe"
        ) as failed:
            _verify(manifest)
        error = str(failed.value)
        assert str(broken / "ssh-keygen.exe") in error
        assert "OpenSSH_for_Windows_9.5p2" in error
        assert "Git for Windows" in error


@pytest.mark.skipif(sys.platform != "win32", reason="Windows signing timeout")
def test_1358_sign_create_timeout_discards_incomplete_signature(
    tmp_path, outputs, ssh_key, monkeypatch
):
    manifest = outputs / "SHA256SUMS"
    signature = manifest.with_suffix(".sig")
    from wgsextract_cli.commands import sign

    tools = tmp_path / "fake"
    python_tool(
        tools,
        "ssh-keygen",
        "import sys, time\nfrom pathlib import Path\n"
        "Path(sys.argv[-1] + '.sig').write_bytes(b'incomplete signature')\n"
        "time.sleep(60)\n",
    )
    expose_tool_fakes(monkeypatch, tools, "ssh-keygen")
    monkeypatch.setattr(sign, "SIGN_TIMEOUT_SECONDS", 2)
    with pytest.raises(api.CommandFailed, match="did not finish") as failed:
        _create(outputs, key=ssh_key)
    assert "Git for Windows" in str(failed.value)
    assert failed.value.result.metrics["signed"] is False
    assert manifest.is_file()
    assert not signature.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows verifier discovery")
def test_1358_trusted_windows_verifier_takes_precedence_over_path(
    tmp_path, outputs, ssh_key, unrelated_public_key, monkeypatch
):
    _git_ssh_folder()
    _create(outputs, key=ssh_key)
    manifest = outputs / "SHA256SUMS"
    path_keygen = tmp_path / "ssh-keygen.exe"
    path_keygen.touch()
    real_run = subprocess.run

    def run(cmd, **kwargs):
        if Path(cmd[0]) == path_keygen:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return real_run(cmd, **kwargs)

    monkeypatch.setenv("PATH", str(tmp_path) + ";" + os.environ["PATH"])
    monkeypatch.setattr(subprocess, "run", run)
    _verify(manifest, public_key=ssh_key.with_suffix(".pub"))
    with pytest.raises(api.CommandFailed, match="Signature verification FAILED"):
        _verify(manifest, public_key=unrelated_public_key)


def test_manifest_reader_keeps_names_and_accepts_binary_mode(tmp_path):
    digest = "ab" * 32
    manifest = tmp_path / "SHA256SUMS"
    manifest.write_text(
        f"{digest}  *star.txt\n{digest} *binary mode.bam\n", encoding="utf-8"
    )
    assert _read_manifest(str(manifest)) == [
        (digest, "*star.txt"),
        (digest, "binary mode.bam"),
    ]
    manifest.write_text(f"{digest}\tname\n", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="not a SHA-256 line"):
        _read_manifest(str(manifest))


def test_unsigned_manifest_checks_hashes_only(outputs):
    assert _create(outputs).metrics == {"files": 2, "signed": False}
    manifest = outputs / "SHA256SUMS"
    assert not manifest.with_suffix(".sig").exists()
    verified = _verify(manifest)
    assert [w.code for w in verified.warnings] == ["unsigned"]

    (outputs / "a.txt").unlink()
    with pytest.raises(api.CommandFailed, match="missing: a.txt"):
        _verify(manifest)
    with pytest.raises(api.CommandFailed, match="Signature not found"):
        _verify(manifest, public_key=Path("x.pub"))


@pytest.mark.skipif(sys.platform != "win32", reason="requires the Windows ANSI codec")
def test_1926_verify_supports_legacy_windows_manifest(tmp_path: Path) -> None:
    filename = "café.txt"
    try:
        encoded_name = filename.encode("mbcs")
    except UnicodeEncodeError:
        pytest.skip("the Windows ANSI code page cannot encode the fixture filename")
    if (
        encoded_name == filename.encode("utf-8")
        or encoded_name.decode("mbcs") != filename
    ):
        pytest.skip("this Windows ANSI code page cannot exercise the legacy fallback")
    data = b"example result\n"
    (tmp_path / filename).write_bytes(data)
    manifest = tmp_path / "SHA256SUMS"
    manifest.write_bytes(
        hashlib.sha256(data).hexdigest().encode("ascii") + b"  " + encoded_name + b"\n"
    )
    assert _verify(manifest).metrics["files"] == 1


def test_1232_checksum_does_not_need_sort_buffers(outputs, ram):
    """A low-memory process can still hash files with an explicit worker count."""
    ram(256 * 1024**2)
    _create(outputs, threads=128)
    assert _verify(outputs / "SHA256SUMS", threads=128).metrics["files"] == 2


def test_unvalidated_signature_is_a_result_warning(outputs, ssh_key):
    # PR #495 review: API clients couldn't tell an intact signature from one
    # checked against a trusted key.
    _create(outputs, key=ssh_key)
    verified = _verify(outputs / "SHA256SUMS")
    assert verified.metrics["signed"] is True
    assert [w.code for w in verified.warnings] == ["signature_not_trusted"]


def test_verify_reads_nothing_outside_the_read_scope(tmp_path, outputs, ssh_key):
    # PR #495 review: a manifest in an allowed folder could list
    # ../private/file, and <manifest>.sig could link outside, so a server
    # hashed or read files outside its allowed folders.
    from wgsextract_cli.core.read_scope import limited_to

    private = tmp_path / "private"
    private.mkdir()
    (private / "secret").write_text("secret\n", encoding="utf-8")
    _create(outputs / "a.txt", private / "secret", outdir=outputs)
    manifest = outputs / "SHA256SUMS"

    def inside():
        return limited_to(lambda p: Path(p).resolve().is_relative_to(outputs))

    with inside(), pytest.raises(api.CommandFailed, match="Outside the folders"):
        _verify(manifest)

    _create(outputs / "a.txt", outdir=outputs, key=ssh_key)
    signature = outputs / "SHA256SUMS.sig"
    signature.replace(private / "SHA256SUMS.sig")
    try:
        signature.symlink_to(private / "SHA256SUMS.sig")
    except OSError:
        pytest.skip("can't create symlinks here")
    with inside(), pytest.raises(api.CommandFailed, match="Outside the folders"):
        _verify(manifest)
    assert _verify(manifest).metrics["signed"] is True  # outside a server


def test_create_never_writes_through_a_planted_staging_file(tmp_path, outputs):
    # PR #495 review: a SHA256SUMS.tmp symlink in the output folder made
    # create truncate the file it pointed to.
    victim = tmp_path / "victim"
    victim.write_text("keep\n", encoding="utf-8")
    staging = outputs / "SHA256SUMS.tmp"
    try:
        staging.symlink_to(victim)
    except OSError:
        pytest.skip("can't create symlinks here")
    _create(outputs / "a.txt", outdir=outputs)
    assert victim.read_text(encoding="utf-8") == "keep\n"
    assert "a.txt" in (outputs / "SHA256SUMS").read_text(encoding="utf-8")


def test_verify_refuses_two_trust_sources(tmp_path):
    with pytest.raises(UsageError, match="not both"):
        api.SignVerifyParams(
            manifest=tmp_path / "SHA256SUMS",
            public_key=tmp_path / "k.pub",
            allowed_signers=tmp_path / "allowed",
        )


def test_manifest_outside_inputs_keeps_portable_parent_paths(tmp_path, outputs):
    outdir = tmp_path / "manifests"
    _create(outputs, outdir=outdir)
    manifest = outdir / "SHA256SUMS"
    assert [name for _, name in _read_manifest(manifest)] == [
        "../data/a.txt",
        "../data/sub/b name.vcf",
    ]
    _verify(manifest)


def test_manifest_uses_common_input_parent(tmp_path, outputs):
    other = tmp_path / "other.txt"
    other.write_text("gamma\n", encoding="utf-8")
    _create(outputs, other)
    manifest = tmp_path / "SHA256SUMS"
    assert [name for _, name in _read_manifest(manifest)] == [
        "data/a.txt",
        "data/sub/b name.vcf",
        "other.txt",
    ]
    _verify(manifest)


def test_manifest_deduplicates_dot_segment_inputs(tmp_path, outputs):
    alias = outputs / "sub" / ".."
    _create(outputs, alias)
    _create(outputs, alias)
    manifest = outputs / "SHA256SUMS"
    assert [name for _, name in _read_manifest(manifest)] == [
        "a.txt",
        "sub/b name.vcf",
    ]
    _verify(manifest)


@pytest.mark.parametrize(
    ("source", "base"),
    [
        (r"C:\data\sub\result.txt", r"c:\DATA\manifests"),
        (r"\\SERVER\SHARE\data\sub\result.txt", r"\\server\share\data\manifests"),
    ],
)
def test_manifest_names_accept_windows_anchor_case(source, base):
    assert _manifest_name(PureWindowsPath(source), PureWindowsPath(base)) == (
        "../sub/result.txt"
    )


def test_manifest_names_reject_different_windows_drives():
    with pytest.raises(WGSExtractError, match="same drive"):
        _manifest_name(
            PureWindowsPath(r"C:\data\result.txt"), PureWindowsPath(r"D:\out")
        )


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows paths required")
@pytest.mark.parametrize("explicit_outdir", [False, True])
def test_manifest_creation_accepts_mixed_case_windows_drives(
    tmp_path, outputs, explicit_outdir
):
    alternate = str(outputs / "sub" / "b name.vcf")
    alternate = alternate[0].swapcase() + alternate[1:]
    destination = tmp_path / "manifests" if explicit_outdir else outputs
    outdir = None
    if explicit_outdir:
        outdir = str(destination)
        outdir = Path(outdir[0].swapcase() + outdir[1:])
    _create(outputs / "a.txt", alternate, outdir=outdir)
    manifest = destination / "SHA256SUMS"
    assert len(_read_manifest(manifest)) == 2
    _verify(manifest)


def test_create_locks_only_the_folder_it_writes(tmp_path, outputs, monkeypatch):
    # PR #495 review: with a configured output folder the job writes there,
    # not into the inputs' common folder.
    from wgsextract_cli.core.config import settings

    params = api.SignCreateParams(paths=(outputs / "a.txt",))
    assert list(params.write_folders()) == [outputs]
    monkeypatch.setitem(settings, "output_directory", str(tmp_path / "results"))
    assert list(params.write_folders()) == []
