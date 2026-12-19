#!/usr/bin/env python3
"""Update public CLI and app site pages only to a release with live files.

Usage:
  python scripts/update_site_release.py --from-github [--repo OWNER/REPO] [--verify-urls]
  python scripts/update_site_release.py --version 0.15.0 [--rebuild-gui-site]

The CLI site (site_src/index.md, site_src/install.md) and desktop app site
(gui/site_src/index.md, gui/site_src/docs.md, gui/site_src/wgsextract.md)
and install guide (docs/installation.md) name the same published version and
link directly to release notes and platform installers. Before pointing any
public page at a release, this script checks that the release is published
(not a draft or prerelease) and that every expected downloadable asset is
already uploaded on GitHub Releases (and reachable when --verify-urls is set).
Until the new release's files are available, the previous published release's
working links stay in place.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.site_source_validation import (  # noqa: E402
    INSTALL_DOC_VERSION_ANCHOR,
    published_version_matches,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPO = "WGSExtract/wgsextract-cli"
CLI_SITE_FILES = ("site_src/index.md", "site_src/install.md")
GUI_SITE_FILES = (
    "gui/site_src/index.md",
    "gui/site_src/docs.md",
    "gui/site_src/wgsextract.md",
)
INSTALL_DOC_FILES = ("docs/installation.md",)
CLI_VERSION_ANCHOR = re.compile(r"The current release is \[v(\d+\.\d+\.\d+)\]")
GUI_VERSION_ANCHOR = re.compile(
    r"^### Current app and CLI: v(\d+\.\d+\.\d+)$", re.MULTILINE
)
RELEASE_TAG_RE = re.compile(r"^v(\d+\.\d+\.\d+)$")
HTTP_RETRIES = 2
HTTP_TIMEOUT_SECONDS = 20


def version_key(version: str) -> tuple[int, ...]:
    """Parse X.Y.Z into an integer tuple for semver ordering."""
    return tuple(int(part) for part in version.split("."))


def required_asset_names(version: str) -> tuple[str, ...]:
    """Return every release asset filename linked from the CLI and app sites."""
    return (
        f"WGSExtract_{version}_x64-setup.exe",
        f"WGSExtract_{version}_aarch64.dmg",
        f"WGSExtract_{version}_x64.dmg",
        f"WGSExtract_{version}_amd64.AppImage",
        f"WGSExtract_{version}_amd64.deb",
        f"WGSExtract-{version}-1.x86_64.rpm",
        f"wgsextract-{version}-1-x86_64.pkg.tar.zst",
        "wgsextract-cli-source.tar.gz",
        "wgsextract-cli-source.zip",
    )


def _github_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "wgsextract-update-site-release/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_releases(repo: str) -> list[dict[str, Any]]:
    """Fetch recent GitHub Releases metadata for repo."""
    url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
    request = urllib.request.Request(url, headers=_github_headers())
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, list):
        raise ValueError(f"Unexpected GitHub Releases response for {repo}")
    return payload


def check_live_url(url: str) -> bool:
    """Return True iff url responds with a 2xx or 3xx HTTP status."""
    for attempt in range(HTTP_RETRIES + 1):
        for method, extra_headers in (
            ("HEAD", {}),
            ("GET", {"Range": "bytes=0-0"}),
        ):
            headers = {
                "User-Agent": "wgsextract-update-site-release/1.0",
                **extra_headers,
            }
            request = urllib.request.Request(url, method=method, headers=headers)
            try:
                with urllib.request.urlopen(
                    request, timeout=HTTP_TIMEOUT_SECONDS
                ) as response:
                    if 200 <= response.status < 400:
                        return True
            except urllib.error.HTTPError as exc:
                # Some CDNs refuse HEAD but accept ranged GET.
                if method == "HEAD" and exc.code in {403, 405}:
                    continue
                if exc.code == 404 or attempt == HTTP_RETRIES:
                    return False
                break
            except urllib.error.URLError:
                if attempt == HTTP_RETRIES:
                    return False
                break
        time.sleep(1.0)
    return False


def release_asset_urls(
    release: dict[str, Any], repo: str = DEFAULT_REPO
) -> dict[str, str] | None:
    """Return required asset URLs if release is published and complete, else None."""
    if release.get("draft") or release.get("prerelease"):
        return None
    tag = str(release.get("tag_name") or "")
    match = RELEASE_TAG_RE.fullmatch(tag)
    if not match:
        return None
    version = match[1]

    by_name: dict[str, dict[str, Any]] = {}
    for asset in release.get("assets") or ():
        name = asset.get("name")
        if name:
            by_name[str(name)] = asset

    urls: dict[str, str] = {}
    for name in required_asset_names(version):
        asset = by_name.get(name)
        if not asset:
            return None
        if int(asset.get("size") or 0) <= 0:
            return None
        state = asset.get("state")
        if state is not None and state != "uploaded":
            return None
        urls[name] = str(
            asset.get("browser_download_url")
            or f"https://github.com/{repo}/releases/download/{tag}/{name}"
        )
    return urls


def select_verified_version(
    releases: Iterable[dict[str, Any]],
    *,
    repo: str = DEFAULT_REPO,
    verify_url: Callable[[str], bool] | None = None,
) -> str | None:
    """Return highest published X.Y.Z release whose release page and assets exist."""
    candidates: list[tuple[tuple[int, ...], str, dict[str, Any], dict[str, str]]] = []
    for release in releases:
        urls = release_asset_urls(release, repo=repo)
        if urls is None:
            continue
        version = str(release["tag_name"])[1:]
        candidates.append((version_key(version), version, release, urls))

    candidates.sort(key=lambda item: item[0], reverse=True)
    for _, version, release, urls in candidates:
        if verify_url is None:
            return version
        release_page = str(
            release.get("html_url")
            or f"https://github.com/{repo}/releases/tag/v{version}"
        )
        if verify_url(release_page) and all(verify_url(u) for u in urls.values()):
            return version
    return None


def _detect_version(path: Path, pattern: re.Pattern[str]) -> str:
    text = path.read_text(encoding="utf-8")
    matches = list(pattern.finditer(text))
    if len(matches) != 1:
        raise ValueError(
            f"{path} must have exactly one current-release marker matching {pattern.pattern}"
        )
    return matches[0][1]


def _stage_replacements(
    root: Path,
    files: tuple[str, ...],
    current: str,
    target: str,
) -> dict[Path, str]:
    staged: dict[Path, str] = {}
    for rel in files:
        path = root / rel
        lines: list[str] = []
        count = 0
        for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
            spans = {
                match.span(1)
                for match in published_version_matches(line)
                if match[1] == current
            }
            for start, end in sorted(spans, reverse=True):
                line = line[:start] + target + line[end:]
            count += len(spans)
            lines.append(line)
        if not count:
            raise ValueError(f"{rel} doesn't mention {current}; update it by hand.")
        staged[path] = "".join(lines)
    return staged


def _write_staged_files(changes: dict[Path, str]) -> None:
    originals = {path: path.read_text(encoding="utf-8") for path in changes}
    staged = {path: path.with_name(path.name + ".sitebump") for path in changes}
    replaced: list[Path] = []
    try:
        for path, text in changes.items():
            staged[path].write_text(text, encoding="utf-8")
        for path in changes:
            staged[path].replace(path)
            replaced.append(path)
    except OSError:
        for path in replaced:
            try:
                path.write_text(originals[path], encoding="utf-8")
            except OSError as error:
                print(f"Could not restore {path}: {error}", file=sys.stderr)
        raise
    finally:
        for tmp in staged.values():
            try:
                tmp.unlink(missing_ok=True)
            except OSError as error:
                print(f"Could not remove {tmp}: {error}", file=sys.stderr)


def update_site_files(
    root: Path,
    target_version: str,
    *,
    allow_downgrade: bool = False,
    rebuild_gui_site: bool = False,
) -> list[Path]:
    """Stage public sources, then replace each file with best-effort rollback."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", target_version):
        raise ValueError(f"Expected X.Y.Z version, got {target_version!r}")

    cli_current = _detect_version(root / CLI_SITE_FILES[0], CLI_VERSION_ANCHOR)
    gui_current = _detect_version(root / GUI_SITE_FILES[1], GUI_VERSION_ANCHOR)
    install_current = _detect_version(
        root / INSTALL_DOC_FILES[0], INSTALL_DOC_VERSION_ANCHOR
    )

    changes: dict[Path, str] = {}
    for current, files in (
        (cli_current, CLI_SITE_FILES),
        (gui_current, GUI_SITE_FILES),
        (install_current, INSTALL_DOC_FILES),
    ):
        if current == target_version:
            continue
        if not allow_downgrade and version_key(target_version) < version_key(current):
            continue
        changes.update(_stage_replacements(root, files, current, target_version))

    if changes:
        _write_staged_files(changes)

    if rebuild_gui_site and (changes or not (root / "gui/site/index.html").is_file()):
        build = subprocess.run(
            [sys.executable, str(root / "gui/scripts/build_site.py")],
            cwd=root / "gui",
            check=False,
        )
        if build.returncode:
            raise RuntimeError("gui/scripts/build_site.py failed")

    return sorted(changes)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--from-github",
        action="store_true",
        help="Resolve the newest published release whose assets all exist.",
    )
    mode.add_argument(
        "--version",
        help="Explicit release version X.Y.Z (must still be verified unless --no-verify-release).",
    )
    parser.add_argument("--repo", default=DEFAULT_REPO, help="GitHub OWNER/REPO.")
    parser.add_argument(
        "--verify-urls",
        action="store_true",
        help="Verify each release asset download URL responds live over HTTPS.",
    )
    parser.add_argument(
        "--pin-to-verified",
        action="store_true",
        help="Allow pinning down if site sources were bumped ahead of published assets.",
    )
    parser.add_argument(
        "--rebuild-gui-site",
        action="store_true",
        help="Rebuild committed gui/site/*.html after updating gui/site_src/.",
    )
    parser.add_argument(
        "--no-verify-release",
        action="store_true",
        help="Skip GitHub Releases verification (for local offline prep/tests only).",
    )
    parser.add_argument(
        "--print-verified-tag",
        action="store_true",
        help="Print the verified vX.Y.Z tag and exit without modifying files.",
    )
    args = parser.parse_args(argv)

    verify_fn = check_live_url if args.verify_urls else None
    if args.from_github:
        releases = fetch_releases(args.repo)
        target = select_verified_version(releases, repo=args.repo, verify_url=verify_fn)
        if not target:
            if args.print_verified_tag:
                return 0
            print(
                f"No published complete release found on {args.repo}; leaving site files unchanged.",
                file=sys.stderr,
            )
            return 1
        if args.print_verified_tag:
            print(f"v{target}")
            return 0
    else:
        target = args.version.removeprefix("v")
        if not re.fullmatch(r"\d+\.\d+\.\d+", target):
            print(f"Expected X.Y.Z version, got {args.version!r}", file=sys.stderr)
            return 2
        if not args.no_verify_release:
            releases = fetch_releases(args.repo)
            matching = [
                r for r in releases if str(r.get("tag_name") or "") == f"v{target}"
            ]
            verified = select_verified_version(
                matching, repo=args.repo, verify_url=verify_fn
            )
            if verified != target:
                if args.print_verified_tag:
                    return 0
                print(
                    f"Release v{target} on {args.repo} is unpublished or missing expected assets; refusing to update public pages.",
                    file=sys.stderr,
                )
                return 1
        if args.print_verified_tag:
            print(f"v{target}")
            return 0

    try:
        updated_paths = update_site_files(
            ROOT,
            target,
            allow_downgrade=args.pin_to_verified,
            rebuild_gui_site=args.rebuild_gui_site,
        )
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Could not update site release: {error}", file=sys.stderr)
        return 1

    if updated_paths:
        names = ", ".join(p.relative_to(ROOT).as_posix() for p in updated_paths)
        print(f"Public site sources updated to v{target}: {names}")
    else:
        print(f"Public site sources already match v{target}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
