"""Shared test setup.

Database tests need TEST_DATABASE_URL. Each test runs inside its own new
PostgreSQL schema, which is dropped afterwards, so tests cannot touch real tables.

Without TEST_DATABASE_URL the database tests are skipped on your own computer,
but fail on GitHub (where CI is set), so a misconfigured workflow can never
show a green check while skipping most of the suite.
"""
import json
import os
import shutil
from datetime import datetime, timezone
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from soccer_forecasting import PROJECT_ROOT
from soccer_forecasting.env import load_env
from soccer_forecasting.features import build_features
from soccer_forecasting.live_loading import load_live
from soccer_forecasting.loading import load_history
from soccer_forecasting.model_selection import file_sha256
from soccer_forecasting.migrations import apply_migrations


@pytest.fixture
def test_database_url():
    load_env(PROJECT_ROOT, ("TEST_DATABASE_URL",))
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        if os.environ.get("CI"):
            pytest.fail("TEST_DATABASE_URL is not set on CI, so the database tests cannot run")
        pytest.skip("set TEST_DATABASE_URL to run database tests")
    return url


@pytest.fixture
def db(test_database_url):
    url = test_database_url
    name = sql.Identifier(f"test_{uuid4().hex}")
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(name))
        try:
            conn.execute(sql.SQL("SET search_path TO {}").format(name))
            apply_migrations(conn, PROJECT_ROOT)
            yield conn
        finally:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(name))


@pytest.fixture
def project_copy(tmp_path):
    """A disposable copy of the project's inputs that a test is free to damage.

    Real live downloads in data/live are left out, so tests behave the same
    whether or not fetch-live has been run on this machine.
    """
    for folder in ("config", "data", "sql"):
        ignore = shutil.ignore_patterns("live") if folder == "data" else None
        shutil.copytree(PROJECT_ROOT / folder, tmp_path / folder, ignore=ignore)
    return tmp_path


@pytest.fixture
def ready(db, project_copy):
    """History loaded, features built, a frozen selection and final-test stand-in in place, and a
    generated live season loaded from one download (rounds 1-10 finished, downloaded 30 Oct 05:00 UTC)."""
    from live_helpers import add_snapshot
    root = project_copy
    load_history(db, root)
    build_features(db, root)
    reports = root / "reports"
    reports.mkdir()
    (reports / "frozen_selection.json").write_text(json.dumps({
        "selected_model": "logistic_regression", "settings": {"C": 0.03, "max_iter": 5000},
        "feature_version": "form_v1", "random_seed": 20261110,
        "protocol_sha256": file_sha256(root / "config" / "milestone3.json")}))
    (reports / "final_test.json").write_text('{"note": "stand-in for the one-time final test"}')
    (reports / "model_validation.json").write_text(json.dumps({
        "protocol_sha256": file_sha256(root / "config" / "milestone3.json"),
        "settings": {"logistic_regression": {"C": 0.03, "max_iter": 5000},
                     "xgboost": json.loads((PROJECT_ROOT / "reports" / "model_validation.json")
                                           .read_text())["settings"]["xgboost"]}}))
    add_snapshot(root, datetime(2026, 10, 30, 5, 0, tzinfo=timezone.utc), finished_rounds=10)
    load_live(db, root)
    return db, root


@pytest.fixture
def trained(ready):
    from soccer_forecasting.deployment import train_deployment
    db, root = ready
    train_deployment(db, root)
    return db, root


@pytest.fixture
def challenged(trained):
    """The main model and the challenger (XGBoost) both trained."""
    from soccer_forecasting.deployment import train_challenger
    db, root = trained
    train_challenger(db, root)
    return db, root


@pytest.fixture
def compared(challenged):
    """Both models' forecasts for round 11 (Saturday 31 October), scored with the results downloaded on
    1 November, and both models' forecasts for round 12 (Saturday 7 November, saved at 06:00 UTC), not yet played."""
    from datetime import timedelta
    from live_helpers import add_snapshot
    from soccer_forecasting.forecasting import forecast_day
    db, root = challenged
    forecast_day(db, root, datetime(2026, 10, 31).date(), datetime(2026, 10, 31, 6, 0, tzinfo=timezone.utc), save=True)
    add_snapshot(root, datetime(2026, 11, 1, 5, 0, tzinfo=timezone.utc), finished_rounds=11)
    load_live(db, root)
    morning = datetime(2026, 11, 7, 6, 0, tzinfo=timezone.utc)
    add_snapshot(root, morning - timedelta(hours=1), finished_rounds=11)
    load_live(db, root)
    forecast_day(db, root, morning.date(), morning, save=True)
    return db, root


@pytest.fixture
def forecasted(trained):
    """Round 11's forecasts, saved on its match day (Saturday 31 October 2026) at 06:00 UTC."""
    from soccer_forecasting.forecasting import forecast_day
    db, root = trained
    morning = datetime(2026, 10, 31, 6, 0, tzinfo=timezone.utc)
    forecast_day(db, root, morning.date(), morning, save=True)
    return db, root
