# Week 3 guide — LangGraph agent + blockchain audit trail

Track 5 · Tunihara-MedGuard · everything here uses **synthetic data only**, runs **locally**, and never touches a public network.

## 1. What Week 3 adds

| Part | What it does | Main files |
|---|---|---|
| **LangGraph agent** | Answers questions about medication stock and shortages by calling the Week 2 tools and skills | `agent/medguard_agent.py`, `agent/medguard_request.py`, `agent/medguard_answers.py` |
| **Conversation memory** | Saves each conversation in the project's PostgreSQL (LangGraph checkpoints), isolated per user | `agent/medguard_checkpoint.py` |
| **Audit smart contract** | Stores a fingerprint (hash) of each redistribution recommendation so later changes are detected | `contracts/MedGuardAuditTrail.sol` |
| **Web3.py service** | Compiles, deploys, writes and verifies entries on a local chain | `contracts/audit_chain.py` |
| **Django audit service** | Decides who may record, what is hashed, keeps the full record in PostgreSQL | `backend/tunisovereign_core/audit.py` |
| **Commands** | Chat with the agent; deploy the contract | `manage.py ask_medguard`, `manage.py deploy_audit_contract` |

Nothing from Week 1 or Week 2 was changed: the agent and the audit service *use* the existing tools, scoping rules and tables.
(Only `requirements.txt`, `.env.example` and `README.md` received small additions.)

## 2. Architecture

```
 user question
      |
      v
 +-------------------------- LangGraph (agent/medguard_agent.py) --------------------------+
 |  analyze_request -> select_tool --+--> execute_tool --+                                   |
 |                                   |                   +--> interpret_result -> final_response
 |                                   +--> audit_step ----+                                   |
 |                                   +----------------------(no tool needed)----^           |
 +---------------------------------------------------------------------------------------+
      |  runs AS the logged-in user                                  |  saves state after every node
      v                                                               v
 Week 2 tools / skills  ---> Week 1 scoping rules ---> PostgreSQL     PostgreSQL (LangGraph checkpoint tables)
      (mcp_server/medguard_tools.py, agent/skills/medguard_skills.py)
                                                                      audit_step
                                                                         |
                                       backend/.../audit.py  ---------+--+--> PostgreSQL: AgentLoopExecution + OnChainZKReceipt (full record)
                                                                      +-----> contracts/audit_chain.py --> MedGuardAuditTrail.sol (hash only)
```

**Why no language model?** The two "language" steps (understand the question, write the answer) are plain keyword rules
and templates. This is deliberate: the same question always gives the same result, tests are exact, and **no step can
invent a stock value, a forecast or a CNAM rule** — every number in an answer is copied from a tool result.
A language model could later replace `analyze_question` (and the wording functions) without changing the graph.

## 3. The workflow (nodes and edges)

| Node | Job | Edge out |
|---|---|---|
| `analyze_request` | Finds the intent (STOCK, FORECAST, ANOMALY, COMPARE, REDISTRIBUTE, RECORD_AUDIT, VERIFY_AUDIT, CNAM_RULES) and the codes in the question (node code, medication, governorate, ...). A missing medication / node code may be taken from the earlier conversation. | → `select_tool` |
| `select_tool` | Picks the Week 2 tool or skill, checks that all needed values exist, checks audit permissions. If something is missing it writes a question back instead of guessing. | **conditional** (see below) |
| `execute_tool` | Calls the tool/skill **with the user object**, so role and facility scope apply. Errors become safe messages. | → `interpret_result` |
| `audit_step` | Records a remembered recommendation on the blockchain, or verifies an entry. | → `interpret_result` |
| `interpret_result` | Turns the result into an answer using only result values; remembers recommendations for "record recommendation 1". | → `final_response` |
| `final_response` | Saves a short memory (intent + answer, last medication / node code) and clears the big result. | → END |

**The only conditional edge** is after `select_tool` (`route_after_selection`):
`error set` → `interpret_result` (explain / ask for the missing value / refuse) ·
`record_audit` or `verify_audit` → `audit_step` · otherwise → `execute_tool`.
The graph has **no loops**: one question = one pass.

### Which tool answers which question

| Intent (example question) | Reused Week 2 function |
|---|---|
| STOCK — "What is the stock of metformin in Kasserine?" | tool `get_medication_stock` |
| FORECAST — "Will KAS-PHA-01-A10BA02 run out in 14 days?" | skill `ShortageForecastingSkill` (→ `forecast_medication_shortage`) |
| ANOMALY — "Any unusual hours for KAS-PHA-01-A10BA02?" | skill `AnomalyDetectionSkill` (→ `analyze_medication_anomaly`) |
| COMPARE — "Compare metformin between regions" | tool `compare_regional_inventory` |
| REDISTRIBUTE — "Recommend a redistribution of metformin" | tool `recommend_stock_redistribution` |
| CNAM_RULES — "Is this patient eligible for reimbursement?" | **refused**: the project holds no official CNAM rules |

`PrescriptionValidationSkill` is intentionally *not* reachable from chat: it takes patient-pseudonymised prescription data, and
free-text chat should never carry that.

### How the agent uses the MCP tools

The five tools exist once, as plain functions in `mcp_server/medguard_tools.py`. The FastMCP server registers them for
external MCP clients; the agent calls **the same function objects** (a test asserts `TOOLS[name] is medguard_tools.<name>`).
The MCP server runs as *one* service account (token in an environment variable). The agent instead runs the tools
**as the logged-in user**, which is stricter and exactly what the Week 1 scoping rules need. No logic is duplicated.

## 4. Conversation memory and checkpointing

LangGraph saves the graph state after every node (a *checkpoint*). The same **thread id** continues the conversation, even after a restart.

* **Storage:** `PostgresSaver` (package `langgraph-checkpoint-postgres`) in the **same database** as Django. It creates its own tables on first use: `checkpoints`, `checkpoint_blobs`, `checkpoint_writes`, `checkpoint_migrations`. The connection details come from Django's `DATABASES`.
* **Thread id:** `medguard:u<user id>:<conversation name>` (e.g. `medguard:u7:default`). The user id comes from the logged-in account, **never from typed text**. The name (letters, digits, `-`, `_`, max 40) only lets one user keep several conversations.
* **Isolation, two locks:** (1) another user always gets a different thread id; (2) the state stores `owner_user_id`, and `ask()` refuses a thread whose saved owner is not the current user.
* **What is stored:** intents, the last answers (max 10, 2000 characters each), the last medication / node code, and the last recommendations (medication, two facility codes, units, time). **The raw question is never saved** — it is passed to the nodes outside the saved state — so a patient name typed by mistake does not end up in the database. Tests check this.
* **Not stored:** patient data. The tools never return any.

## 5. The smart contract

`contracts/MedGuardAuditTrail.sol` (Solidity 0.8.24, ~60 lines, one contract):

```
recordAudit(bytes32 referenceId, bytes32 dataHash)   only the owner (the deploying account); each reference once; no empty values
getAudit(bytes32 referenceId) -> (exists, dataHash, recorder, recordedAt)
verifyAudit(bytes32 referenceId, bytes32 dataHash) -> bool      true only if the entry exists AND the hash is identical
entryCount, owner, event AuditRecorded(referenceId, dataHash, recorder, recordedAt)
```

**On the blockchain: only a fingerprint.** `referenceId` = SHA-256 of a text like `MGA-1A2B3C4D5E6F`; `dataHash` = SHA-256 of the canonical JSON of
`{reference, medication, from_facility, to_facility, units, recommended_at}`. No patient name, pseudonym, prescription or other personal data.
Entries can never be changed or deleted. The blockchain **does not replace** PostgreSQL: it only proves the database row was not altered afterwards.

### The audit flow

1. A supervisor asks for a redistribution recommendation → the agent numbers the recommendations and remembers them.
2. "record recommendation 1" → `audit_step` → `record_recommendation()`:
   permission check (**REGIONAL_AUDITOR or NATIONAL_ADMIN only**) → validation (units, facilities inside the user's scope, ISO time) → hash → blockchain transaction →
   wait for the **receipt** (`status == 1`) → **read the entry back** and compare the hash → only then save the record in PostgreSQL.
   Any failure says *"NOT recorded"*; success is never claimed without the receipt.
3. PostgreSQL record: reuses the Week 1 tables **`AgentLoopExecution`** (what and in which conversation) and **`OnChainZKReceipt`** (`zk_commitment_hash` = `0x` + SHA-256, `tx_hash`, `block_number`, `network_name`, `is_verified_on_chain`). *Note:* in Week 3 the column named `zk_commitment_hash` holds a plain SHA-256, **not** a zero-knowledge proof.
4. "verify MGA-…" → `verify_recommendation()` recomputes the hash from the PostgreSQL data and asks the chain. If someone edited the database, the answer is **NOT VERIFIED**.
   **Who can see an entry:** a regional auditor only if **both** facilities are in their governorate; the national admin and the agent service see everything. This is done through the existing Week 1 rule (`scoped_agent_executions` filters on the execution's `governorate`): a transfer inside one governorate stores that governorate, a cross-governorate transfer stores the marker `CROSS_GOVERNORATE` (not a real governorate), so no auditor matches it. The REST endpoints `/agent-executions/` and `/zk-receipts/`, GraphQL and the agent therefore all follow the same rule, and `verify_recommendation` re-checks both facilities as a second lock. A hidden entry gives the same message as a missing one.

## 6. Security summary

* Authentication and the role/facility scope of Week 1 are untouched; the agent passes the real user to every tool.
* No new HTTP endpoint. The two commands are local operator tools (the operator picks the account; its rights apply).
* Blockchain input is validated (hash format, units range, text length, ISO time with zone, known facilities in scope).
* The private key comes from `AGENT_PRIVATE_KEY` in the environment only; it is never printed, logged or put in an error. Any `WEB3_RPC_URL` that is not on this machine is refused. No mainnet, no real funds.
* Errors from tools never leak internals; unexpected errors are logged and the user sees a generic message.

## 7. Local setup

```powershell
# from the project folder, with the project virtual environment
pip install -r requirements/week3.txt          # Week 2 + langgraph, web3 (+ eth-tester), py-solc-x, ...
docker compose up -d db redis                  # PostgreSQL (and Redis) as in Week 1
python manage.py migrate
python manage.py seed_tunihara                 # synthetic facilities, medications and demo users
python -c "import solcx; solcx.install_solc('0.8.24')"   # once: downloads the Solidity compiler (also happens automatically on first use)
```

If the compiler download fails with a certificate error on a company/school network, install `truststore` (it is in `requirements/week3.txt`); the code uses it automatically.

**Chat with the agent** (uses the PostgreSQL checkpoints; the user must exist — see `seed_tunihara`; for forecasts and redistribution the simulator must have produced at least 72 h of telemetry, `python -m simulator.tunisian_simulator --mode grpc --hours 96`):

```powershell
python manage.py ask_medguard --username <user> "What is the stock of metformin in Kasserine?" --show-steps
python manage.py ask_medguard --username <user>            # interactive chat, empty line to quit
```

**Optional: a real local blockchain node for the audit trail** (Anvil from Foundry). The automated tests do not need it (they use an in-process test chain).
This path was **not run in the development session** (see the completion report); the commands below follow the tools' documentation.

```powershell
docker run --rm -p 127.0.0.1:8545:8545 ghcr.io/foundry-rs/foundry:latest "anvil --host 0.0.0.0"   # keep it running; it prints dev accounts
# in .env:  WEB3_RPC_URL=http://127.0.0.1:8545   and   AGENT_PRIVATE_KEY=<one of the throw-away dev keys Anvil printed>
python manage.py deploy_audit_contract         # prints the address
# in .env:  CONTRACT_ADDRESS=<printed address>
```
Without `CONTRACT_ADDRESS` the agent works normally and answers *"the audit blockchain is not configured"* if asked to record.
A node restarted without persistence loses its chain: re-deploy and use the new address (old PostgreSQL records then verify as *NOT VERIFIED*, which is correct).

## 8. Tests

```powershell
python -m pytest backend -q                                    # everything: Week 1 + Week 2 + Week 3
python -m pytest backend/tunisovereign_core/tests/test_agent_workflow.py backend/tunisovereign_core/tests/test_agent_checkpoint.py -q
python -m pytest backend/tunisovereign_core/tests/test_audit_chain.py backend/tunisovereign_core/tests/test_audit_service.py backend/tunisovereign_core/tests/test_week3_commands.py -q
```
Run one pytest process at a time. The checkpoint tests need the PostgreSQL container (like the rest of the suite).

| File | Covers |
|---|---|
| `test_agent_workflow.py` | intent/entity recognition, graph nodes and edges, routing, reuse of the real tools, no invented values, access control, error handling, redistribution → record → verify → tamper |
| `test_agent_checkpoint.py` | thread ids, restart persistence, tables in the project's database, per-user and per-conversation isolation, owner lock, raw question not stored |
| `test_audit_chain.py` | the Solidity contract through Web3.py (record, verify, duplicate, owner-only, event), signing path, validation, local-only guard, key never shown |
| `test_audit_service.py` | hashing, who may record, scope, PII not stored, bad input, failed/unconfirmed transactions never stored, tamper detection |
| `test_audit_scope.py` | who may see an audit entry: same-governorate vs cross-governorate transfers, destination/source auditor, global roles, REST = verification, no leakage |
| `test_week3_commands.py` | `ask_medguard` and `deploy_audit_contract` |

## 9. Demonstrating it in the capstone presentation

1. **Show the graph** (section 3) and say *"no language model: nothing can be invented"*.
2. **Scope:** `ask_medguard --username <coop user> "stock of metformin"`, then the same with `<regional auditor>` and `<national admin>` — three different answers from the same question.
3. **Forecast with explanation:** "Will KAS-PHA-01-A10BA02 run out in 14 days?" and point out that the sentences come from the skill result; ask a CNAM question to show the refusal.
4. **Memory:** "stock of metformin", then "compare it between regions" (the answer says what it took from memory). Restart the command and ask again: the conversation is still there.
5. **Blockchain (with Anvil running):** as the auditor: "recommend a redistribution of metformin", "record recommendation 1", then "verify MGA-…" → VERIFIED. Edit the `units` in the stored `public_inputs_json` (Django admin or shell), verify again → NOT VERIFIED.
6. **Without Anvil:** run `python -m pytest backend/tunisovereign_core/tests/test_agent_workflow.py -k "recorded_on_the_chain" -v -s` to show the same flow on the in-process chain.

## 10. Limitations

* The agent understands a fixed set of English questions through keyword rules; unusual phrasing gets the help text, not a guess. French/Arabic/Darja are not handled.
* It is not autonomous: it never changes stock or creates redistribution requests (the Week 2 tool is "recommendation only"), and a human must approve transfers.
* Remembered context is small (last medication and node code; last 10 turns).
* The audit proves **integrity** (data unchanged since recording), not that a recommendation was *correct* or *approved*. Recording is limited to supervisors by our own design choice, not by an official rule.
* If the database save fails after the blockchain accepted an entry, the entry exists on-chain without a PostgreSQL record; the user is told the reference. There is no cleanup (the chain is append-only).
* The local node used for the demo is a throw-away development chain; there is no deployment, no consensus, no real-world trust model.
* The `zk_commitment_hash` column name is inherited from the starter template; it holds a plain SHA-256.
* `agent/langgraph_agent.py` (the older water-quota demo from the starter template) is untouched and is not part of Track 5.
* Test data and demo data are synthetic; nothing here is connected to real CNAM data or APIs.
