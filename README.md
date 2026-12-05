# AIOps Agents: Observability → SRE → RCA → Human

<p align="center">
  <img src="docs/images/architecture.svg" alt="AIOps agent architecture diagram" width="100%">
</p>

A demo of agentic incident response on **synthetic OpenTelemetry telemetry**. A chatbot and three cooperating LLM agents handle incidents end to end, with a human making the final call:

1. **Observability agent** confirms a threshold breach and hands off to SRE.
2. **SRE agent** looks for a fix in the **runbook**, applies it (simulated) and verifies recovery, or escalates to RCA.
3. **RCA agent** reconstructs the timeline from logs, traces, metrics and deploy markers and proposes ranked hypotheses.
4. **You** approve, reject or ask for more analysis, and can add the fix to the runbook so the next occurrence is resolved by SRE alone.

<p align="center">
  <img src="docs/images/incident-flow.svg" alt="Incident response workflow from detection to human decision" width="100%">
</p>

## Run it

```bash
python3 -m venv .venv && ./.venv/bin/pip install -r requirements.txt   # first time only (Python 3.14 was used)
./run.sh                                                                # http://localhost:8000   (PORT=9000 ./run.sh)
```

`run.sh` creates `.env` from `.env.example` if it is missing. Put your key there:

```
OPENROUTER_API_KEY=sk-or-...
OPENROUTER_MODEL=anthropic/claude-sonnet-5.5   # optional
```

**With no key the app runs in a labeled offline *mock LLM* mode** (top-right chip). Answers are deterministic and derived from the telemetry the agents actually read, so the whole flow works offline.

> A key exported in your shell **wins over `.env`**. To force mock mode with a key in `.env`: `OPENROUTER_API_KEY= ./run.sh`.

## Try it (5 minutes)

0. The landing tab, **Dashboard**, summarises the whole app live: overall status (healthy, degraded, incident in progress, needs your decision), the agent pipeline with each agent's current tool, service health, traffic and error-rate trends, a live activity feed, recent incidents and LLM usage and cost. **Live Telemetry** goes deeper, shows the synthetic OpenTelemetry signals updating every 2 s: per-service request rate, error rate, p95 latency, CPU/memory/disk/pool/queue/cache charts against their alert limits, the service dependency map, recent traces (click for the span waterfall) and correlated logs. Injecting a fault turns the affected service red.
1. Open **Chat & Control** and press **Run demo** (about 9 incidents, a few minutes in mock mode) so the KPI tab fills up. In live mode this spends tokens and asks for confirmation.
2. Or inject a single fault. `DB connection pool exhausted` is in the runbook, so SRE fixes it alone. `Bad deploy`, `Cache stampede` and `Upstream timeout` are not, so they reach RCA.
3. Watch **Live Agents**: the pipeline lights up, tool calls, LLM calls and handoffs stream in, handoff JSON expands, evidence chips open the underlying trace or log.
4. On an RCA incident, pick a hypothesis in **Chat & Control**, tick *Add this fix to the runbook* and **Approve**. Inject the same scenario again: SRE now resolves it with no escalation.
5. **KPIs** shows System, Process and Quality metrics per agent (overview or one agent, card or table view). **Runbook** lets you edit or delete entries.
6. Ask the chatbot things like "why did the last incident happen?". It answers only from app state.

## What is simulated

Six services (`checkout-api`, `payment-svc`, `inventory-svc`, `auth-svc`, `postgres`, `redis`) emit real OpenTelemetry SDK metrics, spans and logs into SQLite. Seven scenarios (`data/scenarios.json`) inject faults: DB pool exhaustion, memory leak, bad deploy, upstream timeout, cache stampede, disk full and a self-healing false alarm. Each scenario knows its ground-truth root cause and correct fix, which is used **only** by the simulator, the mock LLM and quality KPIs, never in a real LLM prompt. Set `OTEL_EXPORTER_OTLP_ENDPOINT` to mirror the agents' own traces to a real collector.

## Develop

```bash
./.venv/bin/pytest          # all tests (mock LLM, no network)
node --check static/app.js  # UI syntax check
```

See `CLAUDE.md` for the architecture, API and the rules each part must respect.

## Security notes

The API key is read once server-side, never returned by any endpoint (`GET /api/config` returns only `{mock, model}`) and never logged. Untrusted text in the UI is rendered with `textContent`. Public incident objects never include the scenario ground truth. This is a demo: there is no authentication, so bind it to localhost (the default).
