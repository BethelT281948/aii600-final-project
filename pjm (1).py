"""Load, check, and clean the PJM data. The notebook and the model code import this."""

import hashlib
import re
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.optimize import linprog, minimize

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"

# EIA-930's PJM forecast covers about a third of PJM's load in July 2015,
# its first month, so the analysis starts with the first whole year after.
ANALYSIS_START = pd.Timestamp("2016-01-01")

# An hour more than this far from the median of the five hours around it is a
# reporting error, not load. This flags 9 demand hours in 2015-2026.
SPIKE = 0.15

# A day with fewer valid hours than this has no peak.
MIN_HOURS = 20

# Fit on days before VALID_START, choose on the validation year, and score
# once on days from HELD_OUT_START. See decisions.md, 2026-11-13.
VALID_START = pd.Timestamp("2024-01-01")
HELD_OUT_START = pd.Timestamp("2025-01-01")

# Costs per MWh of the peak hour, estimate_costs() on the training days, rounded
# to the cent. The notebook recomputes them and checks. See decisions.md, 2026-11-27.
COST_SHORT = 7.75  # c_u: real-time minus day-ahead price on days PJM came in short
COST_LONG = 6.34   # c_o: day-ahead minus real-time price on days PJM came in long

# The costs assumed before the prices arrived (decisions.md, 2026-11-13), kept
# for the sensitivity table.
ASSUMED_COST_SHORT = 50.0
ASSUMED_COST_LONG = 10.0

# Early summer: the first heat of the year, when PJM's forecast runs low.
# A day counts when it falls in this window and PJM forecasts at least KNOT_GW.
EARLY_SUMMER = ((5, 15), (6, 20))  # (month, day), inclusive

# Peak demand (GW) above which each extra GW of PJM's forecast gets its own slope.
KNOT_GW = 110.0


def check_data():
    """Compare each file in data/ with the SHA-256 listed in data/README.md."""
    readme = (DATA / "README.md").read_text(encoding="utf-8")
    expected = dict(re.findall(r"`([\w.-]+\.csv)`.*?`([0-9a-f]{64})`", readme))
    if not expected:
        raise ValueError("data/README.md lists no SHA-256")
    for name, digest in expected.items():
        actual = hashlib.sha256((DATA / name).read_bytes()).hexdigest()
        if actual != digest:
            raise ValueError(f"{name}: SHA-256 {actual} does not match data/README.md")
    return expected


def flag_spikes(series):
    """True where an hour is more than SPIKE from the 5-hour centered median."""
    median = series.rolling(5, center=True, min_periods=3).median()
    return (series / median - 1).abs() > SPIKE


def load_hourly():
    """Hourly PJM demand and PJM's day-ahead forecast, MW, with spikes set to NaN."""
    hourly = pd.read_csv(DATA / "pjm_hourly.csv", parse_dates=["date", "utc_end"])
    hourly["demand_spike"] = flag_spikes(hourly["demand_adjusted_mw"])
    hourly["forecast_spike"] = flag_spikes(hourly["forecast_mw"])
    hourly["demand_clean_mw"] = hourly["demand_adjusted_mw"].mask(hourly["demand_spike"])
    hourly["forecast_clean_mw"] = hourly["forecast_mw"].mask(hourly["forecast_spike"])
    return hourly


def load_weather():
    """Daily high and low, deg C, averaged over the five stations."""
    weather = pd.read_csv(DATA / "weather_daily.csv", parse_dates=["date"])
    return weather.groupby("date")[["tmax_c", "tmin_c"]].mean()


def load_prices():
    """Hourly PJM-RTO day-ahead and real-time LMPs, $/MWh, keyed by the UTC end of the hour."""
    prices = pd.read_csv(DATA / "pjm_prices.csv", parse_dates=["utc_begin", "ept_begin"])
    prices["utc_end"] = prices["utc_begin"] + pd.Timedelta(hours=1)
    return prices.set_index("utc_end")[["lmp_da", "lmp_rt"]]


def peak_hour_prices(hourly, prices):
    """One row per local date: the day-ahead and real-time price in the hour of the day's peak."""
    valid = hourly.dropna(subset=["demand_clean_mw"])
    peak_rows = valid.loc[valid.groupby("date")["demand_clean_mw"].idxmax(), ["date", "utc_end"]]
    return peak_rows.join(prices, on="utc_end").set_index("date")[["lmp_da", "lmp_rt"]]


def estimate_costs(days):
    """c_u and c_o, $/MWh, from the peak-hour prices on days PJM's forecast came in short and long.

    Buying B MW day-ahead and settling Q - B in real time costs Q*DA + (Q - B)*(RT - DA),
    so a short MWh costs RT - DA and a long MWh costs DA - RT, both relative to perfect foresight.
    """
    short = days["peak_mw"] > days["forecast_peak_mw"]
    spread = days["lmp_rt"] - days["lmp_da"]
    return spread[short].mean(), (-spread[~short]).mean()


def daily(hourly, weather):
    """One row per local date from ANALYSIS_START: the peak, PJM's forecast of it, and temperature."""
    days = hourly.groupby("date").agg(
        peak_mw=("demand_clean_mw", "max"),
        forecast_peak_mw=("forecast_clean_mw", "max"),
        valid_hours=("demand_clean_mw", "count"),
        forecast_hours=("forecast_clean_mw", "count"),
    )
    days.loc[days["valid_hours"] < MIN_HOURS, "peak_mw"] = float("nan")
    days.loc[days["forecast_hours"] < MIN_HOURS, "forecast_peak_mw"] = float("nan")
    days = days.join(weather)
    days["weekday"] = days.index.dayofweek  # Monday is 0
    return days[days.index >= ANALYSIS_START]


def add_known_the_day_before(days):
    """Add what a buyer knows on the morning before day D: the peak and PJM's miss on day D-2."""
    days = days.copy()
    days["peak_lag2_mw"] = days["peak_mw"].shift(2)
    days["forecast_miss_lag2_mw"] = (days["peak_mw"] - days["forecast_peak_mw"]).shift(2)
    return days.dropna(subset=["peak_mw", "forecast_peak_mw", "peak_lag2_mw", "forecast_miss_lag2_mw"])


def split(days):
    """Training, validation, and held-out days, by date."""
    train = days[days.index < VALID_START]
    valid = days[(days.index >= VALID_START) & (days.index < HELD_OUT_START)]
    held_out = days[days.index >= HELD_OUT_START]
    return train, valid, held_out


def critical_fractile(cost_short=COST_SHORT, cost_long=COST_LONG):
    """The quantile of tomorrow's peak that minimizes the expected cost."""
    return cost_short / (cost_short + cost_long)


def cost(bought_mw, peak_mw, cost_short=COST_SHORT, cost_long=COST_LONG):
    """Dollars lost on the peak hour: real-time premium on a shortfall, resale loss on a surplus."""
    short = np.maximum(peak_mw - bought_mw, 0)
    long = np.maximum(bought_mw - peak_mw, 0)
    return cost_short * short + cost_long * long


def holidays(dates):
    """True on weekday holidays when load drops: NERC's six (a Sunday one moves to Monday),
    Christmas Eve, and the Friday after Thanksgiving. All are on the calendar in advance."""
    found = set()
    for year in range(dates.year.min(), dates.year.max() + 1):
        for fixed in (pd.Timestamp(year, 1, 1), pd.Timestamp(year, 7, 4), pd.Timestamp(year, 12, 25)):
            found.add(fixed + pd.Timedelta(days=1) if fixed.dayofweek == 6 else fixed)
        found.add(pd.Timestamp(year, 12, 24))
        may_31 = pd.Timestamp(year, 5, 31)
        found.add(may_31 - pd.Timedelta(days=may_31.dayofweek))  # Memorial Day
        sep_1 = pd.Timestamp(year, 9, 1)
        found.add(sep_1 + pd.Timedelta(days=(7 - sep_1.dayofweek) % 7))  # Labor Day
        nov_1 = pd.Timestamp(year, 11, 1)
        thanksgiving = nov_1 + pd.Timedelta(days=(3 - nov_1.dayofweek) % 7 + 21)
        found.update([thanksgiving, thanksgiving + pd.Timedelta(days=1)])
    return np.asarray(dates.isin(pd.DatetimeIndex(sorted(found))) & (dates.dayofweek < 5))


def early_summer(days):
    """True from EARLY_SUMMER's first to last date on days PJM forecasts at least KNOT_GW."""
    (m0, d0), (m1, d1) = EARLY_SUMMER
    month_day = days.index.month * 100 + days.index.day
    in_window = (month_day >= m0 * 100 + d0) & (month_day <= m1 * 100 + d1)
    return np.asarray(in_window & (days["forecast_peak_mw"] >= KNOT_GW * 1000))


def design(days):
    """Model inputs in GW: intercept, PJM's forecast, its excess over KNOT_GW, weekend,
    PJM's miss two days before, holiday, and early summer. All are known the morning before."""
    forecast_gw = days["forecast_peak_mw"].to_numpy() / 1000
    return np.column_stack([
        np.ones(len(days)),
        forecast_gw,
        np.maximum(forecast_gw - KNOT_GW, 0),
        (days["weekday"] >= 5).to_numpy(float),
        days["forecast_miss_lag2_mw"].to_numpy() / 1000,
        holidays(days.index).astype(float),
        early_summer(days).astype(float),
    ])


def tail_covariate(days, kind):
    """The covariate for the Pareto tail's scale, in units near 1.

    "forecast": PJM's forecast of the peak above 110 GW, per 10 GW. Known the morning before.
    "temperature": degrees beyond a mild day (high above 24 C or low below -4 C), per 5 C.
    Observed, so it stands for a perfect temperature forecast the buyer does not have.
    """
    if kind == "forecast":
        return (days["forecast_peak_mw"].to_numpy() / 1000 - KNOT_GW) / 10
    if kind == "temperature":
        return (np.maximum(days["tmax_c"] - 24, 0) + np.maximum(-4 - days["tmin_c"], 0)).to_numpy() / 5
    if kind == "none":
        return np.zeros(len(days))
    raise ValueError(kind)


def gpd_negloglik(params, excess, covariate):
    """Generalized Pareto negative log-likelihood, shape xi, scale exp(a + b * covariate)."""
    xi, a, b = params
    scale = np.exp(a + b * covariate)
    arg = 1 + xi * excess / scale
    if np.any(arg <= 0) or abs(xi) < 1e-8:
        return np.inf
    return np.sum(np.log(scale) + (1 / xi + 1) * np.log(arg))


def fit_tail(X, y, covariate, p_u):
    """Quantile regression for the threshold at p_u, then a Pareto fit to the excesses above it.
    Returns (threshold coefficients, (xi, a, b), number of excesses)."""
    beta_u = fit_quantile(X, y, p_u)
    above = y > X @ beta_u
    excess, cov = (y - X @ beta_u)[above], covariate[above]
    start = np.array([0.1, np.log(excess.mean()), 0.0])
    result = minimize(gpd_negloglik, start, args=(excess, cov), method="Nelder-Mead",
                      options={"maxiter": 20_000, "xatol": 1e-8, "fatol": 1e-8})
    if not result.success:
        raise RuntimeError(result.message)
    return beta_u, result.x, int(above.sum())


def tail_quantile(X, covariate, beta_u, params, p_u, tau):
    """The tau quantile of tomorrow's peak (GW) from the Pareto tail, for tau above p_u."""
    xi, a, b = params
    scale = np.exp(a + b * covariate)
    return X @ beta_u + scale / xi * (((1 - tau) / (1 - p_u)) ** (-xi) - 1)


def tail_exceed_prob(level, X, covariate, beta_u, params, p_u):
    """P(tomorrow's peak > level), level in GW at or above the threshold."""
    xi, a, b = params
    scale = np.exp(a + b * covariate)
    over = np.maximum(level - X @ beta_u, 0)
    return (1 - p_u) * np.maximum(1 + xi * over / scale, 0) ** (-1 / xi)


def fit_quantile(X, y, tau):
    """Linear quantile regression by linear programming: minimize the pinball loss at tau."""
    n, p = X.shape
    objective = np.concatenate([np.zeros(p), np.full(n, tau), np.full(n, 1 - tau)])
    constraints = np.hstack([X, np.eye(n), -np.eye(n)])
    bounds = [(None, None)] * p + [(0, None)] * (2 * n)
    result = linprog(objective, A_eq=constraints, b_eq=y, bounds=bounds, method="highs")
    if not result.success:
        raise RuntimeError(result.message)
    return result.x[:p]
