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

### Example: native Nextcloud Flow and local Whisper (Nextcloud 35)

This variant uses Nextcloud's own Flow rules, not Windmill. It needs the
[Workflow external scripts](https://github.com/nextcloud/workflow_script/tree/stable35)
app: Whisper supplies transcription but is not itself a Flow action that
writes a text file. The script below schedules a Task Processing job, waits
for it, and publishes the result through WebDAV.

1. Install Nextcloud Assistant, AppAPI and a deploy daemon, then install
   **Local Whisper Speech To Text** (`stt_whisper2`). Select a model in the AI
   administration settings and test transcription in Assistant. If other
   providers are installed, select Whisper as the preferred speech-to-text
   provider. See the [Whisper documentation](https://docs.nextcloud.com/server/35/admin_manual/ai/app_stt_whisper2.html)
   for hardware and deployment requirements.
2. Install and enable **Workflow external scripts** (`workflow_script`), using
   a version compatible with Nextcloud 35. Configure the daemon's Nextcloud
   account and run `signal-voice-transcriber --check-nextcloud`. This example
   expects that account's own folders, not folders shared from another user.
3. Save the Python script below as, for example,
   `/usr/local/bin/signal-voice-flow`, edit its settings, and make it
   executable by Nextcloud's web-server user. Protect it against modification
   by untrusted users. Store an app password for the **same Nextcloud account**
   in `PASSWORD_FILE`, readable by the web-server user but not by other
   users. Use HTTPS and a trusted certificate. Python 3 is required on the
   Nextcloud server, or inside its container if Nextcloud runs in one.
4. In Nextcloud administration settings, under Flow / External scripts, add a
   **Run script** rule for **File created** with this command:

   ```text
   /usr/local/bin/signal-voice-flow %i %n %a
   ```

   Do not quote the placeholders: the app quotes them itself. `%i` is the
   file ID, `%n` its Nextcloud-relative path and `%a` the acting user. The
   script checks the account, upload folder and audio filename, preventing
   transcript files from triggering another transcription. Optionally add
   Flow filters to restrict the rule further to that user and folder. Select
   only **File created**, not both creation and update, to avoid duplicate
   jobs for the same upload.

```python
#!/usr/bin/env python3
import base64
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import uuid

# These must match the daemon's [NEXTCLOUD] settings.
BASE_URL = "https://cloud.example.com"
USER = "signal-bot"
PASSWORD_FILE = "/etc/nextcloud/signal-voice-app-password"
UPLOAD_FOLDER = "Signal Voice Messages"
TRANSCRIPT_FOLDER = UPLOAD_FOLDER  # Use transcriptfolder if it is set.


def main(file_id, path, actor):
    upload = UPLOAD_FOLDER.strip("/")
    output = TRANSCRIPT_FOLDER.strip("/")
    prefix = "{}/files/{}/".format(USER, upload)
    if actor != USER or not path.startswith(prefix):
        return
    name = path[len(prefix):]
    if not re.fullmatch(
        r"\d+-[A-Za-z0-9_-]+\.(aac|amr|flac|m4a|mp4|mp3|ogg|opus|wav|webm|audio)",
        name, re.IGNORECASE,
    ):
        return
    file_id = int(file_id)
    if file_id <= 0:
        raise ValueError("Invalid Nextcloud file ID")

    with open(PASSWORD_FILE, encoding="utf-8") as password_file:
        password = password_file.read().strip()
    if not password:
        raise ValueError("Empty Nextcloud app password")
    token = base64.b64encode("{}:{}".format(USER, password).encode()).decode("ascii")
    auth = {"Authorization": "Basic " + token}
    base = BASE_URL.rstrip("/")

    def request(url, method="GET", data=None, headers=None):
        req = urllib.request.Request(
            url, data=data, method=method, headers=dict(auth, **(headers or {}))
        )
        with urllib.request.urlopen(req, timeout=60) as response:
            return response.read()

    def ocs(path, payload=None):
        headers = {"OCS-APIRequest": "true"}
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        response = json.loads(request(
            base + "/ocs/v2.php/taskprocessing" + path + "?format=json",
            "POST" if data is not None else "GET", data, headers,
        ))["ocs"]
        if response["meta"]["status"] != "ok":
            raise RuntimeError("Task API: " + response["meta"]["message"])
        return response["data"]

    task = ocs("/schedule", {
        "type": "core:audio2text", "input": {"input": file_id},
        "appId": "core", "customId": "signal-voice-{}".format(file_id),
    })["task"]
    deadline = time.monotonic() + 45 * 60
    transcript = None
    while time.monotonic() < deadline:
        task = ocs("/task/{}".format(task["id"]))["task"]
        if task["status"] == "STATUS_SUCCESSFUL":
            transcript = (task.get("output") or {}).get("output")
            break
        if task["status"] not in ("STATUS_SCHEDULED", "STATUS_RUNNING"):
            raise RuntimeError("Transcription task failed: {}".format(task["status"]))
        time.sleep(10)
    if not isinstance(transcript, str) or not transcript.strip():
        raise RuntimeError("Transcription timed out or returned empty text")

    dav = base + "/remote.php/dav/files/" + urllib.parse.quote(USER, safe="")

    def dav_url(path):
        return dav + "/" + "/".join(urllib.parse.quote(p, safe="") for p in path.split("/"))

    stem = name.rsplit(".", 1)[0]
    temporary = output + "/.svt-{}.tmp".format(uuid.uuid4().hex)
    destination = output + "/" + stem + ".txt"
    request(dav_url(temporary), "PUT", transcript.encode("utf-8"),
            {"Content-Type": "text/plain; charset=utf-8"})
    request(dav_url(temporary), "MOVE", headers={
        "Destination": dav_url(destination), "Overwrite": "F",
    })


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit("Usage: signal-voice-flow FILE_ID NEXTCLOUD_PATH ACTOR")
    main(*sys.argv[1:])
```

The script uses the default `transcriptnames = {stem}.txt`; extend its
extension list if necessary. It writes a temporary file and renames it only
after the complete transcript is available. If publishing fails, the temporary
file may need manual removal. The external-scripts app executes commands as
the Nextcloud web-server user and starts them from a background job; ensure
Nextcloud cron is running. Set the daemon's `timeout` longer than the Flow
queue delay plus the script's 45-minute transcription deadline. A failed
script produces no transcript; check the Nextcloud and cron logs for errors
and the daemon log for timeout or configured `failuretext`. Test with a voice
message and verify that the transcript is returned to Signal. Workflow
external scripts do not support Nextcloud's encryption methods.

### Example: local Whisper and Windmill (Nextcloud 35)

The [Local Whisper Speech-To-Text app](https://docs.nextcloud.com/server/35/admin_manual/ai/app_stt_whisper2.html)
provides transcription, but does not automatically watch a folder or write
transcripts there. The following example uses a separate Windmill workflow
for those steps. It uses Nextcloud's Task Processing API, so configure
Whisper as the speech-to-text provider if other providers are installed.

1. Install Nextcloud Assistant, AppAPI and a deploy daemon, then install the
   **Local Speech-To-Text** ExApp (`stt_whisper2`). Select a suitable model in
   the AI administration settings and check that transcription works in
   Assistant. Whisper runs on the ExApp host; consult the app documentation
   for CPU, GPU and memory requirements.
2. Set up a standalone Windmill instance, enable Nextcloud's
   `webhook_listeners` app, install `integration_windmill`, and enable pretty
   URLs. Connect a Windmill workspace using the
   [Nextcloud 35 Windmill instructions](https://docs.nextcloud.com/server/35/admin_manual/windmill_workflows/index.html).
   The older packaged Flow ExApp is deprecated.
3. Configure the daemon's Nextcloud account and run
   `signal-voice-transcriber --check-nextcloud`.
   This example expects the account's own upload and transcript folders, not
   a shared folder mounted from another account. In Windmill create a flow
   with a Nextcloud trigger for `OCP\Files\Events\Node\NodeCreatedEvent`. Set
   the trigger's user ID filter to the daemon's Nextcloud user ID. The script
   below additionally checks the folder and audio filename, so transcripts
   created in the same folder do not trigger another transcription.
4. Add a TypeScript (Bun) script step with the code below. Set its `nextcloud`
   input to the JavaScript expression `flow_input.authentication.trigger` and
   its `node` input to `flow_input.event.node`. Set `uploadFolder` and
   `transcriptFolder` to the corresponding `[NEXTCLOUD]` paths, relative to
   the account's files root; if `transcriptfolder` is empty, use the upload
   folder for both. The example uses the default `transcriptnames = {stem}.txt`.
   It only processes the listed audio extensions; extend the list if your
   signal-cli attachments use others.

```typescript
export async function main(
  nextcloud: RT.Nextcloud,
  node: { id: number; path: string },
  uploadFolder: string,
  transcriptFolder: string,
) {
  const base = nextcloud.baseUrl.replace(/\/+$/, "");
  const user = nextcloud.userId;
  const auth = `Basic ${Buffer.from(`${user}:${nextcloud.token}`).toString("base64")}`;
  const folder = (path: string) => path.replace(/^\/+|\/+$/g, "");
  const upload = folder(uploadFolder);
  const output = folder(transcriptFolder);
  const prefix = `/${user}/files/${upload}/`;
  if (!node || typeof node.path !== "string") throw new Error("Missing file path in webhook");
  if (!node.path.startsWith(prefix)) return;
  const name = node.path.slice(prefix.length);
  if (!/^\d+-[A-Za-z0-9_-]+\.(aac|amr|flac|m4a|mp4|mp3|ogg|opus|wav|webm|audio)$/i.test(name)) return;
  if (!Number.isInteger(node.id)) throw new Error("Missing file ID in webhook");

  const headers = { Authorization: auth, "OCS-APIRequest": "true" };
  async function ocs(path: string, init: RequestInit = {}) {
    const response = await fetch(`${base}/ocs/v2.php/taskprocessing${path}?format=json`, {
      ...init,
      headers: { ...headers, ...init.headers },
    });
    if (!response.ok) throw new Error(`Task API ${path}: HTTP ${response.status}`);
    const result = await response.json();
    if (result.ocs.meta.status !== "ok") {
      throw new Error(`Task API ${path}: ${result.ocs.meta.message}`);
    }
    return result.ocs.data;
  }

  const scheduled = await ocs("/schedule", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      type: "core:audio2text",
      input: { input: node.id },
      appId: "core",
      customId: `signal-voice-${node.id}`,
    }),
  });
  const taskId = scheduled.task.id;
  const deadline = Date.now() + 45 * 60 * 1000;
  let transcript: string | undefined;
  while (Date.now() < deadline) {
    const { task } = await ocs(`/task/${taskId}`);
    if (task.status === "STATUS_SUCCESSFUL") {
      transcript = task.output?.output;
      break;
    }
    if (task.status !== "STATUS_SCHEDULED" && task.status !== "STATUS_RUNNING") {
      throw new Error(`Transcription task ${taskId}: ${task.status} ${task.userFacingErrorMessage ?? ""}`);
    }
    await new Promise(resolve => setTimeout(resolve, 10000));
  }
  if (!transcript?.trim()) throw new Error(`Task ${taskId} timed out or returned empty text`);

  const dav = `${base}/remote.php/dav/files/${encodeURIComponent(user)}`;
  const url = (path: string) => `${dav}/${path.split("/").map(encodeURIComponent).join("/")}`;
  const stem = name.slice(0, name.lastIndexOf("."));
  const temporary = `${output}/.svt-${crypto.randomUUID()}.tmp`;
  const destination = `${output}/${stem}.txt`;
  const put = await fetch(url(temporary), {
    method: "PUT",
    headers: { Authorization: auth, "Content-Type": "text/plain; charset=utf-8" },
    body: transcript,
  });
  if (!put.ok) throw new Error(`Writing transcript: HTTP ${put.status}`);
  const move = await fetch(url(temporary), {
    method: "MOVE",
    headers: { Authorization: auth, Destination: url(destination), Overwrite: "F" },
  });
  if (!move.ok) throw new Error(`Publishing transcript: HTTP ${move.status}; temporary file: ${temporary}`);
}
```

Save and enable the flow. Send a test voice message and inspect the Windmill
run, Nextcloud logs and the daemon log. The completed transcript should appear
as `<audio stem>.txt` and be sent back to Signal; with `cleanup = True` both
files are subsequently removed. Nextcloud cron must be running for webhook
dispatch and AI tasks; dedicated workers can reduce latency. The script polls
for up to 45 minutes and occupies a Windmill worker during that time. The
event's temporary credentials expire after one hour; adjust Windmill's script
timeout accordingly, and ensure the daemon's `timeout` exceeds the combined
webhook, transcription and polling delays. Failed runs, including an empty
transcript, do not produce a transcript reply; the daemon may send its
configured `failuretext` after timing out. Inspect Windmill and Nextcloud
logs for errors. Restrict access to Windmill, its run history and logs, which
may contain message data or temporary Nextcloud credentials.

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
