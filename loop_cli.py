#!/usr/bin/env python3
"""
loop: one-command control for Loop Meter.

  loop on       start Loop in the background (also at login) and connect Claude Code
  loop off      stop Loop and put Claude Code back exactly as it was
  loop status   is it running, and what has it measured today
  loop chart    make a chart of your sessions
  loop share    share anonymous stats (opt-in)
  loop report   create a bug report
  loop update   get the latest version

Installed by install.sh into ~/.loop. macOS for now.
"""

import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HOME = Path.home()
LOOP_DIR = HOME / ".loop"
PYTHON = LOOP_DIR / "venv" / "bin" / "python"
METER = LOOP_DIR / "loop_meter.py"
LOG = LOOP_DIR / "loop_meter.jsonl"
STATE = LOOP_DIR / "state.json"
LABEL = "com.loopmeter.meter"
PLIST = HOME / "Library" / "LaunchAgents" / f"{LABEL}.plist"
CLAUDE_SETTINGS = HOME / ".claude" / "settings.json"
PORT = 8787
BASE_URL = f"http://127.0.0.1:{PORT}/anthropic"
# Claude Code turns MCP tool search off when it talks to a proxy. Keep it on,
# otherwise every step would carry the full definitions of all MCP tools.
OUR_ENV = {"ANTHROPIC_BASE_URL": BASE_URL, "ENABLE_TOOL_SEARCH": "true"}
INSTALL_URL = "https://raw.githubusercontent.com/rats234/loop/main/install.sh"


# ---------- helpers ----------

def say(msg=""):
    print(msg, flush=True)


def port_open():
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", PORT)) == 0


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_json_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def launchctl(*args):
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def service_loaded():
    return launchctl("print", f"gui/{os.getuid()}/{LABEL}").returncode == 0


# ---------- the background service ----------

def write_plist():
    out = LOOP_DIR / "meter.out"
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{PYTHON}</string>
    <string>{METER}</string>
    <string>--port</string><string>{PORT}</string>
    <string>--log</string><string>{LOG}</string>
  </array>
  <key>WorkingDirectory</key><string>{LOOP_DIR}</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>2</integer>
  <key>StandardOutPath</key><string>{out}</string>
  <key>StandardErrorPath</key><string>{out}</string>
</dict>
</plist>
"""
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_text(plist)


def start_service():
    domain = f"gui/{os.getuid()}"
    if service_loaded():
        launchctl("bootout", f"{domain}/{LABEL}")
        time.sleep(1)
    write_plist()
    r = launchctl("bootstrap", domain, str(PLIST))
    if r.returncode != 0:                       # older macOS
        launchctl("load", "-w", str(PLIST))
    for _ in range(40):
        if port_open():
            return True
        time.sleep(0.25)
    return False


def stop_service():
    if service_loaded():
        launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
    if PLIST.exists():
        PLIST.unlink()
    for _ in range(40):                         # wait until it has really stopped
        if not port_open():
            break
        time.sleep(0.25)


# ---------- Claude Code settings ----------

def connect_claude():
    """Set our env values in ~/.claude/settings.json, remembering what was there before."""
    try:
        settings = load_json(CLAUDE_SETTINGS, {})
    except ValueError:
        say(f"  ! {CLAUDE_SETTINGS} isn't valid JSON, so I left it alone.")
        say(f"    Fix it, then run: loop on")
        return False
    env = settings.get("env") or {}
    current = env.get("ANTHROPIC_BASE_URL")
    if current and current != BASE_URL:
        say(f"  ! Claude Code already uses another endpoint: {current}")
        say("    I didn't change it, so Claude Code isn't measured yet.")
        return False

    state = load_json(STATE, {})
    if "previous_env" not in state:             # first time: remember the originals
        if CLAUDE_SETTINGS.exists():
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            shutil.copy2(CLAUDE_SETTINGS, LOOP_DIR / f"claude-settings.backup.{stamp}.json")
        state["previous_env"] = {k: env.get(k) for k in OUR_ENV}
        state["settings_existed"] = CLAUDE_SETTINGS.exists()
        write_json_atomic(STATE, state)

    env.update(OUR_ENV)
    settings["env"] = env
    write_json_atomic(CLAUDE_SETTINGS, settings)
    return True


def disconnect_claude():
    """Put back the values that were there before `loop on`. Only touch our own keys."""
    state = load_json(STATE, {})
    previous = state.get("previous_env")
    if previous is None or not CLAUDE_SETTINGS.exists():
        return
    try:
        settings = load_json(CLAUDE_SETTINGS, {})
    except ValueError:
        say(f"  ! {CLAUDE_SETTINGS} isn't valid JSON. Remove the ANTHROPIC_BASE_URL line by hand.")
        return
    env = settings.get("env") or {}
    for key, ours in OUR_ENV.items():
        if env.get(key) != ours:
            continue                            # the user changed it since, leave it
        if previous.get(key) is None:
            env.pop(key, None)
        else:
            env[key] = previous[key]
    if env:
        settings["env"] = env
    else:
        settings.pop("env", None)
    write_json_atomic(CLAUDE_SETTINGS, settings)
    state.pop("previous_env", None)
    state.pop("settings_existed", None)
    write_json_atomic(STATE, state)


def claude_connected():
    try:
        return (load_json(CLAUDE_SETTINGS, {}).get("env") or {}).get("ANTHROPIC_BASE_URL") == BASE_URL
    except ValueError:
        return False


# ---------- commands ----------

def cmd_on():
    if platform.system() != "Darwin":
        sys.exit("loop on runs Loop as a background service on macOS. On other systems, run:\n"
                 f"  {PYTHON} {METER}   and set ANTHROPIC_BASE_URL={BASE_URL}")
    if not METER.exists() or not PYTHON.exists():
        sys.exit(f"Loop isn't installed properly. Reinstall with:\n  curl -fsSL {INSTALL_URL} | sh")
    if port_open() and not service_loaded():
        sys.exit(f"Something else is using port {PORT} (maybe a meter you started by hand).\n"
                 f"Stop it first, e.g.:  lsof -ti :{PORT} | xargs kill   then run: loop on")
    say("Starting Loop in the background...")
    if not start_service():
        tail = (LOOP_DIR / "meter.out").read_text()[-800:] if (LOOP_DIR / "meter.out").exists() else ""
        stop_service()
        sys.exit("Loop didn't start, so I changed nothing in Claude Code.\n" + tail)
    say("  ✓ running, and it will start automatically when you log in")
    if connect_claude():
        say("  ✓ Claude Code connected (new sessions are measured; restart open ones)")
    say("\nThat's it. Use Claude Code as normal. Check in any time with:  loop status")
    say("To undo everything:  loop off")


def cmd_off():
    disconnect_claude()
    say("  ✓ Claude Code put back as it was")
    if platform.system() == "Darwin":
        stop_service()
    say("  ✓ Loop stopped and removed from login items")
    say(f"Your measurements are kept in {LOOP_DIR}. Turn it back on with:  loop on")


def summarise(rows):
    tot = sum(r["input_total"] for r in rows)
    cr = sum(r.get("cache_read", 0) for r in rows)
    out = sum(r.get("output", 0) for r in rows)
    return tot, cr, out


def cmd_status():
    running = port_open()
    loaded = service_loaded() if platform.system() == "Darwin" else False
    say(f"Loop:         {'running' if running else 'NOT running'}"
        f"{'' if loaded or not running else ' (started by hand, not as a service)'}")
    say(f"Claude Code:  {'connected' if claude_connected() else 'not connected'}")
    if loaded and not running:
        say("  ! The service is loaded but not answering. Claude Code calls will fail.")
        say("    Fix: loop on   (or undo with: loop off)")
    rows = []
    try:
        rows = [json.loads(l) for l in open(LOG) if l.strip()]
    except OSError:
        pass
    rows = [r for r in rows if r.get("input_total", 0) > 5000]
    if not rows:
        say("\nNothing measured yet. Use Claude Code and check back.")
        return
    today = datetime.now().date()
    week_ago = time.time() - 7 * 86400
    for label, sel in (("Today", [r for r in rows if r.get("ts") and
                                  datetime.fromtimestamp(r["ts"]).date() == today]),
                       ("Last 7 days", [r for r in rows if r.get("ts", 0) >= week_ago])):
        if not sel:
            say(f"\n{label}: nothing measured")
            continue
        tot, cr, out = summarise(sel)
        say(f"\n{label}: {len(sel)} steps | {tot / 1e6:.2f}M input tokens "
            f"({100 * cr / tot:.0f}% re-read from cache) | {out / 1000:.0f}k output tokens "
            f"| peak context {max(r['input_total'] for r in sel) / 1000:.0f}k")
    last = rows[-1].get("ts")
    if last:
        say(f"\nLast step: {datetime.fromtimestamp(last).strftime('%a %H:%M')}")


def passthrough(command):
    os.chdir(LOOP_DIR)
    os.execv(str(PYTHON), [str(PYTHON), str(METER), command, "--log", str(LOG)])


def cmd_update():
    say("Updating Loop...")
    r = subprocess.run(["sh", "-c", f"curl -fsSL {INSTALL_URL} | sh"])
    sys.exit(r.returncode)


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "on":
        cmd_on()
    elif cmd == "off":
        cmd_off()
    elif cmd == "status":
        cmd_status()
    elif cmd in ("chart", "share", "report", "setup"):
        passthrough(cmd)
    elif cmd == "update":
        cmd_update()
    else:
        print(__doc__)
        sys.exit(0 if cmd in ("help", "-h", "--help") else 1)


if __name__ == "__main__":
    main()
