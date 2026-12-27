"""Chromosome painting (local ancestry) of one sample, without phasing.

A hidden Markov model walks along each autosome. Its hidden state is the
ordered pair of reference components that the sample's two chromosome copies
come from at that point; the order is only bookkeeping, because the input is
unphased. At each site, given components a and b with counted-allele
frequencies p_a and p_b, the genotype probabilities are
(1-p_a)(1-p_b), p_a(1-p_b) + (1-p_a)p_b and p_a p_b, and the sample's genotype
likelihoods (read counts or smoothed hard calls, as in core/ancestry.py) are
marginalised over them. This is the unphased model of LAMP-style and
Ancestry_HMM-style painters; it needs no phasing tool and no haplotype panel,
only the reference's per-component allele frequencies.

Each chromosome copy switches ancestry independently, as in a single pulse of
admixture T generations ago: between neighbouring sites d Morgans apart the
copy switches with probability 1 - exp(-T d), and the new component is drawn
from the sample's global proportions. Distances come from a uniform
recombination rate, not a genetic map. T is chosen from a small grid by the
likelihood. Only components with a global share of at least ``min_share``
are states, so a component the whole genome rules out can't appear locally.

The reference sites are LD-pruned, so their genotypes are close to
independent given ancestry, as the model assumes. Posterior probabilities
come from the forward-backward algorithm; segments are runs of sites with
the same most probable (unordered) pair of components.
"""

from __future__ import annotations

__lazy_modules__ = ["numpy"]

from dataclasses import dataclass
from typing import Protocol, cast

import numpy as np

# Frequencies are kept further from 0 and 1 than in the global fit: one
# unexpected allele should not be able to force a state change.
_P_FLOOR = 1e-3
# Sex-averaged autosomal mean, about 3,500 cM over 2,880 Mb.
CM_PER_MB = 1.2
GENERATIONS = (2.0, 4.0, 8.0, 16.0, 32.0, 64.0)
MIN_SHARE = 0.01
# Process markers in bounded blocks so scalar-unrolled K=2 and vectorized grid
# transition coefficients keep working memory O(_BLOCK_SIZE) at whole-chromosome
# scale (~1M markers) while staying L2-cache resident.
_BLOCK_SIZE = 4096


# Python 3.15's dataclasses resolve a field annotation's names; the alias keeps
# numpy unloaded.
type _Array = np.ndarray


@dataclass(frozen=True)
class Segment:
    chrom: int
    start: int  # position of the first site, 1-based
    end: int  # position of the last site
    sites: int
    first: int  # component of the first copy (an index into the components)
    second: int  # component of the second copy
    posterior: float  # mean posterior of the unordered pair over the sites


@dataclass(frozen=True)
class Painting:
    components: _Array  # indices of the components used as states
    segments: list[Segment]
    shares: _Array  # (K,) painted share of each component, by length
    generations: float
    log_likelihood: float
    sites: int
    mean_posterior: float  # over sites, of the most probable pair
    confident_fraction: float  # share of painted length at posterior >= 0.9


def _emissions(p: np.ndarray, likelihoods: np.ndarray) -> np.ndarray:
    """(m, S, S) probability of each site's data given the ordered pair."""
    a = p[:, :, None]
    b = p[:, None, :]
    het = a * (1 - b) + (1 - a) * b
    emissions: np.ndarray = (
        likelihoods[:, 0, None, None] * (1 - a) * (1 - b)
        + likelihoods[:, 1, None, None] * het
        + likelihoods[:, 2, None, None] * a * b
    )
    return emissions


def _switch(pos: np.ndarray, generations: float, cm_per_mb: float) -> np.ndarray:
    """Probability that one copy switches ancestry between each site and the
    one before it (the first site's entry is unused)."""
    morgans = np.diff(pos, prepend=pos[0]).astype(np.float64) * cm_per_mb * 1e-8
    switch: np.ndarray = -np.expm1(-generations * morgans)
    return switch


class _FloatBuffer(Protocol):
    def __setitem__(self, index: int, value: float) -> None: ...


def _float_view(arr: np.ndarray) -> _FloatBuffer:
    """Writable 1-D float64 buffer view backed by a contiguous array."""
    return cast(_FloatBuffer, memoryview(arr.reshape(-1)))


def _can_shortcut_k1(emissions: np.ndarray, switch: np.ndarray, q: np.ndarray) -> bool:
    """True when K=1 collapses identically to constant state 1 and scale=emissions."""
    em = emissions[:, 0, 0]
    sw = switch[..., 1:]
    return bool(
        q.shape == (1,)
        and float(q[0]) == 1.0
        and np.all((em > 0.0) & np.isfinite(em))
        and (sw.size == 0 or np.all((sw >= 0.0) & (sw <= 1.0)))
    )


def _forward(
    emissions: np.ndarray, switch: np.ndarray, q: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Scaled forward probabilities (m, S, S) and the scale factors (m,)."""
    emissions = np.asarray(emissions, dtype=np.float64)
    switch = np.asarray(switch, dtype=np.float64)
    q = np.asarray(q, dtype=np.float64)
    m, s, _ = emissions.shape
    if s == 1 and _can_shortcut_k1(emissions, switch, q):
        return np.ones((m, 1, 1), dtype=np.float64), emissions[:, 0, 0].copy()
    if s == 2:
        q0 = float(q[0])
        q1 = float(q[1])
        p00 = q0 * q0
        p01 = q0 * q1
        p10 = q1 * q0
        p11 = q1 * q1
        em_flat = np.ascontiguousarray(emissions, dtype=np.float64).reshape(m, 4)
        alpha = np.empty((m, 2, 2), dtype=np.float64)
        scale = np.empty(m, dtype=np.float64)
        al_mv = _float_view(alpha)
        sc_mv = _float_view(scale)
        e00, e01, e10, e11 = em_flat[0].tolist()
        s00 = p00 * e00
        s01 = p01 * e01
        s10 = p10 * e10
        s11 = p11 * e11
        tot = s00 + s01 + s10 + s11
        if tot:
            s00 /= tot
            s01 /= tot
            s10 /= tot
            s11 /= tot
        else:
            s00 = s01 = s10 = s11 = float("nan")
        sc_mv[0] = tot
        al_mv[0] = s00
        al_mv[1] = s01
        al_mv[2] = s10
        al_mv[3] = s11
        for lo in range(1, m, _BLOCK_SIZE):
            hi = min(lo + _BLOCK_SIZE, m)
            em_blk = em_flat[lo:hi].ravel().tolist()
            sw_blk = switch[lo:hi].tolist()
            j = lo * 4
            k4 = 0
            for idx in range(hi - lo):
                r = sw_blk[idx]
                k = 1.0 - r
                kk = k * k
                kr = k * r
                rr = r * r
                r0 = s00 + s01
                r1 = s10 + s11
                c0 = s00 + s10
                c1 = s01 + s11
                s00 = (kk * s00 + kr * (r0 * q0 + q0 * c0) + rr * p00) * em_blk[k4]
                s01 = (kk * s01 + kr * (r0 * q1 + q0 * c1) + rr * p01) * em_blk[k4 + 1]
                s10 = (kk * s10 + kr * (r1 * q0 + q1 * c0) + rr * p10) * em_blk[k4 + 2]
                s11 = (kk * s11 + kr * (r1 * q1 + q1 * c1) + rr * p11) * em_blk[k4 + 3]
                tot = s00 + s01 + s10 + s11
                if tot:
                    s00 /= tot
                    s01 /= tot
                    s10 /= tot
                    s11 /= tot
                else:
                    s00 = s01 = s10 = s11 = float("nan")
                sc_mv[lo + idx] = tot
                al_mv[j] = s00
                al_mv[j + 1] = s01
                al_mv[j + 2] = s10
                al_mv[j + 3] = s11
                j += 4
                k4 += 4
        return alpha, scale
    alpha = np.empty((m, s, s), dtype=np.float64)
    scale = np.empty(m, dtype=np.float64)
    prior = np.outer(q, q)
    q_col = q[:, None]
    q_row = q[None, :]
    state = prior * emissions[0]
    total = float(state.sum())
    scale[0] = total
    state /= total
    alpha[0] = state
    for i in range(1, m):
        r = float(switch[i])
        keep = 1.0 - r
        kr = keep * r
        state = (
            (keep * keep) * state
            + kr
            * (
                state.sum(axis=1, keepdims=True) * q_row
                + q_col * state.sum(axis=0, keepdims=True)
            )
            + (r * r) * prior
        ) * emissions[i]
        total = float(state.sum())
        scale[i] = total
        state /= total
        alpha[i] = state
    return alpha, scale


def _posterior(
    emissions: np.ndarray, switch: np.ndarray, q: np.ndarray
) -> tuple[np.ndarray, float]:
    """(m, S, S) posterior of the ordered pairs, and the log-likelihood."""
    emissions = np.asarray(emissions, dtype=np.float64)
    switch = np.asarray(switch, dtype=np.float64)
    q = np.asarray(q, dtype=np.float64)
    m, s, _ = emissions.shape
    if s == 1 and _can_shortcut_k1(emissions, switch, q):
        ll = float(np.log(emissions[:, 0, 0]).sum())
        return np.ones((m, 1, 1), dtype=np.float64), ll
    alpha, scale = _forward(emissions, switch, q)
    ll = float(np.log(scale).sum())
    if s == 2:
        q0 = float(q[0])
        q1 = float(q[1])
        em_flat = np.ascontiguousarray(emissions, dtype=np.float64).reshape(m, 4)
        al_flat = alpha.reshape(m, 4)
        posterior = np.empty((m, 2, 2), dtype=np.float64)
        posterior[-1] = alpha[-1]
        post_mv = _float_view(posterior)
        b00 = b01 = b10 = b11 = 1.0
        for hi in range(m, 1, -_BLOCK_SIZE):
            lo = max(1, hi - _BLOCK_SIZE)
            n = hi - lo
            em_blk = em_flat[lo:hi].ravel().tolist()
            sw_blk = switch[lo:hi].tolist()
            sc_blk = scale[lo:hi].tolist()
            al_blk = al_flat[lo - 1 : hi - 1].ravel().tolist()
            k4 = (n - 1) * 4
            j = (hi - 2) * 4
            for idx in range(n - 1, -1, -1):
                w00 = em_blk[k4] * b00
                w01 = em_blk[k4 + 1] * b01
                w10 = em_blk[k4 + 2] * b10
                w11 = em_blk[k4 + 3] * b11
                r = sw_blk[idx]
                k = 1.0 - r
                kk = k * k
                kr = k * r
                rr = r * r
                wq0 = w00 * q0 + w01 * q1
                wq1 = w10 * q0 + w11 * q1
                qw0 = q0 * w00 + q1 * w10
                qw1 = q0 * w01 + q1 * w11
                qwq = q0 * wq0 + q1 * wq1
                sc = sc_blk[idx]
                if sc:
                    b00 = (kk * w00 + kr * (wq0 + qw0) + rr * qwq) / sc
                    b01 = (kk * w01 + kr * (wq0 + qw1) + rr * qwq) / sc
                    b10 = (kk * w10 + kr * (wq1 + qw0) + rr * qwq) / sc
                    b11 = (kk * w11 + kr * (wq1 + qw1) + rr * qwq) / sc
                else:
                    b00 = b01 = b10 = b11 = float("nan")
                j00 = al_blk[k4] * b00
                j01 = al_blk[k4 + 1] * b01
                j10 = al_blk[k4 + 2] * b10
                j11 = al_blk[k4 + 3] * b11
                jtot = j00 + j01 + j10 + j11
                if jtot:
                    post_mv[j] = j00 / jtot
                    post_mv[j + 1] = j01 / jtot
                    post_mv[j + 2] = j10 / jtot
                    post_mv[j + 3] = j11 / jtot
                else:
                    post_mv[j] = float("nan")
                    post_mv[j + 1] = float("nan")
                    post_mv[j + 2] = float("nan")
                    post_mv[j + 3] = float("nan")
                k4 -= 4
                j -= 4
        return posterior, ll
    posterior = np.empty_like(alpha)
    posterior[-1] = alpha[-1]
    beta = np.ones((s, s), dtype=np.float64)
    for i in range(m - 1, 0, -1):
        weighted = emissions[i] * beta
        r = float(switch[i])
        keep = 1.0 - r
        kr = keep * r
        wq = weighted @ q
        qw = q @ weighted
        qwq = float(q @ wq)
        beta = (
            (keep * keep) * weighted + kr * (wq[:, None] + qw[None, :]) + (r * r) * qwq
        ) / scale[i]
        joint = alpha[i - 1] * beta
        posterior[i - 1] = joint / joint.sum()
    return posterior, ll


def _log_likelihood(emissions: np.ndarray, switch: np.ndarray, q: np.ndarray) -> float:
    return float(np.log(_forward(emissions, switch, q)[1]).sum())


def _log_likelihood_grid(
    emissions: np.ndarray, switches: np.ndarray, q: np.ndarray
) -> np.ndarray:
    """Log-likelihoods for a (G, m) grid of switch curves -> shape (G,)."""
    emissions = np.asarray(emissions, dtype=np.float64)
    switches = np.asarray(switches, dtype=np.float64)
    q = np.asarray(q, dtype=np.float64)
    g, m = switches.shape
    s = emissions.shape[1]
    if s == 1 and _can_shortcut_k1(emissions, switches, q):
        return np.full(g, float(np.log(emissions[:, 0, 0]).sum()), dtype=np.float64)
    if s == 2:
        q0 = float(q[0])
        q1 = float(q[1])
        p00 = q0 * q0
        p01 = q0 * q1
        p10 = q1 * q0
        p11 = q1 * q1
        em_flat = np.ascontiguousarray(emissions, dtype=np.float64).reshape(m, 4)
        e00, e01, e10, e11 = em_flat[0].tolist()
        s00_0 = p00 * e00
        s01_0 = p01 * e01
        s10_0 = p10 * e10
        s11_0 = p11 * e11
        tot0 = s00_0 + s01_0 + s10_0 + s11_0
        if tot0:
            s00_0 /= tot0
            s01_0 /= tot0
            s10_0 /= tot0
            s11_0 /= tot0
        else:
            s00_0 = s01_0 = s10_0 = s11_0 = float("nan")
        out = np.full(g, float(np.log(tot0)), dtype=np.float64)
        states = [(s00_0, s01_0, s10_0, s11_0)] * g
        scale_buf = np.empty(min(_BLOCK_SIZE, max(m - 1, 1)), dtype=np.float64)
        sc_mv = _float_view(scale_buf)
        for lo in range(1, m, _BLOCK_SIZE):
            hi = min(lo + _BLOCK_SIZE, m)
            n = hi - lo
            em_blk = em_flat[lo:hi].ravel().tolist()
            for gi in range(g):
                s00, s01, s10, s11 = states[gi]
                sw_blk = switches[gi, lo:hi].tolist()
                k4 = 0
                for idx in range(n):
                    r = sw_blk[idx]
                    k = 1.0 - r
                    kk = k * k
                    kr = k * r
                    rr = r * r
                    r0 = s00 + s01
                    r1 = s10 + s11
                    c0 = s00 + s10
                    c1 = s01 + s11
                    s00 = (kk * s00 + kr * (r0 * q0 + q0 * c0) + rr * p00) * em_blk[k4]
                    s01 = (kk * s01 + kr * (r0 * q1 + q0 * c1) + rr * p01) * em_blk[
                        k4 + 1
                    ]
                    s10 = (kk * s10 + kr * (r1 * q0 + q1 * c0) + rr * p10) * em_blk[
                        k4 + 2
                    ]
                    s11 = (kk * s11 + kr * (r1 * q1 + q1 * c1) + rr * p11) * em_blk[
                        k4 + 3
                    ]
                    tot = s00 + s01 + s10 + s11
                    if tot:
                        s00 /= tot
                        s01 /= tot
                        s10 /= tot
                        s11 /= tot
                    else:
                        s00 = s01 = s10 = s11 = float("nan")
                    sc_mv[idx] = tot
                    k4 += 4
                states[gi] = (s00, s01, s10, s11)
                out[gi] += float(np.log(scale_buf[:n]).sum())
        return out
    prior = np.outer(q, q)[None, :, :]
    q_col = q[None, :, None]
    q_row = q[None, None, :]
    state = np.broadcast_to(prior * emissions[0], (g, s, s)).copy()
    total = state.sum(axis=(1, 2))
    ll_arr: np.ndarray = np.log(total)
    state /= total[:, None, None]
    ones = np.ones((s, 1), dtype=np.float64)
    ones_t = np.ones((1, s), dtype=np.float64)
    for lo in range(1, m, _BLOCK_SIZE):
        hi = min(lo + _BLOCK_SIZE, m)
        sw_t = np.ascontiguousarray(switches[:, lo:hi].T)[:, :, None, None]
        keep_t = 1.0 - sw_t
        kk_t = keep_t * keep_t
        kr_t = keep_t * sw_t
        rr_t = sw_t * sw_t
        for j in range(hi - lo):
            row_s = state @ ones
            col_s = ones_t @ state
            state = (
                kk_t[j] * state
                + kr_t[j] * (row_s * q_row + q_col * col_s)
                + rr_t[j] * prior
            )
            state *= emissions[lo + j]
            total = state.reshape(g, s * s).sum(axis=1)
            ll_arr += np.log(total)
            state /= total[:, None, None]
    return ll_arr


def _unordered(posterior: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Each site's most probable unordered pair (a <= b) and its posterior."""
    m, s, _ = posterior.shape
    upper = np.triu_indices(s)
    pairs = (posterior + posterior.transpose(0, 2, 1))[:, upper[0], upper[1]]
    diagonal = upper[0] == upper[1]
    pairs[:, diagonal] /= 2
    best = pairs.argmax(axis=1)
    return upper[0][best], upper[1][best], pairs[np.arange(m), best]


def _segments(
    chrom: int,
    pos: np.ndarray,
    first: np.ndarray,
    second: np.ndarray,
    support: np.ndarray,
    previous: tuple[int, int] | None = None,
) -> list[Segment]:
    """Runs of sites with the same pair. Each pair is ordered to continue the
    copies of the run before it, so a karyogram's two tracks change only
    where the ancestry does (the order still says nothing about which parent
    a copy came from)."""
    out: list[Segment] = []
    breaks = np.flatnonzero((np.diff(first) != 0) | (np.diff(second) != 0)) + 1
    starts = np.concatenate(([0], breaks))
    ends = np.concatenate((breaks, [len(pos)]))
    for lo, hi in zip(starts, ends, strict=True):
        a, b = int(first[lo]), int(second[lo])
        if previous is not None:
            kept = (a == previous[0]) + (b == previous[1])
            swapped = (b == previous[0]) + (a == previous[1])
            if swapped > kept:
                a, b = b, a
        out.append(
            Segment(
                chrom,
                int(pos[lo]),
                int(pos[hi - 1]),
                int(hi - lo),
                a,
                b,
                float(support[lo:hi].mean()),
            )
        )
        previous = (a, b)
    return out


def paint(
    p: np.ndarray,
    likelihoods: np.ndarray,
    chrom: np.ndarray,
    pos: np.ndarray,
    proportions: np.ndarray,
    *,
    generations: float | None = None,
    cm_per_mb: float = CM_PER_MB,
    min_share: float = MIN_SHARE,
    temper: float = 1.0,
) -> Painting:
    """Paint the sites whose component frequencies are the rows of ``p``
    (n, K) with the sample's ``likelihoods`` (n, 3), at autosome ``chrom``
    and 1-based ``pos``, sorted in genome order. ``proportions`` are the
    sample's global shares of the K components (core/ancestry.project);
    ``generations`` fixes T instead of choosing it from GENERATIONS.
    ``temper`` (0 < temper <= 1) raises each site's emission to that power:
    sites in linkage disequilibrium aren't independent evidence, and dense
    chip sites counted in full make the painting overconfident and noisy."""
    p = np.clip(np.asarray(p, dtype=np.float64), _P_FLOOR, 1 - _P_FLOOR)
    likelihoods = np.asarray(likelihoods, dtype=np.float64)
    chrom = np.asarray(chrom)
    pos = np.asarray(pos, dtype=np.int64)
    proportions = np.asarray(proportions, dtype=np.float64)
    n, k = p.shape
    if n == 0:
        raise ValueError("no sites to paint")
    if np.any(np.diff(chrom) < 0) or np.any((np.diff(chrom) == 0) & (np.diff(pos) < 0)):
        raise ValueError("sites must be in genome order")
    states = np.flatnonzero(proportions >= min_share)
    if states.size == 0:
        states = np.array([int(np.argmax(proportions))])
    q = proportions[states] / proportions[states].sum()
    chromosomes = [(int(c), np.flatnonzero(chrom == c)) for c in np.unique(chrom)]
    if not 0 < temper <= 1:
        raise ValueError("temper must be in (0, 1]")
    emissions = {
        c: _emissions(p[rows][:, states], likelihoods[rows]) ** temper
        for c, rows in chromosomes
    }
    if generations is None:
        if states.size == 1:
            generations = GENERATIONS[0]
        else:
            totals = np.zeros(len(GENERATIONS), dtype=np.float64)
            for c, rows in chromosomes:
                switches = np.stack(
                    [_switch(pos[rows], t, cm_per_mb) for t in GENERATIONS]
                )
                totals += _log_likelihood_grid(emissions[c], switches, q)
            generations = GENERATIONS[int(np.argmax(totals))]
    segments: list[Segment] = []
    log_likelihood = 0.0
    support_sum = 0.0
    for c, rows in chromosomes:
        posterior, ll = _posterior(
            emissions[c], _switch(pos[rows], generations, cm_per_mb), q
        )
        log_likelihood += ll
        first, second, support = _unordered(posterior)
        support_sum += float(support.sum())
        segments.extend(_segments(c, pos[rows], first, second, support))
    shares = np.zeros(k)
    painted = confident = 0.0
    for seg in segments:
        length = max(seg.end - seg.start, 1)
        shares[states[seg.first]] += length
        shares[states[seg.second]] += length
        painted += length
        confident += length if seg.posterior >= 0.9 else 0.0
    shares /= 2 * painted
    segments = [
        Segment(
            s.chrom,
            s.start,
            s.end,
            s.sites,
            int(states[s.first]),
            int(states[s.second]),
            s.posterior,
        )
        for s in segments
    ]
    return Painting(
        components=states,
        segments=segments,
        shares=shares,
        generations=float(generations),
        log_likelihood=log_likelihood,
        sites=n,
        mean_posterior=support_sum / n,
        confident_fraction=confident / painted,
    )
