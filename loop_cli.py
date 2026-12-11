#!/usr/bin/env python3
"""
loop: one-command control for Loop Meter.

  loop on       start Loop in the background (also at login) and connect Claude Code
  loop off      stop Loop and put Claude Code back exactly as it was
  loop status   is it running, and what has it measured today
  loop digest   last week's summary with tips (also sent as a Mac notification every Monday)
  loop doctor   check everything and fix what's broken
  loop chart    make a chart of your sessions
  loop tools    find tools and MCP servers you pay for on every step but never use
  loop share    share anonymous stats (opt-in)
  loop report   create a bug report
  loop update   get the latest version

Installed by install.sh into ~/.loop. Runs as a background service on macOS (launchd)
and on Linux (systemd user services).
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

sys.path.insert(0, str(Path.home() / ".loop"))
try:
    from loop_prices import total_cost, cost_of
except ImportError:
    total_cost = lambda rows: ({"total": 0.0, "reread": 0.0, "output": 0.0, "cache_write": 0.0,
                                "new_input": 0.0}, len(rows))
    cost_of = lambda row: None

HOME = Path.home()
LOOP_DIR = HOME / ".loop"
PYTHON = LOOP_DIR / "venv" / "bin" / "python"
METER = LOOP_DIR / "loop_meter.py"
LOG = LOOP_DIR / "loop_meter.jsonl"
STATE = LOOP_DIR / "state.json"
LABEL = "com.loopmeter.meter"
AGENTS = HOME / "Library" / "LaunchAgents"
PLIST = AGENTS / f"{LABEL}.plist"
LOOP_CMD = LOOP_DIR / "loop"
# helper jobs: weekly digest (Monday 9:00) and a watchdog every 2 minutes
HELPERS = {
    "com.loopmeter.digest": {"args": ["digest", "--notify"],
                             "when": "<key>StartCalendarInterval</key><dict><key>Weekday</key><integer>1</integer>"
                                     "<key>Hour</key><integer>9</integer><key>Minute</key><integer>0</integer></dict>"},
    "com.loopmeter.watchdog": {"args": ["watchdog"],
                               "when": "<key>StartInterval</key><integer>120</integer>"},
}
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


def _service_loaded_mac():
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


def write_helper(label, spec):
    args = "".join(f"<string>{a}</string>" for a in [str(LOOP_CMD)] + spec["args"])
    (AGENTS / f"{label}.plist").write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key><array>{args}</array>
  {spec["when"]}
  <key>StandardOutPath</key><string>{LOOP_DIR / (label + ".out")}</string>
  <key>StandardErrorPath</key><string>{LOOP_DIR / (label + ".out")}</string>
</dict>
</plist>
""")


def _start_helpers_mac():
    domain = f"gui/{os.getuid()}"
    AGENTS.mkdir(parents=True, exist_ok=True)
    for label, spec in HELPERS.items():
        launchctl("bootout", f"{domain}/{label}")
        write_helper(label, spec)
        if launchctl("bootstrap", domain, str(AGENTS / f"{label}.plist")).returncode != 0:
            launchctl("load", "-w", str(AGENTS / f"{label}.plist"))


def _stop_helpers_mac():
    for label in HELPERS:
        launchctl("bootout", f"gui/{os.getuid()}/{label}")
        p = AGENTS / f"{label}.plist"
        if p.exists():
            p.unlink()


def _notify_mac(title, text):
    esc = lambda t: t.replace("\\", "\\\\").replace('"', '\\"')
    subprocess.run(["osascript", "-e", f'display notification "{esc(text)}" with title "{esc(title)}"'],
                   capture_output=True)


def _start_service_mac():
    domain = f"gui/{os.getuid()}"
    if _service_loaded_mac():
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


def _stop_service_mac():
    if _service_loaded_mac():
        launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
    if PLIST.exists():
        PLIST.unlink()
    for _ in range(40):                         # wait until it has really stopped
        if not port_open():
            break
        time.sleep(0.25)


# ---------- Linux: systemd user services ----------

UNITS = HOME / ".config" / "systemd" / "user"
LINUX_UNITS = {
    "loop-meter.service": f"""[Unit]
Description=Loop Meter (measures the Loop Tax of AI coding agents)

[Service]
ExecStart={PYTHON} {METER} --port {PORT} --log {LOG}
WorkingDirectory={LOOP_DIR}
Restart=always
RestartSec=2

[Install]
WantedBy=default.target
""",
    "loop-watchdog.service": f"""[Unit]
Description=Loop Meter watchdog

[Service]
Type=oneshot
ExecStart={LOOP_CMD} watchdog
""",
    "loop-watchdog.timer": """[Unit]
Description=Run the Loop Meter watchdog every 2 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=2min

[Install]
WantedBy=timers.target
""",
    "loop-digest.service": f"""[Unit]
Description=Loop Meter weekly digest

[Service]
Type=oneshot
ExecStart={LOOP_CMD} digest --notify
""",
    "loop-digest.timer": """[Unit]
Description=Loop Meter weekly digest, Mondays at 9:00

[Timer]
OnCalendar=Mon *-*-* 09:00:00
Persistent=true

[Install]
WantedBy=timers.target
""",
}


def systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)


def _service_loaded_linux():
    return systemctl("is-enabled", "loop-meter.service").returncode == 0


def _start_service_linux():
    UNITS.mkdir(parents=True, exist_ok=True)
    (UNITS / "loop-meter.service").write_text(LINUX_UNITS["loop-meter.service"])
    systemctl("daemon-reload")
    systemctl("enable", "loop-meter.service")
    systemctl("restart", "loop-meter.service")
    for _ in range(40):
        if port_open():
            return True
        time.sleep(0.25)
    return False


def _stop_service_linux():
    systemctl("disable", "--now", "loop-meter.service")
    unit = UNITS / "loop-meter.service"
    if unit.exists():
        unit.unlink()
    systemctl("daemon-reload")
    for _ in range(40):
        if not port_open():
            break
        time.sleep(0.25)


def _start_helpers_linux():
    UNITS.mkdir(parents=True, exist_ok=True)
    for name, text in LINUX_UNITS.items():
        if name != "loop-meter.service":
            (UNITS / name).write_text(text)
    systemctl("daemon-reload")
    systemctl("enable", "--now", "loop-watchdog.timer", "loop-digest.timer")


def _stop_helpers_linux():
    systemctl("disable", "--now", "loop-watchdog.timer", "loop-digest.timer")
    for name in LINUX_UNITS:
        if name != "loop-meter.service" and (UNITS / name).exists():
            (UNITS / name).unlink()
    systemctl("daemon-reload")


def _notify_linux(title, text):
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", title, text], capture_output=True)


# ---------- pick the right implementation for this computer ----------

IS_MAC = platform.system() == "Darwin"
IS_LINUX = platform.system() == "Linux"
SUPPORTED = IS_MAC or (IS_LINUX and shutil.which("systemctl") is not None)


def service_loaded():
    return _service_loaded_mac() if IS_MAC else _service_loaded_linux() if SUPPORTED else False


def start_service():
    return _start_service_mac() if IS_MAC else _start_service_linux()


def stop_service():
    return _stop_service_mac() if IS_MAC else _stop_service_linux()


def start_helpers():
    return _start_helpers_mac() if IS_MAC else _start_helpers_linux()


def stop_helpers():
    return _stop_helpers_mac() if IS_MAC else _stop_helpers_linux()


def notify(title, text):
    """Desktop notification. Quietly does nothing where it isn't available."""
    if IS_MAC:
        _notify_mac(title, text)
    elif IS_LINUX:
        _notify_linux(title, text)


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
    if not SUPPORTED:
        sys.exit("loop on runs Loop as a background service on macOS and on Linux with systemd.\n"
                 f"Here, run it by hand:  {PYTHON} {METER}   and set ANTHROPIC_BASE_URL={BASE_URL}")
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
    start_helpers()
    say("  ✓ weekly summary every Monday at 9:00, and a watchdog that keeps Claude Code working")
    if connect_claude():
        say("  ✓ Claude Code connected (new sessions are measured; restart open ones)")
    say("\nThat's it. Use Claude Code as normal. Check in any time with:  loop status")
    say("To undo everything:  loop off")


def cmd_off():
    disconnect_claude()
    say("  ✓ Claude Code put back as it was")
    if SUPPORTED:
        stop_helpers()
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
    loaded = service_loaded()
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
        money, unknown = total_cost(sel)
        say(f"\n{label}: about ${money['total']:.2f} over {len(sel)} steps"
            + (f" ({unknown} steps with unknown prices not counted)" if unknown else ""))
        if money["total"]:
            say(f"  writing code (output) ${money['output']:.2f} | re-reading history ${money['reread']:.2f} "
                f"| saving history to cache ${money['cache_write']:.2f}")
        say(f"  {tot / 1e6:.2f}M input tokens, {100 * cr / tot:.0f}% re-read from cache, "
            f"peak context {max(r['input_total'] for r in sel) / 1000:.0f}k")
    last = rows[-1].get("ts")
    if last:
        say(f"\nLast step: {datetime.fromtimestamp(last).strftime('%a %H:%M')}")


def load_rows():
    try:
        rows = [json.loads(l) for l in open(LOG) if l.strip()]
    except OSError:
        return []
    return [r for r in rows if r.get("input_total", 0) > 5000]


def sessions_of(rows):
    out = []
    for r in rows:
        prev = out[-1][-1] if out else None
        if prev is None or r.get("step", 0) <= prev.get("step", 0) or \
                (r.get("ts") and prev.get("ts") and r["ts"] - prev["ts"] > 900):
            out.append([r])
        else:
            out[-1].append(r)
    return out


def tips_for(rows):
    """Plain-language tips from last week's data, most valuable first."""
    tips = []
    sess = sessions_of(rows)
    long_ones = [s for s in sess if max(r["input_total"] for r in s) > 100_000]
    if long_ones:
        tips.append((sum((total_cost(s)[0]["reread"]) for s in long_ones),
                     f"{len(long_ones)} session{'s' if len(long_ones) != 1 else ''} grew past 100k tokens. Type /clear when you switch "
                     "tasks so the next one starts small."))
    # cold cache: a big cache write after a pause of 5+ minutes
    cold = [b for a, b in zip(rows, rows[1:]) if a.get("ts") and b.get("ts")
            and b["ts"] - a["ts"] > 300 and b.get("cache_write", 0) > 15_000]
    if cold:
        tips.append((sum((cost_of(r) or {}).get("cache_write", 0) for r in cold),
                     f"{'Once' if len(cold) == 1 else str(len(cold)) + ' times'} you came back after a pause and the cache had expired. "
                     "Finishing a step before a break avoids paying to rebuild it."))
    starts = [max(r["input_total"] for r in s[:3]) for s in sess if len(s) >= 3]
    if starts and sum(starts) / len(starts) > 40_000:
        tips.append((0, f"Sessions start at about {sum(starts) / len(starts) / 1000:.0f}k tokens before any "
                        "work. Unused MCP servers and long CLAUDE.md files add to every step."))
    try:
        with open(LOOP_DIR / "loop_tools.json") as f:
            tools = json.load(f)
        servers = {}
        for name, e in tools.items():
            if name.startswith("mcp__") and name.count("__") >= 2:
                v = servers.setdefault(name.split("__")[1], [0, 0.0])
                v[0] += e.get("uses", 0)
                v[1] += e.get("cost_usd", 0)
        idle = [(srv, cost) for srv, (uses, cost) in servers.items() if uses == 0 and cost > 0]
        if idle:
            many = len(idle) > 1
            tips.append((sum(c for _, c in idle),
                         f"MCP server{'s' if many else ''} {', '.join(s_ for s_, _ in idle)} "
                         f"rode along on every step but {'were' if many else 'was'} never used. "
                         f"Run 'loop tools' to see how to remove {'them' if many else 'it'}."))
    except (OSError, ValueError):
        pass
    return [t for _, t in sorted(tips, key=lambda x: -x[0])]


def cmd_digest(notify_too=False):
    week = [r for r in load_rows() if r.get("ts", 0) >= time.time() - 7 * 86400]
    if not week:
        say("No Claude Code activity measured in the last 7 days.")
        return
    money, unknown = total_cost(week)
    sess = sessions_of(week)
    head = f"Last 7 days: about ${money['total']:.2f} across {len(sess)} sessions"
    say(head)
    if money["total"]:
        say(f"  ${money['output']:.2f} writing code, ${money['reread']:.2f} re-reading history "
            f"({100 * money['reread'] / money['total']:.0f}%), ${money['cache_write']:.2f} saving to cache")
    tips = tips_for(week)
    for t in tips:
        say(f"  Tip: {t}")
    if notify_too:
        notify("Loop: your week in AI coding",
               f"{head}. " + (tips[0] if tips else "No easy savings spotted. Nice."))


def doctor_checks():
    """Return a list of (ok, message, fix_name)."""
    out = []
    out.append((PYTHON.exists() and METER.exists(), "Loop files installed in ~/.loop", "reinstall"))
    loaded = service_loaded() if SUPPORTED else True
    out.append((loaded, "Background service registered", "restart"))
    out.append((port_open(), "Loop answering on port 8787", "restart"))
    connected = claude_connected()
    out.append((connected, "Claude Code sends its traffic through Loop", "connect"))
    return out


def cmd_doctor():
    checks = doctor_checks()
    for ok, msg, _ in checks:
        say(f"  {'✓' if ok else '✗'} {msg}")
    failed = [fix for ok, _, fix in checks if not ok]
    if not failed:
        say("\nEverything looks good.")
        return
    if "reinstall" in failed:
        say(f"\nFix: reinstall with  curl -fsSL {INSTALL_URL} | sh")
        return
    if "restart" in failed:
        say("\nRestarting Loop...")
        if start_service():
            say("  ✓ Loop is running again")
        else:
            say("  ✗ Loop won't start. Putting Claude Code back so it keeps working.")
            disconnect_claude()
            say("  ✓ Claude Code now talks to Anthropic directly. Run 'loop on' to try again later.")
            return
    if "connect" in failed and connect_claude():
        say("  ✓ Claude Code connected")


def cmd_watchdog():
    """Runs every 2 minutes. If Loop is down while Claude Code depends on it, try to bring it
    back; if that fails, put Claude Code back so it keeps working, and say so."""
    if not claude_connected() or port_open():
        return
    if start_service():
        return
    disconnect_claude()
    notify("Loop stopped working",
           "Claude Code has been switched back to Anthropic directly so it keeps working. "
           "Run 'loop doctor' to see what happened.")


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
    elif cmd == "digest":
        cmd_digest(notify_too="--notify" in sys.argv)
    elif cmd == "doctor":
        cmd_doctor()
    elif cmd == "watchdog":
        cmd_watchdog()
    elif cmd in ("chart", "tools", "share", "report", "setup"):
        passthrough(cmd)
    elif cmd == "update":
        cmd_update()
    else:
        print(__doc__)
        sys.exit(0 if cmd in ("help", "-h", "--help") else 1)


if __name__ == "__main__":
    try:
        main()
    except BrokenPipeError:              # output piped into head/less and closed early
        sys.stderr.close()
