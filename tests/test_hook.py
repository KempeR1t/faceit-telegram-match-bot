import json
from pathlib import Path
import socket
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from deploy.faceit_hook import Handler


class HookTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name)
        self.event = {"event": "match_status_finished", "payload": {
            "id": "1-11111111-2222-4333-8444-555555555555", "game": "cs2"}}

    def post(self, token="test", extra="", body=None):
        body = json.dumps(self.event).encode() if body is None else body
        request = (f"POST /faceit HTTP/1.1\r\nX-Faceit-Secret: {token}\r\n"
                   f"Content-Length: {len(body)}\r\n{extra}\r\n").encode()
        client, server = socket.socketpair()
        with client, server:
            client.sendall(request + body)
            client.shutdown(socket.SHUT_WR)
            Handler(server, ("localhost", 1), SimpleNamespace(secret=b"test", state=self.state))
            return int(client.recv(1024).split()[1])

    def test_auth_and_input(self):
        self.assertEqual(self.post("wrong"), 403)
        self.assertEqual(self.post(extra="X-Faceit-Secret: test\r\n"), 403)
        self.assertEqual(self.post(extra="Transfer-Encoding: chunked\r\n"), 400)
        self.assertEqual(self.post(body=b"{"), 400)
        self.event["payload"]["id"] = "invalid"
        self.assertEqual(self.post(), 400)
        self.event["event"] = "other"
        self.assertEqual(self.post(), 204)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_repeated_match_wakes_only_once(self):
        self.assertEqual(self.post(), 200)
        (self.state / "wake").unlink()
        self.assertEqual(self.post(), 200)
        self.assertFalse((self.state / "wake").exists())
        db = sqlite3.connect(self.state / "events.sqlite")
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
