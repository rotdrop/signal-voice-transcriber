import base64
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from signal_voice_transcriber.nextcloud import NextcloudClient, NextcloudError


class DavHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _authorized(self):
        expected = "Basic " + base64.b64encode(b"bot:secret").decode()
        if self.headers.get("Authorization") != expected:
            self.send_response(401)
            self.end_headers()
            return False
        return True

    def _reply(self, status, body=b""):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_MKCOL(self):
        if self._authorized():
            exists = self.path in self.server.folders
            self.server.folders.add(self.path)
            self._reply(405 if exists else 201)

    def do_PUT(self):
        if self._authorized():
            self.server.files[self.path] = self.rfile.read(int(self.headers["Content-Length"]))
            self._reply(201)

    def do_GET(self):
        if self._authorized():
            if self.path in self.server.files:
                self._reply(200, self.server.files[self.path])
            else:
                self._reply(404)

    def do_DELETE(self):
        if self._authorized():
            self._reply(204 if self.server.files.pop(self.path, None) is not None else 404)


class NextcloudClientTests(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), DavHandler)
        self.server.files = {}
        self.server.folders = set()
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = "http://127.0.0.1:{}/".format(self.server.server_port)
        self.client = NextcloudClient(self.url, "bot", "secret")

    def test_folder_upload_download_delete_roundtrip(self):
        base = "/remote.php/dav/files/bot"
        self.client.ensure_folder("Signal Voice/Messages")
        self.client.ensure_folder("Signal Voice/Messages")
        self.assertEqual(self.server.folders, {base + "/Signal%20Voice", base + "/Signal%20Voice/Messages"})

        self.client.upload("Signal Voice/Messages/a b.aac", b"audio", "audio/aac")
        self.assertEqual(self.server.files, {base + "/Signal%20Voice/Messages/a%20b.aac": b"audio"})
        self.assertEqual(self.client.download("Signal Voice/Messages/a b.aac"), b"audio")
        self.assertIsNone(self.client.download("Signal Voice/Messages/missing.txt"))
        self.client.delete("Signal Voice/Messages/a b.aac")
        self.client.delete("Signal Voice/Messages/a b.aac")
        self.assertEqual(self.server.files, {})

    def test_authentication_failure_raises(self):
        client = NextcloudClient(self.url, "bot", "wrong")
        with self.assertRaises(NextcloudError):
            client.download("x.txt")


if __name__ == "__main__":
    unittest.main()
