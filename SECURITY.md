# Security

## Supported versions

| Version | Supported |
|---|---|
| 0.4.x | Yes |

## What cbill touches

| It touches | How |
|---|---|
| `~/.claude/projects/**/*.jsonl` | Reads, to copy usage metadata out of Claude Code's transcripts. Message text is never stored. |
| `~/.claude/settings.json` | Writes during `cbill install` and `cbill uninstall` only, to add or remove its two hooks. A dated backup is made first and other settings and hooks are left as they were. |
| The session's `CLAUDE_ENV_FILE` | Appends `export` lines at session start (session id, the Python and cbill paths, `CBILL_HOME`), so `/bill` can find cbill. |
| `~/.claude/skills/bill/` | Writes during install and uninstall (the `/bill` skill). A copy you have edited is left alone. |
| `~/.cbill/` (or `CBILL_HOME`) and `~/.cbill-local/` | Reads and writes its own records, readable by your user only (macOS and Linux; Windows uses the folder's own permissions). A `CBILL_HOME` that does not exist is refused, never created. |
| A folder you pass to `report --out` | Writes the client pack and time CSV. The review sheet, which can name other clients, is never written there. |
| The network | Never. No requests, no telemetry, no update checks. |
| Child processes | One: a background `cbill harvest`, at most once an hour, no shell. |

## Hostile input

- Transcripts are untrusted: they contain text Claude read from web pages and files. Harvest checks
  the type and range of every field, handles each line on its own, and stores no free text except a
  session name you set. The tests cover deep nesting, huge numbers, wrong types and oversized lines.
- Text in a client pack is HTML-escaped, Markdown-escaped, flattened to one line and defanged (web
  addresses and bare domains are broken up), so a pack carries no live link or markup. This is
  checked against the forms the tests know of, not every Markdown viewer.
- Files are written by creating a randomly named temporary file and renaming it into place, and
  cbill refuses to write through a symbolic link inside its records folder. On Windows there is no
  no-follow flag and folder junctions are not detected, so only the random names and the plain-file
  check apply there.
- A web page Claude reads could ask it to tag a session or add a note. The `/bill` skill says only
  the user decides billing, but cbill cannot tell who asked for a tag, note or time entry, and the
  review sheet does not show which session made one. Read the pack before you send it.
- Both hooks catch every error and exit 0, so they cannot stop a Claude Code session.
- The hooks run cbill from where it is installed. Install it somewhere only you can write.

The records are plain files: anyone who can write to the records folder can change them.

## Reporting a vulnerability

Please report security issues privately through GitHub's
[security advisory form](https://github.com/Caleb-Boddington/cbill/security/advisories/new) rather
than a public issue. Expect a first reply within seven days.
