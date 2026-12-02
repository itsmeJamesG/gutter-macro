"""H100 rental rate from the Computable GPU Index. No API key.

    https://api.getcomputable.com/v1/index/H100/history

The index publishes one blended H100 SXM rate every 15 minutes, in USD per GPU-hour,
built from the cloud providers it samples (17 sources, 12 passing its filters, when
this module was written). History is cursor-paginated newest-first and reached back
to 2026-09-01 on 2026-11-30 — about 8,600 readings, 18 pages of 500.

Things learned from the live API, not the docs:

- It returns HTTP 403 to Python's default urllib User-Agent; a named one works.
- Readings carry a `status`. Most are "ok"; some are "no_print" (the index declined
  to publish a value). Only "ok" readings are used.
- `methodology_id` has changed during the history (calc_v8 -> v10 -> v16). The daily
  frame keeps the last methodology of each day so a step at a change is explainable.
- Licence: CC BY-NC 4.0, attribution "Computable GPU Index by Computable".
"""
from __future__ import annotations

import pandas as pd
import requests

API = "https://api.getcomputable.com/v1/index/{sku}/history"
PAGE_SIZE = 500
# 18 pages covered the full history at the time of writing; the cap only guards
# against a cursor that never terminates.
MAX_PAGES = 120

_session = requests.Session()
_session.headers.update({"User-Agent": "gutter-macro/0.1.0"})


class ComputableError(RuntimeError):
    pass


def fetch_raw(
    sku: str = "H100",
    since: pd.Timestamp | None = None,
    session: requests.Session | None = None,
    max_pages: int = MAX_PAGES,
) -> pd.DataFrame:
    """Every 15-minute reading as [observed_at (UTC, tz-naive), value, status, methodology].

    With `since`, paging stops once a page reaches readings older than it — a daily
    run that already holds the history needs one or two pages, not eighteen.
    """
    sess = session or _session
    rows: list[dict] = []
    cursor: str | None = None
    for _ in range(max_pages):
        params: dict[str, str | int] = {"limit": PAGE_SIZE}
        if cursor:
            params["cursor"] = cursor
        r = sess.get(API.format(sku=sku), params=params, timeout=45)
        if r.status_code != 200:
            raise ComputableError(f"Computable returned HTTP {r.status_code} for {sku}")
        body = r.json()
        if "error" in body:
            raise ComputableError(f"Computable refused the request: {body['error']}")
        data = body.get("data") or {}
        values = data.get("values") or []
        rows.extend(
            {
                "observed_at": v.get("observed_at"),
                "value": v.get("value_usd_gpu_hr"),
                "status": v.get("status"),
                "methodology": v.get("methodology_id"),
            }
            for v in values
        )
        cursor = data.get("next_cursor")
        if not cursor or not values:
            break
        if since is not None and _to_naive_utc(values[-1].get("observed_at")) < since:
            break
    return _frame(rows)


def daily(raw: pd.DataFrame, today: pd.Timestamp, truncated_start: bool = False) -> pd.DataFrame:
    """Average the 15-minute readings into one value per UTC day.

    Returns [date, value, n_obs, methodology]. `today` and anything after it is
    dropped: a run at 14:00 UTC holds just over half of today's readings, and a mean
    of that half day would be redrawn tomorrow as a different number.

    `truncated_start` drops the oldest day too. Pass it when the fetch stopped at a
    `since` cutoff: paging ends mid-day, so that day holds only its later readings,
    and merging it would overwrite a complete recorded day with a partial mean.
    """
    if raw.empty:
        return pd.DataFrame(columns=["date", "value", "n_obs", "methodology"])
    ok = raw[(raw.status == "ok") & raw.value.notna()].copy()
    ok["date"] = ok.observed_at.dt.normalize()
    ok = ok[ok.date < pd.Timestamp(today).normalize()]
    if truncated_start and not ok.empty:
        ok = ok[ok.date > raw.observed_at.min().normalize()]
    if ok.empty:
        return pd.DataFrame(columns=["date", "value", "n_obs", "methodology"])
    ok = ok.sort_values("observed_at")
    out = ok.groupby("date").agg(
        value=("value", "mean"),
        n_obs=("value", "size"),
        methodology=("methodology", "last"),
    )
    return out.reset_index()


def _frame(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=["observed_at", "value", "status", "methodology"])
    df["observed_at"] = df.observed_at.map(_to_naive_utc)
    df["observed_at"] = pd.to_datetime(df.observed_at)
    df["value"] = pd.to_numeric(df.value, errors="coerce")
    # Pages can overlap if a reading lands between two requests.
    df = df.drop_duplicates("observed_at", keep="first")
    return df.sort_values("observed_at").reset_index(drop=True)


def _to_naive_utc(stamp: str | None) -> pd.Timestamp:
    ts = pd.Timestamp(stamp)
    return ts.tz_convert("UTC").tz_localize(None) if ts.tzinfo else ts
