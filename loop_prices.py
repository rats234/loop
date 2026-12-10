"""
Model prices for Loop Meter, in US dollars per million tokens.

Source: Anthropic's pricing page (platform.claude.com/docs/en/about-claude/pricing),
checked 2026-12-11. Prices change, so treat costs as estimates.

To override or add models, create ~/.loop/prices.json, e.g.
  {"my-model": {"input": 1, "cache_write": 1.25, "cache_read": 0.1, "output": 5}}
Keys are matched against the model name the tool sends (substring, case-insensitive).
"""

import json
import os
import re

PRICES_CHECKED = "2026-12-11"

# family, version -> (input, 5-minute cache write, cache read, output)
ANTHROPIC = {
    ("fable", "5-2"): (8, 10, 0.20, 40),
    ("mythos", "5-2"): (8, 10, 0.20, 40),
    ("opus", "5-5"): (4, 5, 0.20, 20),
    ("sonnet", "5-5"): (2, 2.50, 0.10, 10),
    ("haiku", "5-5"): (0.10, 0.125, 0.01, 0.50),       # prompts up to 100k tokens
    ("fable", "5-1"): (10, 12.50, 0.25, 50),
    ("mythos", "5-1"): (10, 12.50, 0.25, 50),
    ("fable", "5"): (10, 12.50, 1, 50),
    ("mythos", "5"): (10, 12.50, 1, 50),
    ("opus", "5"): (5, 6.25, 0.50, 25),
    ("opus", "4-8"): (5, 6.25, 0.50, 25),
    ("opus", "4-7"): (5, 6.25, 0.50, 25),
    ("opus", "4-6"): (5, 6.25, 0.50, 25),
    ("opus", "4-5"): (5, 6.25, 0.50, 25),
    ("opus", "4-1"): (15, 18.75, 1.50, 75),
    ("opus", "4"): (15, 18.75, 1.50, 75),
    ("sonnet", "5"): (2, 2.50, 0.20, 10),
    ("sonnet", "4-6"): (3, 3.75, 0.30, 15),
    ("sonnet", "4-5"): (3, 3.75, 0.30, 15),
    ("sonnet", "4"): (3, 3.75, 0.30, 15),
    ("haiku", "4-5"): (1, 1.25, 0.10, 5),
}
HAIKU_55_LONG = (0.50, 0.625, 0.05, 2.50)               # Haiku 5.5, prompts over 100k tokens

_MODEL_RE = re.compile(r"claude-(fable|mythos|opus|sonnet|haiku)-(\d+(?:-\d)?)(?:-\d{8})?(?:$|[^0-9])")
_custom = None


def _custom_prices():
    global _custom
    if _custom is None:
        try:
            with open(os.path.expanduser("~/.loop/prices.json")) as f:
                _custom = {k.lower(): v for k, v in json.load(f).items()}
        except (OSError, ValueError):
            _custom = {}
    return _custom


def prices_for(model, input_total=0):
    """Return (input, cache_write, cache_read, output) in $/million tokens, or None if unknown."""
    name = str(model or "").lower()
    for key, p in _custom_prices().items():
        if key in name:
            return (p.get("input", 0), p.get("cache_write", 0), p.get("cache_read", 0), p.get("output", 0))
    m = _MODEL_RE.search(name)
    if not m:
        return None
    family, version = m.group(1), m.group(2)
    if (family, version) == ("haiku", "5-5") and input_total > 100_000:
        return HAIKU_55_LONG
    return ANTHROPIC.get((family, version)) or ANTHROPIC.get((family, version.split("-")[0]))


def cost_of(row):
    """Dollar cost of one logged step, split into parts. None if the model's price is unknown."""
    p = prices_for(row.get("model"), row.get("input_total", 0))
    if p is None:
        return None
    total = row.get("input_total", 0)
    cr = row.get("cache_read", 0)
    cw = row.get("cache_write", 0)
    fresh = max(total - cr - cw, 0)
    parts = {
        "new_input": fresh * p[0] / 1e6,
        "cache_write": cw * p[1] / 1e6,
        "reread": cr * p[2] / 1e6,
        "output": row.get("output", 0) * p[3] / 1e6,
    }
    parts["total"] = sum(parts.values())
    return parts


def total_cost(rows):
    """Sum costs over rows. Returns (parts dict, number of rows with unknown prices)."""
    keys = ("new_input", "cache_write", "reread", "output", "total")
    sums = dict.fromkeys(keys, 0.0)
    unknown = 0
    for r in rows:
        c = cost_of(r)
        if c is None:
            unknown += 1
            continue
        for k in keys:
            sums[k] += c[k]
    return sums, unknown
