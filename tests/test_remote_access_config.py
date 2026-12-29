"""Tests for the [remote_access] table in config.toml (#2260)."""

from __future__ import annotations

import logging
from argparse import Namespace
from pathlib import Path

import pytest

from wgsextract_cli.cli.parser import run_config
from wgsextract_cli.core import config
from wgsextract_cli.core.errors import WGSExtractError


def test_remote_access_table_loads_without_unknown_warning_and_redacts_hash(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = tmp_path / "config.toml"
    fake_hash = "scrypt$ln=15,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA$BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
    cfg_path.write_text(
        f'[remote_access]\nenabled = true\npassword_hash = "{fake_hash}"\n',
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING):
        with config.scoped_config(cfg_path):
            loaded = config.settings_from(config.settings)
            assert loaded.remote_access.enabled is True
            assert loaded.remote_access.password_hash == fake_hash
            run_config(Namespace())

    assert not any("remote_access" in record.message for record in caplog.records)
    output = capsys.readouterr().out
    assert fake_hash not in output
    assert "remote_access.password_hash" in output
    assert "<redacted>" in output


def test_remote_access_table_rejects_invalid_enabled_type(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('[remote_access]\nenabled = "yes"\n', encoding="utf-8")

    with pytest.raises(WGSExtractError, match="remote_access.enabled"):
        with config.scoped_config(cfg_path):
            pass


def test_server_remote_port_loads_and_validates_range(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("[server]\nremote_port = 8788\n", encoding="utf-8")
    with config.scoped_config(cfg_path):
        assert config.settings_from(config.settings).server.remote_port == 8788

    bad_path = tmp_path / "bad.toml"
    bad_path.write_text("[server]\nremote_port = 70000\n", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="server.remote_port"):
        with config.scoped_config(bad_path):
            pass


def test_server_remote_tls_paths_load_without_reading_files(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '[server]\nremote_tls_cert = "cert.pem"\nremote_tls_key = "~/key.pem"\n',
        encoding="utf-8",
    )
    with config.scoped_config(cfg_path):
        server = config.settings_from(config.settings).server
        assert server.remote_tls_cert == "cert.pem"
        assert server.remote_tls_key == str(Path.home() / "key.pem")
