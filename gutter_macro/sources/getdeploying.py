"""H100 rental prices by billing type, from GetDeploying's open dataset. No key.

    https://getdeploying.com/dataset/gpu-prices/nvidia-h100.csv

One row per week (dated the Monday) per billing type, priced in USD per GPU-hour
across the cloud providers GetDeploying tracks (34-47 with a priced H100 on-demand
listing in the year to 2026-11-30). The free file is a trailing 53 weeks; longer
history is behind their paid API, so the dashboard records each week it sees
(gutter_macro.history) to keep the record growing past a year.

From the dataset's own documentation:

- `provider_median_price` is the median of each provider's own median, "so every
  provider counts once". Used here rather than the median over all listings, which
  lets one provider with forty listings outvote ten providers with one each.
- Weeks before 30 July 2026 hold a single capture, taken on the Monday; later weeks
  are the median of daily captures. No smoothing or interpolation.
- The latest week may be partial and can change until it ends.
- Licence CC BY 4.0 — "GetDeploying, GPU rental price history".

Only on-demand and 12-month reserved are charted. In the year to 2026-11-30 spot had
4-12 providers a week and the other reservation terms 1-10, too thin to read as a
market price.
"""
from __future__ import annotations

import io

import pandas as pd
import requests

H100_CSV = "https://getdeploying.com/dataset/gpu-prices/nvidia-h100.csv"

_session = requests.Session()
_session.headers.update({"User-Agent": "gutter-macro/0.1.0"})

REQUIRED = {"date", "billing_type", "reservation_months", "provider_median_price", "provider_count"}


class GetDeployingError(RuntimeError):
    pass


def fetch_h100(session: requests.Session | None = None) -> pd.DataFrame:
    sess = session or _session
    r = sess.get(H100_CSV, timeout=45)
    if r.status_code != 200:
        raise GetDeployingError(f"GetDeploying returned HTTP {r.status_code}")
    df = pd.read_csv(io.StringIO(r.text))
    missing = REQUIRED - set(df.columns)
    if missing:
        raise GetDeployingError(f"GetDeploying file is missing columns {sorted(missing)}")
    df["date"] = pd.to_datetime(df.date)
    return df


def series_key(billing_type: str, reservation_months: float | None) -> str:
    """The registry's source_id for a billing type: ON_DEMAND, RESERVATION_12."""
    if pd.isna(reservation_months):
        return billing_type
    return f"{billing_type}_{int(reservation_months)}"


def weekly(raw: pd.DataFrame, keys: set[str]) -> pd.DataFrame:
    """Long frame [date, series, value, provider_count] for the requested series.

    Rows with no provider price are dropped, not zero-filled: a week nobody listed
    is missing, not free.
    """
    if raw.empty:
        return pd.DataFrame(columns=["date", "series", "value", "provider_count"])
    df = raw.copy()
    df["series"] = [series_key(b, m) for b, m in zip(df.billing_type, df.reservation_months)]
    df = df[df.series.isin(keys)].dropna(subset=["provider_median_price"])
    out = df.rename(columns={"provider_median_price": "value"})[
        ["date", "series", "value", "provider_count"]
    ]
    return out.sort_values(["series", "date"]).reset_index(drop=True)
