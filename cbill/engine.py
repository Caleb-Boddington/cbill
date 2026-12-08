"""Turn the ledger and the event log into per-client time and usage.

The rules here are the ones printed in the Method section of every client pack, so change one
only together with that text (report.py, METHOD).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone

from . import cost, store

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULTS = {
    "timezone": "Europe/London",
    "idle_gap_min": 15,
    "reading_min": 5,
    "unattended_after_min": 10,
}
TERM_KEYS = ("billing", "rate", "fee", "currency", "rounding_min", "ai_policy", "ai_fixed_fee",
             "dedicated_api_key", "show_benchmark")


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def manual_ok(d: dict) -> bool:
    """A manual time entry whose start and end are usable times."""
    return store.ts_ok(d.get("start")) and store.ts_ok(d.get("end"))


def tz(config):
    """(zone, name, ok). With no time zone data (Windows without the tzdata package) it falls back
    to UTC and says so."""
    name = config.get("timezone", DEFAULTS["timezone"])
    try:
        return ZoneInfo(name), name, True
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc, f"UTC (time zone {name!r} not found: on Windows, pip install tzdata)", name == "UTC"


def zone_exists(name: str) -> bool:
    try:
        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, ValueError):
        return False


def setting(config, key):
    return config.get(key, DEFAULTS[key])


def terms_for(client_rec: dict, month: str) -> dict:
    """Money terms in force for a month. Each change applies from its own month onwards, so changing a
    rate from a later month never reprices an earlier one (cbill refuses a change from a closed month)."""
    best = None
    for v in client_rec.get("history", []):
        if v["from"] <= month and (best is None or v["from"] >= best["from"]):
            best = v
    return dict(best["terms"]) if best else {}


# ---------- loading ----------

def _owner(sessions_seen, sessions, forks):
    """Which session owns a record seen in several (a fork copies history verbatim). The original
    was born first; a session the hook saw start as a fork never owns copied records."""
    cands = [s for s in sessions_seen if s not in forks] or list(sessions_seen)
    cands.sort(key=lambda s: (sessions.get(s, {}).get("born_ts") or "9999", s))
    return cands[0], len(cands) > 1 and (sessions.get(cands[0], {}).get("born_ts")
                                           == sessions.get(cands[1], {}).get("born_ts"))


def load(events=None):
    """Merge every machine's ledger. Duplicate requests keep the largest output count."""
    requests, sightings, prompt_rows, sessions = {}, defaultdict(set), defaultdict(dict), {}
    warnings = defaultdict(int)
    for db in store.all_ledgers():
        for r in db.execute("SELECT * FROM requests"):
            r = dict(r)
            if not store.ts_ok(r["ts"]):
                warnings["bad_timestamp"] += 1
                continue
            old = requests.get(r["msg_key"])
            if old is None:
                requests[r["msg_key"]] = r
            else:
                old["output"] = max(old["output"], r["output"])
                old["web_search"] = max(old["web_search"], r["web_search"])
                old["partial"] = min(old["partial"], r["partial"])
        for s in db.execute("SELECT msg_key, session_id FROM sightings"):
            sightings[s["msg_key"]].add(s["session_id"])
        for p in db.execute("SELECT uuid, session_id, ts, how FROM prompts"):
            if not store.ts_ok(p["ts"]):
                warnings["bad_timestamp"] += 1
                continue
            prompt_rows[p["uuid"]][p["session_id"]] = (p["ts"], p["how"])
        for s in db.execute("SELECT * FROM sessions"):
            s = dict(s)
            o = sessions.get(s["session_id"])
            if o is None:
                sessions[s["session_id"]] = s
            else:
                for k, v in s.items():
                    if o.get(k) is None:
                        o[k] = v
        for w in db.execute("SELECT kind, SUM(count) AS n FROM harvest_warnings GROUP BY kind"):
            warnings[w["kind"]] += w["n"]
        db.close()
    forks = {e["data"]["session_id"] for e in (events or [])
             if e["kind"] == "session" and e["data"].get("source") == "fork"}
    for key, r in requests.items():
        seen = sightings.get(key) or {r["session_id"]}
        if len(seen) > 1:
            r["session_id"], tie = _owner(seen, sessions, forks)
            warnings["shared_by_fork"] += 1
            if tie:
                warnings["fork_owner_unclear"] += 1
    prompts = []
    for uuid, by_sess in prompt_rows.items():
        sid = _owner(by_sess, sessions, forks)[0] if len(by_sess) > 1 else next(iter(by_sess))
        ts, how = by_sess[sid]
        prompts.append((sid, ts, how))
    prompts.sort(key=lambda p: p[1])
    return list(requests.values()), prompts, sessions, dict(warnings)


# ---------- which client owns a moment of a session ----------

class Tags:
    """Resolve (session, time) to (client, project). See docs/design.md, D3.

    Manual tags beat folder rules. A whole-session manual tag replaces everything made before it.
    A tag 'from time T' replaces every earlier-made tag that starts at or after T, so a correction
    always wins over what it corrects.
    """

    def __init__(self, events):
        self.by_session = defaultdict(list)
        self.bad = 0
        for e in events:
            if e["kind"] == "tag":
                from_ts = e["data"].get("from_ts")
                if from_ts and not store.ts_ok(from_ts):
                    self.bad += 1
                    continue
                self.by_session[e["data"]["session_id"]].append(e)
        self._cache = {}

    def timeline(self, sid):
        if sid in self._cache:
            return self._cache[sid]
        evs = sorted(self.by_session.get(sid, []), key=lambda e: (e["ts"], e["machine"], e["seq"]))
        base, changes = None, []  # changes: [(from_dt, data)]
        rule = next((e["data"] for e in evs if e["data"].get("source") == "rule"), None)
        base = rule
        for e in evs:
            d = e["data"]
            if d.get("source") != "manual":
                continue
            if not d.get("from_ts"):
                base, changes = d, []
            else:
                t = parse_ts(d["from_ts"])
                changes = [(w, x) for (w, x) in changes if w < t] + [(t, d)]
        changes.sort(key=lambda c: c[0])
        self._cache[sid] = (base, changes)
        return base, changes

    def at(self, sid, t: datetime):
        base, changes = self.timeline(sid)
        cur = base
        for when, data in changes:
            if when <= t:
                cur = data
            else:
                break
        if not cur or not cur.get("client"):
            return None, None
        return cur["client"], cur.get("project")


# ---------- time ----------

def _merge(points, gap, tail):
    """Points closer than `gap` join one block; each block ends with a reading allowance."""
    blocks = []
    for t in sorted(points):
        if blocks and t - blocks[-1][1] <= gap:
            blocks[-1][1] = t
        else:
            blocks.append([t, t])
    return [(a, b + tail) for a, b in blocks]


def build(config, events):
    requests, prompts, sessions, warnings = load(events)
    tags = Tags(events)
    if tags.bad:
        warnings["bad_timestamp"] = warnings.get("bad_timestamp", 0) + tags.bad
    gap = timedelta(minutes=setting(config, "idle_gap_min"))
    tail = timedelta(minutes=setting(config, "reading_min"))
    unattended = timedelta(minutes=setting(config, "unattended_after_min"))

    per_req = []
    for r in requests:
        t = parse_ts(r["ts"])
        c, p = tags.at(r["session_id"], t)
        per_req.append({**r, "t": t, "client": c, "project": p, "usd": cost.request_usd(r)})
    per_prompt = defaultdict(list)  # (session, client, project) -> [t]
    for sid, ts, how in prompts:
        t = parse_ts(ts)
        c, p = tags.at(sid, t)
        per_prompt[(sid, c, p)].append(t)

    # Activity points for human time: typed prompts, plus main-thread replies within `unattended`
    # of the last typed prompt. Subagent and background work is usage, not human time.
    groups = defaultdict(lambda: {"prompts": [], "replies": [], "requests": []})
    for key, ts in per_prompt.items():
        groups[key]["prompts"] = sorted(ts)
    for r in per_req:
        key = (r["session_id"], r["client"], r["project"])
        groups[key]["requests"].append(r)
        if not r["agent_id"]:
            groups[key]["replies"].append(r["t"])

    blocks = []  # (start, end, client, project, source) where source is a session id or manual:<id>
    seg = {}
    for (sid, c, p), g in groups.items():
        ps = g["prompts"]
        pts = list(ps)
        i = 0
        for t in sorted(g["replies"]):
            while i < len(ps) and ps[i] <= t:
                i += 1
            if i and t - ps[i - 1] <= unattended:
                pts.append(t)
        seg[(sid, c, p)] = {"attended": bool(ps), "prompts": len(ps), "requests": g["requests"]}
        if ps:
            for a, b in _merge(pts, gap, tail):
                blocks.append((a, b, c, p, sid))

    # Time entered by hand joins the same sweep, so a call during a Claude session for the same
    # client, or the same call entered twice, is counted once.
    for e in events:
        if e["kind"] == "manual_time":
            d = e["data"]
            if not manual_ok(d):
                warnings["bad_timestamp"] = warnings.get("bad_timestamp", 0) + 1
                continue
            blocks.append((parse_ts(d["start"]), parse_ts(d["end"]), d["client"], d.get("project"),
                           f"manual:{e['machine']}#{e['seq']}"))

    edges = defaultdict(list)
    for x, y, c, p, s in blocks:
        edges[x].append((1, (c, p, s)))
        edges[y].append((-1, (c, p, s)))
    slices = []  # (start, end, {(client, project, source)}) for every elementary interval
    live = defaultdict(int)
    times = sorted(edges)
    for a, b in zip(times, times[1:] + [None]):
        for d, key in edges[a]:
            live[key] += d
            if not live[key]:
                del live[key]
        if b is not None and live:
            slices.append((a, b, set(live)))
    return {"requests": per_req, "segments": seg, "slices": slices, "sessions": sessions,
            "tags": tags, "blocks": blocks, "warnings": warnings}


def split_by_day(a, b, zone):
    """Yield (local_date, seconds) for an interval, cut at local midnights."""
    cur = a
    while cur < b:
        local = cur.astimezone(zone)
        nxt_local = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        nxt = nxt_local.astimezone(timezone.utc)
        if nxt <= cur:  # guards odd zone data; never loop forever
            nxt = cur + timedelta(hours=1)
        end = min(b, nxt)
        yield local.date(), (end - cur).total_seconds()
        cur = end


def client_time(model, client, month, zone):
    """Human time for one client in one local month.

    Returns (claude_by_day, manual_by_day, by_source, overlaps). Overlapping minutes are shared
    equally between the distinct clients active at that moment (work with no client counts as one
    of them). A minute where this client had both Claude work and hand-entered time counts once, as
    Claude time.
    """
    claude_day, manual_day, by_source = defaultdict(float), defaultdict(float), defaultdict(float)
    overlaps = []
    for a, b, active in model["slices"]:
        clients = {c for c, _, _ in active}
        if client not in clients:
            continue
        share = 1 / len(clients)
        mine = {s for c, _, s in active if c == client}
        claude_srcs = {s for s in mine if not s.startswith("manual:")}
        for day, secs in split_by_day(a, b, zone):
            if day.strftime("%Y-%m") != month:
                continue
            if claude_srcs:
                claude_day[day] += secs * share
                for s in claude_srcs:
                    by_source[s] += secs * share / len(claude_srcs)
            else:
                manual_day[day] += secs * share
                for s in mine:
                    by_source[s] += secs * share / len(mine)
        if len(clients) > 1 and a.astimezone(zone).strftime("%Y-%m") == month:
            overlaps.append((a, b, len(clients)))
    return claude_day, manual_day, by_source, overlaps


def month_of(t: datetime, zone) -> str:
    return t.astimezone(zone).strftime("%Y-%m")
