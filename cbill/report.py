"""The client pack (for the client) and the review sheet (for the consultant only).

The client pack never names another client, never quotes a chat, and never shows the
API-equivalent figure as a cost. Everything doubtful goes to the review sheet instead.
"""

from __future__ import annotations

import csv
import html
import io
import re
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone

from . import cost, engine, store

SYMBOL = {"GBP": "£", "USD": "$", "EUR": "€"}

METHOD = """\
- **Working time** is counted from the moments a person typed an instruction to Claude, and from
  Claude's replies that followed within {unattended} minutes of one. Moments no more than {gap} minutes
  apart are joined into one stretch of work; each stretch ends with {tail} minutes for reading the
  last reply. Longer gaps are not counted.
- Work Claude did on its own (scheduled runs, background agents, or more than {unattended} minutes
  after the last instruction) is **not** counted as working time.
- Where two pieces of work ran at the same time, the time is counted once. If they were for
  different clients, it is shared equally between them.
- **Other recorded time** (calls, meetings, reading) was entered by hand. Where it overlaps work
  with Claude for this client, it is counted once.
- Each day's total is rounded to the nearest {rounding} minutes.
- **Claude usage** is copied from Claude Code's own records: counts of tokens (units of text). "New
  input" is text sent for the first time, "Cached" is earlier context written to or re-read from
  Claude's short-term cache, which is cheaper. No conversation content is stored or shown.
- Times are in {zone}."""


_URL = re.compile(r"(?i)([a-z][a-z0-9+.-]{1,15}):/+")
_WWW = re.compile(r"(?i)(www)\.")
# "e.g." and "i.e." stay readable; any other dot after a non-space and before any letter is defanged.
_DOMAIN_DOT = re.compile(r"\b(?:e\.g|i\.e)\.(?=\s|$|,)|(?<=[^\s.])\.(?=[^\W\d_])", re.I)
_MD = re.compile(r"([\\`*_\[\]()!|~<>{}])")


def esc(text) -> str:
    """Text from a person or a file, made inert in a Markdown pack: no HTML, no links, no images,
    no formatting, no table breaks, one line."""
    # Invisible format characters (soft hyphen, zero-width, direction marks) could hide a dot's context.
    flat = "".join(ch for ch in str(text) if unicodedata.category(ch) != "Cf")
    flat = " ".join(flat.split())
    # Defang addresses, as security reports do, so no viewer turns them into live links.
    flat = _URL.sub(lambda m: m.group(1) + "[:]//", flat)
    flat = _WWW.sub(r"\1[.]", flat)
    # A dot between a word and a letter ("example.com", "pay.example") could be autolinked by a
    # Markdown viewer even with no scheme, so every one is defanged, not only known domains.
    flat = _DOMAIN_DOT.sub(lambda m: "[.]" if m.group(0) == "." else m.group(0), flat)
    flat = flat.replace("@", "[at]")
    return _MD.sub(r"\\\1", html.escape(flat, quote=False))


_PLAIN = re.compile(r"[A-Za-z0-9_+/-]{1,40}")


def plain(text) -> str:
    """A code or name that should be only letters and digits (a currency, a billing mode, a time zone
    name) is shown as it is; anything else is escaped like other pack text."""
    return str(text) if _PLAIN.fullmatch(str(text)) else esc(text)


def money(amount, currency):
    return f"{SYMBOL.get(currency, plain(currency) + ' ')}{amount:,.2f}"


def hours(secs):
    return f"{secs / 3600:.2f} h"


def round_secs(secs, minutes):
    if not minutes:
        return secs
    step = minutes * 60
    return int(secs / step + 0.5) * step


def load_context():
    config = store.load_json("config.json", {})
    clients = store.load_json("clients.json", {"clients": {}})["clients"]
    events = store.read_events()
    return config, clients, events


def latest(events, kind, **match):
    found = [e for e in events if e["kind"] == kind and all(e["data"].get(k) == v for k, v in match.items())]
    return found[-1] if found else None


def month_totals(model, month, zone):
    by_client, unpriced = defaultdict(float), set()
    for r in model["requests"]:
        if engine.month_of(r["t"], zone) == month:
            if r["usd"] is None:
                unpriced.add(r["model"])
            by_client[r["client"] or "(no client)"] += r["usd"] or 0
    return dict(by_client), sorted(unpriced)


def compute(client, month):
    config, clients, events = load_context()
    if client not in clients:
        raise SystemExit(f"No client '{client}'. Add it with: cbill client add {client} ...")
    rec = clients[client]
    terms = engine.terms_for(rec, month)
    zone, zone_name, zone_ok = engine.tz(config)
    model = engine.build(config, events)
    claude_day, manual_day, by_source, overlaps = engine.client_time(model, client, month, zone)
    problems = []
    if not terms:
        problems.append(f"No terms in force for {month} (cbill client set {client} --from {month} ...).")
    if not zone_ok:
        problems.append("Time zone data is missing, so days are in UTC. Install tzdata.")

    manual = []
    for e in events:
        d = e["data"]
        if e["kind"] == "manual_time" and d["client"] == client and engine.manual_ok(d):
            a, b = engine.parse_ts(d["start"]), engine.parse_ts(d["end"])
            if engine.month_of(a, zone) == month:
                manual.append((a, b, d.get("project"), d.get("note", ""), f"manual:{e['machine']}#{e['seq']}"))
    manual.sort()

    # A summary belongs to the session AND the client it was written for, so a session split
    # between two clients never shows one client's summary to the other.
    notes = {}
    for e in events:
        if e["kind"] == "note" and e["data"].get("client") == client:
            notes[e["data"]["session_id"]] = e["data"]["text"]

    mine = [r for r in model["requests"] if r["client"] == client and engine.month_of(r["t"], zone) == month]
    my_usd = sum(r["usd"] or 0 for r in mine)
    by_client, unpriced = month_totals(model, month, zone)
    all_usd = sum(by_client.values())
    if unpriced:
        problems.append(f"Usage on models missing from prices.json: {', '.join(unpriced)}. "
                        f"Add their prices before billing.")

    rounding = terms.get("rounding_min", 6)
    days = sorted(set(claude_day) | set(manual_day))
    day_rows, total_rounded = [], 0
    for d in days:
        raw = claude_day.get(d, 0) + manual_day.get(d, 0)
        r = round_secs(raw, rounding)
        total_rounded += r
        day_rows.append((d, claude_day.get(d, 0), manual_day.get(d, 0), r))

    sessions = defaultdict(lambda: {"secs": 0.0, "requests": 0, "first": None, "projects": set(), "usd": 0.0})
    for src, secs in by_source.items():
        if not src.startswith("manual:"):
            sessions[src]["secs"] += secs
    for r in mine:
        s = sessions[r["session_id"]]
        s["requests"] += 1
        s["usd"] += r["usd"] or 0
        s["first"] = r["t"] if s["first"] is None or r["t"] < s["first"] else s["first"]
        if r["project"]:
            s["projects"].add(r["project"])
    for (a, b, c, p, src) in model["blocks"]:
        if c == client and src in sessions:
            s = sessions[src]
            s["first"] = a if s["first"] is None or a < s["first"] else s["first"]
            if p:
                s["projects"].add(p)

    by_model = defaultdict(lambda: {"n": 0, "new": 0, "cached": 0, "out": 0, "partial": 0})
    for r in mine:
        m = by_model[r["model"]]
        m["n"] += 1
        m["new"] += r["input"]
        m["cached"] += r["cache_5m"] + r["cache_1h"] + r["cache_read"]
        m["out"] += r["output"]
        m["partial"] += r["partial"]

    # Money.
    currency = terms.get("currency", "GBP")
    lines = []
    mode = terms.get("billing", "hourly")
    if mode == "hourly":
        rate = terms.get("rate")
        if rate is None:
            problems.append("No hourly rate in force for this client this month.")
        else:
            lines.append((f"Time: {total_rounded / 3600:.2f} h at {money(rate, currency)}/h",
                          round(total_rounded / 3600 * rate, 2)))
    else:
        fee = terms.get("fee")
        lines.append((f"{plain(mode).capitalize()} fee as agreed", fee or 0))
        if fee is None:
            problems.append(f"No {mode} fee in force for this client this month.")

    policy = terms.get("ai_policy", "included")
    ai_note = "Claude tooling is included in the rate. Usage below is shown as evidence of the work."
    spend, spend_cur, spend_how = cost.actual_spend(config, month)
    plan = cost.plan_for_month(config, month)
    close = latest(events, "month_close", month=month)
    if policy == "fixed_fee":
        fee = terms.get("ai_fixed_fee")
        if fee is None:
            problems.append("AI policy is fixed_fee but no ai_fixed_fee is in force.")
        else:
            lines.append(("AI tooling, fixed monthly charge as agreed", fee))
            ai_note = "A fixed monthly AI tooling charge applies, as agreed in advance."
    elif policy == "share":
        is_api = bool(plan and plan["plan"] == "api")
        if close is None:
            problems.append(f"Month {month} is not closed. Harvest on every machine used, then run "
                            f"`cbill close-month {month}`. Shares are taken from a closed month, "
                            f"so they add up to what was paid. Closing it again changes them: reissue any "
                            f"pack already sent.")
        elif spend is None:
            problems.append(f"Cannot share the AI cost: {spend_how}."
                            + (" On the API plan, record the month's real API bill with `cbill paid`."
                               if is_api else ""))
        elif spend_cur != currency:
            problems.append(f"What was paid is in {spend_cur} but this client is billed in {currency}.")
        else:
            d = close["data"]
            code_share = min(max(d.get("claude_code_share", 1.0), 0.0), 1.0)
            frac = (d["by_client"].get(client, 0) / d["total_usd"]) if d["total_usd"] else 0
            what = "API bill" if is_api else "Claude subscription"
            lines.append((f"Share of {what} paid for {month}: {frac:.1%} of the month's Claude Code use",
                          round(spend * code_share * frac, 2)))
            ai_note = (f"The AI line is this work's share of what was actually paid for Claude in "
                       f"{month}: {frac:.1%} of all Claude Code use that month, including the "
                       f"consultant's own"
                       + (f", applied to the {code_share:.0%} of the plan attributed to Claude Code"
                          if code_share != 1.0 else "")
                       + ". It is not a per-use price.")
    elif policy == "at_cost":
        bill = latest(events, "api_cost", client=client, month=month)
        if not (plan and plan["plan"] == "api" and terms.get("dedicated_api_key")):
            problems.append("AI policy at_cost needs the API plan and a key used only for this client "
                            "(--dedicated-api-key yes). Not charged.")
        elif bill is None:
            problems.append(f"Record what Anthropic charged for this client's key in {month}: "
                            f"cbill api-cost {client} {month} <amount> --source \"<Console cost report>\".")
        elif bill["data"]["currency"] != currency:
            problems.append(f"The API bill is in {bill['data']['currency']}; record it in {currency} "
                            f"as charged to your card, or bill this client in {bill['data']['currency']}.")
        else:
            lines.append(("Claude API usage at cost, as charged by Anthropic for this client's dedicated key",
                          bill["data"]["amount"]))
            ai_note = (f"The AI line is what Anthropic charged for this client's dedicated API key "
                       f"in {month} ({esc(bill['data']['source'])}).")

    consent = rec.get("ai_consent")
    if not consent:
        problems.append("No record of the client agreeing to AI use (cbill client set ... "
                        "--consent-date --consent-ref).")

    return {
        "config": config, "terms": terms, "rec": rec, "client": client, "month": month,
        "zone": zone, "zone_name": zone_name, "day_rows": day_rows, "manual": manual,
        "sessions": sessions, "notes": notes, "by_model": by_model, "my_usd": my_usd,
        "all_usd": all_usd, "by_client": by_client, "unpriced": unpriced, "lines": lines,
        "currency": currency, "ai_note": ai_note, "problems": problems, "overlaps": overlaps,
        "model": model, "total_rounded": total_rounded, "rounding": rounding,
        "spend": (spend, spend_cur, spend_how), "close": close, "events": events,
    }


def client_pack(c) -> str:
    t, cur, zone, cfg = c["terms"], c["currency"], c["zone"], c["config"]
    out = []
    out.append(f"# Work record: {esc(c['rec'].get('name', c['client']))}")
    out.append("")
    period = datetime.strptime(c["month"], "%Y-%m").strftime("%B %Y")
    who = cfg.get("consultant") or "the consultant"
    out.append(f"Period: {period}. Prepared by {esc(who)}. This is a record of work, not an invoice.")
    out.append("")
    out.append("## Summary")
    out.append("")
    out.append("| Item | Amount |")
    out.append("|---|---:|")
    total = 0.0
    for label, amount in c["lines"]:
        out.append(f"| {label} | {money(amount, cur)} |")
        total += amount
    if cfg.get("vat_number"):
        total_label = f"Total before VAT (VAT no. {esc(cfg['vat_number'])})"
    elif cfg.get("vat_registered") is False:
        total_label = "Total (no VAT charged: not VAT-registered)"
    else:
        total_label = "Total"
    out.append(f"| **{total_label}** | **{money(total, cur)}** |")
    out.append("")
    out.append(c["ai_note"])
    out.append("")
    out.append("## Time by day")
    out.append("")
    out.append("| Date | With Claude | Other recorded | Total (rounded) |")
    out.append("|---|---:|---:|---:|")
    for d, claude, other, rounded in c["day_rows"]:
        out.append(f"| {d:%a %d/%m/%Y} | {hours(claude)} | {hours(other)} | {hours(rounded)} |")
    out.append(f"| **Total** | | | **{hours(c['total_rounded'])}** |")
    out.append("")
    out.append("## Sessions")
    out.append("")
    out.append("| Started | Project | Working time | Summary |")
    out.append("|---|---|---:|---|")
    far = datetime.max.replace(tzinfo=timezone.utc)
    for sid, s in sorted(c["sessions"].items(), key=lambda kv: kv[1]["first"] or far):
        if not s["secs"] and not s["requests"]:
            continue
        started = f"{s['first'].astimezone(zone):%d/%m %H:%M}" if s["first"] else "?"
        note = esc(c["notes"].get(sid, "(no summary recorded)"))
        proj = esc(", ".join(sorted(s["projects"])) or "-")
        out.append(f"| {started} | {proj} | {hours(s['secs'])} | {note} |")
    out.append("")
    if c["manual"]:
        out.append("## Other recorded time")
        out.append("")
        out.append("| Date | From | To | Note |")
        out.append("|---|---|---|---|")
        for a, b, p, note, _ in c["manual"]:
            out.append(f"| {a.astimezone(zone):%d/%m/%Y} | {a.astimezone(zone):%H:%M} | "
                       f"{b.astimezone(zone):%H:%M} | {esc(note)} |")
        out.append("")
    out.append("## Claude usage (evidence of work, not a charge)")
    out.append("")
    out.append("| Model | Requests | New input tokens | Cached tokens | Output tokens |")
    out.append("|---|---:|---:|---:|---:|")
    any_partial = False
    for m, v in sorted(c["by_model"].items()):
        mark = ""
        if v["partial"]:
            mark, any_partial = " (at least)", True
        out.append(f"| {esc(m)} | {v['n']:,} | {v['new']:,} | {v['cached']:,} | {v['out']:,}{mark} |")
    out.append("")
    if any_partial:
        out.append("\"At least\": Claude Code records some background agents' output before they "
                   "finish, so the true output is higher than shown.")
        out.append("")
    if t.get("show_benchmark"):
        out.append(f"At Anthropic's published API prices this usage would list at about "
                   f"${c['my_usd']:,.2f}. That is a reference figure only: it is not a cost "
                   f"incurred and it is not charged.")
        out.append("")
    out.append("## How this was worked out")
    out.append("")
    out.append(METHOD.format(
        gap=engine.setting(cfg, "idle_gap_min"), tail=engine.setting(cfg, "reading_min"),
        unattended=engine.setting(cfg, "unattended_after_min"), rounding=c["rounding"],
        zone=plain(c["zone_name"])))
    out.append("")
    return "\n".join(out) + "\n"


def review_sheet(c) -> str:
    """For the consultant only. May name other clients; never send it to a client."""
    zone, model = c["zone"], c["model"]
    out = [f"# Review before billing: {c['client']}, {c['month']}", "",
           "**Consultant only. Do not send. It may mention other clients.**", ""]
    out.append("## Problems to resolve before billing")
    out.append("")
    out += [f"- {p}" for p in c["problems"]] or ["- None."]
    out.append("")
    out.append("## Known gaps in the source data")
    out.append("")
    w = model["warnings"]
    out.append("- Web searches are priced only where a transcript records them; any it does not record "
               "are not counted.")
    out.append("- claude.ai chats (web, desktop, phone) are not recorded. If you use them for client "
               "work, add the time with `cbill add-time`. If you use them a lot, set "
               "`claude_code_share` below 1 before closing a month, so shares are taken only from "
               "the part of the plan Claude Code used.")
    partial = sum(v["partial"] for v in c["by_model"].values())
    if partial:
        out.append(f"- {partial} replies (mostly background agents) have only an early output count.")
    if w.get("reply_without_id"):
        out.append(f"- {w['reply_without_id']} replies (all months, every client) had no id and were left "
                   f"out rather than risk counting them several times.")
    if w.get("shared_by_fork"):
        out.append(f"- {w['shared_by_fork']} replies (all months, every client) appear in more than one "
                   f"session (forked history); each is counted once, for the original session"
                   + (f"; for {w['fork_owner_unclear']} the original could not be told apart."
                      if w.get("fork_owner_unclear") else "."))
    out.append("")
    out.append("## Time shared with other work")
    out.append("")
    if c["overlaps"]:
        for a, b, n in c["overlaps"][:50]:
            out.append(f"- {a.astimezone(zone):%d/%m %H:%M}-{b.astimezone(zone):%H:%M}: "
                       f"{(b - a).total_seconds() / 60:.0f} min shared {n} ways")
    else:
        out.append("- None.")
    out.append("")
    out.append("## Held: work in this month with no client")
    out.append("")
    held = defaultdict(lambda: {"requests": 0, "attended": False})
    for (sid, cl, p), seg in model["segments"].items():
        if cl is None:
            reqs = [r for r in seg["requests"] if engine.month_of(r["t"], zone) == c["month"]]
            if reqs:
                held[sid]["requests"] += len(reqs)
                held[sid]["attended"] = held[sid]["attended"] or seg["attended"]
    attended = {k: v for k, v in held.items() if v["attended"]}
    if attended:
        out.append("Sessions a person worked in. Tag each with "
                   "`cbill tag <client or personal> --session <id> --whole`:")
        out.append("")
        for sid, h in sorted(attended.items()):
            s = model["sessions"].get(sid, {})
            title = f'"{esc(s["title"])}" ' if s.get("title") else ""
            out.append(f"- `{sid}` {(s.get('first_ts') or '')[:16]} {s.get('start_dir') or ''} "
                       f"{title}({h['requests']} requests)")
    else:
        out.append("- None that a person worked in.")
    unatt = len(held) - len(attended)
    if unatt:
        out.append(f"- Plus {unatt} unattended sessions (scheduled or background) with no client.")
    out.append("")
    out.append("## Sessions billed to this client with no summary")
    out.append("")
    missing = [sid for sid, s in c["sessions"].items() if sid not in c["notes"] and (s["secs"] or s["requests"])]
    out += [f"- `{sid}`" for sid in missing] or ["- None."]
    out.append("")
    out.append("## Where the month's Claude Code use went (API-equivalent, benchmark only)")
    out.append("")
    spend, cur, how = c["spend"]
    out.append(f"Paid: {money(spend, cur) if spend is not None else 'n/a'} ({how}).")
    if c["close"]:
        out.append(f"Month closed {c['close']['ts'][:16]} on {c['close']['machine']}, from the ledgers of: "
                   f"{', '.join(c['close']['data']['machines'])}.")
    out.append("")
    out.append("| Client | API-equivalent now | Share now |")
    out.append("|---|---:|---:|")
    for k, v in sorted(c["by_client"].items(), key=lambda kv: -kv[1]):
        out.append(f"| {k} | ${v:,.2f} | {v / c['all_usd'] if c['all_usd'] else 0:.1%} |")
    out.append("")
    # Claude Code's own tally covers only the latest run of a session (it restarts on resume) and
    # used its own price table, so compare only where it covers the whole session.
    full, partial_runs, none, cc, mine = 0, 0, 0, 0.0, 0.0
    for sid, s in c["sessions"].items():
        sess = model["sessions"].get(sid, {})
        if sess.get("cost_state_usd") is None:
            none += 1
            continue
        since, first = sess.get("cost_state_since"), sess.get("first_ts")
        if since and first and since <= first:
            full += 1
            cc += sess["cost_state_usd"]
            mine += sum(r["usd"] or 0 for r in model["requests"] if r["session_id"] == sid)
        else:
            partial_runs += 1
    if full:
        out.append(f"Cross-check against Claude Code's own tally, for the {full} session(s) it covers in "
                   f"full: ${cc:,.2f} against ${mine:,.2f} here (whole sessions, every client). Older "
                   f"Claude Code versions over-priced some cache reads, so their tally can run higher.")
    notes = []
    if partial_runs:
        notes.append(f"{partial_runs} session(s) were resumed, so Claude Code's tally covers only their last run")
    if none:
        notes.append(f"{none} session(s) have no tally from Claude Code")
    if notes:
        out.append("Not cross-checked: " + "; ".join(notes) + ".")
    return "\n".join(out) + "\n"


def time_csv(c) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["date", "claude_hours", "other_hours", "total_hours_rounded"])
    for d, claude, other, rounded in c["day_rows"]:
        w.writerow([d.isoformat(), f"{claude / 3600:.4f}", f"{other / 3600:.4f}", f"{rounded / 3600:.2f}"])
    return buf.getvalue()
