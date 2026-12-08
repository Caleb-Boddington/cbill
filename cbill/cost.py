"""API-equivalent pricing, and what was actually paid.

The API-equivalent figure is what the same usage would have cost on Anthropic's API at list price.
For a subscriber it is a benchmark, never a cost incurred (docs/design.md, D1).
"""

from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path

BUNDLED = Path(__file__).parent / "prices.json"
PRICES = json.loads(BUNDLED.read_text(encoding="utf-8"))  # as shipped; see models() for overrides
_cache: dict = {}


def override_path() -> Path:
    """Where a user can add or correct model prices without touching the installed package."""
    base = os.environ.get("CBILL_HOME") or str(Path.home() / ".cbill")
    return Path(base).expanduser() / "prices.json"


def models() -> dict:
    """The bundled price table with the user's override file laid over it."""
    p = override_path()
    stamp = (str(p), p.stat().st_mtime_ns if p.is_file() else None)
    if _cache.get("stamp") == stamp:
        return _cache["models"]
    merged = dict(PRICES["models"])
    if p.is_file():
        try:
            extra = json.loads(p.read_text(encoding="utf-8"))
        except ValueError as e:
            raise SystemExit(f"{p} is not valid JSON: {e}")
        given = extra.get("models") if isinstance(extra, dict) else None
        if not isinstance(given, dict):
            raise SystemExit(f'{p} must look like {{"models": {{"<model-prefix>": {{...rates...}}}}}}')
        need = {"input", "output", "cache_5m", "cache_1h", "cache_read"}
        for name, rates in given.items():
            if not isinstance(rates, dict) or not need <= set(rates) or not all(
                    isinstance(rates[k], (int, float)) and not isinstance(rates[k], bool) and math.isfinite(rates[k]) and rates[k] >= 0
                    for k in need):
                raise SystemExit(f"{p}: model {name!r} needs numbers for {', '.join(sorted(need))}.")
            merged[name] = rates
    _cache.update(stamp=stamp, models=merged)
    return merged


CONSUMER_PLANS = {"free", "pro", "max5", "max20"}
PLANS = CONSUMER_PLANS | {"team", "enterprise", "api", "none"}


def rates_for(model: str):
    """Rates for an exact model id, or the id plus a -YYYYMMDD date and/or a [..] or @.. suffix.
    A newer id that merely starts with a known one (claude-opus-5-6 against claude-opus-5) is
    unknown, so it is flagged until it is priced."""
    table = models()
    best = None
    for key in table:
        if re.fullmatch(re.escape(key) + r"(-\d{8})?(\[.*\]|@.*)?", model) and (best is None or len(key) > len(best)):
            best = key
    return table[best] if best else None


def request_usd(r) -> float | None:
    """Price one deduplicated request. None means the model is not in prices.json."""
    rates = rates_for(r["model"] or "")
    if rates is None:
        return None
    prompt = r["input"] + r["cache_5m"] + r["cache_1h"] + r["cache_read"]
    lp = rates.get("long_prompt")
    if lp and prompt > lp["over_tokens"]:
        rates = {**rates, **lp}
    if r["speed"] == "fast" and "fast" in rates:
        # Cache prices keep their usual ratio to input, applied to the fast input price.
        k = rates["fast"]["input"] / rates["input"]
        rates = {**rates, "input": rates["fast"]["input"], "output": rates["fast"]["output"],
                 "cache_5m": rates["cache_5m"] * k, "cache_1h": rates["cache_1h"] * k,
                 "cache_read": rates["cache_read"] * k}
    usd = (r["input"] * rates["input"] + r["output"] * rates["output"]
           + r["cache_5m"] * rates["cache_5m"] + r["cache_1h"] * rates["cache_1h"]
           + r["cache_read"] * rates["cache_read"]) / 1_000_000
    if (r["geo"] or "").lower() == "us":
        usd *= PRICES["us_geo_multiplier"]
    usd += r["web_search"] * PRICES["web_search_per_1000"] / 1000
    return usd


def plan_for_month(config: dict, month: str) -> dict | None:
    """The plan in force for a month ('YYYY-MM'): the latest entry whose 'from' is not after it."""
    best = None
    for p in config.get("plans", []):
        if p["from"] <= month and (best is None or p["from"] >= best["from"]):
            best = p
    return best


def actual_spend(config: dict, month: str) -> tuple[float | None, str, str]:
    """(amount, currency, how) actually paid for a subscription in a month.

    Recorded payments (`cbill paid`) win: they cover upgrades, extra usage, refunds and
    cancellations. Without them the plan's listed fee is used and the label says so.
    Returns None for the amount on the API plan, where the cost is per request instead.
    """
    plan = plan_for_month(config, month)
    pays = [p for p in config.get("payments", []) if p["month"] == month]
    if pays:
        curs = {p["currency"] for p in pays}
        if len(curs) > 1:
            return None, "", f"payments for {month} are in more than one currency"
        total = sum(p["amount"] for p in pays)
        return total, curs.pop(), f"{len(pays)} recorded payment(s) for {month}"
    if plan is None:
        return None, "", f"no plan or payment recorded for {month}"
    if plan["plan"] == "api":
        return None, plan.get("currency", "USD"), "api"
    if plan["plan"] == "none":
        return 0.0, plan.get("currency", "GBP"), "no plan this month"
    total = plan["monthly_fee"] * plan.get("seats", 1)
    how = f"{plan['plan']} listed fee {plan['monthly_fee']:.2f} {plan['currency']}/month"
    if plan.get("seats", 1) != 1:
        how += f" x {plan['seats']} seats"
    return total, plan["currency"], how + " (no payment recorded: cbill paid)"
