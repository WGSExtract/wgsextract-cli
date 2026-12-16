"""Regression tests for #2753 (CLI-1): config layering, --show-origin, and
explicit opt-in persistence for ``ref bootstrap``."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.aadr_fixtures import fake_aadr_download as fake_aadr_download
from tests.home_isolation import snapshot_targets, target_write_violations
from wgsextract_cli import api
from wgsextract_cli.core import config, execution_context
from wgsextract_cli.main import main


def _fake_bootstrap(path: str, *, cancel_event=None) -> bool:
    Path(path).mkdir(parents=True, exist_ok=True)
    return True


def _clear_default_configs() -> tuple[Path, Path]:
    """Remove all default config files inside the test's isolated home."""
    config.set_config_path(None)
    workspace_config = Path.home() / "wgs-extract" / "config.toml"
    legacy_paths = config.legacy_config_paths()
    for path in [*legacy_paths, workspace_config]:
        path.unlink(missing_ok=True)
    config.reload_settings()
    return legacy_paths[-1], workspace_config


def _rows_by_key(stdout: str) -> dict[str, str]:
    rows: dict[str, str] = {}
    for line in stdout.splitlines():
        parts = line.split()
        if parts:
            rows[parts[0]] = line
    return rows


def test_2753_bootstrap_ref_does_not_persist_config_without_opt_in(
    tmp_path, monkeypatch, fake_aadr_download
):
    legacy, workspace_config = _clear_default_configs()
    reflib = tmp_path / "one-off-reference"
    monkeypatch.setattr(
        "wgsextract_cli.core.reference_processing.download_bootstrap", _fake_bootstrap
    )

    api.ref.bootstrap(api.RefBootstrapParams(ref=reflib))

    assert not workspace_config.exists()
    assert not legacy.exists()
    config.reload_settings()
    assert "reference_library" not in config.settings


def test_2753_bootstrap_cli_ref_does_not_persist_config_without_opt_in(
    tmp_path, monkeypatch, fake_aadr_download
):
    legacy, workspace_config = _clear_default_configs()
    reflib = tmp_path / "cli-one-off-reference"
    monkeypatch.setattr(
        "wgsextract_cli.core.reference_processing.download_bootstrap", _fake_bootstrap
    )

    main(["ref", "bootstrap", "--ref", str(reflib)])

    assert not workspace_config.exists()
    assert not legacy.exists()
    config.reload_settings()
    assert "reference_library" not in config.settings


def test_2753_bootstrap_save_config_opt_in_persists_reference_library(
    tmp_path, monkeypatch, fake_aadr_download
):
    legacy, workspace_config = _clear_default_configs()
    reflib = tmp_path / "saved-reference"
    monkeypatch.setattr(
        "wgsextract_cli.core.reference_processing.download_bootstrap", _fake_bootstrap
    )

    main(["ref", "bootstrap", "--ref", str(reflib), "--save-config"])

    assert workspace_config.is_file()
    assert not legacy.exists()
    assert config.read_toml(workspace_config)["reference_library"] == str(reflib)

    # Server jobs never mutate config.toml even when save_config=True.
    workspace_config.unlink()
    config.reload_settings()
    with execution_context.bound(server_job=True):
        api.ref.bootstrap(api.RefBootstrapParams(ref=reflib, save_config=True))
    assert not workspace_config.exists()


def test_2753_workspace_config_layers_over_legacy_config():
    legacy, workspace_config = _clear_default_configs()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy_text = (
        "cpu_threads = 2\n"
        'memory_limit = "4G"\n'
        "[storage]\n"
        'working_copies = "never"\n'
        "working_copy_max_size = 10.0\n"
    )
    legacy.write_text(legacy_text, encoding="utf-8")

    workspace_config.parent.mkdir(parents=True, exist_ok=True)
    workspace_config.write_text(
        "cpu_threads = 8\n"
        'output_directory = "/workspace/outputs"\n'
        "[storage]\n"
        "working_copy_max_size = 50.0\n",
        encoding="utf-8",
    )

    config.reload_settings()

    assert config.get_config_path() == workspace_config
    assert config.settings["cpu_threads"] == 8
    assert config.settings["output_directory"] == "/workspace/outputs"
    assert config.settings["memory_limit"] == "4G"
    assert config.settings["storage"] == {
        "working_copies": "never",
        "working_copy_max_size": 50.0,
    }

    # Saving updates workspace_config and never writes back to the legacy file.
    config.save_config({"keep_awake": True})
    assert config.read_toml(workspace_config)["keep_awake"] is True
    assert legacy.read_text(encoding="utf-8") == legacy_text


def test_2753_legacy_only_install_keeps_saving_to_legacy_config():
    legacy, workspace_config = _clear_default_configs()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("cpu_threads = 3\n", encoding="utf-8")

    config.reload_settings()

    assert config.get_config_path() == legacy
    config.save_config({"cpu_threads": 6})
    assert config.read_toml(legacy)["cpu_threads"] == 6
    assert not workspace_config.exists()


def test_2753_explicit_config_flag_isolates_from_legacy_and_workspace(tmp_path):
    legacy, workspace_config = _clear_default_configs()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text('memory_limit = "4G"\n', encoding="utf-8")
    workspace_config.parent.mkdir(parents=True, exist_ok=True)
    workspace_config.write_text(
        'output_directory = "/workspace/out"\n', encoding="utf-8"
    )

    own = tmp_path / "explicit.toml"
    own.write_text("cpu_threads = 6\n", encoding="utf-8")

    with config.scoped_config(own):
        assert config.settings["cpu_threads"] == 6
        assert "memory_limit" not in config.settings
        assert "output_directory" not in config.settings


def test_2753_config_show_origin_reports_effective_source_per_setting(
    tmp_path, capsys: pytest.CaptureFixture[str]
):
    legacy, workspace_config = _clear_default_configs()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        "threads = 2\n"
        'memory_limit = "4G"\n'
        "[storage]\n"
        'working_copies = "never"\n'
        "working_copy_max_size = 10.0\n",
        encoding="utf-8",
    )
    workspace_config.parent.mkdir(parents=True, exist_ok=True)
    workspace_config.write_text(
        "cpu_threads = 8\n"
        'output_directory = "/workspace/outputs"\n'
        "[storage]\n"
        "working_copy_max_size = 50.0\n",
        encoding="utf-8",
    )

    main(["config", "--show-origin"])
    out = capsys.readouterr().out
    rows = _rows_by_key(out)

    assert "8" in rows["cpu_threads"]
    assert str(workspace_config) in rows["cpu_threads"]
    assert str(legacy) not in rows["cpu_threads"]

    assert "/workspace/outputs" in rows["output_directory"]
    assert str(workspace_config) in rows["output_directory"]

    assert "4G" in rows["memory_limit"]
    assert str(legacy) in rows["memory_limit"]

    assert "never" in rows["storage.working_copies"]
    assert str(legacy) in rows["storage.working_copies"]

    assert "50.0" in rows["storage.working_copy_max_size"]
    assert str(workspace_config) in rows["storage.working_copy_max_size"]

    assert "[DEFAULT/UNSET]" in rows["reference_library"]
    assert "default" in rows["reference_library"]

    # Explicit --config isolates both values and origins to that single file.
    own = tmp_path / "explicit.toml"
    own.write_text("cpu_threads = 5\n", encoding="utf-8")
    main(["--config", str(own), "config", "--show-origin"])
    explicit_rows = _rows_by_key(capsys.readouterr().out)

    assert "5" in explicit_rows["cpu_threads"]
    assert str(own.resolve()) in explicit_rows["cpu_threads"]
    assert "[DEFAULT/UNSET]" in explicit_rows["memory_limit"]
    assert "[DEFAULT/UNSET]" in explicit_rows["output_directory"]


def test_2753_real_config_write_guard_detects_new_and_modified_files(tmp_path):
    legacy_dir = tmp_path / ".config" / "wgsextract"
    workspace_cfg = tmp_path / "wgs-extract" / "config.toml"
    baseline = snapshot_targets([legacy_dir, workspace_cfg])

    assert target_write_violations(baseline) == []

    legacy_dir.mkdir(parents=True)
    leaked = legacy_dir / "config.toml"
    leaked.write_text('reference_library = "/leaked"\n', encoding="utf-8")

    assert target_write_violations(baseline) == [str(leaked)]

    workspace_cfg.parent.mkdir(parents=True)
    workspace_cfg.write_text("cpu_threads = 2\n", encoding="utf-8")
    assert set(target_write_violations(baseline)) == {str(leaked), str(workspace_cfg)}
