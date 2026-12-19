# Site Studio Agent Orchestrator

A standalone FastAPI orchestration service for the Site Studio capstone. It coordinates six
specialized LangGraph agents and uses the locally hosted Ollama model through its HTTP API. The
supported generated-app target is fixed to **Vue.js + FastAPI + PostgreSQL** (the stack selected
from the problem-statement/stack clarification). Requests that explicitly ask for another framework
are rejected before a model call.

This folder contains orchestration only. It does not implement the IDE, workspace service, generated
application, export UI, or isolated build service.

## What is implemented

- Supervisor, architecture, code-generation, testing, debugging, and code-quality nodes.
- All six agent instruction templates use the CO-STAR structure: Context, Objective, Style, Tone,
  Audience, and Response.
- Human approval pauses before generation and before accepting a candidate, using persistent
  LangGraph SQLite checkpoints.
- Typed Pydantic contracts for plans, generated patches, manual checks, and quality findings.
- One repair cycle by default (maximum two); cancellation, restart recovery, and event sequence numbers.
- Per-model-call timeout, bounded concurrency, and a configurable whole-run deadline. No output-token
  limit is sent to Ollama.
- Idempotent `POST /v1/runs` requests. Reusing a key with a different body returns HTTP 409.
- Explicit supported-stack gate, patch-path validation, dependency allowlists, and bounded patch sizes.
- The Python dependency allowlist includes `python-multipart` for FastAPI form and file-upload routes.
- SQLite persistence for run state, idempotency records, and sanitized progress events.
- Live progress heartbeats keep the UI current during long model calls. The UI shows task status and
  actions, not private model reasoning or raw generated tokens.
- A fixed five-task baseline dataset in `benchmark/tasks.json`.

## Safety and verification boundary

Generated code is treated as untrusted text. The orchestration service does **not** run generated
shell commands, install generated dependencies, launch a generated app, or access a generated
database. The testing node performs static checks only (required files, approved dependencies,
authorized paths, Vue manifest, and Python syntax); it labels runtime and persistence checks as
`not_run`. The manual browser checklist is a plan, not evidence that a browser test passed.

An accepted candidate is **not export eligible**. Before claiming a passing build or enabling export,
connect a separate disposable runner that enforces the PDF's no-egress, resource-limit, isolated
database, API/browser-test, and teardown requirements. This deliberate boundary avoids executing
model output on the i3 laptop.

The local SQLite store is suitable for the single-machine orchestration prototype, not a substitute
for the problem statement's production PostgreSQL/Redis platform storage and distributed job queue.
Project membership/role authorization, an isolated build service, full OpenTelemetry/LangSmith
integration, and a production deployment are separate integration tasks.

## Model setup

1. Install and start Ollama locally, then confirm `qwen2.5-coder:7b` is available.
2. All six agents share the configurable `OLLAMA_MODEL`; the default is `qwen2.5-coder:7b`.
   The default server is `OLLAMA_BASE_URL=http://localhost:11434`.
   Override them in `.env` only if your local Ollama server uses a different address or model.
3. This adapter calls Ollama's `/api/chat` endpoint and requests schema-constrained JSON. It does
   not set `num_predict`, so generation is not capped by an application token limit.
4. `OLLAMA_THINK=false` (the default) asks supported Ollama models to skip extended reasoning for
    faster structured responses. Set it to `true` in `.env` if you prefer the model's default
    reasoning behavior. Restart the API after changing `.env`.

The adapter retries transient HTTP 502/503/504 responses twice.

The API binds to `127.0.0.1` by default. In `APP_ENV=production`, `API_KEY` is required. Do not
expose this prototype publicly without adding project-scoped authorization and TLS.

## Run on Windows

From this directory, in PowerShell:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
# Optional: copy .env.example to .env to override the local Ollama defaults.
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/docs` for the typed API contract. State and checkpoints are stored in
`state/` and are excluded from source control.

Open `http://127.0.0.1:8000/mock/` for the agent test UI. Enter a prompt to submit a real run,
watch progress, approve or reject the plan and candidate, and inspect generated file contents.
The UI displays generated source as text; it does not execute or preview generated applications.
If `API_KEY` is configured, enter it in the UI's API key field.

Run the focused tests:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## API flow

1. `POST /v1/runs` with `Idempotency-Key` returns HTTP 202 and a run ID.
2. `GET /v1/runs/{run_id}/events?after=0` streams ordered progress events; reconnect with the last
   event sequence as `after`.
3. `GET /v1/runs/{run_id}` returns the current plan, candidate, checks, and quality review.
4. Approve or reject the plan with `POST /v1/runs/{run_id}/plan-approval`. An edited Pydantic plan
   may be supplied in the same request.
5. Review the generated candidate with `POST /v1/runs/{run_id}/review`.
6. `POST /v1/runs/{run_id}/cancel` requests cancellation.

All endpoints accept `X-API-Key` when `API_KEY` is configured. Event payloads contain stage/status
and bounded metadata, not prompt or source text. Progress events report orchestration actions; they
do not expose the model's private reasoning.

## Graph and capstone mapping

`supervisor -> architecture -> plan approval -> code generation -> testing -> (debugging -> testing)* -> code quality -> candidate approval`

| Problem-statement evidence | Current implementation |
| --- | --- |
| Six specialized LangGraph roles | Six explicit graph nodes/prompts |
| Approved plan and human review | Two resumable graph interrupts |
| At most two repair attempts | Runtime cap, hard-clamped to 2 |
| Idempotency and reconnectable progress | SQLite key/body hash and ordered SSE events |
| Persisted graph checkpoints | LangGraph SQLite checkpoint saver |
| Supported stack restriction | Request gate plus patch dependency/path allowlists |
| Safe execution and build evidence | Static-only verification; isolated runner remains required |
| LangSmith trace and cost evidence | Not implemented; do not claim remote traces or token/cost measurements |
| Five fixed evaluation tasks | `benchmark/tasks.json`; evaluation execution/reporting remains to be connected |

`benchmark/tasks.json` records the same five app categories and CRUD/persistence/input checks as
the assignment. Score initial and repaired candidates with a real isolated build/test service before
reporting task-level pass rates.
