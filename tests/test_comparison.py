"""The Model comparison tab, and proof that the challenger changes nothing else.

The compared fixture (conftest) holds both models' forecasts for round 11 (Saturday 31
October 2026, played, results downloaded 1 November) and round 12 (Saturday 7 November,
saved at 06:00 UTC, not yet played).
"""
import json
import re
import shutil
from datetime import datetime, timezone

import pytest
from test_api import client
from test_dashboard import text

from soccer_forecasting import PROJECT_ROOT
from soccer_forecasting.dashboard import (OUTCOMES, comparison_page, comparison_verdict, forecast_words,
                                          whole_percents)
from soccer_forecasting.forecasting import forecast_day

UTC = timezone.utc
MORNING_12 = datetime(2026, 11, 7, 8, 0, tzinfo=UTC)
RULE = json.loads((PROJECT_ROOT / "config" / "challenger.json").read_text())


def forecasts(db, purpose, day):
    return {r[0]: r[1:] for r in db.execute(
        """SELECT p.match_id, p.p_home, p.p_draw, p.p_away, p.model_run_id FROM predictions p
           JOIN model_runs r USING (model_run_id) WHERE r.purpose = %s AND p.forecast_for_date = %s""",
        (purpose, day)).fetchall()}


def without_challenger_line(html: str) -> str:
    return re.sub(r'\s*<p class="fine model-said">.*?</p>', "", html, flags=re.S)


# --- the challenger changes nothing on the existing pages ---------------------------------

def test_every_existing_page_and_route_is_the_same_with_or_without_the_challenger(compared):
    db, root = compared
    played, waiting = (db.execute("SELECT min(match_id), min(home_team_id) FROM matches WHERE match_date = %s",
                                  (day,)).fetchone() for day in ("2026-10-31", "2026-11-07"))
    pages = ("/", "/?date=2026-10-31", "/?date=2026-11-07", f"/match/{played[0]}", f"/match/{waiting[0]}",
             f"/team/{played[1]}", f"/team/{waiting[1]}", "/table", "/model-performance", "/how-it-works")
    routes = ("/forecasts?date=2026-10-31", "/forecasts?date=2026-11-07", "/forecasts/upcoming",
              "/fixtures/upcoming", f"/matches/{played[0]}/forecasts", f"/matches/{waiting[0]}/forecasts",
              "/performance", "/health")

    def snapshot():
        api = client(db, root, MORNING_12)
        html = {path: without_challenger_line(api.get(path).text) for path in pages}
        data = {path: api.get(path).json() for path in routes}
        data["/health"].pop("challenger_model_run")
        return html, data

    with_challenger = snapshot()
    assert db.execute("SELECT count(*) FROM predictions").fetchone()[0] == 40  # 20 matches, two models
    db.execute("DELETE FROM predictions WHERE model_run_id IN "
               "(SELECT model_run_id FROM model_runs WHERE purpose = 'challenger')")
    without = snapshot()
    for path in pages:
        assert with_challenger[0][path] == without[0][path], path
    for path in routes:
        assert with_challenger[1][path] == without[1][path], path
    assert with_challenger[1]["/performance"]["matches"] == 10


def test_the_main_forecast_stays_the_main_models_own(compared):
    db, root = compared
    main, other = forecasts(db, "deployment", "2026-10-31"), forecasts(db, "challenger", "2026-10-31")
    match_id = next(m for m in main if whole_percents(main[m][:3]) != whole_percents(other[m][:3]))
    home, away = db.execute("""SELECT h.team_name, a.team_name FROM matches m JOIN teams h ON h.team_id = m.home_team_id
                               JOIN teams a ON a.team_id = m.away_team_id WHERE m.match_id = %s""",
                            (match_id,)).fetchone()
    names = {"p_home": 0, "p_draw": 1, "p_away": 2}
    main_words = forecast_words({c: main[match_id][i] for c, i in names.items()}, home, away)
    other_words = forecast_words({c: other[match_id][i] for c, i in names.items()}, home, away)
    html = client(db, root, MORNING_12).get(f"/match/{match_id}").text
    assert f'role="group" aria-label="{main_words}"' in html
    assert f"XGBoost, the challenger model, said: {other_words} Its score:" in text(html)
    api = client(db, root, MORNING_12)
    saved = api.get(f"/matches/{match_id}/forecasts").json()["forecasts"]
    assert [f["model_run_id"] for f in saved] == [main[match_id][3]]


def test_without_a_challenger_forecast_the_match_page_has_no_line(forecasted):
    db, root = forecasted
    match_id = db.execute("SELECT min(match_id) FROM predictions").fetchone()[0]
    html = client(db, root, datetime(2026, 10, 31, 8, 0, tzinfo=UTC)).get(f"/match/{match_id}").text
    assert 'class="fine model-said"' not in html and "said:" not in html


# --- the comparison tab -----------------------------------------------------------------

def test_the_tab_compares_played_matches_where_both_models_forecast(compared):
    db, root = compared
    main, other = forecasts(db, "deployment", "2026-10-31"), forecasts(db, "challenger", "2026-10-31")
    results = dict(db.execute("SELECT match_id, result FROM matches WHERE match_date = '2026-10-31'").fetchall())
    import math
    column = {code: i for i, (code, _, _) in enumerate(OUTCOMES)}
    main_loss = sum(-math.log(main[m][column[results[m]]]) for m in main) / 10
    other_loss = sum(-math.log(other[m][column[results[m]]]) for m in other) / 10
    page = client(db, root, MORNING_12).get("/model-comparison").text
    words = text(page)
    ahead = "XGBoost" if other_loss < main_loss else "Logistic regression"
    assert f"{ahead} is ahead by {abs(other_loss - main_loss):.3f} in log loss after 10 matches." in words
    assert "Too early to tell A verdict needs 100 matches; 90 to go." in words
    assert "Season 2026/27, so far Played matches compared 10 Sat 31 Oct Waiting for results 10 matches" in words
    assert f"Log loss lower is better {main_loss:.3f} {other_loss:.3f}" in words
    assert len(re.findall(r'<tr><td class="when">', page)) == 10
    # Both models on one axis, each with its interval, and the paired difference against zero.
    assert re.search(rf'aria-label="Log loss this season: Logistic regression {main_loss:.3f}, 95% interval '
                     rf'[0-9.]+ to [0-9.]+; XGBoost {other_loss:.3f}, 95% interval', page)
    assert re.search(r'aria-label="XGBoost minus logistic regression: Difference -?[0-9.]+, 95% interval', page)
    assert "Chance each model gave this result" in words


def test_a_missing_challenger_forecast_is_left_out_and_counted(compared):
    db, root = compared
    db.execute("""DELETE FROM predictions WHERE prediction_id = (
                    SELECT min(p.prediction_id) FROM predictions p JOIN model_runs r USING (model_run_id)
                    WHERE r.purpose = 'challenger' AND p.forecast_for_date = '2026-10-31')""")
    words = text(client(db, root, MORNING_12).get("/model-comparison").text)
    assert "after 9 matches" in words
    assert "Left out: 1 played match without a forecast from XGBoost." in words


def test_before_any_challenger_forecast_the_tab_says_what_comes(forecasted):
    db, root = forecasted
    words = text(client(db, root, MORNING_12).get("/model-comparison").text)
    assert "No played match has both forecasts yet." in words and "has not saved a forecast yet" in words


def test_before_any_compared_match_is_played_the_tab_names_the_first_day(challenged):
    db, root = challenged
    morning = datetime(2026, 10, 31, 6, 0, tzinfo=UTC)
    forecast_day(db, root, morning.date(), morning, save=True)
    words = text(client(db, root, morning).get("/model-comparison").text)
    assert "No played match has both forecasts yet." in words
    assert "The first were saved for Saturday 31 October" in words
    assert "Waiting for results 10 matches" in words


def test_the_tab_shows_the_comparison_from_before_the_season(compared):
    db, root = compared
    shutil.copyfile(PROJECT_ROOT / "reports" / "model_validation.json", root / "reports" / "model_validation.json")
    words = text(client(db, root, MORNING_12).get("/model-comparison").text)
    assert "How the two scored when the model was chosen: 2024/25, 380 matches." in words
    assert "1.029 (0.985 to 1.071)" in words and "1.039 (0.997 to 1.078)" in words
    assert ("XGBoost minus logistic regression: +0.010, 95% interval -0.005 to +0.024. The gap could be luck, "
            "so the simpler model was kept.") in words


# --- the rule ---------------------------------------------------------------------------

@pytest.mark.parametrize("matches, interval, verdict", [
    (0, None, "none"),
    (40, [-0.05, -0.01], "too_early"),        # a clear interval is not enough before the minimum
    (150, [-0.03, -0.001], "challenger_better"),
    (150, [0.002, 0.04], "main_better"),
    (150, [-0.01, 0.02], "not_clear"),
    (150, [-0.02, 0.0], "not_clear"),         # entirely below zero means below, not touching
    (100, [-0.03, -0.01], "challenger_better"),
])
def test_the_verdict_follows_the_written_rule(matches, interval, verdict):
    difference = {"mean": 0.0, "interval": interval} if interval else None
    assert comparison_verdict(matches, difference, RULE["comparison"]["min_matches"]) == verdict


def test_the_rule_as_written_is_the_one_applied():
    assert RULE["model"] == "xgboost" and RULE["comparison"]["min_matches"] == 100
    assert RULE["comparison"]["bootstrap"] == {"reps": 2000, "seed": 20261110, "interval": 0.95}
    assert "never replaces" in RULE["about"]


@pytest.mark.parametrize("verdict, interval, phrase", [
    ("challenger_better", [-0.03, -0.01], "XGBoost clearly better Its whole 95% interval is below zero. The site "
                                          "still shows logistic regression, as decided before the season."),
    ("main_better", [0.01, 0.03], "Logistic regression clearly better Its whole 95% interval is above zero."),
    ("not_clear", [-0.01, 0.02], "Not clear yet The gap could still be luck: its 95% interval crosses zero."),
])
def test_each_verdict_reads_plainly(verdict, interval, phrase):
    comp = {"main": "Logistic regression", "challenger": "XGBoost", "matches": 150, "played": [], "start": None,
            "missed": 0, "waiting": 0, "verdict": verdict, "mean_difference": sum(interval) / 2,
            "difference": {"mean": sum(interval) / 2, "interval": interval}, "main_log_loss": 1.0,
            "challenger_log_loss": 1.0 + sum(interval) / 2, "main_right": 0.5, "challenger_right": 0.5, "agree": 140,
            "season": "2026-27", "first": None, "last": None, "main_interval": [0.95, 1.05],
            "challenger_interval": [0.94, 1.06]}
    info = {"latest_snapshot_utc": None, "status": "no live data"}
    words = text(comparison_page(comp=comp, rule=RULE, before=None, info=info, zone=UTC))
    assert phrase in words
    assert "Whatever it shows, the site keeps logistic regression's forecasts." in words


def test_chart_axes_are_rounded_and_cover_every_interval():
    from soccer_forecasting.dashboard import _ticks
    start, stop, ticks, decimals = _ticks(0.80, 1.35)
    assert (start, stop, decimals) == (0.8, 1.4, 1) and ticks[0] == 0.8 and ticks[-1] == 1.4
    start, stop, ticks, decimals = _ticks(0.978, 1.104)
    assert start <= 0.978 and stop >= 1.104 and decimals == 2 and 4 <= len(ticks) <= 8


def test_only_the_given_seasons_matches_are_compared(compared):
    import psycopg
    from psycopg.rows import dict_row
    from test_api import schema_url
    from soccer_forecasting.dashboard import model_comparison
    db, _ = compared
    with psycopg.connect(schema_url(db), row_factory=dict_row) as conn:
        assert model_comparison(conn, RULE, "2026-27")["matches"] == 10
        other = model_comparison(conn, RULE, "2027-28")
    assert (other["matches"], other["waiting"], other["start"], other["verdict"]) == (0, 0, None, "none")
