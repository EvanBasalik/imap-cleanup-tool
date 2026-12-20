"""Persistent list of matched messages that a real run has not finished yet.

A real (non dry-run) cleanup first finds the matching UIDs, then deletes or
moves them in batches. If the mailbox connection drops or the web session times
out in the middle, the matched UIDs were lost and a retry had to match again
(for AI Cleanup: ask the LLM again). This store keeps the matched UIDs on disk
before the first batch, and removes each batch when the server accepts it. On
the next connect the remainder can be resumed - or discarded.

UIDs are only valid with the same folder ``UIDVALIDITY``, so the key includes it
and a resume skips a folder whose ``UIDVALIDITY`` changed. Stdlib only.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from .headercache import canon_folder, db_path

ACTIONS = ("delete", "expunge", "gmail_trash", "move")


class PendingStore:
    """Per-(account, folder, uidvalidity, uid) store of unfinished actions."""

    def __init__(self, path: Path | None = None):
        self._path = path or db_path()
        self._init()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS pending ("
                " account TEXT NOT NULL,"
                " folder TEXT NOT NULL,"
                " uidvalidity TEXT NOT NULL,"
                " uid TEXT NOT NULL,"
                " action TEXT NOT NULL,"
                " dest TEXT NOT NULL DEFAULT '',"
                " created REAL NOT NULL,"
                " PRIMARY KEY (account, folder, uidvalidity, uid))")
            conn.commit()
        finally:
            conn.close()

    def add(self, account: str, folder: str, uidvalidity: str, action: str,
            uids: list[str], dest: str = "") -> None:
        """Record ``uids`` as waiting for ``action`` (replaces older rows)."""
        if action not in ACTIONS:
            raise ValueError(f"Unknown pending action: {action!r}")
        if not uids:
            return
        folder = canon_folder(folder)
        now = time.time()
        conn = self._connect()
        try:
            conn.executemany(
                "INSERT OR REPLACE INTO pending"
                " (account, folder, uidvalidity, uid, action, dest, created)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(account, folder, uidvalidity, u, action, dest or "", now)
                 for u in uids])
            conn.commit()
        finally:
            conn.close()

    def remove(self, account: str, folder: str, uidvalidity: str,
               uids: list[str]) -> None:
        """Forget ``uids`` (the server finished them)."""
        if not uids:
            return
        folder = canon_folder(folder)
        conn = self._connect()
        try:
            for i in range(0, len(uids), 400):
                chunk = uids[i:i + 400]
                ph = ",".join("?" * len(chunk))
                conn.execute(
                    f"DELETE FROM pending WHERE account=? AND folder=? "
                    f"AND uidvalidity=? AND uid IN ({ph})",
                    (account, folder, uidvalidity, *chunk))
            conn.commit()
        finally:
            conn.close()

    def groups(self, account: str) -> list[dict]:
        """Pending work as ``[{folder, uidvalidity, action, dest, uids}]``."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT folder, uidvalidity, action, dest, uid FROM pending "
                "WHERE account=? ORDER BY folder, uidvalidity, action, dest",
                (account,)).fetchall()
        finally:
            conn.close()
        out: dict[tuple, dict] = {}
        for r in rows:
            key = (r["folder"], r["uidvalidity"], r["action"], r["dest"])
            g = out.setdefault(key, {"folder": r["folder"],
                                     "uidvalidity": r["uidvalidity"],
                                     "action": r["action"], "dest": r["dest"],
                                     "uids": []})
            g["uids"].append(r["uid"])
        for g in out.values():
            g["uids"].sort(key=lambda u: int(u) if u.isdigit() else 0)
        return list(out.values())

    def summary(self, account: str) -> dict:
        """``{"total": n, "groups": [{folder, action, dest, count}], "created"}``."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT folder, action, dest, COUNT(*) AS n, MIN(created) AS c "
                "FROM pending WHERE account=? GROUP BY folder, action, dest "
                "ORDER BY folder", (account,)).fetchall()
        finally:
            conn.close()
        groups = [{"folder": r["folder"], "action": r["action"],
                   "dest": r["dest"], "count": r["n"]} for r in rows]
        created = min((r["c"] for r in rows), default=None)
        return {"total": sum(g["count"] for g in groups), "groups": groups,
                "created": created}

    def clear(self, account: str, folder: str | None = None,
              uidvalidity: str | None = None) -> None:
        """Forget all pending rows of an account (or of one folder)."""
        sql, params = "DELETE FROM pending WHERE account=?", [account]
        if folder is not None:
            sql += " AND folder=?"
            params.append(canon_folder(folder))
        if uidvalidity is not None:
            sql += " AND uidvalidity=?"
            params.append(uidvalidity)
        conn = self._connect()
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()
