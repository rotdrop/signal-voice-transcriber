"""Watch signal-cli for voice messages and reply with Nextcloud transcripts."""

import logging
import mimetypes
import os
import re
import time
import uuid

from .jsonrpc_client import SignalRpcClient, SignalRpcResponseError
from .nextcloud import NextcloudError


log = logging.getLogger(__name__)

AUDIO_EXTENSIONS = {
    "audio/aac": ".aac",
    "audio/amr": ".amr",
    "audio/flac": ".flac",
    "audio/m4a": ".m4a",
    "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/wav": ".wav",
    "audio/webm": ".webm",
    "audio/x-m4a": ".m4a",
    "audio/x-wav": ".wav",
}


def _extension(content_type, attachment_id):
    _, extension = os.path.splitext(attachment_id)
    if extension:
        return extension
    content_type = content_type.split(";")[0].strip().lower()
    return AUDIO_EXTENSIONS.get(content_type) or mimetypes.guess_extension(content_type) or ".audio"


def _safe(value):
    return re.sub(r"[^A-Za-z0-9_-]", "_", value)


def _valid_attachment_id(identifier):
    return (
        isinstance(identifier, str) and identifier and identifier not in (".", "..")
        and not any(character in identifier for character in "/\\\0")
    )


def _join(folder, name):
    return "/".join(part for part in (folder, name) if part)


class TranscriberDaemon:
    def __init__(self, settings, nextcloud, jobs, client_factory=None, clock=time.time):
        self.settings = settings
        self.nextcloud = nextcloud
        self.jobs = jobs
        self.client_factory = client_factory or (
            lambda s: SignalRpcClient(s.rpc_socket, s.signal_number)
        )
        self.clock = clock
        self.signal_client = None
        self.folders_ready = False
        self.warned_accounts = set()

    def run(self):
        self.signal_client = self.client_factory(self.settings)
        log.info("Connected to signal-cli, %d pending job(s)", len(self.jobs))
        try:
            next_poll = 0.0
            while True:
                if time.monotonic() >= next_poll:
                    self.poll()
                    next_poll = time.monotonic() + self.settings.poll_interval
                event = self.signal_client.next_event(max(0.0, next_poll - time.monotonic()))
                if event is not None:
                    self.handle_event(event)
        finally:
            self.signal_client.close()

    # Incoming messages

    def _is_audio(self, attachment):
        content_type = (attachment.get("contentType") or "").lower()
        if not content_type.startswith("audio/"):
            return False
        if self.settings.transcribe == "audio":
            return True
        if "isVoiceNote" in attachment:
            return bool(attachment["isVoiceNote"])
        # Older signal-cli versions lack isVoiceNote; voice notes have no file name.
        return not attachment.get("filename")

    def _message_context(self, envelope):
        """Return (message, reply target, quote author) or None to ignore the envelope."""
        settings = self.settings
        data = envelope.get("dataMessage")
        if data:
            author = envelope.get("sourceNumber") or envelope.get("sourceUuid") or envelope.get("source")
            if not author or author in settings.exclude:
                return None
            peer = author
        else:
            data = (envelope.get("syncMessage") or {}).get("sentMessage")
            if not data or not settings.include_own:
                return None
            author = settings.signal_number
            peer = (
                data.get("destinationNumber") or data.get("destinationUuid")
                or data.get("destination")
            )
        group_id = (data.get("groupInfo") or {}).get("groupId")
        if group_id:
            if not settings.include_groups or group_id in settings.exclude:
                return None
            target = {"group_id": group_id}
        elif not peer or peer == settings.signal_number:
            target = {"note_to_self": True}
        elif peer in settings.exclude:
            return None
        else:
            target = {"recipient": peer}
        return data, target, author

    def handle_event(self, event):
        settings = self.settings
        log.debug("Notification: %s", event)
        account = event.get("account")
        if account and account != settings.signal_number:
            if account not in self.warned_accounts:
                log.warning("Ignoring notifications for account %s", account)
                self.warned_accounts.add(account)
            return
        if event.get("exception"):
            log.warning("signal-cli receive error: %s", event["exception"])
        context = self._message_context(event.get("envelope") or {})
        if context is None:
            return
        data, target, author = context
        audio = [item for item in data.get("attachments") or [] if self._is_audio(item)]
        timestamp = data.get("timestamp") or (event.get("envelope") or {}).get("timestamp")
        for index, attachment in enumerate(audio, start=1):
            identifier = attachment.get("id")
            if not _valid_attachment_id(identifier):
                log.error("Ignoring audio attachment with invalid ID %r", identifier)
                continue
            content_type = attachment.get("contentType") or "application/octet-stream"
            stem = "{}-{}".format(timestamp, _safe(os.path.splitext(identifier)[0]))
            if stem in self.jobs:
                continue
            name = stem + _extension(content_type, identifier)
            job = {
                "attachment": os.path.join(settings.attachment_path, identifier),
                "contentType": content_type,
                "name": name,
                "stem": stem,
                "remote": _join(settings.upload_folder, name),
                "uploaded": False,
                "customId": uuid.uuid4().hex,
                "created": self.clock(),
                "target": target,
                "quoteTimestamp": timestamp,
                "quoteAuthor": author,
                "index": index,
                "count": len(audio),
            }
            log.info("Voice message %s (%s/%s)", stem, index, len(audio))
            self.jobs.put(stem, job)
            self._upload(stem, job)

    # Nextcloud hand-over

    def _ensure_folders(self):
        if not self.folders_ready:
            self.nextcloud.ensure_folder(self.settings.upload_folder)
            self.folders_ready = True

    def _upload(self, key, job):
        try:
            with open(job["attachment"], "rb") as stream:
                data = stream.read()
        except FileNotFoundError:
            log.error("Attachment %s not found; is signal-cli downloading attachments?", job["attachment"])
            self.jobs.remove(key)
            return
        except OSError as error:
            log.error("Cannot read attachment %s: %s", job["attachment"], error)
            return
        try:
            self._ensure_folders()
            self.nextcloud.upload(job["remote"], data, job["contentType"])
        except NextcloudError as error:
            log.warning("Upload of %s failed, will retry: %s", job["remote"], error)
            return
        log.info("Uploaded %s", job["remote"])
        job["uploaded"] = True
        self.jobs.put(key, job)
        if self.settings.delete_attachments:
            try:
                os.remove(job["attachment"])
            except OSError as error:
                log.warning("Cannot delete attachment %s: %s", job["attachment"], error)

    def _schedule(self, key, job):
        if "fileId" not in job:
            job["fileId"] = self.nextcloud.file_id(job["remote"])
            self.jobs.put(key, job)
        tasks = self.nextcloud.find_tasks(job["customId"])
        if len(tasks) > 1:
            log.warning("Multiple tasks found for %s; using the oldest", key)
        if tasks:
            if any(not isinstance(task, dict) or type(task.get("id")) is not int
                   or task["id"] <= 0 for task in tasks):
                raise NextcloudError("Invalid task ID in task list")
            task = min(tasks, key=lambda item: item["id"])
        else:
            task = self.nextcloud.schedule_task(job["fileId"], job["customId"])
        task_id = task.get("id")
        if type(task_id) is not int or task_id <= 0:
            raise NextcloudError("Invalid scheduled task ID")
        job["taskId"] = task_id
        self.jobs.put(key, job)
        log.info("Scheduled transcription task %s for %s", task_id, key)

    def _cleanup(self, key, job):
        if not self.settings.cleanup:
            self.jobs.remove(key)
            return
        for flag, action in (
            ("taskDeleted", lambda: self.nextcloud.delete_task(job["taskId"])),
            ("audioDeleted", lambda: self.nextcloud.delete(job["remote"])),
        ):
            if not job.get(flag):
                try:
                    action()
                except NextcloudError as error:
                    log.warning("Cleanup of %s failed, will retry: %s", key, error)
                    return
                job[flag] = True
                self.jobs.put(key, job)
        self.jobs.remove(key)

    def _fail(self, key, job, reason):
        log.error("Transcription failed for %s: %s", key, reason)
        job["failed"] = True
        self.jobs.put(key, job)

    # Replies

    def _send(self, job, text):
        target = job["target"]
        quote = self.settings.quote
        self.signal_client.send_message(
            text,
            recipient=target.get("recipient"),
            group_id=target.get("group_id"),
            note_to_self=target.get("note_to_self", False),
            quote_timestamp=job["quoteTimestamp"] if quote else None,
            quote_author=job["quoteAuthor"] if quote else None,
        )

    def poll(self):
        """Advance pending uploads, transcription tasks, replies and cleanup."""
        settings = self.settings
        for key, job in self.jobs.items():
            if job.get("replied"):
                self._cleanup(key, job)
                continue
            if job.get("failed"):
                if settings.failure_text:
                    try:
                        self._send(job, settings.failure_text)
                    except SignalRpcResponseError as error:
                        log.error("Cannot send failure notice for %s, will retry: %s", key, error)
                        continue
                self.jobs.remove(key)
                continue
            if self.clock() - job["created"] > settings.transcript_timeout:
                self._fail(key, job, "no transcript within {}s".format(settings.transcript_timeout))
                continue
            if not job["uploaded"]:
                self._upload(key, job)
                if not job["uploaded"]:
                    continue
            try:
                if "taskId" not in job:
                    self._schedule(key, job)
                task = self.nextcloud.get_task(job["taskId"])
            except NextcloudError as error:
                if error.status == 404 and "taskId" in job:
                    self._fail(key, job, "Nextcloud task not found")
                else:
                    log.warning("Cannot process transcription for %s, will retry: %s", key, error)
                continue
            status = task.get("status")
            if status in ("STATUS_SCHEDULED", "STATUS_RUNNING"):
                continue
            if status in ("STATUS_FAILED", "STATUS_CANCELLED"):
                self._fail(key, job, "{}: {}".format(
                    status, task.get("userFacingErrorMessage") or "no details"
                ))
                continue
            if status != "STATUS_SUCCESSFUL":
                self._fail(key, job, "unexpected task status {!r}".format(status))
                continue
            output = task.get("output")
            transcript = output.get("output") if isinstance(output, dict) else None
            if not isinstance(transcript, str) or not transcript.strip():
                self._fail(key, job, "empty or invalid transcript")
                continue
            transcript = transcript.strip()
            count = job.get("count", 1)
            part = " ({}/{})".format(job.get("index", 1), count) if count > 1 else ""
            text = settings.reply_template.format(
                transcript=transcript, part=part, index=job.get("index", 1), count=count
            )
            try:
                self._send(job, text)
            except SignalRpcResponseError as error:
                log.error("Cannot send transcript for %s, will retry: %s", key, error)
                continue
            log.info("Posted transcript for %s", key)
            job["replied"] = True
            self.jobs.put(key, job)
            self._cleanup(key, job)
