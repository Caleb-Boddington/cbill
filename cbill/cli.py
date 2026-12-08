"""cbill: record Claude work per client, and produce a client pack.

Run `cbill --help` once installed, or `python3 cbill/_run.py --help` from a checkout.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, cost, engine, harvest, hooks, install, report, store

CONSUMER_TERMS = (
    "If you are on a Free, Pro or Max plan, read Anthropic's consumer terms before using it for paid\n"
    "client work: https://www.anthropic.com/legal/consumer-terms (in the UK edition, section 11 says\n"
    "non-commercial use only; other regions may differ). Team, Enterprise and the API come under the\n"
    "commercial terms. cbill works on every plan, and whether the terms fit your use is for you to check."
)


def _this_month():
    """The current month in the configured time zone, the same one the packs use."""
    zone, _, _ = engine.tz(store.load_json("config.json", {}))
    return datetime.now(zone).strftime("%Y-%m")


def _years() -> str:
    return f"{store.EARLIEST.year} to {store.LATEST.year - 1}"


def _month_arg(v):
    try:
        t = datetime.strptime(v, "%Y-%m").replace(tzinfo=timezone.utc)
    except ValueError:
        raise argparse.ArgumentTypeError("months are written YYYY-MM")
    if not store.ts_ok(t.isoformat()):
        raise argparse.ArgumentTypeError(f"months run from {_years()}")
    return v


def _date_arg(v: str) -> str:
    try:
        t = datetime.strptime(v, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise SystemExit(f"Dates are written YYYY-MM-DD, not {v!r}.")
    if not store.ts_ok(t.isoformat()):
        raise SystemExit(f"Dates run from {_years()}, not {v!r}.")
    return t.strftime("%Y-%m-%d")


def _ts(s: str | None) -> str:
    """Accept 'now', ISO times, or local 'YYYY-MM-DD HH:MM'; store UTC ISO."""
    if not s or s == "now":
        return store.now_iso()
    zone, _, _ = engine.tz(store.load_json("config.json", {}))
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise SystemExit(f"Cannot read the time '{s}'. Use YYYY-MM-DD HH:MM.")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=zone)
    try:
        out = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    except OverflowError:
        out = None
    if not store.ts_ok(out):
        raise SystemExit(f"The time '{s}' is out of range. Times run from {_years()}.")
    return out


def _yes_no(v):
    if v.lower() in ("1", "yes", "true"):
        return True
    if v.lower() in ("0", "no", "false"):
        return False
    raise argparse.ArgumentTypeError("answer yes or no")


def _bad_amount(v) -> bool:
    """True for a negative number, NaN or infinity."""
    return not math.isfinite(v) or v < 0


def _currency(v):
    if v is not None and not re.fullmatch(r"[A-Z]{3}", v):
        raise SystemExit("A currency is a three-letter code such as GBP, USD or EUR.")
    return v


def _clients():
    return store.load_json("clients.json", {"clients": {}})


def _need_client(slug):
    if slug != "personal" and not store.SAFE_SLUG.match(slug or ""):
        raise SystemExit("Client names are lower-case letters, digits, - and _, up to 40 characters.")
    if slug != "personal" and slug not in _clients()["clients"]:
        raise SystemExit(f"No client '{slug}'. Known: {', '.join(_clients()['clients']) or 'none'}, "
                         f"or 'personal'.")


def _config_change(kind, data, mutate):
    config = store.load_json("config.json", {})
    mutate(config)
    store.save_json("config.json", config)
    store.append_event(kind, data)


def default_currency(config=None) -> str:
    """The currency of the latest plan recorded: clients and payments follow it unless told."""
    config = config if config is not None else store.load_json("config.json", {})
    plans = config.get("plans") or []
    return plans[-1]["currency"] if plans else "GBP"


def cmd_init(a):
    a.from_month = a.from_month or _this_month()
    if a.plan not in cost.PLANS:
        raise SystemExit(f"Plan must be one of: {', '.join(sorted(cost.PLANS))}")
    _currency(a.currency)
    config = store.load_json("config.json", {})
    first = not config.get("plans")
    if first and not (a.timezone and a.currency):
        raise SystemExit("First time: say where you are and how you are paid, for example\n"
                         "  cbill init --plan max5 --fee 90 --currency GBP --timezone Europe/London")
    if a.timezone and not engine.zone_exists(a.timezone):
        raise SystemExit(f"Unknown time zone {a.timezone!r}. Use a name like Europe/London or "
                         f"America/New_York (on Windows, pip install tzdata first).")
    if a.fee is not None and _bad_amount(a.fee):
        raise SystemExit("The fee must be a number, not negative.")
    prev = cost.plan_for_month(config, a.from_month)
    same = prev if prev and prev["plan"] == a.plan else None
    fee = a.fee if a.fee is not None else (same["monthly_fee"] if same else 0.0)
    currency = a.currency or (prev["currency"] if prev else default_currency(config))
    entry = {"from": a.from_month, "plan": a.plan, "monthly_fee": fee, "currency": currency,
             "seats": a.seats if a.seats is not None else (same.get("seats", 1) if same else 1)}

    def mutate(config):
        plans = [p for p in config.get("plans", []) if p["from"] != a.from_month] + [entry]
        config["plans"] = sorted(plans, key=lambda p: p["from"])
        if a.consultant:
            config["consultant"] = a.consultant
        if a.timezone:
            config["timezone"] = a.timezone
        if a.vat_number:
            config["vat_number"], config["vat_registered"] = a.vat_number, True
        elif a.not_vat_registered:
            config["vat_number"], config["vat_registered"] = None, False
    _config_change("plan", {**entry, "consultant": a.consultant, "timezone": a.timezone,
                            "vat_number": a.vat_number, "not_vat_registered": a.not_vat_registered}, mutate)
    print(f"Plan recorded from {a.from_month}: {a.plan}, {fee:.2f} {currency} a month. "
          f"Records are in {store.home()}")
    if a.plan in cost.CONSUMER_PLANS:
        print()
        print(CONSUMER_TERMS)
        store.append_event("warning_shown", {"what": "consumer_terms", "plan": a.plan})
    if a.plan not in ("api", "none"):
        print("\nRecord what you actually pay each month with `cbill paid`, so shares use real "
              "amounts rather than the listed fee.")


def _safe_folder(f: str) -> str:
    p = Path(f).expanduser().resolve()
    if p == Path.home().resolve() or p.parent == p:
        raise SystemExit(f"Refusing folder rule {p}: it would bill almost every session to one client.")
    return str(p)


def cmd_client(a):
    data = _clients()
    cl = data["clients"]
    if a.action == "list":
        for slug, rec in cl.items():
            t = engine.terms_for(rec, _this_month())
            print(f"{slug}: {rec.get('name', slug)}, now {t.get('billing', 'hourly')} "
                  f"{t.get('rate', t.get('fee', ''))} {t.get('currency', 'GBP')}, AI {t.get('ai_policy', 'included')}, "
                  f"folders {rec.get('folders', [])}, consent {rec.get('ai_consent') or 'NOT RECORDED'}, "
                  f"terms from {[v['from'] for v in rec.get('history', [])]}")
        return
    if not a.slug:
        raise SystemExit("Which client?")
    if a.slug == "personal":
        raise SystemExit("'personal' is reserved for your own use.")
    if not store.SAFE_SLUG.match(a.slug):
        raise SystemExit("Client names are lower-case letters, digits, - and _, up to 40 characters "
                         "(the full name goes in --name).")
    if a.action == "add" and a.slug in cl:
        raise SystemExit(f"'{a.slug}' exists; use 'cbill client set'.")
    if a.action == "set" and a.slug not in cl:
        raise SystemExit(f"No client '{a.slug}'.")
    rec = cl.get(a.slug, {"name": a.slug, "history": []})
    if a.name:
        rec["name"] = a.name
    if a.folder:
        rec["folders"] = sorted(set(rec.get("folders", [])) | {_safe_folder(f) for f in a.folder})
    if a.consent_date:
        rec["ai_consent"] = {"date": _date_arg(a.consent_date), "ref": a.consent_ref or ""}
    for k in ("rate", "fee", "ai_fixed_fee"):
        if getattr(a, k, None) is not None and _bad_amount(getattr(a, k)):
            raise SystemExit(f"--{k.replace('_', '-')} must be a number, not negative.")
    if a.rounding_min is not None and not 0 <= a.rounding_min <= 60:
        raise SystemExit("--rounding-min is a number of minutes from 0 to 60.")
    if a.currency is not None and not re.fullmatch(r"[A-Z]{3}", a.currency):
        raise SystemExit("--currency is a three-letter code such as GBP, USD or EUR.")
    changes = {k: getattr(a, k) for k in engine.TERM_KEYS if getattr(a, k, None) is not None}
    if a.action == "add" or changes:
        frm = a.from_month or ("0000-00" if a.action == "add" else _this_month())
        hist = rec.setdefault("history", [])
        base = {"billing": "hourly", "currency": default_currency(), "ai_policy": "included", "rounding_min": 6}
        closed = sorted({e["data"]["month"] for e in store.read_events("month_close") if e["data"]["month"] >= frm})
        if closed and (a.action == "set" or a.from_month):
            raise SystemExit(f"{', '.join(closed)} is already closed, so terms from {frm} would reprice it. "
                             f"Use --from with a later month.")
        prev = engine.terms_for(rec, frm) if hist else base
        terms = {**prev, **changes}
        if terms["ai_policy"] not in ("included", "fixed_fee", "share", "at_cost"):
            raise SystemExit("ai_policy must be included, fixed_fee, share or at_cost.")
        rec["history"] = sorted([v for v in hist if v["from"] != frm] + [{"from": frm, "terms": terms}],
                                key=lambda v: v["from"])
    cl[a.slug] = rec
    store.save_json("clients.json", data)
    store.append_event("client", {"client": a.slug, "record": rec})
    print(f"Saved {a.slug}: {json.dumps(rec)}")


def _session(a):
    sid = a.session or os.environ.get("CBILL_SESSION_ID")
    if not sid:
        raise SystemExit("No session id. Run inside a Claude Code session with the cbill hook "
                         "installed, or pass --session <id>.")
    if not store.safe_id(sid):
        raise SystemExit("That is not a session id.")
    return sid


def _by():
    """Which session made a change, so a tag or note added by a session can be traced."""
    return store.safe_id(os.environ.get("CBILL_SESSION_ID"))


def cmd_tag(a):
    _need_client(a.client)
    sid = _session(a)
    if a.project is not None and not store.SAFE_SLUG.match(a.project):
        raise SystemExit("Project names follow the same rule as client names.")
    data = {"session_id": sid, "client": a.client, "project": a.project, "source": "manual",
            "from_ts": None if a.whole else _ts(a.at), "by_session": _by()}
    store.append_event("tag", data)
    when = "the whole session" if a.whole else f"from {data['from_ts']}"
    print(f"Session {sid[:8]} billed to {a.client}{'/' + a.project if a.project else ''}, {when}.")


def cmd_note(a):
    sid = _session(a)
    text = (sys.stdin.read() if a.stdin else " ".join(a.text)).strip()
    if not text or len(text) > 200 or "\n" in text:
        raise SystemExit("A summary is one line, up to 200 characters.")
    client = a.client
    if client is None:
        client, _ = engine.Tags(store.read_events("tag")).at(sid, datetime.now(timezone.utc))
    if client is None:
        raise SystemExit("This session has no client yet. Tag it first, or pass --client.")
    _need_client(client)
    store.append_event("note", {"session_id": sid, "client": client, "text": text, "by_session": _by()})
    print(f"Summary recorded for session {sid[:8]}, client {client}.")


def cmd_add_time(a):
    _need_client(a.client)
    if a.project is not None and not store.SAFE_SLUG.match(a.project):
        raise SystemExit("Project names follow the same rule as client names.")
    start, end = _ts(a.start), _ts(a.end)
    if end <= start:
        raise SystemExit("End must be after start.")
    if len(a.note) > 200 or "\n" in a.note:
        raise SystemExit("A note is one line, up to 200 characters.")
    store.append_event("manual_time", {"client": a.client, "project": a.project, "start": start,
                                       "end": end, "note": a.note, "by_session": _by()})
    print(f"Recorded {a.client}: {a.start} to {a.end}.")


def cmd_paid(a):
    _currency(a.currency)
    if not math.isfinite(a.amount):
        raise SystemExit("The amount must be a number.")
    config = store.load_json("config.json", {})
    a.currency = a.currency or default_currency(config)
    if any(p["ref"] == a.ref for p in config.get("payments", [])):
        raise SystemExit(f"A payment with reference '{a.ref}' is already recorded.")
    entry = {"month": a.month, "amount": a.amount, "currency": a.currency, "ref": a.ref}
    _config_change("payment", entry, lambda c: c.setdefault("payments", []).append(entry))
    print(f"Payment of {a.amount} {a.currency} recorded for {a.month} ({a.ref}).")


def cmd_api_cost(a):
    _need_client(a.client)
    _currency(a.currency)
    a.currency = a.currency or default_currency()
    if _bad_amount(a.amount):
        raise SystemExit("The amount must be a number, not negative.")
    store.append_event("api_cost", {"client": a.client, "month": a.month, "amount": a.amount,
                                    "currency": a.currency, "source": a.source})
    print(f"Anthropic's charge for {a.client}'s key in {a.month}: {a.amount} {a.currency}.")


def cmd_harvest(a):
    roots = [Path(r).expanduser() for r in a.root] if a.root else None
    stats = harvest.harvest(roots=roots, force=a.force)
    store.write_text_atomic(store.local_dir() / ".last-harvest", store.now_iso())
    print(f"Read {stats['files']} transcript files, {stats['changed']} new or changed, "
          f"{stats['request_lines']} reply lines (before de-duplication).")
    if stats["failed"]:
        print(f"{stats['failed']} file(s) could not be read and were skipped; the review sheet lists them.")


def cmd_close_month(a):
    if not 0 <= a.claude_code_share <= 1:
        raise SystemExit("--claude-code-share is a fraction from 0 to 1 (0.7 means 70%), "
                         f"not {a.claude_code_share}.")
    config = store.load_json("config.json", {})
    events = store.read_events()
    if any(e["kind"] == "month_close" and e["data"]["month"] == a.month for e in events) and not a.again:
        raise SystemExit(f"{a.month} is already closed. Closing it again changes the shares, so any pack "
                         f"already sent for {a.month} must be reissued. To go ahead, add --again.")
    zone, _, _ = engine.tz(config)
    model = engine.build(config, events)
    by_client, unpriced = report.month_totals(model, a.month, zone)
    if unpriced:
        raise SystemExit(f"Cannot close: models missing from prices.json: {', '.join(unpriced)}.")
    machines = [p.stem[len("ledger-"):] for p in store.ledger_files()]
    data = {"month": a.month, "total_usd": round(sum(by_client.values()), 6),
            "by_client": {k: round(v, 6) for k, v in by_client.items()},
            "claude_code_share": a.claude_code_share, "machines": machines}
    store.append_event("month_close", data)
    print(f"Closed {a.month} from the ledgers of: {', '.join(machines)}. If Claude Code ran on any other "
          f"machine this month, harvest there into this folder and run it again with --again.")
    if a.again:
        print(f"Shares for {a.month} have changed: reissue any pack already sent for it.")
    for k, v in sorted(by_client.items(), key=lambda kv: -kv[1]):
        print(f"  {k}: {v / data['total_usd'] if data['total_usd'] else 0:.1%}")


def _month(a):
    return a.month or _this_month()


def cmd_report(a):
    if not store.SAFE_SLUG.match(a.client):
        raise SystemExit("Client names are lower-case letters, digits, - and _, up to 40 characters.")
    c = report.compute(a.client, _month(a))
    stem = f"{a.client}-{c['month']}"
    outdir = Path(a.out).expanduser() if a.out else store.home() / "reports"
    outdir.mkdir(parents=True, exist_ok=True)
    store.write_text_atomic(outdir / f"{stem}-pack-DRAFT.md", report.client_pack(c))
    store.write_text_atomic(outdir / f"{stem}-time.csv", report.time_csv(c))
    # The review sheet can name other clients, so it is never written to --out. (Without --out the
    # pack and the sheet share the records folder's reports/ folder: it is yours, so keep it that way.)
    review_dir = store.home() / "reports"
    review_dir.mkdir(parents=True, exist_ok=True)
    review = review_dir / f"{stem}-REVIEW-consultant-only.md"
    store.write_text_atomic(review, report.review_sheet(c))
    print(f"Client pack and time CSV: {outdir}\nReview sheet (yours only): {review}")
    if c["problems"]:
        print("\nTo resolve before billing:")
        for p in c["problems"]:
            print(f"  - {p}")


def cmd_status(a):
    config = store.load_json("config.json", {})
    model = engine.build(config, store.read_events())
    zone, _, _ = engine.tz(config)
    today = datetime.now(zone).date()
    secs = {}
    for x, y, active in model["slices"]:
        clients = {c or "(no client)" for c, _, _ in active}
        for day, s in engine.split_by_day(x, y, zone):
            if day == today:
                for c in clients:
                    secs[c] = secs.get(c, 0) + s / len(clients)
    print(f"Today ({today:%d/%m/%Y}), from the last harvest:")
    for c, s in sorted(secs.items(), key=lambda kv: -kv[1]):
        print(f"  {c}: {s / 3600:.2f} h")
    if not secs:
        print("  nothing yet (run cbill harvest)")


def main(argv=None):
    if hasattr(os, "umask"):
        os.umask(0o077)
    p = argparse.ArgumentParser(prog="cbill", description=__doc__.splitlines()[0])
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="record your Claude plan (repeat when it changes)")
    s.add_argument("--plan", required=True, help=", ".join(sorted(cost.PLANS)))
    s.add_argument("--fee", type=float, help="the plan's listed monthly fee, per seat (kept if not given)")
    s.add_argument("--seats", type=int, help="number of paid seats (Team and Enterprise)")
    s.add_argument("--currency", help="three-letter code, e.g. GBP, USD, EUR (needed the first time)")
    s.add_argument("--from", dest="from_month", type=_month_arg, default=None)
    s.add_argument("--consultant", help="your name or trading name, shown on packs")
    s.add_argument("--timezone", help="e.g. Europe/London (needed the first time)")
    vat = s.add_mutually_exclusive_group()
    vat.add_argument("--vat-number", help="if VAT-registered: shown on packs")
    vat.add_argument("--not-vat-registered", action="store_true",
                     help="say on packs that no VAT is charged (UK sole traders under the threshold)")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("client", help="add, change or list clients and their terms")
    s.add_argument("action", choices=["add", "set", "list"])
    s.add_argument("slug", nargs="?")
    s.add_argument("--name", help="the client's full name, shown on packs")
    s.add_argument("--from", dest="from_month", type=_month_arg,
                   help="month new terms apply from (default: this month)")
    s.add_argument("--billing", choices=["hourly", "fixed", "retainer"])
    s.add_argument("--rate", type=float, help="hourly rate (hourly billing)")
    s.add_argument("--fee", type=float, help="monthly fee (fixed or retainer billing)")
    s.add_argument("--currency", help="three-letter code, e.g. GBP, USD, EUR")
    s.add_argument("--rounding-min", dest="rounding_min", type=int,
                   help="round each day to the nearest N minutes (0 to 60, default 6)")
    s.add_argument("--ai-policy", dest="ai_policy", choices=["included", "fixed_fee", "share", "at_cost"])
    s.add_argument("--ai-fixed-fee", dest="ai_fixed_fee", type=float,
                   help="monthly AI charge, for ai-policy fixed_fee")
    s.add_argument("--dedicated-api-key", dest="dedicated_api_key", type=_yes_no,
                   help="yes if this client has an API key used only for them (for at_cost)")
    s.add_argument("--show-benchmark", dest="show_benchmark", type=_yes_no,
                   help="yes to show the API list-price figure on the pack, as a reference only")
    s.add_argument("--folder", action="append", help="sessions started here are this client's")
    s.add_argument("--consent-date", help="date the client agreed to AI use")
    s.add_argument("--consent-ref", help="where: engagement letter, email date")
    s.set_defaults(fn=cmd_client)

    s = sub.add_parser("tag", help="bill this session (or --session) to a client")
    s.add_argument("client")
    s.add_argument("--project", help="optional project name within the client")
    s.add_argument("--session", help="session id (default: the current session)")
    s.add_argument("--whole", action="store_true", help="the whole session, not just from now")
    s.add_argument("--at", help="from this time instead of now")
    s.set_defaults(fn=cmd_tag)

    s = sub.add_parser("note", help="one-line summary of this session for the client pack")
    s.add_argument("text", nargs="*")
    s.add_argument("--stdin", action="store_true", help="read the summary from standard input (safe for any text)")
    s.add_argument("--session", help="session id (default: the current session)")
    s.add_argument("--client", help="default: the client the session is tagged to now")
    s.set_defaults(fn=cmd_note)

    s = sub.add_parser("add-time", help="record work done outside Claude")
    s.add_argument("client")
    s.add_argument("--start", required=True, help="YYYY-MM-DD HH:MM, in your time zone")
    s.add_argument("--end", required=True, help="YYYY-MM-DD HH:MM, in your time zone")
    s.add_argument("--project", help="optional project name within the client")
    s.add_argument("--note", default="", help="one line shown on the pack")
    s.set_defaults(fn=cmd_add_time)

    s = sub.add_parser("paid", help="record a payment to Anthropic (fee, upgrade, extra usage, refund as negative)")
    s.add_argument("month", type=_month_arg)
    s.add_argument("amount", type=float)
    s.add_argument("--currency", help="default: your plan's currency")
    s.add_argument("--ref", required=True, help="receipt or invoice number; used to stop double entry")
    s.set_defaults(fn=cmd_paid)

    s = sub.add_parser("api-cost", help="what Anthropic charged for one client's dedicated API key")
    s.add_argument("client")
    s.add_argument("month", type=_month_arg)
    s.add_argument("amount", type=float)
    s.add_argument("--currency", help="default: your plan's currency")
    s.add_argument("--source", required=True, help="where the figure came from, e.g. Console cost report")
    s.set_defaults(fn=cmd_api_cost)

    s = sub.add_parser("harvest", help="copy usage metadata out of Claude Code transcripts")
    s.add_argument("--root", action="append", help="transcript folder to read (default: Claude Code's own)")
    s.add_argument("--force", action="store_true", help="read every transcript again")
    s.set_defaults(fn=cmd_harvest)

    s = sub.add_parser("close-month", help="take the month's usage split once, for share billing")
    s.add_argument("month", type=_month_arg)
    s.add_argument("--claude-code-share", type=float, default=1.0,
                   help="part of the plan used by Claude Code rather than claude.ai chats (0-1)")
    s.add_argument("--again", action="store_true",
                   help="close a month that is already closed; shares change, so reissue packs already sent")
    s.set_defaults(fn=cmd_close_month)

    s = sub.add_parser("report", help="write the draft pack, time CSV and review sheet")
    s.add_argument("client")
    s.add_argument("--month", type=_month_arg, help="YYYY-MM, default this month")
    s.add_argument("--out", help="where to write the pack and CSV (default: the records folder)")
    s.set_defaults(fn=cmd_report)

    s = sub.add_parser("status", help="today's time by client")
    s.set_defaults(fn=cmd_status)

    install_cmds = {"install": install.cmd_install, "uninstall": install.cmd_uninstall, "doctor": install.cmd_doctor}
    for name, h in (("install", "add cbill's hooks and the /bill skill to Claude Code"),
                    ("uninstall", "remove them again (your records are kept)"),
                    ("doctor", "check the install and say what is wrong")):
        s = sub.add_parser(name, help=h)
        s.add_argument("--settings", help="Claude Code settings.json (default: ~/.claude/settings.json)")
        s.add_argument("--skills-dir", help="default: the skills folder beside settings.json")
        if name != "doctor":
            s.add_argument("--dry-run", action="store_true", help="show the change, write nothing")
        if name == "install":
            s.add_argument("--force", action="store_true", help="replace an edited /bill skill")
        s.set_defaults(fn=install_cmds[name])

    s = sub.add_parser("hook", help="called by Claude Code hooks")
    s.add_argument("event", choices=["session-start", "session-end"])
    s.set_defaults(fn=lambda a: hooks.run(a.event))

    a = p.parse_args(argv)
    try:
        a.fn(a)
    except (TimeoutError, OSError) as e:
        raise SystemExit(f"cbill: {e}. If another cbill is running, try again in a moment.")


if __name__ == "__main__":
    main()
