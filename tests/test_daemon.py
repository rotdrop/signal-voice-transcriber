import os
import tempfile
import unittest
from pathlib import Path

from signal_voice_transcriber.config import Settings
from signal_voice_transcriber.daemon import TranscriberDaemon
from signal_voice_transcriber.jobs import JobStore
from signal_voice_transcriber.jsonrpc_client import SignalRpcResponseError
from signal_voice_transcriber.nextcloud import NextcloudError


class FakeNextcloud:
    def __init__(self):
        self.files = {}
        self.folders = set()
        self.fail_uploads = False

    def ensure_folder(self, path):
        self.folders.add(path)

    def upload(self, path, data, content_type):
        if self.fail_uploads:
            raise NextcloudError("offline")
        self.files[path] = data

    def download(self, path):
        return self.files.get(path)

    def delete(self, path):
        self.files.pop(path, None)


class FakeSignal:
    def __init__(self):
        self.sent = []
        self.fail = False

    def send_message(self, text, **kwargs):
        if self.fail:
            raise SignalRpcResponseError("send failed")
        self.sent.append(dict(kwargs, text=text))


def voice(identifier="abc.aac", **extra):
    return dict({"id": identifier, "contentType": "audio/aac", "isVoiceNote": True}, **extra)


def incoming(attachments, group=None, source="+123"):
    data = {"timestamp": 1700000000000, "attachments": attachments}
    if group:
        data["groupInfo"] = {"groupId": group, "type": "DELIVER"}
    return {"account": "+999", "envelope": {
        "sourceNumber": source, "timestamp": 1700000000000, "dataMessage": data,
    }}


def sent(attachments, destination):
    return {"account": "+999", "envelope": {
        "sourceNumber": "+999", "timestamp": 1700000000000,
        "syncMessage": {"sentMessage": {
            "timestamp": 1700000000000, "destinationNumber": destination,
            "attachments": attachments,
        }},
    }}


class DaemonTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        (root / "attachments").mkdir()
        for name in ("abc.aac", "def.aac", "song.mp3"):
            (root / "attachments" / name).write_bytes(b"audio-" + name.encode())
        self.now = 1000.0
        self.settings = Settings(
            signal_number="+999", nextcloud_url="https://cloud", nextcloud_user="bot",
            nextcloud_password="secret", signal_data_path=str(root),
            state_file=str(root / "state" / "jobs.json"), exclude=("+666",),
        )
        self.nextcloud = FakeNextcloud()
        self.signal = FakeSignal()
        self.daemon = self.make_daemon()

    def make_daemon(self, settings=None):
        settings = settings or self.settings
        daemon = TranscriberDaemon(
            settings, self.nextcloud, JobStore(settings.state_file), clock=lambda: self.now
        )
        daemon.signal_client = self.signal
        return daemon

    def test_voice_note_is_uploaded_and_transcript_posted_as_quoted_reply(self):
        self.daemon.handle_event(incoming([voice()]))
        remote = "Signal Voice Messages/1700000000000-abc.aac"
        self.assertEqual(self.nextcloud.files, {remote: b"audio-abc.aac"})

        self.daemon.poll()
        self.assertEqual(self.signal.sent, [])

        self.nextcloud.files["Signal Voice Messages/1700000000000-abc.txt"] = b" Hello world\n"
        self.daemon.poll()
        self.assertEqual(self.signal.sent, [{
            "text": "\U0001f399\ufe0f Transcript:\nHello world", "recipient": "+123",
            "group_id": None, "note_to_self": False,
            "quote_timestamp": 1700000000000, "quote_author": "+123",
        }])
        self.assertEqual(len(self.daemon.jobs), 0)
        self.assertEqual(self.nextcloud.files, {})

    def test_only_voice_notes_are_selected_by_default(self):
        self.daemon.handle_event(incoming([
            voice("song.mp3", contentType="audio/mpeg", isVoiceNote=False, filename="song.mp3"),
            {"id": "abc.aac", "contentType": "audio/aac"},  # older signal-cli: no flag, no name
            {"id": "def.aac", "contentType": "image/jpeg"},
        ]))
        self.assertEqual(list(self.nextcloud.files), ["Signal Voice Messages/1700000000000-abc.aac"])

    def test_audio_mode_selects_every_audio_attachment(self):
        from dataclasses import replace
        daemon = self.make_daemon(replace(self.settings, transcribe="audio"))
        daemon.handle_event(incoming([voice("song.mp3", isVoiceNote=False, filename="x.mp3")]))
        self.assertEqual(len(self.nextcloud.files), 1)

    def test_group_reply_and_multiple_parts(self):
        self.daemon.handle_event(incoming([voice("abc.aac"), voice("def.aac")], group="G1"))
        self.nextcloud.files["Signal Voice Messages/1700000000000-def.txt"] = b"second"
        self.daemon.poll()
        self.assertEqual(len(self.signal.sent), 1)
        self.assertEqual(self.signal.sent[0]["group_id"], "G1")
        self.assertEqual(self.signal.sent[0]["text"], "\U0001f399\ufe0f Transcript (2/2):\nsecond")

    def test_own_sent_messages_reply_to_conversation_or_note_to_self(self):
        self.daemon.handle_event(sent([voice("abc.aac")], "+555"))
        self.daemon.handle_event(sent([voice("def.aac")], "+999"))
        for stem in ("abc", "def"):
            self.nextcloud.files["Signal Voice Messages/1700000000000-{}.txt".format(stem)] = b"t"
        self.daemon.poll()
        targets = sorted(((m["recipient"] or ""), m["note_to_self"], m["quote_author"]) for m in self.signal.sent)
        self.assertEqual(targets, [("", True, "+999"), ("+555", False, "+999")])

    def test_excluded_and_foreign_account_messages_are_ignored(self):
        self.daemon.handle_event(incoming([voice()], source="+666"))
        event = incoming([voice()])
        event["account"] = "+888"
        self.daemon.handle_event(event)
        self.assertEqual(self.nextcloud.files, {})

    def test_failed_upload_is_retried_and_survives_restart(self):
        self.nextcloud.fail_uploads = True
        self.daemon.handle_event(incoming([voice()]))
        self.assertEqual(self.nextcloud.files, {})

        self.nextcloud.fail_uploads = False
        restarted = self.make_daemon()
        restarted.poll()
        self.assertIn("Signal Voice Messages/1700000000000-abc.aac", self.nextcloud.files)

    def test_failed_send_is_retried(self):
        self.daemon.handle_event(incoming([voice()]))
        self.nextcloud.files["Signal Voice Messages/1700000000000-abc.txt"] = b"hi"
        self.signal.fail = True
        self.daemon.poll()
        self.assertEqual(len(self.daemon.jobs), 1)
        self.signal.fail = False
        self.daemon.poll()
        self.assertEqual(len(self.signal.sent), 1)
        self.assertEqual(len(self.daemon.jobs), 0)

    def test_timeout_sends_failure_text_and_drops_job(self):
        from dataclasses import replace
        daemon = self.make_daemon(replace(self.settings, failure_text="No transcript"))
        daemon.handle_event(incoming([voice()]))
        self.now += self.settings.transcript_timeout + 1
        daemon.poll()
        self.assertEqual([m["text"] for m in self.signal.sent], ["No transcript"])
        self.assertEqual(len(daemon.jobs), 0)

    def test_missing_attachment_drops_job(self):
        os.remove(os.path.join(self.settings.attachment_path, "abc.aac"))
        self.daemon.handle_event(incoming([voice()]))
        self.assertEqual(len(self.daemon.jobs), 0)

    def test_invalid_attachment_id_is_rejected(self):
        self.daemon.handle_event(incoming([voice("../secret")]))
        self.assertEqual(len(self.daemon.jobs), 0)


if __name__ == "__main__":
    unittest.main()
