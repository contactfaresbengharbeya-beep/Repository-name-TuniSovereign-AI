# Week 2 Guide — Machine Learning and the MCP Server (Track 5 · Tunihara-MedGuard)

All data is **synthetic** (simulator + seed data). Nothing here uses real CNAM, PCT, hospital or patient data, and we
never claim access to any real CNAM system.

## 1. Architecture

```text
 PostgreSQL telemetry (Week 1)                       Synthetic simulator (Week 1)
        |                                                    |
        v                                                    v
 ml/db_data.py ──► ml/records.py ◄── ml/evaluation.py (labelled synthetic data, no DB)
                      | clean HourlyRecords
        +-------------+--------------+
        v                            v
 ml/anomaly_detection.py       ml/forecasting.py          (pure Python + numpy + scikit-learn, no Django)
        |                            |
        +-------------+--------------+
                      v
        mcp_server/medguard_tools.py     5 plain tool functions: validate input, apply scope, return dicts
              |                       \
              v                        v
 mcp_server/tunisovereign_mcp.py     agent/skills/medguard_skills.py   (3 skills, used by the Week 3 agent)
 (FastMCP wrappers, run as the JWT owner)
```

* `backend/tunisovereign_core/ml/` — the ML code. Only `db_data.py` touches the database.
* `mcp_server/medguard_tools.py` — the five tools as ordinary functions `tool(user, ...) -> dict`.
* `mcp_server/tunisovereign_mcp.py` — registers the tools with FastMCP and identifies the caller.
* The Week 1 layers (REST, GraphQL, gRPC, JWT, scoping) are unchanged. The simulator got one optional argument (`anomaly_plan`) and one new anomaly kind (`UNEXPECTED_DEPLETION`) so that evaluation data can carry hidden labels.

## 2. ML workflow (what happens to the data)

1. **Collect.** Telemetry rows (`STOCK_LEVEL`, `DISPENSED_UNITS`, `RX_COUNT`) are read for one medication position.
2. **Clean.** `make_hourly_records` groups the rows into one record per hour. Rows with NaN, negative or non-numeric values are skipped, and so are hours where one of the three metrics is missing. We never train on invalid records and never guess missing numbers.
3. **Check there is enough data.** Fewer than 48 clean hours (anomaly detection) or 24 hours (forecasting) gives `INSUFFICIENT_DATA`, not a made-up answer.
4. **Model.** Anomaly detection and forecasting, explained below.
5. **Explain.** Every result carries a plain-English explanation, and the forecast lists its assumptions.

## 3. Anomaly detection

**IsolationForest in simple English.** It builds many random decision trees. Each tree keeps cutting the data with
random questions until every point is alone. A normal point sits in a crowd and needs *many* cuts; an unusual point is far
from the crowd and needs *few*. The average number of cuts becomes the anomaly score (fewer cuts = more unusual).

**Features** (each divided by the position's own *normal level*, so a clinic and a hospital are comparable; 1.0 = normal):
1. units dispensed this hour, 2. prescriptions this hour, 3. stock that vanished *without* being dispensed, 4. units dispensed over the last 6 hours.
Only the past of each hour is used.

**Second check — the stock-balance rule.** Stock cannot fall by more than what was dispensed. If it does, by at least 3× the normal hourly level (and at least 1 unit), the hour is flagged. We added this rule because our own evaluation showed a blind spot: if no stock loss ever happened in the training data, the "unexplained loss" feature never varies and IsolationForest cannot learn to cut on it (first evaluation: 0 of 56 depletion hours found). Each result says which check found it (`detected_by`).

**Parameters** (class `DetectorSettings`, all validated): `n_estimators=100`, `contamination=0.02` (share of hours we *expect* to be unusual), `random_state=42` (same data → same answer), `min_training_rows=48`, `stock_loss_ratio_threshold=3.0`.

**Output per hour:** `anomaly_score` (≈0.35–0.45 normal, >0.5 unusual, >0.6 strongly unusual), `is_unusual`, `kind_hint`
(`UNUSUAL_CONSUMPTION`, `ABNORMAL_DISPENSING_ACTIVITY`, `UNEXPECTED_STOCK_DEPLETION`), `explanation`, observed numbers, `detected_by`.

**An anomaly is a warning for a human, not proof of fraud.** Epidemics, new clinics or data errors look the same.

**Known limitation of IsolationForest.** Its score *saturates* for points far outside the range seen in training: a huge spike does not get a proportionally higher score. When the forest is trained on a **small, clean** sample, the flagging threshold can end up above the score of an extreme spike, which is then missed (we observed a 13× spike scoring 0.664 against a threshold of 0.693 when training on 120 clean hours). In our two uses this does not bite: the evaluation trains on about 16,700 rows, and the MCP tool trains on the same window it scores (so the spike is part of the training data). Treat the forest as one signal, and consider adding a simple ratio rule for consumption (like the stock-balance rule) in a later version.

## 4. Shortage forecasting

Formula (`ml/forecasting.py`, simple and explainable, no deep learning):

1. `daily demand = average dispensed units per recorded hour × 24`, using the last `window_hours` (**default 168 = 7 days**).
2. **Trend:** with at least 5 *full* days, fit a straight line through the daily totals; its slope is the change in units per day. With fewer days demand is assumed flat, and the explanation says so. The default 7-day window can contain 5 full days, so a trend is used when a week of data exists. A shorter window such as 72 hours (3 days) can **never** contain 5 full days, so it never uses a trend (the forecast then says "assumed flat"). Tests check that the defaults and this rule stay consistent.
3. **Projection:** demand on day *d* = `last fitted daily demand + slope × d`, never below 0 and never above 3× today's level.
4. **Depletion:** subtract the projected demand from the stock day by day; the day it reaches zero gives `days_remaining` and `estimated_depletion_date`.
5. **Risk:** `CRITICAL` ≤ 3 days, `HIGH` ≤ 7, `MEDIUM` ≤ forecast horizon, otherwise `LOW`; `UNKNOWN` when data is insufficient.

**Assumptions (returned with every result):** no new delivery arrives (we have no delivery plan), the future looks like the recent past, epidemics/holidays are not modelled.
**Observed vs forecast:** the result has separate `observed` (current stock, stock time, hours of history) and `forecast` blocks; synthetic rows are labelled `data_origin: SIMULATED`.

## 5. Evaluation methodology

Run: `python -m backend.tunisovereign_core.ml.evaluation --days 14 --seed 42` (no database needed).

* The simulator hides labelled anomaly windows (consumption spikes and unexplained stock loss). Labels grade the model; they never train it.
* **Chronological split:** first 70 % of time = training, last 30 % = test. No shuffling, so the future never leaks into training.
* Normal levels are learned from the training part only; features use only past values.
* Parameters are fixed in advance, not tuned on the test data. A *contamination sensitivity table* is printed as analysis only.
* Metrics: **precision, recall, F1, confusion matrix** for the "unusual hour" class. **Accuracy is deliberately not reported** because only ~1.6 % of hours are anomalies (a model saying "always normal" would score ~98 %): this is the class-imbalance problem.
* A separate **forecast backtest** compares forecast demand with the simulated demand of the next 2 days.

Actual results are in `docs/WEEK2_COMPLETION_REPORT.md`.

> **⚠ These metrics are NOT proof of real-world performance, and must never be presented as evidence about real CNAM, PCT or hospital data.**
> * The data is synthetic and the anomalies are simple and clearly visible, so real-world performance would be lower.
> * The evaluation is **partly circular**: we grade the detector on anomalies that *we* invented with *our own* simulator. The size of the injected stock loss (6× the normal hourly level) and the rule threshold (3×) were chosen by the same team, and the stock-balance rule was added **after** a first run missed those events (0 of 56). So recall is optimistic by construction.
> * The `contamination` default (0.02) was fixed before looking at test results. The sensitivity table is analysis only.
> * What the numbers do show: the pipeline (data → cleaning → model → metrics) works end to end and is reproducible.
>
> The forecast backtest is reported for two window sizes, because the choice matters: with the 168-hour default (trend allowed) the median error was 6.35 % (mean 30.08 %); with a flat 72-hour window it was 4.76 % (mean 19.27 %). On this synthetic data the trend made the 2-day forecast *worse*, probably because it extrapolates the quiet-Sunday dip. The default follows the documented 5-day trend rule; the team may decide to prefer the flat window.

## 6. MCP tools

Server: `mcp_server/tunisovereign_mcp.py` (FastMCP from `mcp>=1.1,<2`). Every tool returns a dictionary with `ok`; mistakes give `{"ok": false, "error": "..."}`.
All tools respect Week 1 scoping: COOP_MEMBER = own facility, REGIONAL_AUDITOR = own governorate, NATIONAL_ADMIN / AGENT_SERVICE = all. They never return patient information.

| Tool | Inputs | Returns |
|---|---|---|
| `get_medication_stock` | `node_code`, `facility_code`, `medication` (ATC code or name), `governorate`, `limit` (1–200) | positions with current stock, reorder threshold, `below_reorder_threshold`, stock time, `data_origin` |
| `analyze_medication_anomaly` | `node_code`, `lookback_hours` (24–720), `contamination` (0–0.5) | `status`, unusual hours with score, kind, explanation, `detected_by`, disclaimer |
| `forecast_medication_shortage` | `node_code`, `horizon_days` (1–90), `window_hours` (24–720, **default 168**) | `observed`, `forecast`, `risk_level`, `explanation`, `assumptions` |
| `compare_regional_inventory` | `medication` (required), `governorate`, `window_hours` | per-facility stock, daily demand, days of cover, `demand_spike`; per-governorate summary |
| `recommend_stock_redistribution` | `medication` (required), `governorate`, `low_cover_days` (7), `target_cover_days` (14), `window_hours` | suggested transfers (from, to, units, reason), unmet needs, excluded positions. **Recommendation only — nothing is created or changed.** |

**Who is calling?** The MCP server acts as one account, identified by a short-lived JWT in `MEDGUARD_MCP_TOKEN`:

```powershell
python manage.py mcp_token --username agent_service --minutes 60     # prints a token; keep it secret (maximum 240 minutes)
$env:MEDGUARD_MCP_TOKEN = "<token>"
python -m mcp_server.tunisovereign_mcp                                # stdio server
```
The token is verified on every call (signature, expiry, user still active). Without a valid token every tool answers "Not authenticated".
Start-up takes a few seconds because numpy and scikit-learn are loaded before the server accepts requests.

**Security rules for the MCP server**
* **Stdio is the only intended transport.** The server is started with `mcp.run(transport="stdio")` by one trusted program (for example the agent) on the same machine.
* **The whole server runs as ONE account**, so every client that can reach it acts as that account. **Do not expose it over HTTP/SSE or on a network port unless request-level authentication is added first** (a token checked on every single request, per client).
* **Token lifetime is capped at 240 minutes (4 hours)** by `manage.py mcp_token`; the normal login token lasts 15 minutes. Prefer short lifetimes (the default is 60).
* `mcp_token` skips the password step, so anyone who can run it (shell and database access) can act as any active user. That is no new power (they already have the database), but run it only on a machine you trust, and never commit or log a token.

The old water tool and resource of the starter template are no longer registered (water-specific, misleading for medication stock); the Python functions remain importable for the Week 3 agent.

## 7. How to run and test

```powershell
pip install -r requirements/week2.txt          # Week 1 + scikit-learn, numpy, mcp<2
docker compose up -d db redis ; python manage.py migrate ; python manage.py seed_tunihara
python -m backend.tunisovereign_core.ml.evaluation --days 14 --seed 42      # evaluation report
python -m pytest backend -q                     # Week 1 regression + Week 2 tests together
python -m pytest backend/tunisovereign_core/tests/test_ml_anomaly.py backend/tunisovereign_core/tests/test_ml_forecasting.py backend/tunisovereign_core/tests/test_ml_evaluation.py backend/tunisovereign_core/tests/test_mcp_tools.py backend/tunisovereign_core/tests/test_skills.py -q   # Week 2 only
```

## 8. Limitations of the synthetic dataset

* Demand is generated from simple rules (opening hours, a Sunday dip, mild seasonality). Real demand has epidemics, shortages, delivery delays and reporting errors.
* The injected anomalies are clearly visible (4× consumption, 25 % of daily demand lost per hour). Real anomalies are subtler, so real precision and recall would be lower.
* The simulator data of Week 1 covers only 24 hours per position by default, so anomaly detection reports `INSUFFICIENT_DATA` there; stream at least 48 hours (`--hours 96`) to see anomaly results.
* Forecasts assume no deliveries and ignore weekday patterns. The trend needs at least 5 full days.
* Subsidy status and demand figures are illustrative; nothing is calibrated against CNAM or PCT statistics.
* Demand is averaged over the hours that were *recorded*. If real data had gaps (for example missing night hours), the estimate would be too high. The simulator records every hour.
* The evaluation is partly circular and optimistic (see §5). Do not quote its numbers as real-world performance.
