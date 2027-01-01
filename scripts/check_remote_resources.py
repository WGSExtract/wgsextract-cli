#!/usr/bin/env python3
"""Probe only changed URLs on PRs; check all sources and mirror pins nightly."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections.abc import Iterable
from datetime import timezone
from email import message_from_string
from email.message import Message
from email.utils import parsedate_to_datetime
from fnmatch import fnmatchcase
from functools import cache
from http.client import IncompleteRead, RemoteDisconnected
from pathlib import Path
from socket import EAI_AGAIN, gaierror
from ssl import SSLEOFError
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
MAX_RETRY_AFTER = 120


def snapshot(root: Path) -> dict[str, dict[str, Any]]:
    """Resolve tables in an isolated interpreter at each Git revision.

    Using the base's real tables also detects composed URL/version changes,
    unlike grepping added lines. No download functions are called.
    """
    source = """
import json, runpy, sys
from pathlib import Path
root = Path(sys.argv[1]).resolve()
sys.path[:0] = [str(root), str(root / "src")]
module = runpy.run_path(str(root / "tests/test_remote_downloads.py"))
urls = module["_download_urls"]()
result = {url: {} for url in urls}
# Normalize the older inventory too: adding nightly coverage of an existing
# fallback host/contig is not a PR change to that download URL.
if "get_available_genomes" in module:
    catalogs = (module["get_available_genomes"](),
                module["FALLBACK_GENOMES"] + module["PET_GENOMES"])
    for catalog in catalogs:
        for genome in catalog:
            result.setdefault(genome["url"].strip(), {})
if "gnomad_af" in module:
    af = module["gnomad_af"]
    for contig in af.GNOMAD_V4_CONTIGS:
        result.setdefault(af.GNOMAD_V4_URL.format(contig=contig), {})
manifest = root / "src/wgsextract_cli/assets/resource_mirrors.json"
if manifest.exists():
    for entry in json.loads(manifest.read_text(encoding="utf-8"))["resources"]:
        result.setdefault(entry["upstream_url"], {})
        if entry["redistributable"]:
            for part in entry["parts"]:
                result[part["url"]] = {"sha256": part["sha256"], "size": part["size"]}
print(json.dumps(result))
"""
    return dict(
        json.loads(
            subprocess.check_output(
                [sys.executable, "-c", source, str(root)],
                cwd=root,
                text=True,
                encoding="utf-8",
            )
        )
    )


def changed_urls(
    before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    return {url: pin for url, pin in after.items() if before.get(url) != pin}


NON_CHIP_REMOTE_PATHS = frozenset(
    {
        "src/wgsextract_cli/assets/report/gene_lists.json",
        "src/wgsextract_cli/core/gene_lists.py",
        "tests/test_remote_downloads.py",
        "tests/test_remote_resources.py",
    }
)


def chip_benchmark_needed(paths: Iterable[str]) -> bool:
    """Run the real-chip concordance on PRs unless only unrelated remote resources changed.

    Fail open: any microarray, bootstrap, reference, workflow, manifest, or
    unrecognised path keeps the real-chip concordance check active.
    """
    changed = [path for path in paths if path and not path.endswith(".md")]
    if not changed:
        return False
    return any(path not in NON_CHIP_REMOTE_PATHS for path in changed)


def live_test_targets(paths: Iterable[str]) -> list[str]:
    """Keep live behavior checks for changed resource code, not unrelated URLs."""
    changed = set(paths)
    targets = []
    if changed & {
        "src/wgsextract_cli/core/annotation_resources.py",
        "tests/test_remote_resources.py",
    }:
        targets.append("tests/test_remote_resources.py")
    if "tests/test_remote_downloads.py" in changed or any(
        fnmatchcase(path, "src/wgsextract_cli/core/gene_lists.*")
        or fnmatchcase(path, "src/wgsextract_cli/assets/report/gene_lists.*")
        for path in changed
    ):
        targets.append(
            "tests/test_remote_downloads.py::test_built_in_gene_list_downloads_and_matches_its_pins"
        )
    return targets


def _github_api(endpoint: str, *, paginate: bool = False) -> list[Any]:
    """Read gh's framed responses; never classify errors from free-form stderr."""
    exit_code = 0
    try:
        output = subprocess.check_output(
            ["gh", "api", "--include", *(["--paginate"] if paginate else []), endpoint],
            text=True,
            encoding="utf-8",
            stderr=subprocess.PIPE,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError("GitHub metadata request timed out") from None
    except subprocess.CalledProcessError as exc:
        output = exc.output or ""
        exit_code = exc.returncode
    pages = []
    decoder = json.JSONDecoder()
    while output.strip():
        header, separator, body = output.lstrip().partition("\n\n")
        status_line, _, fields = header.partition("\n")
        status = re.fullmatch(
            r"HTTP/[0-9]+(?:\.[0-9]+)? ([1-5][0-9]{2})(?: .*)?", status_line
        )
        if not separator or not status:
            raise ValueError(
                f"Malformed GitHub metadata response (gh exit {exit_code})"
            )
        code = int(status[1])
        if code != 200:
            # Copy only the retry hint. Headers/bodies may contain credentials or
            # signed URLs and must not reach audit logs or exception messages.
            headers = Message()
            retry_after = message_from_string(fields).get("Retry-After")
            if retry_after is not None:
                headers["Retry-After"] = retry_after
            raise HTTPError(
                endpoint, code, "GitHub metadata request failed", headers, None
            )
        try:
            page, end = decoder.raw_decode(body.lstrip())
        except ValueError:
            raise ValueError("Malformed GitHub metadata JSON") from None
        pages.append(page)
        output = body.lstrip()[end:]
    if exit_code or not pages:
        raise ValueError(
            f"GitHub metadata request failed without an HTTP error status (gh exit {exit_code})"
        )
    return pages


@cache
def github_assets(owner: str, repo: str, tag: str) -> dict[str, dict[str, Any]]:
    releases = _github_api(f"repos/{owner}/{repo}/releases/tags/{tag}")
    if len(releases) != 1 or not isinstance(releases[0], dict):
        raise ValueError("Malformed GitHub release metadata")
    release_id = releases[0].get("id")
    if type(release_id) is not int or release_id <= 0:
        raise ValueError("Missing GitHub release ID")
    pages = _github_api(
        f"repos/{owner}/{repo}/releases/{release_id}/assets?per_page=100", paginate=True
    )
    assets = {}
    for page in pages:
        if not isinstance(page, list):
            raise ValueError("Malformed GitHub asset metadata")
        for asset in page:
            if not isinstance(asset, dict) or not isinstance(asset.get("name"), str):
                raise ValueError("Missing GitHub asset name")
            assets[asset["name"]] = asset
    return assets


def _transient(error: OSError) -> bool:
    if isinstance(error, HTTPError):
        return error.code == 429 or 500 <= error.code < 600
    reason: str | BaseException | None = (
        error.reason if isinstance(error, URLError) else error
    )
    if isinstance(reason, str):
        reason = error.__cause__  # Some urllib versions stringify FTP failures.
    if isinstance(reason, gaierror):
        return reason.errno == EAI_AGAIN
    if isinstance(error, URLError) and isinstance(reason, EOFError):
        return True  # ftplib uses EOFError when the server closes before replying.
    return isinstance(
        reason,
        (
            ConnectionRefusedError,
            ConnectionResetError,
            SSLEOFError,
            TimeoutError,
        ),
    )


def _retry_after(error: OSError) -> float:
    if not isinstance(error, HTTPError) or error.headers is None:
        return 0.0
    value = error.headers.get("Retry-After")
    if value is None:
        return 0.0
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0.0, date.timestamp() - time.time())
    except (ValueError, OverflowError, OSError):
        return 0.0


def _probe_url(url: str) -> None:
    headers = {"Range": "bytes=0-0", "User-Agent": "wgsextract-cli"}
    with urlopen(Request(url, headers=headers), timeout=60) as response:
        if not url.startswith("ftp://") and response.status not in (200, 206):
            raise ValueError(f"HTTP {response.status}")
        try:
            first_byte = response.read(1)
        except IncompleteRead as exc:
            raise RemoteDisconnected("connection closed before response body") from exc
        if not first_byte:
            ranged = getattr(response, "status", None) == 206 and re.fullmatch(
                r"bytes 0-[0-9]+/(?:[1-9][0-9]*|\*)",
                response.headers.get("Content-Range", ""),
            )
            if getattr(response, "length", 0) or ranged:
                raise RemoteDisconnected("connection closed before response body")
            raise ValueError("empty response")


def check_url(
    url: str,
    pin: dict[str, Any],
    *,
    failed_releases: set[tuple[str, str, str]] | None = None,
) -> int:
    backoffs = iter((5, 20))
    attempts = 1
    probed = False
    release: tuple[str, str, str, str] | None = None
    while True:
        try:
            if not probed:
                _probe_url(url)
                probed = True
            if pin:
                release = _release_asset(url)
                if failed_releases is not None and release[:3] in failed_releases:
                    raise ValueError(
                        "GitHub metadata unavailable earlier in this audit"
                    )
                _check_integrity(release, pin)
        except OSError as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            delay = next(backoffs, None)
            transient = _transient(exc)
            retry_after = _retry_after(exc) if transient else 0.0
            if (
                transient
                and (delay is None or retry_after > MAX_RETRY_AFTER)
                and release is not None
                and failed_releases is not None
            ):
                # Keep only a release key, never a response or exception. The
                # caller owns this set for one audit; later URLs still probe.
                failed_releases.add(release[:3])
            if delay is None or not transient:
                raise
            if retry_after > MAX_RETRY_AFTER:
                raise ValueError(
                    f"{exc}; Retry-After exceeds {MAX_RETRY_AFTER}s"
                ) from exc
            time.sleep(max(delay, retry_after))
            attempts += 1
        else:
            return attempts


def _release_asset(url: str) -> tuple[str, str, str, str]:
    parsed = urlsplit(url)
    parts = [unquote(part) for part in parsed.path.strip("/").split("/")]
    if (
        parsed.netloc != "github.com"
        or len(parts) != 6
        or parts[2:4] != ["releases", "download"]
    ):
        raise ValueError("Integrity metadata requires a GitHub release asset")
    owner, repo, _, _, tag, name = parts
    return owner, repo, tag, name


def _check_integrity(release: tuple[str, str, str, str], pin: dict[str, Any]) -> None:
    owner, repo, tag, name = release
    asset = github_assets(owner, repo, tag).get(name, {})
    if (
        asset.get("digest") != f"sha256:{pin['sha256']}"
        or asset.get("size") != pin["size"]
    ):
        raise ValueError(
            "MIRROR_INTEGRITY: GitHub asset digest/size differs from manifest"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--base", help="PR base SHA; omit for the complete nightly check"
    )
    selection.add_argument(
        "--live-tests-base",
        help="Run live behavior tests affected since the PR base SHA",
    )
    selection.add_argument(
        "--chip-benchmark-base",
        help="Run real-chip concordance only when PR changes since base SHA can affect it",
    )
    parser.add_argument("--out", type=Path, default=ROOT / "out/remote-urls.json")
    args = parser.parse_args(argv)
    base_sha = args.base or args.live_tests_base or args.chip_benchmark_base
    if base_sha and (
        not all(c in "0123456789abcdef" for c in base_sha) or len(base_sha) != 40
    ):
        parser.error("The PR base must be a full Git commit SHA")
    if args.chip_benchmark_base:
        paths = subprocess.check_output(
            ["git", "diff", "--name-only", "--no-renames", f"{base_sha}...HEAD"],
            cwd=ROOT,
            text=True,
            encoding="utf-8",
        ).splitlines()
        if not chip_benchmark_needed(paths):
            print(
                "Skipping PR real-chip concordance: changed paths do not affect "
                "microarray calling or reference bootstrap (nightly still runs it)."
            )
            return 0
        return subprocess.call(
            [
                sys.executable,
                "-m",
                "pytest",
                "-m",
                "remote",
                "-v",
                "tests/test_remote_benchmark.py",
                "--basetemp",
                str(ROOT / "out/remote-chip"),
                "-o",
                "tmp_path_retention_policy=all",
            ],
            cwd=ROOT,
        )
    if args.live_tests_base:
        paths = subprocess.check_output(
            ["git", "diff", "--name-only", "--no-renames", f"{base_sha}...HEAD"],
            cwd=ROOT,
            text=True,
            encoding="utf-8",
        ).splitlines()
        targets = live_test_targets(paths)
        if not targets:
            print("No changed live-resource behavior tests.")
            return 0
        return subprocess.call(
            [
                sys.executable,
                "-m",
                "pytest",
                "-m",
                "remote",
                "-v",
                *targets,
                "--basetemp",
                str(ROOT / "out/remote-pr"),
            ],
            cwd=ROOT,
        )
    urls = snapshot(ROOT)
    if args.base:
        base = ROOT / "out/remote-base"
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(base), args.base], check=True
        )
        try:
            urls = changed_urls(snapshot(base), urls)
        finally:
            subprocess.run(["git", "worktree", "remove", str(base)], check=True)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(urls, indent=2) + "\n", encoding="utf-8")
    failures = []
    failed_releases: set[tuple[str, str, str]] = set()
    for url, pin in urls.items():
        try:
            attempts = check_url(url, pin, failed_releases=failed_releases)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            from wgsextract_cli.core.resource_mirrors import resources

            entry = resources().get(url)
            rights = (
                f" UPSTREAM_ONLY {entry['id']}: {entry['reason']}"
                if entry and not entry["redistributable"]
                else ""
            )
            failures.append(f"{url}: {exc}{rights}")
            print(f"FAILED {url}: {exc}{rights}", flush=True)
        else:
            retry = f" (after {attempts} attempts)" if attempts > 1 else ""
            print(f"OK {url}{retry}", flush=True)
    print(f"Checked {len(urls)} URLs; {len(failures)} failures.")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
