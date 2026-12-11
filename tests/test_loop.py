"""Tests for Loop Meter. Run with:  python3 -m pytest -q"""

import importlib
import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import loop_meter  # noqa: E402
import loop_prices  # noqa: E402


# ---------- usage parsing ----------

def test_normalise_every_provider():
    n = loop_meter.normalise
    assert n({"input_tokens": 10, "cache_creation_input_tokens": 100,
              "cache_read_input_tokens": 900, "output_tokens": 5}) == (1010, 100, 900, 5)
    assert n({"prompt_tokens": 2000, "prompt_tokens_details": {"cached_tokens": 1500},
              "completion_tokens": 30}) == (2000, 0, 1500, 30)
    assert n({"input_tokens": 3000, "input_tokens_details": {"cached_tokens": 2800},
              "output_tokens": 77}) == (3000, 0, 2800, 77)
    assert n({"promptTokenCount": 4000, "cachedContentTokenCount": 3500,
              "candidatesTokenCount": 60, "thoughtsTokenCount": 40}) == (4000, 0, 3500, 100)


def test_find_usage_in_stream_events():
    f = loop_meter.find_usage
    assert f({"type": "message_start", "message": {"usage": {"input_tokens": 1}}}) == {"input_tokens": 1}
    assert f({"type": "response.completed", "response": {"usage": {"input_tokens": 2}}}) == {"input_tokens": 2}
    assert f({"usageMetadata": {"promptTokenCount": 3}}) == {"promptTokenCount": 3}
    assert f({"choices": [], "usage": {"prompt_tokens": 4}}) == {"prompt_tokens": 4}
    assert f({"type": "content_block_delta"}) is None
    assert f("not a dict") is None


# ---------- prices ----------

def test_prices_for_known_models():
    assert loop_prices.prices_for("claude-sonnet-5-5") == (2, 2.50, 0.10, 10)
    assert loop_prices.prices_for("claude-sonnet-4-20250514") == (3, 3.75, 0.30, 15)
    assert loop_prices.prices_for("claude-haiku-5-5", 150_000) == loop_prices.HAIKU_55_LONG
    assert loop_prices.prices_for("gpt-5") is None


def test_cost_of_one_step():
    c = loop_prices.cost_of({"model": "claude-sonnet-5-5", "input_total": 100_000,
                             "cache_read": 95_000, "cache_write": 5_000, "output": 1_000})
    assert c["reread"] == pytest.approx(0.0095)
    assert c["cache_write"] == pytest.approx(0.0125)
    assert c["output"] == pytest.approx(0.01)
    assert c["total"] == pytest.approx(0.032)


# ---------- the proxy, end to end against a fake API ----------

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def fake_api():
    import uvicorn
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse, StreamingResponse

    app = FastAPI()
    seen = []

    @app.post("/v1/messages")
    async def messages(r: Request):
        body = await r.json()
        seen.append(body)
        usage = {"input_tokens": 10, "cache_creation_input_tokens": 1000,
                 "cache_read_input_tokens": 9000}
        content = [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}] if body.get("tools") else []
        if not body.get("stream"):
            return JSONResponse({"content": content, "usage": {**usage, "output_tokens": 5}})

        async def events():
            yield "data: " + json.dumps({"type": "message_start",
                                         "message": {"usage": {**usage, "output_tokens": 1}}}) + "\n\n"
            for block in content:
                yield "data: " + json.dumps({"type": "content_block_start", "index": 0,
                                             "content_block": block}) + "\n\n"
            yield "data: " + json.dumps({"type": "message_delta", "usage": {"output_tokens": 42}}) + "\n\n"
        return StreamingResponse(events(), media_type="text/event-stream")

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
            break
        except OSError:
            time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", seen
    server.should_exit = True


@pytest.fixture(autouse=True)
def fresh_http_client():
    """Each test runs its own event loop, so give the proxy a new connection pool."""
    import httpx
    loop_meter.client = httpx.AsyncClient(timeout=None)
    yield


def test_proxy_logs_streaming_and_plain_replies(fake_api, tmp_path):
    from fastapi.testclient import TestClient
    url, seen = fake_api
    loop_meter.UPSTREAMS["anthropic"] = url
    loop_meter.cfg.log = str(tmp_path / "log.jsonl")
    body = {"model": "claude-sonnet-5-5", "messages": [{"role": "user", "content": "hi"}]}
    with TestClient(loop_meter.app) as client:        # one event loop for the whole test
        r = client.post("/anthropic/v1/messages", json={**body, "stream": True})
        assert r.status_code == 200 and "message_delta" in r.text
        r = client.post("/anthropic/v1/messages", json=body)
        assert r.json()["usage"]["output_tokens"] == 5

    rows = [json.loads(l) for l in open(loop_meter.cfg.log)]
    assert [r["output"] for r in rows] == [42, 5]
    assert rows[0]["input_total"] == 10010 and rows[0]["cache_read"] == 9000
    assert rows[0]["cost_usd"] > 0
    assert seen[-1] == body                       # forwarded unchanged


def test_unused_tools_are_found(fake_api, tmp_path, capsys):
    from fastapi.testclient import TestClient
    url, _ = fake_api
    loop_meter.UPSTREAMS["anthropic"] = url
    loop_meter.cfg.log = str(tmp_path / "log.jsonl")
    tools = [{"name": "Read", "description": "read a file", "input_schema": {"type": "object"}},
             {"name": "mcp__github__create_issue", "description": "x" * 4000, "input_schema": {}},
             {"name": "mcp__github__list_prs", "description": "y" * 2000, "input_schema": {}},
             {"name": "mcp__lazy__search", "description": "z" * 4000, "input_schema": {},
              "defer_loading": True}]
    body = {"model": "claude-sonnet-5-5", "tools": tools,
            "messages": [{"role": "user", "content": "hi"}]}
    with TestClient(loop_meter.app) as client:
        for streaming in (True, False, True):
            client.post("/anthropic/v1/messages", json={**body, "stream": streaming})
    stats = json.load(open(tmp_path / "loop_tools.json"))
    assert stats["Read"]["uses"] == 3 and stats["Read"]["requests"] == 3
    assert stats["mcp__github__create_issue"]["uses"] == 0
    assert stats["mcp__github__create_issue"]["tokens"] > 900
    assert stats["mcp__lazy__search"]["tokens"] == 0          # deferred tools cost nothing
    loop_meter.make_tools_report()
    out = capsys.readouterr().out
    assert "github" in out and "never used" in out and "claude mcp remove github" in out
    assert "claude mcp remove lazy" not in out


# ---------- loop command: Claude Code settings ----------

@pytest.fixture
def cli(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    import loop_cli
    mod = importlib.reload(loop_cli)
    (tmp_path / ".loop").mkdir()
    return mod, tmp_path


def test_connect_and_disconnect_restore_settings_exactly(cli):
    mod, home = cli
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir()
    original = {"model": "sonnet", "env": {"FOO": "1"}}
    settings.write_text(json.dumps(original))

    assert mod.connect_claude()
    env = json.loads(settings.read_text())["env"]
    assert env["ANTHROPIC_BASE_URL"] == mod.BASE_URL and env["ENABLE_TOOL_SEARCH"] == "true"
    assert env["FOO"] == "1"
    assert list((home / ".loop").glob("claude-settings.backup.*.json"))

    mod.disconnect_claude()
    assert json.loads(settings.read_text()) == original


def test_existing_gateway_is_left_alone(cli):
    mod, home = cli
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://gateway.example.com"}}))
    assert not mod.connect_claude()
    assert json.loads(settings.read_text())["env"]["ANTHROPIC_BASE_URL"] == "https://gateway.example.com"


def test_invalid_settings_file_is_never_overwritten(cli):
    mod, home = cli
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text("{not json")
    assert not mod.connect_claude()
    assert settings.read_text() == "{not json"


# ---------- loop command: digest, linux units ----------

def test_digest_tips_mention_long_sessions_and_cold_cache(cli):
    mod, _ = cli
    now = time.time()
    rows = [{"ts": now - 3600 + i * 60, "step": i, "model": "claude-sonnet-5-5",
             "input_total": 60_000 + i * 4_000, "cache_read": 58_000 + i * 4_000,
             "cache_write": 2_000, "output": 1_000} for i in range(1, 15)]
    rows.append({"ts": rows[-1]["ts"] + 600, "step": 15, "model": "claude-sonnet-5-5",
                 "input_total": 120_000, "cache_read": 90_000, "cache_write": 30_000, "output": 500})
    tips = " ".join(mod.tips_for(rows))
    assert "100k" in tips and "pause" in tips


def test_linux_service_files(cli, monkeypatch):
    mod, home = cli
    calls = []
    monkeypatch.setattr(mod, "systemctl", lambda *a: calls.append(a) or type("R", (), {"returncode": 0})())
    monkeypatch.setattr(mod, "port_open", lambda: True)
    assert mod._start_service_linux()
    mod._start_helpers_linux()
    units = home / ".config" / "systemd" / "user"
    assert "ExecStart=" in (units / "loop-meter.service").read_text()
    assert "OnCalendar=Mon" in (units / "loop-digest.timer").read_text()
    assert ("enable", "--now", "loop-watchdog.timer", "loop-digest.timer") in calls
    monkeypatch.setattr(mod, "port_open", lambda: False)
    mod._stop_helpers_linux()
    mod._stop_service_linux()
    assert not any(units.iterdir())


# ---------- share: only numbers, never content ----------

def test_share_summary_holds_only_numbers(tmp_path, monkeypatch, capsys):
    log = tmp_path / "log.jsonl"
    with open(log, "w") as f:
        for i in range(1, 8):
            f.write(json.dumps({"ts": time.time() + i, "step": i, "provider": "anthropic",
                                "model": "claude-sonnet-5-5", "input_total": 40_000 + i * 1000,
                                "cache_read": 38_000 + i * 1000, "cache_write": 1_000,
                                "output": 500}) + "\n")
    monkeypatch.setattr("builtins.input", lambda *_: "n")
    loop_meter.make_share(str(log))
    out = capsys.readouterr().out
    summary = json.loads(out[out.index("{"): out.rindex("}") + 1])
    assert summary["steps"] == 7 and summary["est_cost_usd"] > 0
    assert "Nothing shared." in out
    for value in summary.values():
        assert isinstance(value, (int, float, list, type(None))) or value in ("anthropic", loop_meter.VERSION) \
            or value in ("Linux", "Darwin", "Windows")
