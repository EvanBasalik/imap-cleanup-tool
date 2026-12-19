"""Tests for the local heuristic AI-cleanup report (no LLM, no network)."""

import unittest
import shlex
from datetime import date, datetime
from unittest import mock

from imap_cleanup_tool import ai, core


class FakeAIConn:
    """Fake IMAP returning FETCH tuples with headers + FLAGS for build_ai_report."""

    def __init__(self, messages):
        self.messages = messages   # list of dicts: from,date,subject,seen,unsub,bulk

    def select(self, name, readonly=False):
        return ("OK", [b"1"])

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            ids = " ".join(str(i + 1) for i in range(len(self.messages)))
            return ("OK", [ids.encode() if ids else None])
        if cmd == "FETCH":
            out = []
            for i, m in enumerate(self.messages, start=1):
                flags = b"(\\Seen)" if m.get("seen") else b"()"
                meta = ("%d (UID %d FLAGS " % (i, i)).encode() + flags + b" BODY[] {1})"
                hdr = "From: %s\r\nDate: %s\r\nSubject: %s\r\n" % (
                    m.get("from", ""), m.get("date", ""), m.get("subject", ""))
                if m.get("unsub"):
                    hdr += "List-Unsubscribe: <mailto:u@x.com>\r\n"
                if m.get("bulk"):
                    hdr += "Precedence: bulk\r\n"
                out.append((meta, hdr.encode()))
            return ("OK", out)
        return ("OK", [b""])


class ScopingConn(FakeAIConn):
    """Like FakeAIConn but honours SEARCH scope (FROM term / rule) and records it."""

    def __init__(self, messages):
        super().__init__(messages)
        self.searches = []                 # every SEARCH argument tuple seen

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            self.searches.append(args)
            # args: (None, "ALL") | (None, "FROM", '"term"') | (None, *rule_parts)
            if len(args) >= 2 and args[1] == "ALL":
                wanted = list(range(len(self.messages)))
            elif len(args) >= 3 and args[1] == "FROM":
                term = args[2].strip('"').lower()
                wanted = [i for i, m in enumerate(self.messages)
                          if term in m.get("from", "").lower()]
            else:                          # a compiled rule -> match SUBJECT term
                term = (args[-1] or "").strip('"').lower()
                wanted = [i for i, m in enumerate(self.messages)
                          if term in m.get("subject", "").lower()]
            ids = " ".join(str(i + 1) for i in wanted)
            return ("OK", [ids.encode() if ids else None])
        if cmd == "FETCH":
            wanted = {int(x) for x in args[0].split(b",") if x}
            status, out = super().uid(cmd, *args)
            return (status, [t for i, t in enumerate(out, start=1) if i in wanted])
        return super().uid(cmd, *args)


class AiReportTests(unittest.TestCase):
    def _report(self, msgs, **kw):
        return core.build_ai_report(FakeAIConn(msgs), ["INBOX"], **kw)

    def test_scope_whole_folder_when_no_filter(self):
        msgs = [{"from": "a@x.com", "date": "", "subject": "s", "seen": False},
                {"from": "b@y.com", "date": "", "subject": "s", "seen": False}]
        conn = ScopingConn(msgs)
        rep = core.build_ai_report(conn, ["INBOX"], threshold=0)
        self.assertEqual(rep["total_senders"], 2)
        self.assertEqual(conn.searches[0], (None, "ALL"))   # whole folder

    def test_scope_by_target_addresses(self):
        msgs = [{"from": "a@x.com", "date": "", "subject": "s", "seen": False},
                {"from": "b@y.com", "date": "", "subject": "s", "seen": False}]
        conn = ScopingConn(msgs)
        rep = core.build_ai_report(conn, ["INBOX"], threshold=0,
                                   addresses={"a@x.com"})
        self.assertEqual([s["sender"] for s in rep["senders"]], ["a@x.com"])
        self.assertNotIn((None, "ALL"), conn.searches)      # never scanned all

    def test_scope_by_rule(self):
        msgs = [{"from": "a@x.com", "date": "", "subject": "Invoice", "seen": False},
                {"from": "b@y.com", "date": "", "subject": "Sale", "seen": False}]
        conn = ScopingConn(msgs)
        rep = core.build_ai_report(conn, ["INBOX"], threshold=0,
                                   search_argument='SUBJECT "Invoice"')
        self.assertEqual([s["sender"] for s in rep["senders"]], ["a@x.com"])

    def test_newsletter_flagged_friend_not(self):
        msgs = [
            {"from": "newsletter@shop.com", "date": "Mon, 1 Jan 2024 10:00:00 +0000",
             "subject": "Sale", "seen": False, "unsub": True, "bulk": True},
            {"from": "newsletter@shop.com", "date": "Mon, 8 Jan 2024 10:00:00 +0000",
             "subject": "Sale 2", "seen": False, "unsub": True, "bulk": True},
            {"from": "alice@friends.com", "date": "Mon, 1 Jan 2024 10:00:00 +0000",
             "subject": "hi", "seen": True},
        ]
        rep = self._report(msgs, threshold=6, sample_size=5)
        by = {s["sender"]: s for s in rep["senders"]}
        self.assertGreaterEqual(by["newsletter@shop.com"]["score"], 6)
        self.assertTrue(by["newsletter@shop.com"]["flagged"])
        self.assertLess(by["alice@friends.com"]["score"], 6)
        self.assertFalse(by["alice@friends.com"]["flagged"])
        self.assertEqual(rep["flagged_count"], 1)
        # samples only attached to flagged senders, capped at sample_size
        self.assertTrue(by["newsletter@shop.com"]["samples"])
        self.assertEqual(by["alice@friends.com"]["samples"], [])

    def test_report_counts_flagged_messages(self):
        msgs = [
            {"from": "n@shop.com", "date": "Mon, 1 Jan 2024 10:00:00 +0000",
             "subject": "Sale", "seen": False, "unsub": True, "bulk": True},
            {"from": "n@shop.com", "date": "Mon, 8 Jan 2024 10:00:00 +0000",
             "subject": "Sale2", "seen": False, "unsub": True, "bulk": True},
            {"from": "alice@friends.com", "date": "", "subject": "hi",
             "seen": True},
        ]
        rep = self._report(msgs, threshold=6)
        # both flagged-sender messages count; the friend's does not
        self.assertEqual(rep["flagged_messages"], 2)

    def test_report_csv_has_header_and_rows(self):
        msgs = [{"from": "n@shop.com", "date": "", "subject": "Sale, big!",
                 "seen": False, "unsub": True, "bulk": True}]
        rep = self._report(msgs, threshold=0)
        csv_text = core.ai_report_csv(rep)
        lines = csv_text.splitlines()
        self.assertIn("sender,score,flagged,messages", lines[0])
        self.assertIn("n@shop.com", csv_text)
        # the comma inside the subject must be quoted, not split into a column
        import csv as _csv
        rows = list(_csv.reader(lines))
        self.assertEqual(len(rows[0]), len(rows[1]))

    def test_mixed_tz_dates_do_not_crash(self):
        # One Date header tz-aware, one naive (no zone) - must not raise
        # "can't compare offset-naive and offset-aware datetimes".
        from imap_cleanup_tool.core import _per_week
        pw = _per_week(["Mon, 1 Jan 2024 10:00:00 +0000",
                        "Mon, 8 Jan 2024 10:00:00"], 2)
        self.assertGreater(pw, 0)

    def test_report_with_mixed_tz_dates(self):
        msgs = [
            {"from": "n@shop.com", "date": "Mon, 1 Jan 2024 10:00:00 +0000",
             "subject": "a", "seen": False, "unsub": True},
            {"from": "n@shop.com", "date": "Mon, 8 Jan 2024 10:00:00",
             "subject": "b", "seen": False, "unsub": True},
        ]
        rep = self._report(msgs, threshold=0)   # must complete without error
        self.assertEqual(rep["total_senders"], 1)

    def test_aggregates_across_multiple_folders(self):
        # whole-folder report over 2 folders aggregates per sender (the fake
        # returns the same message in each folder -> count doubles).
        msgs = [{"from": "a@x.com", "date": "", "subject": "s", "seen": False}]
        rep = core.build_ai_report(FakeAIConn(msgs), ["INBOX", "Archive"],
                                   threshold=0)
        by = {s["sender"]: s for s in rep["senders"]}
        self.assertEqual(by["a@x.com"]["count"], 2)

    def test_multi_folder_with_filter(self):
        msgs = [{"from": "a@x.com", "date": "", "subject": "s", "seen": False},
                {"from": "b@y.com", "date": "", "subject": "s", "seen": False}]
        conn = ScopingConn(msgs)
        rep = core.build_ai_report(conn, ["INBOX", "Archive"], threshold=0,
                                   addresses={"a@x.com"})
        by = {s["sender"]: s for s in rep["senders"]}
        self.assertEqual(list(by), ["a@x.com"])       # filter honored per folder
        self.assertEqual(by["a@x.com"]["count"], 2)   # matched in both folders

    def test_exclusions_skip_sender(self):
        rep = self._report(
            [{"from": "a@b.com", "date": "", "subject": "x", "seen": False}],
            exclude={"a@b.com"})
        self.assertEqual(rep["total_senders"], 0)

    def test_weights_can_be_overridden(self):
        msgs = [{"from": "x@y.com", "date": "", "subject": "s", "seen": False,
                 "unsub": True}]
        # zero out every weight except list_unsubscribe -> score should be 10
        rep = self._report(msgs, threshold=6, weights={
            "list_unsubscribe": 1, "unread_ratio": 0, "bulk": 0,
            "sender_pattern": 0, "frequency": 0})
        self.assertEqual(rep["senders"][0]["score"], 10.0)


class DatedAIConn:
    def __init__(self, folders):
        self.folders = folders
        self.folder = ""
        self.commands = []
        self.capabilities = ("IMAP4REV1", "MOVE")

    def select(self, name, readonly=False):
        self.folder = name.strip('"')
        return "OK", [str(len(self.folders[self.folder])).encode()]

    def response(self, name):
        return name, [b"1"]

    def uid(self, command, *args):
        self.commands.append((self.folder, command, args))
        messages = self.folders[self.folder]
        if command == "SEARCH":
            tokens = shlex.split(" ".join(
                (arg.decode() if isinstance(arg, bytes) else str(arg))
                for arg in args if arg is not None).replace("(", "").replace(")", ""))
            wanted = []
            for uid, message in messages.items():
                received = datetime.fromisoformat(message["received"]).date()
                include = True
                for index, token in enumerate(tokens):
                    if token in ("SINCE", "BEFORE"):
                        bound = datetime.strptime(tokens[index + 1], "%d-%b-%Y").date()
                        include &= received >= bound if token == "SINCE" else received < bound
                    elif token == "FROM":
                        include &= tokens[index + 1].lower() in message["from"].lower()
                    elif token == "SUBJECT":
                        include &= tokens[index + 1].lower() in message.get("subject", "sale").lower()
                    elif token == "UID":
                        include &= str(uid) in tokens[index + 1].split(",")
                if include:
                    wanted.append(str(uid).encode())
            return "OK", [b" ".join(reversed(wanted))]
        requested = [int(uid) for uid in args[0].split(b",")]
        if command == "FETCH":
            output = []
            for uid in requested:
                if uid not in messages:
                    continue
                message = messages[uid]
                if args[1] == "(UID INTERNALDATE)":
                    received = datetime.fromisoformat(message["received"])
                    internal = (core._imap_date(received.date().isoformat())
                                + received.strftime(" %H:%M:%S %z"))
                    output.append(f'{uid} (UID {uid} INTERNALDATE "{internal}")'.encode())
                else:
                    headers = (f'From: {message["from"]}\r\n'
                               f'Date: Mon, 1 Jan 2001 00:00:00 +0000\r\n'
                               f'Subject: {message.get("subject", "sale")}\r\n')
                    output.append((f"{uid} (UID {uid} FLAGS () BODY[] {{1}})".encode(),
                                   headers.encode()))
            return "OK", output
        return "OK", [b""]


class BoundedAiReportTests(unittest.TestCase):
    def test_equal_limit_still_compares_dates_across_time_zones(self):
        conn = DatedAIConn({"INBOX": {
            1: {"from": "a@x.com", "received": "2026-11-18T00:01:00+14:00"},
            2: {"from": "b@x.com", "received": "2026-11-17T23:59:00-12:00"}}})
        report = core.build_ai_report(
            conn, ["INBOX"], max_messages=1, end_date=date(2026, 12, 18))
        self.assertEqual(report["scope_uids"], {"INBOX": ["2"]})

    def test_newest_messages_share_one_cap_across_folders(self):
        conn = DatedAIConn({
            "INBOX": {
                1: {"from": "a@x.com", "received": "2026-12-18T10:00:00+00:00"},
                9: {"from": "old@x.com", "received": "2026-01-01T10:00:00+00:00"}},
            "Archive": {
                1: {"from": "b@x.com", "received": "2026-12-18T11:00:00+00:00"},
                2: {"from": "c@x.com", "received": "2026-12-17T10:00:00+00:00"},
                3: {"from": "old@x.com", "received": "2026-12-01T10:00:00+00:00"}}})
        report = core.build_ai_report(
            conn, ["INBOX", "Inbox", "Archive"], max_messages=2, threshold=0,
            end_date=date(2026, 12, 18))
        self.assertEqual(report["folders"], ["INBOX", "Archive"])
        self.assertEqual(report["scope_uids"], {"INBOX": ["1"], "Archive": ["1"]})
        self.assertEqual({s["sender"] for s in report["senders"]},
                         {"a@x.com", "b@x.com"})
        header_fetches = [args[0] for _, cmd, args in conn.commands
                          if cmd == "FETCH" and "BODY.PEEK" in args[1]]
        self.assertEqual(header_fetches, [b"1", b"1"])
        self.assertFalse(any(args == (None, "ALL") for _, cmd, args in conn.commands
                             if cmd == "SEARCH"))

    def test_inclusive_dates_and_sender_or_rule_filter(self):
        messages = {
            1: {"from": "shop@x.com", "received": "2026-12-09T23:59:59+00:00"},
            2: {"from": "shop@x.com", "received": "2026-12-10T00:00:00+00:00"},
            3: {"from": "shop@x.com", "received": "2026-12-11T23:59:59+00:00"},
            4: {"from": "shop@x.com", "received": "2026-12-12T00:00:00+00:00"},
            5: {"from": "friend@x.com", "received": "2026-12-11T10:00:00+00:00",
                "subject": "hello"}}
        for scope in ({"addresses": {"shop@x.com"}},
                      {"search_argument": 'SUBJECT "sale"'}):
            with self.subTest(scope=scope):
                conn = DatedAIConn({"INBOX": messages})
                report = core.build_ai_report(
                    conn, ["INBOX"], max_messages=20000,
                    start_date=date(2026, 12, 10), end_date=date(2026, 12, 11),
                    **scope)
                self.assertEqual(report["scope_uids"]["INBOX"], ["2", "3"])
                self.assertEqual(sum(s["count"] for s in report["senders"]), 2)

    def test_20000_limit_bounds_header_requests(self):
        messages = {uid: {"from": "shop@x.com",
                          "received": f"2026-12-18T{uid % 24:02d}:00:00+00:00"}
                    for uid in range(1, 20004)}
        conn = DatedAIConn({"INBOX": messages})
        with mock.patch.object(core, "_fetch_sender_meta", return_value=iter(())) as fetch:
            report = core.build_ai_report(
                conn, ["INBOX"], max_messages=20000, end_date=date(2026, 12, 18))
        self.assertEqual(len(report["scope_uids"]["INBOX"]), 20000)
        self.assertEqual(len(fetch.call_args.args[1]), 20000)

    def test_open_range_expands_to_old_messages(self):
        conn = DatedAIConn({"INBOX": {
            1: {"from": "shop@x.com", "received": "1998-01-01T10:00:00+00:00"}}})
        report = core.build_ai_report(
            conn, ["INBOX"], max_messages=2, end_date=date(2026, 12, 18))
        self.assertEqual(report["scope_uids"], {"INBOX": ["1"]})
        self.assertGreater(sum(cmd == "SEARCH" for _, cmd, _ in conn.commands), 1)

    def test_start_only_and_end_only_ranges(self):
        messages = {
            1: {"from": "shop@x.com", "received": "2026-12-10T10:00:00+00:00"},
            2: {"from": "shop@x.com", "received": "2026-12-11T10:00:00+00:00"}}
        for bounds, expected in (({"start_date": date(2026, 12, 11)}, ["2"]),
                                 ({"end_date": date(2026, 12, 10)}, ["1"])):
            with self.subTest(bounds=bounds):
                report = core.build_ai_report(
                    DatedAIConn({"INBOX": messages}), ["INBOX"], **bounds)
                self.assertEqual(report["scope_uids"]["INBOX"], expected)

    def test_cleanup_and_spam_moves_cannot_escape_scanned_uids(self):
        messages = {
            1: {"from": "shop@x.com", "received": "2026-12-10T10:00:00+00:00"},
            2: {"from": "shop@x.com", "received": "2026-12-11T10:00:00+00:00"}}
        conn = DatedAIConn({"INBOX": messages})
        core.process_folder(conn, "INBOX", addresses={"shop@x.com"},
                            dry_run=False, uid_scope={b"2"}, scope_uidvalidity="1")
        core.flag_senders_as_spam(conn, "INBOX", {"shop@x.com"}, "Junk",
                                 uid_scope={b"2"}, scope_uidvalidity="1")
        actions = [(cmd, args[0]) for _, cmd, args in conn.commands
                   if cmd in ("STORE", "MOVE", "COPY")]
        self.assertEqual(actions, [("STORE", b"2"), ("MOVE", b"2")])

    def test_invalid_limits_and_changed_folder_fail_before_actions(self):
        for options in ({"max_messages": 0}, {"max_messages": -1},
                        {"start_date": date(2026, 12, 12),
                         "end_date": date(2026, 12, 11)}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                core.build_ai_report(mock.Mock(), ["INBOX"], **options)
        conn = DatedAIConn({"INBOX": {}})
        with self.assertRaisesRegex(RuntimeError, "folder changed"):
            core.process_folder(conn, "INBOX", uid_scope={b"1"},
                                scope_uidvalidity="2")
        self.assertEqual(conn.commands, [])

    def test_search_failure_and_stop_are_explicit(self):
        conn = DatedAIConn({"INBOX": {}})
        with mock.patch.object(conn, "uid", return_value=("NO", [b"failed"])):
            with self.assertRaisesRegex(RuntimeError, "could not search"):
                core.build_ai_report(conn, ["INBOX"], max_messages=1)
        with self.assertRaises(core.StopRequested):
            core.build_ai_report(conn, ["INBOX"], max_messages=1,
                                 should_stop=lambda: True)


class LLMHelpersTests(unittest.TestCase):
    def test_validate_verdicts_plain(self):
        out = ai.validate_verdicts(
            '{"verdicts":[{"sender":"A@B.com","delete":true,"reason":"junk",'
            '"confidence":0.9},{"sender":"c@d.com","delete":false}]}')
        self.assertTrue(out["a@b.com"]["delete"])      # lowercased key
        self.assertFalse(out["c@d.com"]["delete"])

    def test_validate_verdicts_tolerates_fences_and_prose(self):
        out = ai.validate_verdicts(
            'Sure!\n```json\n{"verdicts":[{"sender":"x@y.com","delete":true}]}\n```')
        self.assertTrue(out["x@y.com"]["delete"])

    def test_validate_verdicts_rejects_bad_json(self):
        with self.assertRaises(ValueError):
            ai.validate_verdicts("not json")

    def test_validate_verdicts_rejects_bad_schema(self):
        # "delete" must be a bool; a string that isn't bool-ish must fail.
        with self.assertRaises(ValueError):
            ai.validate_verdicts('{"verdicts":[{"sender":"a@b.com",'
                                 '"delete":"maybe"}]}')

    def test_validate_verdicts_ok(self):
        out = ai.validate_verdicts('{"verdicts":[{"sender":"A@B.com",'
                                   '"delete":true}]}')
        self.assertTrue(out["a@b.com"]["delete"])

    def test_evaluate_retries_then_succeeds(self):
        """evaluate() retries the model until it returns valid JSON."""
        replies = ["garbage", "still bad",
                   '{"verdicts":[{"sender":"x@y.com","delete":true}]}']

        class _Msg:
            def __init__(self, c): self.content = c

        class _Choice:
            def __init__(self, c): self.message = _Msg(c)

        class _Usage:
            prompt_tokens = 10
            completion_tokens = 5

        class _Resp:
            def __init__(self, c):
                self.choices = [_Choice(c)]
                self.usage = _Usage()

        calls = {"n": 0}

        def fake_completion(**kw):
            r = _Resp(replies[calls["n"]])
            calls["n"] += 1
            return r

        import sys
        import types
        fake = types.ModuleType("litellm")
        fake.completion = fake_completion
        sys.modules["litellm"] = fake
        try:
            report = {"senders": [{"sender": "x@y.com", "flagged": True,
                      "count": 1, "unread_ratio": 1.0, "per_week": 1,
                      "list_unsubscribe": True, "score": 9, "samples": []}]}
            ev = ai.evaluate(report, {"model": "test/m"}, max_retries=3)
            self.assertEqual(calls["n"], 3)
            self.assertTrue(ev["verdicts"]["x@y.com"]["delete"])
            self.assertEqual(ev["prompt_tokens"], 30)   # summed across attempts
        finally:
            del sys.modules["litellm"]

    def test_evaluate_batches_flagged_senders(self):
        """532-style large reports must be sent in batches, not one giant call."""
        import sys
        import types

        calls = {"n": 0, "batch_sizes": []}

        def fake_completion(**kw):
            # echo a verdict for each sender in this batch's user message
            calls["n"] += 1
            user = kw["messages"][1]["content"]
            import json as _j
            items = _j.loads(user.split("\n", 1)[1])
            calls["batch_sizes"].append(len(items))
            verdicts = [{"sender": it["sender"], "delete": True} for it in items]

            class _Resp:
                choices = [type("C", (), {"message": type(
                    "M", (), {"content": _j.dumps({"verdicts": verdicts})})()})()]
                usage = type("U", (), {"prompt_tokens": 1,
                                       "completion_tokens": 1})()
            return _Resp()

        fake = types.ModuleType("litellm")
        fake.completion = fake_completion
        sys.modules["litellm"] = fake
        try:
            senders = [{"sender": f"s{i}@x.com", "flagged": True, "count": 1,
                        "unread_ratio": 1.0, "per_week": 1,
                        "list_unsubscribe": True, "score": 9, "samples": []}
                       for i in range(5)]
            report = {"senders": senders}
            ev = ai.evaluate(report, {"model": "m"}, batch_size=2)
            self.assertEqual(calls["n"], 3)             # ceil(5/2) batches
            self.assertEqual(calls["batch_sizes"], [2, 2, 1])
            self.assertEqual(len(ev["verdicts"]), 5)    # all merged
        finally:
            del sys.modules["litellm"]

    def test_evaluate_skips_known_spam(self):
        """known_spam senders are NOT sent to the LLM but get a synthetic verdict."""
        import sys
        import types
        import json as _j

        seen = []

        def fake_completion(**kw):
            items = _j.loads(kw["messages"][1]["content"].split("\n", 1)[1])
            seen.extend(it["sender"] for it in items)
            verdicts = [{"sender": it["sender"], "delete": True} for it in items]

            class _Resp:
                choices = [type("C", (), {"message": type(
                    "M", (), {"content": _j.dumps({"verdicts": verdicts})})()})()]
                usage = type("U", (), {"prompt_tokens": 1,
                                       "completion_tokens": 1})()
            return _Resp()

        fake = types.ModuleType("litellm")
        fake.completion = fake_completion
        sys.modules["litellm"] = fake
        try:
            senders = [{"sender": f"s{i}@x.com", "flagged": True, "count": 1,
                        "unread_ratio": 1.0, "per_week": 1,
                        "list_unsubscribe": True, "score": 9, "samples": []}
                       for i in range(5)]
            ev = ai.evaluate({"senders": senders}, {"model": "m"},
                             known_spam={"s0@x.com", "S1@x.com"})  # case-insensitive
            # only the 3 unknown senders reached the model
            self.assertEqual(sorted(seen),
                             ["s2@x.com", "s3@x.com", "s4@x.com"])
            # but all 5 have a verdict; the known ones are synthetic deletes
            self.assertEqual(len(ev["verdicts"]), 5)
            self.assertTrue(ev["verdicts"]["s0@x.com"]["delete"])
            self.assertIn("saved spam", ev["verdicts"]["s1@x.com"]["reason"])
        finally:
            del sys.modules["litellm"]

    def test_evaluate_records_cost_per_batch(self):
        import sys
        import types

        def fake_completion(**kw):
            import json as _j
            user = kw["messages"][1]["content"]
            items = _j.loads(user.split("\n", 1)[1])
            verdicts = [{"sender": it["sender"], "delete": False} for it in items]

            class _Resp:
                choices = [type("C", (), {"message": type(
                    "M", (), {"content": _j.dumps({"verdicts": verdicts})})()})()]
                usage = type("U", (), {"prompt_tokens": 1000,
                                       "completion_tokens": 500})()
            return _Resp()

        fake = types.ModuleType("litellm")
        fake.completion = fake_completion
        sys.modules["litellm"] = fake
        recorded = []
        try:
            senders = [{"sender": f"s{i}@x.com", "flagged": True, "count": 1,
                        "unread_ratio": 1.0, "per_week": 1,
                        "list_unsubscribe": True, "score": 9, "samples": []}
                       for i in range(3)]
            cfg = {"model": "m", "track_costs": True,
                   "cost_input": 0.15, "cost_output": 0.60}
            ev = ai.evaluate({"senders": senders}, cfg, batch_size=2,
                             record_cost=lambda p, c, co: recorded.append((p, c, co)))
            self.assertEqual(len(recorded), 2)            # ceil(3/2) batches
            # per-batch cost logged; total matches the sum
            self.assertAlmostEqual(sum(r[2] for r in recorded), ev["cost"], places=6)
            self.assertEqual(ev["prompt_tokens"], 2000)   # 2 batches * 1000
        finally:
            del sys.modules["litellm"]

    def test_evaluate_stops_between_batches(self):
        import sys
        import types
        from imap_cleanup_tool.core import StopRequested

        def fake_completion(**kw):
            import json as _j

            class _Resp:
                choices = [type("C", (), {"message": type(
                    "M", (), {"content": _j.dumps({"verdicts": []})})()})()]
                usage = None
            return _Resp()

        fake = types.ModuleType("litellm")
        fake.completion = fake_completion
        sys.modules["litellm"] = fake
        try:
            senders = [{"sender": f"s{i}@x.com", "flagged": True, "count": 1,
                        "unread_ratio": 1.0, "per_week": 1,
                        "list_unsubscribe": True, "score": 9, "samples": []}
                       for i in range(4)]
            with self.assertRaises(StopRequested):
                ai.evaluate({"senders": senders}, {"model": "m"}, batch_size=2,
                            should_stop=lambda: True)
        finally:
            del sys.modules["litellm"]

    def test_evaluate_raises_after_max_retries(self):
        class _Msg:
            content = "never valid"

        class _Choice:
            message = _Msg()

        class _Resp:
            choices = [_Choice()]
            usage = None

        import sys
        import types
        fake = types.ModuleType("litellm")
        fake.completion = lambda **kw: _Resp()
        sys.modules["litellm"] = fake
        try:
            report = {"senders": [{"sender": "x@y.com", "flagged": True,
                      "count": 1, "unread_ratio": 1.0, "per_week": 1,
                      "list_unsubscribe": True, "score": 9, "samples": []}]}
            with self.assertRaises(RuntimeError):
                ai.evaluate(report, {"model": "test/m"}, max_retries=3)
        finally:
            del sys.modules["litellm"]

    def test_system_prompt_has_safeguards(self):
        system, _ = ai.build_messages({"senders": []})
        low = system.lower()
        for kw in ("order", "appointment", "medical", "security", "personal"):
            self.assertIn(kw, low)
        self.assertIn("STRICT JSON", system)

    def test_build_messages_only_flagged(self):
        report = {"senders": [
            {"sender": "spam@x.com", "flagged": True, "count": 5,
             "unread_ratio": 1.0, "per_week": 3, "list_unsubscribe": True,
             "score": 9, "samples": [{"subject": "Sale"}]},
            {"sender": "friend@x.com", "flagged": False, "count": 1,
             "unread_ratio": 0, "per_week": 0.1, "list_unsubscribe": False,
             "score": 1, "samples": []},
        ]}
        system, user = ai.build_messages(report)
        self.assertIn("STRICT JSON", system)
        self.assertIn("spam@x.com", user)
        self.assertNotIn("friend@x.com", user)


class ModelPreflightTests(unittest.TestCase):
    """check_model_ready() fails fast with a clear message before the scan."""

    def test_cloud_model_without_key_fails(self):
        with self.assertRaises(RuntimeError) as cm:
            ai.check_model_ready({"model": "gpt-4o-mini"})
        self.assertIn("API key", str(cm.exception))

    def test_cloud_model_with_key_ok(self):
        ai.check_model_ready({"model": "gpt-4o-mini", "api_key": "sk-x"})

    def test_cloud_model_with_env_key_ok(self):
        import os
        old = os.environ.get("OPENAI_API_KEY")
        os.environ["OPENAI_API_KEY"] = "sk-env"
        try:
            ai.check_model_ready({"model": "gpt-4o-mini"})
        finally:
            if old is None:
                os.environ.pop("OPENAI_API_KEY", None)
            else:
                os.environ["OPENAI_API_KEY"] = old

    def test_unknown_provider_not_blocked(self):
        ai.check_model_ready({"model": "some-weird/model"})

    def test_ollama_unreachable(self):
        with self.assertRaises(RuntimeError) as cm:
            ai.check_model_ready({"model": "ollama/llama3",
                                  "api_base": "http://127.0.0.1:1"})
        self.assertIn("Ollama", str(cm.exception))


class FriendlyErrorTests(unittest.TestCase):
    def test_missing_key_translated(self):
        e = ai._friendly_llm_error(
            Exception("OpenAIException - Missing credentials. Please pass an "
                      "api_key"), "gpt-4o-mini")
        self.assertIn("API key", str(e))

    def test_connection_translated(self):
        e = ai._friendly_llm_error(
            Exception("[WinError 10054] connection forcibly closed"),
            "ollama/llama3")
        self.assertIn("Ollama", str(e))

    def test_timeout_does_not_claim_server_is_unreachable(self):
        e = ai._friendly_llm_error(
            Exception("litellm.Timeout: Read timed out. Timeout passed=120.0"),
            "ollama/llama3")
        self.assertIn("did not respond before the timeout", str(e))
        self.assertNotIn("Could not reach", str(e))

    def test_timeout_does_not_retry_without_json_mode(self):
        model = mock.Mock()
        model.completion.side_effect = TimeoutError("Read timed out")
        with self.assertRaises(TimeoutError):
            ai._call_once(model, {"model": "ollama/llama3"})
        self.assertEqual(model.completion.call_count, 1)

    def test_json_mode_rejection_still_retries(self):
        model = mock.Mock()
        model.completion.side_effect = [ValueError("unsupported response_format"),
                                        "response"]
        self.assertEqual(ai._call_once(model, {"model": "test"}), "response")
        self.assertEqual(model.completion.call_count, 2)

    def test_evaluate_translates_auth_error(self):
        import sys
        import types

        def boom(**kw):
            raise Exception("OpenAIException - Missing credentials. Please pass "
                            "an api_key")

        fake = types.ModuleType("litellm")
        fake.completion = boom
        sys.modules["litellm"] = fake
        try:
            report = {"senders": [{"sender": "x@y.com", "flagged": True,
                      "count": 1, "unread_ratio": 1.0, "per_week": 1,
                      "list_unsubscribe": True, "score": 9, "samples": []}]}
            with self.assertRaises(RuntimeError) as cm:
                ai.evaluate(report, {"model": "gpt-4o-mini"}, max_retries=1)
            self.assertIn("API key", str(cm.exception))
        finally:
            del sys.modules["litellm"]


class EvaluationResumeTests(unittest.TestCase):
    def test_completed_batch_survives_failure_and_resumes_without_rebilling(self):
        import sys
        import tempfile
        import types
        from pathlib import Path
        from imap_cleanup_tool import llmcache

        senders = [{"sender": f"s{i}@x.com", "flagged": True, "count": 1,
                    "unread_ratio": 1.0, "per_week": 1,
                    "list_unsubscribe": True, "score": 9, "samples": []}
                   for i in range(3)]
        report = {"senders": senders}
        calls = []

        def evaluate_batch(_model, _kwargs, batch, _retries):
            calls.append([s["sender"] for s in batch])
            if len(calls) == 2:
                raise TimeoutError("timed out")
            return ({s["sender"]: {"delete": False} for s in batch}, 10, 5)

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(llmcache, "config_dir", return_value=Path(tmp)), \
                mock.patch.dict(sys.modules, {"litellm": types.ModuleType("litellm")}), \
                mock.patch.object(ai, "_evaluate_batch", side_effect=evaluate_batch):
            recorder = mock.Mock()
            cfg = {"model": "ollama/llama3"}
            with self.assertRaises(RuntimeError):
                ai.evaluate(report, cfg, batch_size=2, resume_account="mailbox",
                            record_cost=recorder)
            recorder.assert_called_once()
            recorder.reset_mock()
            result = ai.evaluate(report, cfg, batch_size=2,
                                 resume_account="mailbox", record_cost=recorder)
            self.assertEqual(calls, [
                ["s0@x.com", "s1@x.com"], ["s2@x.com"], ["s2@x.com"]])
            self.assertEqual(len(result["verdicts"]), 3)
            self.assertEqual(result["prompt_tokens"], 20)
            recorder.assert_called_once()
            calls.clear()
            recorder.reset_mock()
            ai.evaluate(report, cfg, batch_size=2, resume_account="mailbox",
                        record_cost=recorder)
            self.assertEqual(calls, [])
            recorder.assert_not_called()
            for account, model, base, subject in (
                    ("other", "ollama/llama3", "", ""),
                    ("mailbox", "ollama/other", "", ""),
                    ("mailbox", "ollama/llama3", "http://localhost:11435", ""),
                    ("mailbox", "ollama/llama3", "", "changed subject")):
                with self.subTest(account=account, model=model, base=base, subject=subject):
                    calls.clear()
                    senders[0]["samples"] = [{"subject": subject}] if subject else []
                    with mock.patch.object(ai, "_evaluate_batch",
                                           return_value=({}, 0, 0)) as changed:
                        ai.evaluate(report, {"model": model, "api_base": base},
                                    batch_size=2, resume_account=account)
                        self.assertGreater(changed.call_count, 0)

    def test_checkpoint_failure_stops_before_next_request(self):
        import sys
        import types
        from imap_cleanup_tool import llmcache

        sender = {"sender": "s@x.com", "flagged": True, "count": 1,
                  "unread_ratio": 1.0, "per_week": 1,
                  "list_unsubscribe": True, "score": 9, "samples": []}
        with mock.patch.dict(sys.modules, {"litellm": types.ModuleType("litellm")}), \
                mock.patch.object(llmcache, "LLMCache") as cache, \
                mock.patch.object(ai, "_evaluate_batch",
                                  return_value=({"s@x.com": {"delete": False}}, 1, 1)) as batch:
            cache.return_value.get.return_value = None
            cache.return_value.put.side_effect = RuntimeError("checkpoint failed")
            with self.assertRaisesRegex(RuntimeError, "checkpoint failed"):
                ai.evaluate({"senders": [sender, sender]},
                            {"model": "m"}, batch_size=1, resume_account="a")
            batch.assert_called_once()

    def test_stop_preserves_batch_and_disabled_resume_ignores_cache(self):
        import sys
        import tempfile
        import types
        from pathlib import Path
        from imap_cleanup_tool import llmcache

        senders = [{"sender": f"s{i}@x.com", "flagged": True, "count": 1,
                    "unread_ratio": 1.0, "per_week": 1,
                    "list_unsubscribe": True, "score": 9, "samples": []}
                   for i in range(2)]

        def evaluate_batch(_model, _kwargs, batch, _retries):
            return ({s["sender"]: {"delete": False} for s in batch}, 1, 1)

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(llmcache, "config_dir", return_value=Path(tmp)), \
                mock.patch.dict(sys.modules, {"litellm": types.ModuleType("litellm")}), \
                mock.patch.object(ai, "_evaluate_batch", side_effect=evaluate_batch) as batch:
            with self.assertRaises(core.StopRequested):
                ai.evaluate({"senders": senders}, {"model": "m"}, batch_size=1,
                            resume_account="a",
                            should_stop=mock.Mock(side_effect=[False, True]))
            batch.reset_mock()
            ai.evaluate({"senders": senders}, {"model": "m"}, batch_size=1,
                        resume_account="a")
            self.assertEqual(batch.call_args.args[2], [senders[1]])
            batch.assert_called_once()
            batch.reset_mock()
            ai.evaluate({"senders": senders}, {"model": "m"}, batch_size=1)
            self.assertEqual(batch.call_count, 2)


class ModelTimeoutTests(unittest.TestCase):
    def test_model_timeout_defaults_and_override(self):
        import sys
        import types

        sender = {"sender": "x@y.com", "flagged": True}
        fake = types.ModuleType("litellm")
        cases = [
            ({"model": "ollama/llama3"}, None, ai.LOCAL_LLM_TIMEOUT),
            ({"model": "gpt-4o-mini"}, None, ai.LLM_TIMEOUT),
            ({"model": "ollama/llama3"}, 45, 45),
        ]
        with mock.patch.dict(sys.modules, {"litellm": fake}):
            with mock.patch.object(ai, "_evaluate_batch",
                                   return_value=({}, 0, 0)) as batch:
                for cfg, timeout, expected in cases:
                    with self.subTest(model=cfg["model"], timeout=timeout):
                        ai.evaluate({"senders": [sender]}, cfg, timeout=timeout)
                        self.assertEqual(batch.call_args.args[1]["timeout"], expected)


class CliWeightTests(unittest.TestCase):
    def test_ai_scan_arguments_and_invalid_range(self):
        from imap_cleanup_tool import cli
        args = cli.parse_args([
            "--ai-cleanup", "--ai-max-messages", "12",
            "--ai-cycle-size", "6", "--ai-no-resume",
            "--ai-start-date", "2026-12-10", "--ai-end-date", "2026-12-11"])
        self.assertEqual((args.ai_max_messages, args.ai_start_date, args.ai_end_date),
                         (12, date(2026, 12, 10), date(2026, 12, 11)))
        self.assertEqual(args.ai_cycle_size, 6)
        self.assertFalse(args.ai_resume_downloads)
        with mock.patch.object(core, "connect") as connect, \
                mock.patch("builtins.print"):
            self.assertEqual(cli.main([
                "--ai-cleanup", "--ai-start-date", "2026-12-12",
                "--ai-end-date", "2026-12-11"]), 2)
            connect.assert_not_called()

    def test_parse_weights_ok(self):
        from imap_cleanup_tool.cli import _parse_ai_weights
        out = _parse_ai_weights(["unread_ratio=4", "bulk=2.5"])
        self.assertEqual(out, {"unread_ratio": 4.0, "bulk": 2.5})

    def test_parse_weights_empty(self):
        from imap_cleanup_tool.cli import _parse_ai_weights
        self.assertEqual(_parse_ai_weights([]), {})

    def test_parse_weights_bad_key(self):
        from imap_cleanup_tool.cli import _parse_ai_weights
        with self.assertRaises(SystemExit):
            _parse_ai_weights(["nope=1"])

    def test_parse_weights_bad_value(self):
        from imap_cleanup_tool.cli import _parse_ai_weights
        with self.assertRaises(SystemExit):
            _parse_ai_weights(["bulk=high"])

    def test_parse_weights_no_equals(self):
        from imap_cleanup_tool.cli import _parse_ai_weights
        with self.assertRaises(SystemExit):
            _parse_ai_weights(["bulk"])


if __name__ == "__main__":
    unittest.main()
