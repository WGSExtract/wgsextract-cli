#!/usr/bin/env python3
"""Compare pinned native tools and locked htslib/samtools/bcftools versions
against upstream tags and security advisories (OSV / GitHub Advisory DB).

Usage:
  python -m scripts.ci_native_upstream_watch check [--json-out PATH]
  python -m scripts.ci_native_upstream_watch publish --repository OWNER/REPO --body-file PATH
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tomllib

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "native/upstream.toml"
PIXI_LOCK = "pixi.lock"
ISSUE_MARKER = "<!-- native-upstream-watch -->"
ISSUE_TITLE = "Native upstream tool drift and security advisory watch"
LOCKED_HTS_PACKAGES = ("htslib", "samtools", "bcftools")
HTTP_TIMEOUT_SECONDS = 20

_SEMVER_RE = re.compile(r"^v?\.?(\d+(?:\.\d+)*)(.*)$")
_CONDA_LINE_RE = re.compile(
    r"^\s*-?\s*conda:\s*\S+/(htslib|samtools|bcftools)-([0-9][0-9A-Za-z._-]*?)-[^/\s]+\.(?:conda|tar\.bz2)\s*$"
)


@dataclass(frozen=True)
class UpstreamPin:
    build: str
    repository: str
    ref: str
    commit: str | None
    recipes: tuple[str, ...]


@dataclass(frozen=True)
class DriftItem:
    build: str
    repository: str
    pinned: str
    latest: str | None
    status: str  # "current", "drifted", "commit-pin", "unavailable"
    recipes: tuple[str, ...]


@dataclass(frozen=True)
class Advisory:
    source: str  # "OSV" or "GHSA"
    id: str
    target: str
    version: str
    summary: str
    url: str


def normalize_tag(tag: str) -> str:
    """Strip common leading tag prefixes (``v``, ``v.``) for comparison."""
    text = tag.strip()
    if text.startswith("v."):
        return text[2:]
    if text.startswith(("v", "V")) and len(text) > 1 and text[1].isdigit():
        return text[1:]
    return text


def is_commit_sha(ref: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-fA-F]{40}", ref.strip()))


def load_upstream_pins(root: Path = ROOT) -> list[UpstreamPin]:
    manifest = tomllib.loads((root / MANIFEST).read_text(encoding="utf-8"))
    pins: list[UpstreamPin] = []
    for entry in manifest.get("source", ()):
        pins.append(
            UpstreamPin(
                build=str(entry["build"]),
                repository=str(entry["repository"]),
                ref=str(entry["ref"]),
                commit=str(entry["commit"]) if entry.get("commit") else None,
                recipes=tuple(str(r) for r in entry.get("recipes", ())),
            )
        )
    return pins


def load_locked_hts_versions(root: Path = ROOT) -> dict[str, list[str]]:
    """Extract sorted unique locked versions of htslib, samtools and bcftools
    from ``pixi.lock`` without external dependencies."""
    lock_path = root / PIXI_LOCK
    if not lock_path.is_file():
        return {}
    found: dict[str, set[str]] = defaultdict(set)
    with lock_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            match = _CONDA_LINE_RE.match(line)
            if match:
                found[match.group(1)].add(match.group(2))
    return {name: sorted(found[name]) for name in LOCKED_HTS_PACKAGES if found[name]}


def _github_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "wgsextract-native-upstream-watch/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _http_get_json(url: str, *, headers: Mapping[str, str] | None = None) -> Any:
    request = urllib.request.Request(url, headers=dict(headers or {}))
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
        return json.loads(response.read().decode("utf-8"))


def _http_post_json(
    url: str, payload: Mapping[str, Any], *, headers: Mapping[str, str] | None = None
) -> Any:
    body = json.dumps(payload).encode("utf-8")
    req_headers = {"Content-Type": "application/json", **dict(headers or {})}
    request = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_latest_tag(
    repository: str,
    *,
    get_json: Callable[[str, Mapping[str, str]], Any] | None = None,
) -> str | None:
    """Return the latest non-prerelease release tag for ``owner/repo``, falling
    back to the first tag listed by GitHub's tags API."""
    fetcher = get_json or (lambda url, hdrs: _http_get_json(url, headers=hdrs))
    headers = _github_headers()
    try:
        release = fetcher(
            f"https://api.github.com/repos/{repository}/releases/latest", headers
        )
        if isinstance(release, Mapping) and release.get("tag_name"):
            return str(release["tag_name"])
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError):
        pass
    try:
        tags = fetcher(
            f"https://api.github.com/repos/{repository}/tags?per_page=10", headers
        )
        if isinstance(tags, list):
            for tag in tags:
                if isinstance(tag, Mapping) and tag.get("name"):
                    return str(tag["name"])
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError):
        pass
    return None


def query_osv_advisories(
    target: str,
    version: str,
    *,
    ecosystem: str | None = None,
    post_json: Callable[[str, Mapping[str, Any], Mapping[str, str]], Any] | None = None,
) -> list[Advisory]:
    """Query OSV for advisories affecting ``target`` at ``version``."""
    poster = post_json or (
        lambda url, payload, hdrs: _http_post_json(url, payload, headers=hdrs)
    )
    package: dict[str, str] = {"name": target}
    if ecosystem:
        package["ecosystem"] = ecosystem
    payload: dict[str, Any] = {"package": package, "version": version}
    try:
        response = poster(
            "https://api.osv.dev/v1/query",
            payload,
            {"User-Agent": "wgsextract-native-upstream-watch/1.0"},
        )
    except (urllib.error.URLError, TimeoutError, ValueError):
        return []
    vulns = response.get("vulns") if isinstance(response, Mapping) else None
    if not isinstance(vulns, list):
        return []
    advisories: list[Advisory] = []
    for vuln in vulns:
        if not isinstance(vuln, Mapping) or not vuln.get("id"):
            continue
        vid = str(vuln["id"])
        summary = str(vuln.get("summary") or vuln.get("details") or "").strip()
        summary = summary.splitlines()[0][:160] if summary else "No summary provided."
        advisories.append(
            Advisory(
                source="OSV",
                id=vid,
                target=target,
                version=version,
                summary=summary,
                url=f"https://osv.dev/vulnerability/{urllib.parse.quote(vid)}",
            )
        )
    return advisories


def query_github_advisories(
    repository: str,
    version: str,
    *,
    get_json: Callable[[str, Mapping[str, str]], Any] | None = None,
) -> list[Advisory]:
    """Query GitHub repository security advisories for ``owner/repo``."""
    fetcher = get_json or (lambda url, hdrs: _http_get_json(url, headers=hdrs))
    try:
        items = fetcher(
            f"https://api.github.com/repos/{repository}/security-advisories?per_page=20",
            _github_headers(),
        )
    except (urllib.error.URLError, TimeoutError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    advisories: list[Advisory] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        ghsa = str(item.get("ghsa_id") or "")
        if not ghsa:
            continue
        summary = str(item.get("summary") or "Repository security advisory").strip()
        url = str(item.get("html_url") or f"https://github.com/advisories/{ghsa}")
        advisories.append(
            Advisory(
                source="GHSA",
                id=ghsa,
                target=repository,
                version=version,
                summary=summary[:160],
                url=url,
            )
        )
    return advisories


def evaluate(
    root: Path = ROOT,
    *,
    tag_fetcher: Callable[[str], str | None] = fetch_latest_tag,
    osv_querier: Callable[[str, str], list[Advisory]] | None = None,
    ghsa_querier: Callable[[str, str], list[Advisory]] | None = None,
) -> tuple[list[DriftItem], dict[str, list[str]], list[Advisory]]:
    """Run all pin-drift and advisory checks."""
    pins = load_upstream_pins(root)
    locked_hts = load_locked_hts_versions(root)
    osv_fn = osv_querier or (lambda name, ver: query_osv_advisories(name, ver))
    ghsa_fn = ghsa_querier or (lambda repo, ver: query_github_advisories(repo, ver))

    latest_cache: dict[str, str | None] = {}
    drift: list[DriftItem] = []
    seen_advisory_keys: set[tuple[str, str, str]] = set()
    advisories: list[Advisory] = []

    def add_advisories(found: list[Advisory]) -> None:
        for item in found:
            key = (item.source, item.id, item.target)
            if key not in seen_advisory_keys:
                seen_advisory_keys.add(key)
                advisories.append(item)

    for pin in pins:
        if is_commit_sha(pin.ref):
            drift.append(
                DriftItem(
                    build=pin.build,
                    repository=pin.repository,
                    pinned=pin.ref[:12],
                    latest=None,
                    status="commit-pin",
                    recipes=pin.recipes,
                )
            )
            add_advisories(ghsa_fn(pin.repository, pin.ref[:12]))
            continue
        if pin.repository not in latest_cache:
            latest_cache[pin.repository] = tag_fetcher(pin.repository)
        latest = latest_cache[pin.repository]
        if latest is None:
            status = "unavailable"
        elif normalize_tag(pin.ref) == normalize_tag(latest):
            status = "current"
        else:
            status = "drifted"
        drift.append(
            DriftItem(
                build=pin.build,
                repository=pin.repository,
                pinned=pin.ref,
                latest=latest,
                status=status,
                recipes=pin.recipes,
            )
        )
        norm_ver = normalize_tag(pin.ref)
        add_advisories(osv_fn(pin.repository.rsplit("/", 1)[-1], norm_ver))
        add_advisories(ghsa_fn(pin.repository, norm_ver))

    for pkg_name, versions in sorted(locked_hts.items()):
        for version in versions:
            add_advisories(osv_fn(pkg_name, version))
            add_advisories(ghsa_fn(f"samtools/{pkg_name}", version))

    return drift, locked_hts, advisories


def render_report(
    drift: list[DriftItem],
    locked_hts: Mapping[str, list[str]],
    advisories: list[Advisory],
) -> str:
    """Format the tracking issue body as Markdown."""
    drifted = [item for item in drift if item.status == "drifted"]
    unavailable = [item for item in drift if item.status == "unavailable"]
    lines = [
        ISSUE_MARKER,
        "(AI): Weekly upstream pin and security advisory check for `native/upstream.toml` "
        "and locked `htslib`/`samtools`/`bcftools` packages in `pixi.lock`.",
        "",
        f"- **Drifted native pins:** {len(drifted)} of {len(drift)}",
        f"- **Security advisories found:** {len(advisories)}",
        "",
        "## Native upstream pin status",
        "",
    ]
    if drifted:
        lines.extend(
            [
                "| Build | Repository | Pinned | Latest | Recipes |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for item in drifted:
            recipes = ", ".join(f"`{r}`" for r in item.recipes)
            lines.append(
                f"| {item.build} | `{item.repository}` | `{item.pinned}` "
                f"| `{item.latest}` | {recipes} |"
            )
    else:
        lines.append("All tag-pinned native sources match their latest upstream tag.")

    if unavailable:
        lines.append("")
        lines.append("### Unreachable upstream tags")
        for item in unavailable:
            lines.append(f"- `{item.repository}` (pinned `{item.pinned}`)")

    lines.extend(["", "## Locked HTS suite versions (`pixi.lock`)", ""])
    if locked_hts:
        for pkg, versions in sorted(locked_hts.items()):
            lines.append(f"- **{pkg}:** {', '.join(f'`{v}`' for v in versions)}")
    else:
        lines.append("- No locked `htslib`/`samtools`/`bcftools` entries found.")

    lines.extend(["", "## Security advisories (OSV / GitHub)", ""])
    if advisories:
        lines.extend(
            [
                "| Source | Advisory | Target | Version | Summary |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for adv in advisories:
            lines.append(
                f"| {adv.source} | [{adv.id}]({adv.url}) | `{adv.target}` "
                f"| `{adv.version}` | {adv.summary} |"
            )
    else:
        lines.append("No matching advisories reported by OSV or GitHub.")
    lines.append("")
    return "\n".join(lines)


def publish_tracking_issue(repository: str, body: str) -> int:
    """Create or update the single open tracking issue marked with ``ISSUE_MARKER``."""
    listed = subprocess.run(
        [
            "gh",
            "issue",
            "list",
            "--repo",
            repository,
            "--state",
            "open",
            "--limit",
            "100",
            "--json",
            "number,body",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    issues = json.loads(listed.stdout or "[]")
    existing = next(
        (
            int(issue["number"])
            for issue in issues
            if isinstance(issue, Mapping)
            and ISSUE_MARKER in str(issue.get("body") or "")
        ),
        None,
    )
    if existing is not None:
        subprocess.run(
            [
                "gh",
                "issue",
                "edit",
                str(existing),
                "--repo",
                repository,
                "--body",
                body,
            ],
            check=True,
        )
        return existing
    created = subprocess.run(
        [
            "gh",
            "issue",
            "create",
            "--repo",
            repository,
            "--title",
            ISSUE_TITLE,
            "--body",
            body,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    match = re.search(r"/issues/(\d+)\b", created.stdout)
    return int(match.group(1)) if match else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    check_cmd = sub.add_parser(
        "check", help="Check pins and advisories and print Markdown."
    )
    check_cmd.add_argument("--json-out", type=Path, help="Optional JSON output path.")
    pub_cmd = sub.add_parser("publish", help="Create or update the tracking issue.")
    pub_cmd.add_argument("--repository", required=True)
    pub_cmd.add_argument("--body-file", type=Path, required=True)
    args = parser.parse_args(argv)

    if args.command == "check":
        drift, locked_hts, advisories = evaluate()
        report = render_report(drift, locked_hts, advisories)
        if args.json_out:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(
                json.dumps(
                    {
                        "drift": [item.__dict__ for item in drift],
                        "locked_hts": locked_hts,
                        "advisories": [adv.__dict__ for adv in advisories],
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
        print(report)
        return 0

    body = args.body_file.read_text(encoding="utf-8")
    issue_number = publish_tracking_issue(args.repository, body)
    print(f"Updated tracking issue #{issue_number}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
