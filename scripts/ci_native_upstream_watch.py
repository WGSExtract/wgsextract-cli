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
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "native/upstream.toml"
PIXI_LOCK = "pixi.lock"
ISSUE_MARKER = "<!-- native-upstream-watch -->"
ISSUE_TITLE = "Native upstream tool drift and security advisory watch"
ISSUE_LABEL = "ci-automation"
TRUSTED_TRACKING_AUTHORS = frozenset({"github-actions[bot]", "app/github-actions"})
LOCKED_HTS_PACKAGES = ("htslib", "samtools", "bcftools")
HTTP_TIMEOUT_SECONDS = 20

_SEMVER_RE = re.compile(r"^v?\.?(\d+(?:\.\d+)*)(.*)$")
_RANGE_CLAUSE_RE = re.compile(r"^\s*(<=|>=|<|>|==|=)?\s*([^\s,<>=]+)\s*$")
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


@dataclass(frozen=True)
class AdvisoryCheckError:
    source: str  # "OSV" or "GHSA"
    target: str
    version: str
    error: str


@dataclass(frozen=True)
class AdvisoryQueryResult:
    advisories: tuple[Advisory, ...] = ()
    error: str | None = None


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


def _parse_version_key(version: str) -> tuple[tuple[int, ...], int, str] | None:
    """Parse a release version into a comparable ``(nums, release_rank, suffix)`` key."""
    text = version.strip()
    if not text or is_commit_sha(text):
        return None
    normalized = normalize_tag(text)
    match = _SEMVER_RE.match(normalized)
    if not match:
        return None
    nums = tuple(int(part) for part in match.group(1).split("."))
    suffix = match.group(2).split("+", 1)[0].strip().lower()
    if not suffix:
        return nums, 1, ""
    is_pre = suffix.startswith(
        ("-", "~", "a", "b", "rc", "alpha", "beta", "pre", "dev")
    )
    return nums, (0 if is_pre else 1), suffix


def _compare_versions(left: str, right: str) -> int | None:
    """Return -1, 0, or 1 comparing two release versions, or ``None`` if unparseable."""
    a = _parse_version_key(left)
    b = _parse_version_key(right)
    if a is None or b is None:
        return None
    a_nums, a_rank, a_suf = a
    b_nums, b_rank, b_suf = b
    width = max(len(a_nums), len(b_nums))

    def identifiers(suffix: str) -> tuple[tuple[int, int | str], ...]:
        return tuple(
            (0, int(part)) if part.isdigit() else (1, part)
            for part in suffix.lstrip("-").split(".")
        )

    a_key = (a_nums + (0,) * (width - len(a_nums)), a_rank, identifiers(a_suf))
    b_key = (b_nums + (0,) * (width - len(b_nums)), b_rank, identifiers(b_suf))
    if a_key < b_key:
        return -1
    if a_key > b_key:
        return 1
    return 0


def _version_matches_range(version: str, range_expr: str) -> bool | None:
    """Evaluate a GitHub ``vulnerable_version_range`` string against ``version``.

    Returns ``True``/``False`` when all clauses parse cleanly, or ``None`` when
    applicability cannot be determined (e.g. a commit-SHA pin or unknown syntax).
    """
    if _parse_version_key(version) is None:
        return None
    clauses = [part.strip() for part in range_expr.split(",") if part.strip()]
    if not clauses:
        return None
    for clause in clauses:
        match = _RANGE_CLAUSE_RE.match(clause)
        if not match:
            return None
        op = match.group(1) or "="
        bound = match.group(2)
        cmp_val = _compare_versions(version, bound)
        if cmp_val is None:
            return None
        if op == "<" and not (cmp_val < 0):
            return False
        if op == "<=" and not (cmp_val <= 0):
            return False
        if op == ">" and not (cmp_val > 0):
            return False
        if op == ">=" and not (cmp_val >= 0):
            return False
        if op in {"=", "=="} and not (cmp_val == 0):
            return False
    return True


def _github_advisory_applies(item: Mapping[str, Any], version: str) -> bool:
    """Return True unless the advisory state or version ranges exclude ``version``."""
    state = str(item.get("state") or "").strip().lower()
    if state in {"withdrawn", "rejected", "draft"}:
        return False
    vulns = item.get("vulnerabilities")
    if not isinstance(vulns, list) or not vulns:
        return True
    for vuln in vulns:
        if not isinstance(vuln, Mapping):
            return True
        vrange = vuln.get("vulnerable_version_range")
        if isinstance(vrange, str) and vrange.strip():
            matched = _version_matches_range(version, vrange)
            if matched is not False:
                return True
            continue
        patched = vuln.get("patched_versions") or vuln.get("first_patched_version")
        if isinstance(patched, Mapping):
            patched = patched.get("identifier")
        if isinstance(patched, str) and patched.strip():
            matched = _version_matches_range(version, f"< {patched.strip()}")
            if matched is not False:
                return True
            continue
        return True
    return False


def query_osv_advisories(
    target: str,
    version: str,
    *,
    ecosystem: str | None = None,
    post_json: Callable[[str, Mapping[str, Any], Mapping[str, str]], Any] | None = None,
) -> AdvisoryQueryResult:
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
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        return AdvisoryQueryResult(error=str(exc) or exc.__class__.__name__)
    if not isinstance(response, Mapping):
        return AdvisoryQueryResult(error="Unexpected non-object response from OSV.")
    vulns = response.get("vulns")
    if vulns is None:
        return AdvisoryQueryResult()
    if not isinstance(vulns, list):
        return AdvisoryQueryResult(error="Unexpected vulns payload from OSV.")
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
    return AdvisoryQueryResult(advisories=tuple(advisories))


def query_github_advisories(
    repository: str,
    version: str,
    *,
    get_json: Callable[[str, Mapping[str, str]], Any] | None = None,
) -> AdvisoryQueryResult:
    """Query GitHub repository security advisories for ``owner/repo`` at ``version``."""
    fetcher = get_json or (lambda url, hdrs: _http_get_json(url, headers=hdrs))
    try:
        items = fetcher(
            f"https://api.github.com/repos/{repository}/security-advisories?per_page=100",
            _github_headers(),
        )
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        return AdvisoryQueryResult(error=str(exc) or exc.__class__.__name__)
    if not isinstance(items, list):
        return AdvisoryQueryResult(
            error="Unexpected non-list response from GitHub security advisories API."
        )
    advisories: list[Advisory] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        ghsa = str(item.get("ghsa_id") or "")
        if not ghsa or not _github_advisory_applies(item, version):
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
    return AdvisoryQueryResult(advisories=tuple(advisories))


def _coerce_query_result(
    raw: AdvisoryQueryResult | list[Advisory],
) -> AdvisoryQueryResult:
    if isinstance(raw, AdvisoryQueryResult):
        return raw
    return AdvisoryQueryResult(advisories=tuple(raw))


def evaluate(
    root: Path = ROOT,
    *,
    tag_fetcher: Callable[[str], str | None] = fetch_latest_tag,
    osv_querier: Callable[[str, str], AdvisoryQueryResult | list[Advisory]]
    | None = None,
    ghsa_querier: Callable[[str, str], AdvisoryQueryResult | list[Advisory]]
    | None = None,
) -> tuple[
    list[DriftItem],
    dict[str, list[str]],
    list[Advisory],
    list[AdvisoryCheckError],
]:
    """Run all pin-drift and advisory checks."""
    pins = load_upstream_pins(root)
    locked_hts = load_locked_hts_versions(root)
    osv_fn = osv_querier or (lambda name, ver: query_osv_advisories(name, ver))
    ghsa_fn = ghsa_querier or (lambda repo, ver: query_github_advisories(repo, ver))

    latest_cache: dict[str, str | None] = {}
    drift: list[DriftItem] = []
    seen_advisory_keys: set[tuple[str, str, str, str]] = set()
    seen_error_keys: set[tuple[str, str, str]] = set()
    advisories: list[Advisory] = []
    advisory_errors: list[AdvisoryCheckError] = []
    query_cache: dict[tuple[str, str, str], AdvisoryQueryResult] = {}

    def run_advisory_query(
        source: str,
        fn: Callable[[str, str], AdvisoryQueryResult | list[Advisory]],
        target: str,
        version: str,
    ) -> None:
        cache_key = (source, target, version)
        if cache_key not in query_cache:
            query_cache[cache_key] = _coerce_query_result(fn(target, version))
        result = query_cache[cache_key]
        if result.error is not None and cache_key not in seen_error_keys:
            seen_error_keys.add(cache_key)
            advisory_errors.append(
                AdvisoryCheckError(
                    source=source,
                    target=target,
                    version=version,
                    error=result.error,
                )
            )
        for item in result.advisories:
            key = (item.source, item.id, item.target, item.version)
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
            run_advisory_query("GHSA", ghsa_fn, pin.repository, pin.ref)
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
        run_advisory_query("OSV", osv_fn, pin.repository.rsplit("/", 1)[-1], norm_ver)
        run_advisory_query("GHSA", ghsa_fn, pin.repository, norm_ver)

    for pkg_name, versions in sorted(locked_hts.items()):
        for version in versions:
            run_advisory_query("OSV", osv_fn, pkg_name, version)
            run_advisory_query("GHSA", ghsa_fn, f"samtools/{pkg_name}", version)

    return drift, locked_hts, advisories, advisory_errors


def render_report(
    drift: list[DriftItem],
    locked_hts: Mapping[str, list[str]],
    advisories: list[Advisory],
    advisory_errors: list[AdvisoryCheckError] | tuple[AdvisoryCheckError, ...] = (),
) -> str:
    """Format the tracking issue body as Markdown."""
    drifted = [item for item in drift if item.status == "drifted"]
    unavailable = [item for item in drift if item.status == "unavailable"]
    drift_note = f" ({len(unavailable)} unreachable)" if unavailable else ""
    advisory_note = (
        f" ({len(advisory_errors)} check(s) failed)" if advisory_errors else ""
    )
    lines = [
        ISSUE_MARKER,
        "(AI): Weekly upstream pin and security advisory check for `native/upstream.toml` "
        "and locked `htslib`/`samtools`/`bcftools` packages in `pixi.lock`.",
        "",
        f"- **Drifted native pins:** {len(drifted)} of {len(drift)}{drift_note}",
        f"- **Security advisories found:** {len(advisories)}{advisory_note}",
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
    elif unavailable:
        lines.append(
            "Upstream tag checks were incomplete; no drift was observed among "
            "reachable sources, but some upstream tags could not be fetched."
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
            version_display = (
                adv.version[:12] if is_commit_sha(adv.version) else adv.version
            )
            lines.append(
                f"| {adv.source} | [{adv.id}]({adv.url}) | `{adv.target}` "
                f"| `{version_display}` | {adv.summary} |"
            )
    elif advisory_errors:
        lines.append(
            "Advisory checks were incomplete because one or more upstream "
            "advisory queries failed (see errors below)."
        )
    else:
        lines.append("No matching advisories reported by OSV or GitHub.")

    if advisory_errors:
        lines.append("")
        lines.append("### Advisory check errors")
        for err in advisory_errors:
            err_version = (
                err.version[:12] if is_commit_sha(err.version) else err.version
            )
            lines.append(
                f"- {err.source} `{err.target}` (`{err_version}`): {err.error}"
            )
    lines.append("")
    return "\n".join(lines)


def _issue_author_login(issue: Mapping[str, Any]) -> str:
    for key in ("user", "author"):
        actor = issue.get(key)
        if isinstance(actor, Mapping) and actor.get("login"):
            return str(actor["login"])
    return ""


def _issue_label_names(issue: Mapping[str, Any]) -> set[str]:
    labels = issue.get("labels")
    if not isinstance(labels, list):
        return set()
    names: set[str] = set()
    for label in labels:
        if isinstance(label, Mapping) and label.get("name"):
            names.add(str(label["name"]))
        elif isinstance(label, str) and label:
            names.add(label)
    return names


def _is_trusted_tracking_issue(issue: Mapping[str, Any]) -> bool:
    return (
        "pull_request" not in issue
        and _issue_author_login(issue) in TRUSTED_TRACKING_AUTHORS
        and ISSUE_LABEL in _issue_label_names(issue)
        and ISSUE_MARKER in str(issue.get("body") or "")
    )


def _flatten_paginated_issues(raw: Any) -> list[Mapping[str, Any]]:
    issues: list[Mapping[str, Any]] = []
    if not isinstance(raw, list):
        return issues
    for entry in raw:
        if isinstance(entry, list):
            issues.extend(item for item in entry if isinstance(item, Mapping))
        elif isinstance(entry, Mapping):
            issues.append(entry)
    return issues


def publish_tracking_issue(
    repository: str,
    body: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> int:
    """Create or update the single automation-owned tracking issue marked with
    ``ISSUE_MARKER``."""
    listed = runner(
        [
            "gh",
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repository}/issues?state=open&labels={ISSUE_LABEL}&per_page=100",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    issues = _flatten_paginated_issues(json.loads(listed.stdout or "[]"))
    matches = [
        int(issue["number"])
        for issue in issues
        if _is_trusted_tracking_issue(issue) and issue.get("number") is not None
    ]
    existing = min(matches) if matches else None
    if existing is not None:
        runner(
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
    created = runner(
        [
            "gh",
            "issue",
            "create",
            "--repo",
            repository,
            "--title",
            ISSUE_TITLE,
            "--label",
            ISSUE_LABEL,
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
        drift, locked_hts, advisories, advisory_errors = evaluate()
        report = render_report(drift, locked_hts, advisories, advisory_errors)
        if args.json_out:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(
                json.dumps(
                    {
                        "drift": [item.__dict__ for item in drift],
                        "locked_hts": locked_hts,
                        "advisories": [adv.__dict__ for adv in advisories],
                        "advisory_errors": [err.__dict__ for err in advisory_errors],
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
