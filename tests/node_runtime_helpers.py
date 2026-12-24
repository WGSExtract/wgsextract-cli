"""The desktop app's Node test flags, for fixture repositories that replay GUI tests."""

from scripts import ci_bugfix_gui
from scripts.ci_test_dependencies import ROOT


def node_runtime_files() -> dict[str, str]:
    path = ci_bugfix_gui.NODE_TEST_RUNTIME
    return {str(path): (ROOT / path).read_text(encoding="utf-8")}
