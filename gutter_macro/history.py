"""The dashboard's own accumulated history, for sources that only serve recent data.

Every other source can re-serve its full history on demand, so the build keeps no
state. The H100 index (about three months deep) and OpenRouter (today's prices
only) cannot, so the build records what it sees here and charts from the record.

In production this directory is a checkout of the repository's `data` branch,
committed back by the workflow after each successful build. Locally it defaults to
./history beside the package, and is gitignored on main.

Files, all plain CSV so a diff of the `data` branch reads as a price log:

    h100_daily.csv              date, value, n_obs, methodology
    h100_getdeploying_weekly.csv  date, series, value, provider_count
    token_index_daily.csv       date, median_input, median_output, p90_output, n_models
    openrouter_price_log.csv    date, model_id, input_usd_per_m, output_usd_per_m, removed
                                one row whenever a model appears, changes price, or
                                is delisted; unchanged days write nothing.

Every write is idempotent per date: re-running the build on the same day (a push
to main after the scheduled run, say) replaces that day's values rather than
appending a duplicate.
"""
from __future__ import annotations

import os
from pathlib import Path

import pandas as pd

HISTORY_DIR = Path(
    os.environ.get("MACRO_HISTORY_DIR", Path(__file__).resolve().parent.parent / "history")
)

H100_FILE = "h100_daily.csv"
H100_WEEKLY_FILE = "h100_getdeploying_weekly.csv"
TOKEN_INDEX_FILE = "token_index_daily.csv"
PRICE_LOG_FILE = "openrouter_price_log.csv"

TOLERANCE = 1e-6  # $/M tokens

PRICE_LOG_COLUMNS = ["date", "model_id", "input_usd_per_m", "output_usd_per_m", "removed"]


# ------------------------------------------------------------------- pure


def merge_daily(
    stored: pd.DataFrame, fresh: pd.DataFrame, keys: tuple[str, ...] = ("date",)
) -> pd.DataFrame:
    """Union two per-date frames. Where both have a date, `fresh` wins: upstream may
    restate a day, and a same-day re-run should replace, not duplicate. Dates only
    in `stored` are kept — that is the point of keeping history at all, since the
    upstream window rolls forward and drops its oldest days.

    `keys` names the columns that identify a row — ("date", "series") for a long
    frame holding several series."""
    keys = list(keys)
    if stored is None or stored.empty:
        out = fresh.copy()
    elif fresh is None or fresh.empty:
        out = stored.copy()
    else:
        fresh_ids = pd.MultiIndex.from_frame(fresh[keys])
        keep = stored[~pd.MultiIndex.from_frame(stored[keys]).isin(fresh_ids)]
        out = pd.concat([keep, fresh], ignore_index=True)
    return out.sort_values(keys[::-1]).reset_index(drop=True)


def latest_prices(log: pd.DataFrame) -> pd.DataFrame:
    """Each model's current state from the change log: its last row, minus the
    models whose last row says they were delisted."""
    if log is None or log.empty:
        return pd.DataFrame(columns=PRICE_LOG_COLUMNS)
    last = log.sort_values("date", kind="stable").groupby("model_id", as_index=False).tail(1)
    return last[~last.removed.astype(bool)].reset_index(drop=True)


def price_changes(log: pd.DataFrame, table: pd.DataFrame, date: pd.Timestamp) -> pd.DataFrame:
    """Rows to append to the price log for a snapshot taken on `date`.

    A row is written for a model that is new, re-listed, or priced differently from
    its last logged state, and a `removed` row for a model that was listed and no
    longer is. Prices are compared to 1e-6 $/M — the precision price_table rounds
    to — so a value that went through a CSV round trip never logs a phantom change.
    """
    date = pd.Timestamp(date).normalize()
    current = latest_prices(log).set_index("model_id")
    rows = []
    for r in table.itertuples():
        prev = current.loc[r.model_id] if r.model_id in current.index else None
        if (
            prev is None
            or abs(float(prev.input_usd_per_m) - r.input_usd_per_m) > TOLERANCE
            or abs(float(prev.output_usd_per_m) - r.output_usd_per_m) > TOLERANCE
        ):
            rows.append(
                {"date": date, "model_id": r.model_id, "input_usd_per_m": r.input_usd_per_m,
                 "output_usd_per_m": r.output_usd_per_m, "removed": False}
            )
    listed = set(table.model_id)
    for model_id in current.index:
        if model_id not in listed:
            rows.append(
                {"date": date, "model_id": model_id, "input_usd_per_m": float("nan"),
                 "output_usd_per_m": float("nan"), "removed": True}
            )
    return pd.DataFrame(rows, columns=PRICE_LOG_COLUMNS)


def append_log(log: pd.DataFrame, changes: pd.DataFrame) -> pd.DataFrame:
    if changes.empty:
        return log if log is not None else pd.DataFrame(columns=PRICE_LOG_COLUMNS)
    if log is None or log.empty:
        return changes.reset_index(drop=True)
    return pd.concat([log, changes], ignore_index=True)


# --------------------------------------------------------------------- IO


def read(directory: Path, name: str) -> pd.DataFrame:
    path = directory / name
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_csv(path, parse_dates=["date"])
    if "removed" in df.columns:
        df["removed"] = df.removed.astype(str).str.lower().eq("true")
    return df


def write(directory: Path, name: str, frame: pd.DataFrame) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    out = frame.copy()
    out["date"] = pd.to_datetime(out.date).dt.strftime("%Y-%m-%d")
    out.to_csv(path, index=False, float_format="%.10g")
    return path
