"""Tests for the pending store: resume a real run after a dropped connection."""

import tempfile
import unittest
from pathlib import Path

from imap_cleanup_tool import core
from imap_cleanup_tool.pending import PendingStore


class FlakyConn:
    """A fake IMAP folder that can drop the connection after N STOREs."""

    def __init__(self, uids, uidvalidity="7", fail_after=None):
        self.existing = list(uids)
        self.uidvalidity = uidvalidity
        self.fail_after = fail_after
        self.stores = []
        self.capabilities = ("IMAP4REV1",)

    def select(self, name, readonly=False):
        return ("OK", [str(len(self.existing)).encode()])

    def list(self):
        return ("OK", [])

    def response(self, code):
        return (code, [self.uidvalidity.encode()])

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            if len(args) >= 3 and args[1] == "UID":
                wanted = set(args[2].encode().split(b","))
                hit = [u for u in self.existing if u in wanted]
            else:
                hit = list(self.existing)
            return ("OK", [b" ".join(hit)])
        if cmd == "STORE":
            if self.fail_after is not None and len(self.stores) >= self.fail_after:
                raise OSError("[WinError 10054] connection forcibly closed")
            chunk = args[0].split(b",")
            self.stores.append(chunk)
            self.existing = [u for u in self.existing if u not in chunk]
            return ("OK", [b""])
        return ("OK", [b""])


UIDS = [str(i).encode() for i in range(1, 11)]


class PendingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = PendingStore(Path(self.tmp.name) / "p.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, conn, **kw):
        return core.process_folder(
            conn, "INBOX", search_argument="ALL", dry_run=False, batch_size=3,
            account="me@x", pending=self.store, **kw)

    def test_drop_keeps_unfinished_and_resume_finishes(self):
        conn = FlakyConn(UIDS, fail_after=2)
        with self.assertRaises(OSError):
            self._run(conn)
        # Two batches of 3 finished; 4 messages stay saved.
        self.assertEqual(self.store.summary("me@x")["total"], 4)

        conn.fail_after = None
        done = core.resume_pending(conn, self.store, "me@x", batch_size=3)
        self.assertEqual(done, 4)
        self.assertEqual(conn.existing, [])
        self.assertEqual(self.store.summary("me@x")["total"], 0)

    def test_resume_skips_gone_messages(self):
        conn = FlakyConn(UIDS, fail_after=1)
        with self.assertRaises(OSError):
            self._run(conn)
        conn.existing.remove(b"10")          # deleted elsewhere meanwhile
        conn.fail_after = None
        done = core.resume_pending(conn, self.store, "me@x", batch_size=50)
        self.assertEqual(done, 6)
        self.assertNotIn(b"10", [u for c in conn.stores for u in c])

    def test_resume_drops_folder_with_new_uidvalidity(self):
        conn = FlakyConn(UIDS, fail_after=0)
        with self.assertRaises(OSError):
            self._run(conn)
        conn.uidvalidity = "8"
        conn.fail_after = None
        self.assertEqual(core.resume_pending(conn, self.store, "me@x"), 0)
        self.assertEqual(conn.stores, [])
        self.assertEqual(self.store.summary("me@x")["total"], 0)

    def test_finished_stopped_and_dry_runs_leave_nothing(self):
        self._run(FlakyConn(UIDS))
        self.assertEqual(self.store.summary("me@x")["total"], 0)

        with self.assertRaises(core.StopRequested):
            core.process_folder(
                FlakyConn(UIDS), "INBOX", search_argument="ALL", dry_run=False,
                batch_size=3, account="me@x", pending=self.store,
                should_stop=lambda: True)
        self.assertEqual(self.store.summary("me@x")["total"], 0)

        core.process_folder(FlakyConn(UIDS), "INBOX", search_argument="ALL",
                            dry_run=True, account="me@x", pending=self.store)
        self.assertEqual(self.store.summary("me@x")["total"], 0)


if __name__ == "__main__":
    unittest.main()
