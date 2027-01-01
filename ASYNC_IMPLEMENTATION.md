# How the MCP index works

The optional MCP server, management CLI and Python API share a SQLite index. The indexer uses the same [binary format](Specification.md), frame decoder and exchange model as the inspector and HAR exporter.

## From frames to rows

1. The indexer computes a SHA-256 fingerprint in a worker thread. A matching path and fingerprint skip an ordinary import. Forced reindexing always reads the file again.
2. `iter_frames` verifies the prefix, frame types, declared lengths and structured fields. `Session.add` groups data by request ID and links requests to connections through metadata. Incomplete exchanges remain searchable. A malformed frame stops the import and reports its byte offset.
3. `BodyIndex` records each body range by request ID and direction. The indexer reads the ranges in capture order after processing the headers. This handles interleaved chunks, late metadata and bodies that precede their headers.
4. SQLite consumes one exchange at a time through the `aiosqlite` worker. The indexer writes request and response data, headers and cookies in one transaction per file. A decoding or database error leaves existing rows and the stored fingerprint unchanged.

The directory importer limits concurrent work to four files. Hashing and copying can overlap. A lock serializes indexing on each shared SQLite connection. A failed import removes the new copy or symlink. With `--move`, the importer deletes the source only after a successful commit.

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

Headers preserve order and repeated field names. The index stores the final response headers. A repeated header can match more than once, but each search result represents a single exchange.

## Body storage and search

The indexer applies the declared content codings in reverse order to both directions. The shared decoder supports gzip, x-gzip, deflate and Brotli. It limits each decoding layer to 64 MiB and accepts up to 16 layers. If decoding fails or exceeds a limit, the indexer stores the original bytes. The limit applies to decompression. Raw payloads and the resulting database may be larger.

Search examines a UTF-8 preview of the first 500 stored bytes per direction. The detail query can fetch metadata, individual directions or the entire body. An explicit byte limit restricts the amount read from the SQLite BLOB.

## Python example

```python
import asyncio
from pathlib import Path

from httpcatcher_parser.mcp.database import Database
from httpcatcher_parser.mcp.indexer import Indexer
from httpcatcher_parser.mcp.query_engine import QueryEngine, SearchFilters


async def inspect(path: Path) -> None:
    async with Database(":memory:") as db:
        await db.initialize()
        result = await Indexer(db).index_file(path)
        filters = SearchFilters(file_ids=[result["file_id"]], method="POST")
        for row in await QueryEngine(db).search_requests(filters):
            print(row["id"], row["url"], row["status_code"])


asyncio.run(inspect(Path("example.session")))
```

See [Contributing](CONTRIBUTING.md) for the test commands. The integration suite uses synthetic binary files, temporary databases and a local MCP client connected over stdio.
