# Tunihara-MedGuard Skills (Week 2)

Code: `agent/skills/medguard_skills.py` · Tests: `backend/tunisovereign_core/tests/test_skills.py`

A **skill** is a small, named procedure with fixed steps and a structured result. The Week 3 agent will call
them. All skills run **as a user** (`execute(user, ...)`), so the Week 1 role and facility rules always apply.
They reuse the functions in `mcp_server/medguard_tools.py`, so each calculation exists only once.
(The older water/Darja/ZK skills in `tunisovereign_skills.py` are from the starter template and are untouched.)

Every result has: `skill`, `ok`, `steps` (what was done), and `error` (readable text) when `ok` is `False`.

---

## Skill 1 — `ShortageForecastingSkill`

**Purpose:** tell a planner how long the stock of one medication position will last.

**Inputs:** `user`, `node_code` (example `KAS-PHA-01-A10BA02`), `horizon_days` (1–90, default 14).

**Validation rules**
* `node_code` must look like a node code and must be visible to the user (out-of-scope = same message as "does not exist").
* `horizon_days` must be a whole number between 1 and 90.
* At least 24 recorded hours are needed, otherwise the status is `INSUFFICIENT_DATA` and **no numbers are invented**.

**Steps:** 1) validate input → 2) read current stock → 3) calculate daily demand and days remaining → 4) translate the risk level into advice.

**Data window:** the last 7 days (168 hours) by default. A demand trend is used only when at least 5 full days exist; otherwise the result says "assumed flat". (A 72-hour window can never contain 5 full days.)

**Output:** `stock` (observed), `forecast` (observed values and forecast values kept in separate blocks, plus the
step-by-step `explanation` and the `assumptions`), `risk_level` (`CRITICAL` ≤ 3 days, `HIGH` ≤ 7, `MEDIUM` ≤ horizon, `LOW`, `UNKNOWN`), `recommended_action`.

**Errors:** `ok: False` with a message for bad input or an unknown / not visible node.

---

## Skill 2 — `AnomalyDetectionSkill`

**Purpose:** find unusual consumption, dispensing or stock movements of one position.

**Inputs:** `user`, `node_code`, `lookback_hours` (24–720, default 168 = one week).

**Validation rules:** same node rules as above; at least 48 clean hourly records are required (otherwise `INSUFFICIENT_DATA`).

**Steps:** 1) validate → 2) load clean hourly records (invalid rows and incomplete hours are skipped) →
3) learn this position's normal behaviour with IsolationForest → 4) flag unusual hours and explain them (plus the
stock-balance rule) → 5) add guidance for reading the scores.

**How to read the anomaly score:** about 0.35–0.45 is normal; above about 0.5 an hour is unusual; above about 0.6 it is
strongly unusual. Higher always means "more different from this position's normal behaviour". Each anomaly also says
`detected_by`: `isolation_forest`, `stock_balance_rule` or `both`. The rule flags stock that disappeared without
being dispensed, even when the forest has never seen such a loss during training.

**Output:** `status`, `unusual_hours`, `anomalies` (timestamp, score, `kind_hint`, plain-English `explanation`,
observed numbers), `needs_human_review`, `guidance`, `disclaimer`.

**Important:** a flagged hour is a reason to *look*, never proof of fraud or wrongdoing.

**Errors:** `ok: False` with a message (bad input, not visible). Too little data is **not** an error: it returns `INSUFFICIENT_DATA`.

---

## Skill 3 — `PrescriptionValidationSkill`

**Purpose:** check that a synthetic, pseudonymised prescription record is complete and consistent *before* it is
stored, and warn about a possible duplicate. **It does not apply official CNAM eligibility rules** (we do not have
them); it only checks data quality that our own data model supports.

**Inputs:** `user` and a dictionary `prescription` with `facility_code`, `atc_code`, `issued_at` (ISO date-time with
time zone), `patient_pseudonym` (64 lowercase hex characters), `quantity_units`, `cnam_coverage_category`, and optionally
`eligibility_valid_until` (`YYYY-MM-DD`).

**Validation rules** (code → severity)

| Code | Severity | Rule |
|---|---|---|
| `MISSING_FIELD` | error | a required field is missing |
| `BAD_PSEUDONYM` | error | not a 64-char lowercase hex pseudonym (real names / ID numbers are never accepted) |
| `UNKNOWN_FACILITY` | error | facility does not exist **or is outside the user's scope** |
| `UNKNOWN_MEDICATION` | error | ATC code not in the catalogue |
| `BAD_QUANTITY` | error | not a number above 0 and at most 50 (a data-sanity limit chosen by our team, **not** an official rule) |
| `BAD_DATE` / `FUTURE_ISSUE_DATE` | error | `issued_at` unreadable, without time zone, or in the future |
| `BAD_COVERAGE_CATEGORY` | error | not one of the categories stored in the project |
| `ELIGIBILITY_EXPIRED` | error | `eligibility_valid_until` is before the issue date |
| `NOT_COVERED` | warning | record marked as not covered |
| `ELIGIBILITY_UNKNOWN` | warning | no `eligibility_valid_until` given |
| `POSSIBLE_DUPLICATE` | warning | same pseudonym + same medication within 3 days (only among prescriptions the user may see) |

**Steps:** 1) check required fields → 2) look up facility and medication → 3) check quantity and dates →
4) check the eligibility snapshot → 5) look for a possible duplicate → 6) build the verdict.

**Output:** `is_valid` (no errors), `needs_review` (warnings present), `issues` (code, severity, message),
`patient_pseudonym_prefix` (first 8 characters only), `duplicate_check_scope`, `disclaimer`. Nothing is stored.

**Errors:** `ok: False` only if the caller is not authenticated or the input is not a dictionary. Rule problems are listed in `issues`.
