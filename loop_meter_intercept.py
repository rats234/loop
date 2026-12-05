"""
Loop Meter, intercept mode: measure the Loop Tax for tools that use a login
(ChatGPT login in Codex, Google login in Gemini CLI, and others) instead of an
API key.

It runs as a mitmproxy add-on. Only the terminal tab where you set HTTPS_PROXY
is routed through it, so the rest of your computer is untouched. It only reads
traffic; it never changes requests or responses.

Usually started with:  python3 loop_meter.py intercept

Setup (Mac):
  brew install mitmproxy
  mitmdump --version          # first run creates the certificate in ~/.mitmproxy

Run the meter:
  mitmdump -q -s loop_meter_intercept.py

In the tab where you run your coding tool:
  export HTTPS_PROXY=http://127.0.0.1:8080
  export NODE_EXTRA_CA_CERTS=~/.mitmproxy/mitmproxy-ca-cert.pem   # Node tools, e.g. Gemini CLI
  export SSL_CERT_FILE=~/.mitmproxy/mitmproxy-ca-cert.pem         # many other tools
  gemini        # or codex, claude, ...

Logs go to loop_meter.jsonl in the folder you run mitmdump from, in the same
format as loop_meter.py, so the same charts work.
"""

import json
import time

LOG_FILE = "loop_meter.jsonl"
DEBUG_LOG = "loop_meter_debug.jsonl"
AI_HOST_WORDS = ("anthropic", "claude", "openai", "chatgpt", "googleapis", "gemini",
                 "openrouter", "mistral", "deepseek", "x.ai", "groq")
SKIP_PATH_WORDS = ("embed", "count", "token", "auth", "oauth", "login")
_step = 0


# ---------- usage parsing (same rules as loop_meter.py) ----------

def find_usage(obj):
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("response"), dict):      # Google Code Assist & OpenAI Responses wrap it
        inner = find_usage(obj["response"])
        if inner:
            return inner
    t = obj.get("type", "")
    if t == "message_start":
        return obj.get("message", {}).get("usage")
    if obj.get("usageMetadata"):
        return obj["usageMetadata"]
    if isinstance(obj.get("usage"), dict):
        return obj["usage"]
    return None


def normalise(u):
    if "promptTokenCount" in u:
        cr = u.get("cachedContentTokenCount", 0)
        out = u.get("candidatesTokenCount", 0) + u.get("thoughtsTokenCount", 0)
        return u.get("promptTokenCount", 0), 0, cr, out
    if "prompt_tokens" in u:
        cr = (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
        return u.get("prompt_tokens", 0), 0, cr, u.get("completion_tokens", 0)
    if "input_tokens_details" in u:
        cr = (u.get("input_tokens_details") or {}).get("cached_tokens", 0)
        return u.get("input_tokens", 0), 0, cr, u.get("output_tokens", 0)
    cw = u.get("cache_creation_input_tokens", 0) or 0
    cr = u.get("cache_read_input_tokens", 0) or 0
    return (u.get("input_tokens", 0) or 0) + cw + cr, cw, cr, u.get("output_tokens", 0) or 0


def model_name(req_body, path):
    if isinstance(req_body.get("model"), str):
        return req_body["model"]
    if "models/" in path:
        return path.split("models/")[1].split(":")[0].split("?")[0]
    return "?"


def log_step(host, model, usage, started):
    global _step
    total, cw, cr, out = normalise(usage)
    if total == 0 and out == 0:
        return
    _step += 1
    row = {
        "ts": round(started, 1), "step": _step, "provider": host, "model": model,
        "input_total": total, "cache_write": cw, "cache_read": cr,
        "cache_hit_pct": round(100 * cr / total, 1) if total else 0.0,
        "output": out, "seconds": round(time.time() - started, 1),
    }
    print(f"step {_step:>3} | {host[:24]:<24} | {str(model)[:20]:<20} | in {total:>8,} "
          f"| cache write {cw:>7,} | cache hit {row['cache_hit_pct']:>5}% | out {out:>6,}")
    with open(LOG_FILE, "a") as f:
        f.write(json.dumps(row) + "\n")


def log_unrecognised(flow, shape):
    """Record AI replies the meter could not read: host, path, status, field names.
    Never content, prompts or keys."""
    host = flow.request.pretty_host
    if not any(w in host for w in AI_HOST_WORDS) or flow.response.status_code >= 400:
        return
    row = {"ts": round(time.time(), 1), "mode": "intercept", "provider": host,
           "path": flow.request.path.split("?")[0], "status": flow.response.status_code,
           "content_type": flow.response.headers.get("content-type", "").split(";")[0],
           "shape": shape}
    with open(DEBUG_LOG, "a") as f:
        f.write(json.dumps(row) + "\n")


def shape_of(obj):
    if isinstance(obj, list):
        return ["list", shape_of(obj[0]) if obj else None]
    if isinstance(obj, dict):
        return {k: (sorted(v.keys()) if isinstance(v, dict) else type(v).__name__)
                for k, v in obj.items()}
    return type(obj).__name__


def _measurable(flow):
    path = flow.request.path.lower()
    return flow.request.method == "POST" and not any(w in path for w in SKIP_PATH_WORDS)


def _request_json(flow):
    try:
        return json.loads(flow.request.get_text(strict=False) or "{}")
    except ValueError:
        return {}


# ---------- mitmproxy hooks ----------

def responseheaders(flow):
    """Stream SSE replies straight through (so the tool stays responsive) while reading usage."""
    if not _measurable(flow):
        return
    if "text/event-stream" not in flow.response.headers.get("content-type", ""):
        return
    started = time.time()
    body = _request_json(flow)
    host, model = flow.request.pretty_host, model_name(body, flow.request.path)
    state = {"buf": "", "usage": {}, "seen": set(), "host": host, "model": model, "started": started}
    flow.metadata["loop_meter"] = state

    def stream(chunk: bytes) -> bytes:
        if chunk:
            state["buf"] += chunk.decode("utf-8", errors="ignore")
            *lines, state["buf"] = state["buf"].split("\n")
            for line in lines:
                if line.startswith("data:"):
                    try:
                        event = json.loads(line[5:])
                    except ValueError:
                        continue
                    if isinstance(event, dict) and len(state["seen"]) < 30:
                        state["seen"].add(event.get("type") or ",".join(sorted(event.keys())))
                    found = find_usage(event)
                    if found:
                        state["usage"].update({k: v for k, v in found.items() if v is not None})
        return chunk

    flow.response.stream = stream


def response(flow):
    """Runs when a reply finishes: log streamed usage, or parse a JSON reply."""
    state = flow.metadata.get("loop_meter")
    if state is not None:                          # streamed reply has ended
        if state["buf"].startswith("data:"):       # last line had no newline
            try:
                found = find_usage(json.loads(state["buf"][5:]))
                if found:
                    state["usage"].update({k: v for k, v in found.items() if v is not None})
            except ValueError:
                pass
        if state["usage"]:
            log_step(state["host"], state["model"], state["usage"], state["started"])
        else:
            log_unrecognised(flow, {"stream_events": sorted(state["seen"])})
        return
    if not _measurable(flow):
        return
    if "json" not in flow.response.headers.get("content-type", ""):
        return
    try:
        data = json.loads(flow.response.get_text(strict=False))
    except ValueError:
        return
    if isinstance(data, list) and data:
        data = data[-1]
    usage = find_usage(data)
    if not usage:
        log_unrecognised(flow, shape_of(data))
        return
    if usage:
        body = _request_json(flow)
        log_step(flow.request.pretty_host, model_name(body, flow.request.path), usage,
                 flow.request.timestamp_start)
