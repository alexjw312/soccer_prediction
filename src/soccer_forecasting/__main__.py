"""Command line: python -m soccer_forecasting <command>

  init-db            create the schema, or apply any new migrations
  load-history       load the selected historical seasons
  check              run the post-load data checks
  build-features     compute and save team-form features (form_v1)
  evaluate-baseline  score the class-frequency baseline on the validation season
  select-model       tune, compare and choose a model on validation (config/milestone3.json)
  evaluate-final     score the frozen choice once on the final test season;
                     needs --confirm-final-test and refuses a second run
  fetch-live         download this season's fixtures and results from
                     football-data.org (needs FOOTBALL_DATA_API_KEY in .env)
  load-live          load downloaded snapshots into the database, oldest first, keeping a
                     copy of every downloaded file there
  export-live        write the downloads kept in the database back out under data/live
  update-clubs       copy each club's manager and squad from the newest stored download onto
                     teams (load-live also does this)
  train-deployment   refit the frozen model on every historical season (after the final test)
  train-challenger   train the challenger (XGBoost, config/challenger.json) the same way; it
                     forecasts alongside the main model for comparison only
  predict            save forecasts for today's matches (London date); --date to choose a day,
                     --preview to show forecasts for any day without saving them
  daily              fetch-live, load-live and predict for today, logged in job_runs
  serve              start the read-only API and dashboard on http://127.0.0.1:8000 (--port to change)
  create-dashboard-login
                     create the public dashboard's read-only database login, or give it a new
                     password; its address goes to the clipboard (macOS), never to the screen

DATABASE_URL can be set in the terminal or as a line in the project's .env file.
"""
import argparse
import os
import sys

import psycopg

from . import PROJECT_ROOT
from .baseline import evaluate_baseline, write_report
from .checks import configured_live_seasons, run_checks
from .env import load_env
from .features import FEATURE_VERSION, build_features
from .deployment import train_challenger, train_deployment
from .final_evaluation import evaluate_final
from .forecasting import ForecastError, forecast_day, london_date, record_job, run_daily
from .live_loading import SNAPSHOTS, export_live, live_config, load_live, update_club_people
from .live_source import LiveSourceError, fetch_snapshot, season_start_year
from .model_selection import NAMES, ProtocolError, run_selection
from .loading import load_history, read_json
from .migrations import MigrationError, apply_migrations
from .parsing import SourceDataError

COMMANDS = ["init-db", "load-history", "check", "build-features", "evaluate-baseline",
            "select-model", "evaluate-final", "fetch-live", "load-live", "export-live", "update-clubs",
            "train-deployment", "train-challenger", "predict", "daily", "serve", "create-dashboard-login"]


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m soccer_forecasting", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("--confirm-final-test", action="store_true",
                        help="required by evaluate-final, which can only run once")
    parser.add_argument("--season", type=int,
                        help="fetch-live: season start year, e.g. 2026 for 2026/27 (default: current)")
    parser.add_argument("--date", help="predict: match day as YYYY-MM-DD (default: today in London)")
    parser.add_argument("--preview", action="store_true", help="predict: show forecasts without saving them")
    parser.add_argument("--if-needed", action="store_true",
                        help="daily: do nothing if a daily run already succeeded today (London date)")
    parser.add_argument("--port", type=int, default=8000, help="serve: port on this computer (default 8000)")
    parser.add_argument("--role", default="dashboard_reader",
                        help="create-dashboard-login: name of the login (default dashboard_reader)")
    args = parser.parse_args()

    if args.command == "serve":
        import uvicorn
        from .api import create_app
        print(f"Dashboard: http://127.0.0.1:{args.port}   API documentation: http://127.0.0.1:{args.port}/docs")
        print("Press Ctrl+C to stop.")
        uvicorn.run(create_app(), host="127.0.0.1", port=args.port, log_level="warning")
        return 0

    if args.command == "fetch-live":  # needs no database
        from datetime import date
        season = args.season or season_start_year(date.today())
        try:
            result = fetch_snapshot(PROJECT_ROOT, season)
        except LiveSourceError as error:
            print(f"Download failed, nothing was saved: {error}", file=sys.stderr)
            return 1
        statuses = ", ".join(f"{n} {s}" for s, n in sorted(result["statuses"].items()))
        print(f"Season {season}/{(season + 1) % 100:02d}: {result['matches']} matches ({statuses}), "
              f"{result['teams']} teams.")
        print(f"Saved to {result['folder'].relative_to(PROJECT_ROOT)}")
        remaining = result["files"][-1]["response_headers"].get("X-Requests-Available-Minute")
        if remaining:
            print(f"Requests left this minute: {remaining}")
        return 0

    load_env(PROJECT_ROOT, ("DATABASE_URL",))
    url = os.environ.get("DATABASE_URL")
    if not url:
        parser.error("set DATABASE_URL in the terminal or in .env, for example "
                     "DATABASE_URL=postgresql://soccer:dev@localhost:5432/soccer")

    try:
        connection = psycopg.connect(url, autocommit=True)
    except psycopg.ProgrammingError:  # the address could not be read; its text may hold the password
        print("DATABASE_URL is not a valid database address, so nothing was done. It should look like "
              "postgresql://user:password@host/database (the value itself is not shown).", file=sys.stderr)
        return 1
    except psycopg.OperationalError as error:  # the message names the host and user, never the password
        print(f"Could not connect to the database: {str(error).strip()}", file=sys.stderr)
        return 1
    with connection as conn:
        if args.command == "init-db":
            try:
                result = apply_migrations(conn, PROJECT_ROOT)
            except (MigrationError, psycopg.Error) as error:
                print(f"Schema update failed, nothing was changed by the failing step: {error}", file=sys.stderr)
                return 1
            for version in result["adopted"]:
                print(f"Recorded the existing {version} schema as already applied.")
            for version in result["applied"]:
                print(f"Applied {version}.")
            if not result["applied"]:
                print("Schema is up to date.")
            return 0

        if args.command == "load-history":
            try:
                summary = load_history(conn, PROJECT_ROOT)
            except SourceDataError as error:
                print(f"Load refused, nothing was saved: {error}", file=sys.stderr)
                return 1
            print(f"Read {summary.staged} matches from {summary.files} files: "
                  f"{summary.inserted} inserted, {summary.already_present} already present.")
            return 0

        if args.command == "build-features":
            try:
                summary = build_features(conn, PROJECT_ROOT)
            except SourceDataError as error:
                print(f"Feature build refused, nothing was saved: {error}", file=sys.stderr)
                return 1
            print(f"Feature version {FEATURE_VERSION}: {summary.sides} team sides "
                  f"({summary.sides // 2} fixtures), {summary.inserted} inserted, "
                  f"{summary.already_present} already present.")
            print(f"Sides with no earlier match: {summary.sides_without_history}. "
                  f"Sides with fewer than 5: {summary.sides_with_fewer_than_5}. "
                  f"These stay missing in the database; logistic regression fills them with training "
                  f"means and XGBoost handles them directly.")
            return 0

        if args.command == "evaluate-baseline":
            result = evaluate_baseline(conn, PROJECT_ROOT)
            _, md_path = write_report(result, PROJECT_ROOT)
            v, u = result["validation"], result["reference_uniform"]
            p = result["training"]["probabilities"]
            print(f"Baseline fitted on {result['training']['matches']} training matches: "
                  f"H {p['H']:.1%}, D {p['D']:.1%}, A {p['A']:.1%}")
            print(f"Validation {', '.join(v['seasons'])} ({v['matches']} matches) log loss: "
                  f"{v['log_loss']:.4f} (95% interval {v['log_loss_95ci'][0]:.4f}–{v['log_loss_95ci'][1]:.4f})")
            print(f"Reference, one third each: {u['log_loss']:.4f}")
            print(f"Report written to {md_path.relative_to(PROJECT_ROOT)}")
            return 0

        if args.command == "load-live":
            try:
                summaries = load_live(conn, PROJECT_ROOT)
            except SourceDataError as error:
                print(f"Live load stopped; earlier snapshots stay loaded, this one saved nothing: {error}",
                      file=sys.stderr)
                return 1
            if not summaries:
                print("No snapshots found. Run fetch-live first.")
            for s in summaries:
                if not s.loaded:
                    kept = f"; copied {s.files_stored} files into the database" if s.files_stored else ""
                    print(f"{s.snapshot}: already loaded{kept}")
                    continue
                print(f"{s.snapshot}: {s.fixtures} fixtures; {s.inserted} new, {s.newly_completed} newly completed, "
                      f"{s.rescheduled} rescheduled, {s.other_updates} other changes")
            status = conn.execute(
                """SELECT count(*), count(*) FILTER (WHERE status = 'completed') FROM matches
                   WHERE season = ANY(%s)""", (configured_live_seasons(PROJECT_ROOT),)).fetchone()
            print(f"Live season now holds {status[0]} fixtures, {status[1]} with results.")
            return 0

        if args.command == "create-dashboard-login":
            import shutil
            import subprocess
            from .dashboard_login import LoginError, create_dashboard_login
            try:
                login = create_dashboard_login(conn, url, args.role)
            except (LoginError, psycopg.Error) as error:
                print(f"Login not set up: {error}", file=sys.stderr)
                return 1
            done = "Created" if login["created"] else "Gave a new password to"
            print(f"{done} the read-only login {login['role']}. It may read {len(login['reads'])} tables and "
                  f"views ({', '.join(login['reads'])}) and nothing else; a test delete was refused.")
            if shutil.which("pbcopy"):
                subprocess.run(["pbcopy"], input=login["address"], text=True, check=True)
                print("Its address is on your clipboard. Paste it into Render as DATABASE_URL, then clear "
                      "the clipboard with: pbcopy < /dev/null")
            else:
                print("No clipboard tool found, so here is its address. Paste it only into Render:")
                print(login["address"])
            if not login["created"]:
                print("The old password no longer works: update DATABASE_URL in Render.")
            return 0

        if args.command == "export-live":
            try:
                written = export_live(conn, PROJECT_ROOT)
            except SourceDataError as error:
                print(f"Export stopped: {error}", file=sys.stderr)
                return 1
            for name in written:
                print(f"Wrote {SNAPSHOTS / name}")
            print(f"{len(written)} snapshot folders written; existing folders were checked and left as they were.")
            return 0

        if args.command == "update-clubs":
            with conn.transaction():
                updated = update_club_people(conn, live_config(PROJECT_ROOT)["provider"])
            print(f"Updated the manager and squad of {updated} clubs from the newest stored download."
                  if updated else "No stored teams download to read yet. Run daily or load-live first.")
            return 0

        if args.command in ("train-deployment", "train-challenger"):
            challenger = args.command == "train-challenger"
            try:
                run = (train_challenger if challenger else train_deployment)(conn, PROJECT_ROOT)
            except (ProtocolError, RuntimeError) as error:
                print(f"Training refused: {error}", file=sys.stderr)
                return 1
            state = ("Trained and recorded" if run["created"] else
                     "Restored the recorded file of" if run.get("restored") else "Already trained; reusing")
            print(f"{state} {'challenger ' if challenger else ''}model run {run['model_run_id']}: "
                  f"{NAMES[run['model']]} on {run['training_matches']} matches from every historical season.")
            if challenger:
                print("Its forecasts are saved alongside the main model's from the next run, for comparison only.")
            return 0

        if args.command in ("predict", "daily"):
            from datetime import date, datetime, timezone
            zone = live_config(PROJECT_ROOT)["local_timezone"]
            started = datetime.now(timezone.utc)
            try:
                if args.command == "daily":
                    result = run_daily(conn, PROJECT_ROOT, if_needed=args.if_needed)
                    if result.already_done_at is not None:
                        print(f"Today's daily run ({result.day:%a %d %b %Y}, London) already succeeded at "
                              f"{result.already_done_at:%H:%M} UTC; nothing to do.")
                        return 0
                else:
                    day = date.fromisoformat(args.date) if args.date else london_date(started, zone)
                    try:
                        result = forecast_day(conn, PROJECT_ROOT, day, started, save=not args.preview)
                    except Exception as error:
                        if not args.preview:
                            record_job(conn, "predict", started, "failed", {"day": day, "error": str(error)})
                        raise
                    if not args.preview:
                        record_job(conn, "predict", started, "succeeded",
                                   {"day": day, "fixtures": len(result.forecasts), "inserted": result.inserted,
                                    "model_run_id": result.model_run_id, **result.challenger_details()})
            except (ForecastError, SourceDataError, LiveSourceError, ValueError) as error:
                print(f"No forecasts saved: {error}", file=sys.stderr)
                return 1
            from zoneinfo import ZoneInfo
            mode = "Preview, not saved" if args.preview else "Forecasts"
            model = f", model run {result.model_run_id}" if result.model_run_id else ""
            print(f"{mode} for {result.day:%a %d %b %Y} (London){model}:")
            for warning in result.warnings:
                print(f"  Warning: {warning}")
            if not result.forecasts:
                print("  No matches left to forecast on this day.")
            for f in result.forecasts:
                local = f.kickoff_utc.astimezone(ZoneInfo(zone))
                print(f"  {local:%H:%M}  {f.home + ' v ' + f.away:<44} home {f.p_home:5.1%}  "
                      f"draw {f.p_draw:5.1%}  away {f.p_away:5.1%}")
                if f.challenger:
                    h, d, a = f.challenger
                    print(f"         {'  challenger (XGBoost)':<44} home {h:5.1%}  draw {d:5.1%}  away {a:5.1%}")
            if not args.preview and result.forecasts:
                print(f"Saved {result.inserted} new forecasts; {result.already_saved} were already saved.")
                if result.challenger_run_id and not result.challenger_error:
                    print(f"Challenger: saved {result.challenger_inserted} new forecasts, for comparison only.")
            if result.challenger_error:
                print(f"  Warning: the challenger failed ({result.challenger_error}). "
                      f"The main forecasts above are not affected.")
            return 0

        if args.command == "select-model":
            try:
                result = run_selection(conn, PROJECT_ROOT)
            except (ProtocolError, RuntimeError) as error:
                print(f"Model selection refused: {error}", file=sys.stderr)
                return 1
            scores, v = result["scores"], result["validation"]
            print(f"Validation {', '.join(v['seasons'])} ({v['matches']} matches), log loss, lower is better:")
            for name, score in scores.items():
                vs = score.get("vs_baseline")
                extra = (f"  versus baseline {vs['mean']:+.4f} "
                         f"({vs['interval'][0]:+.4f} to {vs['interval'][1]:+.4f})") if vs else ""
                print(f"  {NAMES[name]:<25} {score['log_loss']:.4f}{extra}")
            print(f"Selected: {NAMES[result['selection']['selected']]}. "
                  f"Frozen in reports/frozen_selection.json; details in reports/model_validation.md")
            return 0

        if args.command == "evaluate-final":
            try:
                result = evaluate_final(conn, PROJECT_ROOT, confirm=args.confirm_final_test)
            except (ProtocolError, RuntimeError) as error:
                print(f"Final test refused: {error}", file=sys.stderr)
                return 1
            for name, score in result["scores"].items():
                print(f"  {NAMES[name]:<25} test log loss {score['log_loss']:.4f}")
            print("Report written to reports/final_test.md. Selection is now closed.")
            return 0

        seasons = read_json(PROJECT_ROOT / "config" / "milestone0.json")["initial_modeling_seasons"]
        results = run_checks(conn, PROJECT_ROOT, seasons)
        for result in results:
            print(f"{'PASS' if result.passed else 'FAIL'}  {result.name}  ({len(result.violations)} violations)")
            for row in result.violations[:5]:
                print(f"      {row}")
        return 0 if all(result.passed for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
