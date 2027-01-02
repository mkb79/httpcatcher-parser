"""Build independent wire samples using the field widths in the format reference."""

from struct import pack

PREFIX = b"\x01\x00"

# The complete worked example, including all eleven frame types.
EXAMPLE = bytes.fromhex("""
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
""")


def frame(kind: int, data: bytes = b"", identifier: int = 1) -> bytes:
    return len(data).to_bytes(3) + bytes([kind]) + identifier.to_bytes(4) + data


def connection(host: bytes = b"example.test", port: int = 443, tls: int = 1015) -> bytes:
    address = b"2001:db8::1"
    destination = pack(">QQHH", 0, 0, port, len(host)) + host + pack(">H", len(address)) + address
    return frame(0, destination) + frame(1, pack(">QQQ", 1005, tls, 1035))


def metadata(identifier: int = 1, flags: int = 0) -> bytes:
    return frame(2, pack(">BBBI", 1, 1, flags, 1), identifier)


def event(kind: int, time: int, count: int, identifier: int = 1) -> bytes:
    return frame(kind, pack(">QI", time, count), identifier)


AUTH_FLOW = (
    PREFIX
    + connection()
    + metadata()
    + frame(3, b"POST /login HTTP/1.1\r\nHost: example.test\r\n\r\n")
    + event(5, 1040, 0)
    + frame(4, b"secret-input")
    + frame(
        6,
        b"HTTP/1.1 302 Found\r\nSet-Cookie: sid=secret-cookie; Path=/secret-scope; HttpOnly\r\n"
        b"Location: /account?code=secret-location\r\nContent-Type: text/plain; x=secret-type\r\n\r\n",
    )
    + event(8, 1050, 0)
    + frame(7, b"secret-token")
    + frame(9)
    + metadata(2)
    + frame(
        3,
        b"GET https://secret-user@example.test/secret-path?code=secret-query HTTP/1.1\r\n"
        b"Authorization: Bearer secret-token\r\nCookie: sid=secret-cookie\r\n\r\n",
        2,
    )
    + event(5, 1060, 0, 2)
    + frame(6, b"HTTP/1.1 200 OK\r\n\r\n", 2)
    + event(8, 1070, 0, 2)
    + frame(9, identifier=2)
)
