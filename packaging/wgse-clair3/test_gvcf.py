"""Check likelihood reuse and per-site output in the installed MPS caller."""

import shutil
import sys
from pathlib import Path

launcher = shutil.which("wgse-clair3")
assert launcher is not None
sys.path.insert(0, str(Path(launcher).parents[1] / "share" / "wgse-clair3"))
from preprocess.utils import variantInfoCalculator  # noqa: E402


def test_gvcf_likelihood_cache() -> None:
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


def test_cached_likelihoods_match_direct_calculation() -> None:
    """Every count pair to depth 100 matches, including after cache eviction."""
    calculator = variantInfoCalculator("PIPE", None, 0.001, 5, "chr20", mode="S")
    pairs = [(n_ref, total) for total in range(101) for n_ref in range(total + 1)]
    for n_ref, total in (*pairs, *reversed(pairs)):
        site = {"chr": "chr20", "pos": 1, "ref": "A", "n_ref": n_ref, "n_total": total}
        result = calculator.reference_likelihood(site)
        valid, gq, binned_gq, log10 = calculator._cal_reference_likelihood(n_ref, total)
        phred = [-10 * value for value in log10]
        assert (result["gt"], result["gq"], result["binned_gq"], result["pl"]) == (
            "0/0" if valid else "./.",
            gq,
            binned_gq,
            [int(value - min(phred)) for value in phred],
        ), (n_ref, total)
    stats = calculator._cached_reference_likelihood.cache_info()
    assert stats.hits > 0 and stats.misses > len(pairs)


if __name__ == "__main__":
    test_gvcf_likelihood_cache()
    test_cached_likelihoods_match_direct_calculation()
