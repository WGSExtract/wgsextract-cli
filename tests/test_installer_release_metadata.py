"""Release metadata is read only from GitHub and malformed lists are rejected."""

import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.installer_release_helpers import releases_list
from wgsextract_cli.core.runtime_discovery import find_runtime

ROOT = Path(__file__).resolve().parents[1]
GUI = ROOT / "gui/examples/WGSExtract/scripts"
SH = shutil.which("sh")
POWERSHELL = find_runtime("pwsh") or find_runtime("powershell.exe")

# Replace the literal dot to exercise the old unescaped repository expression.
NON_GITHUB_REPO = "https://github.com/WGSExtract/wgsextract-cli".replace(
    "github.com", "githubXcom"
)


def windows_functions(desktop: bool) -> str:
    path = (
        GUI / "windows/setup-wgsextract-pixi.ps1"
        if desktop
        else ROOT / "install_windows.bat"
    )
    source = path.read_text(encoding="utf-8")
    end = "# Pre-state snapshot" if desktop else "function Enable-DurablePublication"
    return source[source.index("function Request(") : source.index(end)]


@pytest.mark.skipif(not SH or os.name == "nt", reason="POSIX shell required")
@pytest.mark.parametrize("desktop", [False, True], ids=["standalone", "desktop"])
@pytest.mark.parametrize(
    "scenario",
    [
        "redirect",
        "hostname",
        "primitive-whitespace",
        "primitive-newline",
        "concatenated-arrays",
        "trailing-string",
    ],
)
def test_2850_posix_rejects_untrusted_or_malformed_metadata(
    tmp_path: Path,
    desktop: bool,
    scenario: str,
    metadata_redirect_server: tuple[str, list[str]],
) -> None:
    repo = (
        NON_GITHUB_REPO
        if scenario == "hostname"
        else "https://github.com/WGSExtract/wgsextract-cli"
    )
    metadata = json.dumps(releases_list())
    if scenario == "primitive-whitespace":
        metadata = metadata.replace('"draft": false', '"draft": f alse')
    elif scenario == "primitive-newline":
        metadata = metadata.replace('"draft": false', '"draft": f\nalse')
    elif scenario == "concatenated-arrays":
        metadata += "[]"
    elif scenario == "trailing-string":
        metadata += '"trailing text"'
    payload = tmp_path / "metadata.json"
    payload.write_text(metadata, encoding="utf-8")
    requested = tmp_path / "metadata-requested"
    curl = tmp_path / "curl"
    if scenario == "redirect":
        real_curl = shutil.which("curl")
        if not real_curl:
            pytest.skip("curl required for metadata redirect transport check")
        url, requests = metadata_redirect_server
        # Route only the API transport to a local HTTP fixture. Preserve curl's
        # redirect/retry options; remove HTTPS constraints only for this fixture.
        curl.write_text(
            f"#!{sys.executable}\nimport subprocess, sys\n"
            + "args = sys.argv[1:]\n"
            + "if args[-1].endswith('/releases/latest'):\n"
            + f"    print('{repo}/releases/tag/reference-bootstrap-v1.0.3')\n"
            + "elif args[-1] == 'https://api.github.com/repos/WGSExtract/wgsextract-cli/releases?per_page=100':\n"
            + "    for option in ('--proto', '--proto-redir'):\n"
            + "        index = args.index(option); del args[index:index + 2]\n"
            + f"    args[-1] = {url!r}\n"
            + f"    raise SystemExit(subprocess.run([{real_curl!r}, *args]).returncode)\n"
            + "else: raise SystemExit('unexpected curl URL')\n",
            encoding="utf-8",
        )
    else:
        curl.write_text(
            "#!/bin/sh\nfor url do :; done\n"
            + 'case "$url" in */releases/latest) '
            + f"printf '%s' '{repo}/releases/tag/reference-bootstrap-v1.0.3';;\n"
            + f"  *api.github.com*) touch '{requested}'; cat '{payload}';;\n"
            + '  *) echo "unexpected URL: $url" >&2; exit 99;;\nesac\n',
            encoding="utf-8",
        )
    curl.chmod(0o755)
    path = GUI / "posix/setup-wgsextract-pixi.sh" if desktop else ROOT / "install.sh"
    source = path.read_text()
    end = "resolve_archive_urls() {" if desktop else "is_release_tag() {"
    functions = source[
        source.index("resolve_latest_release_tag() {") : source.index(end)
    ]
    result = subprocess.run(
        [
            str(SH),
            "-c",
            'set -eu\nfail() { echo "$*" >&2; exit 1; }\n'
            + functions
            + "\nresolve_latest_release_tag",
        ],
        env={
            **os.environ,
            "PATH": str(tmp_path) + os.pathsep + os.environ.get("PATH", os.defpath),
            "REPO_URL": repo,
        },
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode != 0, result.stdout
    assert "Could not determine latest release tag" in result.stderr
    assert "WGSEXTRACT_RELEASE_TAG" in result.stderr
    if scenario == "hostname":
        assert not requested.exists()
    elif scenario == "redirect":
        assert requests == ["/redirect"]


@pytest.fixture
def metadata_redirect_server() -> Iterator[tuple[str, list[str]]]:
    requests: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            requests.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header(
                    "Location", f"http://localhost:{self.server.server_port}/offhost"
                )
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(releases_list()).encode())

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}
        )
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/redirect", requests
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.skipif(not POWERSHELL, reason="PowerShell required")
@pytest.mark.parametrize("desktop", [False, True], ids=["standalone", "desktop"])
@pytest.mark.parametrize("metadata", [True, False], ids=["metadata", "archive"])
def test_2850_windows_metadata_does_not_follow_offhost_redirect(
    tmp_path: Path,
    metadata_redirect_server: tuple[str, list[str]],
    desktop: bool,
    metadata: bool,
) -> None:
    url, requests = metadata_redirect_server
    script = tmp_path / "redirect.ps1"
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        + windows_functions(desktop)
        + f"\nRequest-Once @{{Uri = '{url}'; Json = ${str(metadata).lower()}; OutFile = '{tmp_path / 'archive.json'}'}}\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-NonInteractive", "-File", str(script)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if metadata:
        assert result.returncode != 0
        assert "metadata redirects are not allowed" in result.stderr
        assert requests == ["/redirect"]
    else:
        assert result.returncode == 0, result.stderr
        assert requests == ["/redirect", "/offhost"]
        assert json.loads((tmp_path / "archive.json").read_text()) == releases_list()


@pytest.mark.skipif(not POWERSHELL, reason="PowerShell required")
@pytest.mark.parametrize("desktop", [False, True], ids=["standalone", "desktop"])
def test_2850_windows_non_github_hostname_does_not_request_metadata(
    tmp_path: Path, desktop: bool
) -> None:
    requested = tmp_path / "metadata-requested"
    repo = NON_GITHUB_REPO
    script = tmp_path / "hostname.ps1"
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        + windows_functions(desktop)
        + "\nfunction Request([hashtable]$Options) {\n"
        + f"  if ($Options.Method -eq 'HEAD') {{ return [uri]'{repo}/releases/tag/reference-bootstrap-v1.0.3' }}\n"
        + f"  New-Item -ItemType File -Path '{requested}' | Out-Null\n"
        + "  throw 'Unexpected metadata request'\n}\n"
        + (
            f"Resolve-LatestReleaseTag '{repo}'\n"
            if desktop
            else f"$env:WGSE_REPO_URL = '{repo}'; $env:WGSE_REQUESTED_REF = 'latest'; $env:WGSE_BOOTSTRAP_ARCHIVE_URL = ''; $env:WGSE_BOOTSTRAP_SHA256 = ''; Get-Archive '{tmp_path / 'archive.zip'}'\n"
        ),
        encoding="utf-8",
    )
    result = subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-NonInteractive", "-File", str(script)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode != 0
    assert "Could not determine latest release tag" in result.stderr
    assert not requested.exists()
