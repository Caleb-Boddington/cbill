"""`cbill install`, `cbill uninstall` and `cbill doctor`.

Install edits one file a person cares about, Claude Code's settings.json, so it keeps a dated backup
first, changes only the hooks it owns, refuses to touch a file it cannot parse, and can be undone
with `cbill uninstall`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, engine, harvest, store

MARK = "cbill-hook"  # every hook command cbill writes carries this word, so it can find its own
SKILL_SRC = Path(__file__).resolve().parent / "skill" / "SKILL.md"


def runner() -> Path:
    """The file a hook or the skill runs. It lives inside the package, so it works the same from a
    source checkout and from pip or pipx."""
    return Path(__file__).resolve().parent / "_run.py"


def _q(p) -> str:
    s = Path(p).as_posix()
    if any(ch in s for ch in '"$`\\\n\r'):
        raise SystemExit(f"cbill cannot run from a path containing quotes, $, backticks, backslashes "
                         f"or line breaks: {s}. Install it somewhere with a plainer path.")
    return f'"{s}"'


def hook_command(event: str) -> str:
    # The trailing shell comment marks the line as cbill's own, for uninstall and doctor.
    return f"{_q(sys.executable)} {_q(runner())} hook {event} # {MARK}"


def _settings_path(a) -> Path:
    if a.settings:
        return Path(a.settings).expanduser()
    base = os.environ.get("CLAUDE_CONFIG_DIR", "").split(",")[0] or str(Path.home() / ".claude")
    return Path(base).expanduser() / "settings.json"


def _skills_dir(a) -> Path:
    return Path(a.skills_dir).expanduser() if a.skills_dir else _settings_path(a).parent / "skills"


def _load(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise SystemExit(f"{path} is not valid JSON ({e}). Fix it first; cbill will not guess.")
    if not isinstance(data, dict):
        raise SystemExit(f"{path} does not hold a settings object.")
    return data


_OWN = re.compile(r'_run\.py" hook session-(start|end) # ' + MARK + r"$")


def _own_item(h) -> bool:
    return isinstance(h, dict) and bool(_OWN.search(str(h.get("command", ""))))


def _ours(entry) -> bool:
    return any(_own_item(h) for h in entry.get("hooks", []))


def _strip(entries):
    """(entries without cbill's own hook commands, how many removed). Another hook sharing an
    entry with ours is kept; an entry is dropped only when nothing else is left in it."""
    kept, removed = [], 0
    for e in entries:
        if isinstance(e, dict) and _ours(e):
            rest = [h for h in e["hooks"] if not _own_item(h)]
            removed += len(e["hooks"]) - len(rest)
            if rest:
                kept.append({**e, "hooks": rest})
        else:
            kept.append(e)
    return kept, removed


def _write(path: Path, data: dict, dry: bool) -> None:
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if dry:
        print(f"Would write {path}:\n{text}")
        return
    path = path.resolve() if path.is_symlink() else path  # keep a symlinked settings file a symlink
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
        backup = path.with_name(f"{path.name}.cbill-backup-{stamp}")
        n = 1
        while backup.exists():  # never overwrite an earlier backup
            n += 1
            backup = path.with_name(f"{path.name}.cbill-backup-{stamp}-{n}")
        shutil.copy2(path, backup)
        print(f"Backed up {path.name} to {backup}")
    mode = path.stat().st_mode & 0o777 if path.exists() else None
    tmp = path.with_name(path.name + ".cbill-tmp")
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


def cmd_install(a):
    path = _settings_path(a)
    data = _load(path)
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise SystemExit(f"'hooks' in {path} is not an object; not touching it.")
    for event, arg, timeout in (("SessionStart", "session-start", 10), ("SessionEnd", "session-end", 30)):
        current = hooks.get(event, [])
        if not isinstance(current, list):
            raise SystemExit(f"'hooks.{event}' in {path} is not a list; not touching it.")
        entries, _ = _strip(current)
        entries.append({"hooks": [{"type": "command", "command": hook_command(arg), "timeout": timeout}]})
        hooks[event] = entries
    _write(path, data, a.dry_run)

    dest = _skills_dir(a) / "bill"
    target = dest / "SKILL.md"
    if dest.is_symlink() or target.is_symlink():
        print(f"Skill: {dest} is a link you made; left alone.")
    elif target.exists() and target.read_text(encoding="utf-8") != SKILL_SRC.read_text(encoding="utf-8") and not a.force:
        print(f"Skill: {target} differs from this version; left alone (use --force to replace).")
    elif not a.dry_run:
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SKILL_SRC, target)
        print(f"Skill: installed /bill at {target}")
    if a.dry_run:
        print("\nDry run: nothing was changed.")
    else:
        print("\nDone. Start a new Claude Code session, then run `cbill doctor` to check.")


def cmd_uninstall(a):
    path = _settings_path(a)
    data = _load(path)
    hooks = data.get("hooks")
    removed = 0
    if isinstance(hooks, dict):
        for event in list(hooks):
            if not isinstance(hooks[event], list):
                continue
            keep, n = _strip(hooks[event])
            removed += n
            if keep:
                hooks[event] = keep
            else:
                del hooks[event]
    if removed:
        _write(path, data, a.dry_run)
    print(f"{'Would remove' if a.dry_run else 'Removed'} {removed} cbill hook "
          f"entr{'y' if removed == 1 else 'ies'} from {path}.")
    dest = _skills_dir(a) / "bill"
    target = dest / "SKILL.md"
    if target.is_file() and not dest.is_symlink() and not target.is_symlink():
        if target.read_text(encoding="utf-8") == SKILL_SRC.read_text(encoding="utf-8"):
            if not a.dry_run:
                target.unlink()
                if not any(dest.iterdir()):
                    dest.rmdir()
            print(f"{'Would remove' if a.dry_run else 'Removed'} the /bill skill at {dest}.")
        else:
            print(f"Left {dest} alone: it has been edited.")
    print(f"Your records in {store.home()} are kept. Delete that folder yourself if you want them gone.")


def cmd_doctor(a):
    ok = True

    def line(good, text):
        nonlocal ok
        ok = ok and good
        print(f"[{'ok' if good else '!!'}] {text}")

    line(sys.version_info >= (3, 9), f"Python {sys.version.split()[0]} (3.9 or later needed)")
    try:
        line(True, f"cbill {__version__}, records in {store.home()}")
    except SystemExit as e:
        line(False, str(e))
        raise SystemExit(1)
    zone, name, zone_ok = engine.tz(store.load_json("config.json", {}))
    line(zone_ok, f"Time zone: {name}")
    path = _settings_path(a)
    try:
        data = _load(path)
        found = {ev for ev, entries in (data.get("hooks") or {}).items() if isinstance(entries, list)
                 for e in entries if isinstance(e, dict) and _ours(e)}
        line({"SessionStart", "SessionEnd"} <= found, f"Hooks in {path}: {', '.join(sorted(found)) or 'none'}")
    except SystemExit as e:
        line(False, str(e))
    skill = _skills_dir(a) / "bill" / "SKILL.md"
    line(skill.exists(), f"/bill skill at {skill}")
    roots = harvest.default_roots()
    if roots:
        line(True, f"Claude Code transcripts: {', '.join(map(str, roots))}")
    else:
        print("[note] Claude Code transcripts: none found yet. That is normal before your first "
              "Claude Code session on this machine.")
    strays = store.stray_files()
    if strays:
        line(False, f"Ignored files in the records folder (sync conflict copies?): {', '.join(strays)}")
    last = store.local_dir() / ".last-harvest"
    if not last.exists():
        print("[note] Last harvest on this machine: none yet. Run `cbill harvest`, or start a session.")
    else:
        stamp = last.read_text().strip()
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            overdue = age.days >= 7
        except ValueError:
            overdue = True
        line(not overdue, f"Last harvest on this machine: {stamp}" + (" (overdue: run cbill harvest)" if overdue else ""))
    if os.name != "nt" and store.home().stat().st_mode & 0o077:
        line(False, f"{store.home()} can be read by other users; run: chmod 700 {store.home()}")
    errors = store.home() / "hook-errors.log"
    if errors.exists() and errors.stat().st_size:
        tail = errors.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1:]
        line(False, f"Hook errors logged in {errors}; last: {tail[0][:120] if tail else ''}")
    cfg = store.load_json("config.json", {})
    line(bool(cfg.get("plans")), "Plan recorded (cbill init)" if cfg.get("plans") else "No plan recorded yet: run cbill init")
    raise SystemExit(0 if ok else 1)
