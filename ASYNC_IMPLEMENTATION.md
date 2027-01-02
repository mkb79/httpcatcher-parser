# How the MCP index works

The optional MCP server, management CLI and Python API share a SQLite index. The indexer uses the same [binary format](Specification.md), frame decoder and exchange model as the inspector and HAR exporter.

## From frames to rows

1. The indexer checks that the path identifies a regular file and computes a SHA-256 fingerprint. A matching path and fingerprint skip an ordinary import. Forced reindexing always reads the file again.
2. `iter_frames` verifies the prefix, frame types, declared lengths and structured fields. `Session.add` groups data by request ID and links requests to connections through metadata. Incomplete exchanges remain searchable. A malformed frame stops the import and reports its byte offset.
3. `BodyIndex` records each body range by request ID and direction. The indexer reads the ranges in capture order after processing the headers. This handles interleaved chunks, late metadata and bodies that precede their headers.
4. After acquiring the SQLite writer lock with `BEGIN IMMEDIATE`, the indexer checks the fingerprint against the index again. Concurrent imports of the same unchanged session therefore produce one replacement. Parsing failures occur before replacement. Errors during insertion or a changed source roll back the file transaction.

The management CLI can prepare up to four files concurrently. These workers take turns entering their write transactions so that time spent waiting for a sibling does not consume the SQLite lock timeout. The MCP server uses a pool of three read-only connections and a single writer. Each tool leases one connection for an entire worker call. The event loop handles stdio while workers execute synchronous Python and SQLite operations. WAL readers use a consistent snapshot for multi-query answers. SQLite waits up to 30 seconds for a lock across processes.

## Rebuild an index

The server and CLI check the SQLite application ID and schema version 5 on open. They reject incompatible databases. To build a new database from files directly inside the managed `sessions` directory, choose an unused output path outside it.

```bash
uv run --extra mcp hc-mcp db rebuild --output ./fresh.db
uv run --extra mcp hc-mcp server --db-path ./fresh.db
```

By default the rebuild reads every file directly in that directory, checks foreign keys and database integrity, and publishes the completed index only on success. An invalid or duplicate input stops the rebuild and the CLI identifies the filename. To select a subset explicitly, add a quoted filename pattern such as `--pattern '*.session'`. Include extensionless captures if your files use timestamp names. It leaves the active database alone. Files indexed in place outside the directory require a separate import. A fresh rebuild allocates new IDs. To refresh existing entries with their file IDs intact, use `files reindex --all` on a current database. Stop clients before replacing an active index and keep a backup of the previous database and associated SQLite files.

## Stored values

| Field | Meaning |
| --- | --- |
| `id` | Database request ID used for lookup. Reindexing assigns new request IDs. |
| `file_id` | Database ID of the session file. Reindexing an existing path preserves its ID and leaves the file ID counter unchanged. |
| `original_request_id` | Request ID from the frame header, scoped to the session. |
| `connection_id` | Connection ID from request metadata. Connection and request IDs use separate namespaces. |
| `url` | Reconstructed HTTP, HTTPS, WS or WSS URL when the destination, setup and category establish an origin. Otherwise the captured target is preserved. |
| `req_timestamp` | First send event in Unix milliseconds. |
| `resp_timestamp` | First receive event for the final response, excluding interim responses. |
| `duration_ms` | Elapsed time from the first send to the first receive of the final response. Missing or reversed timestamps leave this field empty. |
| `req_body_size`, `resp_body_size` | Byte lengths of the representations stored in SQLite. Transfer event counts can differ. |

Headers and cookies are stored as ordered rows with dictionary keys. Repeated names keep their original order. Search uses existence checks to return each exchange once. Request pages use the selected sort field and the database request ID to resolve ties. Fetching one extra row determines whether more results exist. Exact totals are optional over MCP.

## Body storage and search

The indexer applies content codings in reverse order. The shared decoder supports gzip, x-gzip, deflate and Brotli. It limits each decoding layer to 64 MiB and accepts up to 16 layers. If decoding fails or exceeds a limit, the indexer stores the original bytes and records the remaining content coding. Raw payloads can exceed the decoding limit.

`requests` holds metadata. The local CLI searches `request_previews`, the first 500 stored bytes per direction interpreted as UTF-8 with replacement. Small bodies and bodies with a Content-Encoding header use incrementally accessed SQLite BLOBs in `request_bodies`.

For each unencoded body of at least 4 MiB, `body_ranges` records the logical body offset, session file offset and length of every nonempty frame. The database keeps a zero-length BLOB for this direction. The reader seeks to the first overlapping frame and skips interleaved data. It compares file identity, size and nanosecond modification and change times. If that fingerprint differs, a matching SHA-256 digest is required before reading. After the identity and the slice are verified, a writable local connection refreshes the fingerprint for that exact file version. Read-only connections skip this update. Missing files, content changes, incomplete ranges or changes during reading cause a read error. Keep immutable session files with the index and reindex replaced files. Previews and metadata remain snapshots. The local `details --full-body` command can require substantial memory.

## Masked MCP data

The indexer builds the MCP view during the same transaction as the raw data. The `mcp_requests` view selects public metadata, and field tables hold separate masked values. Predicates, counts and pagination use those same columns. Only `mcp_bodies` and `mcp_previews` supply body data to MCP. Large bodies can be read locally even when the MCP representation is withheld.

The first 128 bits of HMAC-SHA-256 over an extracted value form its reference. The index has a random 256-bit key stored in `reference_key`. Treat the entire database and its backups as private. `secret_occurrences` indexes each observation by reference, time and request. Foreign keys remove stale events and frame ranges on replacement or deletion. A new database starts a new reference scope.

## Analysis indexes

While the indexer builds the masked JSON representation, it records original scalar types, path presence and optionality. `json_paths` interns public paths. `json_fields` holds one row per path, direction and exchange. A hidden property name receives a stable per-index keyed alias. The index counts presence once per parent object even for repeated properties, and keeps the total number of occurrences separately. No example values are stored there. The same size and complexity limits apply to masking and structural indexing. `request_analysis` stores body states, authentication signals, cookie presence and endpoint templates.

The server uses a single SQLite read snapshot per analysis call. An index on `mcp_metadata.method` supports exact method searches on the masked view. Host substring filters can still require a scan. Timeline indexes support both per-file and cross-file ordering. A direction and time index bounds reference lookups. For headers with hidden values, the indexer stores a keyed comparison tag. The comparison tool can report a change without sending the tag or raw value to a client. The raw local CLI remains separate.

## Python example

```python
from pathlib import Path

from httpcatcher_parser.mcp.database import open_database
from httpcatcher_parser.mcp.indexer import Indexer
from httpcatcher_parser.mcp.query_engine import QueryEngine, SearchFilters


def inspect(path: Path) -> None:
    with open_database(Path("index.db"), create=True) as db:
        result = Indexer(db).index_file(path)
        filters = SearchFilters(file_ids=[result["file_id"]], method="POST")
        for row in QueryEngine(db).search_requests(filters):
            print(row["id"], row["url"], row["status_code"])


inspect(Path("example.session"))
```

See [Contributing](CONTRIBUTING.md) for test and benchmark commands.
