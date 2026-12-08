"""Nextcloud WebDAV and Task Processing client."""

import base64
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


TASK_TYPE = "core:audio2text"
APP_ID = "signal_voice_transcriber"


class NextcloudError(Exception):
    """A Nextcloud request failed."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class NextcloudClient:
    def __init__(self, url, user, password, verify_tls=True, timeout=60.0):
        self.server_url = url.rstrip("/")
        self.base_url = "{}/remote.php/dav/files/{}".format(
            self.server_url, urllib.parse.quote(user, safe="")
        )
        token = base64.b64encode("{}:{}".format(user, password).encode("utf-8")).decode("ascii")
        self.headers = {"Authorization": "Basic " + token}
        self.timeout = timeout
        self.context = None if verify_tls else ssl._create_unverified_context()

    def _url(self, path):
        segments = [segment for segment in path.split("/") if segment]
        return self.base_url + "/" + "/".join(
            urllib.parse.quote(segment, safe="") for segment in segments
        )

    def _request(self, method, url, data=None, headers=None, accept=()):
        request = urllib.request.Request(
            url, data=data, method=method,
            headers=dict(self.headers, **(headers or {})),
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout, context=self.context) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            try:
                if error.code in accept:
                    return error.code, b""
                raise NextcloudError("{} {}: HTTP {} {}".format(
                    method, url, error.code, error.reason
                ), status=error.code) from error
            finally:
                error.close()
        except (urllib.error.URLError, OSError) as error:
            raise NextcloudError("{} {}: {}".format(method, url, error)) from error

    def ensure_folder(self, path):
        current = ""
        for segment in (segment for segment in path.split("/") if segment):
            current += "/" + segment
            # 405 Method Not Allowed means the collection already exists.
            self._request("MKCOL", self._url(current), accept=(405,))

    def upload(self, path, data, content_type="application/octet-stream"):
        self._request("PUT", self._url(path), data=data, headers={"Content-Type": content_type})

    def delete(self, path):
        self._request("DELETE", self._url(path), accept=(404,))

    def file_id(self, path):
        body = (b'<?xml version="1.0"?><d:propfind xmlns:d="DAV:" '
                b'xmlns:oc="http://owncloud.org/ns"><d:prop><oc:fileid/>'
                b'</d:prop></d:propfind>')
        _, response = self._request(
            "PROPFIND", self._url(path), data=body,
            headers={"Depth": "0", "Content-Type": "application/xml"},
        )
        try:
            root = ET.fromstring(response)
            for propstat in root.findall(".//{DAV:}propstat"):
                status = propstat.findtext("{DAV:}status", default="")
                file_id = propstat.findtext("{DAV:}prop/{http://owncloud.org/ns}fileid")
                if " 200 " in status and file_id is not None:
                    value = int(file_id)
                    if value > 0:
                        return value
        except (ET.ParseError, ValueError) as error:
            raise NextcloudError("Invalid WebDAV file ID response for {}".format(path)) from error
        raise NextcloudError("No accessible file ID for {}".format(path))

    def _ocs(self, method, path, payload=None, query=None):
        params = dict(query or {}, format="json")
        url = "{}/ocs/v2.php/taskprocessing{}?{}".format(
            self.server_url, path, urllib.parse.urlencode(params)
        )
        headers = {"OCS-APIRequest": "true", "Accept": "application/json"}
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        _, body = self._request(method, url, data=data, headers=headers)
        try:
            response = json.loads(body)["ocs"]
            meta = response["meta"]
            if meta["status"] != "ok":
                raise NextcloudError("Task Processing API: {}".format(meta.get("message", "error")))
            return response["data"]
        except (ValueError, KeyError, TypeError) as error:
            raise NextcloudError("Invalid Task Processing API response for {}".format(path)) from error

    def check_task_type(self):
        data = self._ocs("GET", "/tasktypes")
        types = data.get("types") if isinstance(data, dict) else None
        if not isinstance(types, dict) or TASK_TYPE not in types:
            raise NextcloudError("No available {} Task Processing provider".format(TASK_TYPE))

    def find_tasks(self, custom_id):
        data = self._ocs("GET", "/tasks/app/" + APP_ID, query={"customId": custom_id})
        if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
            raise NextcloudError("Invalid Task Processing task list")
        return data["tasks"]

    def schedule_task(self, file_id, custom_id):
        data = self._ocs("POST", "/schedule", {
            "type": TASK_TYPE, "input": {"input": file_id},
            "appId": APP_ID, "customId": custom_id,
        })
        if not isinstance(data, dict) or not isinstance(data.get("task"), dict):
            raise NextcloudError("Invalid scheduled task response")
        return data["task"]

    def get_task(self, task_id):
        data = self._ocs("GET", "/task/{}".format(task_id))
        if not isinstance(data, dict) or not isinstance(data.get("task"), dict):
            raise NextcloudError("Invalid task response")
        return data["task"]

    def delete_task(self, task_id):
        self._ocs("DELETE", "/task/{}".format(task_id))
