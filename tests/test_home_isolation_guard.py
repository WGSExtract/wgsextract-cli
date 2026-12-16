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


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_2753_guard_detects_nested_symlink_directory_and_file_writes(
    tmp_path: Path,
) -> None:
    backing_file = tmp_path / "backing" / "real.toml"
    backing_file.parent.mkdir(parents=True)
    backing_file.write_text("cpu_threads = 4\n", encoding="utf-8")

    real_cfg_dir = tmp_path / "store" / "cfgdir"
    real_cfg_dir.mkdir(parents=True)
    (real_cfg_dir / "config.toml").symlink_to(backing_file)

    linked_cfg_dir = tmp_path / "home" / ".config" / "wgsextract"
    linked_cfg_dir.parent.mkdir(parents=True)
    linked_cfg_dir.symlink_to(real_cfg_dir)

    baseline = snapshot_targets([linked_cfg_dir])
    assert target_write_violations(baseline) == []

    # Mutating the doubly-indirected backing file in-place must be caught.
    backing_file.write_text("cpu_threads = 12\n", encoding="utf-8")
    assert str(backing_file.resolve()) in set(target_write_violations(baseline))


def test_2753_merged_real_config_text_preserves_layered_settings_without_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orig_home = tmp_path / "real-home"
    legacy_dir = orig_home / ".config" / "wgsextract"
    ws_dir = orig_home / "wgs-extract"
    legacy_dir.mkdir(parents=True)
    ws_dir.mkdir(parents=True)
    legacy = legacy_dir / "config.toml"
    workspace = ws_dir / "config.toml"
    legacy.write_text(
        'state_directory = "/real/state"\n'
        'reference_library = "~/wgs-ref"\n'
        "threads = 2\n"
        'memory_limit = "4G"\n'
        "[dev]\n"
        'pet_r1_fastq = "~/reads/r1.fq"\n'
        "[storage]\n"
        'working_copies = "never"\n'
        "working_copy_max_size = 10.0\n"
        "[y_trees.mytree]\n"
        'name = "Legacy"\n'
        'version = "1.0"\n'
        'tree = "trees/mytree.json"\n'
        "[y_trees.mytree.positions]\n"
        'hg38 = { path = "trees/hg38.txt" }\n',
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

    # Even after HOME is pointed elsewhere, real_home and origin dirs are honored.
    monkeypatch.setenv("HOME", str(tmp_path / "throwaway-home"))
    merged_toml = merged_real_config_text([legacy, workspace], real_home=orig_home)
    out_cfg = tmp_path / "isolated.toml"
    out_cfg.write_text(merged_toml, encoding="utf-8")
    parsed = config.read_toml(out_cfg)

    assert "state_directory" not in parsed
    assert parsed["cpu_threads"] == 8
    assert parsed["memory_limit"] == "4G"
    assert parsed["reference_library"] == str(orig_home / "wgs-ref")
    assert parsed["dev"]["pet_r1_fastq"] == str(orig_home / "reads" / "r1.fq")
    assert parsed["storage"] == {
        "working_copies": "never",
        "working_copy_max_size": 50.0,
    }
    assert parsed["y_trees"]["mytree"] == {
        "name": "Workspace",
        "version": "1.0",
        "tree": str(legacy_dir / "trees" / "mytree.json"),
        "positions": {"hg38": {"path": str(legacy_dir / "trees" / "hg38.txt")}},
    }


def test_2753_library_suggest_resolves_reference_in_discovery_and_explicit_modes(
    tmp_path: Path,
) -> None:
    import json

    from wgsextract_cli.server import library_suggest

    config.set_config_path(None)
    legacy = config.legacy_config_paths()[-1]
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy_ref = tmp_path / "legacy-ref"
    ws_a = tmp_path / "workspace-a"
    ws_b = tmp_path / "workspace-b"
    ws_a_ref = tmp_path / "ws-a-ref"
    explicit_ref = tmp_path / "explicit-ref"
    for d in (legacy_ref, ws_a, ws_b, ws_a_ref, explicit_ref):
        d.mkdir(parents=True, exist_ok=True)

    legacy.write_text(
        f"reference_library = {json.dumps(str(legacy_ref))}\n", encoding="utf-8"
    )
    (ws_a / "config.toml").write_text(
        f"reference_library = {json.dumps(str(ws_a_ref))}\n", encoding="utf-8"
    )
    (ws_b / "config.toml").write_text("cpu_threads = 4\n", encoding="utf-8")
    explicit_cfg = tmp_path / "explicit.toml"
    explicit_cfg.write_text(
        f"reference_library = {json.dumps(str(explicit_ref))}\n", encoding="utf-8"
    )

    # 1. Default discovery with empty config_path + workspace_dir=ws_b inherits legacy_ref.
    req_inherited: library_suggest.ComparisonRequest = {
        "config_path": "",
        "workspace_dir": str(ws_b),
        "reference": None,
    }
    assert library_suggest.resolve_request_reference(req_inherited) == str(legacy_ref)

    # 2. Default discovery with empty config_path + workspace_dir=ws_a overrides legacy_ref.
    req_override: library_suggest.ComparisonRequest = {
        "config_path": "",
        "workspace_dir": str(ws_a),
        "reference": None,
    }
    assert library_suggest.resolve_request_reference(req_override) == str(ws_a_ref)

    # 3. Explicit config_path isolates strictly to explicit_cfg.
    req_explicit: library_suggest.ComparisonRequest = {
        "config_path": str(explicit_cfg),
        "workspace_dir": str(ws_a),
        "reference": None,
    }
    assert library_suggest.resolve_request_reference(req_explicit) == str(explicit_ref)
