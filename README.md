# Video-QA Agent, traced with Sentry Agent Tracing

A small agent that QA-checks short videos (loudness, saturation, caption
coverage, duration) and returns PASS / REJECT. Built for the DEV Sentry
Agent Tracing Challenge. The interesting part is what the traces showed:
v1 re-sent the full transcript to the model for every single check and
blindly retried a permanently missing asset; v2 sends one compact digest.

## Run it ($0, no keys needed)

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python agent.py --version v1
.venv/bin/python agent.py --version v2
```

Results land in `runs/v1.json` / `runs/v2.json` (stats + trace tree).

## Send real traces to Sentry

```bash
SENTRY_DSN="https://...@o....ingest.sentry.io/..." .venv/bin/python agent.py --version v1
SENTRY_DSN="https://...@o....ingest.sentry.io/..." .venv/bin/python agent.py --version v2
```

Then look in Sentry: Dashboards → AI Agents, the AI Spans view of a trace,
and Conversations (one conversation id per batch run).

## Use a real model (optional)

Default model is a deterministic local policy model; token counts are
labelled estimates (`qa.tokens_estimated=true` on the span). To use a real
OpenAI-compatible endpoint, set `LLM_API_KEY` (and optionally
`LLM_BASE_URL`, `LLM_MODEL`); usage then comes from the API response.

## Measured locally (6 jobs, 1 with a missing asset)

| | v1 naive | v2 fixed |
|---|---|---|
| Model calls | 20 | 5 |
| Input tokens (est.) | 9,999 | 225 |
| Tool calls | 28 | 26 |
| Blind retries | 2 | 0 |
| Verdict accuracy | 6/6 | 6/6 |

## Layout

- `agent.py` — the agent (v1 naive / v2 fixed), Sentry GenAI spans
- `data/jobs.json` + `data/assets/` — 6 synthetic QA jobs (1 missing asset)
- `runs/v1.json`, `runs/v2.json` — local trace-tree mirrors + stats
- `post_draft.md` — DEV submission draft (screenshots/links filled at publish)
- `.env.example` — configuration template; real DSN/keys stay in env vars
