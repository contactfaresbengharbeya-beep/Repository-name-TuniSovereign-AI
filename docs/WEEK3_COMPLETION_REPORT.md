# Week 3 completion report — LangGraph agent + blockchain audit trail

Track 5 · Tunihara-MedGuard · branch `week-3-langgraph-blockchain` (based on Week 2 commit `a5a497e`) · **uncommitted, awaiting review**.
Explanation for students: [`WEEK3_LANGGRAPH_BLOCKCHAIN_GUIDE.md`](WEEK3_LANGGRAPH_BLOCKCHAIN_GUIDE.md).

## 1. What was implemented

| Objective | Result |
|---|---|
| LangGraph agent | A real `StateGraph` with 6 nodes (`analyze_request`, `select_tool`, `execute_tool`, `audit_step`, `interpret_result`, `final_response`), one conditional edge, no loops. Reuses the Week 2 tools and skills; runs them **as the logged-in user** so Week 1 roles and facility scoping apply. |
| No invented content | The language steps are deterministic rules/templates, not a language model. Every number in an answer is copied from a tool result; CNAM questions are refused (no official rules exist in the project). |
| Memory / checkpointing | `PostgresSaver` in the project's own PostgreSQL. Thread id `medguard:u<user id>:<name>`; saved owner is checked as a second lock; the raw question is never saved. |
| Blockchain | Solidity contract `MedGuardAuditTrail` (hash-only, owner-only writes, one entry per reference), Web3.py service, deployment command, Django audit service. Local chain only. |
| Database vs chain | The full record stays in PostgreSQL (reusing the Week 1 tables `AgentLoopExecution` and `OnChainZKReceipt`; **no model or migration change**). The chain holds only a SHA-256 fingerprint; tampering with the database is detected on verification. |
| Security | See section 5. |
| Tests | 148 new tests; full regression 386 passed (section 4). |
| Documentation | The guide and this report; README section; `.env.example` and `requirements` updated. |

## 2. Files

**Created (19)**
`agent/medguard_agent.py`, `agent/medguard_request.py`, `agent/medguard_answers.py`, `agent/medguard_checkpoint.py` ·
`contracts/MedGuardAuditTrail.sol`, `contracts/audit_chain.py` ·
`backend/tunisovereign_core/audit.py` ·
`backend/tunisovereign_core/management/commands/ask_medguard.py`, `.../deploy_audit_contract.py` ·
tests: `test_agent_workflow.py`, `test_agent_checkpoint.py`, `test_audit_chain.py`, `test_audit_service.py`, `test_audit_scope.py`, `test_week3_commands.py`, `week3_helpers.py` ·
`requirements/week3.txt` · `docs/WEEK3_LANGGRAPH_BLOCKCHAIN_GUIDE.md`, `docs/WEEK3_COMPLETION_REPORT.md`

**Modified (3, none of them Week 1/2 source code)**
`requirements.txt` (now includes `requirements/week3.txt`; the loose langgraph/web3/py-solc-x lines moved there) ·
`.env.example` (Week 3 comments for the local blockchain variables; placeholders only) · `README.md` (Week 3 section).

Not touched: all Week 1 and Week 2 source files, models, migrations, `agent/langgraph_agent.py` (old water-demo from the starter template), the `week2-wip` worktree.

## 3. How to run Week 3 locally

```powershell
pip install -r requirements/week3.txt
docker compose up -d db redis
python manage.py migrate ; python manage.py seed_tunihara
python manage.py ask_medguard --username <user> "What is the stock of metformin in Kasserine?" --show-steps
python manage.py deploy_audit_contract          # optional, needs a LOCAL node in WEB3_RPC_URL (see the guide)
python -m pytest backend -q
```

## 4. Test results (actually executed)

Command: `python -m pytest backend -q` (project virtual environment, a single pytest process, PostgreSQL container running).

| | |
|---|---|
| **Passed** | **396** |
| **Failed** | 0 |
| **Skipped** | 0 |
| Duration | 121.39 s (pytest) / about 128 s wall clock |

(An earlier full run, before the audit-visibility fix described in section 5, gave 386 passed.)

Breakdown: **238** existing Week 1 + Week 2 tests (the same 238 that passed before Week 3, all still passing) + **158** new Week 3 tests:

| File | Tests |
|---|---|
| `test_agent_workflow.py` (graph, routing, tool reuse, access control, errors, no invented values, record/verify/tamper) | 52 |
| `test_agent_checkpoint.py` (PostgreSQL persistence, thread ids, isolation, owner lock) | 22 |
| `test_audit_chain.py` (contract + Web3.py service on an in-process chain) | 33 |
| `test_audit_service.py` (hashing, permissions, scope, PII, failed transactions, tamper detection) | 36 |
| `test_audit_scope.py` (who may see an audit entry, REST and verification) | 10 |
| `test_week3_commands.py` (the two commands) | 5 |

Extra checks done during development:
* **Mutation check:** temporarily making thread ids user-independent and temporarily letting every role record audit entries made 8 targeted tests fail (3 checkpoint isolation, 4 role, 1 agent); both changes were reverted.
* A first run of the checkpoint tests **hung** (a lock conflict in my own test fixture: the test read LangGraph tables through Django's open transaction while the clean-up wanted an exclusive lock). The process was stopped, the tests now read through the saver's own connection and use a 10 s lock timeout; no production code was involved.

## 5. Security checks

* Authentication, roles and facility scoping unchanged; tools receive the real user. Tests: coop members only see their facility, auditors their governorate, admin everything; hidden and non-existent positions give the same message.
* Recording audit entries: only `REGIONAL_AUDITOR` and `NATIONAL_ADMIN` (our design choice, documented); facilities must be inside the caller's scope; anonymous/inactive users refused.
* Inputs validated (hash format, units, text length, ISO time with zone, same-facility, bad types); extra fields (e.g. a patient name) are ignored and never stored or hashed.
* **No success claim without proof:** a transaction counts only if the receipt status is 1 and a read-back of the chain matches the hash; otherwise *"NOT recorded/confirmed"* and nothing is stored (tests with a dead chain and a lying chain).
* Private key from `AGENT_PRIVATE_KEY` only; not in `repr`, errors or logs (tested); no key in any new file (scan clean). Non-local `WEB3_RPC_URL` is refused. No mainnet, no real funds.
* **Audit-entry visibility (fixed after the final review):** an auditor sees an entry only if **both** facilities are in their governorate; global roles see all. Cross-governorate entries are stored with the marker governorate `CROSS_GOVERNORATE`, so the existing Week 1 filter used by `/agent-executions/`, `/zk-receipts/` and GraphQL hides them from every auditor, and `verify_recommendation` re-checks both facilities. Reverting the fix makes 5 of the 10 `test_audit_scope.py` tests fail. No Week 1 file changed.
* No new HTTP endpoint (the commands are local operator tools).
* Raw questions are not stored in checkpoints (tested through the repository API and a SQL search).

## 6. Known limitations and things NOT verified

* **A real local node (Anvil) was not run.** Starting it needs a third-party container image; the permission system blocked that action, so I did not work around it. The HTTP/Anvil path (`WEB3_RPC_URL` + `deploy_audit_contract` against a live node) is therefore **untested end to end**. What *is* tested: the contract and service on an in-process test chain, the private-key signing branch, and the refusal of non-local or unreachable nodes. Please try it once (guide, section 7) before the demo.
* `ask_medguard` was tested through the test database only; it was **not run against your development database** (it would create the LangGraph tables there on first use).
* Keyword-based understanding: a fixed set of English phrasings; no French/Arabic/Darja; no language model.
* The audit proves integrity of a recommendation, not that it was correct or approved.
* If the PostgreSQL save fails after the chain accepted an entry, the entry exists only on-chain (the user is told the reference).
* `zk_commitment_hash` (inherited column name) holds a plain SHA-256, not a zero-knowledge proof.
* The Solidity compiler (solc 0.8.24) is downloaded once on first use; on a network that intercepts TLS this needed `truststore` (already in `requirements/week3.txt`). The development machine has it cached in the user profile.

## 7. Week 1 and Week 2 status

Intact. No Week 1/Week 2 source file, model or migration was modified (`git diff` shows only `.env.example`, `README.md`, `requirements.txt`). All 238 previous tests pass in the full run; the five MCP tools and the three skills are called through their existing functions.

## 8. Environment and Git

* Dependencies installed into the project virtual environment (untracked): `langgraph 1.2.24`, `langgraph-checkpoint-postgres 3.2.1`, `psycopg-pool 3.3.3`, `web3 8.0.0` (+ `eth-tester 0.14.0b1`, `py-evm 0.12.1b1`), `py-solc-x 2.1.0`. `pip check`: no broken requirements.
* Outside the repository, at your explicit request: `C:\Users\fares\.claude\settings.json` received `"worktree": {"bgIsolation": "none"}` so edits could be made in this folder.
* Branch `week-3-langgraph-blockchain` at `a5a497e` (local fast-forward from `week-2-ml-mcp`; the remote branch of the same name still points to the Week 1 commit). Working tree: 3 modified + 19 new files, **nothing staged, nothing committed, nothing pushed**. The `week2-wip` worktree was not touched.
