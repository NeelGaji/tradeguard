"""Import a local LOBSTER Level 1 archive without extracting or redistributing it."""
import argparse
import csv
import hashlib
import io
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from itertools import zip_longest
from pathlib import Path
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

SAMPLE_URL = "https://php.lobsterdata.com/info/sample/LOBSTER_SampleFile_AAPL_2012-06-21_1.zip"
SAMPLE_SHA256 = "b50994786f2996ae3c349d6b11a07b412c981a417a17ece44f068f9e12e45058"
MAX_ARCHIVE_BYTES = 25 * 1024 * 1024
MAX_MEMBER_BYTES = 128 * 1024 * 1024
MAX_ROWS = 2_000_000
NAME = re.compile(r"([A-Z0-9.\-]{1,16})_(\d{4}-\d{2}-\d{2})_(\d+)_(\d+)_(message|orderbook)_1\.csv")
DAY_NS = 86_400 * 10**9


def download_sample(path):
    """Explicit opt-in download. Never overwrite an existing local archive."""
    with urlopen(SAMPLE_URL, timeout=60) as response:
        data = response.read(MAX_ARCHIVE_BYTES + 1)
    if len(data) > MAX_ARCHIVE_BYTES:
        raise ValueError("Archive exceeds size limit")
    checksum = hashlib.sha256(data).hexdigest()
    if checksum != SAMPLE_SHA256:
        raise ValueError("Official sample checksum changed; verify the new archive before using it")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(data)
    return checksum


def timestamp_ns(value):
    try:
        ticks = Decimal(value) * 10**9
        if not ticks.is_finite() or not 0 <= ticks < DAY_NS or ticks != ticks.to_integral_value():
            raise ValueError("Timestamp must be seconds after midnight at nanosecond precision")
        return int(ticks)
    except InvalidOperation as exc:
        raise ValueError("Invalid message timestamp") from exc


def read_lobster(path, *, offset=0, count=1000):
    """Return a contiguous, zero-indexed row window and source provenance.

    Reject a window containing a halt, dummy/invalid quotes or missing paired rows.
    Preserve nanosecond text, source ordering and Eastern daylight-saving conversion.
    """
    from market_replay import MAX_QUOTES, Quote

    if not 0 <= offset < MAX_ROWS or not 1 <= count <= MAX_QUOTES or offset + count > MAX_ROWS:
        raise ValueError("Invalid historical row window")
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_ARCHIVE_BYTES + 1)
    if len(raw) > MAX_ARCHIVE_BYTES:
        raise ValueError("Archive exceeds size limit")
    quotes = []
    rows = 0
    previous = -1
    halted = False
    try:
        with ZipFile(io.BytesIO(raw)) as archive:
            matching = []
            for info in archive.infolist():
                match = NAME.fullmatch(Path(info.filename).name)
                if match:
                    matching.append((info, match))
            if len(matching) != 2 or {m[5] for _, m in matching} != {"message", "orderbook"}:
                raise ValueError("Expected exactly one Level 1 message/orderbook CSV pair")
            members = {match[5]: (info, match) for info, match in matching}
            message, m = members["message"]
            book, b = members["orderbook"]
            if m.group(1, 2, 3, 4) != b.group(1, 2, 3, 4):
                raise ValueError("Message and orderbook filenames describe different sessions")
            if any(info.file_size > MAX_MEMBER_BYTES for info in (message, book)):
                raise ValueError("CSV member exceeds size limit")
            symbol, day = m.group(1, 2)
            session = date.fromisoformat(day)
            midnight = datetime.combine(session, datetime.min.time(), ZoneInfo("America/New_York"))
            with archive.open(message) as msg, archive.open(book) as ob:
                messages = csv.reader(io.TextIOWrapper(msg, encoding="ascii", newline=""))
                books = csv.reader(io.TextIOWrapper(ob, encoding="ascii", newline=""))
                for index, (event, quote) in enumerate(zip_longest(messages, books)):
                    rows += 1
                    try:
                        if rows > MAX_ROWS:
                            raise ValueError("Archive exceeds row limit")
                        if event is None or quote is None or len(event) != 6 or len(quote) != 4:
                            raise ValueError("Message/orderbook row alignment or column count mismatch")
                        ns = timestamp_ns(event[0])
                        if ns < previous:
                            raise ValueError("Nonchronological timestamp")
                        previous = ns
                        kind = int(event[1])
                        if kind not in range(1, 8):
                            raise ValueError("Unknown market event type")
                        if kind == 7:
                            if event[4] not in ("-1", "0", "1"):
                                raise ValueError("Unknown halt state")
                            halted = event[4] != "1"
                        if not offset <= index < offset + count:
                            continue
                        if halted or kind == 7:
                            raise ValueError("Historical window overlaps a trading halt")
                        ask, ask_size, bid, bid_size = map(int, quote)
                        if not 0 < bid <= ask <= 10**12 or not 0 < bid_size <= 10**9 or not 0 < ask_size <= 10**9:
                            raise ValueError("Invalid/crossed/empty top of book")
                        seconds, fraction = divmod(ns, 10**9)
                        utc = (midnight + timedelta(seconds=seconds)).astimezone(timezone.utc)
                        timestamp = utc.strftime("%Y-%m-%dT%H:%M:%S") + f".{fraction:09d}+00:00"
                        quotes.append(Quote(timestamp, symbol, bid, ask, bid_size, ask_size))
                    except (ValueError, ArithmeticError) as exc:
                        raise ValueError(f"LOBSTER row {rows}: {exc}") from exc
    except (BadZipFile, UnicodeError, csv.Error) as exc:
        raise ValueError("Invalid LOBSTER ZIP/CSV archive") from exc
    if len(quotes) != count:
        raise ValueError(f"Historical row window exceeds available rows ({rows})")
    provenance = {"format": "LOBSTER level 1", "archive_sha256": hashlib.sha256(raw).hexdigest(),
                  "symbol": symbol, "session_date": day, "source_timezone": "America/New_York",
                  "timestamp_precision": "nanoseconds", "offset": offset, "count": count,
                  "archive_rows": rows, "message_member": Path(message.filename).name,
                  "orderbook_member": Path(book.filename).name}
    return quotes, provenance


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download-sample", type=Path, required=True, help="Save official AAPL sample locally")
    args = parser.parse_args()
    print("Archive SHA-256:", download_sample(args.download_sample))
