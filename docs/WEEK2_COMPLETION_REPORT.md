# Week 2 Completion Report — Track 5 · Tunihara-MedGuard (Group G11)

**Date:** 2026-11-24 · **Branch:** `week-2-ml-mcp` (based on Week 1 baseline `7381bea`, tag `week-1-verified`) · **State:** implemented and tested, **not committed, not pushed** (waiting for review).
**Environment:** Windows 11, Python 3.12.10, Django 6.0.10, scikit-learn 1.9.1, numpy 2.5.5, mcp 1.30.0 (FastMCP), PostgreSQL 16 + Redis 7 in Docker.
**Data:** everything is synthetic. No real CNAM/PCT/hospital/patient data is used and no real CNAM API is claimed.

**Result: 238 tests passed, 0 failed, 0 skipped** (80 Week 1 regression tests + 158 Week 2 tests). The count was 226 before the review round of 2026-11-24 (see §9), which added 12 tests.

> **Read this before quoting any metric:** the evaluation results below come from *synthetic* data with anomalies *we* injected using *our own* simulator. They show that the pipeline works; they are **not proof of real-world performance** and say nothing about real CNAM, PCT or hospital data.

## 1. Implemented features

| Area | What exists | Where |
|---|---|---|
| Anomaly detection | IsolationForest on per-position normalised features + a stock-balance rule; scores, plain-English explanations, `detected_by`, validated settings, fixed random state | `backend/tunisovereign_core/ml/anomaly_detection.py` |
| Forecasting | Rolling average, optional trend (≥ 5 full days), day-by-day depletion, risk level, assumptions, observed/forecast kept apart | `ml/forecasting.py` |
| Evaluation | Chronological split, precision/recall/F1/confusion matrix, recall per anomaly kind, contamination sensitivity (analysis only), forecast backtest | `ml/evaluation.py` |
| Data cleaning / DB access | Invalid/incomplete rows skipped; telemetry → hourly records | `ml/records.py`, `ml/db_data.py` |
| MCP tools (5) | `get_medication_stock`, `analyze_medication_anomaly`, `forecast_medication_shortage`, `compare_regional_inventory`, `recommend_stock_redistribution` | `mcp_server/medguard_tools.py`, `mcp_server/tunisovereign_mcp.py` |
| MCP caller identity | Server runs as the owner of a short-lived JWT (`MEDGUARD_MCP_TOKEN`); checked on every call; `manage.py mcp_token` creates it | `mcp_server/tunisovereign_mcp.py`, `…/management/commands/mcp_token.py` |
| Skills (3) | Shortage forecasting, anomaly detection, prescription validation (data-quality rules only) | `agent/skills/medguard_skills.py`, `agent/skills/MEDGUARD_SKILLS.md` |
| Simulator (small extension) | optional `anomaly_plan` argument + new kind `UNEXPECTED_DEPLETION`; defaults unchanged | `simulator/tunisian_simulator.py` |

## 2. ML methods
* **IsolationForest** (100 trees, `contamination=0.02`, `random_state=42`) on four features divided by each position's own normal level: dispensed units, prescriptions, unexplained stock loss, 6-hour dispensed units.
* **Stock-balance rule:** flag stock loss ≥ 3× the normal hourly level and ≥ 1 unit. Added after the first evaluation exposed a blind spot (see §3).
* **Forecast:** `daily demand = average hourly dispensing × 24` over the last **168 h (7 days, default)**; straight-line trend only with ≥ 5 full days (a 72 h window can never reach this, so it assumes flat demand); stock subtracted day by day; risk CRITICAL ≤ 3 d, HIGH ≤ 7 d, MEDIUM ≤ horizon, LOW otherwise, UNKNOWN when data is insufficient.

## 3. Evaluation results actually obtained

Command: `python -m backend.tunisovereign_core.ml.evaluation --days 14 --seed 42` (14 days, 71 positions, 70 % train / 30 % test chronologically, baselines from training only, parameters fixed beforehand).
Rows: training 16,685 · test 7,171 · test anomalies 116 (1.62 %).

**Final configuration (IsolationForest + stock-balance rule):**

| Metric | Value |
|---|---|
| Precision | **0.4585** |
| Recall | **1.0000** |
| F1 | **0.6287** |
| Confusion matrix (rows = truth normal/anomaly, cols = predicted) | `[[6918, 137], [0, 116]]` |
| Recall by kind | ABNORMAL_CONSUMPTION 60/60 · UNEXPECTED_DEPLETION 56/56 |

**First run, IsolationForest alone (before the rule was added) — kept here for honesty:** precision 0.3046, recall 0.5172, F1 0.3834, matrix `[[6918, 137], [56, 60]]`, recall by kind ABNORMAL_CONSUMPTION 60/60 but **UNEXPECTED_DEPLETION 0/56**.
*Cause found by debugging:* in the clean training period "unexplained stock loss" is always exactly 0, so IsolationForest never cuts on that feature and cannot see a loss in the test period. The stock-balance rule (round default 3.0, not tuned on test labels) fixes this and is covered by a regression test.

**Reading the numbers.** Recall 1.0 is easy here because the synthetic anomalies are large and clear. Precision 0.46 means about half of the alarms are false: with `contamination=0.02` the model is set to flag about 2 % of hours, while only 1.6 % are real. Accuracy is deliberately not reported (≈ 98 % for a model that always says "normal").

**Limitations of this evaluation (important).**
* **Not proof of real-world performance.** The data is synthetic; the anomalies are simple and clearly visible. Real data would be harder, and real precision and recall would be lower.
* **Partly circular and optimistic by construction.** We grade the detector on anomalies that we invented with our own simulator. The size of the injected stock loss (6× the normal hourly level) and the rule threshold (3×) were chosen by the same team, and the stock-balance rule was added *after* the first run missed those events (0 of 56). Perfect recall therefore says little.
* **No claim about CNAM.** Nothing here was tested on, or calibrated against, real CNAM, PCT or hospital data.
* What the evaluation does show: the whole pipeline (cleaning → model → chronological split → metrics) runs end to end and is reproducible with the same seed.

**Contamination sensitivity (analysis only — the default was NOT chosen from this table, which would be test-set leakage):**

| contamination | precision | recall | F1 | false positives |
|---|---|---|---|---|
| 0.005 | 0.8227 | 1.0 | 0.9027 | 25 |
| 0.01 | 0.6444 | 1.0 | 0.7838 | 64 |
| 0.02 (default) | 0.4585 | 1.0 | 0.6287 | 137 |
| 0.05 | 0.2642 | 1.0 | 0.4180 | 323 |

A proper way to pick the value is a separate validation period; this is left as future work.

**Forecast backtest** (synthetic; 71 positions; forecast 2 days ahead from the history before the cut and compare with the simulated demand). Both window sizes are reported because the choice matters:

| Window | Trend allowed? | Median abs. % error | Mean abs. % error |
|---|---|---|---|
| **168 h (7 days) — current default** | yes (≥ 5 full days) | 6.35 % | 30.08 % |
| 72 h (3 days) — previous default | no (assumed flat) | **4.76 %** | **19.27 %** |

On this synthetic data the trend made the 2-day forecast **worse** (probably because a 7-day fit extrapolates the quiet-Sunday dip; weekday patterns are not modelled). The default now follows the documented 5-full-day trend rule, as requested, but the team can decide to prefer the flat 72 h window; both numbers come from the same command.

## 4. MCP tools completed
All five tools validate input, use the Week 1 scoping, return `{"ok": false, "error": …}` for mistakes, never return patient data, and say `INSUFFICIENT_DATA` instead of inventing numbers.
* **Real end-to-end check:** the server was started as a real stdio process and called with a real MCP client against the Week 1 database. It listed exactly the five tools; `get_medication_stock` returned the Kasserine metformin positions (SIMULATED); `forecast_medication_shortage` for `KAS-PHA-01-A10BA02` returned risk HIGH (≈ 5.9 days) from 24 recorded hours with the explanation lines; `analyze_medication_anomaly` correctly answered `INSUFFICIENT_DATA` (only 24 of the 48 required hours exist in the Week 1 data); `compare_regional_inventory` returned governorate summaries; `recommend_stock_redistribution` (insulin) returned 3 recommendations marked "RECOMMENDATION ONLY"; invalid input gave a readable error.
* **FastMCP version:** the project uses the FastMCP API (`mcp.server.fastmcp`). `mcp` 2.x renamed it to `MCPServer`, so `mcp>=1.1,<2` is pinned (installed 1.30.0). The first install pulled 2.x and the import silently fell back to the starter's do-nothing shim; our test `test_the_real_fastmcp_library_is_used_and_tools_are_registered` caught it, and the shim's `run()` now raises an error instead of pretending to serve.
* The starter's water tool/resource are no longer *registered* (water-specific); the functions remain importable for the Week 3 agent.
* **Security rules (documented in the code, the guide and the README, and checked by tests):** stdio is the only intended transport (`mcp.run(transport="stdio")`); the whole server runs as one account, so it must never be exposed over HTTP/SSE without request-level authentication; `manage.py mcp_token` lifetimes are capped at **240 minutes** (was 480).

## 5. Tests executed — exact results
Command: `python -m pytest backend -v` → **`238 passed in 193.23s`**, exit code 0 (0 failed, 0 skipped). This is the result after the review round (§9); the count before it was 226.

| File | Tests | Covers |
|---|---|---|
| `test_ml_anomaly.py` | 25 | cleaning invalid rows, spike / stock-loss detection, rule threshold, blind-spot regression, both-checks explanation, determinism, no fraud claims, invalid settings, missing data |
| `test_ml_forecasting.py` | 35 | hand-checkable formula, all risk levels, trend, cap, **defaults consistent with the 5-day trend rule**, insufficient data, invalid input |
| `test_ml_evaluation.py` | 16 | answer-key placement, chronological split (no leakage), confusion matrix consistency, metrics from matrix, per-kind recall, **limitation disclosure in the report**, sensitivity, reproducibility, backtest (both windows), bad input |
| `test_mcp_tools.py` | 52 | each tool: validation, role scoping, missing data, no patient data, hidden internal errors; real FastMCP registration, token owner scoping, expired/garbage tokens, `mcp_token` command incl. **240-minute cap**, **stdio-only rule**, forecast default window and trend |
| `test_skills.py` | 30 | 3 skills incl. 16 validation-rule cases, scope-limited duplicate check, pseudonym never echoed |
| Week 1 regression: `test_auth` 24, `test_rest_scope_crud` 21, `test_grpc_ingest` 10, `test_simulator_e2e` 8, `test_graphql` 6, `test_infrastructure` 5, `test_uml_consistency` 6 | **80** | unchanged counts, all passing |

Test-design mistakes found and fixed along the way (no assertion was weakened): a fragile example hour in two new tests, a wrong expected message, a scenario that had data where "no data" was intended, and the vacuous `or True` assertion that I removed.

## 6. Files
**Modified (5):** `README.md` (Week 2 section added), `.env.example` (placeholder `MEDGUARD_MCP_TOKEN=`), `requirements.txt` (now includes `requirements/week2.txt`), `mcp_server/tunisovereign_mcp.py` (5 new tools, caller identity, warm-up, legacy water tool/resource unregistered, shim fails loudly), `simulator/tunisian_simulator.py` (optional `anomaly_plan`, kind `UNEXPECTED_DEPLETION`).
**New:** `backend/tunisovereign_core/ml/{__init__,records,anomaly_detection,forecasting,evaluation,db_data}.py`, `mcp_server/medguard_tools.py`, `agent/skills/{medguard_skills.py,MEDGUARD_SKILLS.md}`, `backend/tunisovereign_core/management/commands/mcp_token.py`, `requirements/week2.txt`, `docs/{WEEK2_ML_MCP_GUIDE.md,WEEK2_COMPLETION_REPORT.md}`, tests `test_ml_anomaly.py`, `test_ml_forecasting.py`, `test_ml_evaluation.py`, `test_mcp_tools.py`, `test_skills.py`, `week2_helpers.py`.
**Untouched:** Week 1 backend/API/gRPC/GraphQL code, the starter's agent loop, LangGraph, contracts/Web3, dashboard, n8n workflows, and the older `ml_anomaly.py` (still used by the starter dashboard).

## 7. Remaining limitations
1. The synthetic anomalies are simple and large; real-world precision/recall would be lower. Precision depends strongly on `contamination` (see §3); choosing it on a validation period is future work.
2. Week 1 data holds only 24 h per position, so the anomaly tool reports `INSUFFICIENT_DATA` on it; stream ≥ 48 h (`--hours 96`) to see results. The tests use their own data.
3. Forecasts assume no deliveries, no epidemics/holidays and no weekday pattern; the trend needs ≥ 5 full days.
4. `analyze_medication_anomaly` learns "normal" from the same window it scores (self-referenced); a long-running position with a persistent change would look normal.
5. MCP server start-up loads numpy/scikit-learn first (about 25 s on this OneDrive-hosted, slow machine; a few seconds on a normal one). Tokens expire (default 60 min), so a long-lived server needs a new token and restart.
6. The MCP server acts as one account at a time; per-request user identity (e.g. HTTP transport with per-call tokens) is future work.
7. Docker image builds of the app services are still unverified (TLS interception on this network, unchanged from Week 1); everything here ran on the host with PostgreSQL/Redis from Docker.
8. The prescription skill checks data quality and possible duplicates only. It does not and cannot apply official CNAM eligibility rules. Its 50-unit limit is a data-sanity limit chosen by us.
9. `mcp` is pinned below 2.0; moving to `MCPServer` (mcp 2.x) later would need a small adapter.
10. **IsolationForest scores saturate for far out-of-range points.** Trained on a small, clean sample (120 hours), the forest scored a 13× consumption spike 0.664 against a flagging threshold of 0.693 and missed it (found while writing a test in the review round). It does not affect the evaluation (about 16,700 training rows) or the MCP tool (which trains on the window it scores), but a simple ratio rule for consumption, like the stock-balance rule, would be a sensible future addition.
11. The evaluation is partly circular and optimistic (see §3); its metrics are not evidence of real-world or real-CNAM performance.
12. The 7-day default forecast window made the synthetic 2-day backtest worse than the flat 72 h window (§3). Weekday patterns are not modelled.
13. Demand is averaged over the *recorded* hours; real data with gaps (for example missing night hours) would overestimate demand.
14. Validating a prescription that is already stored flags it as a possible duplicate of itself (the skill is meant to run before storing).
15. The default Dockerfile installs only the Week 1 requirements; an MCP container would need `requirements/week2.txt` (Week 4 packaging).

## 8. Commands to run Week 2 locally
```powershell
pip install -r requirements/week2.txt
docker compose up -d db redis
python manage.py migrate
python manage.py seed_tunihara
python -m backend.tunisovereign_core.ml.evaluation --days 14 --seed 42      # evaluation report (no DB needed)
python manage.py mcp_token --username agent_service --minutes 60            # prints a token (keep secret; max 240 minutes)
$env:MEDGUARD_MCP_TOKEN = "<token>"
python -m mcp_server.tunisovereign_mcp                                      # MCP server (stdio only)
python -m pytest backend -q                                                 # all 238 tests
```
Git: nothing was committed or pushed. After your final approval the Week 2 commit can be created on `week-2-ml-mcp`.

## 9. Review round (2026-11-24) — what changed after the final review
Applied exactly the approved items; behaviour of Week 1 is unchanged (the 80 Week 1 tests have identical counts and pass).
1. **Readability:** `forecast_shortage` (109 lines) is now a short orchestrator plus four named helpers (`_estimate_trend`, `_project_daily_demand`, `_days_until_empty`, `_risk_level`); `PrescriptionValidationSkill.execute` (101 lines) is now a short orchestrator plus one method per rule group. Outputs are identical.
2. **Trend default consistency:** the default forecast window is now 168 h (was 72 h), so the default configuration can reach the documented 5-full-day trend rule; the forecast tool, its MCP wrapper and all docs use 168; tests check the defaults and the rule stay consistent. (Side effect on the synthetic backtest: §3.)
3. **Evaluation disclosure:** the limitations are printed in the evaluation output itself (`notes`), and written in the module docstring, the guide, the README and this report; a test checks that the disclosure is present.
4. **MCP token and transport:** token lifetime cap 480 → 240 minutes; stdio stated as the only intended mode (explicit `mcp.run(transport="stdio")`, comment block next to the code, guide, README, `.env.example`, command docstring); a test enforces both.
5. **Minor cleanups:** removed the unused `FEATURE_NAMES` constant and unused test imports; wrapped over-long lines; when both detection checks fire the explanation now also mentions the stock loss; moved mid-file imports to the top of `tunisovereign_mcp.py` and `test_mcp_tools.py`; corrected the stale docstring of the legacy water function.
6. **Left unchanged on purpose:** the duplicate-of-itself behaviour of the prescription skill (documented, pre-storage check) and the default Dockerfile (Week 4 packaging); both are listed in §7.
