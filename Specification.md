# HTTP Catcher session file format

**HTTP Catcher 2.8.0 · Build 304** · Unofficial binary format reference

[Binary layout](#binary-layout) · [Frame types](#frame-types) · [Payloads](#payloads) · [Reconstruction](#reconstruction) · [Example file](#example-file) · [Validation](#validation) · [Evidence](#evidence)

A session file records connections and HTTP exchanges as a sequence of frames. A **connection** can carry several **exchanges**. Each exchange consists of a request and its associated response. The request ID identifies both directions.

## Binary layout

The file begins with the two literal bytes `01 00`. The first frame starts at file offset 2. Frames follow one another without alignment padding. The end of the file terminates the sequence.

```text
File     01 00   [frame] [frame] ... [frame]

Frame    +0                   +3     +4                          +8
         ┌────────────────────┬──────┬───────────────────────────┬─────────────┐
         │       length       │ type │            id             │   payload   │
         │        u24         │  u8  │            u32            │  bytes[N]   │
         └────────────────────┴──────┴───────────────────────────┴─────────────┘
         └──────────────────── 8-byte header ────────────────────┘
```

All offsets and lengths count bytes. Integers use **big-endian** byte order. The notation `u8`, `u16`, `u24`, `u32` and `u64` denotes unsigned integers of the given bit width. `bytes[N]` denotes exactly N bytes.

| Frame offset | Encoding | Field | Meaning |
| ---: | --- | --- | --- |
| 0 | `u24` | `length` | Payload length N, from 0 to 16,777,215 |
| 3 | `u8` | `type` | Selects the payload layout and the meaning of `id` |
| 4 | `u32` | `id` | Connection ID or request ID |
| 8 | `bytes[N]` | `payload` | Data for this frame |

**Frame boundary.** For a frame at file offset `p`, the payload occupies the half-open range `[p + 8, p + 8 + N)`. The next frame starts at `p + 8 + N`. A zero-length frame still occupies eight bytes.

A reader can load the first four bytes as one `u32`, then extract `length = word >> 8` and `type = word & 0xff`. For example, `00 00 18 01` encodes length 24 and type 1. The same bytes may occur inside arbitrary data, so only decode a header at a known frame boundary.

## Frame types

The type column uses hexadecimal. Sizes are decimal bytes. H and A are the encoded lengths of the host and IP address text.

| Type | Meaning | Header ID | Payload bytes | Total bytes |
| --- | --- | --- | ---: | ---: |
| `0x00` | [Destination and DNS](#destination-and-dns) | Connection | 22 + H + A | 30 + H + A |
| `0x01` | [Connection setup](#connection-setup) | Connection | 24 | 32 |
| `0x02` | [Request metadata](#request-metadata) | Request | 7 | 15 |
| `0x03` | [Request headers](#http-data) | Request | N | 8 + N |
| `0x04` | [Request body chunk](#http-data) | Request | N | 8 + N |
| `0x05` | [Send event](#transfer-events) | Request | 12 | 20 |
| `0x06` | [Response headers](#http-data) | Request | N | 8 + N |
| `0x07` | [Response body chunk](#http-data) | Request | N | 8 + N |
| `0x08` | [Receive event](#transfer-events) | Request | 12 | 20 |
| `0x09` | [Exchange completed](#completion-and-closure) | Request | 0 | 8 |
| `0x0a` | [Connection closed](#completion-and-closure) | Connection | 8 | 16 |

## Payloads

**Offset 0 in every payload table is the first byte after the eight-byte frame header.** Each timestamp is a `u64` in milliseconds since the Unix epoch. A field name ending in `_ms` identifies a timestamp in the tables below.

### Destination and DNS

**`0x00` · Connection ID · 22 + H + A payload bytes**

| Offset | Encoding | Field | Meaning |
| ---: | --- | --- | --- |
| 0 | `u64` | `dns_start_ms` | DNS lookup began |
| 8 | `u64` | `dns_end_ms` | DNS lookup finished |
| 16 | `u16` | `port` | Destination port |
| 18 | `u16` | `host_length` | H bytes of host text |
| 20 | `bytes[H]` | `host` | Destination host |
| 20 + H | `u16` | `address_length` | A bytes of address text |
| 22 + H | `bytes[A]` | `address` | IPv4 or IPv6 address in text form |

Both strings are length-delimited. Consume exactly the stated byte counts without scanning for a terminator. Preserve the raw bytes if text decoding fails.

Check `N >= 22` before reading the fixed fields. Check `H <= N - 22` before reading `address_length`. Finally, verify `A == N - 22 - H`.

Both DNS timestamps can be zero, even on the first connection. Treat those times as unavailable for that connection. Other frames carry their own timestamps.

### Connection setup

**`0x01` · Connection ID · 24 payload bytes**

| Offset | Encoding | Field | Meaning |
| ---: | --- | --- | --- |
| 0 | `u64` | `connect_start_ms` | Connection setup began |
| 8 | `u64` | `tls_start_ms` | TLS setup began, or zero if absent |
| 16 | `u64` | `connect_end_ms` | Connection setup finished |

Match this frame to the destination by connection ID. All three timestamps belong to the connection. The next frame header begins immediately after `connect_end_ms`.

### Request metadata

**`0x02` · Request ID · 7 payload bytes**

| Offset | Encoding | Field | Meaning |
| ---: | --- | --- | --- |
| 0 | `u8` | `http_major` | HTTP major version |
| 1 | `u8` | `http_minor` | HTTP minor version |
| 2 | `u8` | `category_flags` | Protocol category and rewrite flag |
| 3 | `u32` | `connection_id` | Connection carrying this exchange |

The header contains the request ID. The payload supplies its connection ID at the unaligned offset 3. This frame carries no timestamp.

| Bits in `category_flags` | Expression | Interpretation |
| --- | --- | --- |
| 0–6 | `category_flags & 0x7f` | 0 for HTTP, 1 for WebSocket |
| 7 | `(category_flags & 0x80) != 0` | The app marked the exchange as rewritten |

For example, `01 01 81 00 00 00 02` describes HTTP/1.1, WebSocket category, rewrite flag set, connection ID 2. The high bit is independent of the category.

### HTTP data

Each of these frames stores a single `bytes[N]` field starting at payload offset 0. The frame length covers the entire block, including any HTTP line endings.

| Direction | Header block | Body chunk |
| --- | --- | --- |
| Request | `0x03` · Request line and headers | `0x04` · Request body bytes |
| Response | `0x06` · Status line and headers | `0x07` · Response body bytes |

HTTP/1.x header blocks end in `\r\n\r\n`. Use N to find the frame boundary even if the HTTP text is malformed. A body can span multiple frames. Concatenate chunks in file order for each request ID and direction before applying HTTP content decoding.

### Transfer events

**`0x05` send · `0x08` receive · Request ID · 12 payload bytes**

| Offset | Encoding | Field | Meaning |
| ---: | --- | --- | --- |
| 0 | `u64` | `event_ms` | Time of this transfer |
| 8 | `u32` | `byte_count` | Bytes transferred in this event |

The event length is always 12. The last four bytes hold one 32-bit count. For each request, sum `byte_count` separately for sends and receives. These totals include transfers of headers and bodies.

A send event can follow a request header or body block. A receive event can follow a response header or body block. When the direction, request ID and byte count match the immediately preceding block, a reader can associate the event time with that block.

**Stored bytes and transferred bytes can differ.** The writer can omit body data while recording transfer events, including during CONNECT tunneling. A standalone event is valid. Count each transfer once and track stored payload lengths separately.

### Completion and closure

| Type | Scope | Payload | Effect |
| --- | --- | --- | --- |
| `0x09` | Request ID | Empty | Marks the exchange complete. It carries no timestamp. |
| `0x0a` | Connection ID | `closed_ms` as `u64` at offset 0 | Records when the connection closed. |

An exchange can finish while its connection remains open for reuse. Closure applies to the connection regardless of the HTTP method. When these frames occur consecutively with the same numeric ID, consume eight bytes for completion and then sixteen bytes for closure.

## Reconstruction

### Linking requests to connections

Keep separate maps for connections and requests within each file. A request ID can equal a connection ID. Resolve the relationship through the `connection_id` field of `0x02` even when the numbers coincide.

Frames for different exchanges can interleave. Route each frame using its type and ID. A later request can refer to an existing connection without repeating its destination or setup frames. For example, a metadata frame with header ID 7 and payload `01 01 00 00 00 00 02` links request 7 to connection 2. Response frames for this exchange carry ID 7. A close frame for the connection carries ID 2.

### URL schemes

For a relative target, the app selects the scheme using the request category and the referenced connection's TLS setup time.

| Category | `tls_start_ms == 0` | `tls_start_ms > 0` |
| --- | --- | --- |
| HTTP (0) | `http` | `https` |
| WebSocket (1) | `ws` | `wss` |

Preserve absolute URLs and CONNECT authority targets as supplied. If connection setup is missing or the category is unknown, leave the inferred scheme unresolved.

### Derived timings

The file stores event timestamps. Consumers such as a HAR exporter can derive the following intervals in milliseconds. For one request ID, take the first and last `event_ms` in file order for each direction.

| Scope | Interval | Calculation |
| --- | --- | --- |
| Connection | DNS lookup | `dns_end_ms - dns_start_ms` |
| Connection | Setup including TLS | `connect_end_ms - connect_start_ms` |
| Connection | TLS portion, if present | `connect_end_ms - tls_start_ms` |
| Exchange | Sending | `last_send_ms - first_send_ms` |
| Exchange | Waiting | `first_receive_ms - last_send_ms` |
| Exchange | Receiving | `last_receive_ms - first_receive_ms` |

A single event gives a zero observed span for that direction. Leave an interval unknown if an endpoint is unavailable or the difference is negative. The first send event gives the earliest recorded send time for that exchange.

Include DNS and setup times once per connection. Setup already includes its TLS portion. For CONNECT, the event stream can include later tunnel traffic, so its full span may exceed the duration of the handshake.

## Example file

This synthetic 336-byte file contains one HTTPS exchange. The client sends `POST /` to `example.test` with the body `Hi`. The server replies `200 OK` with the body `OK`. The example uses every frame type.

Each frame begins with the three hexadecimal groups `length type id`. Indented lines continue the preceding payload. The whitespace is for readability. The entire block can be passed to Python's `bytes.fromhex()`.

```text
01 00
00002b 00 00000001  00000000000003e8 00000000000003ed 01bb
                    000c 6578616d706c652e74657374 0009 3139322e302e322e31
000018 01 00000001  00000000000003ed 00000000000003f7 000000000000040b
000007 02 00000001  01 01 00 00000001
00003a 03 00000001  504f5354202f20485454502f312e310d0a
                    486f73743a206578616d706c652e746573740d0a
                    436f6e74656e742d4c656e6774683a20320d0a 0d0a
00000c 05 00000001  0000000000000410 0000003a
000002 04 00000001  4869
00000c 05 00000001  0000000000000412 00000002
000026 06 00000001  485454502f312e3120323030204f4b0d0a
                    436f6e74656e742d4c656e6774683a20320d0a 0d0a
00000c 08 00000001  0000000000000424 00000026
000002 07 00000001  4f4b
00000c 08 00000001  0000000000000427 00000002
000000 09 00000001
000008 0a 00000001  000000000000044c
```

| File offsets | Decoded result |
| --- | --- |
| 2, 53 | `example.test` at `192.0.2.1`, port 443. DNS takes 5 ms. Connection setup takes 30 ms, including 20 ms of TLS. |
| 85 | HTTP/1.1 request 1 uses connection 1. |
| 100, 166, 186, 196 | 58 header bytes and 2 body bytes sent. Send events occur at 1040 and 1042 ms. |
| 216, 262, 282, 292 | 38 header bytes and 2 body bytes received. Receive events occur at 1060 and 1063 ms. |
| 312, 320 | Exchange 1 completes. Connection 1 closes at 1100 ms. The next offset is 336, exactly EOF. |

The calculated exchange intervals are 2 ms sending, 18 ms waiting and 3 ms receiving. The close time contributes to none of these intervals.

## Validation

1. Verify the two-byte file prefix. Begin decoding at offset 2.
2. At each frame boundary, stop at EOF. If only one to seven bytes remain, report a truncated header.
3. Read the header and check `N <= remaining_bytes - 8`, counting the header in `remaining_bytes`. If this fails, report a truncated payload at the frame's starting offset.
4. Check the type against the [frame table](#frame-types). Report unknown types as unsupported and mismatched payload sizes as malformed. For `0x00`, validate both nested lengths before accessing the strings.
5. Decode within the payload bounds and advance by `8 + N`. Keep earlier complete frames if a later frame is truncated. An absent response, completion or close event at a frame boundary leaves the corresponding state unresolved.

## Evidence

This description comes from static analysis of the ARM64 writer in `HttpCatcherPacketTunnel` and reader in `HttpCatcher`. Field names in this document describe their roles. The individual meanings of the two prefix bytes remain unknown.

<details>
<summary>Build 304 implementation offsets</summary>

Offsets are relative to the beginning of each ARM64 Mach-O slice, excluding the universal binary header and the runtime load address.

| Component | Offsets | Role |
| --- | --- | --- |
| Writer | `0x1BB90`, `0x1E654` | File prefix and frame header |
| Writer | `0x1E4F8`, `0x1E730`, `0x1E81C` | Destination, connection setup and request metadata |
| Writer | `0x1E8F8`, `0x1E970`, `0x1EA20`, `0x1EA34` | HTTP data, transfer events, completion and closure |
| Reader | `0xD9024`, `0xD8B28`, `0xD8F78` | Frame header, type dispatch and advancement |
| Reader | `0xD8BF8`, `0xD8C48`, `0xD8F4C` | Connection timestamps, request metadata and connection reuse |
| Reader | `0xD8E18`, `0xD8F00`, `0xD8F34`, `0xD8F3C` | Transfer accounting, completion and closure |

</details>
