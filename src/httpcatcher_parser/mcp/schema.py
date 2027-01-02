"""SQLite layout for a disposable HTTP Catcher index."""

APPLICATION_ID = 0x48434958  # HCIX
SCHEMA_VERSION = 5

SCHEMA = """
CREATE TABLE session_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT NOT NULL UNIQUE,
    file_hash TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    last_modified INTEGER NOT NULL,
    indexed_at INTEGER NOT NULL,
    source_stamp TEXT NOT NULL
);
CREATE UNIQUE INDEX idx_file_hash ON session_files(file_hash);

CREATE TABLE requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES session_files(id) ON DELETE CASCADE,
    original_request_id INTEGER NOT NULL,
    method TEXT, url TEXT, host TEXT, path TEXT, status_code INTEGER,
    req_timestamp INTEGER, resp_timestamp INTEGER, duration_ms INTEGER,
    connection_id INTEGER, port INTEGER,
    req_content_type TEXT, resp_content_type TEXT, resp_content_category TEXT,
    req_body_size INTEGER NOT NULL, resp_body_size INTEGER NOT NULL,
    req_stored_encoding TEXT, resp_stored_encoding TEXT,
    UNIQUE(file_id, original_request_id)
);
CREATE INDEX idx_file_time ON requests(file_id, req_timestamp DESC, id DESC);
CREATE INDEX idx_status_time ON requests(status_code, req_timestamp DESC, id DESC);
CREATE INDEX idx_method_time ON requests(method, req_timestamp DESC, id DESC);
CREATE INDEX idx_duration ON requests(duration_ms);
CREATE INDEX idx_timestamp ON requests(req_timestamp);
CREATE INDEX idx_response_time ON requests(resp_timestamp);
CREATE INDEX idx_host ON requests(host);
CREATE INDEX idx_connection ON requests(connection_id,file_id);
CREATE INDEX idx_time_all ON requests(coalesce(req_timestamp,resp_timestamp),id);
CREATE INDEX idx_timeline ON requests(file_id,coalesce(req_timestamp,resp_timestamp),id);
CREATE INDEX idx_category ON requests(resp_content_category);

CREATE TABLE request_previews (
    request_id INTEGER PRIMARY KEY REFERENCES requests(id) ON DELETE CASCADE,
    req_body_preview TEXT, resp_body_preview TEXT
);
CREATE TABLE request_bodies (
    request_id INTEGER PRIMARY KEY REFERENCES requests(id) ON DELETE CASCADE,
    req_body_blob BLOB, resp_body_blob BLOB
);
"""

# The ordered rows serve both search and detail views, including duplicate fields.
for kind in ("header", "cookie"):
    SCHEMA += f"""
    CREATE TABLE {kind}_keys (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, name_lower TEXT NOT NULL, public_name TEXT NOT NULL
    );
    CREATE INDEX idx_{kind}_name_lower ON {kind}_keys(name_lower);
    """
    for side in ("request", "response"):
        table = f"{side}_{kind}s"
        attributes = "comparison_tag BLOB," if kind == "header" else ""
        if table == "response_cookies":
            attributes = """
            domain TEXT, path TEXT, expires TEXT,
            http_only INTEGER NOT NULL, secure INTEGER NOT NULL, same_site TEXT,
            """
        SCHEMA += f"""
        CREATE TABLE {table} (
            request_id INTEGER NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            key_id INTEGER NOT NULL REFERENCES {kind}_keys(id),
            value TEXT NOT NULL, masked_value TEXT NOT NULL,
            {attributes}
            PRIMARY KEY (request_id, position)
        ) WITHOUT ROWID;
        CREATE INDEX idx_{table}_key ON {table}(key_id);
        """


SCHEMA += """
CREATE TABLE body_ranges (
    request_id INTEGER NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
    side TEXT NOT NULL CHECK(side IN ('req','resp')),
    body_offset INTEGER NOT NULL CHECK(body_offset>=0),
    file_offset INTEGER NOT NULL CHECK(file_offset>=0),
    length INTEGER NOT NULL CHECK(length>0),
    PRIMARY KEY (request_id,side,body_offset)
) WITHOUT ROWID;

-- The random key scopes references to this index and survives ordinary reindexing.
CREATE TABLE reference_key (id INTEGER PRIMARY KEY CHECK(id=1), key BLOB NOT NULL);
INSERT INTO reference_key VALUES(1, randomblob(32));
CREATE TABLE secret_occurrences (
    id INTEGER PRIMARY KEY,
    request_id INTEGER NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
    secret_ref TEXT NOT NULL, direction TEXT NOT NULL,
    field TEXT NOT NULL, timestamp INTEGER, prefix TEXT
);
CREATE INDEX idx_occurrence_request ON secret_occurrences(request_id);
CREATE INDEX idx_trace ON secret_occurrences(secret_ref, timestamp IS NULL, timestamp, request_id, id);

CREATE INDEX idx_flow ON secret_occurrences(secret_ref,direction,timestamp,request_id);

CREATE TABLE json_paths (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE
);
CREATE TABLE json_fields (
    request_id INTEGER NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
    side TEXT NOT NULL CHECK(side IN ('request','response')),
    path_id INTEGER NOT NULL REFERENCES json_paths(id),
    types TEXT NOT NULL, occurrences INTEGER NOT NULL,
    protected INTEGER NOT NULL, optional INTEGER NOT NULL,
    PRIMARY KEY (request_id,side,path_id)
) WITHOUT ROWID;
CREATE INDEX idx_json_field ON json_fields(path_id,side,request_id);

CREATE TABLE request_analysis (
    request_id INTEGER PRIMARY KEY REFERENCES requests(id) ON DELETE CASCADE,
    endpoint TEXT, auth TEXT NOT NULL, has_cookies INTEGER NOT NULL,
    request_shape TEXT NOT NULL, response_shape TEXT NOT NULL
);
CREATE TABLE mcp_metadata (
    request_id INTEGER PRIMARY KEY REFERENCES requests(id) ON DELETE CASCADE,
    method TEXT, host TEXT, url TEXT, path TEXT,
    req_content_type TEXT, resp_content_type TEXT,
    req_stored_encoding TEXT, resp_stored_encoding TEXT
);
CREATE INDEX idx_mcp_method ON mcp_metadata(method);
CREATE VIEW mcp_requests AS
    SELECT r.id,r.file_id,r.original_request_id,m.method,m.url,m.host,m.path,r.status_code,
           r.req_timestamp,r.resp_timestamp,r.duration_ms,r.connection_id,r.port,
           m.req_content_type,m.resp_content_type,r.resp_content_category,
           r.req_body_size,r.resp_body_size,m.req_stored_encoding,m.resp_stored_encoding
    FROM requests r JOIN mcp_metadata m ON r.id=m.request_id;
CREATE TABLE mcp_previews (
    request_id INTEGER PRIMARY KEY REFERENCES requests(id) ON DELETE CASCADE,
    req_body_preview TEXT, resp_body_preview TEXT
);
CREATE TABLE mcp_bodies (
    request_id INTEGER PRIMARY KEY REFERENCES requests(id) ON DELETE CASCADE,
    req_body BLOB, resp_body BLOB
);
"""
