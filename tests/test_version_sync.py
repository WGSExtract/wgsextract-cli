from pathlib import Path

import tomllib

import wgsextract_cli

ROOT = Path(__file__).resolve().parents[1]


def test_project_version_declarations_are_aligned() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    gui_pyproject = tomllib.loads(
        (ROOT / "gui" / "pyproject.toml").read_text(encoding="utf-8")
    )
    pixi = tomllib.loads((ROOT / "pixi.toml").read_text(encoding="utf-8"))

    assert pyproject["project"]["version"] == pixi["workspace"]["version"]
    assert wgsextract_cli.__version__ == pyproject["project"]["version"]
    assert pyproject["project"]["requires-python"] == ">=3.13"
    assert gui_pyproject["project"]["requires-python"] == ">=3.13"
    assert (ROOT / "gui" / ".python-version").read_text(
        encoding="utf-8"
    ).strip() == "3.13"
    assert pixi["dependencies"]["python"] == "3.13.*"
