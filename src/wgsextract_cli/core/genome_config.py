"""The genome-folder config name and its plain TOML reader."""

import tomllib
from pathlib import Path
from typing import Any

from wgsextract_cli.core.config import read_toml
from wgsextract_cli.core.errors import WGSExtractError

GENOME_CONFIG_NAME = "genome-config.toml"


def read_genome_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists() and not config_path.is_symlink():
        return {}
    try:
        return read_toml(config_path)
    except UnicodeDecodeError as e:
        raise WGSExtractError(
            f"Failed to read {config_path}: invalid UTF-8 at byte {e.start + 1}"
        ) from e
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise WGSExtractError(f"Failed to read {config_path}: {e}") from e
