"""Numerical-equivalence regressions for the chromosome painting HMM inner loop."""

from __future__ import annotations

import numpy as np
import pytest

from wgsextract_cli.core import painting


def _reference_forward(
    emissions: np.ndarray, switch: np.ndarray, q: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Direct textbook forward recurrence against which optimised paths are checked."""
    m = len(emissions)
    alpha = np.empty_like(emissions, dtype=np.float64)
    scale = np.empty(m, dtype=np.float64)
    prior = np.outer(q, q)
    state = prior * emissions[0]
    for i in range(m):
        if i:
            r = switch[i]
            keep = 1.0 - r
            state = (
                keep * keep * state
                + keep * r * np.outer(state.sum(axis=1), q)
                + r * keep * np.outer(q, state.sum(axis=0))
                + r * r * prior * state.sum()
            ) * emissions[i]
        total = state.sum()
        scale[i] = total
        state = state / total
        alpha[i] = state
    return alpha, scale


def _reference_posterior(
    emissions: np.ndarray, switch: np.ndarray, q: np.ndarray
) -> tuple[np.ndarray, float]:
    alpha, scale = _reference_forward(emissions, switch, q)
    m = len(scale)
    posterior = np.empty_like(alpha)
    posterior[-1] = alpha[-1]
    beta = np.ones_like(alpha[0])
    for i in range(m - 1, 0, -1):
        weighted = emissions[i] * beta
        r = switch[i]
        keep = 1.0 - r
        beta = (
            keep * keep * weighted
            + keep * r * (weighted @ q)[:, None]
            + r * keep * (q @ weighted)[None, :]
            + r * r * float(q @ weighted @ q)
        ) / scale[i]
        joint = alpha[i - 1] * beta
        posterior[i - 1] = joint / joint.sum()
    return posterior, float(np.log(scale).sum())


@pytest.mark.parametrize("k", [1, 2, 3, 7])
@pytest.mark.parametrize("sites", [1, 12, 200])
def test_painting_hmm_matches_reference_recurrence(k: int, sites: int) -> None:
    rng = np.random.default_rng(100 * k + sites)
    p = rng.beta(0.4, 0.4, size=(sites, k))
    likelihoods = rng.uniform(0.05, 1.0, size=(sites, 3))
    emissions = painting._emissions(p, likelihoods)
    pos = np.cumsum(rng.integers(0, 40_000, size=sites)) + 1
    q = rng.dirichlet(np.ones(k))
    switches = np.stack(
        [painting._switch(pos, gen, painting.CM_PER_MB) for gen in painting.GENERATIONS]
    )

    ref_alpha, ref_scale = _reference_forward(emissions, switches[2], q)
    got_alpha, got_scale = painting._forward(emissions, switches[2], q)
    assert np.max(np.abs(got_alpha - ref_alpha)) < 1e-12
    assert np.max(np.abs(got_scale - ref_scale)) < 1e-12

    ref_post, ref_ll = _reference_posterior(emissions, switches[2], q)
    got_post, got_ll = painting._posterior(emissions, switches[2], q)
    assert np.max(np.abs(got_post - ref_post)) < 1e-12
    assert abs(got_ll - ref_ll) < 1e-12

    ref_grid = np.array(
        [
            float(np.log(_reference_forward(emissions, sw, q)[1]).sum())
            for sw in switches
        ]
    )
    got_grid = painting._log_likelihood_grid(emissions, switches, q)
    assert np.max(np.abs(got_grid - ref_grid)) < 1e-12


@pytest.mark.parametrize("k", [1, 2, 7])
def test_painting_hmm_edge_transitions_match_reference(k: int) -> None:
    """Zero-distance (switch=0), complete reset (switch=1), and mixed transitions."""
    rng = np.random.default_rng(77 + k)
    sites = 16
    p = rng.beta(0.3, 0.3, size=(sites, k))
    likelihoods = rng.uniform(0.02, 1.0, size=(sites, 3))
    emissions = painting._emissions(p, likelihoods)
    q = rng.dirichlet(np.ones(k))
    edge_switches = np.array(
        [
            np.zeros(sites, dtype=np.float64),
            np.ones(sites, dtype=np.float64),
            np.array(
                [0.0, 0.0, 1.0, 0.0, 0.5, 1.0, 1e-9, 1.0 - 1e-9] * 2, dtype=np.float64
            ),
        ]
    )

    for sw in edge_switches:
        ref_alpha, ref_scale = _reference_forward(emissions, sw, q)
        got_alpha, got_scale = painting._forward(emissions, sw, q)
        assert np.max(np.abs(got_alpha - ref_alpha)) < 1e-12
        assert np.max(np.abs(got_scale - ref_scale)) < 1e-12

        ref_post, ref_ll = _reference_posterior(emissions, sw, q)
        got_post, got_ll = painting._posterior(emissions, sw, q)
        assert np.max(np.abs(got_post - ref_post)) < 1e-12
        assert abs(got_ll - ref_ll) < 1e-12

    ref_grid = np.array(
        [
            float(np.log(_reference_forward(emissions, sw, q)[1]).sum())
            for sw in edge_switches
        ]
    )
    got_grid = painting._log_likelihood_grid(emissions, edge_switches, q)
    assert np.max(np.abs(got_grid - ref_grid)) < 1e-12


@pytest.mark.parametrize("tiny_site", [0, 1])
def test_painting_hmm_k2_subnormal_emissions_stay_finite(tiny_site: int) -> None:
    """Subnormal 1e-310 emissions must divide by total directly, not multiply by 1/total."""
    emissions = np.ones((2, 2, 2), dtype=np.float64)
    emissions[tiny_site] = np.full((2, 2), 1e-310, dtype=np.float64)
    q = np.array([0.5, 0.5], dtype=np.float64)
    switch = np.array([0.0, 0.2], dtype=np.float64)
    switches = np.array([[0.0, 0.2], [0.0, 0.6]], dtype=np.float64)

    ref_alpha, ref_scale = _reference_forward(emissions, switch, q)
    got_alpha, got_scale = painting._forward(emissions, switch, q)
    assert np.all(np.isfinite(got_alpha))
    assert np.all(np.isfinite(got_scale))
    assert np.max(np.abs(got_alpha - ref_alpha)) < 1e-12
    assert np.max(np.abs(got_scale - ref_scale)) <= 1e-322

    ref_post, ref_ll = _reference_posterior(emissions, switch, q)
    got_post, got_ll = painting._posterior(emissions, switch, q)
    assert np.all(np.isfinite(got_post))
    assert np.isfinite(got_ll)
    assert np.max(np.abs(got_post - ref_post)) < 1e-12
    assert abs(got_ll - ref_ll) < 1e-12

    ref_grid = np.array(
        [
            float(np.log(_reference_forward(emissions, sw, q)[1]).sum())
            for sw in switches
        ]
    )
    got_grid = painting._log_likelihood_grid(emissions, switches, q)
    assert np.all(np.isfinite(got_grid))
    assert np.max(np.abs(got_grid - ref_grid)) < 1e-12


@pytest.mark.parametrize(
    "site_emissions",
    [
        [0.0, 1.0],
        [np.nan, 1.0],
        [np.inf, 1.0],
        [1.0, 0.0],
    ],
)
def test_painting_hmm_k1_impossible_or_nonfinite_emissions_match_reference(
    site_emissions: list[float],
) -> None:
    """K=1 shortcut must not report posterior=1 for zero, NaN, or Inf emissions."""
    emissions = np.array(site_emissions, dtype=np.float64).reshape(2, 1, 1)
    q = np.array([1.0], dtype=np.float64)
    switch = np.array([0.0, 0.25], dtype=np.float64)
    switches = np.array([[0.0, 0.25], [0.0, 0.75]], dtype=np.float64)

    with np.errstate(divide="ignore", invalid="ignore"):
        ref_alpha, ref_scale = _reference_forward(emissions, switch, q)
        got_alpha, got_scale = painting._forward(emissions, switch, q)
        ref_post, ref_ll = _reference_posterior(emissions, switch, q)
        got_post, got_ll = painting._posterior(emissions, switch, q)
        ref_grid = np.array(
            [
                float(np.log(_reference_forward(emissions, sw, q)[1]).sum())
                for sw in switches
            ]
        )
        got_grid = painting._log_likelihood_grid(emissions, switches, q)

    np.testing.assert_allclose(
        got_alpha, ref_alpha, rtol=0.0, atol=1e-12, equal_nan=True
    )
    np.testing.assert_allclose(
        got_scale, ref_scale, rtol=0.0, atol=1e-12, equal_nan=True
    )
    np.testing.assert_allclose(got_post, ref_post, rtol=0.0, atol=1e-12, equal_nan=True)
    assert np.all(np.isnan(got_post))
    np.testing.assert_allclose(got_ll, ref_ll, rtol=0.0, atol=1e-12, equal_nan=True)
    np.testing.assert_allclose(got_grid, ref_grid, rtol=0.0, atol=1e-12, equal_nan=True)


@pytest.mark.parametrize(
    ("q_vals", "sw_vals"),
    [
        ([0.5], [0.0, 0.3]),
        ([1.0], [0.0, np.nan]),
        ([1.0], [0.0, np.inf]),
    ],
)
def test_painting_hmm_k1_nonstandard_parameters_match_reference(
    q_vals: list[float], sw_vals: list[float]
) -> None:
    """K=1 shortcut only applies to q=[1] and valid switch probabilities in [0, 1]."""
    emissions = np.array([0.4, 0.7], dtype=np.float64).reshape(2, 1, 1)
    q = np.array(q_vals, dtype=np.float64)
    switch = np.array(sw_vals, dtype=np.float64)
    switches = np.stack([switch, switch])

    with np.errstate(divide="ignore", invalid="ignore"):
        ref_alpha, ref_scale = _reference_forward(emissions, switch, q)
        got_alpha, got_scale = painting._forward(emissions, switch, q)
        ref_post, ref_ll = _reference_posterior(emissions, switch, q)
        got_post, got_ll = painting._posterior(emissions, switch, q)
        ref_grid = np.array(
            [
                float(np.log(_reference_forward(emissions, sw, q)[1]).sum())
                for sw in switches
            ]
        )
        got_grid = painting._log_likelihood_grid(emissions, switches, q)

    np.testing.assert_allclose(
        got_alpha, ref_alpha, rtol=0.0, atol=1e-12, equal_nan=True
    )
    np.testing.assert_allclose(
        got_scale, ref_scale, rtol=0.0, atol=1e-12, equal_nan=True
    )
    np.testing.assert_allclose(got_post, ref_post, rtol=0.0, atol=1e-12, equal_nan=True)
    np.testing.assert_allclose(got_ll, ref_ll, rtol=0.0, atol=1e-12, equal_nan=True)
    np.testing.assert_allclose(got_grid, ref_grid, rtol=0.0, atol=1e-12, equal_nan=True)


@pytest.mark.parametrize("k", [2, 3])
def test_painting_hmm_nonsymmetric_emissions_preserve_orientation(k: int) -> None:
    """Nonsymmetric emissions prove no row/column transposition in forward, backward, or grid."""
    rng = np.random.default_rng(900 + k)
    sites = 24
    emissions = rng.uniform(0.05, 1.0, size=(sites, k, k))
    # Bias upper vs lower triangle strongly so transposition changes every site.
    emissions[:, 0, 1] *= 0.15
    emissions[:, 1, 0] *= 3.5
    assert np.max(np.abs(emissions - emissions.transpose(0, 2, 1))) > 0.2

    q = np.linspace(0.2, 0.8, k, dtype=np.float64)
    q /= q.sum()
    switches = rng.uniform(0.01, 0.6, size=(3, sites))
    switches[:, 0] = 0.0

    ref_alpha, ref_scale = _reference_forward(emissions, switches[0], q)
    got_alpha, got_scale = painting._forward(emissions, switches[0], q)
    assert np.max(np.abs(ref_alpha - ref_alpha.transpose(0, 2, 1))) > 0.05
    assert np.max(np.abs(got_alpha - ref_alpha)) < 1e-12
    assert np.max(np.abs(got_scale - ref_scale)) < 1e-12

    ref_post, ref_ll = _reference_posterior(emissions, switches[0], q)
    got_post, got_ll = painting._posterior(emissions, switches[0], q)
    assert np.max(np.abs(ref_post - ref_post.transpose(0, 2, 1))) > 0.05
    assert np.max(np.abs(got_post - ref_post)) < 1e-12
    assert abs(got_ll - ref_ll) < 1e-12

    ref_grid = np.array(
        [
            float(np.log(_reference_forward(emissions, sw, q)[1]).sum())
            for sw in switches
        ]
    )
    got_grid = painting._log_likelihood_grid(emissions, switches, q)
    assert np.max(np.abs(got_grid - ref_grid)) < 1e-12


@pytest.mark.parametrize("k", [2, 3])
def test_painting_hmm_multi_block_boundary_matches_reference(k: int) -> None:
    """Sequences spanning multiple _BLOCK_SIZE chunks match the textbook recurrence."""
    rng = np.random.default_rng(1200 + k)
    sites = painting._BLOCK_SIZE + 37
    p = rng.beta(0.4, 0.4, size=(sites, k))
    likelihoods = rng.uniform(0.05, 1.0, size=(sites, 3))
    emissions = painting._emissions(p, likelihoods)
    pos = np.cumsum(rng.integers(100, 10_000, size=sites)) + 1
    q = rng.dirichlet(np.ones(k))
    switches = np.stack(
        [painting._switch(pos, gen, painting.CM_PER_MB) for gen in (4.0, 16.0)]
    )

    ref_alpha, ref_scale = _reference_forward(emissions, switches[0], q)
    got_alpha, got_scale = painting._forward(emissions, switches[0], q)
    assert np.max(np.abs(got_alpha - ref_alpha)) < 1e-12
    assert np.max(np.abs(got_scale - ref_scale)) < 1e-12

    ref_post, ref_ll = _reference_posterior(emissions, switches[0], q)
    got_post, got_ll = painting._posterior(emissions, switches[0], q)
    assert np.max(np.abs(got_post - ref_post)) < 1e-12
    assert abs(got_ll - ref_ll) < 1e-10

    ref_grid = np.array(
        [
            float(np.log(_reference_forward(emissions, sw, q)[1]).sum())
            for sw in switches
        ]
    )
    got_grid = painting._log_likelihood_grid(emissions, switches, q)
    assert np.max(np.abs(got_grid - ref_grid)) < 1e-10
