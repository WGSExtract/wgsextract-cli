"""LongPhase dependency declarations shared by the two Linux ARM64 locks."""

from pathlib import Path
from typing import Any

import pytest
import yaml

RECIPE = Path(__file__).resolve().parents[1] / "packaging/longphase/recipe.yaml"


@pytest.fixture(scope="module")
def longphase_recipe() -> dict[str, Any]:
    return yaml.safe_load(RECIPE.read_text(encoding="utf-8"))


def test_3244_longphase_declares_openssl3_host_dependency(longphase_recipe):
    # Bundled HTSlib links crypto directly; libcurl's transitive dependency
    # does not provide LongPhase with OpenSSL's runtime export.
    assert "openssl ==3.6.5" in longphase_recipe["requirements"]["host"]


def test_3244_longphase_accepts_both_openmp_providers(longphase_recipe):
    requirements = longphase_recipe["requirements"]
    runtime = requirements.get("run", [])
    assert "_openmp_mutex >=4.5" in runtime
    # Clair3 supplies libgomp.so.1 through LLVM, not the GNU libgomp package.
    assert not any(spec.split()[0] == "libgomp" for spec in runtime)


def test_3244_longphase_rejects_undeclared_linked_libraries(longphase_recipe):
    linking = longphase_recipe["build"].get("dynamic_linking", {})
    assert linking.get("overlinking_behavior") == "error"
