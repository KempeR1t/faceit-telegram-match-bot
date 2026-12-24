"""One HTTPS request per systemd socket activation. No bot credentials."""
import hmac
import json
import os
from pathlib import Path
import re
import signal
import socket
import sqlite3
import ssl
import time
from http.server import BaseHTTPRequestHandler
from contextlib import closing

MATCH = re.compile(r"1-[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", re.I)
MAX_BODY = 256 * 1024


def accept_event(event, state):
    if not isinstance(event, dict):
        return 400
    if event.get("event") != "match_status_finished":
        return 204
    data = event.get("payload")
    if not isinstance(data, dict):
        return 400
    game = data.get("game", data.get("game_id"))
    if game and game != "cs2":
        return 204
    mid = data.get("id") or data.get("match_id")
    if not isinstance(mid, str) or not MATCH.fullmatch(mid):
        return 400
    now = int(time.time())
    with closing(sqlite3.connect(state / "events.sqlite", timeout=2)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, received INTEGER)")
        db.execute("DELETE FROM events WHERE received < ?", (now - 30 * 86400,))
        inserted = db.execute("INSERT OR IGNORE INTO events VALUES (?,?)",
                              (mid.lower(), now)).rowcount
        if inserted:
            # Only wake the existing history checker. Never trust webhook stats or recipients.
            (state / "wake").touch()
    print("match_status_finished", "new" if inserted else "duplicate", flush=True)
    return 200


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Do not log request content, paths or credentials.

    def send_error(self, code, *args, **kwargs):
        self.finish_request(code if code != 501 else 405)

    def finish_request(self, code):
        self.close_connection = True
        self.send_response_only(code)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_POST(self):
        if self.path != "/faceit":
            return self.finish_request(404)
        tokens = self.headers.get_all("X-Faceit-Secret", [])
        if len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode(), self.server.secret):
            return self.finish_request(403)
        lengths = self.headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in self.headers or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,9}", lengths[0])):
            return self.finish_request(400)
        size = int(lengths[0])
        if size > MAX_BODY:
            return self.finish_request(413)
        try:
            body = self.rfile.read(size)
            if len(body) != size:
                return self.finish_request(400)
            status = accept_event(json.loads(body), self.server.state)
        except (ValueError, RecursionError):
            status = 400
        except (OSError, sqlite3.Error):
            status = 503
        print("authenticated POST", status, flush=True)
        self.finish_request(status)


def main():
    from types import SimpleNamespace
    signal.alarm(12)
    creds = Path(os.environ["CREDENTIALS_DIRECTORY"])
    secret = (creds / "secret").read_bytes().strip()
    if not re.fullmatch(rb"[0-9a-f]{64}", secret):
        raise ValueError("Invalid webhook secret")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(creds / "cert", creds / "key")
    server = SimpleNamespace(secret=secret, state=Path(os.environ["STATE_DIRECTORY"]))
    with socket.socket(fileno=0) as conn:
        conn.settimeout(6)
        try:
            with context.wrap_socket(conn, server_side=True) as tls:
                Handler(tls, tls.getpeername(), server)
        except (OSError, TimeoutError):
            pass


if __name__ == "__main__":
    main()
