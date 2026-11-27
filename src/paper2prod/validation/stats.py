"""The statistics behind Gate 1: Sharpe, permutation p-values, the deflated Sharpe, drawdowns.

Returns here are daily returns as floats: statistics, not money. Sharpe is annualised by √252
with no risk-free rate, the same as the run metrics.
"""

from __future__ import annotations

import math
from statistics import NormalDist

import numpy as np

TRADING_DAYS = 252
EULER_GAMMA = 0.5772156649015329
_N = NormalDist()


def sharpe(returns, *, annualise: bool = True) -> float | None:
    """Mean over standard deviation of daily returns; None with fewer than 2 or no variance."""
    r = np.asarray(returns, dtype=float)
    if r.size < 2:
        return None
    sd = r.std(ddof=1)
    if not sd > 0:
        return None
    sr = r.mean() / sd
    return float(sr * math.sqrt(TRADING_DAYS)) if annualise else float(sr)


def total_return(returns) -> float:
    return float(np.prod(1.0 + np.asarray(returns, dtype=float)) - 1.0)


def p_value(real: float | None, permuted: list[float | None]) -> float | None:
    """Share of shuffles at least as good as the real result, counting the real one.

    ``(1 + #{perm >= real}) / (n + 1)``: never zero, so 1,000 shuffles can show p ≈ 0.001 at
    best. A shuffle with no result (no trades) counts as worse than any real result.
    """
    if real is None or not permuted:
        return None
    worse = -math.inf
    better = sum(1 for p in permuted if (worse if p is None else p) >= real)
    return (1 + better) / (len(permuted) + 1)


def expected_max_sharpe(n_trials: int, var_sharpe: float) -> float:
    """The Sharpe the best of ``n_trials`` pure-noise variants would show (per period).

    Bailey & López de Prado (2014), SR0 = sqrt(V) * ((1-g) Z(1-1/N) + g Z(1-1/(N e))), where
    g is Euler's constant and Z the inverse normal CDF.
    """
    if n_trials < 2 or var_sharpe <= 0:
        return 0.0
    a = _N.inv_cdf(1 - 1 / n_trials)
    b = _N.inv_cdf(1 - 1 / (n_trials * math.e))
    return math.sqrt(var_sharpe) * ((1 - EULER_GAMMA) * a + EULER_GAMMA * b)


def deflated_sharpe(returns, *, n_trials: int, var_sharpe: float) -> dict:
    """The probability the true Sharpe beats what the best of ``n_trials`` noise variants
    would show, allowing for skew and fat tails (Bailey & López de Prado, 2014).

    ``var_sharpe`` is the variance of the per-period Sharpe ratios across the trials.
    """
    r = np.asarray(returns, dtype=float)
    t = r.size
    sr = sharpe(r, annualise=False)
    out = {
        "n_trials": n_trials,
        "observations": int(t),
        "sharpe": None if sr is None else sr * math.sqrt(TRADING_DAYS),
        "sr0": None,
        "skew": None,
        "kurtosis": None,
        "dsr": None,
    }
    if sr is None or t < 3:
        return out
    centred = r - r.mean()
    sd = r.std(ddof=0)
    skew = float((centred**3).mean() / sd**3)
    kurt = float((centred**4).mean() / sd**4)  # not excess: 3 for a normal distribution
    sr0 = expected_max_sharpe(n_trials, var_sharpe)
    denom = 1 - skew * sr + (kurt - 1) / 4 * sr**2
    out.update(skew=skew, kurtosis=kurt, sr0=sr0 * math.sqrt(TRADING_DAYS))
    if denom <= 0:
        return out
    out["dsr"] = _N.cdf((sr - sr0) * math.sqrt(t - 1) / math.sqrt(denom))
    return out


def max_drawdown(returns) -> float:
    """Worst peak-to-trough fall of compounded equity, as a negative fraction (0 if none)."""
    equity = np.cumprod(1.0 + np.asarray(returns, dtype=float))
    if equity.size == 0:
        return 0.0
    peak = np.maximum.accumulate(np.concatenate(([1.0], equity)))[1:]
    return float(min(0.0, (equity / peak - 1.0).min()))


def drawdown_band(
    trade_returns, *, n: int, band: tuple[float, float], pause_pct: float, seed: int = 0
) -> dict:
    """Reorder the traded sessions' returns ``n`` times; the max drawdown's spread.

    Drawdowns are negative, so the *worse* tail is the low percentile: the band's 95th
    percentile of drawdown *depth* is the 5th percentile of the signed values.
    """
    r = np.asarray(trade_returns, dtype=float)
    out = {"n": n, "trades": int(r.size), "actual": max_drawdown(r)}
    if r.size < 2:
        return out | {"low": None, "median": None, "high": None, "auto_pause": None}
    rng = np.random.default_rng(seed)
    depths = np.array([-max_drawdown(rng.permutation(r)) for _ in range(n)])
    lo, hi = band
    return out | {
        "low": -float(np.percentile(depths, lo)),
        "median": -float(np.percentile(depths, 50)),
        "high": -float(np.percentile(depths, hi)),
        "auto_pause": -float(np.percentile(depths, pause_pct)),
    }
