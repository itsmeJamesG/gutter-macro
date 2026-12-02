"""LLM token prices from OpenRouter's public model list. No API key.

    https://openrouter.ai/api/v1/models

OpenRouter publishes no price history and no index — only today's listed price per
model. History therefore exists only from the day this dashboard started recording
it (see gutter_macro.history). Each model also carries a `created` timestamp, which
gives a long view for free: today's price plotted against the date the model was
listed. Two caveats go with that view and are surfaced on the page:

- `created` is when OpenRouter listed the model, not when it launched.
- The price is today's, not the launch price. A model that has since been cut looks
  cheaper at its listing date than it was, which flattens the apparent decline.

Prices arrive as decimal strings in USD per *token*; they are converted to USD per
million tokens. Entries that are not a priced model are dropped:

- negative prices (-1) mark routers whose price depends on where the request lands
  (openrouter/auto and similar);
- zero output prices are the free tiers (`:free` variants and promotions).
"""
from __future__ import annotations

import pandas as pd
import requests

MODELS_URL = "https://openrouter.ai/api/v1/models"

_session = requests.Session()
_session.headers.update({"User-Agent": "gutter-macro/0.1.0"})

COLUMNS = ["model_id", "name", "created", "input_usd_per_m", "output_usd_per_m"]


class OpenRouterError(RuntimeError):
    pass


def fetch_models(session: requests.Session | None = None) -> list[dict]:
    sess = session or _session
    r = sess.get(MODELS_URL, timeout=45)
    if r.status_code != 200:
        raise OpenRouterError(f"OpenRouter returned HTTP {r.status_code}")
    data = r.json().get("data")
    if not isinstance(data, list) or not data:
        raise OpenRouterError("OpenRouter returned no models")
    return data


def price_table(models: list[dict]) -> pd.DataFrame:
    """Priced models only, as [model_id, name, created, input_usd_per_m, output_usd_per_m]."""
    rows = []
    for m in models:
        pricing = m.get("pricing") or {}
        inp = _per_million(pricing.get("prompt"))
        out = _per_million(pricing.get("completion"))
        if inp is None or out is None or inp < 0 or out <= 0:
            continue
        created = m.get("created")
        rows.append(
            {
                "model_id": m.get("id"),
                "name": m.get("name") or m.get("id"),
                "created": pd.Timestamp(created, unit="s") if created else pd.NaT,
                "input_usd_per_m": inp,
                "output_usd_per_m": out,
            }
        )
    df = pd.DataFrame(rows, columns=COLUMNS)
    return df.drop_duplicates("model_id").sort_values("model_id").reset_index(drop=True)


def summarize(table: pd.DataFrame) -> dict[str, float | int | None]:
    """The day's index values: medians across priced models, plus the 90th
    percentile of output price as a stand-in for the frontier tier."""
    if table.empty:
        return {"median_input": None, "median_output": None, "p90_output": None, "n_models": 0}
    return {
        "median_input": float(table.input_usd_per_m.median()),
        "median_output": float(table.output_usd_per_m.median()),
        "p90_output": float(table.output_usd_per_m.quantile(0.9)),
        "n_models": int(len(table)),
    }


def _per_million(value) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v:  # NaN
        return None
    # Rounded so the stored log and a fresh fetch compare equal after a CSV trip.
    return round(v * 1_000_000, 6)
