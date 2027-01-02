"""Command-line frame inspection and session metrics."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from .frames import DecodeError, Frame, iter_frames
from .privacy import private_opener, redact_url
from .session import Message, Session


def _describe(frame: Frame) -> str:
    """Show frame boundaries and structured fields without dumping HTTP bytes."""
    summary = (
        f"0x{frame.offset:08X}-0x{frame.end:08X} {frame.type.name} "
        f"id={frame.id} length={frame.length}"
    )
    if frame.payload is None or isinstance(frame.payload, bytes):
        return summary
    return f"{summary} {frame.payload}"


def _message_stats(message: Message) -> dict:
    return {
        "header_bytes": message.total_header_size,
        "body_bytes": message.body_size,
        "transferred_bytes": message.transferred_bytes,
        "first_ms": message.first_ms,
        "last_ms": message.last_ms,
    }


def _metrics(session: Session, *, redact: bool) -> dict:
    connections = []
    for connection in session.connections.values():
        dest = connection.destination
        connections.append(
            {
                "connection_id": connection.id,
                "host": dest.host.decode("utf-8", "replace") if dest else None,
                "address": dest.address.decode("utf-8", "replace") if dest else None,
                "port": dest.port if dest else None,
                "dns_start_ms": dest.dns_start_ms if dest else None,
                "dns_end_ms": dest.dns_end_ms if dest else None,
                "setup": asdict(connection.setup) if connection.setup else None,
                "closed_ms": connection.closed_ms,
            }
        )
    exchanges = [
        {
            "request_id": exchange.id,
            "metadata": asdict(exchange.metadata) if exchange.metadata else None,
            "method": exchange.method,
            "url": redact_url(exchange.url) if redact else exchange.url,
            "status": exchange.status,
            "completed": exchange.completed,
            "request": _message_stats(exchange.request),
            "response": _message_stats(exchange.response),
            "timings_ms": exchange.timings(),
        }
        for exchange in session.exchanges.values()
    ]
    return {"connections": connections, "exchanges": exchanges}


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect HTTP Catcher frames and timings.")
    parser.add_argument("session", type=Path, help="Binary session file")
    parser.add_argument("--outdir", type=Path, help="Output directory (default: result_<stem>)")
    parser.add_argument("--report-gaps", action="store_true", help="Report any undecoded suffix")
    parser.add_argument("--redact", action="store_true", help="Limit metrics URLs to origins")
    parser.add_argument("--min-gap-bytes", type=int, default=1, help="Minimum reported suffix size")
    args = parser.parse_args()
    path = args.session
    stem = path.stem
    outdir = args.outdir or Path(f"result_{stem}")
    log_path = outdir / f"{stem}.txt"
    status_path = outdir / f"{stem}.status.txt"
    metrics_path = outdir / f"{stem}.metrics.json"
    gaps_path = outdir / f"{stem}.gaps.txt"
    session = Session(keep_bodies=False)
    failure = None

    try:
        outputs = [log_path, status_path, metrics_path]
        if args.report_gaps:
            outputs.append(gaps_path)
        if any(output.exists() and output.samefile(path) for output in outputs):
            parser.error("output would overwrite the input session")
        if not path.is_file():
            parser.exit(1, f"{parser.prog}: expected an input file at {path}\n")
        outdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (
            path.open("rb") as source,
            open(log_path, "w", encoding="utf-8", opener=private_opener) as log,
        ):
            try:
                for frame in iter_frames(source):
                    session.add(frame)
                    print(_describe(frame), file=log)
            except DecodeError as error:
                failure = error

        with open(status_path, "w", encoding="utf-8", opener=private_opener) as status:
            status.write(f"{failure}\n" if failure else "")
        with open(metrics_path, "w", encoding="utf-8", opener=private_opener) as metrics:
            json.dump(_metrics(session, redact=args.redact), metrics, indent=2)
            metrics.write("\n")

        if args.report_gaps:
            size = path.stat().st_size
            end = failure.offset if failure else size
            gap = ""
            if failure and size - end >= args.min_gap_bytes:
                gap = f"0x{end:08X}-0x{size:08X} ({size - end} bytes)\n"
            with open(gaps_path, "w", encoding="utf-8", opener=private_opener) as gaps:
                gaps.write(gap)
            print(f"Coverage: {end}/{size} bytes")
    except OSError as error:
        parser.exit(1, f"{parser.prog}: {error}\n")

    if failure:
        parser.exit(1, f"{parser.prog}: {failure}\n")


if __name__ == "__main__":
    main()
