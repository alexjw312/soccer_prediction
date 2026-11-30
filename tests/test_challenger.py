"""The challenger: XGBoost forecasts alongside the main model, for comparison only.

It is trained like the main model, saved in the same run under the same rules, and
whatever goes wrong with it never stops or changes the main model's forecasts.
Timeline as in test_forecasting.py: round 11 is Saturday 31 October 2026, 14:00 UTC.
"""
import json
from datetime import datetime, timedelta, timezone

import joblib
import pytest
from live_helpers import add_snapshot, round_kickoff, snapshot_name

from soccer_forecasting import PROJECT_ROOT
from soccer_forecasting.deployment import train_challenger
from soccer_forecasting.forecasting import forecast_day, run_daily
from soccer_forecasting.model_selection import ProtocolError

UTC = timezone.utc
DAY_11 = round_kickoff(10).date()
MORNING_11 = datetime(2026, 10, 31, 6, 0, tzinfo=UTC)


def count(db, sql, *params):
    return db.execute(sql, params).fetchone()[0]


def runs(db):
    return dict(db.execute("SELECT purpose, model_run_id FROM model_runs").fetchall())


# --- training ---------------------------------------------------------------------------

def test_challenger_is_xgboost_with_its_tuned_settings_trained_like_the_main_model(trained):
    db, root = trained
    first = train_challenger(db, root)
    second = train_challenger(db, root)
    assert first["created"] and not second["created"] and first["model_run_id"] == second["model_run_id"]
    rows = {r[0]: r[1:] for r in db.execute(
        """SELECT purpose, model_name, settings, training_seasons, training_data_fingerprint, artifact_path
           FROM model_runs""").fetchall()}
    tuned = json.loads((PROJECT_ROOT / "reports" / "model_validation.json").read_text())["settings"]["xgboost"]
    name, settings, seasons, fingerprint, path = rows["challenger"]
    assert name == "xgboost" and settings == tuned and (settings["max_depth"], settings["n_estimators"]) == (2, 100)
    assert seasons == rows["deployment"][2] and fingerprint == rows["deployment"][3]
    assert path.startswith("artifacts/challenger/")
    assert list(joblib.load(root / path).classes_) == [0, 1, 2]
    assert count(db, "SELECT count(*) FROM model_files WHERE model_run_id = %s", first["model_run_id"]) == 1


def test_challenger_needs_the_final_test_first(trained):
    db, root = trained
    (root / "reports" / "final_test.json").unlink()
    with pytest.raises(ProtocolError, match="final test first"):
        train_challenger(db, root)


def test_challenger_refuses_settings_compared_under_another_protocol(trained):
    db, root = trained
    path = root / "reports" / "model_validation.json"
    report = json.loads(path.read_text())
    path.write_text(json.dumps({**report, "protocol_sha256": "0" * 64}))
    with pytest.raises(ProtocolError, match="after the models were compared"):
        train_challenger(db, root)


def test_challenger_must_be_another_model(trained):
    db, root = trained
    path = root / "config" / "challenger.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "model": "logistic_regression"}))
    with pytest.raises(ProtocolError, match="different model"):
        train_challenger(db, root)


def test_challenger_needs_the_schema_change(trained):
    db, root = trained
    db.execute("DELETE FROM schema_migrations WHERE version = '007_challenger'")
    with pytest.raises(RuntimeError, match="run init-db first"):
        train_challenger(db, root)


def test_database_refuses_an_unknown_purpose(trained):
    import psycopg
    db, _ = trained
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("UPDATE model_runs SET purpose = 'experiment'")


# --- forecasts ----------------------------------------------------------------------------

def test_both_models_forecast_the_same_matches_from_the_same_numbers(challenged):
    db, root = challenged
    result = forecast_day(db, root, DAY_11, MORNING_11, save=True)
    assert (result.inserted, result.challenger_inserted, result.challenger_error) == (10, 10, None)
    ids = runs(db)
    main = {r[0]: r[1:] for r in db.execute(
        """SELECT match_id, features, generated_at_utc, feature_cutoff_date, data_snapshot, p_home FROM predictions
           WHERE model_run_id = %s""", (ids["deployment"],)).fetchall()}
    other = {r[0]: r[1:] for r in db.execute(
        """SELECT match_id, features, generated_at_utc, feature_cutoff_date, data_snapshot, p_home FROM predictions
           WHERE model_run_id = %s""", (ids["challenger"],)).fetchall()}
    assert main.keys() == other.keys() and len(main) == 10
    for match_id, (features, generated, cutoff, snapshot, _) in main.items():
        assert other[match_id][:4] == (features, generated, cutoff, snapshot)
    assert any(abs(main[m][4] - other[m][4]) > 1e-6 for m in main)  # two different models
    assert all(f.challenger and abs(sum(f.challenger) - 1) < 1e-6 for f in result.forecasts)
    again = forecast_day(db, root, DAY_11, MORNING_11 + timedelta(hours=1), save=True)
    assert (again.inserted, again.challenger_inserted) == (0, 0)
    assert count(db, "SELECT count(*) FROM predictions") == 20


def test_without_a_challenger_nothing_changes(trained):
    db, root = trained
    result = forecast_day(db, root, DAY_11, MORNING_11, save=True)
    assert (result.inserted, result.challenger_run_id, result.challenger_error) == (10, None, None)
    assert all(f.challenger is None for f in result.forecasts)
    assert count(db, "SELECT count(*) FROM predictions") == 10


def test_a_preview_shows_the_challenger_but_saves_nothing(challenged):
    db, root = challenged
    result = forecast_day(db, root, DAY_11, MORNING_11, save=False)
    assert all(f.challenger for f in result.forecasts) and result.challenger_inserted == 0
    assert count(db, "SELECT count(*) FROM predictions") == 0


def test_a_broken_challenger_never_stops_the_main_forecasts(challenged):
    db, root = challenged
    db.execute("UPDATE model_runs SET features = features[1:15] WHERE purpose = 'challenger'")
    result = forecast_day(db, root, DAY_11, MORNING_11, save=True)
    assert result.inserted == 10 and result.challenger_inserted == 0
    assert "features or class order differ" in result.challenger_error
    assert count(db, "SELECT count(*) FROM predictions") == 10


def test_a_challenger_failing_half_way_saves_none_of_its_forecasts(challenged):
    db, root = challenged
    challenger = runs(db)["challenger"]
    db.execute("""CREATE FUNCTION refuse_fifth() RETURNS trigger LANGUAGE plpgsql AS $$
                  BEGIN
                    IF (SELECT count(*) FROM predictions WHERE model_run_id = NEW.model_run_id) >= 4 THEN
                      RAISE EXCEPTION 'refused for the test';
                    END IF;
                    RETURN NEW;
                  END $$""")
    db.execute(f"""CREATE TRIGGER refuse_fifth BEFORE INSERT ON predictions FOR EACH ROW
                   WHEN (NEW.model_run_id = {challenger}) EXECUTE FUNCTION refuse_fifth()""")
    result = forecast_day(db, root, DAY_11, MORNING_11, save=True)
    assert result.inserted == 10 and "refused for the test" in result.challenger_error
    assert count(db, "SELECT count(*) FROM predictions WHERE model_run_id = %s", challenger) == 0
    assert count(db, "SELECT count(*) FROM predictions") == 10


def test_daily_logs_the_challenger_and_succeeds_when_only_the_challenger_fails(challenged):
    db, root = challenged

    def fetch_at(moment, finished_rounds):
        def fetch(project_root, season_year):
            add_snapshot(project_root, moment, finished_rounds=finished_rounds)
            return {"snapshot": snapshot_name(moment)}
        return fetch

    run_daily(db, root, now=MORNING_11, fetch=fetch_at(MORNING_11 - timedelta(minutes=5), 10))
    details = db.execute("SELECT details FROM job_runs").fetchone()[0]
    assert details["inserted"] == 10 and details["challenger_inserted"] == 10
    assert details["challenger_model_run_id"] == runs(db)["challenger"] and "challenger_error" not in details

    path = root / db.execute("SELECT artifact_path FROM model_runs WHERE purpose = 'challenger'").fetchone()[0]
    path.write_bytes(path.read_bytes() + b"x")
    next_week = MORNING_11 + timedelta(days=7)
    run_daily(db, root, now=next_week, fetch=fetch_at(next_week - timedelta(minutes=5), 11))
    status, details = db.execute("SELECT status, details FROM job_runs ORDER BY job_run_id DESC").fetchone()
    assert status == "succeeded" and details["inserted"] == 10 and details["challenger_inserted"] == 0
    assert "does not match its recorded hash" in details["challenger_error"]
