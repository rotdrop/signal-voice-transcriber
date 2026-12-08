"""Configuration loading and command-line overrides."""

import configparser
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Tuple


DEFAULT_CONFIG_FILE = "$HOME/.config/signal-voice-transcriber/config.ini"
DEFAULT_STATE_FILE = "$HOME/.local/state/signal-voice-transcriber/jobs.json"
DEFAULT_RPC_SOCKET = "$XDG_RUNTIME_DIR/signal-cli/socket"
DEFAULT_REPLY_TEMPLATE = "\U0001f399\ufe0f Transcript{part}:\n{transcript}"
TRANSCRIBE_MODES = ("voicenotes", "audio")


class ConfigurationError(Exception):
    """Raised when the configuration cannot be loaded."""


def expand_path(path):
    return os.path.expanduser(os.path.expandvars(path))


@dataclass(frozen=True)
class Settings:
    signal_number: str
    nextcloud_url: str
    nextcloud_user: str
    nextcloud_password: str
    debug: bool = False
    delete_attachments: bool = False
    rpc_socket: str = DEFAULT_RPC_SOCKET
    signal_data_path: str = "$HOME/.local/share/signal-cli/"
    transcribe: str = "voicenotes"
    include_own: bool = True
    include_groups: bool = True
    upload_folder: str = "Signal Voice Messages"
    transcript_folder: str = ""
    transcript_names: Tuple[str, ...] = ("{stem}.txt",)
    poll_interval: float = 30.0
    transcript_timeout: float = 86400.0
    cleanup: bool = True
    verify_tls: bool = True
    reply_template: str = DEFAULT_REPLY_TEMPLATE
    quote: bool = True
    failure_text: str = ""
    state_file: str = DEFAULT_STATE_FILE
    exclude: Tuple[str, ...] = ()

    @property
    def attachment_path(self):
        return os.path.join(expand_path(self.signal_data_path), "attachments")

    @property
    def effective_transcript_folder(self):
        return self.transcript_folder or self.upload_folder


def _read_password(section, config_path):
    password = section.get("password", "")
    password_file = section.get("passwordfile", "")
    if password_file:
        try:
            with open(expand_path(password_file), encoding="utf-8") as stream:
                password = stream.read().strip()
        except OSError as error:
            raise ConfigurationError(
                "Configuration error -- cannot read Nextcloud password file: {}".format(error)
            ) from error
    if not password:
        raise ConfigurationError(
            "Configuration error -- {}: [NEXTCLOUD] password or passwordfile required".format(
                config_path
            )
        )
    return password


def load_settings(config_file=None, signal_account=None):
    """Load the configuration from the selected file."""
    config_path = Path(expand_path(str(config_file or DEFAULT_CONFIG_FILE)))
    if not config_path.is_file():
        raise ConfigurationError("Configuration error -- {} not found".format(config_path))

    config = configparser.ConfigParser(allow_no_value=True, interpolation=None)
    config.optionxform = str
    try:
        config.read(str(config_path), encoding="utf-8")
    except configparser.Error as error:
        raise ConfigurationError("Configuration error -- {}".format(error)) from error

    for section in ("SIGNAL", "NEXTCLOUD"):
        if not config.has_section(section):
            config.add_section(section)
    signal = config["SIGNAL"]
    nextcloud = config["NEXTCLOUD"]
    switches = config["SWITCHES"] if config.has_section("SWITCHES") else config["DEFAULT"]
    reply = config["REPLY"] if config.has_section("REPLY") else config["DEFAULT"]
    state = config["STATE"] if config.has_section("STATE") else config["DEFAULT"]

    signal_number = signal_account or signal.get("signalnumber", "")
    url = nextcloud.get("url", "")
    user = nextcloud.get("user", "")
    if not signal_number or not url or not user:
        raise ConfigurationError(
            "Configuration error -- {}: [SIGNAL] signalnumber, [NEXTCLOUD] url and user "
            "are required".format(config_path)
        )

    transcribe = signal.get("transcribe", "voicenotes").strip().lower()
    if transcribe not in TRANSCRIBE_MODES:
        raise ConfigurationError(
            "Configuration error -- [SIGNAL] transcribe must be one of: {}".format(
                ", ".join(TRANSCRIBE_MODES)
            )
        )
    names = tuple(
        name.strip() for name in nextcloud.get("transcriptnames", "{stem}.txt").split(",")
        if name.strip()
    )
    if not names:
        raise ConfigurationError("Configuration error -- [NEXTCLOUD] transcriptnames is empty")

    try:
        settings = Settings(
            signal_number=signal_number,
            nextcloud_url=url.rstrip("/"),
            nextcloud_user=user,
            nextcloud_password=_read_password(nextcloud, config_path),
            debug=switches.getboolean("debug", fallback=False),
            delete_attachments=switches.getboolean("deleteattachments", fallback=False),
            rpc_socket=signal.get("rpcsocket", DEFAULT_RPC_SOCKET),
            signal_data_path=signal.get("signalconfigpath", "$HOME/.local/share/signal-cli/"),
            transcribe=transcribe,
            include_own=signal.getboolean("includeown", fallback=True),
            include_groups=signal.getboolean("includegroups", fallback=True),
            upload_folder=nextcloud.get("uploadfolder", "Signal Voice Messages").strip("/"),
            transcript_folder=nextcloud.get("transcriptfolder", "").strip("/"),
            transcript_names=names,
            poll_interval=nextcloud.getfloat("pollinterval", fallback=30.0),
            transcript_timeout=nextcloud.getfloat("timeout", fallback=86400.0),
            cleanup=nextcloud.getboolean("cleanup", fallback=True),
            verify_tls=nextcloud.getboolean("verifytls", fallback=True),
            reply_template=reply.get("template", DEFAULT_REPLY_TEMPLATE).replace("\\n", "\n"),
            quote=reply.getboolean("quote", fallback=True),
            failure_text=reply.get("failuretext", "").replace("\\n", "\n"),
            state_file=state.get("statefile", DEFAULT_STATE_FILE),
            exclude=tuple(
                number for number, _ in config.items("EXCLUDE")
            ) if config.has_section("EXCLUDE") else (),
        )
    except ValueError as error:
        raise ConfigurationError("Configuration error -- {}".format(error)) from error
    if settings.poll_interval <= 0 or settings.transcript_timeout <= 0:
        raise ConfigurationError(
            "Configuration error -- [NEXTCLOUD] pollinterval and timeout must be positive"
        )
    _check_templates(settings)
    return settings


def _check_templates(settings):
    checks = [("[REPLY] template", settings.reply_template,
               {"transcript": "", "part": "", "index": 1, "count": 1})]
    checks += [("[NEXTCLOUD] transcriptnames", name, {"stem": "x", "name": "x.aac"})
               for name in settings.transcript_names]
    for option, template, values in checks:
        try:
            template.format(**values)
        except (KeyError, IndexError, ValueError) as error:
            raise ConfigurationError(
                "Configuration error -- invalid placeholder in {}: {}".format(option, error)
            ) from error


def apply_overrides(settings, args):
    """Return settings updated with command-line override flags."""
    updates = {}
    if args.debug:
        updates["debug"] = True
    if args.rpc_socket:
        updates["rpc_socket"] = args.rpc_socket
    if args.state_file:
        updates["state_file"] = args.state_file
    return replace(settings, **updates)
