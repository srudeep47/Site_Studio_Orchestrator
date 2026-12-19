# Site Studio Agent Orchestrator

A standalone FastAPI orchestration service for the Site Studio capstone. It coordinates six
specialized LangGraph agents and uses the locally hosted Ollama model through its HTTP API. The
supported generated-app target is fixed to **Vue.js + FastAPI + PostgreSQL** (the stack selected
from the problem-statement/stack clarification). Requests that explicitly ask for another framework
are rejected before a model call.

This folder contains orchestration, a mock IDE, generated-app preview and ZIP download flows, and
bounded Daytona verification. It does not provide durable cloud project storage, production
authorization, or a production Azure execution service. See
`docs/DAYTONA_LANGGRAPH_INTEGRATION.md` for the integration details.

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
- Static checks followed by disposable Daytona verification: frontend build, backend import, and
  generated backend pytest suite, with categorized failures routed to bounded repair.
- An OpenAI-shaped `GET /v1/models` response listing the configured `OLLAMA_MODEL`, without making a
  provider request just to enumerate the local configuration.
- A separate persistent Daytona preview: Vite and FastAPI run together on ports 5173 and 8000, with
  SQLite preview data and a signed URL shown in the mock IDE's **Live preview** tab.
- A fixed, command-free `sandbox.json` launch profile; it cannot provide shell commands or secrets.
- The Python dependency allowlist includes `python-multipart` for FastAPI form and file-upload routes.
- SQLite persistence for run state, idempotency records, and sanitized progress events.
- Live progress heartbeats keep the UI current during long model calls. The UI shows task status and
  actions, not private model reasoning or raw generated tokens.
- A fixed five-task baseline dataset in `benchmark/tasks.json`.

## Safety and verification boundary

Generated code is treated as untrusted text and is never executed on the orchestration host. The
testing node runs static checks first (required files, approved dependencies, authorized paths, Vue
manifest, optional sandbox profile, and Python syntax). Only when those pass does it use a disposable
Daytona sandbox to run fixed npm/pip install commands, `vite build`, a backend import check, and
`python -m pytest -q`; the sandbox is deleted on success or failure. The persistent preview uses a
separate sandbox, starts FastAPI with a disposable SQLite database, and serves the generated Vue app
through Vite. Browser interaction and production PostgreSQL persistence are not claimed as automated
verification.

Policy violations are never bypassed. Candidate-attributable build/test failures go to the bounded
debugger loop with diagnostics; sandbox or registry/network infrastructure failures stop the run
without consuming a repair attempt. On dependency-install infrastructure failure, remaining sandbox
install/check commands are skipped, and the testing model call is not made. Daytona image, egress,
and resource limits are account-side settings and are not configurable here, so this step is not
proof of full no-egress or resource-limit enforcement.

After isolated verification passes and a human approves the candidate, the UI enables a source ZIP
download. The archive is not a deployment artifact: it does not claim production database
configuration, browser-test coverage, or production-readiness.

The local SQLite store is suitable for the single-machine orchestration prototype, not a substitute
for the problem statement's production PostgreSQL/Redis platform storage and distributed job queue.
Project membership/role authorization, a cloud-native isolated build service, full
OpenTelemetry/LangSmith integration, and a production deployment are separate integration tasks.

## Azure deployment direction

This repository is not yet a production Azure deployment. Keep generated source in a dedicated,
short-lived execution environment; never mount it into or execute it on the orchestrator container.
For Azure, use Azure Container Apps Jobs (one disposable job per verification) or an equivalent
isolated container service only after validating its tenant-isolation threat model. Each job must
have no host mounts/sockets, no managed identity or production secrets, strict CPU/memory/time
limits, and default-deny network egress (with narrowly allowed dependency mirrors if needed).
Upload immutable candidate bundles to a private Azure Blob container,
and persist run metadata/checkpoints in managed PostgreSQL. Use a durable queue such as Azure
Service Bus for work dispatch; use Redis only for cache/ephemeral coordination, not as the only
source of run state. Store secrets in Key Vault and use managed identities for service-to-service
access.

For previews, launch a separately isolated container app per accepted run, pass it the bundle from
Blob Storage using a short-lived scoped credential, expose only the frontend port through an
expiring authenticated URL, and enforce a short TTL plus explicit stop cleanup. The `sandbox.json` profile is declarative and command-free;
the host owns the fixed Vite/FastAPI launch commands. Do not execute arbitrary commands from a
generated config file. Replace Daytona with the selected Azure isolation provider behind a sandbox
adapter, then replace local SQLite run/checkpoint storage and the in-process task map before scaling
the API horizontally. Current SQLite state is on local disk and is neither durable across arbitrary
container replacement nor shared between Azure instances.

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

The adapter retries transient HTTP 502/503/504 responses twice and retries one malformed or
schema-invalid structured response with a short correction instruction.

The API binds to `127.0.0.1` by default. In `APP_ENV=production`, `API_KEY` is required. Do not
expose this prototype publicly without adding project-scoped authorization and TLS.

## Run on Windows

From this directory, in PowerShell:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
# Optional: copy .env.example to .env to override the local Ollama defaults.
# Optional: set DAYTONA_API_KEY in .env to enable live sandbox verification.
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/docs` for the typed API contract. `/health` and the backwards-compatible
`/healthz` are unauthenticated readiness checks for local/Azure probes. State and checkpoints are stored in
`state/` and are excluded from source control.

Open `http://127.0.0.1:8000/mock/` for the agent test UI. Enter a prompt to submit a real run,
watch progress, approve or reject the plan and candidate, and inspect generated file contents.
Once a verified candidate reaches review, the **Live preview** tab starts a separate Daytona
sandbox and renders the generated site in an iframe. If `API_KEY` is configured, enter it in the
UI's API key field.

To see the preview without a successful LLM run, seed the demo candidate:

```powershell
.\.venv\Scripts\python.exe scripts\start_demo_preview.py
```

Open the printed `.../mock/?run_id=demo-preview-run-0001` URL. The Live preview tab starts
automatically. Stop it with `POST /v1/runs/demo-preview-run-0001/preview/stop` when finished.

Run the focused tests (no live Daytona or LLM credentials required):

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

## API flow

1. `GET /v1/models` lists the configured Ollama model using an OpenAI-compatible list response.
2. `POST /v1/runs` with `Idempotency-Key` returns HTTP 202 and a run ID.
3. `GET /v1/runs/{run_id}/events?after=0` streams ordered progress events; reconnect with the last
   event sequence as `after`.
4. `GET /v1/runs/{run_id}` returns the current plan, candidate, checks, and quality review.
5. Approve or reject the plan with `POST /v1/runs/{run_id}/plan-approval`. An edited Pydantic plan
   may be supplied in the same request.
6. Review the generated candidate with `POST /v1/runs/{run_id}/review`.
7. After approval, download the verified source archive from `GET /v1/runs/{run_id}/export`.
8. `POST /v1/runs/{run_id}/preview` starts the live Vue + FastAPI preview after verification;
   `GET .../preview/frame` redirects the browser to the signed Daytona URL, and
   `POST .../preview/stop` deletes the preview sandbox.
9. `POST /v1/runs/{run_id}/cancel` requests cancellation.

All endpoints except the public `/health` and `/healthz` probes accept `X-API-Key` when `API_KEY`
is configured. Event payloads contain stage/status and bounded metadata, not prompt or source text.
Progress events report orchestration actions; they do not expose the model's private reasoning.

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
| Safe execution and build evidence | Static checks plus bounded Daytona frontend build, backend import and generated pytest; persistent Vue + FastAPI preview uses isolated SQLite; browser/production-DB verification remains out of scope |
| LangSmith trace and cost evidence | Not implemented; do not claim remote traces or token/cost measurements |
| Five fixed evaluation tasks | `benchmark/tasks.json`; evaluation execution/reporting remains to be connected |

`benchmark/tasks.json` records the same five app categories and CRUD/persistence/input checks as
the assignment. Score initial and repaired candidates with a real isolated build/test service before
reporting task-level pass rates.
