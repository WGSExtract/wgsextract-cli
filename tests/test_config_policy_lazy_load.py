"""Regression tests for CLI-2: lazy loading wgsextract_cli.policy on non-empty config."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from wgsextract_cli.core import config, settings_schema
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.policy import SUPPORTED_REGIONS, load_default_policy

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_probe(code: str) -> dict[str, object]:
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(completed.stdout)


def test_non_empty_config_without_policy_keys_does_not_import_policy(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'cpu_threads = 4\nmemory_limit = "4G"\n[storage]\nworking_copies = "never"\n',
        encoding="utf-8",
    )
    probe = _run_probe(
        f"""
import json, sys
from pathlib import Path
from wgsextract_cli.core import config

config.set_config_path(Path({str(cfg)!r}))
config.reload_settings()
policy_mods = sorted(
    name for name in sys.modules
    if name == "wgsextract_cli.policy" or name.startswith("wgsextract_cli.policy.")
)
print(json.dumps({{
    "cpu_threads": config.settings["cpu_threads"],
    "working_copies": config.settings["storage"]["working_copies"],
    "policy_mods": policy_mods,
}}))
"""
    )
    assert probe["cpu_threads"] == 4
    assert probe["working_copies"] == "never"
    assert probe["policy_mods"] == []


def test_cli_version_with_non_empty_config_does_not_import_policy(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'cpu_threads = 2\nreference_library = "/tmp/wgse-ref"\n',
        encoding="utf-8",
    )
    probe = _run_probe(
        f"""
import contextlib, io, json, runpy, sys
sys.argv = ["wgsextract", "--config", {str(cfg)!r}, "--version"]
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    try:
        runpy.run_module("wgsextract_cli", run_name="__main__")
    except SystemExit as exc:
        assert exc.code == 0, exc.code
policy_mods = sorted(
    name for name in sys.modules
    if name == "wgsextract_cli.policy" or name.startswith("wgsextract_cli.policy.")
)
print(json.dumps({{"stdout": buf.getvalue().strip(), "policy_mods": policy_mods}}))
"""
    )
    assert probe["stdout"]
    assert probe["policy_mods"] == []


def test_use_type_and_policy_region_validate_lazily_when_set(tmp_path: Path) -> None:
    valid_cfg = tmp_path / "valid.toml"
    valid_cfg.write_text(
        'use_type = "ACADEMIC"\npolicy_region = "US"\n',
        encoding="utf-8",
    )
    with config.scoped_config(valid_cfg):
        typed = config.typed_settings()
        assert typed.use_type == "ACADEMIC"
        assert typed.policy_region == "US"

    bad_use_type = tmp_path / "bad_use.toml"
    bad_use_type.write_text('use_type = "unknown_mode"\n', encoding="utf-8")
    with pytest.raises(WGSExtractError, match="use_type"):
        with config.scoped_config(bad_use_type):
            pass

    bad_region = tmp_path / "bad_region.toml"
    bad_region.write_text('policy_region = "mars"\n', encoding="utf-8")
    with pytest.raises(WGSExtractError, match="policy_region"):
        with config.scoped_config(bad_region):
            pass


def test_policy_bounded_server_settings_validate_against_policy(tmp_path: Path) -> None:
    limits = load_default_policy().limits.http
    too_many = tmp_path / "too_many.toml"
    too_many.write_text(
        f"[server]\nmax_connections = {limits.max_connections_max + 1}\n",
        encoding="utf-8",
    )
    with pytest.raises(WGSExtractError, match="server.max_connections"):
        with config.scoped_config(too_many):
            pass

    bad_timeout = tmp_path / "bad_timeout.toml"
    bad_timeout.write_text(
        f"[server]\nheader_timeout_seconds = {limits.header_timeout_max_seconds + 5}\n",
        encoding="utf-8",
    )
    with pytest.raises(WGSExtractError, match="server.header_timeout_seconds"):
        with config.scoped_config(bad_timeout):
            pass


def test_lazy_module_constants_and_defaults_match_central_policy() -> None:
    policy = load_default_policy()
    assert settings_schema.POLICY_REGION_CHOICES == tuple(
        code.lower() for code in SUPPORTED_REGIONS
    )
    assert (
        settings_schema.DEFAULT_JOB_HISTORY_MIN_JOBS
        == policy.limits.jobs.history_min_jobs
    )
    assert (
        settings_schema.DEFAULT_JOB_HISTORY_MAX_BYTES
        == policy.limits.jobs.history_max_bytes
    )
    defaults = settings_schema.Settings()
    assert defaults.use_type == policy.licenses.use_types.default_use_type
    assert defaults.network_mode == policy.network_links.network_modes.default_cli_mode
    assert (
        settings_schema.SETTINGS["use_type"].default
        == policy.licenses.use_types.default_use_type
    )
    assert (
        settings_schema.SETTINGS["use_type"].info.choices
        == policy.licenses.use_types.ordered_use_types
    )
