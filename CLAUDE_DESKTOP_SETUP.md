# Connect Claude Desktop to the HTTP Catcher MCP server

The server runs locally over standard input and output. A client can request file paths, URLs, credentials, cookies and complete bodies. Only connect trusted clients and review their data sharing settings before working with private sessions.

## Prepare the index

Use Python 3.11–3.15 and run these commands from the checkout with [uv](https://docs.astral.sh/uv/).

```bash
uv run --extra mcp hc-mcp init
uv run --extra mcp hc-mcp files add example.session
uv run --extra mcp hc-mcp files list
uv run --extra mcp hc-mcp search --method POST --limit 10
```

The default data directory is `~/.http_catcher`. It holds `index.db`, the managed `sessions` directory and the configuration. To use another directory, add `--data-dir /absolute/path/to/data` immediately after `hc-mcp` in every command and in the client configuration.

| Task | Arguments after `hc-mcp` |
| --- | --- |
| Import an entire directory | `files add-dir ./captures --recursive --pattern '*.session'` |
| Link an existing capture | `files add example.session --link` |
| Rebuild the index after a parser update | `files reindex --all` |
| Check for missing or changed files | `files check` |
| Show one request without bodies | `details 1 --level headers` |
| Find matching previews | `search --body example --format json` |
| Show statistics for one file | `stats --file 1` |

The default import copies a file. The `--move` option deletes the source after a successful import. Keep original files available for future reindexing. Reindexing replaces database request IDs, so repeat searches before retrieving details.

## Configure the client

Add the following entry to the client's MCP configuration. Replace the checkout path with an absolute path. If the client cannot find `uv`, use the absolute path to the executable as `command`.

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

## Tool reference

| Tool | Purpose | Example arguments |
| --- | --- | --- |
| `list_files` | List indexed files and their database IDs. Sort by date, name, size or request count. | `{"sort_by":"requests"}` |
| `search_requests` | Find requests and retrieve database IDs. | `{"method":"POST","file_ids":[1],"limit":10}` |
| `get_request_details` | Fetch one result by database ID. | `{"request_id":1,"detail_level":"headers_only"}` |
| `get_stats` | Summarize the index or a single file. | `{"file_id":1,"compact":true}` |
| `get_available_keys` | List header or cookie names and occurrence counts. | `{"key_type":"header"}` |
| `autocomplete_key` | Find header or cookie names by prefix. | `{"key_type":"cookie","prefix":"ex","limit":10}` |
| `index_file` | Index a local file in place. Set `force_reindex` to refresh unchanged data. | `{"file_path":"/absolute/path/to/example.session"}` |

### Search results

The default page has 10 results. Follow `next_offset` while `has_more` is true. Set `fields` to `minimal`, `standard`, `extended`, `full` or `custom` with `custom_fields`. The `sparse_mode` option returns only IDs and URLs.

Filter by `method`, `url`, `host`, `path`, `status_codes`, `status_min`, `status_max`, `req_content_type`, `resp_content_type` or `resp_content_category`. The `time_start` and `time_end` bounds use the first send timestamp in Unix milliseconds. Use `sort_by` with `req_timestamp`, `resp_timestamp`, `duration_ms` or `status_code`. Set `sort_desc` to false for ascending order.

Header and cookie filters accept a key, a value or both. Set `request` to false for response fields. The following search selects successful JSON responses from one file.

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

The `body_search` filter checks the first 500 stored bytes per direction. Use `body_in_request` and `body_in_response` to restrict the search. Results include metadata. Use the database `id` from a result to request a body.

### Request details

The default `summary` and `metadata` levels return identifiers, timestamps, HTTP fields and body sizes. The other levels are `headers_only`, `request_only`, `response_only` and `full`. Set `include_headers` or `include_cookies` to false to omit those fields.

```json
{
  "request_id": 1,
  "detail_level": "response_only",
  "include_headers": false,
  "include_cookies": false,
  "body_format": "truncated",
  "max_body_size": 1024
}
```

The default `truncated` format returns up to 2,000 bytes per body. The `full` format returns all stored bytes unless a limit is supplied. Both use a Base64 object with `data` and `_truncated`. The `preview` format or a zero byte limit selects the stored text preview. Choose `none` or `size_only` to exclude content.

See [indexing and storage](ASYNC_IMPLEMENTATION.md) for timing, compression and error handling. Use `uv run --extra mcp hc-mcp --help` to inspect the available management commands.
