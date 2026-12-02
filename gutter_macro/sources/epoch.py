"""Math and coding benchmark scores from Epoch AI's benchmarking hub. No key.

    https://epoch.ai/data/benchmark_data.zip      (~2.4 MB, updated by Epoch)

One CSV per benchmark, one row per model run, plus `model_metadata.csv`, whose
`accessibility` field says whether a model's weights are open. Epoch keeps the full
history, so unlike the price panels nothing here needs recording.

Choices made from the data as it stood on 2026-11-30:

- Models are split into **closed** (API, hosted or limited access) and **open
  weights** (any "Open weights (...)" licence). "Unreleased" models and runs with
  no accessibility label are left out: neither is something a buyer can use.
- The score is "Best score (across scorers)", present in every file charted here.
- The line is the **record to date** in each group: a model only moves it by
  beating every earlier model in its group. Plotted at the model's release date.
- Licence CC BY 4.0: "Epoch AI, 'Capabilities & benchmarking', epoch.ai/benchmarks".
"""
from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass

import pandas as pd
import requests

ZIP_URL = "https://epoch.ai/data/benchmark_data.zip"
SCORE = "Best score (across scorers)"

_session = requests.Session()
_session.headers.update({"User-Agent": "gutter-macro/0.1.0"})


@dataclass(frozen=True)
class Benchmark:
    key: str
    file: str
    label: str
    domain: str          # "math" | "coding"
    ceiling: float       # Epoch's stated score ceiling; 1.0 unless it says otherwise
    note: str


BENCHMARKS: list[Benchmark] = [
    Benchmark(
        "frontiermath", "frontiermath_tiers_1_3_v2.csv", "FrontierMath, tiers 1-3", "math", 0.95,
        "Research-level maths problems, private set, run by Epoch. Epoch puts the "
        "achievable ceiling at 95% (some problems are flawed), so a score at 95% is "
        "saturated, not 5 points short.",
    ),
    Benchmark(
        "otis_aime", "otis_mock_aime_2024_2025.csv", "OTIS Mock AIME 2024-25", "math", 1.0,
        "Competition maths at olympiad-qualifier level, run by Epoch. The longest "
        "open-weights history of the four, and saturated at the top: both groups "
        "have scored 100%.",
    ),
    Benchmark(
        "swe_bench_verified", "swe_bench_verified.csv", "SWE-bench Verified", "coding", 1.0,
        "Fixing real GitHub issues in Python repositories, run by Epoch. Epoch "
        "stopped running it in June 2026 and no longer lists it among its active "
        "benchmarks, so the lines end there.",
    ),
    Benchmark(
        "mirrorcode", "mirrorcode.csv", "MirrorCode", "coding", 1.0,
        "Long agentic coding tasks, run by Epoch since 2026. Few open-weights models "
        "have been run on it, so that line has only a handful of steps.",
    ),
]


class EpochError(RuntimeError):
    pass


def fetch(session: requests.Session | None = None) -> dict[str, pd.DataFrame]:
    """Every charted benchmark's CSV plus model_metadata, keyed by file name."""
    sess = session or _session
    r = sess.get(ZIP_URL, timeout=90)
    if r.status_code != 200:
        raise EpochError(f"Epoch returned HTTP {r.status_code}")
    try:
        z = zipfile.ZipFile(io.BytesIO(r.content))
    except zipfile.BadZipFile as exc:
        raise EpochError("Epoch's benchmark download is not a zip file") from exc
    names = set(z.namelist())
    wanted = ["model_metadata.csv", *(b.file for b in BENCHMARKS)]
    out = {}
    for name in wanted:
        if name in names:
            out[name] = pd.read_csv(z.open(name))
    if "model_metadata.csv" not in out:
        raise EpochError("Epoch's download has no model_metadata.csv")
    return out


def accessibility_group(value) -> str | None:
    """'closed', 'open', or None for runs that are neither usable nor labelled."""
    if not isinstance(value, str) or not value.strip():
        return None
    if value.startswith("Open weights"):
        return "open"
    if value == "Unreleased":
        return None
    return "closed"


def scores(runs: pd.DataFrame, meta: pd.DataFrame) -> pd.DataFrame:
    """[date, model, name, score, group] for every run with a usable label."""
    m = meta.dropna(subset=["model_version"]).drop_duplicates("model_version")
    m = m.set_index("model_version")
    out = pd.DataFrame({
        "date": pd.to_datetime(runs["Release date"], errors="coerce"),
        "model": runs["Model version"],
        "score": pd.to_numeric(runs[SCORE], errors="coerce"),
    })
    out["group"] = out.model.map(m.accessibility).map(accessibility_group)
    names = m.display_name.fillna(m.model_group) if "display_name" in m else m.model_group
    out["name"] = out.model.map(names).fillna(out.model)
    out = out.dropna(subset=["date", "score", "group"])
    return out.sort_values(["date", "score"], ascending=[True, False]).reset_index(drop=True)


def records(group_scores: pd.DataFrame) -> pd.DataFrame:
    """The runs that set a new best when they were released, oldest first.

    A run on the same release date as a better one is not a record: on that date
    the better one already holds it."""
    if group_scores.empty:
        return group_scores
    g = group_scores.sort_values(["date", "score"], ascending=[True, False])
    best_before = g.score.cummax().shift(fill_value=float("-inf"))
    return g[g.score > best_before].reset_index(drop=True)


def step_points(recs: pd.DataFrame, end: pd.Timestamp) -> list[list]:
    """A record line as drawable points: each record holds level until the next
    one, so a new record adds a point at the old level on its date before rising.
    The line runs on to `end` at its last level. Each point is [iso, pct, name]."""
    pts: list[list] = []
    for r in recs.itertuples():
        d = r.date.date().isoformat()
        pct = round(float(r.score) * 100, 2)
        if pts:
            pts.append([d, pts[-1][1], pts[-1][2]])
        pts.append([d, pct, r.name])
    if pts and pd.Timestamp(end) > recs.date.iloc[-1]:
        pts.append([pd.Timestamp(end).date().isoformat(), pts[-1][1], pts[-1][2]])
    return pts


def lag_months(closed: pd.DataFrame, open_: pd.DataFrame) -> float | None:
    """How far open weights trail: from the date a closed model first reached the
    open record's score, to the date the open record was set. None when open
    weights lead, or there is nothing to compare."""
    if closed.empty or open_.empty:
        return None
    best_open = open_.iloc[-1]
    reached = closed[closed.score >= best_open.score]
    if reached.empty:
        return None
    days = (best_open.date - reached.date.iloc[0]).days
    return round(days / 30.44, 1) if days > 0 else 0.0
