#!/usr/bin/env python3
"""Video-QA agent traced with Sentry Agent Tracing.

v1 = naive: one model call per check, full transcript re-sent every time,
     retries a missing asset 3x.
v2 = fixed: tools run once, compact digest, one model call per job,
     fail-fast on missing asset.

Model: deterministic local policy model by default ($0, reproducible).
Set LLM_API_KEY (+ optional LLM_BASE_URL, LLM_MODEL) to use a real
OpenAI-compatible endpoint; token usage then comes from the API response.
Without a key, token counts are labelled estimates (chars/4).

Sentry: set SENTRY_DSN to send real traces. Without it, spans are still
created (NoOp) and a local mirror of the trace tree is written to runs/.
"""
import argparse, hashlib, json, os, sys, time, urllib.request, uuid
from pathlib import Path

import sentry_sdk
from sentry_sdk import ai as sentry_ai

ROOT = Path(__file__).parent
MODEL_LOCAL = "local-qa-policy-v1"
CHECKS = ["loudness", "saturation", "captions", "duration"]


def est_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4)


def init_sentry() -> bool:
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn:
        return False
    # Egress proxy: this host has no direct route to Sentry ingest
    # (direct connect read-times-out). Pass the proxy explicitly from the
    # environment instead of relying on the SDK's getproxies() fallback.
    https_proxy = (os.environ.get("https_proxy")
                   or os.environ.get("HTTPS_PROXY") or None)
    sentry_sdk.init(
        dsn=dsn,
        https_proxy=https_proxy,
        traces_sample_rate=1.0,
        environment=os.environ.get("SENTRY_ENV", "challenge"),
        data_collection={"gen_ai": {"inputs": True, "outputs": True}},
        debug=os.environ.get("SENTRY_DEBUG", "") == "1",
        shutdown_timeout=15,
    )
    return True


class Tracer:
    """Sentry spans + local mirror tree (for offline verification)."""

    def __init__(self):
        self.tree = []
        self.stack = []

    def span(self, name, op, attrs=None):
        return _SpanCtx(self, name, op, attrs or {})


class _SpanCtx:
    def __init__(self, tracer, name, op, attrs):
        self.t, self.name, self.op, self.attrs = tracer, name, op, attrs
        self.node = {"name": name, "op": op, "attributes": dict(attrs), "children": []}
        self.sentry_span = None
        self.t0 = None

    def __enter__(self):
        a = {"sentry.op": self.op, **self.attrs}
        self.sentry_span = sentry_sdk.start_span(name=self.name, attributes=a)
        self.node["trace_id"] = getattr(self.sentry_span, "trace_id", None)
        self.node["span_id"] = getattr(self.sentry_span, "span_id", None)
        if self.t.stack:
            self.t.stack[-1]["children"].append(self.node)
        else:
            self.t.tree.append(self.node)
        self.t.stack.append(self.node)
        self.t0 = time.perf_counter()
        return self

    def set(self, k, v):
        self.node["attributes"][k] = v
        try:
            self.sentry_span.set_attribute(k, v)
        except Exception:
            pass

    def __exit__(self, exc_type, exc, tb):
        self.node["duration_ms"] = round((time.perf_counter() - self.t0) * 1000, 2)
        if exc_type:
            self.node["status"] = "error"
            self.set("error.type", exc_type.__name__)
        else:
            self.node["status"] = "ok"
        self.t.stack.pop()
        try:
            self.sentry_span.end()
        except Exception:
            pass
        return False


# ---------- tools (real local file work) ----------
def tool_probe(job):
    p = ROOT / job["asset"]
    if not p.exists():
        raise FileNotFoundError(job["asset"])
    data = p.read_bytes()
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()[:16]}


def tool_check(job, check):
    m = job["metrics"]
    if check == "loudness":
        return {"value": m["loudness_lufs"], "pass": -16 <= m["loudness_lufs"] <= -12}
    if check == "saturation":
        return {"value": m["saturation"], "pass": 0.85 <= m["saturation"] <= 1.15}
    if check == "captions":
        return {"value": m["caption_coverage"], "pass": m["caption_coverage"] >= 0.95}
    if check == "duration":
        return {"value": m["duration_s"], "pass": 8 <= m["duration_s"] <= 90}
    raise ValueError(check)


# ---------- model ----------
def model_call(prompt: str):
    """Returns (text, input_tokens, output_tokens, model_name, tokens_estimated)."""
    key = os.environ.get("LLM_API_KEY", "").strip()
    if key:
        base = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        model = os.environ.get("LLM_MODEL", "gpt-4o-mini")
        req = urllib.request.Request(
            base + "/chat/completions",
            data=json.dumps({"model": model, "temperature": 0,
                             "messages": [{"role": "user", "content": prompt}]}).encode(),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            resp = json.load(r)
        usage = resp.get("usage", {})
        return (resp["choices"][0]["message"]["content"],
                usage.get("prompt_tokens", est_tokens(prompt)),
                usage.get("completion_tokens", 0), model, False)
    # Deterministic local policy model: verdict from the numbers in the prompt.
    fails = [c for c in CHECKS if f"{c}: FAIL" in prompt]
    text = "REJECT: " + ",".join(fails) if fails else "PASS"
    return text, est_tokens(prompt), est_tokens(text), MODEL_LOCAL, True


def chat_span(tracer, prompt, label):
    with tracer.span(f"chat {label}", "gen_ai.chat",
                     {"gen_ai.operation.name": "chat",
                      "gen_ai.request.model": os.environ.get("LLM_MODEL", MODEL_LOCAL)}) as s:
        text, tin, tout, model, estimated = model_call(prompt)
        s.set("gen_ai.response.model", model)
        s.set("gen_ai.usage.input_tokens", tin)
        s.set("gen_ai.usage.output_tokens", tout)
        s.set("gen_ai.usage.total_tokens", tin + tout)
        s.set("qa.tokens_estimated", estimated)
        s.set("gen_ai.input.messages", prompt[:2000])
        s.set("gen_ai.output.messages", text[:500])
    return text, tin, tout


def tool_span(tracer, name, fn, *args):
    with tracer.span(f"execute_tool {name}", "gen_ai.execute_tool",
                     {"gen_ai.operation.name": "execute_tool",
                      "gen_ai.tool.name": name,
                      "gen_ai.tool.call.id": uuid.uuid4().hex[:12]}) as s:
        try:
            out = fn(*args)
        except Exception as e:
            s.set("gen_ai.tool.success", False)
            s.set("gen_ai.tool.error", f"{type(e).__name__}: {e}")
            raise
        s.set("gen_ai.tool.success", True)
        s.set("gen_ai.tool.result", json.dumps(out)[:500])
        return out


# ---------- agent versions ----------
def run_job_v1(tracer, job, stats):
    """Naive: full transcript + one model call per check; retry missing asset."""
    verdicts = []
    for attempt in range(3):  # blind retry, even for a permanently missing file
        try:
            tool_span(tracer, "probe_media", tool_probe, job); stats["tool_calls"] += 1
            break
        except FileNotFoundError:
            stats["tool_calls"] += 1
            if attempt < 2: stats["retries"] += 1
            if attempt == 2:
                return "ERROR:missing_asset"
    for check in CHECKS:
        res = tool_span(tracer, f"check_{check}", tool_check, job, check)
        stats["tool_calls"] += 1
        prompt = (f"You are a video QA agent. Full transcript:\n{job['transcript']}\n"
                  f"Check {check}: {'PASS' if res['pass'] else 'FAIL'} value={res['value']}. "
                  f"Reply PASS or REJECT.")
        text, tin, tout = chat_span(tracer, prompt, check)
        stats["model_calls"] += 1; stats["input_tokens"] += tin; stats["output_tokens"] += tout
        verdicts.append(text)
    return "REJECT" if any(v.startswith("REJECT") for v in verdicts) else "PASS"


def run_job_v2(tracer, job, stats):
    """Fixed: probe once (fail-fast), checks once, one digest, one model call."""
    try:
        tool_span(tracer, "probe_media", tool_probe, job); stats["tool_calls"] += 1
    except FileNotFoundError:
        stats["tool_calls"] += 1
        return "ERROR:missing_asset"
    lines = []
    for check in CHECKS:
        res = tool_span(tracer, f"check_{check}", tool_check, job, check)
        stats["tool_calls"] += 1
        lines.append(f"{check}: {'PASS' if res['pass'] else 'FAIL'} value={res['value']}")
    digest = "\n".join(lines)  # transcript never enters the prompt
    prompt = f"You are a video QA agent. Check results:\n{digest}\nReply PASS or REJECT with reasons."
    text, tin, tout = chat_span(tracer, prompt, "verdict")
    stats["model_calls"] += 1; stats["input_tokens"] += tin; stats["output_tokens"] += tout
    return "REJECT" if text.startswith("REJECT") else "PASS"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", choices=["v1", "v2"], required=True)
    args = ap.parse_args()

    sentry_on = init_sentry()
    conversation_id = uuid.uuid4().hex
    try:
        sentry_ai.set_conversation_id(conversation_id)
    except Exception:
        pass

    jobs = json.loads((ROOT / "data" / "jobs.json").read_text())
    tracer = Tracer()
    stats = {"model_calls": 0, "tool_calls": 0, "retries": 0,
             "input_tokens": 0, "output_tokens": 0}
    results, t0 = [], time.perf_counter()
    runner = run_job_v1 if args.version == "v1" else run_job_v2
    for job in jobs:
        with tracer.span(f"invoke_agent video-qa-{args.version}", "gen_ai.invoke_agent",
                         {"gen_ai.operation.name": "invoke_agent",
                          "gen_ai.agent.name": f"video-qa-{args.version}",
                          "gen_ai.conversation.id": conversation_id,
                          "qa.job_id": job["id"]}) as s:
            verdict = runner(tracer, job, stats)
            s.set("qa.verdict", verdict)
            s.set("qa.expected", job["expected"])
        results.append({"job": job["id"], "verdict": verdict, "expected": job["expected"],
                        "correct": verdict.split(":")[0] == job["expected"]})
    wall_ms = round((time.perf_counter() - t0) * 1000, 1)
    if sentry_on:
        flushed = sentry_sdk.flush(timeout=15)
        print(f"sentry flush returned: {flushed!r}", file=sys.stderr)
        time.sleep(2)

    report = {"version": args.version, "sentry_dsn_configured": sentry_on,
              "conversation_id": conversation_id, "wall_ms": wall_ms,
              "stats": stats, "results": results,
              "accuracy": f"{sum(r['correct'] for r in results)}/{len(results)}",
              "trace_tree": tracer.tree}
    out = ROOT / "runs" / f"{args.version}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False))
    print(json.dumps({k: report[k] for k in
                      ("version", "sentry_dsn_configured", "conversation_id",
                       "wall_ms", "stats", "accuracy")}, indent=2))
    print("results:", [(r["job"], r["verdict"]) for r in results])
    print("wrote", out)


if __name__ == "__main__":
    main()
