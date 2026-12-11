"""Guard the desktop-to-CLI output-directory boundary."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Direct workspace-derived assignments are never defaults. A workspace location
# the user explicitly picks is passed as a picker result, not constructed here.
WORKSPACE_OUTPUT = re.compile(
    r"(?:\boutdir\b|\boutput_directory\b)[\"']?\s*[:=]\s*"
    r"[^;\n]*(?:workspace|mygenomes)",
    re.IGNORECASE,
)


def test_desktop_does_not_inject_workspace_output_defaults():
    gui = ROOT / "gui"
    sources = (
        gui / "app/web/src",
        gui / "app/shared",
        gui / "next/src",
        gui / "examples/WGSExtract/pages",
    )
    overrides = [
        str(path.relative_to(ROOT))
        for folder in sources
        for path in folder.rglob("*")
        if path.suffix in {".ts", ".svelte", ".json"}
        and WORKSPACE_OUTPUT.search(path.read_text(encoding="utf-8"))
    ]
    assert not overrides, overrides


def test_classic_settings_author_never_prefills_output_directory():
    import json

    settings = ROOT / "gui/examples/WGSExtract/pages/settings.json"
    document = json.loads(settings.read_text(encoding="utf-8"))

    def setting_nodes(value):
        if isinstance(value, dict):
            if value.get("key") == "output_directory":
                yield value
            for child in value.values():
                yield from setting_nodes(child)
        elif isinstance(value, list):
            for child in value:
                yield from setting_nodes(child)

    (output,) = setting_nodes(document)
    assert not any(output.get(key) for key in ("value", "default", "defaultValue")), (
        output
    )


def test_first_run_output_settings_keep_the_unset_sentinel():
    scripts = ROOT / "gui/examples/WGSExtract/scripts"
    # The fresh setting is blank; the platform helpers preserve any previous
    # choice when they write config.toml.
    for script, assignment in (
        ("posix/bootstrap-wgsextract-config.sh", r'setting output_directory ""'),
        (
            "windows/bootstrap-wgsextract-config.ps1",
            r'Add-Setting "output_directory" ""',
        ),
    ):
        text = (scripts / script).read_text(encoding="utf-8")
        assert re.search(assignment, text), script
