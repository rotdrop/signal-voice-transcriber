import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path

from signal_voice_transcriber.jsonrpc_client import SignalRpcClient, SignalRpcError


def notification(text):
    return {"jsonrpc": "2.0", "method": "receive", "params": {
        "account": "+999", "envelope": {"dataMessage": {"message": text}},
    }}


class JsonRpcTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / "socket")
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        self.server.listen()
        self.addCleanup(self.server.close)

    def serve(self, script):
        failures = []

        def run():
            try:
                with self.server.accept()[0] as connection:
                    script(connection, connection.makefile("rb"))
            except Exception as error:
                failures.append(error)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, failures

    @staticmethod
    def write(connection, message):
        connection.sendall((json.dumps(message) + "\n").encode())

    def test_notifications_received_during_request_are_kept_in_order(self):
        requests = []

        def script(connection, stream):
            self.write(connection, notification("first"))
            request = json.loads(stream.readline())
            requests.append(request)
            self.write(connection, notification("second"))
            self.write(connection, {"jsonrpc": "2.0", "id": request["id"],
                                    "result": {"results": [{"type": "SUCCESS"}]}})
            stream.readline()

        thread, failures = self.serve(script)
        client = SignalRpcClient(self.path, "+999")
        try:
            client.send_message("hi", group_id="G1", quote_timestamp=5, quote_author="+1")
            self.assertEqual(client.next_event(1)["envelope"]["dataMessage"]["message"], "first")
            self.assertEqual(client.next_event(1)["envelope"]["dataMessage"]["message"], "second")
        finally:
            client.close()
        thread.join(2)
        self.assertEqual(failures, [])
        self.assertEqual(requests[0]["method"], "send")
        self.assertEqual(requests[0]["params"], {
            "account": "+999", "message": "hi", "groupId": "G1",
            "quoteTimestamp": 5, "quoteAuthor": "+1",
        })

    def test_next_event_times_out_and_detects_closed_connection(self):
        closed = threading.Event()

        def script(connection, stream):
            closed.wait(2)

        thread, _ = self.serve(script)
        client = SignalRpcClient(self.path, "+999")
        try:
            self.assertIsNone(client.next_event(0.05))
            closed.set()
            thread.join(2)
            with self.assertRaises(SignalRpcError):
                client.next_event(1)
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
