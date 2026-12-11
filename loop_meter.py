"""
Loop Meter: measure the "Loop Tax" of AI coding agents.

A local proxy that sits between your coding tool and the model API. It forwards
every request unchanged and logs, per agent step:
  - total input tokens (fresh + cache write + cache read)
  - how much came from the prompt cache
  - output tokens

Works with any tool that lets you set a custom API base URL. It understands the
three main API formats: Anthropic Messages, OpenAI (Chat Completions and
Responses), and Google Gemini.

Install:
  pip install fastapi uvicorn httpx

Run:
  python3 loop_meter.py

Point your tool at it (each tool uses its own path prefix):
  Claude Code : export ANTHROPIC_BASE_URL=http://127.0.0.1:8787/anthropic
  Codex CLI   : codex -c openai_base_url=http://127.0.0.1:8787/openai/v1
  Gemini CLI  : export GOOGLE_GEMINI_BASE_URL=http://127.0.0.1:8787/gemini
  Others      : any OpenAI-compatible tool -> http://127.0.0.1:8787/openai/v1

Configure:
  python3 loop_meter.py --port 9000
  python3 loop_meter.py --upstream openrouter=https://openrouter.ai/api
  python3 loop_meter.py --default openai        # for requests with no prefix
  python3 loop_meter.py --log my_session.jsonl
"""

import argparse
import json
import os
import platform
import shutil
import sys
import time

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import Response, StreamingResponse

try:                                                # dollar costs (optional)
    from loop_prices import cost_of, total_cost
except ImportError:
    cost_of = lambda row: None
    total_cost = lambda rows: ({"total": 0.0}, len(rows))

VERSION = "0.4.0"
DEBUG_LOG = "loop_meter_debug.jsonl"
ISSUES_URL = "https://github.com/rats234/loop/issues"

UPSTREAMS = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com",
    "gemini": "https://generativelanguage.googleapis.com",
}
SKIP_REQ_HEADERS = {"host", "content-length", "accept-encoding"}
SKIP_RESP_HEADERS = {"content-length", "content-encoding", "transfer-encoding"}

app = FastAPI()
client = httpx.AsyncClient(timeout=None)
cfg = argparse.Namespace(default="anthropic", log="loop_meter.jsonl", inject_usage=True)
step = 0


# ---------- usage parsing (one normalised shape for every provider) ----------

def find_usage(obj):
    """Return the raw usage dict inside a response body or stream event, if any."""
    if not isinstance(obj, dict):
        return None
    t = obj.get("type", "")
    if t == "message_start":                        # Anthropic stream start
        return obj.get("message", {}).get("usage")
    if t.startswith("response.") and isinstance(obj.get("response"), dict):
        return obj["response"].get("usage")         # OpenAI Responses stream
    if obj.get("usageMetadata"):                    # Gemini
        return obj["usageMetadata"]
    if isinstance(obj.get("usage"), dict):          # Anthropic, OpenAI chat/responses
        return obj["usage"]
    return None


def normalise(u):
    """Map any provider's usage dict to (input_total, cache_write, cache_read, output)."""
    if "promptTokenCount" in u:                                       # Gemini
        cr = u.get("cachedContentTokenCount", 0)
        out = u.get("candidatesTokenCount", 0) + u.get("thoughtsTokenCount", 0)
        return u.get("promptTokenCount", 0), 0, cr, out
    if "prompt_tokens" in u:                                          # OpenAI chat
        cr = (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
        return u.get("prompt_tokens", 0), 0, cr, u.get("completion_tokens", 0)
    if "input_tokens_details" in u:                                   # OpenAI responses
        cr = (u.get("input_tokens_details") or {}).get("cached_tokens", 0)
        return u.get("input_tokens", 0), 0, cr, u.get("output_tokens", 0)
    cw = u.get("cache_creation_input_tokens", 0) or 0                 # Anthropic
    cr = u.get("cache_read_input_tokens", 0) or 0
    total = (u.get("input_tokens", 0) or 0) + cw + cr
    return total, cw, cr, u.get("output_tokens", 0) or 0


# ---------- request analysis ----------

def replay_share(body):
    """Rough share of the prompt that earlier steps already sent (by characters)."""
    items = body.get("messages") or body.get("input") or body.get("contents")
    if not isinstance(items, list) or not items:
        return 0.0
    sizes = [len(json.dumps(m)) for m in items]
    for key in ("system", "instructions", "systemInstruction", "tools"):
        sizes[0] += len(json.dumps(body.get(key, "")))
    return 1 - sizes[-1] / sum(sizes)


def model_name(body, path):
    if body.get("model"):
        return body["model"]
    if "models/" in path:                            # Gemini puts it in the URL
        return path.split("models/")[1].split(":")[0]
    return "?"


def log_step(provider, model, body, raw_usage, started):
    global step
    total, cw, cr, out = normalise(raw_usage)
    if total == 0 and out == 0:
        return                                       # errors and empty replies
    step += 1
    row = {
        "ts": round(started, 1),
        "step": step,
        "provider": provider,
        "model": model,
        "input_total": total,
        "replay_pct": round(replay_share(body) * 100, 1),
        "cache_write": cw,
        "cache_read": cr,
        "cache_hit_pct": round(100 * cr / total, 1) if total else 0.0,
        "output": out,
        "seconds": round(time.time() - started, 1),
    }
    cost = cost_of(row)
    if cost:
        row["cost_usd"] = round(cost["total"], 5)
    print(
        f"step {step:>3} | {provider:<9} | {str(model)[:20]:<20} | in {total:>8,} "
        f"| cache write {cw:>7,} | cache hit {row['cache_hit_pct']:>5}% | out {out:>6,}"
        + (f" | ${cost['total']:.3f}" if cost else "")
    )
    with open(cfg.log, "a") as f:
        f.write(json.dumps(row) + "\n")


def log_unrecognised(provider, path, status, content_type, shape):
    """Record replies the meter could not read. Only the shape is saved:
    host, path without query string, status and field names. Never content or keys."""
    row = {"ts": round(time.time(), 1), "mode": "proxy", "provider": provider,
           "path": path.split("?")[0], "status": status,
           "content_type": content_type.split(";")[0], "shape": shape}
    with open(DEBUG_LOG, "a") as f:
        f.write(json.dumps(row) + "\n")


def shape_of(obj):
    """Field names only, two levels deep."""
    if isinstance(obj, list):
        return ["list", shape_of(obj[0]) if obj else None]
    if isinstance(obj, dict):
        return {k: (sorted(v.keys()) if isinstance(v, dict) else type(v).__name__)
                for k, v in obj.items()}
    return type(obj).__name__


# ---------- unused-tools finder ----------
#
# Every request carries the full definition of every tool the agent can use, and those
# definitions are re-sent (and paid for) on every step. This keeps a small local tally per
# tool: how big its definition is, how many requests carried it, and how often it was used.
# Tool names stay on this computer; `share` never includes them.

def tools_file():
    return os.path.join(os.path.dirname(os.path.abspath(cfg.log)), "loop_tools.json")


def _load_tools():
    try:
        with open(tools_file()) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_tools(stats):
    tmp = tools_file() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(stats, f)
    os.replace(tmp, tools_file())


def tool_names_used(obj):
    """Tool names the model called, from a reply body or one stream event (Anthropic format)."""
    names = []
    if not isinstance(obj, dict):
        return names
    block = obj.get("content_block") if obj.get("type") == "content_block_start" else None
    if isinstance(block, dict) and block.get("type") == "tool_use":
        names.append(block.get("name"))
    for b in obj.get("content") or []:
        if isinstance(b, dict) and b.get("type") == "tool_use":
            names.append(b.get("name"))
    return [n for n in names if n]


def track_tools(body, used, model):
    """Update the per-tool tally after one request."""
    tools = body.get("tools")
    if not isinstance(tools, list) or not tools:
        return
    try:
        from loop_prices import prices_for
        price = prices_for(model)
    except ImportError:
        price = None
    read_price = price[2] if price else 0
    stats = _load_tools()
    now = round(time.time())
    for t in tools:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        name = t["name"]
        deferred = bool(t.get("defer_loading"))         # loaded only when searched for
        tokens = 0 if deferred else len(json.dumps(t, ensure_ascii=False)) // 4
        e = stats.setdefault(name, {"tokens": 0, "requests": 0, "uses": 0, "cost_usd": 0.0})
        e["tokens"] = tokens
        e["deferred"] = deferred
        e["requests"] += 1
        e["cost_usd"] = round(e["cost_usd"] + tokens * read_price / 1e6, 6)
        e["last_seen"] = now
    for name in used:
        e = stats.setdefault(name, {"tokens": 0, "requests": 0, "uses": 0, "cost_usd": 0.0})
        e["uses"] += 1
        e["last_used"] = now
    _save_tools(stats)


def server_of(name):
    """MCP tools are named mcp__<server>__<tool>."""
    if name.startswith("mcp__"):
        return name.split("__")[1] if name.count("__") >= 2 else name[5:]
    return None


def make_tools_report():
    stats = _load_tools()
    if not stats:
        sys.exit("No tool data yet. Use Claude Code with Loop running, then check back.")
    servers, builtin = {}, []
    for name, e in stats.items():
        srv = server_of(name)
        if srv:
            s_ = servers.setdefault(srv, {"tools": 0, "tokens": 0, "uses": 0, "requests": 0, "cost": 0.0})
            s_["tools"] += 1
            s_["tokens"] += e.get("tokens", 0)
            s_["uses"] += e.get("uses", 0)
            s_["requests"] = max(s_["requests"], e.get("requests", 0))
            s_["cost"] += e.get("cost_usd", 0)
        else:
            builtin.append((name, e))

    print("Tools your agent carries on every request\n")
    if servers:
        print("MCP servers (you can remove these):")
        for srv, v in sorted(servers.items(), key=lambda kv: -kv[1]["cost"]):
            flag = "  <- never used" if v["uses"] == 0 else ""
            print(f"  {srv:<24} {v['tools']:>3} tool{'s' if v['tools'] != 1 else ' '}  ~{v['tokens'] / 1000:5.1f}k tokens/request  "
                  f"used {v['uses']:>4}x in {v['requests']:>5} requests  ~${v['cost']:.2f}{flag}")
        unused = [srv for srv, v in servers.items() if v["uses"] == 0 and v["tokens"] > 0]
        if unused:
            total = sum(servers[s_]["cost"] for s_ in unused)
            print(f"\n  Never-used servers cost about ${total:.2f} so far. To remove one from Claude Code:")
            for srv in unused:
                print(f"    claude mcp remove {srv}")
    else:
        print("No MCP servers in use (or their tools load on demand), so nothing to remove there.")

    if builtin:
        tok = sum(e.get("tokens", 0) for _, e in builtin)
        cost = sum(e.get("cost_usd", 0) for _, e in builtin)
        print(f"\nBuilt-in tools: {len(builtin)} tools, ~{tok / 1000:.1f}k tokens/request, ~${cost:.2f}. "
              "These come with the agent itself.")
        quiet = sorted((n for n, e in builtin if e.get("uses", 0) == 0 and e.get("requests", 0) >= 20))
        if quiet:
            print("  Never used so far: " + ", ".join(quiet))
    print("\nCosts are estimates: definitions are usually read from cache, at the cache-read price.")


# ---------- the proxy ----------

@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy(path: str, request: Request):
    started = time.time()

    first, _, rest = path.partition("/")
    if first in UPSTREAMS:
        provider, path = first, rest
    else:
        provider = cfg.default
    url = f"{UPSTREAMS[provider].rstrip('/')}/{path}"
    if request.url.query:
        url += f"?{request.url.query}"

    raw = await request.body()
    headers = {k: v for k, v in request.headers.items() if k.lower() not in SKIP_REQ_HEADERS}

    body = {}
    if request.method == "POST" and raw:
        try:
            body = json.loads(raw)
        except ValueError:
            body = {}
    # OpenAI chat streams only report usage when asked to.
    if cfg.inject_usage and body.get("stream") and path.endswith("chat/completions"):
        body.setdefault("stream_options", {})["include_usage"] = True
        raw = json.dumps(body).encode()

    measure = bool(body) and "embed" not in path and "count" not in path.lower()
    model = model_name(body, path)

    resp = await client.send(
        client.build_request(request.method, url, headers=headers, content=raw), stream=True
    )
    out_headers = {k: v for k, v in resp.headers.items() if k.lower() not in SKIP_RESP_HEADERS}

    if "text/event-stream" not in resp.headers.get("content-type", ""):
        content = await resp.aread()
        await resp.aclose()
        if measure:
            try:
                data = json.loads(content)
                if isinstance(data, list) and data:          # Gemini JSON-array stream
                    data = data[-1]
                usage = find_usage(data)
                if usage:
                    log_step(provider, model, body, usage, started)
                    if provider == "anthropic":
                        try:
                            track_tools(body, tool_names_used(data), model)
                        except Exception:
                            pass
                elif resp.status_code < 400:
                    log_unrecognised(provider, path, resp.status_code,
                                     resp.headers.get("content-type", ""), shape_of(data))
            except ValueError:
                pass
        return Response(content, status_code=resp.status_code, headers=out_headers)

    async def relay():
        usage, buf, seen, used = {}, "", set(), []
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
                if not measure:
                    continue
                buf += chunk.decode("utf-8", errors="ignore")
                *lines, buf = buf.split("\n")
                for line in lines:
                    if not line.startswith("data:"):
                        continue
                    try:
                        event = json.loads(line[5:])
                    except ValueError:
                        continue
                    if isinstance(event, dict) and len(seen) < 30:
                        seen.add(event.get("type") or ",".join(sorted(event.keys())))
                    found = find_usage(event)
                    if found:
                        usage.update({k: v for k, v in found.items() if v is not None})
                    used.extend(tool_names_used(event))
        finally:
            await resp.aclose()
            if usage:
                log_step(provider, model, body, usage, started)
                if provider == "anthropic":
                    try:
                        track_tools(body, used, model)
                    except Exception:                    # the tally must never break a request
                        pass
            elif measure and resp.status_code < 400:
                log_unrecognised(provider, path, resp.status_code,
                                 resp.headers.get("content-type", ""),
                                 {"stream_events": sorted(seen)})

    return StreamingResponse(relay(), status_code=resp.status_code, headers=out_headers)


SETUP_TEXT = """
Loop Meter {version} setup guide

There are two modes. Pick the one that matches how your tool signs in.

1) API KEY  (tested)   ->  python3 loop_meter.py
   Claude Code ......... export ANTHROPIC_BASE_URL=http://127.0.0.1:{port}/anthropic
   Codex (API key) ..... codex -c openai_base_url=http://127.0.0.1:{port}/openai/v1
   Gemini CLI (API key)  export GOOGLE_GEMINI_BASE_URL=http://127.0.0.1:{port}/gemini
   OpenAI-compatible ... set the tool's base URL to http://127.0.0.1:{port}/openai/v1
   Other providers ..... python3 loop_meter.py --upstream NAME=https://api.example.com
                         then use http://127.0.0.1:{port}/NAME as the base URL

2) LOGIN  (experimental) ->  python3 loop_meter.py intercept
   For ChatGPT login in Codex, Google login, Claude subscription login, and others.
   Needs mitmproxy:  brew install mitmproxy   (or: pipx install mitmproxy)
   In the tab where you run your tool:
     export HTTPS_PROXY=http://127.0.0.1:8080
     export NODE_EXTRA_CA_CERTS=~/.mitmproxy/mitmproxy-ca-cert.pem   # Node tools
     export SSL_CERT_FILE=~/.mitmproxy/mitmproxy-ca-cert.pem         # most others
   Some tools ignore both settings and only trust certificates in your system
   keychain. Trusting the mitmproxy certificate there lets it read ALL HTTPS
   traffic that goes through it, so only do that if you understand the risk.

Only the terminal tab where you set these variables is measured.
See your own chart:   python3 loop_meter.py chart
Find unused tools:    python3 loop_meter.py tools
Share anonymous stats (opt-in, token counts only):  python3 loop_meter.py share
Something not working?  python3 loop_meter.py report   then attach the file to
an issue at {issues}
"""


def setup_guide(port):
    print(SETUP_TEXT.format(version=VERSION, port=port, issues=ISSUES_URL))


def run_intercept(port):
    """Login mode: run the mitmproxy add-on that sits next to this file."""
    addon = os.path.join(os.path.dirname(os.path.abspath(__file__)), "loop_meter_intercept.py")
    exe = shutil.which("mitmdump")
    if not exe:
        sys.exit("Login mode needs mitmproxy. Install it with:  brew install mitmproxy")
    if not os.path.exists(addon):
        sys.exit(f"Missing {addon}. Keep loop_meter_intercept.py next to loop_meter.py.")
    print(f"Loop Meter {VERSION}, login mode, on http://127.0.0.1:{port}")
    print("Run  python3 loop_meter.py setup  in another tab to see how to connect your tool.")
    os.execv(exe, [exe, "-q", "-p", str(port), "-s", addon])


def _tail(path, n):
    try:
        with open(path) as f:
            return f.readlines()[-n:]
    except OSError:
        return []


def make_report():
    """Bug report with versions, recent step numbers and unreadable reply shapes.
    Logs never contain prompts, code or keys, so the report doesn't either."""
    lines = [
        f"Loop Meter version: {VERSION}",
        f"OS: {platform.platform()}",
        f"Python: {platform.python_version()}",
        f"mitmproxy installed: {'yes' if shutil.which('mitmdump') else 'no'}",
        "Base URL settings in this tab:",
    ]
    for var in ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "GOOGLE_GEMINI_BASE_URL",
                "HTTPS_PROXY", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE"):
        val = os.environ.get(var, "").split("?")[0]
        if "@" in val:                                   # hide user:password@ in URLs
            scheme, _, rest = val.rpartition("://")
            val = (scheme + "://" if scheme else "") + "***@" + rest.split("@")[-1]
        lines.append(f"  {var} = {val or '(not set)'}")
    lines += ["", "Last 20 measured steps:"] + [l.rstrip() for l in _tail("loop_meter.jsonl", 20)]
    lines += ["", "Replies the meter could not read (shape only):"]
    lines += [l.rstrip() for l in _tail(DEBUG_LOG, 30)] or ["  (none)"]
    lines += ["", "What happened? (tool, login type, what you expected):", ""]
    with open("loop_meter_report.txt", "w") as f:
        f.write("\n".join(lines) + "\n")
    print("Saved loop_meter_report.txt. Check it, then attach it to an issue at")
    print(ISSUES_URL)


def _sessions(rows):
    """Split log rows into sessions: a meter restart or a 15+ minute gap starts a new one."""
    out = []
    for r in rows:
        prev = out[-1][-1] if out else None
        new = prev is None or r.get("step", 0) <= prev.get("step", 0) or (
            r.get("ts") and prev.get("ts") and r["ts"] - prev["ts"] > 900)
        if new:
            out.append([r])
        else:
            out[-1].append(r)
    return out


def make_share(log_path):
    """Opt-in: build an anonymous summary, show it, and open a pre-filled GitHub issue.
    Contains token counts only. Never prompts, code, file names, keys or paths."""
    import urllib.parse
    import webbrowser
    try:
        rows = [json.loads(l) for l in open(log_path) if l.strip()]
    except OSError:
        sys.exit(f"No log found at {log_path}. Run the meter and use your tool first.")
    rows = [r for r in rows if r.get("input_total", 0) > 5000]
    sessions = [s for s in _sessions(rows) if len(s) >= 5]
    if not sessions:
        sys.exit("Not enough data yet. Share after at least one session of 5+ steps.")
    steps = [r for s in sessions for r in s]
    tot = sum(r["input_total"] for r in steps)
    cr = sum(r["cache_read"] for r in steps)
    cw = sum(r.get("cache_write", 0) for r in steps)
    money, unknown = total_cost(steps)
    providers = sorted({str(r.get("provider", "?")) for r in steps})
    models = sorted({str(r.get("model", "?")) for r in steps})
    avg = lambda xs: round(sum(xs) / len(xs))
    summary = {
        "loop_meter": VERSION,
        "os": platform.system(),
        "providers": providers,
        "models": models,
        "sessions": len(sessions),
        "steps": len(steps),
        "avg_steps_per_session": avg([len(s) for s in sessions]),
        "avg_starting_context": avg([max(r["input_total"] for r in s[:3]) for s in sessions]),
        "avg_peak_context": avg([max(r["input_total"] for r in s) for s in sessions]),
        "cache_hit_pct": round(100 * cr / tot, 1),
        "est_cost_usd": round(money["total"], 2),
        "reread_share_of_cost_pct": round(100 * money["reread"] / money["total"], 1) if money["total"] else None,
        "output_share_of_cost_pct": round(100 * money["output"] / money["total"], 1) if money["total"] else None,
        "steps_with_unknown_price": unknown,
    }
    text = json.dumps(summary, indent=2)
    print("This is everything that would be shared (token counts only):\n")
    print(text)
    answer = input("\nOpen a pre-filled GitHub issue to share it publicly? [y/N] ").strip().lower()
    if answer != "y":
        print("Nothing shared.")
        return
    body = ("Anonymous Loop Meter stats. Shared with `python3 loop_meter.py share`.\n\n"
            "Tool I used (optional, e.g. Claude Code, Codex): \n\n```json\n" + text + "\n```\n")
    url = (ISSUES_URL.rstrip("/") + "/new?" + urllib.parse.urlencode(
        {"title": f"[stats] {', '.join(providers)}: {len(steps)} steps", "body": body}))
    webbrowser.open(url)
    print("Opened your browser. Review the issue, then click Submit to share. Thank you!")


def make_chart(log_path, out_path="loop_tax_chart.png"):
    """Chart every measured step: re-read from cache vs billed at full price."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        sys.exit("The chart needs matplotlib:  python3 -m pip install matplotlib")
    try:
        rows = [json.loads(l) for l in open(log_path) if l.strip()]
    except OSError:
        sys.exit(f"No log found at {log_path}. Run the meter and use your tool first.")
    rows = [r for r in rows if r.get("input_total", 0) > 5000]      # skip tiny side calls
    if not rows:
        sys.exit("No agent steps in the log yet.")

    tot = sum(r["input_total"] for r in rows)
    cr = sum(r["cache_read"] for r in rows)
    cw = sum(r.get("cache_write", 0) for r in rows)
    money, unknown = total_cost(rows)

    x = list(range(1, len(rows) + 1))
    reread = [r["cache_read"] / 1000 for r in rows]
    full = [(r["input_total"] - r["cache_read"]) / 1000 for r in rows]

    fig, ax = plt.subplots(figsize=(12, 6.75), dpi=150)
    fig.subplots_adjust(left=0.08, right=0.97, top=0.74, bottom=0.14)
    ax.bar(x, reread, width=0.72, color="#f47230", edgecolor="white", linewidth=1,
           label="Re-read from cache (discounted)")
    ax.bar(x, full, bottom=reread, width=0.72, color="#257de0", edgecolor="white", linewidth=1,
           label="Full price: new content or cache miss")
    # mark new sessions: a meter restart, or a gap of 15+ minutes between steps
    for i in range(1, len(rows)):
        a, b = rows[i - 1], rows[i]
        restarted = b.get("step", 0) <= a.get("step", 0)
        long_gap = a.get("ts") and b.get("ts") and b["ts"] - a["ts"] > 900
        if restarted or long_gap:
            ax.axvline(i + 0.5, color="#999999", linestyle=":", linewidth=1.2)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.yaxis.grid(True, color="#eeeeee")
    ax.set_axisbelow(True)
    ax.set_xlabel("Agent step (dotted lines = new session)", color="#666666")
    ax.set_ylabel("Input tokens per step (thousands)", color="#666666")
    ax.legend(loc="upper left", frameon=False)
    fig.text(0.08, 0.92, "The Loop Tax, measured", fontsize=20, weight="bold")
    fig.text(0.08, 0.86, f"{tot / 1e6:.2f}M input tokens over {len(rows)} steps. "
             f"{100 * cr / tot:.0f}% was re-sent context served from cache.", fontsize=13)
    if money["total"]:
        d = "\\$"                                   # a plain $ starts maths mode in matplotlib
        fig.text(0.08, 0.81, f"Estimated cost {d}{money['total']:.2f}: writing code {d}{money['output']:.2f}, "
                 f"saving to cache {d}{money['cache_write']:.2f}, re-reading {d}{money['reread']:.2f} "
                 f"({100 * money['reread'] / money['total']:.0f}%).", fontsize=13)
    fig.text(0.08, 0.03, "Made with Loop Meter. Costs are estimates from published list prices"
             + (f"; {unknown} steps had no known price" if unknown else "") + ".",
             fontsize=8.5, color="#666666")
    fig.savefig(out_path)
    print(f"Saved {out_path}")


def main():
    p = argparse.ArgumentParser(
        description="Measure the Loop Tax of AI coding agents.",
        epilog="commands: proxy (default, API keys) | intercept (logins) | setup | chart | tools | share | report")
    p.add_argument("command", nargs="?", default="proxy",
                   choices=["proxy", "intercept", "setup", "chart", "tools", "share", "report"])
    p.add_argument("--port", type=int, help="default 8787, or 8080 for intercept")
    p.add_argument("--log", default="loop_meter.jsonl", help="where to save step logs")
    p.add_argument("--default", default="anthropic",
                   help="provider for requests with no prefix (default: anthropic)")
    p.add_argument("--upstream", action="append", default=[], metavar="NAME=URL",
                   help="add or override a provider, e.g. openrouter=https://openrouter.ai/api")
    p.add_argument("--no-inject-usage", dest="inject_usage", action="store_false",
                   help="don't ask OpenAI chat streams to include token usage")
    p.add_argument("--version", action="version", version=f"Loop Meter {VERSION}")
    args = p.parse_args()

    if args.command == "setup":
        return setup_guide(args.port or 8787)
    if args.command == "share":
        return make_share(args.log)
    if args.command == "chart":
        return make_chart(args.log)
    if args.command == "tools":
        cfg.log = args.log
        return make_tools_report()
    if args.command == "report":
        return make_report()
    if args.command == "intercept":
        return run_intercept(args.port or 8080)

    args.port = args.port or 8787
    for item in args.upstream:
        name, _, target = item.partition("=")
        if not name or not target:
            p.error(f"--upstream needs NAME=URL, got: {item}")
        UPSTREAMS[name.strip()] = target.strip()
    if args.default not in UPSTREAMS:
        p.error(f"--default must be one of: {', '.join(UPSTREAMS)}")
    cfg.__dict__.update(vars(args))

    print(f"Loop Meter {VERSION}, API key mode, on http://127.0.0.1:{args.port}   (log: {args.log})")
    for name, target in UPSTREAMS.items():
        mark = "  (default)" if name == args.default else ""
        print(f"  /{name:<10} -> {target}{mark}")
    print("Run  python3 loop_meter.py setup  to see how to connect each tool.")
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
