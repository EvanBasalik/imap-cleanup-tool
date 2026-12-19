"""Local checkpoint storage for completed LLM batches."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3

from .scheduler import config_dir


class LLMCache:
    def __init__(self, path: Path | None = None):
        self.path = path or config_dir() / "llm_cache.sqlite"

    def _connect(self):
        conn = sqlite3.connect(self.path)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS batches ("
                "account TEXT NOT NULL, fingerprint TEXT NOT NULL, "
                "result TEXT NOT NULL, PRIMARY KEY (account, fingerprint))")
            conn.commit()
        except sqlite3.Error:
            conn.close()
            raise
        return conn

    def get(self, account: str, fingerprint: str):
        try:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT result FROM batches WHERE account=? AND fingerprint=?",
                    (account, fingerprint)).fetchone()
            return json.loads(row[0]) if row else None
        except (sqlite3.Error, OSError, ValueError) as exc:
            raise RuntimeError(f"Could not read the LLM checkpoint: {exc}") from exc

    def put(self, account: str, fingerprint: str, result: dict):
        try:
            with closing(self._connect()) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO batches VALUES (?, ?, ?)",
                    (account, fingerprint, json.dumps(result)))
                conn.commit()
        except (sqlite3.Error, OSError) as exc:
            raise RuntimeError(f"Could not save the LLM checkpoint: {exc}") from exc
