"""Copy usage metadata out of Claude Code transcripts into the ledger.

Reads only these fields, and never stores any message text:

  every record    type, timestamp, uuid, sessionId, cwd, entrypoint, version, isSidechain, isMeta
  assistant       message.id, message.model, message.stop_reason, message.usage.*, requestId,
                  agentId
  user            origin.kind, turnOrigin, promptSource, interruptedMessageId, toolUseResult
                  (presence only), tool_result.tool_use_id, and the first characters of the
                  text, only to recognise injected "<...>" messages and "[Request interrupted"
                  markers
  assistant       the id and name of tool_use blocks named AskUserQuestion (a person answers it)
  attachment      attachment.type == "queued_command": attachment.origin.kind, humanTurn
  cost-state      totalCostUSD, startTime
  custom-title    customTitle (a name the user gave the session; AI-written titles are ignored)

The transcript format is internal to Claude Code and changes between releases, so every read is
defensive: a missing field is skipped, never fatal. docs/research.md gives
the reason for each rule below.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from . import store

SKIP_MARKERS = (".orphaned-", ".superseded-")


def default_roots() -> list[Path]:
    roots = []
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    if env:
        roots += [Path(p) / "projects" for p in env.split(",") if p]
    roots += [Path.home() / ".claude" / "projects", Path.home() / ".config" / "claude" / "projects"]
    seen, out = set(), []
    for r in roots:
        r = r.expanduser()
        if r.exists() and r.resolve() not in seen:
            seen.add(r.resolve())
            out.append(r)
    return out


def _subagent_files(main: Path):
    sub = main.parent / main.stem / "subagents"
    if sub.is_dir():
        for g in sorted(sub.rglob("agent-*.jsonl")):
            if not any(m in g.name for m in SKIP_MARKERS):
                yield g, main.stem, True


def transcript_files(root: Path):
    """Yield (path, parent_session_id, is_subagent) for every transcript under one projects root."""
    for proj in sorted(p for p in root.iterdir() if p.is_dir()):
        for f in sorted(proj.glob("*.jsonl")):
            if any(m in f.name for m in SKIP_MARKERS):
                continue
            yield f, f.stem, False
            yield from _subagent_files(f)


def session_files(transcript_path: Path):
    """The main file for one session plus its subagents (used by the SessionEnd hook)."""
    yield transcript_path, transcript_path.stem, False
    yield from _subagent_files(transcript_path)


def _text_head(content) -> tuple[str, str]:
    if isinstance(content, list):
        types = {c.get("type") for c in content if isinstance(c, dict)}
        if "tool_result" in types:
            return "tool_result", ""
        first = next((c.get("text") for c in content
                      if isinstance(c, dict) and c.get("type") == "text"), "")
        return "text", first[:24] if isinstance(first, str) else ""
    if isinstance(content, str):
        return "text", content[:24]
    return "other", ""


ASK_TOOLS = {"AskUserQuestion"}


def asked_ids(rec) -> set:
    """Ids of questions Claude put to the person in this reply (multiple-choice prompts)."""
    content = _dict(rec.get("message")).get("content")
    if not isinstance(content, list):
        return set()
    return {c.get("id") for c in content if isinstance(c, dict) and c.get("type") == "tool_use"
            and c.get("name") in ASK_TOOLS and c.get("id")}


def human_prompt(rec, is_subagent: bool, asked: set = frozenset()):
    """Return 'marked', 'queued', 'answered', 'inferred' or None. Only a person counts."""
    if is_subagent or rec.get("isSidechain"):
        return None
    if rec.get("type") == "user" and asked:
        content = _dict(rec.get("message")).get("content")
        if isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "tool_result"
                                             and c.get("tool_use_id") in asked for c in content):
            return "answered"
    t = rec.get("type")
    if t == "attachment":
        a = _dict(rec.get("attachment"))
        if a.get("type") != "queued_command":
            return None
        o = a.get("origin")
        human = (isinstance(o, dict) and o.get("kind") == "human") or a.get("humanTurn") is True
        return "queued" if human else None
    if t != "user" or rec.get("isMeta") or "toolUseResult" in rec or rec.get("interruptedMessageId"):
        return None
    kind, head = _text_head(_dict(rec.get("message")).get("content"))
    if kind != "text" or head.startswith("[Request interrupted"):
        return None
    origin = rec.get("origin")
    turn = rec.get("turnOrigin")
    if isinstance(origin, dict) or turn is not None:
        k = origin.get("kind") if isinstance(origin, dict) else None
        return "marked" if "human" in (k, turn) else None
    src = rec.get("promptSource")
    if src is not None:
        return "marked" if src in ("typed", "queued") else None
    # Older records carry no origin at all. A slash command is typed; other "<...>" text is injected.
    if head.startswith("<") and not head.startswith("<command-"):
        return None
    return "inferred"


MAX_TOKENS = 10 ** 12  # far above any real request; keeps hostile numbers out of SQLite


def _int(v):
    """A token count: a whole number from 0 to MAX_TOKENS, anything else is 0."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return 0
    try:
        n = int(v)
    except (OverflowError, ValueError):
        return 0
    return n if 0 <= n <= MAX_TOKENS else 0


def _short(v, n):
    """A short label from a transcript, or None: never an unbounded string from untrusted input."""
    return v[:n] if isinstance(v, str) else None


def _dict(v):
    return v if isinstance(v, dict) else {}


def _ts_ok(v) -> bool:
    if not isinstance(v, str) or len(v) > 40:
        return False
    try:
        datetime.fromisoformat(v.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def _request_row(rec, session_id):
    """None for records to skip; 'no_id' for a reply that cannot be de-duplicated safely."""
    msg = _dict(rec.get("message"))
    model = msg.get("model")
    if not isinstance(model, str) or not model or model == "<synthetic>" or len(model) > 80:
        return None
    # Each content block of one reply is its own line carrying the whole usage, so the key must be
    # the reply's id. A line uuid would count one reply once per block.
    key = msg.get("id") or rec.get("requestId")
    if not isinstance(key, str) or not key or len(key) > 200:
        return "no_id"
    usage = _dict(msg.get("usage"))
    cc = _dict(usage.get("cache_creation"))
    total_cw = _int(usage.get("cache_creation_input_tokens"))
    c5, c1 = _int(cc.get("ephemeral_5m_input_tokens")), _int(cc.get("ephemeral_1h_input_tokens"))
    if c5 + c1 == 0 and total_cw:
        c5 = total_cw  # older records carry no split: price as 5-minute, the cheaper of the two
    stu = _dict(usage.get("server_tool_use"))
    return {
        "msg_key": key,
        "session_id": session_id,
        "agent_id": _short(rec.get("agentId"), 100),
        "ts": rec["timestamp"],
        "model": model,
        "input": _int(usage.get("input_tokens")),
        "output": _int(usage.get("output_tokens")),
        "cache_5m": c5,
        "cache_1h": c1,
        "cache_read": _int(usage.get("cache_read_input_tokens")),
        "web_search": _int(stu.get("web_search_requests")),
        "geo": _short(usage.get("inference_geo"), 20),
        "speed": _short(usage.get("speed"), 20),
        # Subagent replies are often stored as a streaming-start snapshot whose output count is
        # far below the final one. Flag it rather than present it as exact.
        "partial": 1 if msg.get("stop_reason") is None else 0,
    }


UPSERT = """
INSERT INTO requests (msg_key, session_id, agent_id, ts, model, input, output, cache_5m, cache_1h,
                      cache_read, web_search, geo, speed, partial)
VALUES (:msg_key, :session_id, :agent_id, :ts, :model, :input, :output, :cache_5m, :cache_1h,
        :cache_read, :web_search, :geo, :speed, :partial)
ON CONFLICT(msg_key) DO UPDATE SET output = MAX(output, excluded.output),
                                   web_search = MAX(web_search, excluded.web_search),
                                   partial = MIN(partial, excluded.partial)
"""


def harvest_file(db, path: Path, session_id: str, is_subagent: bool, force=False) -> int:
    st = path.stat()
    row = db.execute("SELECT size, mtime FROM harvested_files WHERE path = ?", (str(path),)).fetchone()
    if row and not force and row["size"] == st.st_size and row["mtime"] == st.st_mtime:
        return 0
    n = 0
    warnings: dict = {}
    born = first = last = start_dir = entry = title = version = None
    cost_state, since = None, None
    asked = set()
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if len(line) > 50_000_000:
                warnings["oversized_line"] = warnings.get("oversized_line", 0) + 1
                continue
            try:
                rec = json.loads(line)
            except (ValueError, RecursionError):
                continue  # a half-written last line while the session is live, or junk
            if not isinstance(rec, dict):
                continue
            try:
                t = rec.get("type")
                ts = rec.get("timestamp")
                if ts is not None and not _ts_ok(ts):
                    warnings["bad_timestamp"] = warnings.get("bad_timestamp", 0) + 1
                    continue
                if ts:
                    born = born or ts  # first timestamp in file order: a fork's copies come after it
                    first = ts if first is None or ts < first else first
                    last = ts if last is None or ts > last else last
                if start_dir is None and isinstance(rec.get("cwd"), str):
                    start_dir = rec["cwd"][:500]
                if entry is None and isinstance(rec.get("entrypoint"), str):
                    entry = rec["entrypoint"][:40]
                if isinstance(rec.get("version"), str):
                    version = rec["version"][:40]
                if t == "assistant":
                    asked |= asked_ids(rec)
                    r = _request_row(rec, session_id)
                    if r == "no_id":
                        warnings["reply_without_id"] = warnings.get("reply_without_id", 0) + 1
                    elif r:
                        db.execute(UPSERT, r)
                        db.execute("INSERT OR IGNORE INTO sightings (msg_key, session_id) VALUES (?, ?)",
                                   (r["msg_key"], session_id))
                        n += 1
                elif t in ("user", "attachment") and ts:
                    how = human_prompt(rec, is_subagent, asked)
                    if how:
                        uid = rec.get("uuid") if isinstance(rec.get("uuid"), str) else None
                        db.execute("INSERT OR IGNORE INTO prompts (uuid, session_id, ts, how) VALUES (?, ?, ?, ?)",
                                   ((uid or f"{session_id}|{ts}")[:200], session_id, ts, how))
                elif t == "cost-state" and not is_subagent:
                    v = rec.get("totalCostUSD")
                    if (isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e9
                            and (cost_state is None or v >= cost_state)):
                        cost_state, since = float(v), rec.get("startTime")
                elif t == "custom-title" and not is_subagent:
                    v = rec.get("customTitle")
                    if isinstance(v, str):
                        title = v[:120]
            except Exception:
                warnings["unreadable_record"] = warnings.get("unreadable_record", 0) + 1
    db.execute("INSERT OR IGNORE INTO sessions (session_id, machine) VALUES (?, ?)",
               (session_id, store.machine()))
    s = db.execute("SELECT first_ts, last_ts FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    firsts = [x for x in (s["first_ts"], first) if x]
    lasts = [x for x in (s["last_ts"], last) if x]
    if isinstance(since, (int, float)) and not isinstance(since, bool) and 0 < since < 4e12:
        since = datetime.fromtimestamp(since / 1000, timezone.utc).isoformat().replace("+00:00", "Z")
    elif not _ts_ok(since):
        since = None
    if is_subagent:
        db.execute("UPDATE sessions SET first_ts = ?, last_ts = ? WHERE session_id = ?",
                   (min(firsts) if firsts else None, max(lasts) if lasts else None, session_id))
    else:
        db.execute(
            """UPDATE sessions SET start_dir = ?, born_ts = ?, first_ts = ?, last_ts = ?,
               entrypoint = ?, title = COALESCE(?, title), cost_state_usd = ?,
               cost_state_since = ?, cc_version = ? WHERE session_id = ?""",
            (start_dir, born, min(firsts) if firsts else None, max(lasts) if lasts else None,
             entry, title, cost_state, since, version, session_id))
    db.execute("DELETE FROM harvest_warnings WHERE path = ?", (str(path),))
    for k, v in warnings.items():
        db.execute("INSERT INTO harvest_warnings (path, kind, count) VALUES (?, ?, ?)", (str(path), k, v))
    db.execute("INSERT OR REPLACE INTO harvested_files (path, size, mtime) VALUES (?, ?, ?)",
               (str(path), st.st_size, st.st_mtime))
    return n


def harvest(roots=None, only=None, force=False) -> dict:
    """Harvest every transcript under roots, or only the files yielded by `only`. Each file is its
    own transaction: one file that cannot be read is logged and skipped, never fatal, and the
    others are kept."""
    db = store.ledger()
    files = list(only) if only is not None else [x for r in (roots or default_roots()) for x in transcript_files(r)]
    stats = {"files": 0, "changed": 0, "request_lines": 0, "failed": 0}
    for path, sid, sub in files:
        stats["files"] += 1
        if not store.safe_id(sid):
            stats["failed"] += 1
            continue
        try:
            with db:
                got = harvest_file(db, path, sid, sub, force=force)
            if got:
                stats["changed"] += 1
                stats["request_lines"] += got
        except Exception as e:
            stats["failed"] += 1
            with db:
                db.execute("INSERT OR REPLACE INTO harvest_warnings (path, kind, count) VALUES (?, ?, 1)",
                           (str(path), f"file_failed: {type(e).__name__}"))
    db.close()
    store.publish_ledger()
    return stats
