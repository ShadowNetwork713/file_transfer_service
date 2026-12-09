SCHEMA_VERSION = 1

MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        "CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        """CREATE TABLE blocks (
            height INTEGER PRIMARY KEY CHECK(height >= 0),
            block_hash TEXT NOT NULL UNIQUE, payload TEXT NOT NULL)""",
        """CREATE TABLE certificates (
            height INTEGER PRIMARY KEY REFERENCES blocks(height),
            payload TEXT NOT NULL)""",
        """CREATE TABLE registrations (
            record_hash TEXT PRIMARY KEY, record_id TEXT NOT NULL UNIQUE,
            document_id TEXT NOT NULL, payload TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN
                ('PENDING','PROPOSED','CONFIRMING','CONFIRMED','FAILED')),
            proposal_id TEXT, block_height INTEGER REFERENCES blocks(height),
            CHECK((status = 'CONFIRMED') = (block_height IS NOT NULL)))""",
        "CREATE INDEX registrations_document ON registrations(document_id, record_hash)",
        """CREATE TABLE proposals (
            height INTEGER PRIMARY KEY CHECK(height > 0),
            proposal_id TEXT NOT NULL UNIQUE, payload TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('ACTIVE','COMMITTED')))""",
        """CREATE TABLE votes (
            height INTEGER NOT NULL REFERENCES proposals(height),
            node_id TEXT NOT NULL CHECK(node_id IN ('A','B','C')),
            payload TEXT NOT NULL, PRIMARY KEY(height, node_id))""",
        """CREATE TABLE vote_locks (
            height INTEGER PRIMARY KEY REFERENCES proposals(height),
            proposal_id TEXT NOT NULL, block_hash TEXT NOT NULL,
            node_id TEXT NOT NULL CHECK(node_id IN ('A','B','C')))""",
    ),
}
