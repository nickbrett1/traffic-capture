"""Read the ustreamer MJPEG stream (http://tiny:8080/stream).

ustreamer emits multipart parts like:

    --boundarydonotcross\r\n
    Content-Type: image/jpeg\r\n
    Content-Length: 870284\r\n
    X-Timestamp: 1797641798.481000\r\n
    \r\n
    <jpeg bytes>

We read headers, honour Content-Length when present, and fall back to scanning
for the JPEG EOI marker when it is not.
"""

from __future__ import annotations

import http.client
from dataclasses import dataclass
from urllib.parse import urlparse


class StreamError(Exception):
    """The stream could not be read; the caller records a gap and reconnects."""


@dataclass
class Frame:
    data: bytes
    source_timestamp: float | None = None


class MjpegStream:
    def __init__(self, base_url: str, timeout: float = 5.0) -> None:
        parsed = urlparse(base_url)
        if not parsed.hostname:
            raise StreamError(f"invalid source URL: {base_url!r}")
        self.host = parsed.hostname
        self.port = parsed.port or 80
        self.path = (parsed.path.rstrip("/") if parsed.path else "") + "/stream"
        self.timeout = timeout
        self._conn: http.client.HTTPConnection | None = None
        self._resp: http.client.HTTPResponse | None = None

    def connect(self) -> None:
        self._conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            self._conn.request("GET", self.path, headers={"Accept": "multipart/x-mixed-replace"})
            resp = self._conn.getresponse()
        except OSError as exc:
            self.close()
            raise StreamError(f"connect failed: {exc}") from exc
        if resp.status != 200:
            status = resp.status
            self.close()
            raise StreamError(f"stream returned HTTP {status}")
        if self._conn.sock is not None:
            self._conn.sock.settimeout(self.timeout)
        self._resp = resp

    def close(self) -> None:
        try:
            if self._resp is not None:
                self._resp.close()
        except OSError:
            pass
        try:
            if self._conn is not None:
                self._conn.close()
        except OSError:
            pass
        self._resp = None
        self._conn = None

    def _readline(self) -> bytes:
        assert self._resp is not None
        try:
            line = self._resp.readline()
        except (TimeoutError, OSError, http.client.HTTPException) as exc:
            raise StreamError(f"read failed: {exc}") from exc
        if not line:
            raise StreamError("stream closed")
        return line

    def _read_exact(self, n: int) -> bytes:
        assert self._resp is not None
        buf = bytearray()
        try:
            while len(buf) < n:
                chunk = self._resp.read(n - len(buf))
                if not chunk:
                    raise StreamError("stream closed mid-frame")
                buf.extend(chunk)
        except (TimeoutError, OSError, http.client.HTTPException) as exc:
            raise StreamError(f"read failed: {exc}") from exc
        return bytes(buf)

    def _read_until_eoi(self) -> bytes:
        assert self._resp is not None
        buf = bytearray()
        try:
            while True:
                chunk = self._resp.read(65536)
                if not chunk:
                    raise StreamError("stream closed mid-frame")
                buf.extend(chunk)
                idx = buf.find(b"\xff\xd9")
                if idx != -1:
                    return bytes(buf[: idx + 2])
        except (TimeoutError, OSError, http.client.HTTPException) as exc:
            raise StreamError(f"read failed: {exc}") from exc

    def read_frame(self) -> Frame:
        """Read the next JPEG frame; raises StreamError on timeout/close."""
        if self._resp is None:
            self.connect()
        headers: dict[str, str] = {}
        # Skip boundary lines / blank lines until a header block starts.
        while True:
            line = self._readline().strip()
            if not line:
                continue
            if line.startswith(b"--"):
                continue
            key, _, value = line.decode("latin-1").partition(":")
            headers[key.strip().lower()] = value.strip()
            break
        while True:
            line = self._readline().strip()
            if not line:
                break
            key, _, value = line.decode("latin-1").partition(":")
            headers[key.strip().lower()] = value.strip()
        content_length = headers.get("content-length")
        if content_length and content_length.isdigit():
            data = self._read_exact(int(content_length))
        else:
            data = self._read_until_eoi()
        if not data.startswith(b"\xff\xd8"):
            raise StreamError("part did not start with a JPEG SOI marker")
        source_ts = None
        ts_raw = headers.get("x-timestamp")
        if ts_raw:
            try:
                source_ts = float(ts_raw)
            except ValueError:
                source_ts = None
        return Frame(data=data, source_timestamp=source_ts)
