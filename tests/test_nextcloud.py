import base64
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from signal_voice_transcriber.nextcloud import NextcloudClient, NextcloudError
from signal_voice_transcriber.config import Settings
from signal_voice_transcriber.daemon import TranscriberDaemon
from signal_voice_transcriber.jobs import JobStore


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

    def do_PROPFIND(self):
        if self._authorized():
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path not in self.server.files:
                self._reply(404)
                return
            body = (b'<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
                    b'<d:response><d:propstat><d:prop><oc:fileid>123</oc:fileid>'
                    b'</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>'
                    b'</d:response></d:multistatus>')
            self._reply(207, body)

    def _ocs_reply(self, data):
        self._reply(200, json.dumps({"ocs": {
            "meta": {"status": "ok", "statuscode": 200},
            "data": data,
        }}).encode())

    def do_GET(self):
        if self._authorized():
            path = urlsplit(self.path)
            if path.path == "/ocs/v2.php/taskprocessing/tasktypes":
                self._ocs_reply({"types": {"core:audio2text": {}}})
            elif path.path == "/ocs/v2.php/taskprocessing/tasks/app/signal_voice_transcriber":
                custom_id = parse_qs(path.query)["customId"][0]
                self._ocs_reply({"tasks": [t for t in self.server.tasks.values()
                                           if t["customId"] == custom_id]})
            elif path.path.startswith("/ocs/v2.php/taskprocessing/task/"):
                task_id = int(path.path.rsplit("/", 1)[1])
                if task_id in self.server.tasks:
                    self._ocs_reply({"task": self.server.tasks[task_id]})
                else:
                    self._reply(404)
            elif self.path in self.server.files:
                self._reply(200, self.server.files[self.path])
            else:
                self._reply(404)

    def do_POST(self):
        if self._authorized():
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.headers.get("OCS-APIRequest") != "true":
                self._reply(400)
                return
            self.server.payload = payload
            task = dict(payload, id=1, status="STATUS_SCHEDULED")
            self.server.tasks[1] = task
            self._ocs_reply({"task": task})

    def do_DELETE(self):
        if self._authorized():
            path = urlsplit(self.path).path
            if path.startswith("/ocs/v2.php/taskprocessing/task/"):
                self.server.tasks.pop(int(path.rsplit("/", 1)[1]), None)
                self._ocs_reply(None)
            else:
                self._reply(204 if self.server.files.pop(self.path, None) is not None else 404)


class NextcloudClientTests(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), DavHandler)
        self.server.files = {}
        self.server.folders = set()
        self.server.tasks = {}
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = "http://127.0.0.1:{}/".format(self.server.server_port)
        self.client = NextcloudClient(self.url, "bot", "secret")

    def test_folder_upload_delete_roundtrip(self):
        base = "/remote.php/dav/files/bot"
        self.client.ensure_folder("Signal Voice/Messages")
        self.client.ensure_folder("Signal Voice/Messages")
        self.assertEqual(self.server.folders, {base + "/Signal%20Voice", base + "/Signal%20Voice/Messages"})

        self.client.upload("Signal Voice/Messages/a b.aac", b"audio", "audio/aac")
        self.assertEqual(self.server.files, {base + "/Signal%20Voice/Messages/a%20b.aac": b"audio"})
        self.client.delete("Signal Voice/Messages/a b.aac")
        self.client.delete("Signal Voice/Messages/a b.aac")
        self.assertEqual(self.server.files, {})

    def test_authentication_failure_raises(self):
        client = NextcloudClient(self.url, "bot", "wrong")
        with self.assertRaises(NextcloudError):
            client.file_id("x.txt")

    def test_file_id_and_task_processing_roundtrip(self):
        self.client.upload("Signal Voice/a b.ogg", b"audio")
        self.assertEqual(self.client.file_id("Signal Voice/a b.ogg"), 123)
        self.client.check_task_type()
        self.assertEqual(self.client.find_tasks("id with spaces"), [])
        task = self.client.schedule_task(123, "id with spaces")
        self.assertEqual(self.server.payload, {
            "type": "core:audio2text", "input": {"input": 123},
            "appId": "signal_voice_transcriber", "customId": "id with spaces",
        })
        self.assertEqual(self.client.find_tasks("id with spaces"), [task])
        self.assertEqual(self.client.get_task(task["id"]), task)
        self.client.delete_task(task["id"])
        with self.assertRaises(NextcloudError) as error:
            self.client.get_task(task["id"])
        self.assertEqual(error.exception.status, 404)

    def test_invalid_or_missing_dav_file_id(self):
        for response in (
            b"<invalid",
            b'<d:multistatus xmlns:d="DAV:"/>',
            (b'<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
             b'<d:propstat><d:prop><oc:fileid>abc</oc:fileid></d:prop>'
             b'<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:multistatus>'),
        ):
            with self.subTest(response=response), patch.object(
                self.client, "_request", return_value=(207, response)
            ):
                with self.assertRaises(NextcloudError):
                    self.client.file_id("audio.ogg")

    def test_ocs_errors_and_missing_provider_are_reported(self):
        responses = (
            b"not-json",
            b'{"ocs":{"meta":{"status":"failure","message":"denied"},"data":null}}',
            b'{"ocs":{"meta":{"status":"ok"},"data":{"types":{}}}}',
        )
        for response in responses:
            with self.subTest(response=response), patch.object(
                self.client, "_request", return_value=(200, response)
            ):
                with self.assertRaises(NextcloudError):
                    self.client.check_task_type()

    def test_daemon_processes_task_over_webdav_and_ocs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "attachments").mkdir()
            (root / "attachments" / "audio.ogg").write_bytes(b"audio")
            settings = Settings(
                signal_number="+999", nextcloud_url=self.url, nextcloud_user="bot",
                nextcloud_password="secret", signal_data_path=directory,
                state_file=str(root / "state.json"),
            )
            signal = unittest.mock.Mock()
            daemon = TranscriberDaemon(settings, self.client, JobStore(settings.state_file))
            daemon.signal_client = signal
            daemon.handle_event({"account": "+999", "envelope": {
                "sourceNumber": "+123",
                "dataMessage": {"timestamp": 1234, "attachments": [{
                    "id": "audio.ogg", "contentType": "audio/ogg", "isVoiceNote": True,
                }]},
            }})
            daemon.poll()
            self.server.tasks[1].update(
                status="STATUS_SUCCESSFUL", output={"output": "Hello from Whisper"}
            )
            daemon.poll()
            signal.send_message.assert_called_once()
            self.assertIn("Hello from Whisper", signal.send_message.call_args.args[0])
            self.assertEqual(self.server.tasks, {})
            self.assertEqual(self.server.files, {})
            self.assertEqual(len(daemon.jobs), 0)


if __name__ == "__main__":
    unittest.main()
