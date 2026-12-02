"""H100 rental and token prices: fetch parsing, daily aggregation, the recorded
history, and the build path that ties them together. No network.

These two sources differ from the rest of the dashboard in one way that matters:
upstream does not keep the history, we do. So the tests that matter most are the
ones about the record — that a re-run never duplicates or degrades a day, that a
failed fetch never erases what was recorded, and that the change log only logs
real changes.
"""
from __future__ import annotations

import pandas as pd
import pytest

from gutter_macro import build as B
from gutter_macro import history as H
from gutter_macro.sources import computable, openrouter

TODAY = pd.Timestamp("2026-11-30")


# ======================================================================
# Fakes
# ======================================================================


class FakeResponse:
    def __init__(self, body, status=200):
        self._body = body
        self.status_code = status

    def json(self):
        return self._body


class FakeSession:
    """Serves queued responses and records the params of every request."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(dict(params or {}))
        return self.responses.pop(0)


def reading(stamp, value, status="ok", method="h100_sxm_v1_calc_v16"):
    return {"observed_at": stamp, "value_usd_gpu_hr": value, "status": status,
            "methodology_id": method}


def page(values, cursor=None):
    return FakeResponse({"data": {"sku": "H100", "values": values, "next_cursor": cursor}})


def raw_frame(rows):
    """rows: [(iso, value, status)] -> the frame fetch_raw returns."""
    return computable._frame([
        {"observed_at": t, "value": v, "status": s, "methodology": "m"} for t, v, s in rows
    ])


def model(mid, prompt, completion, created=1_700_000_000, name=None):
    return {"id": mid, "name": name or mid, "created": created,
            "pricing": {"prompt": prompt, "completion": completion}}


# ======================================================================
# Computable: fetch
# ======================================================================


def test_fetch_follows_the_cursor_to_the_end():
    sess = FakeSession([
        page([reading("2026-11-30T11:45:00.000Z", 4.0)], cursor="c1"),
        page([reading("2026-11-30T11:30:00.000Z", 4.1)], cursor=None),
    ])
    df = computable.fetch_raw(session=sess)
    assert len(df) == 2
    assert sess.calls[1]["cursor"] == "c1"
    assert "cursor" not in sess.calls[0]


def test_fetch_returns_utc_naive_oldest_first():
    sess = FakeSession([page([
        reading("2026-11-30T00:15:00.000Z", 4.0),
        reading("2026-11-29T23:45:00.000Z", 3.0),
    ])])
    df = computable.fetch_raw(session=sess)
    assert df.observed_at.dt.tz is None
    assert list(df.observed_at) == [pd.Timestamp("2026-11-29 23:45"), pd.Timestamp("2026-11-30 00:15")]


def test_fetch_stops_paging_once_past_since():
    """With history on disk a daily run should cost a page or two, not eighteen."""
    sess = FakeSession([
        page([reading("2026-11-30T00:00:00Z", 4.0), reading("2026-11-27T00:00:00Z", 4.0)], cursor="c1"),
        page([reading("2026-11-26T00:00:00Z", 4.0)], cursor="c2"),
    ])
    computable.fetch_raw(since=pd.Timestamp("2026-11-28"), session=sess)
    assert len(sess.calls) == 1


def test_fetch_drops_readings_repeated_across_pages():
    sess = FakeSession([
        page([reading("2026-11-30T11:45:00Z", 4.0)], cursor="c1"),
        page([reading("2026-11-30T11:45:00Z", 4.0), reading("2026-11-30T11:30:00Z", 4.1)]),
    ])
    assert len(computable.fetch_raw(session=sess)) == 2


def test_fetch_raises_on_an_error_body():
    """The API answers bad requests with HTTP 200 and an `error` object in the past;
    either way it must not be read as an empty history."""
    sess = FakeSession([FakeResponse({"error": {"code": "invalid_request"}})])
    with pytest.raises(computable.ComputableError, match="invalid_request"):
        computable.fetch_raw(session=sess)


def test_fetch_raises_on_http_error():
    sess = FakeSession([FakeResponse({}, status=403)])
    with pytest.raises(computable.ComputableError, match="403"):
        computable.fetch_raw(session=sess)


def test_fetch_page_cap_stops_a_cursor_that_never_ends():
    sess = FakeSession([page([reading(f"2026-11-{30 - i:02d}T00:00:00Z", 4.0)], cursor="again")
                        for i in range(5)])
    computable.fetch_raw(session=sess, max_pages=3)
    assert len(sess.calls) == 3


# ======================================================================
# Computable: daily aggregation
# ======================================================================


def test_daily_is_the_mean_of_the_days_readings():
    raw = raw_frame([("2026-11-28T00:00Z", 3.0, "ok"), ("2026-11-28T12:00Z", 5.0, "ok")])
    d = computable.daily(raw, TODAY)
    assert d.value.tolist() == [4.0]
    assert d.n_obs.tolist() == [2]


def test_daily_groups_by_utc_day():
    """An offset timestamp must land on its UTC date, not its local one."""
    sess = FakeSession([page([
        reading("2026-11-28T23:30:00-05:00", 9.0),   # 04:30 UTC on the 29th
        reading("2026-11-28T10:00:00Z", 1.0),
    ])])
    d = computable.daily(computable.fetch_raw(session=sess), TODAY)
    assert d.date.dt.strftime("%Y-%m-%d").tolist() == ["2026-11-28", "2026-11-29"]


def test_daily_uses_only_ok_readings():
    raw = raw_frame([
        ("2026-11-28T00:00Z", 4.0, "ok"),
        ("2026-11-28T00:15Z", 99.0, "no_print"),
        ("2026-11-28T00:30Z", None, "ok"),
    ])
    assert computable.daily(raw, TODAY).value.tolist() == [4.0]


def test_daily_leaves_out_today_and_later():
    raw = raw_frame([
        ("2026-11-29T12:00Z", 4.0, "ok"),
        ("2026-11-30T01:00Z", 9.0, "ok"),
    ])
    d = computable.daily(raw, TODAY)
    assert d.date.tolist() == [pd.Timestamp("2026-11-29")]


def test_daily_truncated_start_drops_the_partial_first_day():
    raw = raw_frame([
        ("2026-11-27T22:00Z", 9.0, "ok"),   # only the tail of the 27th was fetched
        ("2026-11-28T00:00Z", 4.0, "ok"),
        ("2026-11-29T00:00Z", 4.0, "ok"),
    ])
    full = computable.daily(raw, TODAY)
    cut = computable.daily(raw, TODAY, truncated_start=True)
    assert len(full) == 3
    assert cut.date.min() == pd.Timestamp("2026-11-28")


def test_daily_of_nothing_is_empty_with_columns():
    d = computable.daily(raw_frame([]), TODAY)
    assert d.empty and list(d.columns) == ["date", "value", "n_obs", "methodology"]


# ======================================================================
# OpenRouter
# ======================================================================


def test_price_table_converts_per_token_to_per_million():
    t = openrouter.price_table([model("a/x", "0.000003", "0.000015")])
    assert t.input_usd_per_m.tolist() == [3.0]
    assert t.output_usd_per_m.tolist() == [15.0]


def test_price_table_rounds_away_float_noise():
    # 0.00000006 * 1e6 is 0.06000000000000001 in floating point.
    t = openrouter.price_table([model("a/x", "0.00000006", "0.00000018")])
    assert t.input_usd_per_m.tolist() == [0.06]


@pytest.mark.parametrize("prompt,completion", [
    ("-1", "-1"),          # dynamic routers: openrouter/auto and friends
    ("0", "0"),            # free tiers
    ("0.000001", "0"),     # free output
    (None, "0.000001"),    # missing
    ("abc", "0.000001"),   # malformed
])
def test_price_table_drops_entries_that_are_not_a_fixed_paid_price(prompt, completion):
    assert openrouter.price_table([model("a/x", prompt, completion)]).empty


def test_price_table_keeps_a_free_input_with_a_paid_output():
    t = openrouter.price_table([model("a/x", "0", "0.000002")])
    assert len(t) == 1


def test_price_table_reads_created_as_utc_timestamp():
    t = openrouter.price_table([model("a/x", "0.000001", "0.000002", created=1685232000)])
    assert t.created.iloc[0] == pd.Timestamp("2023-05-28")


def test_price_table_deduplicates_models():
    t = openrouter.price_table([model("a/x", "0.000001", "0.000002")] * 2)
    assert len(t) == 1


def test_summarize_medians_and_p90():
    t = openrouter.price_table([
        model(f"m/{i}", f"{i / 1e6}", f"{i * 2 / 1e6}") for i in range(1, 11)
    ])
    s = openrouter.summarize(t)
    assert s["median_input"] == pytest.approx(5.5)
    assert s["median_output"] == pytest.approx(11.0)
    assert s["p90_output"] == pytest.approx(18.2)
    assert s["n_models"] == 10


def test_summarize_empty():
    assert openrouter.summarize(openrouter.price_table([]))["n_models"] == 0


def test_fetch_models_raises_on_empty_list():
    with pytest.raises(openrouter.OpenRouterError):
        openrouter.fetch_models(FakeSession([FakeResponse({"data": []})]))


# ======================================================================
# History: daily merge
# ======================================================================


def days(pairs):
    return pd.DataFrame({"date": pd.to_datetime([d for d, _ in pairs]), "value": [v for _, v in pairs]})


def test_merge_keeps_days_upstream_no_longer_serves():
    stored = days([("2026-09-01", 2.0), ("2026-09-02", 2.1)])
    fresh = days([("2026-09-02", 2.2), ("2026-09-03", 2.3)])
    out = H.merge_daily(stored, fresh)
    assert out.value.tolist() == [2.0, 2.2, 2.3]


def test_merge_is_idempotent():
    stored = days([("2026-09-01", 2.0)])
    fresh = days([("2026-09-01", 2.0), ("2026-09-02", 2.1)])
    once = H.merge_daily(stored, fresh)
    assert H.merge_daily(once, fresh).equals(once)


def test_merge_with_nothing_stored_or_nothing_fresh():
    fresh = days([("2026-09-01", 2.0)])
    assert H.merge_daily(pd.DataFrame(), fresh).value.tolist() == [2.0]
    assert H.merge_daily(fresh, pd.DataFrame()).value.tolist() == [2.0]


# ======================================================================
# History: the price change log
# ======================================================================


def table(*rows):
    return pd.DataFrame(rows, columns=["model_id", "input_usd_per_m", "output_usd_per_m"])


def test_first_snapshot_logs_every_model():
    ch = H.price_changes(pd.DataFrame(), table(("a", 1.0, 2.0), ("b", 3.0, 4.0)), TODAY)
    assert ch.model_id.tolist() == ["a", "b"]
    assert not ch.removed.any()


def test_unchanged_prices_log_nothing():
    log = H.price_changes(pd.DataFrame(), table(("a", 1.0, 2.0)), TODAY)
    assert H.price_changes(log, table(("a", 1.0, 2.0)), TODAY + pd.Timedelta(days=1)).empty


def test_a_price_cut_is_logged():
    log = H.price_changes(pd.DataFrame(), table(("a", 1.0, 2.0)), TODAY)
    ch = H.price_changes(log, table(("a", 1.0, 1.5)), TODAY + pd.Timedelta(days=1))
    assert ch.output_usd_per_m.tolist() == [1.5]


def test_a_delisted_model_is_logged_once():
    log = H.price_changes(pd.DataFrame(), table(("a", 1.0, 2.0), ("b", 1.0, 2.0)), TODAY)
    d1 = TODAY + pd.Timedelta(days=1)
    gone = H.price_changes(log, table(("a", 1.0, 2.0)), d1)
    assert gone.model_id.tolist() == ["b"] and gone.removed.all()
    log = H.append_log(log, gone)
    assert H.price_changes(log, table(("a", 1.0, 2.0)), d1 + pd.Timedelta(days=1)).empty


def test_a_relisted_model_is_logged_again():
    log = H.price_changes(pd.DataFrame(), table(("a", 1.0, 2.0)), TODAY)
    log = H.append_log(log, H.price_changes(log, table(), TODAY + pd.Timedelta(days=1)))
    back = H.price_changes(log, table(("a", 1.0, 2.0)), TODAY + pd.Timedelta(days=2))
    assert back.model_id.tolist() == ["a"] and not back.removed.any()


def test_the_log_survives_a_csv_round_trip_without_phantom_changes(tmp_path):
    """The bug this guards: a price stored at reduced precision compared against the
    fresh value at full precision logs a 'change' every single day."""
    t = openrouter.price_table([model("a/x", "0.0000001234567", "0.0000009876543")])
    t = t[["model_id", "input_usd_per_m", "output_usd_per_m"]]
    H.write(tmp_path, H.PRICE_LOG_FILE, H.price_changes(pd.DataFrame(), t, TODAY))
    log = H.read(tmp_path, H.PRICE_LOG_FILE)
    assert H.price_changes(log, t, TODAY + pd.Timedelta(days=1)).empty


def test_removed_flag_round_trips_as_bool(tmp_path):
    log = H.price_changes(pd.DataFrame(), table(("a", 1.0, 2.0)), TODAY)
    log = H.append_log(log, H.price_changes(log, table(), TODAY + pd.Timedelta(days=1)))
    H.write(tmp_path, H.PRICE_LOG_FILE, log)
    back = H.read(tmp_path, H.PRICE_LOG_FILE)
    assert back.removed.tolist() == [False, True]
    assert H.latest_prices(back).empty


# ======================================================================
# Listing-date cohort
# ======================================================================


def cohort_table(rows):
    """rows: [(model_id, created_iso, output)]"""
    return pd.DataFrame({
        "model_id": [r[0] for r in rows],
        "created": pd.to_datetime([r[1] for r in rows]),
        "input_usd_per_m": 1.0,
        "output_usd_per_m": [r[2] for r in rows],
    })


def test_cohort_medians_are_date_ordered():
    rows = [(f"b{i}", "2025-05-01", 2.0) for i in range(3)] + [(f"a{i}", "2024-01-01", 8.0) for i in range(3)]
    block = B.token_cohort(cohort_table(rows), min_models=3)
    assert [m[1] for m in block["quarterly_medians"]] == [8.0, 2.0]


def test_cohort_ships_no_per_model_points():
    """Only the trend line is drawn; shipping every model would be dead weight."""
    block = B.token_cohort(cohort_table([(f"m{i}", "2025-01-15", 1.0) for i in range(3)]), min_models=3)
    assert "points" not in block


def test_cohort_median_per_quarter_at_its_midpoint():
    rows = [(f"m{i}", "2025-01-15", float(v)) for i, v in enumerate([1, 3, 10])]
    block = B.token_cohort(cohort_table(rows), min_models=3)
    [[date, median, n]] = block["quarterly_medians"]
    assert median == 3.0 and n == 3
    assert date == "2025-02-14"   # midpoint of Q1 2025, not Jan 1


def test_cohort_skips_thin_quarters():
    rows = [("a", "2025-01-15", 1.0), ("b", "2025-02-15", 2.0),
            ("c", "2025-04-15", 1.0), ("d", "2025-05-15", 2.0), ("e", "2025-06-15", 3.0)]
    block = B.token_cohort(cohort_table(rows), min_models=3)
    assert len(block["quarterly_medians"]) == 1


def test_cohort_drops_models_without_a_listing_date():
    rows = [("x", None, 99.0)] + [(f"b{i}", "2025-01-01", 2.0) for i in range(3)]
    [[_, median, n]] = B.token_cohort(cohort_table(rows), min_models=3)["quarterly_medians"]
    assert (median, n) == (2.0, 3)


def test_default_minimum_keeps_a_handful_of_listings_off_the_line():
    """Five pricey listings in one quarter are not a price level."""
    rows = [(f"m{i}", "2024-05-01", 10.0) for i in range(5)]
    assert B.token_cohort(cohort_table(rows)) is None


def test_cohort_with_only_thin_quarters_is_none():
    """No line to draw means no block, rather than an empty chart."""
    assert B.token_cohort(cohort_table([("a", "2025-01-01", 2.0)]), min_models=3) is None


def test_cohort_note_carries_both_caveats():
    rows = [(f"m{i}", "2025-01-01", 2.0) for i in range(3)]
    note = B.token_cohort(cohort_table(rows), min_models=3)["note"]
    assert "not launch date" in note
    assert "today's price" in note


def test_cohort_of_nothing_is_none():
    assert B.token_cohort(pd.DataFrame()) is None


# ======================================================================
# Assembly
# ======================================================================


def test_short_history_panels_are_flagged_level_only():
    panels = {p["key"]: p for p in B.assemble({})["panels"]}
    assert panels["compute"]["level_only"] and panels["tokens"]["level_only"]
    assert not panels["gas"]["level_only"]


def test_cohort_block_is_passed_through():
    block = {"quarterly_medians": []}
    assert B.assemble({}, token_cohort=block)["token_cohort"] == block


# ======================================================================
# Build: the recorded sources end to end, with fake upstreams
# ======================================================================


@pytest.fixture
def upstream(monkeypatch):
    """Fake both upstreams. Tests mutate `state` to change what they serve."""
    state = {
        "readings": [("2026-11-28T06:00Z", 4.0, "ok"), ("2026-11-29T06:00Z", 4.2, "ok"),
                     ("2026-11-30T06:00Z", 9.9, "ok")],
        "models": [model("a/x", "0.000001", "0.000004", created=1_735_689_600),
                   model("b/y", "0.000002", "0.000010", created=1_735_689_600),
                   model("c/z", "0.000003", "0.000020", created=1_735_689_600)],
        "fail_h100": False,
        "fail_tokens": False,
        "since": [],
    }

    def fake_raw(since=None, **_):
        state["since"].append(since)
        if state["fail_h100"]:
            raise computable.ComputableError("HTTP 503")
        return raw_frame(state["readings"])

    def fake_models(**_):
        if state["fail_tokens"]:
            raise openrouter.OpenRouterError("HTTP 503")
        return state["models"]

    monkeypatch.setattr(computable, "fetch_raw", fake_raw)
    monkeypatch.setattr(openrouter, "fetch_models", fake_models)
    return state


def run(tmp_path, today=TODAY, monkeypatch=None):
    frames, status = {}, {}
    hist = tmp_path / "history"
    B._record_h100(frames, status, hist, today)
    cohort = B._record_tokens(frames, status, hist, today)
    return frames, status, cohort, hist


def test_first_run_records_and_charts_both(tmp_path, upstream, monkeypatch):
    monkeypatch.setattr(B, "COHORT_MIN_MODELS", 3)   # the fake lists three models
    frames, status, cohort, hist = run(tmp_path)
    assert status["h100_rental"] == "ok"
    assert frames["h100_rental"].value.tolist() == [4.0, 4.2]   # today's part-day left out
    assert frames["token_median_output"].value.tolist() == [10.0]
    assert frames["token_p90_output"].value.tolist() == [pytest.approx(18.0)]
    [[_, median, n]] = cohort["quarterly_medians"]   # all three listed in Q1 2025
    assert (median, n) == (10.0, 3)
    assert (hist / H.H100_FILE).exists()
    assert len(H.read(hist, H.PRICE_LOG_FILE)) == 3


def test_first_run_fetches_full_history_then_only_recent(tmp_path, upstream):
    run(tmp_path)
    run(tmp_path, TODAY + pd.Timedelta(days=1))
    assert upstream["since"][0] is None
    assert upstream["since"][1] == pd.Timestamp("2026-11-27")   # last day minus two


def test_same_day_rerun_changes_nothing(tmp_path, upstream):
    _, _, _, hist = run(tmp_path)
    before = {f.name: f.read_text() for f in hist.iterdir()}
    run(tmp_path)
    assert {f.name: f.read_text() for f in hist.iterdir()} == before


def test_history_outlives_the_upstream_window(tmp_path, upstream):
    run(tmp_path)
    # Upstream rolled forward: the 28th and 29th are gone. A real `since` fetch
    # reaches just past the cutoff, so it opens on the tail of a partial day.
    upstream["readings"] = [("2026-11-26T23:45Z", 1.0, "ok"), ("2026-11-30T06:00Z", 4.4, "ok")]
    frames, *_ = run(tmp_path, TODAY + pd.Timedelta(days=1))
    assert frames["h100_rental"].value.tolist() == [4.0, 4.2, 4.4]


def test_token_index_grows_one_row_per_day(tmp_path, upstream):
    run(tmp_path)
    upstream["models"] = upstream["models"][:2]   # one model delisted
    frames, _, _, hist = run(tmp_path, TODAY + pd.Timedelta(days=1))
    assert frames["token_median_output"].value.tolist() == [10.0, 7.0]
    log = H.read(hist, H.PRICE_LOG_FILE)
    assert log.removed.sum() == 1


def test_failed_fetch_still_charts_the_record(tmp_path, upstream):
    run(tmp_path)
    upstream["fail_h100"] = upstream["fail_tokens"] = True
    frames, status, cohort, _ = run(tmp_path, TODAY + pd.Timedelta(days=1))
    assert status["h100_rental"].startswith("error:")
    assert status["token_median_output"].startswith("error:")
    assert frames["h100_rental"].value.tolist() == [4.0, 4.2]
    assert frames["token_median_output"].value.tolist() == [10.0]
    assert cohort is None


def test_failed_first_fetch_leaves_no_series_and_no_files(tmp_path, upstream):
    upstream["fail_h100"] = upstream["fail_tokens"] = True
    frames, status, _, hist = run(tmp_path)
    assert "h100_rental" not in frames and "token_median_output" not in frames
    assert not hist.exists() or not any(hist.iterdir())


# ======================================================================
# GetDeploying: weekly H100 by billing type
# ======================================================================

from gutter_macro.sources import getdeploying  # noqa: E402

GD_HEADER = ("gpu_slug,date,billing_type,reservation_months,min_price,max_price,"
             "median_price,provider_median_price,provider_count,offering_count\n")


def gd_csv(rows):
    """rows: [(date, billing, months-or-'', provider_median)]"""
    body = "".join(
        f"nvidia-h100,{d},{b},{m},1,9,3,{p},10,20\n" for d, b, m, p in rows
    )
    return GD_HEADER + body


class TextResponse:
    def __init__(self, text, status=200):
        self.text, self.status_code = text, status


def test_series_key_names_reservations_by_term():
    assert getdeploying.series_key("ON_DEMAND", float("nan")) == "ON_DEMAND"
    assert getdeploying.series_key("RESERVATION", 12.0) == "RESERVATION_12"


def test_weekly_keeps_only_requested_series_and_uses_provider_median():
    raw = getdeploying.fetch_h100(FakeSession([TextResponse(gd_csv([
        ("2026-11-23", "ON_DEMAND", "", 3.9),
        ("2026-11-23", "RESERVATION", "12", 3.2),
        ("2026-11-23", "RESERVATION", "36", 4.0),
        ("2026-11-23", "SPOT", "", 2.3),
    ]))]))
    w = getdeploying.weekly(raw, {"ON_DEMAND", "RESERVATION_12"})
    assert dict(zip(w.series, w.value)) == {"ON_DEMAND": 3.9, "RESERVATION_12": 3.2}


def test_weekly_drops_unpriced_weeks_rather_than_zero_filling():
    raw = getdeploying.fetch_h100(FakeSession([TextResponse(gd_csv([
        ("2026-11-16", "ON_DEMAND", "", ""),
        ("2026-11-23", "ON_DEMAND", "", 3.9),
    ]))]))
    w = getdeploying.weekly(raw, {"ON_DEMAND"})
    assert w.date.tolist() == [pd.Timestamp("2026-11-23")]


def test_fetch_rejects_a_file_whose_columns_changed():
    bad = "gpu_slug,date,price\nnvidia-h100,2026-11-23,3.9\n"
    with pytest.raises(getdeploying.GetDeployingError, match="missing columns"):
        getdeploying.fetch_h100(FakeSession([TextResponse(bad)]))


def test_fetch_raises_on_http_error_gd():
    with pytest.raises(getdeploying.GetDeployingError, match="404"):
        getdeploying.fetch_h100(FakeSession([TextResponse("", status=404)]))


def test_merge_by_date_and_series_does_not_cross_series():
    stored = pd.DataFrame({"date": pd.to_datetime(["2026-11-16", "2026-11-16"]),
                           "series": ["ON_DEMAND", "RESERVATION_12"], "value": [3.8, 3.1]})
    fresh = pd.DataFrame({"date": pd.to_datetime(["2026-11-16"]),
                          "series": ["ON_DEMAND"], "value": [3.85]})
    out = H.merge_daily(stored, fresh, keys=("date", "series"))
    assert dict(zip(out.series, out.value)) == {"ON_DEMAND": 3.85, "RESERVATION_12": 3.1}


@pytest.fixture
def gd_upstream(monkeypatch):
    state = {"rows": [("2025-12-01", "ON_DEMAND", "", 2.99), ("2026-11-23", "ON_DEMAND", "", 3.9),
                      ("2026-11-23", "RESERVATION", "12", 3.2)],
             "fail": False}
    real = getdeploying.fetch_h100

    def fake(**_):
        if state["fail"]:
            raise getdeploying.GetDeployingError("HTTP 503")
        return real(FakeSession([TextResponse(gd_csv(state["rows"]))]))

    monkeypatch.setattr(getdeploying, "fetch_h100", fake)
    return state


def run_weekly(tmp_path):
    frames, status = {}, {}
    B._record_h100_weekly(frames, status, tmp_path / "history")
    return frames, status


def test_weekly_record_keeps_weeks_the_rolling_file_has_dropped(tmp_path, gd_upstream):
    run_weekly(tmp_path)
    gd_upstream["rows"] = [("2026-11-30", "ON_DEMAND", "", 3.97),
                           ("2026-11-30", "RESERVATION", "12", 3.21)]   # Dec 1 rolled off
    frames, status = run_weekly(tmp_path)
    assert frames["h100_on_demand"].value.tolist() == [2.99, 3.9, 3.97]
    assert frames["h100_reserved_12m"].value.tolist() == [3.2, 3.21]
    assert status["h100_on_demand"] == "ok"


def test_weekly_partial_week_is_replaced_not_duplicated(tmp_path, gd_upstream):
    run_weekly(tmp_path)
    gd_upstream["rows"][1] = ("2026-11-23", "ON_DEMAND", "", 3.95)   # week revised
    frames, _ = run_weekly(tmp_path)
    assert frames["h100_on_demand"].value.tolist() == [2.99, 3.95]


def test_weekly_missing_billing_type_is_reported(tmp_path, gd_upstream):
    gd_upstream["rows"] = [("2026-11-23", "ON_DEMAND", "", 3.9)]
    _, status = run_weekly(tmp_path)
    assert status["h100_on_demand"] == "ok"
    assert "absent" in status["h100_reserved_12m"]


def test_weekly_failed_fetch_still_charts_the_record(tmp_path, gd_upstream):
    run_weekly(tmp_path)
    gd_upstream["fail"] = True
    frames, status = run_weekly(tmp_path)
    assert status["h100_on_demand"].startswith("error:")
    assert frames["h100_on_demand"].value.tolist() == [2.99, 3.9]
