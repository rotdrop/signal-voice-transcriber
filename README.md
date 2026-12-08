# signal-voice-transcriber

signal-voice-transcriber is a daemon that replies to Signal voice messages with
their transcripts. It connects to the JSON-RPC Unix socket of a running
[signal-cli](https://github.com/AsamK/signal-cli) daemon, uploads voice
messages to a folder in [Nextcloud](https://nextcloud.com), waits for a
Nextcloud workflow to transcribe them, and then posts each transcript as a
reply quoting the original voice message.

```
Signal ──► signal-cli daemon ──JSON-RPC──► signal-voice-transcriber ──WebDAV PUT──► Nextcloud
                  ▲                                  │                                  │ workflow
                  └──────── quoted reply ◄───────────┴──────── WebDAV GET (poll) ◄──────┘ writes transcript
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
3. Every `pollinterval` seconds the daemon looks for a transcript in
   `transcriptfolder` (default: the upload folder) named after
   `transcriptnames` (default `{stem}.txt`, e.g. `1700000000000-AbCd.txt`).
   Empty files are treated as "not ready yet".
4. When the transcript appears, it is posted to the same conversation (the
   sender, the group, or Note to Self) as a reply quoting the voice message.
   The audio file and transcript are then deleted from Nextcloud
   (`cleanup = True`).

Pending jobs are stored in `statefile`, so uploads and transcripts that are
still outstanding survive restarts. Uploads and replies that fail are retried
on the next poll. If no transcript arrives within `timeout` seconds, the job
is dropped and the optional `failuretext` is sent.

## The Nextcloud side

The daemon is agnostic of how transcription happens. Any Nextcloud workflow
works that, for each new audio file in the upload folder, writes the
transcript as plain UTF-8 text to the transcript folder using one of the
configured names. Possible building blocks are a speech-to-text provider for
Nextcloud's Task Processing API (e.g. a local Whisper backend or the
OpenAI/LocalAI integration) triggered by a Flow (workflow engine) rule, a
Windmill-based Nextcloud Flow, or an external script watching the folder.

Write the transcript in one step (or to a temporary name followed by a rename)
so that the daemon never picks up a partial file. If your workflow uses a
different naming scheme, list the candidates, e.g.
`transcriptnames = {stem}.txt, {name}.txt` (`{name}` is the uploaded file name
including its extension).

Use a dedicated Nextcloud account or at least an
[app password](https://docs.nextcloud.com/server/latest/user_manual/en/session_management.html#managing-devices).

## Security

Messages and attachments pass in the clear over the local Unix socket. Restrict
access to the socket **and its parent directory** to trusted users: anyone with
access can read messages and issue signal-cli commands. Voice messages leave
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
and create the folders with:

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
- `--check-nextcloud`: create the Nextcloud folders and exit.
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
