"""Tests for the move-to-folder feature: core ops (with a fake IMAP) + CLI."""

import unittest

from imap_cleanup_tool import cli, core


class FakeConn:
    """A minimal stand-in for imaplib.IMAP4 recording the commands it gets."""

    def __init__(self, capabilities=()):
        self.capabilities = capabilities
        self.calls = []
        self.create_status = "OK"
        self.create_data = [b"done"]

    def uid(self, *args):
        self.calls.append(args)
        if args and args[0] == "SEARCH":
            return ("OK", [b"1 2 3"])      # pretend the folder has 3 messages
        return ("OK", [b"1"])

    def select(self, name, readonly=False):
        self.calls.append(("SELECT", name, readonly))
        return ("OK", [b"3"])

    def expunge(self):
        self.calls.append(("EXPUNGE",))
        return ("OK", [b""])

    def create(self, name):
        self.calls.append(("CREATE", name))
        return (self.create_status, self.create_data)

    def subscribe(self, name):
        self.calls.append(("SUBSCRIBE", name))
        return ("OK", [b""])

    def unsubscribe(self, name):
        self.calls.append(("UNSUBSCRIBE", name))
        return ("OK", [b""])

    def delete(self, name):
        self.calls.append(("DELETE", name))
        return ("OK", [b"deleted"])

    def list(self):
        return ("OK", [
            rb'(\HasNoChildren) "/" "INBOX"',
            rb'(\HasNoChildren \Trash) "/" "[Gmail]/Trash"',
            rb'(\HasNoChildren) "/" "Archive2025"',
        ])


class MoveUidsTests(unittest.TestCase):
    def test_uses_move_when_capability_present(self):
        conn = FakeConn(capabilities=("IMAP4REV1", "MOVE"))
        n = core.move_uids(conn, [b"1", b"2"], "Archive", batch_size=500)
        self.assertEqual(n, 2)
        cmds = [c[0] for c in conn.calls]
        self.assertIn("MOVE", cmds)
        self.assertNotIn("COPY", cmds)
        self.assertNotIn("EXPUNGE", cmds)   # MOVE needs no expunge

    def test_falls_back_to_copy_delete_expunge(self):
        conn = FakeConn(capabilities=("IMAP4REV1",))   # no MOVE
        n = core.move_uids(conn, [b"1", b"2"], "Archive", batch_size=500)
        self.assertEqual(n, 2)
        cmds = [c[0] for c in conn.calls]
        self.assertIn("COPY", cmds)
        self.assertIn("STORE", cmds)
        self.assertIn("EXPUNGE", cmds)


class FlagSpamTests(unittest.TestCase):
    def test_moves_one_per_sender(self):
        conn = FakeConn(capabilities=("IMAP4REV1", "MOVE"))
        moved, hit = core.flag_senders_as_spam(
            conn, "INBOX", {"a@x.com", "b@y.com"}, "[Gmail]/Spam", per_sender=1)
        self.assertEqual(hit, {"a@x.com", "b@y.com"})   # both senders had mail
        self.assertEqual(moved, 2)      # one message each

    def test_per_sender_none_moves_all(self):
        conn = FakeConn(capabilities=("IMAP4REV1", "MOVE"))
        moved, hit = core.flag_senders_as_spam(
            conn, "INBOX", {"a@x.com"}, "Spam", per_sender=None)
        self.assertEqual(hit, {"a@x.com"})
        self.assertEqual(moved, 3)      # all three messages (SEARCH -> 1 2 3)

    def test_dry_run_moves_nothing(self):
        conn = FakeConn(capabilities=("IMAP4REV1", "MOVE"))
        moved, hit = core.flag_senders_as_spam(
            conn, "INBOX", {"a@x.com"}, "Spam", per_sender=1, dry_run=True)
        self.assertEqual((moved, hit), (1, {"a@x.com"}))
        self.assertNotIn("MOVE", [c[0] for c in conn.calls])

    def test_special_folder_by_flag(self):
        conn = FakeConn()
        self.assertEqual(core.special_folder(conn, "\\Trash"), "[Gmail]/Trash")
        self.assertIsNone(core.special_folder(conn, "\\Junk"))


class StatefulSpamConn:
    """A stateful fake IMAP: tracks inbox/junk so the move-then-delete sequence
    can be verified (used to prove 'delete mode' keeps one msg per sender in Spam)."""

    def __init__(self, inbox):
        # inbox: {uid_bytes: sender_str}
        self.inbox = dict(inbox)
        self.junk = {}                 # uid -> sender, after a MOVE
        self.deleted = set()           # uids flagged \Deleted, removed on expunge
        self.capabilities = ("IMAP4REV1", "MOVE")

    def select(self, name, readonly=False):
        return ("OK", [str(len(self.inbox)).encode()])

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            if len(args) >= 3 and args[1] == "FROM":
                term = args[2].strip('"').lower()
                hits = [u for u, s in self.inbox.items() if term in s.lower()]
            else:                      # SEARCH ALL
                hits = list(self.inbox)
            return ("OK", [b" ".join(sorted(hits, key=int)) or None])
        if cmd == "MOVE":              # (ids, dest) -> inbox -> junk
            for u in args[0].split(b","):
                if u in self.inbox:
                    self.junk[u] = self.inbox.pop(u)
            return ("OK", [b""])
        if cmd == "STORE":             # flag \Deleted (or Gmail label)
            for u in args[0].split(b","):
                if u in self.inbox:
                    self.deleted.add(u)
            return ("OK", [b""])
        if cmd == "FETCH":
            return ("OK", [(b"1 (UID %s BODY[HEADER.FIELDS (FROM)] {1}" % u,
                            b"From: " + self.inbox[u].encode() + b"\r\n")
                           for u in args[0].split(b",") if u in self.inbox])
        return ("OK", [b""])

    def expunge(self):
        for u in list(self.deleted):
            self.inbox.pop(u, None)
        self.deleted.clear()
        return ("OK", [b""])


class SpamFlagDeleteSequenceTests(unittest.TestCase):
    def test_delete_mode_keeps_one_per_sender_in_spam(self):
        conn = StatefulSpamConn({
            b"1": "a@x.com", b"2": "a@x.com", b"3": "a@x.com",  # 3 from a
            b"4": "b@y.com",                                    # 1 from b
        })
        addrs = {"a@x.com", "b@y.com"}
        # 1) flag-as-spam moves ONE newest message per sender to Junk
        moved, hit = core.flag_senders_as_spam(
            conn, "INBOX", addrs, "[Gmail]/Spam", per_sender=1)
        self.assertEqual((moved, hit), (2, {"a@x.com", "b@y.com"}))  # one per sender
        # 2) delete the rest (non-Gmail -> flag + expunge)
        deleted = core.process_folder(
            conn, "INBOX", addresses=addrs, dry_run=False, expunge=True,
            scan_mode="search")
        # every sender that had mail now has >= 1 message in Spam
        self.assertEqual(set(conn.junk.values()), {"a@x.com", "b@y.com"})
        self.assertEqual(len(conn.junk), 2)            # exactly one each
        self.assertEqual(deleted, 2)                   # the other two a@x msgs
        self.assertEqual(conn.inbox, {})               # inbox cleared

    def test_progress_reports_each_sender_and_delete_batch(self):
        conn = StatefulSpamConn({
            b"1": "a@x.com", b"2": "a@x.com", b"3": "a@x.com", b"4": "b@y.com"})
        addrs = {"a@x.com", "b@y.com"}
        events: list[dict] = []
        core.flag_senders_as_spam(conn, "INBOX", addrs, "Junk", per_sender=1,
                                  progress=events.append)
        core.process_folder(conn, "INBOX", addresses=addrs, dry_run=False,
                            expunge=True, scan_mode="search",
                            progress=events.append)
        reports = [(e["index"], e["total"], e["sender"])
                   for e in events if e["phase"] == "report"]
        self.assertEqual(reports, [(1, 2, "a@x.com"), (2, 2, "b@y.com")])
        searches = [e["sender"] for e in events if e["phase"] == "search"]
        self.assertEqual(sorted(searches), ["a@x.com", "b@y.com"])
        deletes = [(e["index"], e["total"]) for e in events if e["phase"] == "expunge"]
        self.assertEqual(deletes[0], (0, 2))
        self.assertEqual(deletes[-1], (2, 2))


class SearchMissConn(StatefulSpamConn):
    """Outlook.com-like: SEARCH FROM finds nothing, but the From headers are right."""

    def __init__(self, inbox):
        super().__init__(inbox)
        self.selected: list[str] = []

    def select(self, name, readonly=False):
        self.selected.append(name)
        return super().select(name, readonly)

    def uid(self, cmd, *args):
        if cmd == "SEARCH" and len(args) >= 3 and args[1] == "FROM":
            return ("OK", [None])
        return super().uid(cmd, *args)


class HeaderMatchTests(unittest.TestCase):
    def test_spam_flag_and_delete_find_mail_that_search_misses(self):
        conn = SearchMissConn({b"1": "a@x.com", b"2": "a@x.com", b"3": "c@z.com"})
        moved, hit = core.flag_senders_as_spam(
            conn, "INBOX", {"a@x.com"}, "Junk", per_sender=1, match_headers=True)
        self.assertEqual((moved, hit), (1, {"a@x.com"}))
        count = core.process_folder(conn, "INBOX", addresses={"a@x.com"},
                                    dry_run=True, count_only=True,
                                    scan_mode="full")
        self.assertEqual(count, 1)
        self.assertEqual(core.process_folder(
            conn, "INBOX", addresses={"a@x.com"}, dry_run=True,
            count_only=True, scan_mode="search"), 0)

    def test_spam_flag_keeps_the_rule_scope_and_exclude(self):
        class RuleConn(SearchMissConn):
            def uid(self, cmd, *args):
                if cmd == "SEARCH" and args[1:] == ("SUBJECT", '"sale"'):
                    return ("OK", [b"1"])          # the rule matches uid 1 only
                return super().uid(cmd, *args)
        conn = RuleConn({b"1": "a@x.com", b"2": "a@x.com", b"3": "b@y.com"})
        moved, hit = core.flag_senders_as_spam(
            conn, "INBOX", {"a@x.com", "b@y.com"}, "Junk", per_sender=1,
            match_headers=True, within_search='SUBJECT "sale"')
        # Without the scope, the newest a@x.com message (uid 2) and b@y.com move.
        self.assertEqual((moved, hit), (1, {"a@x.com"}))
        self.assertEqual(conn.junk, {b"1": "a@x.com"})
        conn = SearchMissConn({b"1": "a@x.com", b"3": "b@y.com"})
        moved, hit = core.flag_senders_as_spam(
            conn, "INBOX", {"a@x.com", "b@y.com"}, "Junk", per_sender=1,
            match_headers=True, exclude={"@y.com"})
        self.assertEqual((moved, hit), (1, {"a@x.com"}))
        self.assertEqual(conn.junk, {b"1": "a@x.com"})

    def test_word_target_keeps_brand_subdomain_mail(self):
        # "nextdoor" has no dot: it is a brand word, not a whole domain.
        conn = StatefulSpamConn({b"1": "reply@rs.email.nextdoor.com",
                                 b"2": "a@notnextdoor.com"})
        conn.select("INBOX")
        uids = core.search_targets(conn, set(), {"nextdoor"})
        self.assertEqual(uids, {b"1"})

    def test_full_scan_reports_progress_and_found(self):
        conn = SearchMissConn({b"1": "a@x.com", b"2": "b@y.com", b"3": "a@x.com"})
        events: list[dict] = []
        n = core.process_folder(conn, "INBOX", addresses={"a@x.com"},
                                dry_run=True, count_only=True, scan_mode="full",
                                batch_size=1, progress=events.append)
        self.assertEqual(n, 2)
        scans = [(e["index"], e["total"]) for e in events if e["phase"] == "scan"]
        self.assertEqual(scans[:4], [(0, 3), (1, 3), (2, 3), (3, 3)])
        self.assertEqual(events[-1]["found"], 2)

    def test_unique_folders_merges_inbox_spellings(self):
        self.assertEqual(core.unique_folders(["Inbox", "UNCC", "INBOX", "UNCC", ""]),
                         ["INBOX", "UNCC"])

    def test_ai_report_scans_a_repeated_folder_once(self):
        conn = SearchMissConn({})
        core.build_ai_report(conn, ["INBOX", "Inbox"])
        self.assertEqual(len(conn.selected), 1)


class ExchangeLikeConn(StatefulSpamConn):
    """Outlook.com-like fake: has a \\Trash folder named 'Deleted', a plain
    \\Deleted flag never removes mail, and a full-address SEARCH FROM misses
    senders whose From header has a display name."""

    def __init__(self, inbox):
        super().__init__(inbox)
        self.moved_to: dict[bytes, str] = {}

    def list(self):
        return ("OK", [rb'(\HasNoChildren) "/" "Inbox"',
                       rb'(\HasNoChildren \Trash) "/" "Deleted"'])

    def uid(self, cmd, *args):
        if cmd == "SEARCH" and args.count("FROM") == 2:      # split search
            local, domain = args[2].strip('"'), args[4].strip('"')
            hits = [u for u, s in self.inbox.items()
                    if local in s.lower() and domain in s.lower()]
            return ("OK", [b" ".join(sorted(hits, key=int)) or None])
        if cmd == "SEARCH" and len(args) >= 3 and "@" in args[2]:
            term = args[2].strip('"').lower()
            hits = [u for u, s in self.inbox.items()
                    if term in s.lower() and "<" not in s]
            return ("OK", [b" ".join(sorted(hits, key=int)) or None])
        if cmd == "FETCH":
            return ("OK", [(b"%s (UID %s BODY[HEADER.FIELDS (FROM)] {9}" % (u, u),
                            f"From: {self.inbox[u]}\r\n".encode())
                           for u in args[0].split(b",") if u in self.inbox])
        if cmd == "MOVE":
            for u in args[0].split(b","):
                self.moved_to[u] = args[1]
        return super().uid(cmd, *args)

    def expunge(self):
        self.deleted.clear()           # a plain \Deleted flag removes nothing
        return ("OK", [b""])


class ExchangeDeleteTests(unittest.TestCase):
    def test_delete_moves_mail_to_the_deleted_folder(self):
        conn = ExchangeLikeConn({b"1": "a@x.com", b"2": "a@x.com", b"3": "c@z.com"})
        n = core.process_folder(conn, "Inbox", addresses={"a@x.com"},
                                dry_run=False, scan_mode="search")
        self.assertEqual(n, 2)
        self.assertEqual(conn.moved_to, {b"1": '"Deleted"', b"2": '"Deleted"'})
        self.assertEqual(list(conn.inbox), [b"3"])

    def test_split_search_finds_sender_full_search_misses(self):
        conn = ExchangeLikeConn({
            b"1": '"WV Living" <info@newsouthmediainc.com>',
            b"2": '"Other" <info@other.com>',
            b"3": '"Look-alike" <info@newsouthmediainc.com.example.net>'})
        found = core.search_targets(conn, {"info@newsouthmediainc.com"}, set())
        self.assertEqual(found, {b"1"})


class CreateFolderTests(unittest.TestCase):
    def test_create_ok(self):
        conn = FakeConn()
        msg = core.create_folder(conn, "Receipts")
        self.assertIn("Created", msg)
        self.assertIn(("CREATE", '"Receipts"'), conn.calls)

    def test_already_exists_is_tolerated(self):
        conn = FakeConn()
        conn.create_status = "NO"
        conn.create_data = [b"[ALREADYEXISTS] Duplicate folder name Receipts"]
        msg = core.create_folder(conn, "Receipts")
        self.assertIn("already exists", msg)

    def test_empty_name_rejected(self):
        with self.assertRaises(core.imaplib.IMAP4.error):
            core.create_folder(FakeConn(), "   ")


class MoveAllTests(unittest.TestCase):
    """Move with no target list / rule moves every message (search ALL)."""

    def test_move_all_moves_every_message(self):
        conn = FakeConn(capabilities=("MOVE",))
        n = core.process_folder(conn, "INBOX", search_argument="ALL",
                                move=True, dest_folder="Archive", dry_run=False)
        self.assertEqual(n, 3)
        self.assertTrue(any(c[0] == "MOVE" for c in conn.calls))

    def test_move_all_dry_run_counts_without_moving(self):
        conn = FakeConn(capabilities=("MOVE",))
        n = core.process_folder(conn, "INBOX", search_argument="ALL",
                                move=True, dest_folder="Archive", dry_run=True)
        self.assertEqual(n, 3)
        self.assertFalse(any(c[0] == "MOVE" for c in conn.calls))

    def test_count_only_does_not_act(self):
        conn = FakeConn(capabilities=("MOVE",))
        n = core.process_folder(conn, "INBOX", search_argument="ALL",
                                count_only=True, dry_run=True)
        self.assertEqual(n, 3)
        self.assertFalse(any(c[0] in ("MOVE", "COPY", "STORE")
                             for c in conn.calls))

    def test_move_into_self_is_skipped(self):
        conn = FakeConn(capabilities=("MOVE",))
        n = core.process_folder(conn, "Archive", search_argument="ALL",
                                move=True, dest_folder="Archive", dry_run=False)
        self.assertEqual(n, 0)
        self.assertFalse(any(c[0] == "MOVE" for c in conn.calls))

    def test_same_mailbox_inbox_case_insensitive(self):
        self.assertTrue(core._same_mailbox("inbox", "INBOX"))
        self.assertTrue(core._same_mailbox("Archive", "Archive"))
        self.assertFalse(core._same_mailbox("Archive", "Other"))


class BatchExpungeConn:
    """Fake IMAP that CHOKES on a single huge EXPUNGE (like the real server did)
    but succeeds when the work is expunged in small batches."""

    def __init__(self, n, uidplus=True):
        self.mailbox = {str(i).encode() for i in range(1, n + 1)}
        self.capabilities = (("IMAP4REV1", "UIDPLUS") if uidplus
                             else ("IMAP4REV1",))
        self.flagged = set()
        self.uid_expunge_batches = []
        self.plain_expunge_calls = 0

    def select(self, name, readonly=False):
        return ("OK", [str(len(self.mailbox)).encode()])

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            pool = self.flagged if "DELETED" in args else self.mailbox
            return ("OK", [b" ".join(sorted(pool, key=int)) or None])
        if cmd == "STORE":
            for u in args[0].split(b","):
                if u in self.mailbox:
                    if args[1] == "-FLAGS":
                        self.flagged.discard(u)
                    else:
                        self.flagged.add(u)
            return ("OK", [b""])
        if cmd == "EXPUNGE":                       # UIDPLUS: only these UIDs
            batch = args[0].split(b",")
            self.uid_expunge_batches.append(len(batch))
            for u in batch:
                if u in self.flagged:
                    self.mailbox.discard(u)
                    self.flagged.discard(u)
            return ("OK", [b""])
        return ("OK", [b""])

    def expunge(self):                             # plain: all flagged at once
        self.plain_expunge_calls += 1
        if len(self.flagged) > core.UID_CHUNK_SIZE:
            raise core.imaplib.IMAP4.error("command: EXPUNGE => System Error")
        for u in list(self.flagged):
            self.mailbox.discard(u)
        self.flagged.clear()
        return ("OK", [b""])


class BatchExpungeTests(unittest.TestCase):
    """A large empty/expunge must not rely on one giant EXPUNGE."""

    def test_empty_folder_uidplus_uses_uid_expunge_per_batch(self):
        conn = BatchExpungeConn(1200, uidplus=True)
        removed = core.empty_folder(conn, "[Gmail]/Trash", dry_run=False)
        self.assertEqual(removed, 1200)
        self.assertEqual(conn.mailbox, set())            # nothing left behind
        self.assertEqual(conn.uid_expunge_batches, [500, 500, 200])
        self.assertEqual(conn.plain_expunge_calls, 0)    # never the giant one

    def test_empty_folder_non_uidplus_expunges_incrementally(self):
        conn = BatchExpungeConn(1200, uidplus=False)
        # The old code flagged all 1200 then EXPUNGEd once -> would raise here.
        removed = core.empty_folder(conn, "INBOX", dry_run=False)
        self.assertEqual(removed, 1200)
        self.assertEqual(conn.mailbox, set())
        self.assertEqual(conn.plain_expunge_calls, 3)    # one per <=500 batch

    def test_process_folder_expunge_is_batched(self):
        conn = BatchExpungeConn(1200, uidplus=False)
        n = core.process_folder(conn, "INBOX", search_argument="ALL",
                                dry_run=False, expunge=True, scan_mode="search")
        self.assertEqual(n, 1200)
        self.assertEqual(conn.mailbox, set())

    def test_empty_folder_honors_batch_size(self):
        conn = BatchExpungeConn(1200, uidplus=True)
        removed = core.empty_folder(conn, "[Gmail]/Trash", dry_run=False,
                                    batch_size=300)
        self.assertEqual(removed, 1200)
        self.assertEqual(conn.uid_expunge_batches, [300, 300, 300, 300])


class ScopedExpungeTests(unittest.TestCase):
    """Expunge must never remove a message the tool did not flag."""

    def test_non_uidplus_expunge_keeps_other_deleted_messages(self):
        conn = BatchExpungeConn(5, uidplus=False)
        conn.flagged = {b"1"}                      # flagged by another client
        conn.uid("STORE", b"2,3", "+FLAGS", r"(\Deleted)")
        core.expunge_only(conn, [b"2", b"3"])
        self.assertEqual(conn.mailbox, {b"1", b"4", b"5"})
        self.assertEqual(conn.flagged, {b"1"})     # its flag is put back

    def test_uidplus_expunge_names_only_our_uids(self):
        conn = BatchExpungeConn(5, uidplus=True)
        conn.flagged = {b"1"}
        conn.uid("STORE", b"2", "+FLAGS", r"(\Deleted)")
        core.expunge_only(conn, [b"2"])
        self.assertEqual(conn.mailbox, {b"1", b"3", b"4", b"5"})
        self.assertEqual(conn.plain_expunge_calls, 0)

    def test_safe_logout_never_closes(self):
        calls = []

        class Conn:
            def close(self):
                calls.append("close")

            def logout(self):
                calls.append("logout")

        core.safe_logout(Conn())
        self.assertEqual(calls, ["logout"])


class RuleScopeTests(unittest.TestCase):
    def test_within_search_limits_deletes_to_the_rule(self):
        conn = BatchExpungeConn(5, uidplus=True)
        real = core.search_rule

        def fake(c, arg, *a, **k):
            if arg == "SCOPE":
                return [b"2", b"3"]
            return real(c, arg, *a, **k)

        from unittest import mock
        with mock.patch.object(core, "search_rule", side_effect=fake):
            n = core.process_folder(conn, "INBOX", search_argument="ALL",
                                    dry_run=False, expunge=True,
                                    scan_mode="search", within_search="SCOPE")
        self.assertEqual(n, 2)
        self.assertEqual(conn.mailbox, {b"1", b"4", b"5"})


class FromFetchConn:
    """Answers a header FETCH with a fixed From address for each UID."""

    def __init__(self, senders):
        self.senders = senders

    def uid(self, cmd, *args):
        rows = []
        for u in args[0].split(b","):
            head = f"From: X <{self.senders[u]}>\r\n\r\n".encode()
            rows.append((b"1 (UID " + u + b" BODY[HEADER.FIELDS (FROM)] {9}",
                         head))
            rows.append(b")")
        return ("OK", rows)


class RealSenderMatchTests(unittest.TestCase):
    def test_substring_from_matches_are_dropped(self):
        conn = FromFetchConn({b"1": "a@x.com", b"2": "a@notx.com",
                              b"3": "a@x.com.evil.net", b"4": "a@sub.x.com"})
        kept = core._keep_real_sender_matches(
            conn, {b"1", b"2", b"3", b"4"}, set(), {"x.com"}, set())
        self.assertEqual(kept, {b"1", b"4"})

    def test_address_target_drops_longer_local_part(self):
        conn = FromFetchConn({b"1": "bob@x.com", b"2": "notbob@x.com"})
        kept = core._keep_real_sender_matches(
            conn, {b"1", b"2"}, {"bob@x.com"}, set(), set())
        self.assertEqual(kept, {b"1"})


class DeleteFolderTests(unittest.TestCase):
    def test_protected_set_detection(self):
        prot = core.protected_folder_names(FakeConn())
        self.assertIn("INBOX", prot)
        self.assertIn("[Gmail]/Trash", prot)        # has \Trash special-use flag
        self.assertNotIn("Archive2025", prot)

    def test_delete_normal_ok(self):
        conn = FakeConn()
        msg = core.delete_folder(conn, "Archive2025")
        self.assertIn("Deleted", msg)
        self.assertIn(("DELETE", '"Archive2025"'), conn.calls)
        # must deselect (park on INBOX, read-only) before deleting
        self.assertIn(("SELECT", "INBOX", True), conn.calls)

    def test_delete_protected_refused(self):
        with self.assertRaises(ValueError):
            core.delete_folder(FakeConn(), "[Gmail]/Trash")

    def test_delete_inbox_refused(self):
        with self.assertRaises(ValueError):
            core.delete_folder(FakeConn(), "INBOX")


class CliArgsTests(unittest.TestCase):
    def test_move_flags_parse(self):
        args = cli.parse_args(["--move", "--dest-folder", "Archive",
                               "--targets", "t.txt"])
        self.assertTrue(args.move)
        self.assertEqual(args.dest_folder, "Archive")

    def test_create_folder_flag_parses(self):
        args = cli.parse_args(["--create-folder", "Receipts"])
        self.assertEqual(args.create_folder, "Receipts")

    def test_delete_folder_flag_parses(self):
        args = cli.parse_args(["--delete-folder", "Receipts"])
        self.assertEqual(args.delete_folder, "Receipts")

    def test_exclude_flag_parses(self):
        args = cli.parse_args(["--targets", "t.txt", "--exclude", "a@b.com",
                               "--exclude", "@c.org"])
        self.assertEqual(args.exclude, ["a@b.com", "@c.org"])

    def test_ai_cleanup_flags_parse(self):
        args = cli.parse_args(["--ai-cleanup", "--ai-model", "gpt",
                               "--ai-threshold", "7", "--ai-sample", "8"])
        self.assertTrue(args.ai_cleanup)
        self.assertEqual(args.ai_model, "gpt")
        self.assertEqual(args.ai_threshold, 7.0)
        self.assertEqual(args.ai_sample, 8)


if __name__ == "__main__":
    unittest.main()
