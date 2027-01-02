# Connect a client to the HTTP Catcher MCP server

The server runs locally over standard input and output. The server masks captured values before searching or returning them. Hosts, field names, timestamps, sizes and equality across events can still identify people and systems. Connect only trusted clients. An agent with independent access to the shell, raw CLI, index or original sessions can read the original data. Use a separate account and restrict access outside the model when isolation is required.

The client must support [MCP 2026-07-28 over stdio](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio). It can use `server/discover` or send tool requests directly with protocol metadata. The server rejects the older `initialize` handshake.

## Prepare the index

Use Python 3.11–3.15 and run these commands from the checkout with [uv](https://docs.astral.sh/uv/).

```bash
uv run --extra mcp hc-mcp init
uv run --extra mcp hc-mcp files add example.session
uv run --extra mcp hc-mcp files list
uv run --extra mcp hc-mcp search --method POST --limit 10
```

The default data directory is `~/.http_catcher`. It holds `index.db` and the managed `sessions` directory. To use another directory, add `--data-dir /absolute/path/to/data` immediately after `hc-mcp` in every command and in the client configuration.

| Task | Arguments after `hc-mcp` |
| --- | --- |
| Import an entire directory | `files add-dir ./captures --recursive --pattern '*.session'` |
| Link an existing capture | `files add example.session --link` |
| Refresh tracked files in a current index | `files reindex --all` |
| Verify and relink a moved session | `files relocate 1 ./captures/moved.session` |
| Build a new index from selected filenames | `db rebuild --output ./fresh.db --pattern '*.session'` |
| Check for missing or changed files | `files check` |
| Show one request without bodies | `details 1 --level headers` |
| Find matching previews | `search --body example --format json` |
| Show statistics for one file | `stats --file 1` |

The default import copies a file. The `--move` option moves the source to a temporary location beside it and removes that copy after a successful import. A new arrival at the original name stays in place. If restoration fails, the error identifies the recovery path. Keep original files available for future reindexing. Reindexing replaces database request IDs, so repeat searches before retrieving details.

If a source changes during a move, the import rolls back before commit. If the last check detects a change after commit, the CLI reports the committed file ID and retains the source. Inspect both copies and run `files check` before retrying. Restoring an identical missing copy at its original path with `files add` keeps existing IDs.

Use `files remove ID` to remove only the index entry. With `--delete-file`, the CLI claims and verifies the indexed file while holding the database write lock, commits the removal, and deletes the claimed entry. A newly delivered file at the original name stays in place. For a managed symlink only the link is removed. If verification fails, inspect the file before reindexing it.

## Configure the client

For a compatible client that accepts the Claude Desktop configuration format, add this entry. Replace the checkout path with an absolute path. If the client cannot find `uv`, use the absolute path to the executable as `command`.

```json
{
  "mcpServers": {
    "httpcatcher": {
      "command": "uv",
      "args": [
        "--directory",
        "/absolute/path/to/httpcatcher-parser",
        "run",
        "--extra",
        "mcp",
        "hc-mcp",
        "server"
      ]
    }
  }
}
```

Restart the client and call `list_files` to verify the connection. The client starts the server process. Running `uv run --extra mcp hc-mcp server` directly in a terminal waits for an MCP client on standard input.

### Server options

Use `server --db-path /absolute/path/to/custom.db` to open a specific index. To set import directories or limits, pass `server --config /absolute/path/to/options.json`. The server reads only this explicitly selected file. The following JSON shows the defaults. Unknown settings cause a startup error.

```json
{
  "import_roots": null,
  "secret_prefix_chars": 0,
  "max_file_size_mb": 1024,
  "calls_per_minute": 120,
  "max_response_bytes": 1048576
}
```

By default, `index_file` accepts absolute paths under the `sessions` directory beside the selected database. Paths containing `..` or symlinks below an import root are refused. Set `"import_roots": ["/srv/captures", "/srv/archive"]` to replace the default with specific directories. An empty list disables imports through MCP. Clients can still query the masked index. Local CLI imports and reindexing continue to support external files and explicit links.

The server resolves explicitly configured root aliases once at startup. Both the configured spelling and the physical root work. A later change to an alias cannot redirect imports. The implicit sessions directory itself must be a physical directory. An identical file at a different path returns `indexed: false`, `reason: duplicate` and the existing file ID. A duplicate never creates a second set of requests. For a confirmed move, supply the existing file ID as `relocate_from` with the new `file_path`. The old path must be absent, both paths must be within the import roots, the new path must be untracked and the hash must match exactly one indexed file. A successful relocation returns `reason: relocated`, keeps request IDs and adds zero requests. Do not combine relocation with `force_reindex`.

The import limit uses MiB and applies to `index_file`. The rolling one-minute call limit is shared by the server process. The byte limit covers a successful serialized tool result, including structured and text content. Reduce page size, requested fields or body length if a result exceeds the budget. The server logs startup and, at debug level, tool names to stderr. Its diagnostics exclude tool arguments and results. Clients may separately record the data they receive.

## Tool reference

All thirteen tools declare input and output schemas. Successful responses include `structuredContent` and its JSON text representation. Only `index_file` changes the index. The file and key lists return `files` and `keys`, respectively. Each defaults to 100 entries and accepts `limit` up to 500. Pass a non-null `next_offset` as `offset` to fetch another page. Autocomplete returns `names`.

| Tool | Purpose | Example arguments |
| --- | --- | --- |
| `list_files` | List file IDs and counts. Timestamp filenames are visible and other files use a session alias. Sort by date, name, size or request count. | `{"sort_by":"requests"}` |
| `search_requests` | Find requests and retrieve database IDs. | `{"method":"POST","file_ids":[1],"limit":10}` |
| `get_request_details` | Fetch one result by database ID. | `{"request_id":1,"detail_level":"headers_only"}` |
| `trace_secret` | Trace an observed reference through requests and responses. | `{"secret_ref":"0123456789abcdef0123456789abcdef"}` |
| `list_endpoints` | Group observed routes by host, port and method. | `{"file_id":1,"limit":20}` |
| `get_timeline` | Show the exchanges surrounding a request. | `{"request_id":12,"before":5,"after":10}` |
| `trace_request` | Explore reuse of references across exchanges. | `{"request_id":12,"direction":"both","max_depth":3}` |
| `compare_requests` | Compare later exchanges against the first. | `{"request_ids":[12,18],"ignore_volatile":true}` |
| `get_body_schema` | List observed JSON paths and types without values. | `{"request_id":12,"direction":"response"}` |
| `get_stats` | Summarize the index or a single file. | `{"file_id":1,"compact":true}` |
| `get_available_keys` | List header or cookie names and occurrence counts. | `{"key_type":"header"}` |
| `autocomplete_key` | Find header or cookie names by prefix. | `{"key_type":"cookie","prefix":"ex","limit":10}` |
| `index_file` | Index a file in an allowed directory. Set `force_reindex` to refresh unchanged data. | `{"file_path":"/absolute/path/to/data/sessions/example.session"}` |

### Explore endpoints and timing

`list_endpoints` accepts a single `file_id`, exact case-insensitive `host` and `method` filters, `limit` (50 by default, up to 500) and `offset`. Groups exclude URL query strings and fragments. Familiar route names and version numbers are retained. Other short alphabetic names use stable `{route:…}` aliases. The remaining variable segments become `{id}`. These templates can merge or split real routes. Use `example_request_id` to inspect a group.

Each row includes request and unanswered counts, observed authentication signals, the number with cookies, mean measured duration and an error count. The `error_rate` is the fraction of answered requests with a status between 400 and 599. It is null if all requests were unanswered. Authentication signals indicate observed field names or schemes. They cannot establish whether a server requires or accepted a credential.

`get_timeline` orders exchanges by first send time, falling back to the first response time. Ties use the database ID. The anchor row is included even when `before` and `after` are zero. Both counts default to 10 and accept up to 100. Negative and positive `offset_ms` values locate exchanges relative to the anchor. Untimed exchanges are excluded and an untimed anchor returns an error. Set `same_session` to false to include other files.

### Trace exchange dependencies

`trace_request` follows a reference observed in a response and a strictly later request. The default `direction` is `both`. Use `upstream` for earlier responses or `downstream` for later requests. Each link points from the source response to the target request and includes the reference, field names, elapsed milliseconds and depth. Cross-file links require `same_session:false`. Missing or equal timestamps cannot establish an order. Use `trace_secret` to inspect individual observations, including untimed ones.

The default depth is 2 and the maximum is 5. The default link limit is 50 and the maximum is 200. Traversal checks up to 32 fields per exchange and direction, 16 closest matches per field and 512 lookups per call. Check `truncated` before drawing conclusions. A shared, frequently repeated field value can yield unrelated matches.

### Inspect JSON and compare exchanges

`get_body_schema` accepts a single `request_id` or up to ten distinct `request_ids`. Use `direction` to select `request`, `response` or `both`. The result separates the body states from a page of fields. `json` means that structure was indexed. Empty, encoded, oversized, malformed or unsupported bodies contribute no fields. Only successfully parsed bodies count when deciding whether a field was optional. Types come from the captured JSON before masking. Arrays merge element types at `[*]`. A field is marked optional when absent from some observed parent objects or selected JSON bodies of the same direction. This is an observation about the sample.

`compare_requests` accepts two to ten distinct IDs. Each later ID is compared with the first. The output lists additions, removals and changes in public metadata, headers, cookies, body references and JSON types. Repeated headers are compared by occurrence within each name. Two hidden header values can show the same mask and still be reported as changed. The default `ignore_volatile:true` skips Date, Age, X-Request-ID, X-Correlation-ID, Server-Timing, Traceparent and Tracestate. Response duration remains visible.

Both tools accept `offset` and `limit` (100 by default, up to 500). Follow `next_offset` to read another page.

### Trace a reference

1. Call `search_requests` with `{"cookies":[{"key":"sid","request":false}]}` to find responses that set a cookie.
2. Use a matching ID with `get_request_details` and `"detail_level":"headers_only"`. A cookie value might look like `[secret:0123456789abcdef0123456789abcdef]`.
3. Give `trace_secret` the complete marker or the 32 hexadecimal digits as `secret_ref`. The tool accepts an optional `file_id`, `offset` and `limit` (default 50, maximum 500). Pass `next_offset` as `offset` to continue.

Each occurrence includes the file ID, database request ID, original request ID, direction, field and Unix timestamp in milliseconds. Responses use the first receive time of the final response. Requests use the first send time. Events with missing times come last. Verify hosts and timing before inferring origin. A matching value or the earliest observation cannot establish causation.

A reference represents equality of the extracted value within one index. For example, a JSON access token can match a later Authorization header with the Bearer scheme removed. An ordinary reindex preserves the reference. A fresh database uses a new key. The server never accepts a plaintext secret for this lookup.

The default `secret_prefix_chars` of zero hides every character. A server owner can set 1–4 in the server configuration to add `prefix` to eligible trace events for long tokens and cookies. Short values, numeric codes and recognized password fields stay hidden. Tool arguments cannot change the policy.

### Search results

The default page has 10 results and the maximum is 500. Set `include_total` to true for an exact count in the same snapshot. Follow `next_offset` while `has_more` is true. Set `fields` to `minimal`, `standard`, `extended`, `full` or `custom` with `custom_fields`. Use `"fields":"custom","custom_fields":["id","url"]` for just IDs and URLs. Full search results contain all public metadata. Request details separately for headers and bodies.

Filter by `method` (case-insensitive for supported methods, including common WebDAV methods), `url`, `host`, `path`, `status_codes`, `status_min`, `status_max`, `req_content_type`, `resp_content_type` or `resp_content_category`. The `time_start` and `time_end` bounds use the first send timestamp in Unix milliseconds. Use `sort_by` with `req_timestamp`, `resp_timestamp`, `duration_ms` or `status_code`. Set `sort_desc` to false for ascending order.

| Additional filter | Meaning |
| --- | --- |
| `connection_id` | Match a connection ID. Combine with `file_ids` because IDs can repeat in other sessions. |
| `has_auth` | Match presence or absence of known request authentication signals, including recognized session cookies and credential fields. |
| `has_cookies` | Match requests that sent a parsed cookie, including a cookie with an empty value. |
| `has_response` | Match presence or absence of a recorded response status. |
| `duration_min_ms` | Require a measured duration at least this long. |
| `body_size_min` | Require at least this many stored bytes in either selected direction. |
| `json_path` | Match an indexed public path, including past the preview. Use `$` for any JSON root, `$.items[*].id` for nested arrays and `$["a.b"]` for a literal key with a dot. |
| `secret_ref` | Match an exact reference in either direction. Accepts the same formats as `trace_secret`. |

Filters combine with AND. Set `body_in_request` or `body_in_response` to false to narrow the size, JSON path and preview filters. Each filter checks its selected directions independently. JSON paths describe observed structure. They accept no predicates, value comparisons or fixed array indexes.

Header and cookie filters accept a key, a value or both. Names match exactly. Header names ignore case and cookie names are case-sensitive. Values, URLs, paths, hosts and body previews use literal substrings. The characters `%` and `_` have no wildcard meaning. Set `request` to false for response fields. The following search selects successful JSON responses from one file.

```json
{
  "file_ids": [1],
  "status_min": 200,
  "status_max": 299,
  "headers": [{"key": "Content-Type", "value": "application/json", "request": false}],
  "fields": "extended",
  "limit": 10
}
```

String filters and counts operate on masked values. The `body_search` filter checks the first 500 bytes of the masked representation per direction. Use `body_in_request` and `body_in_response` to restrict the search. Results include metadata. Use the database `id` from a result to request a body.

### Request details

The default `metadata` level returns identifiers, timestamps, HTTP fields and body sizes. The other levels are `headers_only`, `request_only`, `response_only` and `full`. Set `include_headers` or `include_cookies` to false to omit those fields.

```json
{
  "request_id": 1,
  "detail_level": "response_only",
  "include_headers": false,
  "include_cookies": false,
  "body_format": "chunk",
  "max_body_size": 1024
}
```

The default `chunk` format returns up to 2,000 masked bytes per direction. The `body_size` field measures the original stored representation. The `display_size` field measures the masked representation when a nonempty body is selected in chunk mode. Set `max_body_size` between 1 and 65,536. The `body` object includes `data`, `encoding`, `offset` and `next_offset`. Request the next slice with `body_offset` until `next_offset` is null. For different request and response lengths, follow each direction separately.

The server masks before slicing. Use `preview` for the masked preview or `none` to omit the body. These formats take no chunk parameters. The stored content coding describes the local representation. No raw or Base64 body fallback is available through MCP.

The server recognizes cookie values, authorization schemes, custom authentication headers, URL parameters, form values and common JSON authentication fields. It replaces most path segments and hides unrecognized header values. JSON preserves object structure, eligible field names, booleans and nulls. Hidden property names have distinct aliases of the form `[key:…]` scoped to the index. Copy a path from `get_body_schema` into `json_path` to search for it. Equivalent spellings such as `$.id` and `$["id"]` select the same path. The key listing groups identical public header and cookie names and sums their occurrence counts. Other scalar values become references or `[REDACTED]`. Opaque single-token text bodies may also produce references. Unsupported, malformed, still-encoded or overly complex content and bodies larger than 1 MiB are withheld. Tracing covers extracted values only. It cannot infer transformations or recover values inside withheld content.

See [indexing and storage](ASYNC_IMPLEMENTATION.md) for timing, compression and error handling. Use `uv run --extra mcp hc-mcp --help` to inspect the available management commands.
