"""Where cbill keeps its files, and the append-only event log.

Two kinds of data, kept apart on purpose:

- events-<machine>.jsonl: things a person or a hook decided (tags, notes, manual time, terms,
  payments, month closes). Append-only, one JSON object per line.
- ledger-<machine>.sqlite: usage facts copied out of Claude Code's transcripts by harvest.

Each machine writes only its own two files, so no file is ever written by two machines at once
over a network share. Reports read every machine's files.
"""

from __future__ import annotations

import json
import os
import re
import socket
import stat
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 2


def home() -> Path:
    """The record folder: CBILL_HOME if set, else ~/.cbill. A CBILL_HOME that does not exist is
    refused rather than created, so a share that is not mounted never gets its records written to
    the local disk by mistake. Create the folder once, by hand, on the share."""
    env = os.environ.get("CBILL_HOME")
    if env:
        p = Path(env).expanduser()
        if not p.is_dir():
            raise SystemExit(f"CBILL_HOME {p} does not exist (share not mounted?). Create it first.")
        return p
    p = Path.home() / ".cbill"
    if not p.exists():  # tighten only a folder cbill made; an existing one is only warned about (doctor)
        p.mkdir(mode=0o700)
        os.chmod(p, 0o700)
    return p


def local_dir() -> Path:
    """This machine's working folder. The SQLite ledger is written here, on local disk, and a
    finished copy is published to home() after each harvest: SQLite's locking is not reliable on
    a network share."""
    p = Path(os.environ.get("CBILL_LOCAL") or Path.home() / ".cbill-local").expanduser()
    p.mkdir(mode=0o700, parents=True, exist_ok=True)
    return p


SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
SAFE_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")


def safe_id(v) -> str | None:
    """Session ids reach a shell file and file names, so only plain id characters pass."""
    return v if isinstance(v, str) and SAFE_ID.match(v) else None


def machine() -> str:
    name = os.environ.get("CBILL_MACHINE") or socket.gethostname() or "unknown"
    return "".join(c if c.isalnum() or c in "-_" else "-" for c in name)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


EARLIEST = datetime(2000, 1, 1, tzinfo=timezone.utc)
LATEST = datetime(9000, 1, 1, tzinfo=timezone.utc)


def ts_ok(v) -> bool:
    """True for an ISO time with a zone, between EARLIEST and LATEST. Anything else is left out, so
    one odd line never stops a report."""
    if not isinstance(v, str) or len(v) > 40:
        return False
    try:
        t = datetime.fromisoformat(v.replace("Z", "+00:00"))
        if t.utcoffset() is None:
            return False
        return EARLIEST <= t.astimezone(timezone.utc) < LATEST
    except (OverflowError, ValueError):
        return False


# ---------- JSON config files ----------

def load_json(name: str, default):
    p = home() / name
    if not p.exists():
        return default
    with open(p, encoding="utf-8") as f:
        return json.load(f)


_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def refuse_links(path) -> None:
    """Refuse to write when a folder between the records folder (or the local folder) and the file is
    a symbolic link, so a planted link cannot send a write somewhere else."""
    path = Path(path)
    bases = []
    for get in (home, local_dir):
        try:
            bases.append(get())
        except SystemExit:  # an unreachable records folder is reported by whoever needs it
            pass
    for base in bases:
        try:
            rel = path.relative_to(base)
        except ValueError:
            continue
        cur = base
        for part in rel.parts[:-1]:
            cur = cur / part
            if cur.is_symlink():
                raise SystemExit(f"{cur} is a symbolic link inside the records folder; cbill will not "
                                 f"write through it. Remove the link and run the command again.")


def write_text_atomic(path, text: str, newline=None) -> None:
    """Write a file by creating a randomly named temporary file beside it (never following a
    symlink, never reusing a name) and renaming it into place. A symlink planted at the final name
    is replaced, not written through."""
    path = Path(path)
    refuse_links(path)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def open_append(path):
    """Open a log for appending, refusing a symlink at its name (where the OS can), a file that is not
    a plain file (a pipe would hang us), and a file with other hard links (it is also someone else's)."""
    refuse_links(path)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0), 0o600)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
        os.close(fd)
        raise OSError(f"{path} is not a plain file with one name; cbill will not append to it")
    return os.fdopen(fd, "a", encoding="utf-8")


def save_json(name: str, data) -> None:
    write_text_atomic(home() / name, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


# ---------- lock (works on Windows, macOS and Linux) ----------

class Lock:
    """A lock file holding the owner's random token. Only its owner removes it. A stale lock is
    broken by one process at a time (a second, short-lived `.takeover` file), which removes it only
    if it is still the same file, by inode, that it judged stale."""

    def __init__(self, path: Path, timeout: float = 3.0, stale: float = 30.0):
        # Shorter than any hook's time limit, so a stuck lock never stalls a session.
        self.path, self.timeout, self.stale = path, timeout, stale
        self.token = uuid.uuid4().hex

    def _break_stale(self) -> bool:
        """True if it removed the stale lock; False if someone else is breaking it or it is not stale."""
        guard = self.path.with_name(self.path.name + ".takeover")
        try:
            os.close(os.open(guard, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            try:
                if time.time() - guard.stat().st_mtime > self.stale:
                    guard.unlink()
            except FileNotFoundError:
                pass
            return False
        try:
            st = self.path.stat()
            if time.time() - st.st_mtime > self.stale:
                again = self.path.stat()
                if (again.st_ino, again.st_mtime_ns) == (st.st_ino, st.st_mtime_ns):
                    self.path.unlink()
                    return True
        except FileNotFoundError:
            pass
        finally:
            try:
                guard.unlink()
            except FileNotFoundError:
                pass
        return False

    def __enter__(self):
        deadline = time.time() + self.timeout
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, self.token.encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > self.stale:
                        if self._break_stale():
                            continue
                except FileNotFoundError:
                    continue
                if time.time() > deadline:
                    raise TimeoutError(f"could not lock {self.path}")
                time.sleep(0.05)

    def __exit__(self, *exc):
        try:
            if self.path.read_text() == self.token:
                self.path.unlink()
        except (FileNotFoundError, OSError):
            pass


# ---------- event log ----------

def events_path(m: str | None = None) -> Path:
    return home() / f"events-{m or machine()}.jsonl"


def _parse_lines(path: Path):
    """Yield (line_number, entry or None) for each non-blank line."""
    with open(path, encoding="utf-8", errors="replace") as f:
        for n, line in enumerate(f, 1):
            if line.strip():
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    e = None
                # A line that is valid JSON but not an object is as unusable as a torn one.
                yield n, (e if isinstance(e, dict) else None)


def _last_good(path: Path) -> dict | None:
    if not path.exists():
        return None
    last = None
    for _, e in _parse_lines(path):
        if isinstance(e, dict) and "seq" in e:
            last = e
    return last


def append_event(kind: str, data: dict) -> dict:
    path = events_path()
    with Lock(path.with_suffix(".lock")):
        prev = _last_good(path)
        entry = {
            "seq": (prev["seq"] + 1) if prev else 1,
            "ts": now_iso(),
            "machine": machine(),
            "kind": kind,
            "data": data,
        }
        torn = False
        if path.exists() and path.stat().st_size:
            with open(path, "rb") as f:
                f.seek(-1, os.SEEK_END)
                torn = f.read(1) != b"\n"
        with open_append(path) as f:
            # A crash mid-write can leave a line with no newline; never glue a new entry onto it.
            f.write(("\n" if torn else "") + json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


_EVENTS_NAME = re.compile(r"^events-[\w-]+\.jsonl$")
_LEDGER_NAME = re.compile(r"^ledger-[\w-]+\.sqlite$")


def event_files() -> list[Path]:
    """Only files named as cbill names them; a sync tool's 'conflicted copy' is never read."""
    return sorted(p for p in home().glob("events-*.jsonl") if _EVENTS_NAME.match(p.name))


def ledger_files() -> list[Path]:
    return sorted(p for p in home().glob("ledger-*.sqlite") if _LEDGER_NAME.match(p.name))


def stray_files() -> list[str]:
    """Files that look like logs or ledgers but are not named as cbill names them (for example
    sync-conflict copies). They are ignored; doctor lists them."""
    return sorted(p.name for pat, rx in (("events-*.jsonl", _EVENTS_NAME), ("ledger-*.sqlite", _LEDGER_NAME))
                  for p in home().glob(pat) if not rx.match(p.name))


def read_events(kind: str | None = None) -> list[dict]:
    """Every readable event from every machine. Unreadable lines are skipped, so one half-written
    line never stops a report or a hook."""
    out = []
    for p in event_files():
        for _, e in _parse_lines(p):
            if (isinstance(e, dict) and isinstance(e.get("data"), dict) and isinstance(e.get("ts"), str)
                    and "kind" in e and (kind is None or e["kind"] == kind)):
                out.append(e)
    out.sort(key=lambda e: (e["ts"], e["machine"], e["seq"]))
    return out


# ---------- ledger (harvested usage) ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
  msg_key TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  agent_id TEXT,
  ts TEXT NOT NULL,
  model TEXT,
  input INTEGER DEFAULT 0,
  output INTEGER DEFAULT 0,
  cache_5m INTEGER DEFAULT 0,
  cache_1h INTEGER DEFAULT 0,
  cache_read INTEGER DEFAULT 0,
  web_search INTEGER DEFAULT 0,
  geo TEXT,
  speed TEXT,
  partial INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sightings (
  msg_key TEXT NOT NULL,
  session_id TEXT NOT NULL,
  PRIMARY KEY (msg_key, session_id)
);
CREATE TABLE IF NOT EXISTS prompts (
  uuid TEXT NOT NULL,
  session_id TEXT NOT NULL,
  ts TEXT NOT NULL,
  how TEXT,
  PRIMARY KEY (uuid, session_id)
);
CREATE TABLE IF NOT EXISTS sessions (
  session_id TEXT PRIMARY KEY,
  start_dir TEXT,
  born_ts TEXT,
  first_ts TEXT,
  last_ts TEXT,
  entrypoint TEXT,
  title TEXT,
  cost_state_usd REAL,
  cost_state_since TEXT,
  cc_version TEXT,
  machine TEXT
);
CREATE TABLE IF NOT EXISTS harvested_files (
  path TEXT PRIMARY KEY,
  size INTEGER,
  mtime REAL
);
CREATE TABLE IF NOT EXISTS harvest_warnings (
  path TEXT NOT NULL,
  kind TEXT NOT NULL,
  count INTEGER,
  PRIMARY KEY (path, kind)
);
"""


def ledger() -> sqlite3.Connection:
    """This machine's working ledger, on local disk."""
    path = local_dir() / f"ledger-{machine()}.sqlite"
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    v = db.execute("PRAGMA user_version").fetchone()[0]
    has_tables = db.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
    if has_tables and v != SCHEMA_VERSION:
        db.close()
        raise SystemExit(f"{path} was made by an older cbill. Move it aside and run "
                         f"`cbill harvest` again; the transcripts it came from are still needed.")
    db.executescript(SCHEMA)
    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    return db


def publish_ledger() -> None:
    """Copy the working ledger to the shared folder in one step, so other machines only ever see a
    finished copy."""
    src = sqlite3.connect(local_dir() / f"ledger-{machine()}.sqlite")
    final = home() / f"ledger-{machine()}.sqlite"
    # One harvest publishes at a time, each with its own temporary name, so two harvests never share a file.
    tmp = final.with_name(f"{final.name}.{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp")
    try:
        with Lock(final.with_suffix(".publish-lock"), timeout=60, stale=300):
            dst = sqlite3.connect(tmp)
            with dst:
                src.backup(dst)
            dst.close()
            os.replace(tmp, final)
    finally:
        src.close()
        if tmp.exists():
            tmp.unlink()


def _is_unc(path: str) -> bool:
    return os.name == "nt" and path.startswith("\\\\")


def _open_read_only(path: Path) -> sqlite3.Connection:
    """A file: URI with a host (a UNC share) is refused by SQLite, so a UNC path is opened plainly."""
    p = path.resolve()
    if _is_unc(str(p)):
        return sqlite3.connect(str(p))
    return sqlite3.connect(p.as_uri() + "?mode=ro", uri=True)  # valid on Windows too


def all_ledgers() -> list[sqlite3.Connection]:
    """Every machine's published ledger, but this machine's own working copy where it exists."""
    own = local_dir() / f"ledger-{machine()}.sqlite"
    paths = {p.stem[len("ledger-"):]: p for p in ledger_files()}
    if own.exists():
        paths[machine()] = own
    out = []
    for m in sorted(paths):
        db = _open_read_only(paths[m])
        db.row_factory = sqlite3.Row
        out.append(db)
    return out
