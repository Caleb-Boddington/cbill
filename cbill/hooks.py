"""Claude Code hooks. They must never break a session: every failure is swallowed and logged."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import harvest, store

HARVEST_EVERY_S = 3600


def _forms(p: str) -> set:
    """A path as typed and as resolved, so a symlinked folder matches either way."""
    a = os.path.normcase(os.path.abspath(os.path.expanduser(p))).rstrip("\\/")
    try:
        b = os.path.normcase(os.path.realpath(os.path.expanduser(p))).rstrip("\\/")
    except OSError:
        b = a
    return {a, b}


def match_client(cwd: str, clients: dict):
    """Longest folder rule that contains cwd wins. Matches whole folder names only."""
    here = _forms(cwd)
    best = None
    for slug, t in clients.items():
        for f in t.get("folders", []):
            for root in _forms(f):
                if any(h == root or h.startswith(root + os.sep) for h in here):
                    if best is None or len(root) > len(best[1]):
                        best = (slug, root)
    return best[0] if best else None


def _background_harvest():
    """Catch up on every transcript at most once an hour, without making the session wait. This is
    what stands in for a schedule: SessionEnd does not run on a crash or a closed window. The stamp
    is per machine, so one machine's harvest never holds back another's."""
    if os.environ.get("CBILL_NO_BACKGROUND"):
        return
    stamp = store.local_dir() / ".harvest-started"
    try:
        if stamp.exists() and time.time() - stamp.stat().st_mtime < HARVEST_EVERY_S:
            return
        stamp.write_text(store.now_iso(), encoding="utf-8")
        with open(store.local_dir() / "harvest.log", "a", encoding="utf-8") as log:
            log.write(f"--- {store.now_iso()} background harvest\n")
            log.flush()
            kw = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": log}
            if os.name == "nt":
                kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
            else:
                kw["start_new_session"] = True
            subprocess.Popen([sys.executable, str(Path(__file__).resolve().parent / "_run.py"), "harvest"], **kw)
    except Exception:
        pass


def session_start(inp: dict) -> dict:
    sid = store.safe_id(inp.get("session_id"))
    cwd = inp.get("cwd") if isinstance(inp.get("cwd"), str) else os.getcwd()
    source = inp.get("source") if isinstance(inp.get("source"), str) else None
    if not sid:
        return {}
    env_file = os.environ.get("CLAUDE_ENV_FILE")
    if env_file:
        # Later Bash commands in this session, including the /bill skill's, read these. The paths
        # are quoted for the shell; the session id has already been checked to be a plain id.
        run_py = Path(__file__).resolve().parent / "_run.py"
        lines = [f"export CBILL_SESSION_ID={sid}\n",
                 f"export CBILL_PY={shlex.quote(Path(sys.executable).as_posix())}\n",
                 f"export CBILL_RUN={shlex.quote(run_py.as_posix())}\n"]
        if os.environ.get("CBILL_HOME"):
            lines.append(f"export CBILL_HOME={shlex.quote(Path(os.environ['CBILL_HOME']).as_posix())}\n")
        existing = Path(env_file).read_text(encoding="utf-8") if Path(env_file).exists() else ""
        new = [x for x in lines if x not in existing]
        if new:
            # newline="\n": Git Bash on Windows reads this file, and a \r would end up inside the values.
            with open(env_file, "a", encoding="utf-8", newline="\n") as f:
                f.writelines(new)
    store.append_event("session", {"session_id": sid, "cwd": cwd[:500], "source": source})
    already = any(e["data"].get("session_id") == sid for e in store.read_events("tag"))
    clients = store.load_json("clients.json", {"clients": {}})["clients"]
    client = None
    if not already:
        client = match_client(cwd, clients)
        if client:
            store.append_event("tag", {"session_id": sid, "client": client, "project": None,
                                       "source": "rule", "from_ts": None})
    _background_harvest()
    # Name only this session's own client: the context goes to the model with every session.
    if client:
        msg = (f"cbill: this session is billed to client '{client}' (folder rule). If that is wrong, "
               f"the user can run /bill <client> or /bill personal.")
    elif already:
        msg = "cbill: this session already has a billing tag; /bill changes it."
    else:
        msg = ("cbill: this session is not billed to any client. If the user starts client work, "
               "suggest /bill <client>.")
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": msg}}


def session_end(inp: dict) -> dict:
    tp = inp.get("transcript_path")
    if isinstance(tp, str) and tp.endswith(".jsonl") and Path(tp).is_file():
        harvest.harvest(only=harvest.session_files(Path(tp)))
    return {}


def _log_error(event: str):
    text = f"{store.now_iso()} {event}\n{traceback.format_exc()}\n"
    for where in (lambda: store.home(), store.local_dir):
        try:
            with store.open_append(where() / "hook-errors.log") as f:
                f.write(text)
            return
        except BaseException:
            continue


def run(event: str):
    """Never let a hook fail a Claude Code session: every error is logged and the exit code is 0."""
    if hasattr(os, "umask"):
        os.umask(0o077)
    try:
        inp = json.load(sys.stdin) if not sys.stdin.isatty() else {}
        if not isinstance(inp, dict):
            inp = {}
        out = session_start(inp) if event == "session-start" else session_end(inp)
        if out:
            print(json.dumps(out))
    except BaseException:
        _log_error(event)
    sys.exit(0)
