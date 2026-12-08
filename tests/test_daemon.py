import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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
        self.fail_schedule_after_create = False
        self.fail_cleanup = False
        self.tasks = {}
        self.task_custom_ids = {}

    def ensure_folder(self, path):
        self.folders.add(path)

    def upload(self, path, data, content_type):
        if self.fail_uploads:
            raise NextcloudError("offline")
        self.files[path] = data

    def delete(self, path):
        if self.fail_cleanup:
            raise NextcloudError("offline")
        self.files.pop(path, None)

    def file_id(self, path):
        return list(self.files).index(path) + 1

    def find_tasks(self, custom_id):
        return [self.tasks[task_id] for task_id in self.task_custom_ids.get(custom_id, [])]

    def schedule_task(self, file_id, custom_id):
        task_id = len(self.tasks) + 1
        task = {"id": task_id, "status": "STATUS_SCHEDULED"}
        self.tasks[task_id] = task
        self.task_custom_ids.setdefault(custom_id, []).append(task_id)
        if self.fail_schedule_after_create:
            raise NextcloudError("connection lost")
        return task

    def get_task(self, task_id):
        return self.tasks[task_id]

    def delete_task(self, task_id):
        if self.fail_cleanup:
            raise NextcloudError("offline")
        self.tasks.pop(task_id, None)

    def complete(self, task_id, text):
        self.tasks[task_id].update(status="STATUS_SUCCESSFUL", output={"output": text})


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

        self.nextcloud.complete(1, " Hello world\n")
        self.daemon.poll()
        self.assertEqual(self.signal.sent, [{
            "text": "\U0001f399\ufe0f Transcript:\nHello world", "recipient": "+123",
            "group_id": None, "note_to_self": False,
            "quote_timestamp": 1700000000000, "quote_author": "+123",
        }])
        self.assertEqual(len(self.daemon.jobs), 0)
        self.assertEqual(self.nextcloud.files, {})
        self.assertEqual(self.nextcloud.tasks, {})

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
        self.daemon.poll()
        self.nextcloud.complete(2, "second")
        self.daemon.poll()
        self.assertEqual(len(self.signal.sent), 1)
        self.assertEqual(self.signal.sent[0]["group_id"], "G1")
        self.assertEqual(self.signal.sent[0]["text"], "\U0001f399\ufe0f Transcript (2/2):\nsecond")

    def test_own_sent_messages_reply_to_conversation_or_note_to_self(self):
        self.daemon.handle_event(sent([voice("abc.aac")], "+555"))
        self.daemon.handle_event(sent([voice("def.aac")], "+999"))
        self.daemon.poll()
        for task_id in (1, 2):
            self.nextcloud.complete(task_id, "t")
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
        self.daemon.poll()
        self.nextcloud.complete(1, "hi")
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

    def test_scheduling_response_loss_reconciles_after_restart(self):
        self.nextcloud.fail_schedule_after_create = True
        self.daemon.handle_event(incoming([voice()]))
        self.daemon.poll()
        self.assertEqual(len(self.nextcloud.tasks), 1)
        restarted = self.make_daemon()
        restarted.poll()
        self.assertEqual(len(self.nextcloud.tasks), 1)
        self.nextcloud.complete(1, "recovered")
        restarted.poll()
        self.assertEqual(len(self.signal.sent), 1)

    def test_cleanup_retries_after_restart_without_sending_twice(self):
        self.daemon.handle_event(incoming([voice()]))
        self.daemon.poll()
        self.nextcloud.complete(1, "hi")
        self.nextcloud.fail_cleanup = True
        self.daemon.poll()
        self.assertEqual(len(self.signal.sent), 1)
        self.nextcloud.fail_cleanup = False
        restarted = self.make_daemon()
        restarted.poll()
        self.assertEqual(len(self.signal.sent), 1)
        self.assertEqual(len(restarted.jobs), 0)
        self.assertEqual(self.nextcloud.files, {})
        self.assertEqual(self.nextcloud.tasks, {})

    def test_failed_task_retries_failure_notice_and_retains_remote_data(self):
        from dataclasses import replace
        daemon = self.make_daemon(replace(self.settings, failure_text="No transcript"))
        daemon.handle_event(incoming([voice()]))
        daemon.poll()
        self.nextcloud.tasks[1]["status"] = "STATUS_FAILED"
        daemon.poll()
        self.signal.fail = True
        daemon.poll()
        self.assertEqual(len(daemon.jobs), 1)
        self.signal.fail = False
        daemon.poll()
        self.assertEqual(self.signal.sent[0]["text"], "No transcript")
        self.assertTrue(self.nextcloud.files)
        self.assertTrue(self.nextcloud.tasks)

    def test_empty_transcript_is_a_failure(self):
        self.daemon.handle_event(incoming([voice()]))
        self.daemon.poll()
        self.nextcloud.complete(1, "  ")
        self.daemon.poll()
        self.daemon.poll()
        self.assertEqual(self.signal.sent, [])
        self.assertEqual(len(self.daemon.jobs), 0)

    def test_missing_task_sends_failure_notice(self):
        from dataclasses import replace
        daemon = self.make_daemon(replace(self.settings, failure_text="No transcript"))
        daemon.handle_event(incoming([voice()]))
        daemon.poll()
        with patch.object(self.nextcloud, "get_task", side_effect=NextcloudError("missing", 404)):
            daemon.poll()
        daemon.poll()
        self.assertEqual(self.signal.sent[0]["text"], "No transcript")
        self.assertEqual(len(daemon.jobs), 0)

    def test_cleanup_disabled_retains_audio_and_task(self):
        from dataclasses import replace
        daemon = self.make_daemon(replace(self.settings, cleanup=False))
        daemon.handle_event(incoming([voice()]))
        daemon.poll()
        self.nextcloud.complete(1, "hi")
        daemon.poll()
        self.assertEqual(len(daemon.jobs), 0)
        self.assertEqual(len(self.signal.sent), 1)
        self.assertTrue(self.nextcloud.files)
        self.assertTrue(self.nextcloud.tasks)


if __name__ == "__main__":
    unittest.main()
