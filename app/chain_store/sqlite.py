import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Any, Iterator

from app.chain_store.migrations import MIGRATIONS, SCHEMA_VERSION
from app.consensus.contracts import ConsensusError, ErrorCode
from app.core.block import Block
from app.core.canonical import to_canonical_json


def dump(value: Any) -> str:
    return to_canonical_json(value.to_dict() if hasattr(value, "to_dict") else value)


def load(value: str) -> Any:
    return json.loads(value)


class SQLiteChainStore:

    def __init__(self, path: str | Path, metadata: dict[str, Any], genesis: Block):
        self.path = str(path)
        self._lock = RLock()
        self._connection: sqlite3.Connection | None = None
        try:
            if self.path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            self._connection = sqlite3.connect(self.path, timeout=30,
                isolation_level=None, check_same_thread=False)
            self._connection.row_factory = sqlite3.Row
            self._connection.execute("PRAGMA foreign_keys=ON")
            self._connection.execute("PRAGMA synchronous=FULL")
            self._connection.execute("PRAGMA journal_mode=WAL")
            with self.transaction() as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version > SCHEMA_VERSION:
                    raise ConsensusError(ErrorCode.STORAGE_ERROR, "Unsupported newer SQLite schema")
                fresh = version == 0
                if fresh and db.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchone():
                    raise ConsensusError(ErrorCode.CHAIN_INVALID, "Unversioned non-empty database; refusing initialization")
                for target in range(version + 1, SCHEMA_VERSION + 1):
                    for statement in MIGRATIONS[target]:
                        db.execute(statement)
                    db.execute(f"PRAGMA user_version={target}")
                if fresh:
                    db.executemany("INSERT INTO metadata(key,value) VALUES(?,?)",
                                   [(key, dump(value)) for key, value in metadata.items()])
                    db.execute("INSERT INTO blocks(height,block_hash,payload) VALUES(0,?,?)",
                               (genesis.hash, dump(genesis)))
        except BaseException as error:
            self.close()
            if isinstance(error, (sqlite3.Error, OSError)):
                raise ConsensusError(ErrorCode.STORAGE_ERROR, "Cannot initialize local SQLite store") from error
            raise

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._connection is None:
                raise ConsensusError(ErrorCode.STORAGE_ERROR, "SQLite store is closed")
            db = self._connection
            try:
                db.execute("BEGIN IMMEDIATE")
                yield db
                db.commit()
            except BaseException as error:
                db.rollback()
                if isinstance(error, sqlite3.Error):
                    raise ConsensusError(ErrorCode.STORAGE_ERROR, "Local SQLite transaction failed") from error
                raise

    def close(self) -> None:
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None
