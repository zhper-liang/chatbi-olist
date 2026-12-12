"""Time-series forecasting tool using statsmodels ExponentialSmoothing with safe fallbacks."""

from __future__ import annotations

import math
import warnings
from typing import Any

import numpy as np
import pandas as pd
from statsmodels.tsa.holtwinters import ExponentialSmoothing, SimpleExpSmoothing

Z_95 = 1.959963984540054


def _load_dataset_df(dataset_id: str, *, owner_id: int | None = None) -> pd.DataFrame:
    from app.tools.datasets import load_dataset_dataframe

    df, _meta = load_dataset_dataframe(dataset_id, owner_id=owner_id)
    return df


def _infer_future_labels(raw_times: list[Any], horizon: int) -> list[str]:
    """Infer next `horizon` time labels from historical timestamps or strings."""
    parsed = pd.to_datetime(pd.Series(raw_times), errors="coerce")
    if parsed.notna().all() and len(parsed) >= 2:
        diffs = parsed.diff().dropna()
        median_days = float(diffs.dt.total_seconds().median()) / 86400.0
        last_ts = parsed.iloc[-1]
        if 27.0 <= median_days <= 32.0:
            return [
                (last_ts + pd.DateOffset(months=step)).strftime("%Y-%m-%d")
                for step in range(1, horizon + 1)
            ]
        if 85.0 <= median_days <= 95.0:
            return [
                (last_ts + pd.DateOffset(months=3 * step)).strftime("%Y-%m-%d")
                for step in range(1, horizon + 1)
            ]
        if 350.0 <= median_days <= 380.0:
            return [
                (last_ts + pd.DateOffset(years=step)).strftime("%Y-%m-%d")
                for step in range(1, horizon + 1)
            ]
        if 6.0 <= median_days <= 8.0:
            return [
                (last_ts + pd.Timedelta(days=7 * step)).strftime("%Y-%m-%d")
                for step in range(1, horizon + 1)
            ]
        step_delta = diffs.median()
        if pd.notna(step_delta) and step_delta > pd.Timedelta(0):
            return [
                (last_ts + step_delta * step).strftime("%Y-%m-%d")
                for step in range(1, horizon + 1)
            ]
    if parsed.notna().all() and len(parsed) == 1:
        last_ts = parsed.iloc[0]
        return [
            (last_ts + pd.DateOffset(months=step)).strftime("%Y-%m-%d")
            for step in range(1, horizon + 1)
        ]
    return [f"t+{step}" for step in range(1, horizon + 1)]


def _fit_and_predict(values: np.ndarray, horizon: int) -> tuple[np.ndarray, float, str]:
    """Fit ExponentialSmoothing / Holt-Winters with safe linear fallback for short series."""
    n = len(values)
    if n == 1:
        pred = np.full(horizon, float(values[0]), dtype=float)
        sigma = max(abs(float(values[0])) * 0.1, 1e-6)
        return pred, sigma, "naive_constant"

    if n < 4:
        x = np.arange(n, dtype=float)
        slope, intercept = np.polyfit(x, values, deg=1)
        fitted = slope * x + intercept
        residuals = values - fitted
        dof = max(1, n - 2)
        sigma = float(np.sqrt(np.sum(residuals**2) / dof))
        if sigma == 0.0:
            sigma = max(float(np.std(values)) * 0.1, abs(float(values[-1])) * 0.05, 1e-6)
        future_x = np.arange(n, n + horizon, dtype=float)
        pred = slope * future_x + intercept
        return pred, sigma, "linear_fallback"

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        # Try seasonal Holt-Winters if >= 24 observations (2 full annual monthly cycles)
        if n >= 24:
            try:
                hw = ExponentialSmoothing(
                    values,
                    trend="add",
                    seasonal="add",
                    seasonal_periods=12,
                    initialization_method="estimated",
                ).fit(optimized=True)
                pred = np.asarray(hw.forecast(horizon), dtype=float)
                if np.all(np.isfinite(pred)):
                    residuals = values - np.asarray(hw.fittedvalues, dtype=float)
                    sigma = float(np.std(residuals, ddof=1)) if n > 1 else 0.0
                    return pred, sigma, "holt_winters_seasonal"
            except Exception:
                pass

        # Holt's linear exponential smoothing (additive trend)
        try:
            ets = ExponentialSmoothing(
                values,
                trend="add",
                damped_trend=n >= 6,
                seasonal=None,
                initialization_method="estimated",
            ).fit(optimized=True)
            pred = np.asarray(ets.forecast(horizon), dtype=float)
            if np.all(np.isfinite(pred)):
                residuals = values - np.asarray(ets.fittedvalues, dtype=float)
                sigma = float(np.std(residuals, ddof=1)) if n > 1 else 0.0
                return pred, sigma, "exponential_smoothing_holt"
        except Exception:
            pass

        # Simple exponential smoothing fallback
        try:
            ses = SimpleExpSmoothing(values, initialization_method="estimated").fit(optimized=True)
            pred = np.asarray(ses.forecast(horizon), dtype=float)
            if np.all(np.isfinite(pred)):
                residuals = values - np.asarray(ses.fittedvalues, dtype=float)
                sigma = float(np.std(residuals, ddof=1)) if n > 1 else 0.0
                return pred, sigma, "simple_exponential_smoothing"
        except Exception:
            pass

    # Final deterministic linear fallback
    x = np.arange(n, dtype=float)
    slope, intercept = np.polyfit(x, values, deg=1)
    fitted = slope * x + intercept
    residuals = values - fitted
    sigma = float(np.sqrt(np.sum(residuals**2) / max(1, n - 2)))
    future_x = np.arange(n, n + horizon, dtype=float)
    return slope * future_x + intercept, sigma, "linear_fallback"


def forecast_dataframe(
    df: pd.DataFrame,
    time_col: str,
    value_col: str,
    horizon: int = 3,
    *,
    dataset_id: str | None = None,
) -> dict[str, Any]:
    """Forecast a numeric series from a DataFrame and return point forecasts with 95% CI."""
    if horizon < 1 or horizon > 24:
        raise ValueError("Forecast horizon must be between 1 and 24")
    if time_col not in df.columns or value_col not in df.columns:
        raise ValueError(
            f"Columns '{time_col}' / '{value_col}' not found in dataset. "
            f"Available: {list(df.columns)}"
        )

    work = df[[time_col, value_col]].copy()
    work[value_col] = pd.to_numeric(work[value_col], errors="coerce")
    work = work.dropna(subset=[time_col, value_col])
    if work.empty:
        raise ValueError("No valid non-null observations available for forecasting")

    parsed_ts = pd.to_datetime(work[time_col], errors="coerce")
    if parsed_ts.notna().all():
        work = work.assign(_sort_key=parsed_ts).sort_values("_sort_key").drop(columns=["_sort_key"])
    else:
        work = work.sort_values(time_col)

    raw_times = work[time_col].tolist()
    values = work[value_col].astype(float).to_numpy()
    preds, sigma, method = _fit_and_predict(values, horizon)
    future_labels = _infer_future_labels(raw_times, horizon)

    if not math.isfinite(sigma) or sigma < 0:
        sigma = 0.0

    forecast_rows: list[dict[str, Any]] = []
    for step_idx, (label, yhat) in enumerate(zip(future_labels, preds.tolist(), strict=False), 1):
        half_width = Z_95 * sigma * math.sqrt(step_idx)
        forecast_rows.append(
            {
                "time": label,
                "predicted": round(float(yhat), 4),
                "lower_95": round(float(yhat - half_width), 4),
                "upper_95": round(float(yhat + half_width), 4),
            }
        )

    history_rows = [
        {
            "time": str(t.isoformat() if hasattr(t, "isoformat") else t),
            "value": round(float(v), 4),
        }
        for t, v in zip(raw_times, values.tolist(), strict=False)
    ]

    return {
        "dataset_id": dataset_id,
        "time_col": time_col,
        "value_col": value_col,
        "horizon": horizon,
        "method": method,
        "history_count": len(history_rows),
        "residual_std": round(sigma, 4),
        "history": history_rows,
        "forecast": forecast_rows,
    }


def forecast_series(
    dataset_id: str,
    time_col: str,
    value_col: str,
    horizon: int = 3,
    *,
    owner_id: int | None = None,
) -> dict[str, Any]:
    """Load dataset Parquet and compute ExponentialSmoothing/Holt-Winters forecast + 95% CI."""
    df = _load_dataset_df(dataset_id, owner_id=owner_id)
    return forecast_dataframe(
        df,
        time_col=time_col,
        value_col=value_col,
        horizon=horizon,
        dataset_id=dataset_id,
    )
