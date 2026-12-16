"""Unit tests for the real-user-config write guard and @pytest.mark.real_config
layer merging in ``tests/home_isolation.py`` (#2753)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.home_isolation import (
    merged_real_config_text,
    snapshot_targets,
    target_write_violations,
)
from wgsextract_cli.core import config


def test_2753_guard_detects_create_modify_and_delete(tmp_path: Path) -> None:
    legacy_dir = tmp_path / ".config" / "wgsextract"
    workspace_cfg = tmp_path / "wgs-extract" / "config.toml"
    baseline = snapshot_targets([legacy_dir, workspace_cfg])

    assert target_write_violations(baseline) == []

    # 1. Creating files triggers violations.
    legacy_dir.mkdir(parents=True)
    leaked = legacy_dir / "config.toml"
    leaked.write_text('reference_library = "/leaked"\n', encoding="utf-8")
    assert target_write_violations(baseline) == [str(leaked)]

    workspace_cfg.parent.mkdir(parents=True)
    workspace_cfg.write_text("cpu_threads = 2\n", encoding="utf-8")
    assert set(target_write_violations(baseline)) == {str(leaked), str(workspace_cfg)}

    # 2. Modifying an existing file triggers a violation.
    existing_baseline = snapshot_targets([legacy_dir, workspace_cfg])
    assert target_write_violations(existing_baseline) == []
    workspace_cfg.write_text("cpu_threads = 16\n", encoding="utf-8")
    assert target_write_violations(existing_baseline) == [str(workspace_cfg)]

    # 3. Deleting/unlinking an existing file triggers a violation.
    delete_baseline = snapshot_targets([legacy_dir, workspace_cfg])
    leaked.unlink()
    workspace_cfg.unlink()
    assert set(target_write_violations(delete_baseline)) == {
        str(leaked),
        str(workspace_cfg),
    }


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_2753_guard_detects_symlink_target_writes_and_repoints(tmp_path: Path) -> None:
    legacy_dir = tmp_path / ".config" / "wgsextract"
    legacy_dir.mkdir(parents=True)
    real_target = tmp_path / "real-store" / "config.toml"
    real_target.parent.mkdir(parents=True)
    real_target.write_text("cpu_threads = 4\n", encoding="utf-8")
    link_cfg = legacy_dir / "config.toml"
    link_cfg.symlink_to(real_target)

    ws_target = tmp_path / "real-store" / "workspace-config.toml"
    ws_target.write_text("keep_awake = false\n", encoding="utf-8")
    ws_link = tmp_path / "wgs-extract" / "config.toml"
    ws_link.parent.mkdir(parents=True)
    ws_link.symlink_to(ws_target)

    baseline = snapshot_targets([legacy_dir, ws_link])
    assert target_write_violations(baseline) == []

    # Writing through the symlink modifies the resolved target in place.
    real_target.write_text("cpu_threads = 12\n", encoding="utf-8")
    ws_target.unlink()
    violations = set(target_write_violations(baseline))
    assert str(real_target.resolve()) in violations
    assert str(ws_target.resolve()) in violations

    # Repointing a symlink to another file is also caught.
    other_target = tmp_path / "real-store" / "other.toml"
    other_target.write_text("cpu_threads = 1\n", encoding="utf-8")
    repoint_baseline = snapshot_targets([legacy_dir])
    link_cfg.unlink()
    link_cfg.symlink_to(other_target)
    assert str(link_cfg) in set(target_write_violations(repoint_baseline))


def test_2753_merged_real_config_text_preserves_layered_settings_without_state_dir(
    tmp_path: Path,
) -> None:
    legacy = tmp_path / "legacy.toml"
    workspace = tmp_path / "workspace.toml"
    legacy.write_text(
        'state_directory = "/real/state"\n'
        "threads = 2\n"
        'memory_limit = "4G"\n'
        "[storage]\n"
        'working_copies = "never"\n'
        "working_copy_max_size = 10.0\n"
        "[y_trees.mytree]\n"
        'name = "Legacy"\n'
        'version = "1.0"\n',
        encoding="utf-8",
    )
    workspace.write_text(
        'state_directory = "/real/ws-state"\n'
        "cpu_threads = 8\n"
        "[storage]\n"
        "working_copy_max_size = 50.0\n"
        "[y_trees.mytree]\n"
        'name = "Workspace"\n',
        encoding="utf-8",
    )

    merged_toml = merged_real_config_text([legacy, workspace])
    out_cfg = tmp_path / "isolated.toml"
    out_cfg.write_text(merged_toml, encoding="utf-8")
    parsed = config.read_toml(out_cfg)

    assert "state_directory" not in parsed
    assert parsed["cpu_threads"] == 8
    assert parsed["memory_limit"] == "4G"
    assert parsed["storage"] == {
        "working_copies": "never",
        "working_copy_max_size": 50.0,
    }
    assert parsed["y_trees"]["mytree"] == {"name": "Workspace", "version": "1.0"}
