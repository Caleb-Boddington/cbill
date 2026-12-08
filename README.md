# cbill

Per-client time and usage records for work done with Claude Code.

If you bill clients for work you do in Claude Code, the evidence is hard to get at. Claude Code
deletes its transcripts after 30 days, adding up its usage lines roughly doubles the real figure
(each reply is written once per content block), and the dollar amount it shows is a list price,
not what a subscriber paid. cbill copies the usage out of the transcripts, works out your time from
when you actually typed or answered, and writes a monthly pack per client. Read the
[example pack](docs/examples/client-pack.md) first: that is what your client gets. It is for
freelancers and consultants who work mostly inside Claude Code and bill by the hour.

## What you get

- A client pack per month (Markdown, plus a CSV of days): time by day, sessions with your summaries,
  Claude usage as evidence, and the method printed in full. It names no other client.
- A review sheet for you only (unassigned sessions, shared time, unpriced models, known gaps), and
  optional AI charges per client, none by default: see [docs/design.md](docs/design.md).

## Install

Needs Claude Code and Python 3.9 or later.

1. Install the command (if `pipx` is missing, run `python3 -m pip install --user pipx` first):
   ```
   pipx install https://github.com/Caleb-Boddington/cbill/archive/refs/tags/v0.4.1.tar.gz
   ```
2. Add the hooks and the `/bill` skill to Claude Code (it backs up your settings first):
   ```
   cbill install
   ```
3. Record your plan, currency and time zone (the fee is what the plan lists):
   ```
   cbill init --plan max5 --fee 90 --currency GBP --timezone Europe/London --consultant "Your Name"
   ```
   The plan counts from this month. To bill earlier months on it, add `--from` with the first
   month you were on it, for example `--from 2026-09`. When your plan changes, run `cbill init`
   again with the new plan and `--from` the month it changed.
4. Add a client, with the date they agreed to AI use on their work:
   ```
   cbill client add acme --name "Acme Ltd" --rate 60 --folder ~/work/acme --consent-date 2026-10-01 --consent-ref "engagement letter"
   ```
5. Start a new Claude Code session and run `cbill doctor`; every line should say `[ok]` or `[note]`.

To remove it, run `cbill uninstall` before `pipx uninstall cbill` (settings backups are kept).
Windows needs Git Bash, which Claude Code uses. Every command has `--help`.

## Use

In Claude Code, `/bill acme` bills the session to Acme from now on (`--whole` for all of it),
`/bill status` shows today's time, and `cbill note` adds a one-line summary for the pack. A session
started in a client's folder is tagged by the hook.

`cbill tag` does the same from a terminal, for any session. A session from before you installed
cbill, or from a machine without the hooks, comes out unassigned, and the review sheet lists its id:

```
cbill tag acme --session <id> --whole                  # the whole session
cbill tag acme --session <id> --at "2026-10-05 14:00"  # from that time on, in your time zone
cbill tag acme --session <id> --whole --project site   # with an optional project name
```

A newer tag replaces older ones for the time it covers, so tagging again corrects a mistake.
For a normal month:

```
cbill harvest                       # on every machine you use Claude Code on
cbill report acme --month 2026-10   # draft pack, time CSV and your review sheet
```

`cbill report acme --month 2026-10` writes three files to `~/.cbill/reports` (or to the
`reports` folder inside `CBILL_HOME`, if you set it):

- `acme-2026-10-pack-DRAFT.md`, the client pack
- `acme-2026-10-time.csv`, time by day
- `acme-2026-10-REVIEW-consultant-only.md`, your review sheet

`--out <folder>` puts the pack and the CSV there instead; the review sheet, which can name other
clients, always stays in `~/.cbill/reports`.
Fix what the review sheet lists, read the pack, and send it yourself.
For a client who pays a share of your subscription, first run `cbill paid 2026-10 90 --ref <receipt>`
and `cbill close-month 2026-10`; closing again needs `--again`, changes shares and means reissuing.

## What it touches
It reads `~/.claude/projects`, edits `~/.claude/settings.json` (to add two hooks, after a backup),
and keeps its own records in `~/.cbill`. It stores timestamps, token counts, model names, session ids,
folders and your own tags and summaries, never prompts or replies. No network access. The hooks add
a short line to each session saying which client it bills to, so a session uses a few extra tokens.
Details: [SECURITY.md](SECURITY.md).

## Known limitations

- claude.ai chats (web, desktop, phone) leave no usage record. Add that time with `/bill time`.
- Claude Code's transcript format is internal and changes between releases; cbill was last checked
  against version 2.1.296. Web searches and some background-agent output are recorded incompletely.
  Windows and macOS are less tested than Linux, and only one person has used it so far.
- Working time is a stated method, not a measurement. Packs use DD/MM/YYYY dates; the CSV uses ISO dates.
  Prices are dated list prices in `cbill/prices.json`, and share billing splits a month by them.
- On a Free, Pro or Max plan, read Anthropic's [consumer terms](https://www.anthropic.com/legal/consumer-terms)
  before billing client work: the UK edition says non-commercial use only; other regions may differ.

## Licence
MIT. See [LICENSE.md](LICENSE.md).
