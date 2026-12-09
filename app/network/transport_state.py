import sqlite3
from pathlib import Path
from threading import RLock

from app.network.peer_protocol import PeerError


class TransportState:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("CREATE TABLE IF NOT EXISTS nonces (node TEXT, nonce TEXT, expires INTEGER, PRIMARY KEY(node,nonce))")
        self._db.execute("CREATE TABLE IF NOT EXISTS halt (id INTEGER PRIMARY KEY CHECK(id=1), reason TEXT NOT NULL)")
        self._db.commit()

    def consume(self, node: str, nonce: str, expires: int, now: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM nonces WHERE expires < ?", (now,))
            try:
                self._db.execute("INSERT INTO nonces VALUES(?,?,?)", (node, nonce, expires))
            except sqlite3.IntegrityError as error:
                raise PeerError("REPLAY", "Signed request nonce was already used", 401) from error

    @property
    def halted(self) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM halt").fetchone() is not None

    def stop(self, reason: str) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT OR IGNORE INTO halt VALUES(1,?)", (reason,))

    def clear_halt(self) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM halt")

    def ensure_running(self) -> None:
        if self.halted:
            raise PeerError("NETWORK_HALTED", "Network operations halted after a chain conflict")

    def close(self) -> None:
        self._db.close()
