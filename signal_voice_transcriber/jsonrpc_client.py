"""signal-cli's newline-delimited JSON-RPC Unix socket interface."""

import json
import logging
import os
import select
import socket
import time
from collections import deque


log = logging.getLogger(__name__)


class SignalRpcError(Exception):
    """The signal-cli connection or a JSON-RPC request failed."""


class SignalRpcResponseError(SignalRpcError):
    """signal-cli returned an error for a request."""


class SignalRpcClient:
    def __init__(self, socket_path, account, request_timeout=60.0):
        self.account = account
        self.request_timeout = request_timeout
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.socket.connect(os.path.expanduser(os.path.expandvars(socket_path)))
        except OSError:
            self.socket.close()
            raise
        self.buffer = b""
        self.pending = deque()
        self.next_id = 0

    def close(self):
        self.socket.close()

    def _read(self, timeout=None):
        """Return the next JSON-RPC message, or None if the timeout expires."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            line, separator, rest = self.buffer.partition(b"\n")
            if separator:
                self.buffer = rest
                if not line.strip():
                    continue
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeDecodeError) as error:
                    raise SignalRpcError("Invalid JSON-RPC message from signal-cli") from error
                if not isinstance(message, dict):
                    raise SignalRpcError("Invalid JSON-RPC message from signal-cli")
                return message
            if deadline is not None:
                remaining = max(0.0, deadline - time.monotonic())
                ready, _, _ = select.select([self.socket], [], [], remaining)
                if not ready:
                    return None
            chunk = self.socket.recv(65536)
            if not chunk:
                raise SignalRpcError("signal-cli JSON-RPC connection closed")
            self.buffer += chunk

    def request(self, method, params=None):
        self.next_id += 1
        request_id = self.next_id
        parameters = dict(params or {})
        parameters["account"] = self.account
        request = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": parameters}
        self.socket.sendall((json.dumps(request) + "\n").encode("utf-8"))
        deadline = time.monotonic() + self.request_timeout
        while True:
            message = self._read(max(0.0, deadline - time.monotonic()))
            if message is None:
                raise SignalRpcError("{}: no response from signal-cli".format(method))
            if message.get("method") == "receive":
                self.pending.append(message)
                continue
            if message.get("id") != request_id:
                log.warning("Ignoring unexpected JSON-RPC message: %s", message)
                continue
            if "error" in message:
                raise SignalRpcResponseError("{}: {}".format(method, message["error"]))
            if "result" not in message:
                raise SignalRpcError("{}: response has no result".format(method))
            return message["result"]

    def next_event(self, timeout=None):
        """Return the next receive notification, or None if the timeout expires."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if self.pending:
                message = self.pending.popleft()
            else:
                remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
                message = self._read(remaining)
                if message is None:
                    return None
            if message.get("method") != "receive":
                log.warning("Ignoring unexpected JSON-RPC message: %s", message)
                continue
            params = message.get("params") or {}
            return params.get("result", params)

    def send_message(self, message, recipient=None, group_id=None, note_to_self=False,
                     quote_timestamp=None, quote_author=None):
        params = {"message": message}
        if group_id:
            params["groupId"] = group_id
        elif note_to_self:
            params["noteToSelf"] = True
        else:
            params["recipient"] = [recipient]
        if quote_timestamp and quote_author:
            params["quoteTimestamp"] = quote_timestamp
            params["quoteAuthor"] = quote_author
        result = self.request("send", params) or {}
        for item in result.get("results", []):
            if item.get("type") != "SUCCESS":
                raise SignalRpcResponseError("send: {}".format(item))
        return result
