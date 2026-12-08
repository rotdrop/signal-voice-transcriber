"""Command-line entry point."""

import argparse
import logging
import sys

from . import __version__
from .config import DEFAULT_CONFIG_FILE, ConfigurationError, apply_overrides, load_settings
from .daemon import TranscriberDaemon
from .jobs import JobStore
from .jsonrpc_client import SignalRpcError
from .nextcloud import NextcloudClient, NextcloudError


def create_parser():
    parser = argparse.ArgumentParser(
        description=(
            "Upload Signal voice messages received by signal-cli to Nextcloud and "
            "reply with the transcripts produced there."
        )
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    parser.add_argument(
        "--config-file",
        help="configuration file (default: {})".format(DEFAULT_CONFIG_FILE),
    )
    parser.add_argument("--signal-account", help="override the configured Signal account")
    parser.add_argument("--rpc-socket", help="override the signal-cli JSON-RPC Unix socket path")
    parser.add_argument("--state-file", help="override the pending-job state file")
    parser.add_argument("--debug", action="store_true", help="enable debug logging")
    parser.add_argument(
        "--check-nextcloud",
        action="store_true",
        help="create the upload folder and check the transcription provider",
    )
    return parser


def main(argv=None):
    args = create_parser().parse_args(argv)
    try:
        settings = apply_overrides(
            load_settings(config_file=args.config_file, signal_account=args.signal_account),
            args,
        )
    except ConfigurationError as error:
        print(error, file=sys.stderr)
        return 1

    logging.basicConfig(
        level=logging.DEBUG if settings.debug else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    nextcloud = NextcloudClient(
        settings.nextcloud_url, settings.nextcloud_user, settings.nextcloud_password,
        verify_tls=settings.verify_tls,
    )
    if args.check_nextcloud:
        try:
            nextcloud.ensure_folder(settings.upload_folder)
            nextcloud.check_task_type()
        except NextcloudError as error:
            print("Nextcloud check failed: {}".format(error), file=sys.stderr)
            return 1
        print("Nextcloud upload folder and transcription provider are ready")
        return 0

    try:
        jobs = JobStore(settings.state_file)
    except (OSError, ValueError) as error:
        print("Cannot load state file {}: {}".format(settings.state_file, error), file=sys.stderr)
        return 1
    logging.getLogger(__name__).info("signal-voice-transcriber v%s starting", __version__)
    try:
        TranscriberDaemon(settings, nextcloud, jobs).run()
    except (OSError, SignalRpcError) as error:
        print("signal-voice-transcriber: {}".format(error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0
