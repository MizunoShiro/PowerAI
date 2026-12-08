from __future__ import annotations

import http.client
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from historian_upload import sanitize_historian_upload, trim_historian_response


HOST = "127.0.0.1"
PORT = 9999
HISTORIAN_PORT = 9998
ANALYZER_PORT = 8000
BUFFER_SIZE = 1024 * 1024
UPSTREAM_TIMEOUT = 30 * 60
CLIENT_UPLOAD_TIMEOUT = 5 * 60
HISTORIAN_UPLOAD_LOCK = threading.Lock()
HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "expect",
}


class IncompleteRequestBody(ConnectionError):
    pass


class GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path == "/historian":
            location = "/historian/?" + parsed.query if parsed.query else "/historian/"
            self.send_response(308)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        self._proxy()

    def do_HEAD(self) -> None:
        self._proxy()

    def do_POST(self) -> None:
        self._proxy()

    def do_PUT(self) -> None:
        self._proxy()

    def do_DELETE(self) -> None:
        self._proxy()

    def do_OPTIONS(self) -> None:
        self._proxy()

    def log_message(self, format: str, *args: object) -> None:
        return

    def _target(self) -> tuple[int, str]:
        parsed = urlsplit(self.path)
        path = parsed.path
        embedded_alias = False
        if path == "/historian" or path.startswith("/historian/"):
            path = path[len("/historian"):] or "/"
            port = HISTORIAN_PORT
        elif path == "/problem" or path.startswith("/problem/"):
            path = path[len("/problem"):] or "/"
            port = ANALYZER_PORT
            embedded_alias = True
        elif path == "/feedback" or path.startswith("/feedback/"):
            path = path[len("/feedback"):] or "/"
            port = ANALYZER_PORT
            embedded_alias = True
        elif path == "/api" or path.startswith("/api/"):
            port = ANALYZER_PORT
        else:
            # The gateway root is the unified Power AI workbench. Battery
            # Historian remains available through the explicit /historian/ skill.
            port = ANALYZER_PORT
        query = parse_qsl(parsed.query, keep_blank_values=True)
        if embedded_alias and not any(key == "embedded" for key, _ in query):
            query.append(("embedded", "1"))
        return port, urlunsplit(("", "", path, urlencode(query), ""))

    def _proxy(self) -> None:
        port, target_path = self._target()
        if not any(marker in self.path for marker in ("/static/", "/compiled/", "/fonts/", "/images/", "/third_party/")):
            print(
                f"[Gateway] {time.strftime('%H:%M:%S')} {self.command} {self.path} "
                f"from {self.client_address[0]} len={self.headers.get('Content-Length', '-')}",
                flush=True,
            )
        historian_upload = self.command == "POST" and port == HISTORIAN_PORT
        lock_acquired = False
        if historian_upload:
            lock_acquired = HISTORIAN_UPLOAD_LOCK.acquire(blocking=False)
            if not lock_acquired:
                self._send_text_response(
                    429,
                    "Battery Historian is already analyzing another report. Wait for it to finish, then retry.",
                )
                return

        started_at = time.monotonic()
        content_length_header = self.headers.get("Content-Length")
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if transfer_encoding and transfer_encoding != "identity":
            self._send_text_response(411, "Power AI requires uploads with a Content-Length header.")
            if lock_acquired:
                HISTORIAN_UPLOAD_LOCK.release()
            return
        if self.command in {"POST", "PUT"} and content_length_header is None:
            self._send_text_response(411, "Power AI could not determine the upload size. Please retry the upload.")
            if lock_acquired:
                HISTORIAN_UPLOAD_LOCK.release()
            return

        try:
            content_length = int(content_length_header or "0")
        except ValueError:
            self._send_text_response(400, "Invalid Content-Length header.")
            if lock_acquired:
                HISTORIAN_UPLOAD_LOCK.release()
            return

        if historian_upload:
            print(
                f"[Gateway] Historian upload started: {content_length / (1024 * 1024):.1f} MB",
                flush=True,
            )

        content_type = self.headers.get("Content-Type") or ""
        buffer_upload = historian_upload and content_type.lower().startswith("multipart/form-data")
        connection = http.client.HTTPConnection(HOST, port, timeout=UPSTREAM_TIMEOUT)
        try:
            self.connection.settimeout(CLIENT_UPLOAD_TIMEOUT)
            body: bytes | None = None
            if buffer_upload:
                # Historian picks a random bugreport when a ZIP embeds several, so the
                # upload is buffered and reduced to the main bugreport first.
                body = self._read_body(content_length)
                body, notes = self._sanitize_historian_body(body, content_type)
                for note in notes:
                    print(f"[Gateway] Historian ZIP: {note}", flush=True)

            connection.putrequest(
                self.command,
                target_path,
                skip_host=True,
                skip_accept_encoding=True,
            )
            for name, value in self.headers.items():
                lower_name = name.lower()
                if lower_name in HOP_BY_HOP_HEADERS or lower_name == "host":
                    continue
                if body is not None and lower_name == "content-length":
                    continue
                connection.putheader(name, value)
            if body is not None:
                connection.putheader("Content-Length", str(len(body)))
            connection.putheader("Host", f"{HOST}:{port}")
            connection.putheader("Connection", "close")
            connection.endheaders()

            if body is not None:
                view = memoryview(body)
                for offset in range(0, len(body), BUFFER_SIZE):
                    connection.send(view[offset:offset + BUFFER_SIZE])
            else:
                remaining = content_length
                while remaining > 0:
                    chunk = self.rfile.read1(min(BUFFER_SIZE, remaining))
                    if not chunk:
                        raise IncompleteRequestBody(
                            f"client disconnected with {remaining} of {content_length} bytes remaining"
                        )
                    connection.send(chunk)
                    remaining -= len(chunk)

            response = connection.getresponse()
            trimmed_body: bytes | None = None
            if historian_upload and response.status == 200 and not response.getheader("Content-Encoding"):
                trimmed_body = response.read()
                trimmed_body, trim_notes = trim_historian_response(trimmed_body)
                for note in trim_notes:
                    print(f"[Gateway] Historian response: {note}", flush=True)
            self.send_response(response.status, response.reason)
            force_no_store = (
                self.command == "POST"
                or target_path == "/"
                or target_path.startswith("/static/custom-historian.js")
            )
            for name, value in response.getheaders():
                lower_name = name.lower()
                if lower_name in HOP_BY_HOP_HEADERS:
                    continue
                if trimmed_body is not None and lower_name == "content-length":
                    continue
                if force_no_store and lower_name in {"cache-control", "expires", "pragma"}:
                    continue
                self.send_header(name, value)
            if force_no_store:
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
            elif port == HISTORIAN_PORT and not response.getheader("Cache-Control"):
                # Historian static files only carry Last-Modified, so browsers may reuse
                # stale copies without asking. Force revalidation (cheap 304 on loopback).
                self.send_header("Cache-Control", "no-cache")
            if trimmed_body is not None:
                self.send_header("Content-Length", str(len(trimmed_body)))
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()

            if trimmed_body is not None:
                self.wfile.write(trimmed_body)
            elif self.command != "HEAD":
                while True:
                    chunk = response.read(BUFFER_SIZE)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            if historian_upload:
                elapsed = time.monotonic() - started_at
                print(f"[Gateway] Historian upload completed in {elapsed:.1f}s", flush=True)
        except IncompleteRequestBody as error:
            if historian_upload:
                print(f"[Gateway] Historian upload aborted: {error}", flush=True)
            connection.close()
            if not self.wfile.closed:
                self._send_text_response(400, "The report upload was interrupted. Please select the file and retry.")
        except socket.timeout:
            if historian_upload:
                print("[Gateway] Historian upload timed out", flush=True)
            connection.close()
            if not self.wfile.closed:
                self._send_text_response(504, "The report upload timed out. Please retry.")
        except (ConnectionError, OSError, http.client.HTTPException) as error:
            if historian_upload:
                print(f"[Gateway] Historian upstream error: {error}", flush=True)
            if not self.wfile.closed:
                self._send_text_response(502, f"Gateway upstream error: {error}")
        finally:
            connection.close()
            if lock_acquired:
                HISTORIAN_UPLOAD_LOCK.release()

    def _read_body(self, content_length: int) -> bytes:
        body = bytearray()
        while len(body) < content_length:
            chunk = self.rfile.read1(min(BUFFER_SIZE, content_length - len(body)))
            if not chunk:
                raise IncompleteRequestBody(
                    f"client disconnected with {content_length - len(body)} of {content_length} bytes remaining"
                )
            body += chunk
        return bytes(body)

    @staticmethod
    def _sanitize_historian_body(body: bytes, content_type: str) -> tuple[bytes, list[str]]:
        try:
            return sanitize_historian_upload(body, content_type)
        except Exception as error:  # noqa: BLE001 - never block an upload on cleanup
            return body, [f"kept original upload (sanitize failed: {error})"]

    def _send_text_response(self, status: int, message: str) -> None:
        body = message.encode("utf-8", errors="replace")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        self.close_connection = True


if __name__ == "__main__":
    ThreadingHTTPServer((HOST, PORT), GatewayHandler).serve_forever()
