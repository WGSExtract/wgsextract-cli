"""Check likelihood reuse and per-site output in the installed MPS caller."""

import shutil
import sys
from pathlib import Path


def test_gvcf_likelihood_cache() -> None:
    launcher = shutil.which("wgse-clair3")
    assert launcher is not None
    sys.path.insert(0, str(Path(launcher).parents[1] / "share" / "wgse-clair3"))
    from preprocess.utils import variantInfoCalculator

    calculator = variantInfoCalculator("PIPE", None, 0.001, 5, "chrX", mode="S")
    site = {"chr": "chrX", "pos": 1, "ref": "A", "n_ref": 29, "n_total": 30}
    first = calculator.reference_likelihood(site)
    expected = first["pl"].copy()
    first["pl"][0] = -1
    ambiguous = calculator.reference_likelihood({**site, "ref": "N"})
    second = calculator.reference_likelihood({**site, "pos": 2, "ref": "T"})
    assert ambiguous["pl"] == [0, 0, 0]
    assert second["pl"] == expected
    assert (second["ref"], second["pos"], second["END"]) == ("T", 2, 2)
    stats = calculator._cached_reference_likelihood.cache_info()
    assert (stats.hits, stats.misses, stats.maxsize) == (2, 1, 4096)

    other = variantInfoCalculator("PIPE", None, 0.1, 1, "chrX", mode="S")
    assert other.reference_likelihood(site)["pl"] != expected


if __name__ == "__main__":
    test_gvcf_likelihood_cache()
