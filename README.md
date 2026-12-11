# Loop Meter

**See how much of your AI coding agent's bill is spent re-reading its own history.**

An AI agent doesn't answer once. It plans, edits, runs tests and tries again, and on every step it re-sends everything that came before. That's the Loop Tax. Prompt caching makes those re-reads cheaper, but they still add up, and most people never see it.

Loop Meter is a small local proxy that sits between your coding tool and the model API. It changes nothing and records the token counts for every step, so you can see where your money (or your plan's usage limit) is going.

![The Loop Tax across three Claude Code sessions](docs/loop_tax_chart.svg)

In our first tests (Claude Code, Sonnet 5.5, 7 sessions):

- **93 to 95%** of input tokens were context re-sent from earlier steps.
- Each session started at **36k to 70k tokens** before doing any work, and grew every step, up to about **125k**.
- In dollars, at Anthropic's list prices: writing code (output) was **45 to 64%** of the cost, saving context to the cache **20 to 37%**, and re-reading old context **11 to 19%**. Prompt caching makes re-reading cheap; the bigger costs are cache writes (including rebuilds after you pause) and long sessions that never get cleared.

These are small tests on one tool. Run it on your own work and see what you get.

## Install (one line, macOS or Linux)

```bash
curl -fsSL https://raw.githubusercontent.com/rats234/loop/main/install.sh | sh
```

Or with Homebrew:

```bash
brew tap rats234/loop https://github.com/rats234/loop
brew install loop-meter
loop on
```

That's it. Loop runs in the background (and starts when you log in), and Claude Code is connected automatically. Keep using Claude Code as normal.

```bash
loop status   # is it running, and what you spent today and this week, in dollars
loop digest   # last week's summary with tips (also a Mac notification every Monday at 9:00)
loop doctor   # check everything and fix what's broken
loop chart    # chart your sessions
loop tools    # find MCP servers and tools you pay for on every step but never use
loop off      # undo everything: stops Loop and puts Claude Code back exactly as it was
```

**Built not to break Claude Code.** A watchdog checks every 2 minutes. If Loop ever stops and can't be restarted, Claude Code is switched back to Anthropic directly and you get a notification.

Linux support is new and has been tested in simulation only so far; please report how it goes.

What the installer does: puts everything in `~/.loop` (with its own private Python environment), adds the `loop` command, registers a background service plus the weekly summary and watchdog (launchd on macOS, systemd user services on Linux), and adds two lines to the `env` block of `~/.claude/settings.json` (`ANTHROPIC_BASE_URL`, plus `ENABLE_TOOL_SEARCH=true` so MCP tool search stays on behind a proxy). It backs up your settings first, and `loop off` restores the original values. If you already use another gateway, it leaves Claude Code alone.

Open Claude Code sessions keep their old settings, so restart them after installing.

### Manual setup (any OS, other tools)

```bash
git clone https://github.com/rats234/loop.git
cd loop
python3 -m pip install -r requirements.txt
python3 loop_meter.py
```

In another terminal tab, point your tool at it. For Claude Code:

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8787/anthropic
claude
```

Each step prints a line like this:

```
step  14 | anthropic | claude-sonnet-5-5    | in  106,892 | cache write   5,212 | cache hit  95.1% | out    830
```

When you're done, make your own chart:

```bash
python3 loop_meter.py chart
```

## Find tools you pay for but never use

Every request carries the full definition of every tool your agent can use, including every tool of every MCP server you've connected, and they're re-sent on every step. `loop tools` (or `python3 loop_meter.py tools`) shows what each one costs and how often it's actually used:

```
MCP servers (you can remove these):
  github                     2 tools  ~  2.0k tokens/request  used    0x in   120 requests  ~$0.02  <- never used
  playwright                 1 tool   ~  0.6k tokens/request  used   12x in   120 requests  ~$0.01

  Never-used servers cost about $0.02 so far. To remove one from Claude Code:
    claude mcp remove github
```

Tools that load on demand (MCP tool search) aren't counted, since they don't ride along on every step. Tool names stay on your computer and are never included in `share`. Works with Claude Code and other tools that use Anthropic's API format.

## Share your numbers (optional)

```bash
python3 loop_meter.py share
```

This shows you an anonymous summary first (token counts, cache hit rate, models; never prompts, code, file names or keys), asks for a yes, then opens a pre-filled GitHub issue. Nothing is sent unless you click Submit. Shared numbers will go into a public "State of the Loop Tax" comparison across tools and setups.

## Supported tools

Run `python3 loop_meter.py setup` for the exact setup lines for each tool.

| Tool | Sign-in | Mode | Status |
|---|---|---|---|
| Claude Code | API key | API key mode | ✅ Tested |
| Claude Code | Claude Pro / Max subscription | API key mode | ✅ Tested |
| Codex CLI | OpenAI API key | API key mode | 🧪 Experimental |
| Gemini CLI | Gemini API key | API key mode | 🧪 Experimental |
| Any OpenAI-compatible tool | API key | API key mode | 🧪 Experimental |
| Codex CLI | ChatGPT login | Login mode | 🧪 Experimental |
| Other login-based tools | Login | Login mode | 🧪 Experimental |
| GitHub Copilot, Cursor | | | ❌ Not possible: their requests go through their own servers |

"Experimental" means it's built and passes our tests against sample responses, but hasn't been confirmed with the real tool yet. If you try one, please report how it went, good or bad.

Note: Gemini CLI's free Google sign-in for individuals has been discontinued by Google, so use a Gemini API key.

## Two modes

**API key mode** (`python3 loop_meter.py`) works with any tool that lets you change its API address. Each provider has its own path:

| Provider | Address to give your tool |
|---|---|
| Anthropic | `http://127.0.0.1:8787/anthropic` |
| OpenAI | `http://127.0.0.1:8787/openai/v1` |
| Google Gemini | `http://127.0.0.1:8787/gemini` |
| Anything else | `python3 loop_meter.py --upstream NAME=https://api.example.com`, then `http://127.0.0.1:8787/NAME` |

**Login mode** (`python3 loop_meter.py intercept`) is for tools that sign in with an account instead of an API key, and ignore address settings. It runs on [mitmproxy](https://mitmproxy.org), which reads your own HTTPS traffic so it can see the token counts.

```bash
brew install mitmproxy
python3 loop_meter.py intercept
```

Then, in the tab where you run your tool:

```bash
export HTTPS_PROXY=http://127.0.0.1:8080
export NODE_EXTRA_CA_CERTS=~/.mitmproxy/mitmproxy-ca-cert.pem   # Node-based tools
export SSL_CERT_FILE=~/.mitmproxy/mitmproxy-ca-cert.pem         # most others
```

⚠️ **About the certificate:** only the tab where you set these variables is measured. Some tools ignore these settings and only trust certificates in your system keychain. Adding the mitmproxy certificate there lets it read any HTTPS traffic sent through it, so only do that if you understand the risk, and remove it when you're done. Login mode only reads traffic; it never changes it.

## Options

```
python3 loop_meter.py [proxy | intercept | setup | chart | tools | share | report] [options]

  --port PORT          default 8787 (8080 for intercept)
  --log FILE           where to save step logs (default loop_meter.jsonl)
  --default NAME       provider for requests with no path prefix (default anthropic)
  --upstream NAME=URL  add or override a provider
  --no-inject-usage    don't ask OpenAI chat streams to include token usage
```

## Privacy

- Everything runs on your machine. Nothing is sent anywhere except to the API your tool was already calling.
- The log stores token counts, model names and timings only. No prompts, code, responses or keys.
- Requests and responses pass through unchanged. The one exception: for OpenAI chat streams, it asks the API to include token usage. Turn this off with `--no-inject-usage`.

## Reporting a problem

```bash
python3 loop_meter.py report
```

This creates `loop_meter_report.txt` with your versions, recent token counts, and the *shape* of any replies the meter couldn't read (field names only, never content). Check it, then attach it to a [new issue](https://github.com/rats234/loop/issues).

## Can't it just cut the tax automatically?

We tried. We built a reducer that trimmed old file contents and tool output from the agent's history in cache-friendly batches, then ran the same 12-feature task with and without it, unattended, two runs each. Every run finished with all tests passing. But with trimming on, Claude Code re-read the files it needed, took about 45 steps instead of 31, and **cost about 45% more** ($2.25 vs $1.56 per run on average). Prompt caching already absorbs most of the re-reading, and an agent that loses context simply fetches it again.

So Loop Meter measures and explains, and never edits your traffic. The savings that do work come from changing your setup, such as removing unused tools and servers that every step has to re-read.

## How the numbers are worked out

- **Re-sent context**: the share of input tokens served from the provider's prompt cache.
- **Dollars**: estimates from Anthropic's published list prices in [`loop_prices.py`](loop_prices.py) (checked December 2026). Discounts, subscriptions and price changes aren't reflected. Add or override prices in `~/.loop/prices.json`. Steps from models with unknown prices are counted in tokens but not in dollars.
- Tiny side calls (under 5,000 tokens) are left out of charts.

## Running the tests

```bash
python3 -m pip install fastapi uvicorn httpx matplotlib pytest
python3 -m pytest -q tests
```

## License

MIT
