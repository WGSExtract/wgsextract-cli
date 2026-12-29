"""Regression tests for #2753 (CLI-1): config layering, nested mapping merge,
origin-relative custom Y-tree paths, macOS single-legacy selection,
``--show-origin``, ``data get bootstrap --save-config``, and ``serve``/worker
default discovery vs explicit ``--config``.

Imports only public symbols that exist on ``origin/main`` so this module runs
unchanged on both the base commit (RED) and the fix commit (GREEN).
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from tests.bootstrap_fixtures import (
    fake_bootstrap_downloads as fake_bootstrap_downloads,
)
from wgsextract_cli import api
from wgsextract_cli.commands import serve as serve_cmd
from wgsextract_cli.core import config, execution_context
from wgsextract_cli.main import main
from wgsextract_cli.ydna.yleaf_native import custom_trees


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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_bootstrap_downloads: bytes
) -> None:
    legacy, workspace_config = _clear_default_configs()
    reflib = tmp_path / "one-off-reference"
    monkeypatch.setattr(
        "wgsextract_cli.core.reference_processing.download_bootstrap", _fake_bootstrap
    )

    api.data.get(api.DataGetParams(dataset="bootstrap", ref=reflib))

    assert not workspace_config.exists()
    assert not legacy.exists()
    config.reload_settings()
    assert "reference_library" not in config.settings


def test_2753_bootstrap_cli_ref_does_not_persist_config_without_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_bootstrap_downloads: bytes
) -> None:
    legacy, workspace_config = _clear_default_configs()
    reflib = tmp_path / "cli-one-off-reference"
    monkeypatch.setattr(
        "wgsextract_cli.core.reference_processing.download_bootstrap", _fake_bootstrap
    )

    main(["data", "get", "bootstrap", "--ref", str(reflib)])

    assert not workspace_config.exists()
    assert not legacy.exists()
    config.reload_settings()
    assert "reference_library" not in config.settings


def test_2753_bootstrap_save_config_opt_in_persists_reference_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_bootstrap_downloads: bytes
) -> None:
    legacy, workspace_config = _clear_default_configs()
    reflib = tmp_path / "saved-reference"
    monkeypatch.setattr(
        "wgsextract_cli.core.reference_processing.download_bootstrap", _fake_bootstrap
    )

    main(["data", "get", "bootstrap", "--ref", str(reflib), "--save-config"])

    assert workspace_config.is_file()
    assert not legacy.exists()
    assert config.read_toml(workspace_config)["reference_library"] == str(reflib)

    # Server jobs never mutate config.toml even when save_config=True.
    workspace_config.unlink()
    config.reload_settings()
    with execution_context.bound(server_job=True):
        api.data.get(
            api.DataGetParams(dataset="bootstrap", ref=reflib, save_config=True)
        )
    assert not workspace_config.exists()


def test_2753_workspace_config_layers_over_legacy_config() -> None:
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


def test_2753_nested_y_trees_merge_recursively_and_resolve_relative_to_origin() -> None:
    legacy, workspace_config = _clear_default_configs()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    # Place the custom tree assets ONLY beside the legacy config.
    legacy_trees = legacy.parent / "trees"
    legacy_trees.mkdir(parents=True, exist_ok=True)
    tree_file = legacy_trees / "mytree.json"
    pos_file = legacy_trees / "hg38.txt"
    tree_file.write_text('{"Root": ["A"]}\n', encoding="utf-8")
    pos_file.write_text("chrY\tM1\t100\tA\tG\tA\n", encoding="utf-8")

    legacy.write_text(
        "[y_trees.mytree]\n"
        'name = "Legacy Name"\n'
        'version = "1.0"\n'
        'tree = "trees/mytree.json"\n'
        "[y_trees.mytree.positions]\n"
        'hg38 = "trees/hg38.txt"\n',
        encoding="utf-8",
    )
    workspace_config.parent.mkdir(parents=True, exist_ok=True)
    workspace_config.write_text(
        '[y_trees.mytree]\nname = "Workspace Name"\n',
        encoding="utf-8",
    )

    config.reload_settings()

    mytree_raw = config.settings["y_trees"]["mytree"]
    assert mytree_raw["name"] == "Workspace Name"
    assert mytree_raw["version"] == "1.0"
    assert mytree_raw["tree"] == "trees/mytree.json"
    assert mytree_raw["positions"] == {"hg38": "trees/hg38.txt"}

    parsed = custom_trees.parse_entry("mytree", mytree_raw)
    assert parsed.name == "Workspace Name"
    assert parsed.version == "1.0"
    assert Path(parsed.tree.location) == tree_file
    assert Path(parsed.positions["hg38"].location) == pos_file
    assert Path(parsed.tree.location).is_file()
    assert Path(parsed.positions["hg38"].location).is_file()


def test_2753_legacy_only_install_keeps_saving_to_legacy_config() -> None:
    legacy, workspace_config = _clear_default_configs()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("cpu_threads = 3\n", encoding="utf-8")

    config.reload_settings()

    assert config.get_config_path() == legacy
    config.save_config({"cpu_threads": 6})
    assert config.read_toml(legacy)["cpu_threads"] == 6
    assert not workspace_config.exists()


def test_2753_explicit_config_flag_isolates_from_legacy_and_workspace(
    tmp_path: Path,
) -> None:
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


def test_2753_macos_layers_only_single_active_legacy_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, workspace_config = _clear_default_configs()
    dot_config_legacy = Path.home() / ".config" / "wgsextract" / "config.toml"
    app_support_legacy = tmp_path / "Application Support" / "wgsextract" / "config.toml"

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(config, "get_config_dir", lambda: app_support_legacy.parent)

    dot_config_legacy.parent.mkdir(parents=True, exist_ok=True)
    dot_config_legacy.write_text('memory_limit = "4G"\n', encoding="utf-8")
    # Inactive secondary fallback is malformed TOML and must never be read.
    app_support_legacy.parent.mkdir(parents=True, exist_ok=True)
    app_support_legacy.write_text("cpu_threads = [\n", encoding="utf-8")

    workspace_config.parent.mkdir(parents=True, exist_ok=True)
    workspace_config.write_text("cpu_threads = 8\n", encoding="utf-8")

    config.reload_settings()

    assert config.get_config_path() == workspace_config
    assert config.settings["cpu_threads"] == 8
    assert config.settings["memory_limit"] == "4G"


def test_2753_config_show_origin_reports_effective_source_including_y_trees(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    legacy, workspace_config = _clear_default_configs()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        "threads = 2\n"
        'memory_limit = "4G"\n'
        "[storage]\n"
        'working_copies = "never"\n'
        "working_copy_max_size = 10.0\n"
        "[y_trees.mytree]\n"
        'name = "Legacy Tree"\n'
        'version = "1.0"\n'
        'tree = "trees/mytree.json"\n'
        "[y_trees.mytree.positions]\n"
        'hg38 = "trees/hg38.txt"\n',
        encoding="utf-8",
    )
    workspace_config.parent.mkdir(parents=True, exist_ok=True)
    workspace_config.write_text(
        "cpu_threads = 8\n"
        'output_directory = "/workspace/outputs"\n'
        "[storage]\n"
        "working_copy_max_size = 50.0\n"
        "[y_trees.mytree]\n"
        'name = "Workspace Tree"\n',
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

    # File-backed nested tables must never display as (in-memory).
    assert "(in-memory)" not in rows["y_trees"]
    assert str(legacy) in rows["y_trees"]
    assert str(workspace_config) in rows["y_trees"]
    assert str(workspace_config) in rows["y_trees.mytree.name"]
    assert str(legacy) in rows["y_trees.mytree.tree"]
    assert str(legacy) in rows["y_trees.mytree.positions.hg38"]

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


def _run_worker_request(
    request: dict[str, object], *, data_root: Path
) -> list[dict[str, object]]:
    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stderr_file:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import runpy, sys; from pathlib import Path; "
                "from wgsextract_cli.core import runtime; "
                "runtime.shared_data_root = lambda: Path(sys.argv[1]); "
                "runpy.run_module('wgsextract_cli.server.worker', run_name='__main__')",
                str(data_root),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            text=True,
            encoding="utf-8",
        )
        watchdog = threading.Timer(30, proc.kill)
        watchdog.start()
        events: list[dict[str, object]] = []
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps(request) + "\n")
            proc.stdin.flush()
            for line in proc.stdout:
                if line.strip().startswith("{"):
                    event = json.loads(line)
                    events.append(event)
                    if event.get("event") == "result":
                        break
        finally:
            if proc.stdin is not None:
                proc.stdin.close()
            proc.wait(timeout=30)
            watchdog.cancel()
            watchdog.join()
            if proc.stdout is not None:
                proc.stdout.close()
        stderr_file.seek(0)
        assert proc.returncode == 0, stderr_file.read() or str(events)
    results = [event["result"] for event in events if event.get("event") == "result"]
    assert len(results) == 1, events
    assert results[0]["status"] == "ok", json.dumps(results[0])
    return events


def test_2753_serve_and_worker_preserve_default_discovery_vs_explicit_config(
    tmp_path: Path,
) -> None:
    legacy, workspace_config = _clear_default_configs()
    legacy_ref = tmp_path / "legacy-ref"
    ws_ref = tmp_path / "workspace-ref"
    explicit_ref = tmp_path / "explicit-ref"
    for folder in (legacy_ref, ws_ref, explicit_ref):
        folder.mkdir()

    # 1. build_go_daemon_command omits --config-file during default discovery
    #    and includes it when an explicit --config path is supplied.
    default_cmd = serve_cmd.build_go_daemon_command(
        tmp_path / "wgsextractd",
        host="127.0.0.1",
        port=0,
        jobs_dir=tmp_path / "jobs",
        library_registry=tmp_path / "library.json",
        config_path=None,
        allowed_roots=[tmp_path],
        python_executable=sys.executable,
        workspace_dir=workspace_config.parent,
    )
    assert "--config-file" not in default_cmd

    explicit_cfg = tmp_path / "explicit.toml"
    explicit_cfg.write_text(
        f"reference_library = {json.dumps(str(explicit_ref))}\n", encoding="utf-8"
    )
    explicit_cmd = serve_cmd.build_go_daemon_command(
        tmp_path / "wgsextractd",
        host="127.0.0.1",
        port=0,
        jobs_dir=tmp_path / "jobs",
        library_registry=tmp_path / "library.json",
        config_path=explicit_cfg,
        allowed_roots=[tmp_path],
        python_executable=sys.executable,
        workspace_dir=workspace_config.parent,
    )
    assert ("--config-file", str(explicit_cfg)) in list(
        zip(explicit_cmd, explicit_cmd[1:], strict=False)
    )

    # 2a. Default discovery in worker.py (config=None): workspace overrides legacy.
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        f"reference_library = {json.dumps(str(legacy_ref))}\n", encoding="utf-8"
    )
    workspace_config.parent.mkdir(parents=True, exist_ok=True)
    workspace_config.write_text(
        f"reference_library = {json.dumps(str(ws_ref))}\n", encoding="utf-8"
    )

    ws_events = _run_worker_request(
        {
            "op": "ref/status",
            "params": {},
            "config": None,
            "allowed": [str(tmp_path)],
        },
        data_root=tmp_path,
    )
    ws_finish = next(ev for ev in ws_events if ev.get("event") == "result")
    ws_result = ws_finish["result"]
    assert isinstance(ws_result, dict)
    assert json.dumps(str(ws_ref)) in json.dumps(ws_result)

    # 2b. Default discovery in worker.py (config=None): non-conflicting legacy
    #     settings still layer underneath workspace config.
    workspace_config.write_text("cpu_threads = 8\n", encoding="utf-8")
    layered_events = _run_worker_request(
        {
            "op": "ref/status",
            "params": {},
            "config": None,
            "allowed": [str(tmp_path)],
        },
        data_root=tmp_path,
    )
    layered_finish = next(ev for ev in layered_events if ev.get("event") == "result")
    assert json.dumps(str(legacy_ref)) in json.dumps(layered_finish["result"])

    # 2c. Explicit --config in worker.py isolates strictly to that file.
    explicit_events = _run_worker_request(
        {
            "op": "ref/status",
            "params": {},
            "config": str(explicit_cfg),
            "allowed": [str(tmp_path)],
        },
        data_root=tmp_path,
    )
    explicit_finish = next(ev for ev in explicit_events if ev.get("event") == "result")
    assert json.dumps(str(explicit_ref)) in json.dumps(explicit_finish["result"])
    assert json.dumps(str(legacy_ref)) not in json.dumps(explicit_finish["result"])

    # 2d. Explicit --config without reference_library must NOT inherit legacy_ref.
    explicit_empty = tmp_path / "explicit-empty.toml"
    explicit_empty.write_text("cpu_threads = 5\n", encoding="utf-8")
    empty_events = _run_worker_request(
        {
            "op": "ref/status",
            "params": {},
            "config": str(explicit_empty),
            "allowed": [str(tmp_path)],
        },
        data_root=tmp_path,
    )
    empty_finish = next(ev for ev in empty_events if ev.get("event") == "result")
    assert json.dumps(str(legacy_ref)) not in json.dumps(empty_finish["result"])

    assert json.dumps(str(tmp_path / "reference")) in json.dumps(empty_finish["result"])


def test_2764_dev_only_workspace_location_discovered_without_explicit_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Go and Python must agree on a dev-only WGSExtract-gui-dev workspace record."""
    from wgsextract_cli.core.users_workspace import users_workspace

    monkeypatch.delenv("WGSEXTRACT_GUI_APP_DATA", raising=False)
    monkeypatch.delenv("WGSEXTRACT_GUI_APP_DATA_NAME", raising=False)
    if sys.platform == "win32":
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(
        "platformdirs.user_data_dir", lambda app, **kwargs: str(tmp_path / app)
    )

    std_app = tmp_path / "WGSExtract-gui"
    dev_app = tmp_path / "WGSExtract-gui-dev"
    legacy_app = tmp_path / "dev.guiforcli.web.embed.wgsextract"
    std_ws = tmp_path / "std-workspace"
    dev_ws = tmp_path / "dev-workspace"
    legacy_ws = tmp_path / "legacy-app-workspace"
    for directory in (std_app, dev_app, legacy_app, std_ws, dev_ws, legacy_ws):
        directory.mkdir(parents=True, exist_ok=True)

    (legacy_app / "settings.json").write_text(
        json.dumps({"usersWorkspaces": {"wgs-extract": str(legacy_ws)}}),
        encoding="utf-8",
    )
    (dev_app / "settings.json").write_text(
        json.dumps({"usersWorkspaces": {"wgs-extract": str(dev_ws)}}),
        encoding="utf-8",
    )

    # Dev-only record (no WGSExtract-gui/settings.json) wins over legacy app dir.
    assert users_workspace() == dev_ws
    config.set_config_path(None)
    assert config.get_config_path() == dev_ws / "config.toml"

    # Standard WGSExtract-gui record still takes precedence over WGSExtract-gui-dev.
    (std_app / "settings.json").write_text(
        json.dumps({"usersWorkspaces": {"wgs-extract": str(std_ws)}}),
        encoding="utf-8",
    )
    assert users_workspace() == std_ws
    assert config.get_config_path() == std_ws / "config.toml"
