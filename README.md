# signal-voice-transcriber

**superseded by [rotdrop/signal-message-filter](https://github.com/rotdrop/signal-message-filter)**

signal-voice-transcriber is a daemon that replies to Signal voice messages with
their transcripts. It connects to the JSON-RPC Unix socket of a running
[signal-cli](https://github.com/AsamK/signal-cli) daemon, uploads voice
messages to a folder in [Nextcloud](https://nextcloud.com), requests a
Nextcloud Task Processing transcription, and then posts each transcript as a
reply quoting the original voice message.

```
Signal ──► signal-cli daemon ──JSON-RPC──► signal-voice-transcriber ──WebDAV PUT──► Nextcloud
                  ▲                                  │                                  │
                  └──────── quoted reply ◄───────────┴──── Task Processing API ◄────────┘
```

## How it works

1. For every incoming Signal message (direct or group) the daemon selects the
   audio attachments: by default only recorded voice notes (`isVoiceNote`;
   for older signal-cli versions, audio attachments without a file name), or
   every audio attachment with `transcribe = audio`. Voice messages sent from
   your own linked devices are handled too (`includeown`).
2. The audio file is read from signal-cli's `attachments` directory and
   uploaded via WebDAV to `uploadfolder`, named
   `<message timestamp>-<attachment id>.<ext>`, e.g. `1700000000000-AbCd.aac`.
3. The daemon obtains the file ID via WebDAV and schedules a `core:audio2text`
   task. Every `pollinterval` seconds it checks the task for a result.
4. When the transcript is ready, it is posted to the same conversation (the
   sender, the group, or Note to Self) as a reply quoting the voice message.
   The audio file and task are then deleted from Nextcloud
   (`cleanup = True`).

Pending jobs are stored in `statefile`, so uploads and transcripts that are
still outstanding survive restarts. Uploads, task requests, replies and
cleanup that fail are retried on the next poll. Failed, cancelled, missing or
empty-result tasks and jobs exceeding `timeout` produce the optional
`failuretext`. Their audio and tasks are left on Nextcloud for inspection and
may need manual cleanup. A stable task identifier helps recover after an
ambiguous scheduling response, but cannot guarantee exactly-once scheduling.
Similarly, a crash after Signal accepts a reply but before the daemon saves
its state can result in a duplicate reply.

## The Nextcloud side

Install a speech-to-text provider for Nextcloud's Task Processing API. No
Flow rule, Windmill instance or external script is needed. The daemon uses
the provider Nextcloud has selected for `core:audio2text`; if several
providers are installed, check which one is preferred.

For Nextcloud 35, one local option is
[Local Whisper Speech-To-Text](https://docs.nextcloud.com/server/35/admin_manual/ai/app_stt_whisper2.html)
(`stt_whisper2`). Install Nextcloud Assistant, AppAPI and a deploy daemon,
then install the Local Whisper ExApp and select a suitable model in the AI
administration settings. Test transcription in Assistant first. Consult the
app's documentation for supported hardware and deployment requirements.
Nextcloud's background jobs must be running; task processing workers can
reduce scheduling latency.

Use a dedicated Nextcloud account or at least an
[app password](https://docs.nextcloud.com/server/latest/user_manual/en/session_management.html#managing-devices).

## Security

Messages and attachments pass in the clear over the local Unix socket. Restrict
access to the socket **and its parent directory** to trusted users: anyone with
access can read messages and issue signal-cli commands. Task results may
remain on Nextcloud until deleted or expired; `cleanup = False` retains the
uploaded audio and task. Voice messages leave
Signal's end-to-end encryption once they are uploaded to Nextcloud; use HTTPS
(`verifytls = True`) and make sure that you and the people sending you voice
messages are fine with the transcription service used by your Nextcloud.

## Installation

Python 3.8 or newer is required; there are no third-party dependencies.

```sh
python -m venv /var/lib/signal-cli/venv
/var/lib/signal-cli/venv/bin/pip install .
```

Copy `config_default.ini` (installed to `share/signal-voice-transcriber/`
under the Python prefix) to
`$HOME/.config/signal-voice-transcriber/config.ini` and adjust at least the
Signal account and the `[NEXTCLOUD]` section. Check the Nextcloud credentials
and transcription provider, and create the upload folder with:

```sh
signal-voice-transcriber --check-nextcloud
```

### signal-cli

Run signal-cli in daemon mode with a JSON-RPC socket, e.g. by adding
`--socket=/run/signal-cli/socket` to the daemon's options, and set `rpcsocket`
accordingly (default: `$XDG_RUNTIME_DIR/signal-cli/socket`). Use the default
`--receive-mode=on-start` (or `on-connection`), not `manual`, and do not pass
`--ignore-attachments`. signal-voice-transcriber needs read access to the
`attachments` directory below `signalconfigpath` (and write access if
`deleteattachments` is enabled). The socket can be shared with other clients
such as [signalmail](https://github.com/rotdrop/signalmail).

Unix-socket notifications have no replay: voice messages arriving while the
transcriber is disconnected are not processed. If the connection drops, the
daemon exits with an error so that the service manager can restart it.

### systemd

`contrib/signal-voice-transcriber@.service` is a template unit; the instance
name is the Signal account:

```sh
cp contrib/signal-voice-transcriber@.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now signal-voice-transcriber@+4912345678.service
journalctl -u signal-voice-transcriber@+4912345678.service -f
```

It runs as the `signal-cli` user so that it can read the attachments and
connect to the socket; adjust `User`, `Group` and `ExecStart` to your setup.

## Command-line options

- `--config-file PATH`: use a different configuration file.
- `--signal-account NUMBER`: override the configured Signal account.
- `--rpc-socket PATH`: override the JSON-RPC Unix socket path.
- `--state-file PATH`: override the file storing pending jobs.
- `--check-nextcloud`: create the upload folder and check for a transcription provider.
- `--debug`: enable debug logging.
- `--version`: print the version and exit.

## Configuration

See `config_default.ini` for all options. Highlights:

- `[SIGNAL] transcribe`: `voicenotes` (default) or `audio`.
- `[SIGNAL] includeown`, `includegroups`: also handle voice messages you sent
  from linked devices / messages in groups.
- `[NEXTCLOUD] password` or `passwordfile`: app password, inline or from a
  file (e.g. a systemd credential).
- `[REPLY] template`: reply text with `{transcript}`, `{part}` (` (1/2)` when
  a message has several audio attachments), `{index}` and `{count}`; `\n`
  inserts a line break. `quote = False` sends plain messages.
- `[EXCLUDE]`: senders, conversation partners or group IDs to ignore.

## Development

```sh
python -m unittest discover -s tests
```

## License

This project is licensed under the GNU Affero General Public License v3.0 or later.
