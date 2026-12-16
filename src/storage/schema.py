"""企微网关 SQLite 结构和事务内的版本初始化。"""

from .messages import storage_error


SCHEMA_VERSION = 3
LEGACY_SCHEMA_VERSIONS = frozenset({1, 2})
SUPPORTED_SCHEMA_VERSIONS = LEGACY_SCHEMA_VERSIONS | {SCHEMA_VERSION}
ACTIVE = "adp_state IN ('RECEIVED', 'ADP_SEND_ARMED')"
SEND_OPEN = "send_state IN ('PENDING', 'SEND_ARMED')"
UNFINISHED = f"({ACTIVE} OR {SEND_OPEN})"
RETENTION_V1 = (
    "adp_state IN ('ADP_SUCCEEDED', 'ADP_REJECTED', 'REJECTED_USER_BUSY') "
    "AND send_state IN ('SEND_ACCEPTED', 'SEND_SIMULATED', 'SEND_FAILED')"
)
RETENTION = RETENTION_V1.replace("'REJECTED_USER_BUSY'", "'REJECTED_USER_BUSY', 'PREPARE_FAILED'")
DDL_V1 = (
    """CREATE TABLE gateway_owner (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        corp_id TEXT NOT NULL, agent_id INTEGER NOT NULL,
        adp_application TEXT NOT NULL, environment TEXT NOT NULL
    ) STRICT""",
    """CREATE TABLE gateway_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        message_key TEXT NOT NULL,
        corp_id TEXT NOT NULL, agent_id INTEGER NOT NULL,
        user_id TEXT NOT NULL, send_user TEXT NOT NULL, conversation_id TEXT NOT NULL,
        msg_id TEXT NOT NULL, create_time TEXT NOT NULL, content TEXT,
        adp_state TEXT NOT NULL CHECK (adp_state IN (
            'RECEIVED', 'ADP_SEND_ARMED', 'ADP_SUCCEEDED', 'ADP_REJECTED', 'ADP_UNKNOWN', 'REJECTED_USER_BUSY'
        )),
        send_state TEXT NOT NULL CHECK (send_state IN (
            'NONE', 'PENDING', 'SEND_ARMED', 'SEND_ACCEPTED', 'SEND_SIMULATED', 'SEND_FAILED', 'SEND_UNKNOWN'
        )),
        request_id TEXT, adp_result_json TEXT, adp_error_json TEXT,
        notification TEXT, notification_kind TEXT, send_result_json TEXT,
        admission_decision TEXT NOT NULL CHECK (admission_decision IN ('ACCEPTED', 'USER_BUSY')),
        environment TEXT NOT NULL, redacted INTEGER NOT NULL DEFAULT 0 CHECK (redacted IN (0, 1)),
        record_version INTEGER NOT NULL DEFAULT 1 CHECK (record_version >= 1),
        received_at TEXT NOT NULL, updated_at TEXT NOT NULL
    ) STRICT""",
    "CREATE UNIQUE INDEX uq_message_key ON gateway_messages(message_key)",
    f"CREATE UNIQUE INDEX uq_active_conversation ON gateway_messages(conversation_id) WHERE {ACTIVE}",
    "CREATE INDEX idx_adp_dispatch ON gateway_messages(adp_state, id)",
    "CREATE INDEX idx_send_dispatch ON gateway_messages(send_state, id)",
    f"CREATE INDEX idx_send_user ON gateway_messages(send_user, id) WHERE {SEND_OPEN}",
    f"CREATE INDEX idx_unfinished ON gateway_messages(id) WHERE {UNFINISHED}",
    f"CREATE INDEX idx_retention_received ON gateway_messages(received_at, id) WHERE {RETENTION_V1}",
    f"CREATE INDEX idx_retention_updated ON gateway_messages(updated_at, id) WHERE {RETENTION_V1} AND redacted = 0",
)
_MESSAGE_COLUMNS = """
        msg_type TEXT NOT NULL DEFAULT 'text' CHECK (msg_type IN
            ('text', 'image', 'voice', 'video', 'file', 'location', 'link', 'unknown')),
        media_id TEXT, filename TEXT, completion_notice TEXT,
"""
DDL_V2 = (
    DDL_V1[0],
    DDL_V1[1].replace("        adp_state TEXT", _MESSAGE_COLUMNS + "        adp_state TEXT")
        .replace("'REJECTED_USER_BUSY'", "'REJECTED_USER_BUSY', 'PREPARE_FAILED'"),
    *DDL_V1[2:-2],
    f"CREATE INDEX idx_retention_received ON gateway_messages(received_at, id) WHERE {RETENTION}",
    f"CREATE INDEX idx_retention_updated ON gateway_messages(updated_at, id) WHERE {RETENTION} AND redacted = 0",
    """CREATE TABLE gateway_media_assets (
        message_key TEXT PRIMARY KEY, bucket TEXT NOT NULL, object_key TEXT NOT NULL,
        url TEXT NOT NULL, extension TEXT NOT NULL, mime_type TEXT NOT NULL, filename TEXT NOT NULL,
        size_bytes INTEGER NOT NULL CHECK (size_bytes > 0), sha256 TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('UPLOAD_INTENT', 'READY', 'REJECTED', 'CLEANUP_BLOCKED')),
        uploaded_at INTEGER, expires_at INTEGER NOT NULL
    ) STRICT""",
    """CREATE INDEX idx_asset_expiry ON gateway_media_assets(expires_at)
         WHERE state IN ('UPLOAD_INTENT','READY')""",
)
_PIC_URL_COLUMNS = (
    "pic_url TEXT CHECK (pic_url IS NULL OR (msg_type = 'image' AND adp_state = 'RECEIVED'))",
    """pic_url_invalid INTEGER NOT NULL DEFAULT 0 CHECK (pic_url_invalid IN (0, 1) AND (
        pic_url_invalid = 0 OR (pic_url IS NULL AND msg_type = 'image' AND adp_state = 'RECEIVED')))""",
)
DDL = (DDL_V2[0], DDL_V2[1].removesuffix("\n    ) STRICT") + ",\n        "
       + ",\n        ".join(_PIC_URL_COLUMNS) + "\n    ) STRICT", *DDL_V2[2:])


def _objects(ddl):
    """提取每版必需的表和索引名称。"""
    return {statement.partition(" ON ")[0].split()[-1] if " INDEX " in statement
            else statement.split()[2] for statement in ddl}


def _migrate_v1(connection):
    """在同一事务内重建状态 CHECK，保留初始主键、自增高水位和旧状态。"""
    columns = ", ".join('"' + row[1].replace('"', '""') + '"'
                        for row in connection.execute("PRAGMA table_info(gateway_messages)"))
    previous = connection.execute("SELECT seq FROM sqlite_sequence WHERE name = 'gateway_messages'").fetchone()
    for index in DDL_V1[2:]:
        connection.execute(f"DROP INDEX {index.partition(' ON ')[0].split()[-1]}")
    connection.execute("ALTER TABLE gateway_messages RENAME TO gateway_messages_v1")
    for statement in DDL[1:]:
        connection.execute(statement)
    connection.execute(f"INSERT INTO gateway_messages ({columns}) SELECT {columns} FROM gateway_messages_v1")
    connection.execute("DROP TABLE gateway_messages_v1")
    if previous is not None:
        connection.execute("DELETE FROM sqlite_sequence WHERE name = 'gateway_messages'")
        connection.execute("INSERT INTO sqlite_sequence(name, seq) VALUES ('gateway_messages', ?)", (previous[0],))


def initialize_schema(connection, config):
    """绑定所有者，初始化空库或事务化迁移已备份的旧版本。"""
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    scope = (config.corp_id, config.agent_id, config.adp_application, config.gateway_environment)
    objects = {row[0] for row in connection.execute("SELECT name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'")}
    if version == 0 and not objects:
        for statement in DDL:
            connection.execute(statement)
        connection.execute("INSERT INTO gateway_owner VALUES (1, ?, ?, ?, ?)", scope)
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        return
    schema = {1: DDL_V1, 2: DDL_V2, SCHEMA_VERSION: DDL}.get(version)
    if schema is None or not _objects(schema) <= objects:
        raise storage_error("unsupported_schema")
    owner = connection.execute(
        "SELECT corp_id, agent_id, adp_application, environment FROM gateway_owner WHERE id = 1"
    ).fetchone()
    if owner is None or tuple(owner) != scope:
        raise storage_error("scope_mismatch")
    if version == 1:
        _migrate_v1(connection)
    elif version == 2:
        for column in _PIC_URL_COLUMNS:
            connection.execute(f"ALTER TABLE gateway_messages ADD COLUMN {column}")
    else:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(gateway_messages)")}
        if not {"pic_url", "pic_url_invalid"} <= columns:
            raise storage_error("unsupported_schema")
        return
    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
