---
title: My video-QA agent re-read the whole transcript for every check. Sentry traces showed the bill.
published: false
tags: devchallenge, sentrychallenge
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)*

## What I Built

I run a small short-video pipeline, and every finished cut has to pass QA
before it ships: loudness in range, saturation not blown out, captions
actually covering the speech, duration sane. One bad metric and the cut
goes back for a redo — those are hard rules, learned from shipping a video
whose colors were wrong and whose audio nobody had actually listened to.

So I built a **video-QA agent**: tools probe the asset and measure the four
metrics, a model reads the results and returns PASS or REJECT with reasons.
Six jobs per batch, including one whose asset file is missing — because in
my real pipeline, that happens more often than I'd like to admit.

- **Harness:** plain Python, no agent framework. Tools: `probe_media`,
  `check_loudness`, `check_saturation`, `check_captions`, `check_duration`.
- **Model:** a deterministic local policy model by default ($0, fully
  reproducible; token counts are labelled estimates on the span). Point
  `LLM_API_KEY` at any OpenAI-compatible endpoint and the same code runs a
  real model, with usage taken from the API response.

## Demo

Live traces from the actual runs (Sentry, free Developer plan):

- [Agents dashboard](https://shcxy999.sentry.io/dashboard/11144445/?project=4512627476201472)
- [v1 conversation waterfall](https://shcxy999.sentry.io/explore/agents/conversations/770f688f70214f7ca30f3e0422bd7f48/?project=4512627476201472&tab=timeline)
- [v2 conversation waterfall](https://shcxy999.sentry.io/explore/agents/conversations/9724ca4f599245c9888f554c97116c5b/?project=4512627476201472&tab=timeline)
- [Conversations list (v1 + v2)](https://shcxy999.sentry.io/explore/agents/?project=4512627476201472&statsPeriod=24h)

## Code

Public repo: https://github.com/songhengchang88-commits/sentry-video-qa-agent

Reproduce locally ($0, no keys needed):

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python agent.py --version v1
.venv/bin/python agent.py --version v2
```

Results land in `runs/v1.json` / `runs/v2.json` (stats + trace tree).
To send real traces, set `SENTRY_DSN` in the environment and re-run both
versions; the DSN itself never goes in code, posts, or screenshots.

## How I Traced My Agent with Sentry

`sentry-sdk` 3.1.0, `traces_sample_rate=1.0`, GenAI inputs/outputs enabled.
The span tree per job:

```
invoke_agent video-qa-v1        gen_ai.invoke_agent
├── execute_tool probe_media    gen_ai.execute_tool
├── execute_tool check_loudness gen_ai.execute_tool
├── chat loudness               gen_ai.chat  (tokens on the span)
├── execute_tool check_saturation
├── chat saturation
└── ... × 4 checks
```

Every model call carries `gen_ai.usage.input_tokens` /
`output_tokens` / `total_tokens`; every tool call carries
`gen_ai.tool.name`, `gen_ai.tool.success`, and its result. One
conversation id per batch, so the whole run replays in Conversations.
Free Developer plan — a few hundred spans, nowhere near the quota.

## What the Traces Showed

### 1. How the agent performs (latency, tokens, cost)

Same six jobs, same verdicts, two versions:

| | v1 naive | v2 fixed |
|---|---|---|
| Model calls | 20 | 5 |
| Input tokens (est.) | 9,999 | 225 |
| Tool calls | 28 | 26 |
| Blind retries | 2 | 0 |
| Verdict accuracy | 6/6 | 6/6 |

Latency is a non-story locally (single-digit ms of orchestration); the
trace made it obvious the cost driver was never the tools — it was what I
was stuffing into the prompt, four times per job.

### 2. What went wrong

Two things, both visible in one waterfall:

1. **The transcript rode along on every check.** v1 asked the model about
   loudness, then saturation, then captions, then duration — and attached
   the full transcript to all four prompts, even though the verdict only
   depends on four numbers. The `gen_ai.chat` spans showed input tokens
   scaling with transcript length, not with anything the model needed.
2. **A missing asset got retried like a network blip.** `probe_media`
   raised `FileNotFoundError`, and v1 retried twice more before giving up.
   The trace shows three identical red tool spans for a file that was
   never going to appear. That's a broken tool call pattern: retrying a
   permanent error.

### 3. How I fixed it

v2 runs each tool once, builds a four-line digest
(`loudness: PASS value=-14.0`, …), and makes **one** model call per job.
The transcript never enters the prompt. A missing asset fails fast with
`ERROR:missing_asset` and zero retries. Input tokens dropped 97.8%,
model calls dropped 4×, and the verdicts didn't change — 6/6 both ways,
which is the part that matters: the waste was pure overhead, not accuracy.

## Traces and Screenshots

Real traces from the runs above, read back in Sentry after sending:

- **Agents dashboard** — https://shcxy999.sentry.io/dashboard/11144445/?project=4512627476201472
  (Last 7 days at capture: 35 LLM calls, 13,520 tokens, 74 tool calls
  across the v1 + v2 batches.)
- **v1 waterfall** — https://shcxy999.sentry.io/explore/agents/conversations/770f688f70214f7ca30f3e0422bd7f48/?project=4512627476201472&tab=timeline
  (25 spans, 13 `gen_ai` spans, 16 messages: four chat spans per job, each
  carrying the full transcript, plus the triple-red `probe_media` retry on
  the missing asset.)
- **v2 waterfall** — https://shcxy999.sentry.io/explore/agents/conversations/9724ca4f599245c9888f554c97116c5b/?project=4512627476201472&tab=timeline
  (3 spans, 1 `gen_ai` span, 4 messages in the captured view: one digest
  call per job, missing asset fails fast with zero retries.)
- **Conversations** — https://shcxy999.sentry.io/explore/agents/?project=4512627476201472&statsPeriod=24h
  (both conversations side by side: 20 messages, 15 tool calls, 13.5k
  tokens, $0 cost on the local policy model.)

## Bonus

All three: **Conversations** (one id per batch replays all six jobs),
**broken tool calls** (the triple-red `probe_media` retry), and
**wasted tokens** (the transcript re-sent 4× per job). The lesson I took:
instrument first, optimize second — I would have guessed the tools were
the slow part. They weren't. The prompt was the bill.
