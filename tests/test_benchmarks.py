"""Benchmark records from Epoch AI: who counts as open, what counts as a record,
how a record line is drawn, and how far open weights trail. No network.

The claims these charts make are "the best open model is N points / M months
behind". Each test pins one way that sentence could come out wrong.
"""
from __future__ import annotations

import io
import zipfile

import pandas as pd
import pytest

from gutter_macro import build as B
from gutter_macro.sources import epoch

SCORE = epoch.SCORE


def meta(rows):
    """rows: [(model_version, accessibility, display_name)]"""
    return pd.DataFrame(
        [{"model_version": m, "model_group": d, "date": None, "display_name": d,
          "organization": "x", "country": "x", "accessibility": a,
          "training_compute_flop": None} for m, a, d in rows]
    )


def runs(rows):
    """rows: [(model_version, release_date, score)]"""
    return pd.DataFrame(
        [{"Model version": m, "mean_score": s, SCORE: s, "Release date": d} for m, d, s in rows]
    )


def sc(rows, group="closed"):
    """A scores frame for one group: rows [(date, score, name)]."""
    return pd.DataFrame({
        "date": pd.to_datetime([r[0] for r in rows]),
        "model": [r[2] for r in rows],
        "name": [r[2] for r in rows],
        "score": [r[1] for r in rows],
        "group": group,
    })


# ------------------------------------------------------------ classification


@pytest.mark.parametrize("value,group", [
    ("Open weights (unrestricted)", "open"),
    ("Open weights (restricted use)", "open"),
    ("Open weights (non-commercial)", "open"),
    ("API access", "closed"),
    ("Hosted access (no API)", "closed"),
    ("Limited access", "closed"),
    ("Unreleased", None),       # nobody can use it, so it sets no record
    (None, None),
    (float("nan"), None),
    ("", None),
])
def test_accessibility_groups(value, group):
    assert epoch.accessibility_group(value) == group


def test_scores_join_labels_and_names():
    m = meta([("a-1", "API access", "Model A"), ("b-1", "Open weights (unrestricted)", "Model B")])
    s = epoch.scores(runs([("a-1", "2026-01-01", 0.5), ("b-1", "2026-02-01", 0.4)]), m)
    assert dict(zip(s.name, s.group)) == {"Model A": "closed", "Model B": "open"}


def test_scores_drop_unlabelled_and_unreleased_runs():
    m = meta([("a", "API access", "A"), ("u", "Unreleased", "U")])
    s = epoch.scores(runs([("a", "2026-01-01", 0.5), ("u", "2026-01-01", 0.9),
                           ("nobody-knows", "2026-01-01", 0.99)]), m)
    assert s.model.tolist() == ["a"]


def test_scores_fall_back_to_the_slug_without_a_display_name():
    m = meta([("a-slug", "API access", None)])
    m["model_group"] = None
    s = epoch.scores(runs([("a-slug", "2026-01-01", 0.5)]), m)
    assert s.name.tolist() == ["a-slug"]


def test_scores_drop_runs_without_a_date_or_score():
    m = meta([("a", "API access", "A")])
    s = epoch.scores(runs([("a", None, 0.5), ("a", "2026-01-01", None)]), m)
    assert s.empty


# ------------------------------------------------------------------- records


def test_records_are_strictly_new_bests():
    recs = epoch.records(sc([("2025-01-01", 0.3, "a"), ("2025-02-01", 0.2, "b"),
                             ("2025-03-01", 0.3, "c"), ("2025-04-01", 0.5, "d")]))
    assert recs.name.tolist() == ["a", "d"]   # c only ties a, b is worse


def test_same_day_releases_credit_the_better_model():
    recs = epoch.records(sc([("2025-08-07", 0.37, "gpt-low"), ("2025-08-07", 0.55, "gpt-high")]))
    assert recs.name.tolist() == ["gpt-high"]


def test_records_of_nothing_is_empty():
    assert epoch.records(sc([])).empty


# --------------------------------------------------------------- step points


def test_step_points_hold_level_until_the_next_record():
    recs = epoch.records(sc([("2025-01-01", 0.30, "a"), ("2025-06-01", 0.50, "b")]))
    pts = epoch.step_points(recs, pd.Timestamp("2025-06-01"))
    assert pts == [["2025-01-01", 30.0, "a"], ["2025-06-01", 30.0, "a"], ["2025-06-01", 50.0, "b"]]


def test_step_points_run_on_to_the_end_date():
    """A record still standing at the newest release should read as standing, not
    as a line that stopped."""
    recs = epoch.records(sc([("2025-01-01", 0.30, "a")]))
    pts = epoch.step_points(recs, pd.Timestamp("2025-09-01"))
    assert pts[-1] == ["2025-09-01", 30.0, "a"]


def test_step_points_are_percentages():
    recs = epoch.records(sc([("2025-01-01", 0.9509, "a")]))
    assert epoch.step_points(recs, pd.Timestamp("2025-01-01"))[0][1] == 95.09


# ----------------------------------------------------------------------- lag


def test_lag_is_from_closed_first_reaching_the_open_record():
    closed = epoch.records(sc([("2025-01-01", 0.50, "c1"), ("2025-07-01", 0.80, "c2")]))
    open_ = epoch.records(sc([("2025-10-01", 0.70, "o1")], "open"))
    # c2 is the first closed score >= 70: Jul 1 -> Oct 1 is 92 days.
    assert epoch.lag_months(closed, open_) == round(92 / 30.44, 1)


def test_no_lag_when_open_weights_lead():
    closed = epoch.records(sc([("2025-01-01", 0.50, "c1")]))
    open_ = epoch.records(sc([("2025-02-01", 0.60, "o1")], "open"))
    assert epoch.lag_months(closed, open_) is None


def test_lag_is_zero_when_open_got_there_first_or_same_day():
    closed = epoch.records(sc([("2025-03-01", 0.70, "c1")]))
    open_ = epoch.records(sc([("2025-03-01", 0.70, "o1")], "open"))
    assert epoch.lag_months(closed, open_) == 0.0


def test_lag_with_a_missing_group_is_none():
    assert epoch.lag_months(epoch.records(sc([("2025-01-01", 0.5, "c")])), sc([])) is None


# -------------------------------------------------------------------- blocks


def files_for(rows_by_file, meta_rows):
    out = {"model_metadata.csv": meta(meta_rows)}
    out.update({f: runs(r) for f, r in rows_by_file.items()})
    return out


META = [("c1", "API access", "Closed One"), ("c2", "API access", "Closed Two"),
        ("o1", "Open weights (unrestricted)", "Open One")]


def test_block_reports_leaders_gap_and_lag():
    fm = [("c1", "2025-01-01", 0.50), ("c2", "2025-07-01", 0.90), ("o1", "2025-10-01", 0.70)]
    blocks, status = B.benchmark_blocks(files_for({"frontiermath_tiers_1_3_v2.csv": fm}, META))
    [b] = [x for x in blocks if x["key"] == "frontiermath"]
    assert b["closed"]["leader"] == "Closed Two" and b["closed"]["best"] == 90.0
    assert b["open"]["leader"] == "Open One" and b["open"]["best"] == 70.0
    assert b["gap_points"] == 20.0
    assert b["open_lag_months"] == round(92 / 30.44, 1)
    assert b["latest_release"] == "2025-10-01"
    assert status["bench_frontiermath"] == "ok"


def test_block_lines_both_end_at_the_newest_release():
    fm = [("c2", "2025-07-01", 0.90), ("o1", "2025-10-01", 0.70)]
    [b] = B.benchmark_blocks(files_for({"frontiermath_tiers_1_3_v2.csv": fm}, META))[0]
    assert b["closed"]["points"][-1][0] == b["open"]["points"][-1][0] == "2025-10-01"


def test_block_carries_the_ceiling_and_the_note():
    fm = [("c1", "2025-01-01", 0.50)]
    [b] = B.benchmark_blocks(files_for({"frontiermath_tiers_1_3_v2.csv": fm}, META))[0]
    assert b["ceiling"] == 95.0
    assert "95%" in b["note"]


def test_block_with_one_group_has_no_gap():
    fm = [("c1", "2025-01-01", 0.50)]
    [b] = B.benchmark_blocks(files_for({"frontiermath_tiers_1_3_v2.csv": fm}, META))[0]
    assert b["open"]["points"] == [] and b["gap_points"] is None


def test_a_benchmark_missing_from_the_download_is_reported_not_fatal():
    fm = [("c1", "2025-01-01", 0.50)]
    blocks, status = B.benchmark_blocks(files_for({"frontiermath_tiers_1_3_v2.csv": fm}, META))
    assert [b["key"] for b in blocks] == ["frontiermath"]
    assert "not in Epoch's download" in status["bench_mirrorcode"]


def test_every_charted_benchmark_has_a_domain_the_page_renders():
    assert {b.domain for b in epoch.BENCHMARKS} == {"math", "coding"}


def test_benchmarks_reach_the_payload():
    assert B.assemble({}, benchmarks=[{"key": "x"}])["benchmarks"] == [{"key": "x"}]
    assert B.assemble({})["benchmarks"] == []


# --------------------------------------------------------------------- fetch


class Resp:
    def __init__(self, content, status=200):
        self.content, self.status_code = content, status


class Sess:
    def __init__(self, resp):
        self.resp = resp

    def get(self, *a, **k):
        return self.resp


def zipped(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buf.getvalue()


def test_fetch_reads_the_charted_files_from_the_zip():
    content = zipped({"model_metadata.csv": "model_version,accessibility\na,API access\n",
                      "mirrorcode.csv": f"Model version,{SCORE},Release date\na,0.5,2026-01-01\n",
                      "unrelated.csv": "x\n1\n"})
    got = epoch.fetch(Sess(Resp(content)))
    assert set(got) == {"model_metadata.csv", "mirrorcode.csv"}


def test_fetch_rejects_a_download_without_model_metadata():
    with pytest.raises(epoch.EpochError, match="model_metadata"):
        epoch.fetch(Sess(Resp(zipped({"mirrorcode.csv": "x\n"}))))


def test_fetch_rejects_a_non_zip():
    with pytest.raises(epoch.EpochError, match="not a zip"):
        epoch.fetch(Sess(Resp(b"<html>maintenance</html>")))


def test_fetch_raises_on_http_error_epoch():
    with pytest.raises(epoch.EpochError, match="503"):
        epoch.fetch(Sess(Resp(b"", status=503)))
