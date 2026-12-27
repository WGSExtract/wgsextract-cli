"""Daemon binary discovery and in-process preflight helpers decoupled from server.worker."""

from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli.api._params import with_config_defaults
from wgsextract_cli.commands import serve as serve_cmd
from wgsextract_cli.server import (
    analysis_downloads,
    job_paths,
    job_rerun_plan,
    online_only_approval,
    operation_specs,
    path_guard,
    plan_helper,
    reference_resources,
)

ROOT = Path(__file__).resolve().parents[1]
DAEMON_DIR = ROOT / "daemon"

_GO_ENV_KEYS = (
    "HOME",
    "USERPROFILE",
    "XDG_CACHE_HOME",
    "GOPATH",
    "GOMODCACHE",
    "GOCACHE",
)
_HOST_GO_ENV: dict[str, str | None] = {key: os.environ.get(key) for key in _GO_ENV_KEYS}
_CACHED_DAEMON: Path | None = None
_TEMP_DAEMON_DIR: Path | None = None


def ensure_wgsextractd_binary() -> Path:
    """Return a usable ``wgsextractd`` binary, compiling once per test process if needed."""
    global _CACHED_DAEMON, _TEMP_DAEMON_DIR
    if _CACHED_DAEMON is not None and _CACHED_DAEMON.is_file():
        return _CACHED_DAEMON

    for env_key in ("WGSE_DAEMON_BIN", "WGSEXTRACTD_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            candidate = Path(raw)
            if not candidate.is_file():
                pytest.fail(f"{env_key}={raw!r} is not a file")
            _CACHED_DAEMON = candidate
            return candidate

    found = serve_cmd.find_wgsextractd()
    if found is not None:
        _CACHED_DAEMON = found
        return found

    go_bin = shutil.which("go")
    if not go_bin or not (DAEMON_DIR / "go.mod").is_file():
        pytest.skip("Go toolchain unavailable and WGSE_DAEMON_BIN is not set")

    binary_name = "wgsextractd.exe" if sys.platform == "win32" else "wgsextractd"
    tmp_dir = Path(tempfile.mkdtemp(prefix="wgsextractd-test-bin-"))
    _TEMP_DAEMON_DIR = tmp_dir
    atexit.register(shutil.rmtree, tmp_dir, True)
    dest = tmp_dir / binary_name

    build_env = {**os.environ, "CGO_ENABLED": "0", "GOPROXY": "off"}
    for key, value in _HOST_GO_ENV.items():
        if value is None:
            build_env.pop(key, None)
        else:
            build_env[key] = value

    result = subprocess.run(
        [go_bin, "build", "-trimpath", "-o", str(dest), "./cmd/wgsextractd"],
        cwd=DAEMON_DIR,
        env=build_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if result.returncode == 0 and dest.is_file():
        _CACHED_DAEMON = dest
        return dest
    stderr = result.stderr.strip()
    if "disabled by GOPROXY=off" in stderr or "toolchain not available" in stderr:
        pytest.skip(f"Go toolchain or module cache is not prepared offline: {stderr}")
    pytest.fail(
        f"go build ./cmd/wgsextractd failed (exit {result.returncode}):\n{stderr}"
    )


def estimate_adapter(
    *,
    allowed: Sequence[Path | str] | None = None,
    config_path: Path | str | None = None,
    default_outdir: str | None = None,
    network: str | None = None,
    allow_large_download: bool = False,
) -> plan_helper._EstimateAdapter:
    """In-process ``preflight.SubmissionPreparer`` matching ``plan_helper``."""
    return plan_helper._EstimateAdapter(
        plan_helper.PreflightContext(
            allowed=[str(p) for p in allowed] if allowed is not None else None,
            config_path=str(config_path) if config_path is not None else None,
            default_outdir=default_outdir,
            network=network,
            allow_large_download=allow_large_download,
        )
    )


def review_download_plan(
    kind: str,
    identifier: str,
    options: dict[str, Any] | None,
    guard: path_guard.PathGuard,
) -> dict[str, Any]:
    """Compute a reviewed public download plan directly through kept domain modules."""
    opts = dict(options or {})
    if kind == "reference":
        op_name = "ref/get"
        raw: dict[str, Any] = {"genome": identifier, **opts}
    elif kind == "resource":
        if identifier not in reference_resources.RESOURCE_INSTALLS:
            raise path_guard.RequestError(
                400, "usage", f"Unknown resource {identifier!r}."
            )
        op_name, fixed, allowed_opts = reference_resources.RESOURCE_INSTALLS[identifier]
        if set(opts) - allowed_opts:
            raise path_guard.RequestError(400, "usage", "Unsupported resource options.")
        raw = {**fixed, **opts}
    elif kind == "analysis":
        op_name = identifier
        raw = {
            k: v
            for k, v in opts.items()
            if k not in {"network", "download", "allow_large_download"}
        }
    else:
        raise path_guard.RequestError(400, "usage", f"Unsupported kind {kind!r}.")
    op = operation_specs.find_spec(op_name)
    values: dict[str, Any] = {
        **raw,
        "network": "off",
        "allow_large_download": False,
    }
    if kind == "analysis":
        values["download"] = True
        if not analysis_downloads.can_review(op_name, values):
            raise path_guard.RequestError(
                409, "download_review_unavailable", "Open the original tool."
            )
    params = with_config_defaults(path_guard.params_from_json(op, values))
    params = guard.check(params)
    inputs = job_paths.online_only_input_entries(op_name, params, values, guard)
    online_only_approval.require_online_only_approval(
        tuple(path for _, path in inputs.entries),
        inputs.unconfirmed_references,
        unconfirmed_annotations=inputs.unconfirmed_annotations,
        allow_online_only=False,
        digest=None,
    )
    return dict(job_rerun_plan.public_download_plan(params, guard))
