# Daytona + LangGraph integration

This document describes how the Site-Studio orchestrator verifies generated
candidates in a disposable Daytona sandbox, how verification failures are
routed through the LangGraph debugger, and what is deliberately out of scope.

## Flow

```
supervisor -> architecture -> plan approval -> generation -> tester
                                                      |        |
                                          static failure      static pass
                                                      |        |
                                          debugger <-+        +-> Daytona sandbox
                                                                   |
                                             policy/install/build/infrastructure
                                                                   |
                                          debugger (bounded) <-+-> code quality -> human review
```

1. The **tester** always runs local static checks first (`app/verification.py`):
   authorized paths, required files, dependency allowlists, Python syntax, and
   the Vue target declaration. If any static check fails, Daytona is skipped.
2. If static checks pass, the **tester** calls
   `asyncio.to_thread(runtime_verifier, candidate)`. The default verifier is
   `app.runtime_verification.verify_frontend_build`; injected verifiers keep
   unit tests free of network calls and live credentials.
3. `verify_frontend_build` revalidates paths and dependency manifests, then
   opens one `sandbox_session()` (`app/sandbox.py`) and:
   - uploads the candidate under `<workdir>/site-studio/`;
   - runs `npm install --ignore-scripts --no-audit --no-fund` in `frontend/`;
   - runs `npm run build` in `frontend/`;
   - runs `python -m pip install --disable-pip-version-check --no-input -r requirements.txt` in `backend/`;
   - runs `python -c "import app.main"` and `python -m pytest -q` in `backend/`.
   The sandbox is deleted in `sandbox_session()`'s `finally` block on success
   and on failure, including cancellation of the surrounding run.
4. Static and runtime checks are merged into one `state["verification"]`
   object. It keeps the original static fields and adds `profile`,
   `runtime_build`, `runtime_profile`, and `failure_category`. Nothing is
   marked verified just because the debugger replied: only a successful
   re-run of both gates reaches code quality.
5. A failed check is routed by category; `state["repair_count"]` is still
   bounded by `max_repairs` (hard-clamped to 2 by `app/settings.py`).

## Failure categories and routing

| Category | Meaning | Route |
| --- | --- | --- |
| `policy_failure` | Unauthorized path, malformed/unapproved dependency manifest, missing manifest, or unapproved npm script | Debugger while repair budget remains, then stop. Policy checks are re-run on the repaired candidate; they are never bypassed. |
| `install_failure` | npm/pip install failed for a candidate-attributable reason (for example, an unresolvable declared dependency) | Debugger with install diagnostics while budget remains. |
| `build_failure` | `npm run build` or the backend import smoke test failed | Debugger with compiler/import output and relevant source files. |
| `test_failure` | A generated backend pytest test failed | Debugger with pytest output and relevant source files. |
| `infrastructure_failure` | Daytona API/sandbox error, or registry/network error such as `ETIMEDOUT`/`ENOTFOUND` | Immediate graceful stop. No debugger call and no repair attempt is consumed. |
| `static_verification_failure` | Other static checks failed (for example, Python syntax or missing required files) | Debugger while budget remains; Daytona is skipped on that attempt. |

`stop_failed()` preserves the last meaningful category in
`state["error_category"]` instead of always reporting `verification_failed`.
When the budget is exhausted after a repair, the category from the latest
failed verification is retained.

## Deterministic normalization before verification

The tester applies `_normalize_candidate` to untrusted model output before any
check runs. This is a fixed, policy-preserving cleanup, not a bypass:
verification still decides pass/fail. It strips Markdown fences, rebuilds
`frontend/package.json` with only `build: vite build` and allowed Vite/Vue
packages, drops unapproved Python requirements (including `psycopg2` ->
`psycopg`), adds missing required backend files, and fixes recurring FastAPI
import mistakes (psycopg driver URL, import-time `create_all`, missing `Depends`
/ `Session`, and Pydantic schema imports/aliases). The normalized candidate is
the one stored, verified, previewed, and repaired.

## Code quality is advisory

The code quality agent always completes after verification passes. Its findings
are recorded for the human reviewer but never fail the run: `blocking` is
reported as `warning`, and routing goes straight to candidate review. Static and
Daytona verification remain the authoritative gate; policy/install/build
failures still use the bounded debugger, and infrastructure failures still stop
without consuming repair attempts.

## Debugger context

The debugger receives only:

- `failure_category` and `failed_check_names`;
- summarized failed-check detail (`runtime_diagnostics`, truncated per check)
  plus failed static checks;
- `repair_attempt_count`;
- blocking quality findings;
- a restricted set of `relevant_candidate_files`.

Compiler/install output paths are mapped to candidate paths. For example,
`src/App.vue:1:1 error` becomes `frontend/src/App.vue`, and only that file plus
the core Vue entry files are sent. The debugger still returns whole patch
objects, which are revalidated (`validate_candidate_paths`) and re-verified by
the tester.

## Live website preview

After verification passes and the candidate reaches `awaiting_review` (or is
approved), the mock IDE automatically starts a **separate, persistent** Daytona
sandbox for preview:

1. `app/preview.py` creates a sandbox, uploads the candidate, installs backend
   requirements and frontend packages, and starts FastAPI on port 8000 with a
   disposable SQLite preview database. It starts Vite directly with
   `./node_modules/.bin/vite --host 0.0.0.0 --port 5173`; no generated command
   or npm lifecycle script is executed.
2. The generated Vite config proxies same-origin `/api` requests to FastAPI.
   The preview waits for the backend `/healthz` endpoint and the Vite page
   before storing the sandbox in `PreviewManager`. Unlike verification, this
   sandbox is **not** deleted when the request ends; it stays alive for preview.
3. `POST /v1/runs/{run_id}/preview` creates or reuses the sandbox and records
   `{status, sandbox_id, port, expires_at}` in run state. It never stores the
   preview token in persisted state.
4. `GET /v1/runs/{run_id}/preview/frame` returns a 307 redirect to a fresh
   signed Daytona preview URL (valid for one hour), so the mock IDE's
   **Live preview** tab can render it in an iframe without handling tokens.
5. `POST /v1/runs/{run_id}/preview/stop` explicitly deletes the sandbox and
   marks the preview `stopped`. Stop it when finished to avoid ongoing cost.

The root `sandbox.json` is a fixed declarative profile (`vue-fastapi-preview`,
ports 5173/8000, `app.main:app`, SQLite). Policy rejects extra keys or altered
values, and the orchestrator does not read or execute arbitrary commands from
generated configuration. Older candidates without the file use the same fixed
launch profile.

The preview is deliberately a separate resource: a failed preview does not
invalidate a verified candidate, and an unverified run cannot start one.
Browser/database behaviour inside the preview is not asserted by the
orchestrator; it is a visual aid for the human reviewer.

If `POST /v1/runs/{run_id}/preview` returns 409, the run is not previewable yet.
Check `GET /v1/runs/{run_id}`: `status` must be `awaiting_review` or `approved`
and `state.verification.passed` must be true. A run with `error_category:
policy_failure` stopped before review because the generated candidate violated
path/dependency rules; it must be regenerated/repaired, not previewed. The
unauthenticated health endpoints are `/health` and the backwards-compatible
`/healthz`; readiness returns 503 until the graph is ready.

Calling `PreviewManager.start()` directly from Python only proves that the
generated API and Vite respond; it does not create a Site-Studio run, so the
mock IDE cannot show it. To see the UI path without a successful LLM run, execute
`scripts/start_demo_preview.py`. It seeds one known-good candidate with a
passing verification result and prints a `.../mock/?run_id=...` URL. Loading
that URL selects the run, opens the **Live preview** tab, and starts the
sandbox. The **Start preview** button can also retry a preview manually for
any loaded run that passes verification and is at review/approval. On a fresh
page load without `?run_id=`, the mock IDE calls `GET /v1/runs` and auto-selects
the newest run that already has a running preview (or a verified run awaiting
review/approval), then opens the **Live preview** tab. That makes the last
preview visible again after a uvicorn restart; the sandbox is reattached from
its persisted ID on the first frame request.

## API and progress visibility

`GET /v1/runs/{run_id}` returns the full state, including `verification`,
`error_category`, `repair_count`, and final `status`. The approved candidate
can be downloaded from `GET /v1/runs/{run_id}/export`; it returns 409 until
verification and human approval both pass. The SSE event format is unchanged.

The tester emits progress with status `verifying`, `quality_review`,
`repairing`, or `failed` and bounded metadata:

```json
{"passed": false, "repair_count": 0, "failure_category": "build_failure", "profile": "static_plus_daytona_frontend_build"}
```

`stop_failed()` emits `error_category` in its metadata and message. Preview
start/stop emits `stage: "preview"` progress events. The mock UI shows the
merged verification profile, failure category, Daytona build result, and a
**Live preview** iframe; generated source is still displayed as text only.

## Security and limitations

- Generated Python is never executed on the orchestration host. npm and pip
  commands are fixed strings; no generated shell command is run.
- Path checks, dependency allowlists, the exact `vite build` script, duplicate
  path rejection, and bounded timeouts are enforced before and inside the
  sandbox. No credentials or `.env` contents are uploaded to the sandbox.
- The Daytona SDK reads its own configuration (for example,
  `DAYTONA_API_KEY`) from the environment; those host credentials are not sent
  as candidate files or exposed in progress events.
- Daytona sandbox images, egress policy, and CPU/memory limits are controlled
  by the Daytona account/SDK and are **not** configurable from this service.
  Do not treat this integration as proof of full no-egress or resource-limit
  enforcement.
- Backend verification imports the generated API and runs its generated pytest
  suite in Daytona. It does not connect to production PostgreSQL or prove
  persistence beyond what those generated tests assert. Browser tests and
  human-visible behavior remain manual.
- A source ZIP is available only after successful sandbox verification and
  explicit human approval. The ZIP is not a production deployment artifact.
- Live Daytona runs incur external service usage. Ordinary unit tests use
  injected/mocked verifiers and need neither Daytona nor LLM credentials.

## Tests

Run the whole suite (no live credentials required):

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

`tests/test_runtime_integration.py` covers successful build/import smoke,
static and policy failures skipping the sandbox, npm/pip install failures,
Vue compile and backend import failures, network-error infrastructure
classification, sandbox cleanup, debugger routing and source-path mapping,
repair budget, infrastructure failures not consuming repair attempts,
off-event-loop execution, and API exposure of failure categories. Existing
graph and API tests in `tests/test_orchestration.py` continue to exercise the
human gates and unchanged endpoints.

A real Daytona check is intentionally not part of the routine suite; run the
standalone scripts in the repository root only when a Daytona account is
configured and external usage is authorized. `pytest.ini` restricts routine
collection to `tests/` so those root-level manual scripts never run by accident.

### Validation recorded in this workspace

- `.\.venv\Scripts\python.exe -m pytest -q` → **55 passed** (2 pre-existing
  `PytestCollectionWarning`s for `TestAgentOutput`); no live Daytona or LLM
  credentials used.
- A previously recorded live `verify_frontend_build` smoke run (before the
  generated pytest check was added) passed policy, npm install/build, Python
  dependency install, and backend import. Its disposable sandbox was deleted.
- One live `PreviewManager.start` smoke run with the same sample candidate →
  Vite served on port 5173, signed preview URL returned HTTP 200 with the
  generated HTML. That earlier sandbox did not include the new FastAPI preview
  process; the updated two-service preview needs a fresh Daytona smoke run.
- The minimal `tests/test_runtime_integration._candidate_files` fixture only
  renders the word "Fixed"; it is for build verification, not a visual demo.
  `scripts/start_demo_preview.py` seeds a styled sample candidate for the UI.
- No live LLM generation run was performed; graph/API/tests use injected fake
  models. Full API/browser/database verification remains unclaimed.
