"""Tests on synthetic transcripts. Each one pins a trap from docs/design.md or an unsafe input.

Run from anywhere:  python3 tests/test_cbill.py
"""

import ast
import contextlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cbill import cli, engine, harvest, hooks, report, store  # noqa: E402

SONNET = "claude-sonnet-5-5"


def usage(inp=100, out=50):
    return {"input_tokens": inp, "output_tokens": out, "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0}}


def asst(sid, ts, mid, out=50, model=SONNET, stop="end_turn", **kw):
    rec = {"type": "assistant", "sessionId": sid, "timestamp": ts, "uuid": f"u-{mid}-{ts}",
           "requestId": "req" + str(mid),
           "message": {"id": mid, "model": model, "usage": usage(out=out), "stop_reason": stop,
                       "content": [{"type": "text", "text": "x"}]}}
    rec.update(kw)
    return rec


def human(sid, ts, text="do the thing", uuid=None):
    return {"type": "user", "sessionId": sid, "timestamp": ts, "uuid": uuid or f"p-{sid}-{ts}",
            "origin": {"kind": "human"}, "turnOrigin": "human", "promptSource": "typed",
            "message": {"role": "user", "content": text}}


def quiet(fn, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


def run(*argv):
    """Run a cbill command; return its exit code (0 when it does not exit)."""
    try:
        quiet(cli.main, list(argv))
        return 0
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 1


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "projects"
        self.proj = self.root / "-work-acme"
        self.proj.mkdir(parents=True)
        os.environ["CBILL_HOME"] = str(self.tmp / "cbill")
        (self.tmp / "cbill").mkdir()
        os.environ["CBILL_LOCAL"] = str(self.tmp / "local")
        os.environ["CBILL_MACHINE"] = "testbox"
        os.environ["CBILL_NO_BACKGROUND"] = "1"
        os.environ.pop("CBILL_SESSION_ID", None)
        os.environ.pop("CLAUDE_ENV_FILE", None)
        self._month = cli._this_month
        cli._this_month = lambda: "2026-12"  # tests bill October 2026 as a finished month

    def tearDown(self):
        cli._this_month = self._month
        shutil.rmtree(self.tmp)

    def write(self, sid, records, sub=None, name=None):
        if sub:
            d = self.proj / sid / "subagents"
            d.mkdir(parents=True, exist_ok=True)
            path = d / f"agent-{sub}.jsonl"
        else:
            path = self.proj / (name or f"{sid}.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")
        return path

    def harvest(self):
        return harvest.harvest(roots=[self.root])

    def requests(self):
        return engine.load()[0]

    def tag(self, sid, client, at=None):
        store.append_event("tag", {"session_id": sid, "client": client, "project": None,
                                   "source": "manual", "from_ts": at})

    def secs(self, client, month="2026-10"):
        config = store.load_json("config.json", {})
        model = engine.build(config, store.read_events())
        zone, _, _ = engine.tz(config)
        c, m, _, overlaps = engine.client_time(model, client, month, zone)
        return sum(c.values()) + sum(m.values()), overlaps

    def setup_billing(self, consent=True, policy="included"):
        run("init", "--plan", "max20", "--fee", "180", "--from", "2026-01", "--consultant", "Test Ltd",
            "--currency", "GBP", "--timezone", "Europe/London", "--not-vat-registered")
        args = ["client", "add", "acme", "--name", "Acme Ltd", "--rate", "60", "--rounding-min", "1",
                "--ai-policy", policy, "--folder", str(self.tmp / "work" / "acme")]
        if consent:
            args += ["--consent-date", "2026-10-01", "--consent-ref", "engagement letter"]
        self.assertEqual(run(*args), 0)
        self.assertEqual(run("client", "add", "beta", "--name", "Beta plc", "--rate", "80", "--rounding-min", "1",
                             "--ai-policy", policy, "--consent-date", "2026-10-01"), 0)

    def one_session(self, sid, client, day="05", mid=None):
        self.write(sid, [human(sid, f"2026-10-{day}T09:00:00.000Z"),
                         asst(sid, f"2026-10-{day}T09:05:00.000Z", mid or sid + "1")])
        if client:
            self.tag(sid, client)


class Harvest(Base):
    def test_streamed_lines_counted_once_with_final_output(self):
        s = "s1"
        self.write(s, [human(s, "2026-10-05T09:00:00.000Z"),
                       asst(s, "2026-10-05T09:00:05.000Z", "m1", out=16, stop=None),
                       asst(s, "2026-10-05T09:00:06.000Z", "m1", out=16, stop=None),
                       asst(s, "2026-10-05T09:00:07.000Z", "m1", out=343)])
        self.harvest()
        reqs = self.requests()
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]["output"], 343)
        self.assertEqual(reqs[0]["partial"], 0, "one finished copy means the count is final")

    def test_subagent_snapshot_flagged_partial(self):
        self.write("s", [asst("s", "2026-10-05T09:00:00.000Z", "m1")])
        self.write("s", [asst("s", "2026-10-05T09:01:00.000Z", "sub1", out=8, stop=None, agentId="a1")], sub="a1")
        self.harvest()
        part = {r["msg_key"]: r["partial"] for r in self.requests()}
        self.assertEqual(part, {"m1": 0, "sub1": 1})

    def test_subagents_included_copies_and_synthetic_excluded(self):
        s = "s2"
        self.write(s, [asst(s, "2026-10-05T09:00:00.000Z", "m1"),
                       asst(s, "2026-10-05T09:00:01.000Z", "err", model="<synthetic>")])
        self.write(s, [asst(s, "2026-10-05T09:01:00.000Z", "sub1", agentId="a1")], sub="a1")
        self.write(s, [asst(s, "2026-10-05T09:00:00.000Z", "ghost")], name=f"{s}.orphaned-123-x.jsonl")
        self.harvest()
        self.assertEqual(sorted(r["msg_key"] for r in self.requests()), ["m1", "sub1"])

    def test_reply_without_id_is_skipped_not_tripled(self):
        recs = []
        for i in range(3):
            r = asst("s", f"2026-10-05T09:00:0{i}.000Z", None)
            r.pop("requestId")
            recs.append(r)
        self.write("s", recs)
        self.harvest()
        reqs, _, _, warnings = engine.load()
        self.assertEqual(reqs, [])
        self.assertEqual(warnings.get("reply_without_id"), 3)

    def test_fork_copies_belong_to_the_original(self):
        # As observed 13/10/2026: the fork repeats the original's records verbatim (same uuid, time
        # and message id) after a later record of its own.
        orig = [human("orig", "2026-10-05T09:00:00.000Z", uuid="p1"), asst("orig", "2026-10-05T09:01:00.000Z", "m1")]
        fork = [{"type": "queue-operation", "sessionId": "fork", "timestamp": "2026-10-05T09:30:00.000Z"},
                human("fork", "2026-10-05T09:00:00.000Z", uuid="p1"), asst("fork", "2026-10-05T09:01:00.000Z", "m1"),
                human("fork", "2026-10-05T09:31:00.000Z", uuid="p2"), asst("fork", "2026-10-05T09:32:00.000Z", "m2")]
        # Name the fork so it sorts first: ownership must not depend on file order.
        self.write("a-fork", [dict(r, sessionId="a-fork") for r in fork])
        self.write("orig", orig)
        self.harvest()
        owner = {r["msg_key"]: r["session_id"] for r in self.requests()}
        self.assertEqual(owner, {"m1": "orig", "m2": "a-fork"})
        self.tag("orig", "acme")
        self.tag("a-fork", "beta")
        self.assertEqual(self.secs("acme")[0], 6 * 60)
        self.assertEqual(self.secs("beta")[0], 6 * 60)

    def test_harvest_is_repeatable(self):
        self.write("s", [asst("s", "2026-10-05T09:00:00.000Z", "m1")])
        self.harvest()
        self.harvest()
        harvest.harvest(roots=[self.root], force=True)
        self.assertEqual(len(self.requests()), 1)

    def test_who_typed(self):
        tool = {"type": "user", "toolUseResult": {}, "message": {"content": [{"type": "tool_result", "content": "x"}]}}
        sdk = {"type": "user", "turnOrigin": "sdk", "promptSource": "sdk", "message": {"content": "job"}}
        note = {"type": "user", "origin": {"kind": "task-notification"}, "turnOrigin": "task_notification",
                "message": {"content": "<task-notification>"}}
        legacy = {"type": "user", "message": {"content": "please fix it"}}
        legacy_cmd = {"type": "user", "message": {"content": "<command-name>/bill</command-name>"}}
        legacy_inj = {"type": "user", "message": {"content": "<local-command-stdout>"}}
        interrupted = {"type": "user", "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}}
        meta = {"type": "user", "isMeta": True, "message": {"content": "x"}}
        phone = {"type": "user", "origin": {"kind": "human"}, "turnOrigin": "human", "promptSource": "sdk",
                 "message": {"content": "from my phone"}}
        queued = {"type": "attachment", "attachment": {"type": "queued_command", "origin": {"kind": "human"}}}
        queued_peer = {"type": "attachment", "attachment": {"type": "queued_command", "origin": {"kind": "peer"}}}
        f = harvest.human_prompt
        for rec in (tool, sdk, note, meta, legacy_inj, interrupted, queued_peer):
            self.assertIsNone(f(rec, False), rec)
        self.assertEqual(f(legacy, False), "inferred")
        self.assertEqual(f(legacy_cmd, False), "inferred")
        self.assertEqual(f(phone, False), "marked")
        self.assertEqual(f(queued, False), "queued")
        self.assertEqual(f(human("s", "t"), False), "marked")
        self.assertIsNone(f(human("s", "t"), True), "a subagent's prompt is never a person")

    def test_answering_a_question_is_a_person(self):
        ask = asst("s", "2026-10-05T09:00:00.000Z", "m1")
        ask["message"]["content"] = [{"type": "tool_use", "id": "tu1", "name": "AskUserQuestion", "input": {}}]
        other = asst("s", "2026-10-05T09:01:00.000Z", "m2")
        other["message"]["content"] = [{"type": "tool_use", "id": "tu2", "name": "Bash", "input": {}}]
        res = lambda tid, ts: {"type": "user", "timestamp": ts, "uuid": "r" + tid, "toolUseResult": {},
                               "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": "x"}]}}
        self.write("s", [ask, res("tu1", "2026-10-05T09:20:00.000Z"), other, res("tu2", "2026-10-05T09:21:00.000Z")])
        self.harvest()
        self.assertEqual([(p[1], p[2]) for p in engine.load()[1]], [("2026-10-05T09:20:00.000Z", "answered")])

    def test_cost_state_since_is_kept(self):
        self.write("s", [asst("s", "2026-10-05T09:00:00.000Z", "m1"),
                         {"type": "cost-state", "totalCostUSD": 1.5, "startTime": 1791190800000}])
        self.harvest()
        s = engine.load()[2]["s"]
        self.assertEqual(s["cost_state_usd"], 1.5)
        self.assertTrue(s["cost_state_since"].startswith("2026-"))


class Time(Base):
    def test_blocks_gaps_and_reading_allowance(self):
        s = "s"
        self.write(s, [human(s, "2026-10-05T09:00:00.000Z"), asst(s, "2026-10-05T09:01:00.000Z", "a"),
                       human(s, "2026-10-05T09:10:00.000Z"), asst(s, "2026-10-05T09:12:00.000Z", "b"),
                       human(s, "2026-10-05T11:00:00.000Z"), asst(s, "2026-10-05T11:02:00.000Z", "c")])
        self.harvest()
        self.tag(s, "acme")
        # 09:00-09:12 + 5 min reading = 17 min; 11:00-11:02 + 5 = 7 min.
        self.assertEqual(self.secs("acme")[0], 24 * 60)

    def test_unattended_work_is_usage_not_time(self):
        s = "cron"
        self.write(s, [asst(s, "2026-10-05T03:00:00.000Z", "a"), asst(s, "2026-10-05T03:20:00.000Z", "b")])
        self.harvest()
        self.tag(s, "acme")
        self.assertEqual(self.secs("acme")[0], 0)
        self.assertEqual(sum(1 for r in engine.build({}, store.read_events())["requests"] if r["client"] == "acme"), 2)

    def test_long_autonomous_run_stops_counting(self):
        s = "s"
        recs = [human(s, "2026-10-05T09:00:00.000Z")]
        recs += [asst(s, f"2026-10-05T{9 + m // 60:02d}:{m % 60:02d}:00.000Z", f"r{m}") for m in range(5, 120, 5)]
        self.write(s, recs)
        self.harvest()
        self.tag(s, "acme")
        # Replies up to 09:10 count (10-minute unattended limit), then 5 min reading.
        self.assertEqual(self.secs("acme")[0], 15 * 60)

    def test_parallel_sessions_same_client_count_once(self):
        for s in ("p1", "p2"):
            self.write(s, [human(s, "2026-10-05T09:00:00.000Z"), asst(s, "2026-10-05T09:10:00.000Z", s + "a")])
            self.tag(s, "acme")
        self.harvest()
        total, overlaps = self.secs("acme")
        self.assertEqual(total, 15 * 60)
        self.assertEqual(overlaps, [])

    def test_parallel_sessions_different_clients_share_and_flag(self):
        for s, c in (("p1", "acme"), ("p2", "beta")):
            self.write(s, [human(s, "2026-10-05T09:00:00.000Z"), asst(s, "2026-10-05T09:10:00.000Z", s + "a")])
            self.tag(s, c)
        self.harvest()
        total, overlaps = self.secs("acme")
        self.assertEqual(total, 7.5 * 60)
        self.assertTrue(overlaps)

    def test_retag_mid_session_and_correction_wins(self):
        s = "s"
        self.write(s, [human(s, "2026-10-05T09:00:00.000Z"), asst(s, "2026-10-05T09:05:00.000Z", "a"),
                       human(s, "2026-10-05T10:00:00.000Z"), asst(s, "2026-10-05T10:05:00.000Z", "b")])
        self.harvest()
        self.tag(s, "acme")
        self.tag(s, "beta", at="2026-10-05T09:30:00.000Z")
        self.assertEqual(self.secs("acme")[0], 10 * 60)
        self.assertEqual(self.secs("beta")[0], 10 * 60)
        # A later correction "acme from 08:00" replaces the beta change it covers.
        self.tag(s, "acme", at="2026-10-05T08:00:00.000Z")
        self.assertEqual(self.secs("acme")[0], 20 * 60)
        self.assertEqual(self.secs("beta")[0], 0)

    def test_whole_session_retag_overrides_rule(self):
        self.one_session("s", None)
        self.harvest()
        store.append_event("tag", {"session_id": "s", "client": "acme", "project": None, "source": "rule", "from_ts": None})
        self.tag("s", "beta")
        self.assertEqual(self.secs("acme")[0], 0)
        self.assertEqual(self.secs("beta")[0], 10 * 60)

    def test_manual_time_overlapping_claude_counts_once(self):
        self.setup_billing()
        self.one_session("s", "acme")
        self.harvest()
        for _ in range(2):  # the same call entered twice
            run("add-time", "acme", "--start", "2026-10-05T09:00:00Z", "--end", "2026-10-05T09:15:00Z", "--note", "call")
        self.assertEqual(self.secs("acme")[0], 15 * 60)

    def test_local_midnight_split(self):
        s = "late"
        self.write(s, [human(s, "2026-10-04T22:50:00.000Z"), asst(s, "2026-10-04T23:00:00.000Z", "a")])
        self.harvest()
        self.tag(s, "acme")
        zone, name, ok = engine.tz({})
        if not ok:
            self.skipTest("no time zone data")
        model = engine.build({}, store.read_events())
        c, _, _, _ = engine.client_time(model, "acme", "2026-10", zone)
        # 23:50 BST to 00:05 BST (reply at 00:00 plus 5 min reading), cut at local midnight.
        self.assertEqual({d.day: v for d, v in c.items()}, {4: 600, 5: 300})


class Money(Base):
    def share_total(self):
        total = 0
        for c in ("acme", "beta"):
            res = report.compute(c, "2026-10")
            total += sum(v for label, v in res["lines"] if label.startswith("Share"))
        return total

    def test_shares_need_a_closed_month_and_never_exceed_what_was_paid(self):
        self.setup_billing(policy="share")
        for s, c in (("a", "acme"), ("b", "beta"), ("me", "personal"), ("x", None)):
            self.one_session(s, c)
        self.harvest()
        self.assertTrue(any("not closed" in p for p in report.compute("acme", "2026-10")["problems"]))
        run("close-month", "2026-10")
        self.assertAlmostEqual(self.share_total(), 180 * 2 / 4)
        # Late usage harvested after closing does not inflate shares beyond what was paid.
        self.one_session("late", "acme", day="06")
        self.harvest()
        self.assertLessEqual(self.share_total(), 180)

    def test_recorded_payments_replace_the_listed_fee(self):
        self.setup_billing(policy="share")
        self.one_session("a", "acme")
        self.harvest()
        run("paid", "2026-10", "90", "--ref", "R1")
        run("paid", "2026-10", "30", "--ref", "R2")
        self.assertNotEqual(run("paid", "2026-10", "30", "--ref", "R2"), 0, "duplicate ref refused")
        run("close-month", "2026-10")
        self.assertAlmostEqual(self.share_total(), 120)

    def test_at_cost_refused_on_a_subscription_and_needs_the_real_bill_on_api(self):
        self.setup_billing(policy="at_cost")
        self.one_session("a", "acme")
        self.harvest()
        self.assertTrue(any("at_cost" in p for p in report.compute("acme", "2026-10")["problems"]))
        run("init", "--plan", "api", "--from", "2026-10")
        run("client", "set", "acme", "--dedicated-api-key", "yes", "--from", "2026-10")
        self.assertTrue(any("api-cost" in p for p in report.compute("acme", "2026-10")["problems"]))
        run("api-cost", "acme", "2026-10", "12.34", "--source", "Console cost report")
        res = report.compute("acme", "2026-10")
        self.assertEqual(res["problems"], [])
        self.assertIn(12.34, [v for _, v in res["lines"]])

    def test_rate_change_does_not_reprice_earlier_months(self):
        self.setup_billing()
        self.one_session("a", "acme")
        self.harvest()
        before = report.compute("acme", "2026-10")["lines"]
        run("client", "set", "acme", "--rate", "999", "--from", "2026-11")
        self.assertEqual(report.compute("acme", "2026-10")["lines"], before)

    def test_pack_shows_no_other_client_no_chat_text_and_no_benchmark_charge(self):
        self.setup_billing()
        self.one_session("a", "acme")
        self.one_session("b", "beta")
        self.harvest()
        pack = report.client_pack(report.compute("acme", "2026-10"))
        self.assertNotIn("beta", pack.lower())
        self.assertNotIn("do the thing", pack)
        self.assertIn("evidence of work, not a charge", pack)
        self.assertIn("not VAT-registered", pack)
        self.assertIn("not an invoice", pack)

    def test_summary_stays_with_its_client(self):
        self.setup_billing()
        s = "split"
        self.write(s, [human(s, "2026-10-05T09:00:00.000Z"), asst(s, "2026-10-05T09:05:00.000Z", "a"),
                       human(s, "2026-10-05T11:00:00.000Z"), asst(s, "2026-10-05T11:05:00.000Z", "b")])
        self.harvest()
        self.tag(s, "acme")
        self.tag(s, "beta", at="2026-10-05T10:00:00.000Z")
        run("note", "--session", s, "--client", "beta", "Beta secret project work")
        self.assertNotIn("Beta secret", report.client_pack(report.compute("acme", "2026-10")))
        self.assertIn("Beta secret", report.client_pack(report.compute("beta", "2026-10")))


class EventLog(Base):
    def test_torn_last_line_does_not_stop_anything(self):
        store.append_event("note", {"session_id": "s", "client": "x", "text": "one"})
        with open(store.events_path(), "a") as f:
            f.write('{"seq": 2, "half')
        store.append_event("note", {"session_id": "s", "client": "x", "text": "two"})
        self.assertEqual(len(store.read_events("note")), 2)

class Hooks(Base):
    def test_folder_rule_matches_whole_folders_only(self):
        clients = {"acme": {"folders": ["/work/acme"]}, "acme2": {"folders": ["/work/acme/deep"]}}
        self.assertEqual(hooks.match_client("/work/acme", clients), "acme")
        self.assertEqual(hooks.match_client("/work/acme/src", clients), "acme")
        self.assertEqual(hooks.match_client("/work/acme/deep/x", clients), "acme2")
        self.assertIsNone(hooks.match_client("/work/acme-other", clients))

    def test_folder_rule_follows_symlinks(self):
        real = self.tmp / "real"
        real.mkdir()
        link = self.tmp / "link"
        try:
            link.symlink_to(real, target_is_directory=True)
        except OSError:
            self.skipTest("this system does not allow symlinks here")
        self.assertEqual(hooks.match_client(str(link / "x"), {"acme": {"folders": [str(real)]}}), "acme")
        self.assertEqual(hooks.match_client(str(real / "x"), {"acme": {"folders": [str(link)]}}), "acme")

    def test_relative_and_home_folders_are_made_safe(self):
        run("init", "--plan", "api", "--from", "2026-10", "--currency", "GBP", "--timezone", "Europe/London")
        self.assertNotEqual(run("client", "add", "acme", "--folder", str(Path.home())), 0)
        cwd = os.getcwd()
        try:
            os.chdir(self.tmp)
            self.assertEqual(run("client", "add", "acme", "--folder", "."), 0)
        finally:
            os.chdir(cwd)
        self.assertEqual(store.load_json("clients.json", {})["clients"]["acme"]["folders"], [str(self.tmp.resolve())])

    def test_session_start_tags_once_and_names_no_other_client(self):
        self.setup_billing()
        out = hooks.session_start({"session_id": "s", "cwd": str(self.tmp / "work" / "acme" / "src"), "source": "startup"})
        hooks.session_start({"session_id": "s", "cwd": "/elsewhere", "source": "resume"})
        tags = store.read_events("tag")
        self.assertEqual([t["data"]["client"] for t in tags], ["acme"])
        out2 = hooks.session_start({"session_id": "other", "cwd": "/elsewhere", "source": "startup"})
        self.assertNotIn("acme", json.dumps(out2))
        self.assertNotIn("beta", json.dumps(out))


class Security(Base):
    """Hostile input and unsafe files."""

    def hostile_lines(self):
        deep = "[" * 100000 + "]" * 100000
        ok = asst("s", "2026-10-05T09:00:00.000Z", "good")
        bad = [
            deep,
            json.dumps(asst("s", "2026-10-05T09:00:01.000Z", "inf")).replace('"input_tokens": 100', '"input_tokens": 1e999'),
            json.dumps(asst("s", "2026-10-05T09:00:02.000Z", "huge")).replace('"input_tokens": 100', '"input_tokens": 99999999999999999999999999'),
            json.dumps({"type": "assistant", "timestamp": "2026-10-05T09:00:03.000Z", "message": "a string"}),
            json.dumps({"type": "assistant", "timestamp": "2026-10-05T09:00:04.000Z",
                        "message": {"id": "x", "model": SONNET, "usage": [1, 2]}}),
            json.dumps({"type": "attachment", "timestamp": "2026-10-05T09:00:05.000Z", "attachment": "a string"}),
            json.dumps({"type": "assistant", "timestamp": "2026-10-05T09:00:06.000Z",
                        "message": {"id": {"an": "object"}, "model": SONNET}}),
            json.dumps(asst("s", "not-a-date", "badts")),
            json.dumps({"type": "user", "timestamp": "2026-10-05T09:00:07.000Z", "message": {"content": [{"type": "text", "text": 5}]}}),
            json.dumps(ok),
        ]
        return bad

    def test_hostile_transcript_lines_are_skipped_and_good_data_kept(self):
        path = self.proj / "s.jsonl"
        path.write_text("\n".join(self.hostile_lines()) + "\n")
        self.write("other", [asst("other", "2026-10-05T10:00:00.000Z", "other1")])
        stats = self.harvest()
        self.assertEqual(stats["failed"], 0)
        keys = {r["msg_key"] for r in self.requests()}
        self.assertIn("good", keys)
        self.assertIn("other1", keys)
        self.assertNotIn("badts", keys)
        for r in self.requests():
            self.assertLessEqual(r["input"], harvest.MAX_TOKENS)
        self.setup_billing()
        self.tag("s", "acme")
        self.assertEqual(run("report", "acme", "--month", "2026-10"), 0)
        self.assertEqual(run("status"), 0)

    EXTREME_TIMES = ("0001-01-01T00:30:00+01:00", "9999-12-31T23:59:59.000Z")

    def assert_reports_run(self):
        self.assertEqual(run("report", "acme", "--month", "2026-10"), 0)
        self.assertEqual(run("status"), 0)
        self.assertEqual(run("close-month", "2026-10"), 0)

    def test_extreme_times_in_a_transcript_are_skipped(self):
        self.setup_billing()
        self.one_session("a", "acme")
        for i, ts in enumerate(self.EXTREME_TIMES + ("2026-10-05T11:00:00",)):
            sid = f"x{i}"
            self.write(sid, [human(sid, ts), asst(sid, ts, f"far{i}"),
                             asst(sid, "2026-10-05T12:00:00.000Z", f"near{i}")])
            self.tag(sid, "acme")
        self.assertEqual(self.harvest()["failed"], 0)
        requests, prompts, _, warnings = engine.load()
        keys = {r["msg_key"] for r in requests}
        self.assertEqual(keys, {"a1", "near0", "near1", "near2"})
        self.assertEqual([p[0] for p in prompts], ["a"])
        self.assertEqual(warnings.get("bad_timestamp"), 6)
        self.assert_reports_run()

    def test_extreme_times_in_another_machines_ledger_are_skipped(self):
        self.setup_billing()
        self.one_session("a", "acme")
        self.harvest()
        peer = sqlite3.connect(store.home() / "ledger-otherbox.sqlite")
        peer.executescript(store.SCHEMA)
        for i, ts in enumerate(self.EXTREME_TIMES):
            peer.execute("INSERT INTO requests (msg_key, session_id, ts, model) VALUES (?, ?, ?, ?)",
                         (f"far{i}", "a", ts, SONNET))
            peer.execute("INSERT INTO prompts (uuid, session_id, ts, how) VALUES (?, ?, ?, ?)",
                         (f"p{i}", "a", ts, "typed"))
        peer.commit()
        peer.close()
        requests, prompts, _, warnings = engine.load()
        self.assertEqual({r["msg_key"] for r in requests}, {"a1"})
        self.assertEqual(len(prompts), 1)
        self.assertEqual(warnings.get("bad_timestamp"), 4)
        self.assert_reports_run()

    def test_extreme_times_typed_into_commands_are_refused(self):
        self.setup_billing()
        self.one_session("a", "acme")
        self.harvest()
        good = "2026-10-05 10:00"
        typed = ("0001-01-01 00:10", "9999-12-31 23:30", "0001-01-01T00:30:00+01:00",
                 "9999-12-31T23:59:59Z")
        with contextlib.redirect_stderr(io.StringIO()):
            for bad in typed:
                self.assertNotEqual(run("add-time", "acme", "--start", bad, "--end", good), 0, bad)
                self.assertNotEqual(run("add-time", "acme", "--start", good, "--end", bad), 0, bad)
                self.assertNotEqual(run("tag", "beta", "--session", "a", "--at", bad), 0, bad)
            for bad in ("0001-01-01", "9999-12-31"):
                self.assertNotEqual(run("client", "set", "acme", "--consent-date", bad), 0, bad)
            for bad in ("0001-01", "9999-12"):
                self.assertNotEqual(run("report", "acme", "--month", bad), 0, bad)
                self.assertNotEqual(run("client", "set", "acme", "--from", bad, "--rate", "70"), 0, bad)
                self.assertNotEqual(run("paid", bad, "90", "--ref", "far-" + bad), 0, bad)
                self.assertNotEqual(run("close-month", bad), 0, bad)
                self.assertNotEqual(run("init", "--plan", "max20", "--from", bad), 0, bad)
        self.assertEqual(store.read_events("manual_time"), [])
        self.assertEqual([e["data"]["client"] for e in store.read_events("tag")], ["acme"])
        consent = store.load_json("clients.json", {})["clients"]["acme"]["ai_consent"]["date"]
        self.assertEqual(consent, "2026-10-01")
        self.assertEqual(run("add-time", "acme", "--start", good, "--end", "2026-10-05 10:30"), 0)
        self.assert_reports_run()

    def test_extreme_times_in_another_machines_event_file_are_skipped(self):
        self.setup_billing()
        self.one_session("a", "acme")
        self.harvest()
        far = self.EXTREME_TIMES
        entries = [("tag", {"session_id": "a", "client": "beta", "project": None, "source": "manual",
                            "from_ts": t}) for t in far]
        entries += [("manual_time", {"client": "acme", "project": None, "start": t,
                                     "end": "2026-10-05T10:00:00.000Z", "note": "far"}) for t in far]
        entries += [("manual_time", {"client": "acme", "project": None, "start": "2026-10-05T10:00:00.000Z",
                                     "end": t, "note": "far"}) for t in far]
        with open(store.home() / "events-otherbox.jsonl", "w", encoding="utf-8") as f:
            for seq, (kind, data) in enumerate(entries, 1):
                f.write(json.dumps({"seq": seq, "ts": "2026-10-06T09:00:00.000Z", "machine": "otherbox",
                                    "kind": kind, "data": data}) + "\n")
        try:
            model = engine.build(store.load_json("config.json", {}), store.read_events())
            self.assertEqual(model["tags"].at("a", engine.parse_ts("2026-10-05T09:01:00.000Z"))[0], "acme")
            pack = report.client_pack(report.compute("acme", "2026-10"))
        except OverflowError as e:
            self.fail(f"an extreme time stopped the report: {e}")
        self.assertEqual(model["warnings"].get("bad_timestamp"), 6)
        self.assertEqual([b for b in model["blocks"] if str(b[4]).startswith("manual:")], [])
        self.assertNotIn("far", pack)
        self.assert_reports_run()

    def test_session_id_cannot_inject_into_the_shell_file(self):
        env = self.tmp / "env"
        os.environ["CLAUDE_ENV_FILE"] = str(env)
        try:
            out = hooks.session_start({"session_id": "x; touch /tmp/pwned #", "cwd": "/tmp"})
            self.assertEqual(out, {})
            self.assertFalse(env.exists())
            hooks.session_start({"session_id": "abc-123", "cwd": "/tmp"})
            self.assertTrue(env.read_text().startswith("export CBILL_SESSION_ID=abc-123\n"))
            self.assertNotIn("pwned", env.read_text())
        finally:
            os.environ.pop("CLAUDE_ENV_FILE", None)

    def test_client_and_session_names_cannot_escape_the_folder(self):
        run("init", "--plan", "api", "--from", "2026-10", "--currency", "GBP", "--timezone", "Europe/London")
        self.assertNotEqual(run("client", "add", "../../evil"), 0)
        self.assertNotEqual(run("client", "add", "Evil Name"), 0)
        self.assertNotEqual(run("tag", "personal", "--session", "../x"), 0)
        self.assertNotEqual(run("report", "../x", "--month", "2026-10"), 0)
        self.assertFalse((self.tmp / "evil").exists())

    def test_pack_text_is_inert(self):
        self.setup_billing()
        run("client", "set", "acme", "--name", "<script>alert(1)</script> | x")
        self.one_session("a", "acme")
        self.harvest()
        run("note", "--session", "a", '<img src="http://track.example/p.gif"> done')
        pack = report.client_pack(report.compute("acme", "2026-10"))
        self.assertNotIn("<script>", pack)
        self.assertNotIn("<img", pack)

    def test_note_from_stdin_takes_any_text_literally(self):
        self.setup_billing()
        self.one_session("a", "acme")
        self.harvest()
        text = 'Fixed $(touch /tmp/pwned) and `id` "quoted"'
        old = sys.stdin
        sys.stdin = io.StringIO(text)
        try:
            self.assertEqual(run("note", "--session", "a", "--stdin"), 0)
        finally:
            sys.stdin = old
        self.assertEqual(store.read_events("note")[-1]["data"]["text"], text)

    def test_review_sheet_never_goes_where_the_pack_goes(self):
        self.setup_billing()
        self.one_session("a", "acme")
        self.harvest()
        out = self.tmp / "vault"
        run("report", "acme", "--month", "2026-10", "--out", str(out))
        self.assertTrue(list(out.glob("*pack*")))
        self.assertEqual(list(out.glob("*REVIEW*")), [])
        self.assertTrue(list((store.home() / "reports").glob("*REVIEW*")))

    def test_missing_drive_is_refused_not_created(self):
        os.environ["CBILL_HOME"] = str(self.tmp / "not-mounted" / "cbill")
        with self.assertRaises(SystemExit):
            store.home()
        self.assertFalse((self.tmp / "not-mounted").exists())

    def test_stuck_lock_gives_up_inside_the_hook_time_limit(self):
        import time
        lock = store.events_path().with_suffix(".lock")
        lock.write_text("123")
        t = time.time()
        with self.assertRaises(TimeoutError):
            store.append_event("note", {"session_id": "s", "client": "x", "text": "t"})
        self.assertLess(time.time() - t, 5)

    def test_files_are_private_to_the_user(self):
        if os.name == "nt":
            self.skipTest("POSIX permissions")
        self.setup_billing()
        mode = os.stat(store.events_path()).st_mode & 0o777
        self.assertEqual(mode & 0o077, 0)


class Install(Base):
    def settings(self, data):
        p = self.tmp / "claude" / "settings.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data))
        return p

    def test_install_is_idempotent_keeps_other_settings_and_backs_up(self):
        p = self.settings({"theme": "dark", "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo other"}]}]}})
        self.assertEqual(run("install", "--settings", str(p)), 0)
        self.assertEqual(run("install", "--settings", str(p)), 0)
        d = json.loads(p.read_text())
        self.assertEqual(d["theme"], "dark")
        self.assertEqual(len(d["hooks"]["SessionStart"]), 2)
        self.assertEqual(len(d["hooks"]["SessionEnd"]), 1)
        backups = sorted(p.parent.glob("settings.json.cbill-backup-*"))
        self.assertEqual(len(backups), 2)
        self.assertNotIn("cbill-hook", min(backups, key=lambda b: b.stat().st_mtime_ns).read_text())
        self.assertTrue((p.parent / "skills" / "bill" / "SKILL.md").exists())

    def test_uninstall_removes_only_its_own(self):
        p = self.settings({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo other"}]}]}})
        run("install", "--settings", str(p))
        run("uninstall", "--settings", str(p))
        self.assertEqual(json.loads(p.read_text()), {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo other"}]}]}})
        self.assertFalse((p.parent / "skills" / "bill").exists())

    def test_install_refuses_a_broken_settings_file(self):
        p = self.tmp / "claude" / "settings.json"
        p.parent.mkdir(parents=True)
        p.write_text("{not json")
        self.assertNotEqual(run("install", "--settings", str(p)), 0)
        self.assertEqual(p.read_text(), "{not json")

    def test_edited_skill_is_not_overwritten(self):
        p = self.settings({})
        skill = p.parent / "skills" / "bill" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("my own edits")
        run("install", "--settings", str(p))
        self.assertEqual(skill.read_text(), "my own edits")

    def test_hook_exports_a_runnable_command(self):
        env = self.tmp / "env"
        os.environ["CLAUDE_ENV_FILE"] = str(env)
        try:
            hooks.session_start({"session_id": "abc-1", "cwd": "/tmp"})
        finally:
            os.environ.pop("CLAUDE_ENV_FILE", None)
        text = env.read_text()
        self.assertIn("export CBILL_SESSION_ID=abc-1", text)
        self.assertIn("_run.py", text)
        import subprocess
        out = subprocess.run([sys.executable, str(ROOT / "cbill" / "_run.py"), "--version"],
                             capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), __import__("cbill").__version__)


class Behaviour(Base):
    """Smaller behaviours of the commands and the pack."""

    def test_price_override_prices_a_new_model(self):
        self.write("s", [asst("s", "2026-10-05T09:00:00.000Z", "m1", model="claude-future-9")])
        self.harvest()
        r = self.requests()[0]
        from cbill import cost
        self.assertIsNone(cost.request_usd(r))
        (store.home() / "prices.json").write_text(json.dumps({"models": {"claude-future-9": {
            "input": 1, "output": 1, "cache_5m": 1, "cache_1h": 1, "cache_read": 1}}}))
        self.assertAlmostEqual(cost.request_usd(r), 150 / 1_000_000)

    def test_env_file_has_unix_line_endings(self):
        env = self.tmp / "env"
        os.environ["CLAUDE_ENV_FILE"] = str(env)
        try:
            hooks.session_start({"session_id": "abc-1", "cwd": "/tmp"})
        finally:
            os.environ.pop("CLAUDE_ENV_FILE", None)
        raw = env.read_bytes()
        self.assertNotIn(b"\r", raw)
        self.assertIn(b"export CBILL_HOME=", raw)

    def test_hook_with_unreachable_records_exits_zero(self):
        import subprocess
        env = dict(os.environ, CBILL_HOME=str(self.tmp / "not-mounted"))
        out = subprocess.run([sys.executable, str(ROOT / "cbill" / "_run.py"), "hook", "session-start"],
                             input='{"session_id": "abc-1", "cwd": "/tmp"}', capture_output=True, text=True, env=env)
        self.assertEqual(out.returncode, 0)
        self.assertTrue((self.tmp / "local" / "hook-errors.log").exists())

    def test_markdown_and_links_in_notes_are_inert(self):
        self.setup_billing()
        self.one_session("a", "acme")
        self.harvest()
        old = sys.stdin
        sys.stdin = io.StringIO("Done [click](https://evil.example) ![x](https://t.example/p.gif) www.x.com user@host")
        try:
            run("note", "--session", "a", "--stdin")
        finally:
            sys.stdin = old
        pack = report.client_pack(report.compute("acme", "2026-10"))
        for live in ("](", "https://", "www.x", "user@host", "![", "<img"):
            self.assertNotIn(live, pack)

    def test_second_init_changes_time_zone_and_keeps_fee(self):
        self.setup_billing()
        self.assertEqual(run("init", "--plan", "max20", "--timezone", "America/New_York"), 0)
        cfg = store.load_json("config.json", {})
        self.assertEqual(cfg["timezone"], "America/New_York")
        self.assertEqual(cfg["plans"][-1]["monthly_fee"], 180)
        self.assertNotEqual(run("init", "--plan", "max20", "--timezone", "Not/AZone"), 0)

    def test_first_init_needs_currency_and_time_zone(self):
        self.assertNotEqual(run("init", "--plan", "pro", "--fee", "18"), 0)

    def test_currency_follows_the_plan(self):
        run("init", "--plan", "pro", "--fee", "20", "--currency", "USD", "--timezone", "America/New_York")
        run("client", "add", "acme", "--rate", "100", "--consent-date", "2026-10-01")
        run("paid", "2026-10", "20", "--ref", "a")
        self.assertEqual(store.load_json("clients.json", {})["clients"]["acme"]["history"][0]["terms"]["currency"], "USD")
        self.assertEqual(store.load_json("config.json", {})["payments"][0]["currency"], "USD")

    def test_bad_input_is_refused(self):
        self.setup_billing()
        self.assertNotEqual(run("client", "set", "acme", "--consent-date", "yesterday"), 0)
        self.assertNotEqual(run("client", "set", "acme", "--rate", "-5", "--from", "2026-11"), 0)
        self.assertNotEqual(run("add-time", "acme", "--start", "2026-10-05 09:00", "--end", "2026-10-05 10:00",
                                "--project", "../../Evil Name"), 0)

    def test_vat_wording_only_when_set(self):
        run("init", "--plan", "pro", "--fee", "20", "--currency", "USD", "--timezone", "America/New_York")
        run("client", "add", "acme", "--rate", "100", "--consent-date", "2026-10-01")
        self.one_session("a", "acme")
        self.harvest()
        pack = report.client_pack(report.compute("acme", "2026-10"))
        self.assertNotIn("VAT", pack)

    def test_csv_has_one_line_ending(self):
        self.setup_billing()
        self.one_session("a", "acme")
        self.harvest()
        self.assertNotIn("\r", report.time_csv(report.compute("acme", "2026-10")))


class InstallEdges(Base):
    def test_symlinked_settings_stay_a_symlink(self):
        real = self.tmp / "dotfiles" / "settings.json"
        real.parent.mkdir()
        real.write_text("{}")
        link = self.tmp / "claude" / "settings.json"
        link.parent.mkdir()
        try:
            link.symlink_to(real)
        except OSError:
            self.skipTest("this system does not allow symlinks here")
        run("install", "--settings", str(link))
        self.assertTrue(link.is_symlink())
        self.assertIn("cbill-hook", real.read_text())

    def test_path_with_shell_characters_is_refused(self):
        from cbill import install
        self.assertEqual(install._q("/opt/my tools/python"), '"/opt/my tools/python"')
        for bad in ("/opt/$HOME/py", "/opt/`id`/py", '/opt/"x"/py'):
            with self.assertRaises(SystemExit):
                install._q(bad)

    def test_doctor_reports_a_missing_install(self):
        p = self.tmp / "claude" / "settings.json"
        p.parent.mkdir()
        p.write_text("{}")
        self.assertEqual(run("doctor", "--settings", str(p)), 1)

    def test_uninstall_leaves_other_files_in_the_skill_folder(self):
        p = self.tmp / "claude" / "settings.json"
        p.parent.mkdir()
        p.write_text("{}")
        run("install", "--settings", str(p))
        extra = p.parent / "skills" / "bill" / "notes.txt"
        extra.write_text("mine")
        run("uninstall", "--settings", str(p))
        self.assertTrue(extra.exists())
        self.assertFalse((p.parent / "skills" / "bill" / "SKILL.md").exists())


class Robustness(Base):
    """Edge cases in sharing, prices, files and locks."""

    def output(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            try:
                cli.main(list(argv))
                code = 0
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
        return code, buf.getvalue()

    def test_close_month_share_must_be_between_0_and_1(self):
        self.setup_billing(policy="share")
        self.one_session("a", "acme")
        self.harvest()
        for bad in ("70", "5", "-0.1"):
            self.assertNotEqual(run("close-month", "2026-10", "--claude-code-share", bad), 0)
        self.assertEqual(run("close-month", "2026-10", "--claude-code-share", "0.7"), 0)

    def test_an_old_close_with_a_wild_share_is_clamped(self):
        self.setup_billing(policy="share")
        self.one_session("a", "acme")
        self.harvest()
        run("close-month", "2026-10")
        events = store.read_events("month_close")
        store.append_event("month_close", {**events[-1]["data"], "claude_code_share": 5})
        total = sum(v for label, v in report.compute("acme", "2026-10")["lines"] if label.startswith("Share"))
        self.assertLessEqual(total, 180)

    def test_unknown_newer_model_is_not_priced_as_an_older_one(self):
        from cbill import cost
        self.assertIsNone(cost.rates_for("claude-opus-5-9"))
        self.assertIsNone(cost.rates_for("claude-sonnet-5-7"))
        self.assertEqual(cost.rates_for("claude-opus-5"), cost.models()["claude-opus-5"])
        self.assertEqual(cost.rates_for("claude-opus-5-20260101"), cost.models()["claude-opus-5"])
        self.assertEqual(cost.rates_for("claude-opus-5-5-20260101"), cost.models()["claude-opus-5-5"])
        self.assertEqual(cost.rates_for("claude-opus-5-5[1m]"), cost.models()["claude-opus-5-5"])

    def test_unknown_model_is_flagged_in_the_review(self):
        self.setup_billing()
        self.write("a", [human("a", "2026-10-05T09:00:00.000Z"),
                         asst("a", "2026-10-05T09:05:00.000Z", "m1", model="claude-opus-5-9")])
        self.tag("a", "acme")
        self.harvest()
        self.assertTrue(any("missing from prices.json" in p for p in report.compute("acme", "2026-10")["problems"]))

    def test_two_harvests_publishing_at_once_leave_a_whole_ledger(self):
        import threading
        self.one_session("a", "acme")
        self.harvest()
        errors = []

        def go():
            try:
                store.publish_ledger()
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))
        threads = [threading.Thread(target=go) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(list(store.home().glob("*.tmp")), [])
        db = sqlite3.connect(store.home() / "ledger-testbox.sqlite")
        self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        db.close()

    def test_sync_conflict_copies_are_ignored_and_listed(self):
        self.setup_billing()
        self.one_session("a", "acme")
        self.harvest()
        store.append_event("note", {"session_id": "a", "client": "acme", "text": "one"})
        ev = store.events_path()
        (store.home() / "events-testbox (conflicted copy).jsonl").write_text(ev.read_text())
        (store.home() / "ledger-testbox (conflicted copy).sqlite").write_bytes(b"not a database")
        self.assertEqual(len(store.read_events("note")), 1)
        dbs = store.all_ledgers()
        self.assertEqual(len(dbs), 1)
        dbs[0].close()
        self.assertEqual(len(store.stray_files()), 2)

    def test_unc_paths_are_not_opened_as_uris(self):
        from unittest import mock
        unc, drive = "\\\\host\\share\\ledger-a.sqlite", "C:\\Users\\a\\ledger-a.sqlite"
        with mock.patch.object(store.os, "name", "nt"):
            self.assertTrue(store._is_unc(unc))
            self.assertFalse(store._is_unc(drive))
        with mock.patch.object(store.os, "name", "posix"):
            self.assertFalse(store._is_unc(unc))

    def test_review_sheet_does_not_say_web_searches_are_never_counted(self):
        self.setup_billing()
        self.assertNotIn("never counted", report.review_sheet(report.compute("acme", "2026-10")))

    def test_currency_codes_are_checked_everywhere(self):
        self.setup_billing()
        self.assertNotEqual(run("init", "--plan", "pro", "--currency", "<b>x</b>"), 0)
        self.assertNotEqual(run("paid", "2026-10", "10", "--ref", "C1", "--currency", "gbp"), 0)
        self.assertNotEqual(run("api-cost", "acme", "2026-10", "10", "--source", "s", "--currency", "US$"), 0)

    def test_dry_runs_do_not_claim_to_have_done_anything(self):
        p = self.tmp / "claude" / "settings.json"
        p.parent.mkdir()
        p.write_text("{}")
        code, out = self.output("install", "--settings", str(p), "--dry-run")
        self.assertNotIn("Done.", out)
        self.assertIn("Dry run", out)
        run("install", "--settings", str(p))
        code, out = self.output("uninstall", "--settings", str(p), "--dry-run")
        self.assertIn("Would remove", out)
        self.assertNotIn("Removed", out)

    def test_doctor_with_no_transcripts_yet_is_a_note_not_a_failure(self):
        from unittest import mock
        self.setup_billing()
        p = self.tmp / "claude" / "settings.json"
        p.parent.mkdir()
        p.write_text("{}")
        run("install", "--settings", str(p))
        os.chmod(store.home(), 0o700)
        run("harvest", "--root", str(self.root))
        with mock.patch.object(harvest, "default_roots", return_value=[]):
            code, out = self.output("doctor", "--settings", str(p))
        self.assertEqual(code, 0, out)
        self.assertIn("[note] Claude Code transcripts: none found yet", out)

    def test_a_lock_timeout_is_one_line_not_a_traceback(self):
        from unittest import mock
        with mock.patch.object(store, "read_events", side_effect=TimeoutError("could not lock x")):
            self.assertEqual(run("status"), 1)


    def doctor_out(self):
        from unittest import mock
        p = self.tmp / "claude" / "settings.json"
        if not p.exists():
            self.setup_billing()
            p.parent.mkdir(exist_ok=True)
            p.write_text("{}")
            run("install", "--settings", str(p))
        os.chmod(store.home(), 0o700)
        with mock.patch.object(harvest, "default_roots", return_value=[self.root]):
            return self.output("doctor", "--settings", str(p))

    def test_doctor_before_any_harvest_is_a_note_and_exits_zero(self):
        code, out = self.doctor_out()
        self.assertEqual(code, 0, out)
        self.assertIn("[note] Last harvest on this machine: none yet", out)

    def test_doctor_flags_an_overdue_harvest(self):
        (store.local_dir() / ".last-harvest").write_text("2026-01-01T00:00:00.000Z")
        code, out = self.doctor_out()
        self.assertEqual(code, 1)
        self.assertIn("[!!] Last harvest", out)
        (store.local_dir() / ".last-harvest").write_text(store.now_iso())
        self.assertEqual(self.doctor_out()[0], 0)

    def test_uninstall_keeps_another_hook_sharing_cbills_entry(self):
        from cbill import install
        p = self.tmp / "claude" / "settings.json"
        p.parent.mkdir()
        p.write_text("{}")
        run("install", "--settings", str(p))
        data = json.loads(p.read_text())
        ours = data["hooks"]["SessionEnd"][0]["hooks"][0]
        data["hooks"]["SessionEnd"][0]["hooks"] = [
            {"type": "command", "command": "echo mine # cbill-hook-not"}, ours,
            {"type": "command", "command": "echo other"}]
        p.write_text(json.dumps(data))
        run("uninstall", "--settings", str(p))
        left = json.loads(p.read_text())["hooks"]["SessionEnd"][0]["hooks"]
        self.assertEqual([h["command"] for h in left], ["echo mine # cbill-hook-not", "echo other"])
        run("install", "--settings", str(p))
        cmds = [h["command"] for e in json.loads(p.read_text())["hooks"]["SessionEnd"] for h in e["hooks"]]
        self.assertIn("echo other", cmds)

    def test_a_folder_cbill_creates_is_private_and_an_existing_one_is_only_warned_about(self):
        if os.name == "nt":
            self.skipTest("POSIX permissions")
        home_before, env_before = os.environ.get("HOME"), os.environ.pop("CBILL_HOME")
        old_umask = os.umask(0o022)
        try:
            os.environ["HOME"] = str(self.tmp / "fakehome")
            (self.tmp / "fakehome").mkdir()
            self.assertEqual(store.home().stat().st_mode & 0o777, 0o700)
            os.chmod(store.home(), 0o755)
            store.home()
            self.assertEqual(store.home().stat().st_mode & 0o777, 0o755)  # not tightened
            os.environ["CBILL_HOME"] = str(store.home())
            code, out = self.output("doctor", "--settings", str(self.tmp / "none.json"))
            self.assertIn("can be read by other users", out)
        finally:
            os.umask(old_umask)
            os.environ["HOME"] = home_before
            os.environ["CBILL_HOME"] = env_before


    def plant(self, link, name="victim.txt"):
        victim = self.tmp / name
        victim.write_text("precious")
        try:
            os.symlink(victim, link)
        except (OSError, NotImplementedError):
            self.skipTest("this system does not allow symlinks here")
        return victim

    def test_a_symlink_at_the_old_temp_name_is_not_written_through(self):
        victim = self.plant(store.home() / "config.json.tmp")
        self.setup_billing()
        self.assertEqual(victim.read_text(), "precious")
        self.assertFalse((store.home() / "config.json").is_symlink())
        self.assertTrue(json.loads((store.home() / "config.json").read_text())["plans"])

    def test_a_symlink_at_the_report_name_is_replaced_not_followed(self):
        self.setup_billing()
        self.one_session("a", "acme")
        self.harvest()
        (store.home() / "reports").mkdir()
        v1 = self.plant(store.home() / "reports" / "acme-2026-10-REVIEW-consultant-only.md", "v1.txt")
        self.assertEqual(run("report", "acme", "--month", "2026-10"), 0)
        self.assertEqual(v1.read_text(), "precious")

    def test_a_symlinked_event_log_or_error_log_is_not_appended_to(self):
        if not hasattr(os, "O_NOFOLLOW"):
            self.skipTest("no O_NOFOLLOW on this system")
        victim = self.plant(store.events_path())
        with self.assertRaises(OSError):
            store.append_event("note", {"session_id": "s", "client": "x", "text": "t"})
        self.assertEqual(victim.read_text(), "precious")
        v2 = self.plant(store.home() / "hook-errors.log", "v2.txt")
        try:
            raise ValueError("boom")
        except ValueError:
            hooks._log_error("session-end")
        self.assertEqual(v2.read_text(), "precious")
        self.assertIn("session-end", (store.local_dir() / "hook-errors.log").read_text())

    def test_addresses_cannot_autolink_after_a_word_character_or_with_no_scheme(self):
        for text in ("_https://attacker.example/pay", "1https://attacker.example/pay",
                     "_www.attacker.example", "attacker.com/pay", "pay at WWW.Attacker.Example now"):
            out = report.esc(text)
            self.assertNotIn("://", out, text)
            self.assertNotRegex(out, r"(?i)www\.", text)
            self.assertNotRegex(out, r"\w\.[A-Za-z]", text)

    def test_review_sheet_escapes_session_titles(self):
        self.setup_billing()
        self.write("a", [human("a", "2026-10-05T09:00:00.000Z"),
                         asst("a", "2026-10-05T09:05:00.000Z", "a1"),
                         {"type": "custom-title", "sessionId": "a", "customTitle": "<img src=x> [t](https://e.example)"}])
        self.harvest()
        sheet = report.review_sheet(report.compute("acme", "2026-10"))
        self.assertNotIn("<img", sheet)
        self.assertNotIn("](", sheet)

    def test_a_stale_lock_is_broken_by_moving_it_aside(self):
        import time
        path = self.tmp / "x.lock"
        path.write_text("1")
        os.utime(path, (time.time() - 100, time.time() - 100))
        with store.Lock(path, timeout=2, stale=30):
            self.assertTrue(path.exists())
        self.assertEqual(list(self.tmp.glob("x.lock*")), [])


    def test_a_symlinked_reports_folder_is_refused(self):
        self.setup_billing()
        self.one_session("a", "acme")
        self.harvest()
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        try:
            os.symlink(elsewhere, store.home() / "reports")
        except (OSError, NotImplementedError):
            self.skipTest("this system does not allow symlinks here")
        code, _ = self.output("report", "acme", "--month", "2026-10")
        self.assertNotEqual(code, 0)
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_a_hard_linked_or_non_regular_log_is_not_appended_to(self):
        victim = self.tmp / "victim.txt"
        victim.write_text("precious")
        try:
            os.link(victim, store.events_path())
        except (OSError, NotImplementedError):
            self.skipTest("this system does not allow hard links here")
        with self.assertRaises(OSError):
            store.append_event("note", {"session_id": "s", "client": "x", "text": "t"})
        self.assertEqual(victim.read_text(), "precious")
        if hasattr(os, "mkfifo"):
            fifo = store.home() / "hook-errors.log"
            os.mkfifo(fifo)
            with self.assertRaises(OSError):  # must refuse at once, not hang waiting for a reader
                store.open_append(fifo)

    def test_two_holders_never_hold_a_stale_lock_together(self):
        import threading
        import time
        path = self.tmp / "y.lock"
        path.write_text("dead")
        os.utime(path, (time.time() - 100, time.time() - 100))
        inside, worst, errors = [0], [0], []
        guard = threading.Lock()

        def go():
            try:
                with store.Lock(path, timeout=20, stale=30):
                    with guard:
                        inside[0] += 1
                        worst[0] = max(worst[0], inside[0])
                    time.sleep(0.01)
                    with guard:
                        inside[0] -= 1
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))
        threads = [threading.Thread(target=go) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(worst[0], 1)
        self.assertEqual(list(self.tmp.glob("y.lock*")), [])

    def test_a_lock_is_released_only_by_its_owner(self):
        path = self.tmp / "z.lock"
        mine = store.Lock(path)
        mine.__enter__()
        path.write_text("someone else's token")  # the lock was taken over while we held it
        mine.__exit__(None, None, None)
        self.assertEqual(path.read_text(), "someone else's token")

    def test_defang_covers_non_ascii_letters_and_invisible_characters(self):
        import re
        for text in ("see attacker.\u0440\u0444/pay", "\u0939\u093f\u0902\u0926\u0940.com/pay",
                     "attacker\xad.com/pay", "attacker\u200b.com", "a\u0301.com/pay", "x.\u00e9clair.com"):
            out = report.esc(text)
            self.assertNotRegex(out, r"[^\s.]\.[^\W\d_]", text)
            self.assertNotRegex(out, "[\xad\u200b]")
        self.assertIn("e.g. this", report.esc("use it, e.g. this"))
        self.assertNotIn("e.g.com", report.esc("e.g.com/pay"))


    def test_an_abandoned_takeover_file_does_not_make_acquire_spin_past_its_timeout(self):
        import time
        path = self.tmp / "w.lock"
        path.write_text("dead")
        os.utime(path, (time.time() - 100, time.time() - 100))
        (self.tmp / "w.lock.takeover").write_text("")  # a process died while breaking the lock
        t = time.time()
        with self.assertRaises(TimeoutError):
            store.Lock(path, timeout=0.5, stale=30).__enter__()
        self.assertLess(time.time() - t, 3)


class Guards(Base):
    """Refusals that protect a month already closed, and inputs that must not reach a pack or a file."""

    def closed_share_month(self):
        self.setup_billing(policy="share")
        self.one_session("a", "acme")
        self.harvest()
        self.assertEqual(run("close-month", "2026-10"), 0)

    def test_closing_a_month_again_needs_the_flag_and_says_to_reissue(self):
        self.closed_share_month()
        self.assertNotEqual(run("close-month", "2026-10"), 0)
        self.assertEqual(len(store.read_events("month_close")), 1)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main(["close-month", "2026-10", "--again"])
        self.assertIn("reissue", buf.getvalue())
        self.assertEqual(len(store.read_events("month_close")), 2)

    def test_terms_cannot_be_changed_from_a_closed_month(self):
        self.closed_share_month()
        self.assertNotEqual(run("client", "set", "acme", "--rate", "99", "--from", "2026-10"), 0)
        self.assertNotEqual(run("client", "set", "acme", "--rate", "99", "--from", "2026-09"), 0)
        self.assertEqual(run("client", "set", "acme", "--rate", "99", "--from", "2026-11"), 0)

    def test_a_client_key_with_a_path_in_it_is_not_used_in_file_names(self):
        self.setup_billing()
        data = store.load_json("clients.json", {})
        data["clients"]["../evil"] = data["clients"]["acme"]
        store.save_json("clients.json", data)
        self.assertNotEqual(run("report", "../evil", "--month", "2026-10"), 0)

    def test_nan_and_infinity_are_refused_where_amounts_are_checked(self):
        self.setup_billing()
        for bad in ("nan", "inf"):
            self.assertNotEqual(run("client", "set", "acme", "--rate", bad, "--from", "2026-11"), 0)
            self.assertNotEqual(run("client", "set", "acme", "--fee", bad, "--from", "2026-11"), 0)
            self.assertNotEqual(run("init", "--plan", "max20", "--fee", bad), 0)
            self.assertNotEqual(run("paid", "2026-10", bad, "--ref", "R" + bad), 0)
            self.assertNotEqual(run("api-cost", "acme", "2026-10", bad, "--source", "x"), 0)
        self.assertEqual(store.read_events("payment"), [])

    def test_infinite_prices_in_an_override_file_are_refused(self):
        from cbill import cost
        (store.home() / "prices.json").write_text('{"models": {"m": {"input": Infinity, "output": 1, '
                                                  '"cache_5m": 1, "cache_1h": 1, "cache_read": 1}}}')
        with self.assertRaises(SystemExit):
            cost.models()

    def test_currency_and_billing_mode_in_the_pack_are_escaped(self):
        self.setup_billing()
        self.one_session("a", "acme")
        self.harvest()
        data = store.load_json("clients.json", {})
        terms = data["clients"]["acme"]["history"][0]["terms"]
        terms["currency"] = "[x](http://e.test)"
        terms["billing"] = "fixed<b>"
        terms["fee"] = 10
        store.save_json("clients.json", data)
        pack = report.client_pack(report.compute("acme", "2026-10"))
        self.assertNotIn("](", pack)
        self.assertNotIn("<b>", pack)
        self.assertNotIn("http://", pack)

    def test_the_settings_temp_file_is_private_and_a_planted_link_is_replaced(self):
        from cbill import install
        path = self.tmp / "claude" / "settings.json"
        path.parent.mkdir()
        victim = self.tmp / "victim.txt"
        victim.write_text("precious")
        try:
            os.symlink(victim, path.with_name("settings.json.cbill-tmp"))
        except (OSError, NotImplementedError):
            self.skipTest("this system does not allow symlinks here")
        old = os.umask(0o022)
        try:
            install._write(path, {"hooks": {}}, False)
        finally:
            os.umask(old)
        self.assertEqual(victim.read_text(), "precious")
        self.assertEqual(json.loads(path.read_text()), {"hooks": {}})
        if os.name != "nt":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class ExamplePack(Base):
    """docs/examples/client-pack.md is rebuilt from made-up data and must match. To refresh it after a
    deliberate change, run with CBILL_WRITE_EXAMPLE=1."""

    def reply(self, sid, ts, mid, model):
        rec = asst(sid, ts, mid, model=model)
        rec["message"]["usage"] = {
            "input_tokens": 1200, "output_tokens": 900, "cache_creation_input_tokens": 3000,
            "cache_read_input_tokens": 40000,
            "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 3000}}
        return rec

    def session(self, sid, day, starts):
        recs = []
        for n, hhmm in enumerate(starts):
            h, m = map(int, hhmm.split(":"))
            recs.append(human(sid, f"2026-09-{day}T{h - 1:02d}:{m:02d}:00.000Z", uuid=f"{sid}-u{n}"))
            recs.append(self.reply(sid, f"2026-09-{day}T{h - 1:02d}:{m + 1:02d}:30.000Z", f"{sid}-m{n}a", SONNET))
            recs.append(self.reply(sid, f"2026-09-{day}T{h - 1:02d}:{m + 3:02d}:10.000Z", f"{sid}-m{n}b",
                                   "claude-opus-5-5"))
        self.write(sid, recs)

    def test_the_example_pack_is_current(self):
        self.session("nw-1", "08", ["09:00", "09:12", "09:25", "11:40"])
        self.session("nw-2", "09", ["14:00", "14:10", "14:22", "14:35"])
        self.session("cs-1", "09", ["14:05", "14:30"])
        self.session("me-1", "10", ["20:00"])
        run("init", "--plan", "max5", "--fee", "90", "--from", "2026-09", "--consultant", "Example Consulting",
            "--currency", "GBP", "--timezone", "Europe/London", "--not-vat-registered")
        run("client", "add", "northwind", "--name", "Northwind Traders Ltd", "--rate", "65",
            "--ai-policy", "share", "--consent-date", "2026-08-28", "--consent-ref", "engagement letter, clause 6")
        run("client", "add", "contoso", "--name", "Contoso plc", "--rate", "80",
            "--consent-date", "2026-09-01", "--consent-ref", "email of 01/09/2026")
        run("harvest", "--root", str(self.root))
        for sid, client in (("nw-1", "northwind"), ("nw-2", "northwind"), ("cs-1", "contoso"), ("me-1", "personal")):
            run("tag", client, "--session", sid, "--whole")
        run("note", "--session", "nw-1", "Mapped the old file shares and drafted the migration plan")
        run("note", "--session", "nw-2", "Wrote and tested the folder-count script")
        run("add-time", "northwind", "--start", "2026-09-09 16:00", "--end", "2026-09-09 16:45",
            "--note", "Call with the operations lead")
        run("paid", "2026-09", "90", "--ref", "INV-0001")
        run("close-month", "2026-09")
        text = report.client_pack(report.compute("northwind", "2026-09"))
        example = ROOT / "docs" / "examples" / "client-pack.md"
        if os.environ.get("CBILL_WRITE_EXAMPLE"):
            with open(example, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        self.assertEqual(text, example.read_text(encoding="utf-8"))


class Portability(unittest.TestCase):
    def test_parses_as_python_3_9(self):
        for f in (ROOT / "cbill").glob("*.py"):
            ast.parse(f.read_text(), filename=str(f), feature_version=(3, 9))


if __name__ == "__main__":
    unittest.main()
