-- Milestone 5: a challenger model that forecasts alongside the main one.
--
-- XGBoost, the runner-up in model selection, makes its own forecast for the
-- same matches, in the same daily run, from the same 16 numbers. Its forecasts
-- go into predictions under the same rules (saved before kickoff, never
-- edited), so the two models can be compared fairly on matches neither had
-- seen. A model run's purpose says which is which:
--
--   deployment  the main model. Every public page and the API show only its
--               forecasts.
--   challenger  forecasts kept for comparison only, shown on the Model
--               comparison tab and in one small line on match pages. It never
--               replaces the main model (config/challenger.json).
ALTER TABLE model_runs DROP CONSTRAINT model_runs_purpose_check;
ALTER TABLE model_runs ADD CONSTRAINT model_runs_purpose_check CHECK (purpose IN ('deployment', 'challenger'));
