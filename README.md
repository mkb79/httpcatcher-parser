# httpcatcher-parser

Inspect binary [HTTP Catcher](https://httpcatcher.com) sessions from Python or the command line and export HTTP exchanges as [HAR 1.2](https://github.com/ahmadnassri/har-spec/blob/master/versions/1.2.md). Requires Python 3.11–3.15.

This independent project is unaffiliated with HTTP Catcher.

> **Privacy** — Sessions and reports can contain private URLs, addresses, authorization headers and cookies. Review exports before sharing them, even when bodies are excluded.

## Quick start

In HTTP Catcher, open **Saved Sessions**, swipe left on a session and select **Share → Save to Files**. From a local checkout, run either command with [uv](https://docs.astral.sh/uv/).

```bash
uv run hc-parser example.session --report-gaps
uv run hc-har example.session --outfile example.har
```

To install both commands as tools from Git, run `uv tool install git+https://github.com/mkb79/httpcatcher-parser.git`. Both commands accept `--outdir DIR` and default to `result_<stem>` in the current directory.

## Inspect a session

```text
hc-parser SESSION [--outdir DIR] [--report-gaps] [--min-gap-bytes N]
```

The inspector reads the file prefix, then advances by the eight-byte header and declared payload length of each frame. It keeps body sizes and transfer totals separately and discards body chunks after counting them. Its timings span all recorded events, including tunnel traffic. See the [binary format reference](Specification.md) for field layouts.

| Output | Contents |
| --- | --- |
| `<stem>.txt` | One line per frame with byte offsets, type, ID, length and structured fields |
| `<stem>.metrics.json` | Connections and exchanges with timestamps, byte counts and durations |
| `<stem>.status.txt` | First decoding error and its byte offset, empty on success |
| `<stem>.gaps.txt` | Undecoded suffix when `--report-gaps` is set |

An invalid prefix, unknown frame type, length mismatch or truncated frame stops decoding with exit status 1. The inspector retains complete frames up to the error. `--report-gaps` prints coverage and `--min-gap-bytes N` limits the suffix report to at least N bytes. The decoder never searches HTTP data for a possible next header.

## Export HAR

```text
hc-har SESSION [--outdir DIR] [--outfile NAME] [--include-payload]
               [--no-decompress] [--max-decoded-bytes N] [--allow-partial]
```

The exporter writes HAR 1.2 as UTF-8 JSON to `<stem>.har`. Entries are sorted by `startedDateTime`. Custom fields use the HAR underscore prefix.

By default a malformed or truncated frame stops the export before any output is written. Use `--allow-partial` to export the exchanges reconstructed from complete frames before the error. A partial export records the error and byte offset in `log._decodeError` and exits with status 1. An invalid file prefix or an error before any exchange still produces no HAR.

### Timing and size conventions

- **Start time** is estimated by subtracting the assigned DNS and connection durations from the first recorded send time (`_firstSendMs`, Unix milliseconds). The earliest exportable request on each connection carries these durations. TLS is part of `connect` and contributes to `time` once. The exporter makes no estimate of queueing time.
- **Protocol changes** end HTTP timing at the handshake for successful CONNECT and `101 Switching Protocols`. A rejected CONNECT retains its full HTTP response duration.
- **Missing data** leaves optional timings at `-1`. Required timings without a measurement use zero and appear in `_unavailableTimings`. A missing HTTP response has status zero and unknown header and body sizes (`-1`). A recorded HEAD response has a body size of zero. Exchanges without a method, absolute URL or valid send timestamp appear in `log._omitted`.
- **Header sizes** refer to the final HTTP message. The exporter counts other header blocks, including interim responses, in `_additionalHeaderBytes` and excludes them from body size calculations.
- **Body sizes** distinguish transferred bytes (`_transferredBytes`) from stored body bytes (`_storedBodyBytes`). For a successfully decoded response, `bodySize` is the encoded size, `content.size` is the decoded size and `content.compression` is their difference.

### URLs and payloads

The exporter builds absolute URLs from the protocol category, TLS setup and destination. It percent-encodes UTF-8 bytes once, preserves existing escapes, removes fragments and retains CONNECT and asterisk targets in `request._requestTarget`.

Bodies are excluded by default. Use `--include-payload` to include them. Form fields use `postData.params`. Binary responses use `content.encoding` and binary uploads use the `postData._encoding` extension for Base64.

The exporter indexes body offsets and reads the required bytes in file order after collecting headers. It supports gzip, x-gzip, deflate and Brotli, with up to 16 layers. Each layer has a 64 MiB decoded output limit per response. Override it with `--max-decoded-bytes N`. Metadata exports count decoded bytes incrementally. The limit applies to decompression only. Including payloads can still require memory proportional to the complete HAR.

When decoding is disabled with `--no-decompress`, fails or exceeds the limit, `content.comment` explains why `content.size` reports the encoded byte count. The exporter omits `content.compression` and preserves the original bytes in `content._encodedBodyBase64` when payloads are requested.

## Optional MCP server

The `mcp` extra adds a local SQLite index and a Model Context Protocol server. The inspector and HAR exporter work without this extra.

```bash
uv run --extra mcp hc-mcp init
uv run --extra mcp hc-mcp files add example.session
uv run --extra mcp hc-mcp search --method POST --format json
uv run --extra mcp hc-mcp details 1 --level headers
uv run --extra mcp hc-mcp server
```

Use the database ID from a search result for `details`. The server communicates over standard input and output. See the [client setup and tool reference](CLAUDE_DESKTOP_SETUP.md) for a configuration example.

The default data directory is `~/.http_catcher`. To select another location, put `--data-dir DIR` before the subcommand every time. `files add` copies the session by default. The database stores headers, cookies and bodies. Protect it like the original capture and review what your MCP client shares with its model provider.

After updating an existing MCP checkout, run `uv run --extra mcp hc-mcp files reindex --all` once to rebuild entries from the original files with the current decoder. A failed import leaves that file's previous index intact. See [indexing and storage](ASYNC_IMPLEMENTATION.md) for details.

## Python API

Use `iter_frames` with an open buffered binary stream for incremental decoding. Offsets are relative to the file prefix and `end` is exclusive.

```python
from pathlib import Path

from httpcatcher_parser import DecodeError, iter_frames

path = Path("example.session")
with path.open("rb") as source:
    try:
        for frame in iter_frames(source):
            print(frame.offset, frame.end, frame.type.name, frame.id, frame.length)
    except DecodeError as error:
        print(f"Decoding stopped at byte {error.offset}")
        raise
```

For grouped data, `read_session` returns separate mappings for connection IDs and request IDs. By default each message retains its chunks in file order. Set `keep_bodies=False` for metadata only or pass a function that accepts the frame type and message and returns whether to retain a chunk.

```python
from httpcatcher_parser import read_session

session = read_session("example.session", keep_bodies=False)
for exchange in session.exchanges.values():
    print(exchange.method, exchange.url, exchange.status, exchange.timings())
```

See [Contributing](CONTRIBUTING.md) for test and formatting commands.

## License

[AGPL-3.0-only](LICENSE) © 2025 mkb79
