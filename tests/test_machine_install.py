"""A machine-wide (all users) install: shared data in its data folder, each
user's state in their own data directory, and the machine's config.toml as
defaults under the user's."""

import json
from pathlib import Path

import pytest

from wgsextract_cli.core import config, dependencies, install_record, runtime
from wgsextract_cli.core.ref_library.assets import default_reference_library


@pytest.fixture
def install_root(tmp_path, monkeypatch):
    root = tmp_path / "Program Files" / "WGSExtract" / "CLI"
    root.mkdir(parents=True)
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: root)
    monkeypatch.setattr(install_record, "source_checkout_root", lambda: root)
    monkeypatch.setattr(runtime, "app_data_root", lambda: tmp_path / "user-data")
    runtime.machine_install.cache_clear()
    saved = dict(config.settings)
    yield root
    runtime.machine_install.cache_clear()
    config.settings.clear()
    config.settings.update(saved)


def _record(root: Path, text: str) -> None:
    (root / runtime.INSTALL_RECORD_NAME).write_text(text, encoding="utf-8")


@pytest.fixture
def machine(install_root, tmp_path):
    data_root = tmp_path / "ProgramData" / "WGSExtract"
    _record(
        install_root, f'scope = "machine"\ndata_root = {json.dumps(str(data_root))}\n'
    )
    return data_root


def test_without_install_record_the_install_folder_holds_everything(install_root):
    assert runtime.machine_install() is None
    assert runtime.shared_data_root() == install_root
    assert runtime.user_state_root() == install_root


def test_a_per_user_record_is_not_a_machine_install(install_root):
    _record(install_root, 'scope = "user"\n')
    assert runtime.machine_install() is None


def test_unreadable_record_is_ignored_with_a_warning(install_root, caplog):
    _record(install_root, "scope = \n")
    assert runtime.machine_install() is None
    assert "Ignoring unreadable install record" in caplog.text


def test_relative_data_root_falls_back_to_the_default(install_root, caplog):
    _record(install_root, 'scope = "machine"\ndata_root = "data"\n')
    install = runtime.machine_install()
    assert "must be an absolute path" in caplog.text
    if install is not None:
        assert install.data_root.is_absolute()
        assert install.data_root.name == "WGSExtract"


def test_default_data_root_is_program_data_on_windows(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime.sys, "platform", "win32")
    monkeypatch.setenv("ProgramData", str(tmp_path / "PD"))
    assert runtime._default_machine_data_root() == tmp_path / "PD" / "WGSExtract"
    monkeypatch.setattr(runtime.sys, "platform", "linux")
    assert runtime._default_machine_data_root() is None


def test_shared_data_and_user_state_split(machine, tmp_path):
    config.settings.clear()
    assert runtime.shared_data_root() == machine
    assert runtime.user_state_root() == tmp_path / "user-data"
    assert default_reference_library() == str(machine / "reference")
    assert dependencies.get_jar_dir() == str(machine / "jartools")


def test_jars_never_go_in_the_shared_reference_library(machine):
    config.settings.clear()
    config.settings["reference_library"] = str(machine / "reference")
    assert dependencies.managed_jar_dir() == machine / "jartools"
    config.settings["jar_directory"] = str(machine / "elsewhere")
    assert dependencies.managed_jar_dir() == machine / "elsewhere"


def test_machine_config_is_layered_under_the_users(machine, tmp_path, monkeypatch):
    machine.mkdir(parents=True)
    (machine / "config.toml").write_text(
        f"reference_library = {json.dumps(str(machine / 'reference'))}\n"
        f"jar_directory = {json.dumps(str(machine / 'jartools'))}\n"
        "threads = 2\n"
        '[storage]\nworking_copies = "never"\nworking_copy_max_size = 10.0\n',
        encoding="utf-8",
    )
    user_config = tmp_path / "user" / "config.toml"
    user_config.parent.mkdir()
    user_config.write_text(
        "threads = 8\n[storage]\nworking_copy_max_size = 50.0\n", encoding="utf-8"
    )
    monkeypatch.setattr(config, "get_config_path", lambda: user_config)
    loaded = config.load_config()
    assert loaded["reference_library"] == str(machine / "reference")
    assert loaded["jar_directory"] == str(machine / "jartools")
    assert loaded["cpu_threads"] == 8
    assert loaded["storage"] == {
        "working_copies": "never",
        "working_copy_max_size": 50.0,
    }


def test_machine_config_applies_without_a_user_config(machine, tmp_path, monkeypatch):
    machine.mkdir(parents=True)
    (machine / "config.toml").write_text("threads = 2\n", encoding="utf-8")
    monkeypatch.setattr(config, "get_config_path", lambda: tmp_path / "none.toml")
    assert config.load_config()["cpu_threads"] == 2


def test_saving_settings_never_writes_the_machine_config(
    machine, tmp_path, monkeypatch
):
    machine.mkdir(parents=True)
    machine_config = machine / "config.toml"
    machine_config.write_text("threads = 2\n", encoding="utf-8")
    user_config = tmp_path / "user" / "config.toml"
    user_config.parent.mkdir()
    monkeypatch.setattr(config, "get_config_path", lambda: user_config)
    config.save_config({"memory_limit": "4G"})
    assert machine_config.read_text(encoding="utf-8") == "threads = 2\n"
    assert "threads" not in user_config.read_text(encoding="utf-8")
    assert config.settings["cpu_threads"] == 2
    assert config.settings["memory_limit"] == "4G"
