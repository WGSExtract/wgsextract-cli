#!/usr/bin/env python3
"""Validate GitHub Actions pins, checkout credentials and workflow defaults."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

ROOT = Path(__file__).resolve().parents[1]
# Workflows, and the repository's own composite actions.
WORKFLOW_GLOBS = (".github/workflows/*.y*ml", ".github/actions/**/action.y*ml")
# Remote actions that only one local composite action may wrap, so their pins
# and inputs (such as the Pixi version and cache policy) live in one place.
WRAPPED_ACTIONS = {
    "swatinem/rust-cache": ".github/actions/rust-cache/action.yml",
    "actions/setup-go": ".github/actions/setup-gui/action.yml",
    "actions/setup-node": ".github/actions/setup-gui/action.yml",
    "prefix-dev/setup-pixi": ".github/actions/setup-pixi/action.yml",
}
PINNED_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
VERSION_RE = re.compile(r"^v\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
DOCKER_DIGEST_RE = re.compile(r"^docker://[^@\s]+@sha256:[0-9a-f]{64}$")
EXPR_RE = re.compile(r"\$\{\{(.*?)\}\}", re.S)
# Untrusted GitHub contexts that must be passed via env: rather than interpolated
# directly into shell `run:` scripts (zizmor template-injection audit).
UNTRUSTED_RUN_CONTEXT_RE = re.compile(
    r"\bgithub\.(?:"
    r"head_ref|"
    r"event\.(?:"
    r"issue\.(?:title|body)|"
    r"pull_request\.(?:title|body|head\.(?:ref|label))|"
    r"comment\.body|"
    r"review\.body|"
    r"review_comment\.body|"
    r"discussion\.(?:title|body)|"
    r"head_commit\.(?:message|author\.(?:name|email))|"
    r"commits\b|"
    r"pages\.[^.\s]+\.page_name|"
    r"workflow_run\.(?:head_branch|display_title)"
    r"))\b"
)
UNTRUSTED_PR_HEAD_REF_RE = re.compile(
    r"\bgithub\.(?:head_ref|event\.pull_request\.head\.(?:sha|ref))\b"
)
UNTRUSTED_WORKFLOW_RUN_REF_RE = re.compile(
    r"\bgithub\.event\.workflow_run\.(?:head_sha|head_branch)\b"
)
CHECKOUT_WRITE_EXCEPTIONS = {
    ("app_release_watch.yml", "main-site", "Checkout main site for release update"),
    ("pages.yml", "sync-main-site", "Checkout wgsextract.github.io"),
    ("pixi_updates.yml", "pull-request", "Checkout for lockfile update"),
    ("release.yml", "tag", "Checkout for release tag"),
}
CHECKOUT_EXCEPTION_COMMENT = "allow-persist-credentials:"


# Each version/SHA lives in its workflow, so Dependabot need not update a
# duplicate table. Adding a new action source still requires an explicit review.
ALLOWED_ACTIONS = {
    "swatinem/rust-cache",
    "actions/cache",
    "actions/cache/restore",
    "actions/cache/save",
    "actions/checkout",
    "actions/configure-pages",
    "actions/deploy-pages",
    "actions/download-artifact",
    "actions/setup-go",
    "actions/setup-node",
    "actions/setup-python",
    "actions/upload-artifact",
    "actions/upload-pages-artifact",
    "github/codeql-action/analyze",
    "github/codeql-action/init",
    "github/codeql-action/upload-sarif",
    "msys2/setup-msys2",
    "prefix-dev/setup-pixi",
    "softprops/action-gh-release",
}


def _scalar(node: Node | None) -> str:
    return node.value if isinstance(node, ScalarNode) else ""


def _mapping(node: Node | None, path: Path, errors: list[str]) -> dict[str, Node]:
    result: dict[str, Node] = {}
    if isinstance(node, MappingNode):
        for key, value in node.value:
            name = _scalar(key).lower()
            if name in result:
                errors.append(f"{path}:{key.start_mark.line + 1}: duplicate {name} key")
            result[name] = value
    return result


def _validate_concurrency(node: Node | None, path: Path, errors: list[str]) -> None:
    """Cover queue:max until actionlint understands GitHub's new schema key."""
    fields = _mapping(node, path, errors)
    if "queue" not in fields:
        return
    location = f"{path}:{fields['queue'].start_mark.line + 1}"
    if _scalar(fields["queue"]) != "max":
        errors.append(f"{location}: queue must be max")
    cancel = fields.get("cancel-in-progress")
    if cancel is not None and _scalar(cancel).lower() != "false":
        errors.append(f"{location}: queue:max conflicts with cancel-in-progress")


def _comment(node: ScalarNode, lines: list[str]) -> str:
    mark = node.end_mark
    if mark.line >= len(lines):
        return ""
    line = lines[mark.line][mark.column :]
    return line.partition("#")[2].strip()


def _action_errors(node: ScalarNode, path: Path, lines: list[str]) -> list[str]:
    target = node.value
    location = f"{path}:{node.start_mark.line + 1}"
    if target.startswith(("./", "../")):
        return []
    if target.startswith("docker://"):
        if not DOCKER_DIGEST_RE.fullmatch(target):
            return [f"{location}: Docker action must be pinned to a full sha256 digest"]
        return []
    if "@" not in target:
        return [f"{location}: remote action is missing @ref"]

    action, ref = target.rsplit("@", 1)
    normalized_action = action.lower()
    wrapper = WRAPPED_ACTIONS.get(normalized_action)
    if wrapper and path.as_posix() != wrapper:
        return [
            f"{location}: use ./{Path(wrapper).parent.as_posix()} instead of {action}"
        ]
    if normalized_action not in ALLOWED_ACTIONS:
        return [
            f"{location}: add {normalized_action} to ALLOWED_ACTIONS after reviewing its source"
        ]

    errors = []
    if not PINNED_SHA_RE.fullmatch(ref):
        errors.append(f"{location}: {action} is not pinned to a full commit SHA")
    comment = _comment(node, lines).split()
    if not comment or not VERSION_RE.fullmatch(comment[0]):
        errors.append(f"{location}: {action} needs a version comment such as # v1.2.3")
    return errors


def _triggers(node: Node | None, path: Path, errors: list[str]) -> set[str]:
    """Return lowercase event trigger names declared under top-level ``on:``."""
    if isinstance(node, ScalarNode):
        return {node.value.lower()}
    if isinstance(node, SequenceNode):
        return {_scalar(item).lower() for item in node.value if _scalar(item)}
    if isinstance(node, MappingNode):
        return set(_mapping(node, path, errors))
    return set()


def _validate_run_script(run: Node | None, path: Path, errors: list[str]) -> None:
    if not isinstance(run, ScalarNode):
        return
    for match in EXPR_RE.finditer(run.value):
        expr = match.group(1)
        if bad := UNTRUSTED_RUN_CONTEXT_RE.search(expr):
            errors.append(
                f"{path}:{run.start_mark.line + 1}: pass {bad.group(0)} through env: "
                "instead of interpolating it directly in run: (template-injection)"
            )


def _validate_steps(
    steps: Node | None,
    path: Path,
    job: str,
    lines: list[str],
    errors: list[str],
    *,
    triggers: set[str] | None = None,
) -> None:
    if not isinstance(steps, SequenceNode):
        return
    active_triggers = triggers or set()
    for step in steps.value:
        fields = _mapping(step, path, errors)
        _validate_run_script(fields.get("run"), path, errors)
        uses = fields.get("uses")
        if not isinstance(uses, ScalarNode):
            continue
        errors.extend(_action_errors(uses, path, lines))
        if uses.value.partition("@")[0].lower() != "actions/checkout":
            continue
        inputs = _mapping(fields.get("with"), path, errors)
        ref = _scalar(inputs.get("ref"))
        if "pull_request_target" in active_triggers and UNTRUSTED_PR_HEAD_REF_RE.search(
            ref
        ):
            errors.append(
                f"{path}:{uses.start_mark.line + 1}: pull_request_target must not "
                "check out untrusted PR head ref (dangerous-triggers)"
            )
        if "workflow_run" in active_triggers and UNTRUSTED_WORKFLOW_RUN_REF_RE.search(
            ref
        ):
            errors.append(
                f"{path}:{uses.start_mark.line + 1}: workflow_run must not check out "
                "triggering run head ref directly (dangerous-triggers)"
            )
        credentials = inputs.get("persist-credentials")
        if _scalar(credentials).lower() == "false":
            continue
        if (
            job
            and (path.name, job, _scalar(fields.get("name")))
            in CHECKOUT_WRITE_EXCEPTIONS
            and isinstance(credentials, ScalarNode)
            and credentials.value == "true"
            and (comment := _comment(credentials, lines)).startswith(
                CHECKOUT_EXCEPTION_COMMENT
            )
            and comment.removeprefix(CHECKOUT_EXCEPTION_COMMENT).strip()
        ):
            continue
        errors.append(
            f"{path}:{uses.start_mark.line + 1}: checkout requires persist-credentials: false"
        )


def _validate_permissions(
    permissions: Node | None,
    path: Path,
    errors: list[str],
    *,
    required: bool,
    scope: str,
) -> None:
    if permissions is None:
        if required:
            errors.append(f"{path}: declare {scope} permissions")
        return
    if isinstance(permissions, MappingNode):
        return
    value = _scalar(permissions).lower()
    if value in {"read-all", "write-all"}:
        errors.append(
            f"{path}:{permissions.start_mark.line + 1}: {scope} permissions must use "
            f"an explicit mapping instead of {value!r} (excessive-permissions)"
        )
    elif required:
        errors.append(f"{path}: declare {scope} permissions")


def validate_dependabot(path: Path, text: str) -> list[str]:
    """Ensure every Dependabot ecosystem update enforces a release cooldown."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return [f"{path}: {exc}"]
    if not isinstance(data, dict) or not isinstance(data.get("updates"), list):
        return [f"{path}: dependabot config must declare an updates list"]
    errors: list[str] = []
    for index, entry in enumerate(data["updates"]):
        if not isinstance(entry, dict):
            errors.append(f"{path}: update #{index} must be a mapping")
            continue
        eco = entry.get("package-ecosystem", f"#{index}")
        cooldown = entry.get("cooldown")
        days = cooldown.get("default-days") if isinstance(cooldown, dict) else None
        if not isinstance(days, int) or isinstance(days, bool) or days < 1:
            errors.append(
                f"{path}: {eco} update needs cooldown.default-days >= 1 (supply-chain hardening)"
            )
    return errors


def validate_workflow(path: Path, text: str) -> list[str]:
    """Validate actual YAML fields rather than examples embedded in shell scripts."""
    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError as exc:
        return [f"{path}: {exc}"]
    errors: list[str] = []
    lines = text.splitlines()
    fields = _mapping(root, path, errors)
    if path.parts[:2] == (".github", "actions"):
        runs = _mapping(fields.get("runs"), path, errors)
        _validate_steps(runs.get("steps"), path, "", lines, errors)
        image = runs.get("image")
        if (
            _scalar(runs.get("using")) == "docker"
            and isinstance(image, ScalarNode)
            and image.value.startswith("docker://")
        ):
            errors.extend(_action_errors(image, path, lines))
        return errors

    triggers = _triggers(fields.get("on"), path, errors)
    _validate_permissions(
        fields.get("permissions"), path, errors, required=True, scope="top-level"
    )
    _validate_concurrency(fields.get("concurrency"), path, errors)
    for name, job in _mapping(fields.get("jobs"), path, errors).items():
        job_fields = _mapping(job, path, errors)
        _validate_permissions(
            job_fields.get("permissions"),
            path,
            errors,
            required=False,
            scope=f"job {name}",
        )
        _validate_concurrency(job_fields.get("concurrency"), path, errors)
        uses = job_fields.get("uses")
        if isinstance(uses, ScalarNode):
            errors.extend(_action_errors(uses, path, lines))
            continue
        timeout = _scalar(job_fields.get("timeout-minutes"))
        if not re.fullmatch(r"[1-9][0-9]*|\$\{\{\s*.+?\s*\}\}", timeout, re.S):
            errors.append(
                f"{path}:{job.start_mark.line + 1}: {name} needs timeout-minutes"
            )
        _validate_steps(
            job_fields.get("steps"), path, name, lines, errors, triggers=triggers
        )
    return errors


def validate_workflows() -> list[str]:
    errors: list[str] = []
    for workflow in sorted(path for glob in WORKFLOW_GLOBS for path in ROOT.glob(glob)):
        errors.extend(
            validate_workflow(
                workflow.relative_to(ROOT), workflow.read_text(encoding="utf-8")
            )
        )
    dependabot = ROOT / ".github" / "dependabot.yml"
    if dependabot.is_file():
        errors.extend(
            validate_dependabot(
                dependabot.relative_to(ROOT), dependabot.read_text(encoding="utf-8")
            )
        )
    return errors


def main() -> int:
    errors = validate_workflows()
    if errors:
        print("GitHub Actions policy failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1

    print("GitHub Actions policy passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
