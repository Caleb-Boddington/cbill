# Design

Every rule cbill enforces, and the reason for it. Nothing here is legal or tax advice. The findings
were read in October 2026; Claude Code changes often, so check them against its current docs.

## What it does, and where it stops

cbill tags each Claude Code session to a client, copies usage metadata out of the transcripts before
Claude Code deletes them, works out the time a person actually spent, and writes a monthly work
record per client. It is not an invoicing or accounting package.

| Step | Detail |
|---|---|
| Tag | The SessionStart hook matches the starting folder against your client folders. `/bill` overrides it, from now or for the whole session; a later correction always beats what it corrects. |
| Harvest | Reads each transcript and its subagents, counts each reply once, gives a forked session's copied history back to the original, and skips anything malformed. Writes to a local database, then publishes a copy to your records folder. |
| Time | Moments you typed, answered or queued a prompt, plus Claude's replies within 10 minutes of one. Gaps of up to 15 minutes count; each stretch gets 5 minutes for reading. All sessions are swept together, so no minute counts twice. |
| Cost | Usage is priced at Anthropic's published list prices (`cbill/prices.json`, dated) for your review only. What is charged comes from what you recorded as paid. A model is priced only if its id is in the table exactly (or with a `-YYYYMMDD`, `[...]` or `@...` suffix); a newer id is unknown and is flagged until you price it in a `prices.json` in your records folder, which overrides the bundled table. |
| Pack | Per client, per month: only that client's work, every free-text field escaped, the method printed in full. |

The one thing it adds to what Claude Code does by itself: the hooks put a short line in each session's
context saying which client the session is billed to, so a session uses a few extra tokens.

## What Claude Code records

Claude Code writes one JSONL transcript per session under `~/.claude/projects/<folder>/`, with
subagents in `<session>/subagents/` ([sessions](https://code.claude.com/docs/en/sessions)).
Anthropic says the format "is internal to Claude Code and changes between releases", so cbill reads
it defensively and lists every field it uses at the top of `cbill/harvest.py`.

These traps were found by inspecting about 1,500 real transcripts (structure only, never content),
then recounting them with a separate script, which agreed with cbill:

| Trap | Effect if ignored | cbill's rule |
|---|---|---|
| Each reply is written once per content block, and every line repeats the full usage | Summing lines over-counted by a median of about 2 times, up to 6 | One request per `message.id`, keeping the largest output count |
| Subagents live in separate files | About a quarter of the cost missed | Read `subagents/**` too |
| Forks copy history verbatim: same ids and times, new session id | The same work billed twice, or to the wrong client | A copied record belongs to the session born first |
| Subagent replies are often stored as an early streaming snapshot | Output under-counted | Flagged, and shown as "at least" |
| `orphaned` and `superseded` transcript copies | Double counting | Skipped |
| 1-hour cache writes cost more than 5-minute ones, and cache-read rates differ by model | Wrong prices | Each priced separately from a dated table ([pricing](https://platform.claude.com/docs/en/about-claude/pricing)) |
| Claude Code's own `cost-state` total restarts with each process | Resumed sessions look cheap | Used only as a cross-check where it covers the whole session |
| Web searches rarely appear in transcripts | Their cost is missed unless recorded | Said plainly on the review sheet |
| Transcripts are deleted after 30 days by default | Evidence lost before billing | Harvest at session end and hourly in the background |

**Telling a person from automation.** Most "user" records are tool results or automated turns. Real
input carries `origin.kind` or `turnOrigin` of `human`, a `queued_command` with a human origin, or an
answer to Claude's own multiple-choice question. Scheduled runs, `claude -p`, messages between agents
and task notifications carry other labels and are never counted as working time.

**Elapsed time is not working time.** First-to-last timestamps over a few weeks came to roughly four
times the figure with gaps over 15 minutes left out, which is why the method is printed on every pack.

## Decisions

### D1. Bill human time; treat Claude usage as evidence, not as the product

The default charging method is the consultant's hourly or fixed rate, with Claude tooling included in
that rate. Usage appears on the pack as evidence of the work, not as a cost line. Hours mean the same
on every plan (Pro, Max, Team, Enterprise, the API). Professional guidance on AI-assisted fees
([ABA](https://www.americanbar.org/groups/law_practice/resources/law-practice-today/2024/december-2024/the-reasonableness-of-fees-when-using-ai/))
says to bill actual time including prompting and checking, never time saved.

Four AI policies, chosen per client and dated like the rest of the terms (D8):

| Policy | What the pack says | Allowed when |
|---|---|---|
| `included` (default) | Nothing extra. Usage shown as evidence only. | Always. |
| `fixed_fee` | "AI tooling, fixed monthly charge as agreed". | Agreed in the engagement letter in advance. |
| `share` | "Share of Claude subscription paid for <month>: n% of the month's Claude Code use". | Agreed in advance, and the month is closed (D2). If you also use claude.ai chats a lot, close with `--claude-code-share 0.7` or your own estimate (a fraction from 0 to 1). |
| `at_cost` | "Claude API usage at cost, as charged by Anthropic for this client's dedicated key". | API plan, a key used for this client alone, and the amount Anthropic charged entered with `cbill api-cost`. |

No markup on AI costs. The list-price "API-equivalent" figure is never put on a pack as a cost: for
a subscriber it is a cost that was never paid, and Anthropic's docs say it "isn't relevant for billing
purposes" for Pro and Max ([costs](https://code.claude.com/docs/en/costs)). It is calculated for the
review sheet, and appears on a pack only with `--show-benchmark`, labelled a reference figure.

### D2. Shares come from what was paid, from one closed split per month

Record what you actually paid Anthropic each month with `cbill paid` (each receipt once, by
reference); without payments the plan's listed fee is used. `cbill close-month` takes the month's
split of Claude Code use between clients, personal use and untagged work, from every ledger in the
folder. A client's share is:

```
paid that month x claude_code_share x (client's use / ALL use in the closed split)
```

The split adds up to 100%, so while the month stays closed the shares cannot add up to more than was
paid, whatever is harvested later. The split is weighted by list price, so a client whose sessions used
a dearer model carries a bigger share for the same tokens. Closing before harvesting a machine that
was used leaves that machine's work out: the close lists the machines it read, and the review sheet
repeats them. Closing a month again (`--again`) replaces the split and changes every client's share,
so a pack already sent for that month no longer matches and must be reissued; cbill refuses a second
close without the flag. It also refuses `client set --from` for a closed month, so a rate change
cannot reprice it.

### D3. Tag at the start, change by hand, hold anything doubtful

Which client owns a moment of a session, in order:

1. A manual whole-session tag (`cbill tag acme --whole`) replaces everything tagged before it.
2. A manual tag from time T replaces every earlier-made tag that starts at or after T.
3. A folder rule from `clients.json`, matched against the start folder at SessionStart. The home
   folder and a drive root are refused; symlinks match either way.
4. Otherwise unassigned.

The working folder is a weak signal (it changes mid-session in about a quarter of transcripts), so
folder rules only set the starting tag. Unassigned work is held, not guessed: it never reaches a pack,
and the review sheet lists the sessions a person worked in. Overlapping work for different clients is
split equally and flagged on the review sheet.

### D4. Human time comes from human input, with a stated method

- An activity point is a moment a person acted: a typed prompt, a prompt typed while Claude was busy,
  or an answer to a question Claude asked. Plus each main-thread Claude reply within the unattended
  limit (10 minutes) of one.
- Not activity: tool results, injected messages, interrupt markers, scheduled runs, `claude -p`,
  messages from other sessions or agents, and anything inside a subagent.
- Points closer than the idle gap (15 minutes) join into a block; each block ends with a reading
  allowance (5 minutes).
- A session segment with no human activity is unattended: usage recorded, human time zero.
- Every block from every session, and every hand-entered stretch (`cbill add-time`), goes through one
  sweep, so a minute is never counted twice for the same client.
- Each day's total is rounded to the client's increment (default 6 minutes).

### D5. Count tokens correctly

- Read the main file and `<session>/subagents/**`.
- Deduplicate on `message.id` (falling back to `requestId`), keeping the largest `output_tokens`. A
  reply with neither is skipped and counted on the review sheet.
- Skip `*.orphaned-*` and `*.superseded-*` copies and `<synthetic>` records.
- Forks copy history verbatim. A record seen in several sessions belongs to the one born first, or to
  the non-fork when the SessionStart hook saw the fork start.
- Price 5-minute and 1-hour cache writes separately, each model's own cache-read rate, and fast mode.

### D6. Metadata only, per client, nothing that leaks

The ledger stores times, token counts, model, session id and the start folder. Harvest reads the first
few characters of a user message only to recognise injected text and interrupt markers, and stores
none of it. A pack contains its client's work only: a summary belongs to a session and a client, so a
session split between two clients never shows one client's summary to the other. The SessionStart
hook names only this session's client.

### D7. Check the plan at setup

`cbill init` asks for the plan. On a Free, Pro or Max plan it prints a pointer to Anthropic's consumer
terms (the UK edition, section 11, says non-commercial use only; other regions may differ:
https://www.anthropic.com/legal/consumer-terms), notes that Team, Enterprise and the API come under
the commercial terms, and records that the note was shown. It does not refuse to run, and it is not
a view on whether your use is allowed.

### D8. Terms are dated

Rates, fees, AI policy and rounding apply from a month (`--from`), so changing a rate in November
cannot reprice September. Consent, the client's name and folder rules are facts, not terms.

### D9. Each machine writes its own files

Each machine writes only `events-<machine>.jsonl` and `ledger-<machine>.sqlite`, so a shared folder
never has two machines writing one file. Harvest runs at SessionEnd, and SessionStart starts a full
harvest in the background at most once an hour per machine. SessionEnd does not fire on a crash or a
closed window, which is why. Raising `cleanupPeriodDays` is still advised.

## Holes accepted for now

| Hole | Why accepted |
|---|---|
| claude.ai web, desktop and phone chats leave no usage record | No supported source. Add time by hand; use `claude_code_share` for shares. |
| Web searches are rarely in transcripts | Priced only where a transcript records them. Said on the review sheet. |
| Subagent output is often stored early | Flagged "at least" on the pack. |
| The transcript format is internal | Every field read is listed in `harvest.py`; tests pin each trap. |
| Time outside Claude, and permission clicks, are invisible | Manual entries, shown separately. |
| `config.json` and `clients.json` are last writer wins | On a shared folder, change them from one machine at a time. |
| The records are plain files | Anyone who can write to the records folder can change them. Keep it private; keep your own invoices. |

## Money and plans, for context

For a UK sole trader, a subscription you buy and use is not a disbursement, so recharging part of it
is part of your own charge ([HMRC](https://www.gov.uk/guidance/vat-costs-or-disbursements-passed-to-customers));
keep records at least five years after the 31 January filing deadline
([HMRC](https://www.gov.uk/self-employed-records/how-long-to-keep-your-records)). A consultant handling
a client's personal data is usually that client's processor under UK GDPR
([ICO](https://ico.org.uk/for-organisations/uk-gdpr-guidance-and-resources/controllers-and-processors/controllers-and-processors/what-are-controllers-and-processors/)),
which is why the ledger holds metadata only.

## Similar tools

[ccusage](https://github.com/ccusage/ccusage) and
[Claude-Code-Usage-Monitor](https://github.com/Maciek-roboblog/Claude-Code-Usage-Monitor) report usage
per project, without clients. [WakaTime](https://wakatime.com/claude-code-time-tracking) and
[Timing](https://timingapp.com/claude-code-time-tracking) track time, without cost. Several newer
small tools join the two, for example [hourslip](https://github.com/ChuKhaLi/hourslip),
[c2invoice](https://github.com/RobSpct/c2invoice) and [cctimesheet](https://github.com/pdenya/cctimesheet).
cbill's difference is accuracy of the count and what it refuses to do: bill list prices as costs,
guess a client, or let one close of a month hand out more than was paid.
