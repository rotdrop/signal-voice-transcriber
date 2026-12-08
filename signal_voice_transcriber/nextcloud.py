"""Minimal Nextcloud WebDAV client."""

import base64
import ssl
import urllib.error
import urllib.parse
import urllib.request


class NextcloudError(Exception):
    """A Nextcloud WebDAV request failed."""


class NextcloudClient:
    def __init__(self, url, user, password, verify_tls=True, timeout=60.0):
        self.base_url = "{}/remote.php/dav/files/{}".format(
            url.rstrip("/"), urllib.parse.quote(user, safe="")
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

    def _request(self, method, path, data=None, headers=None, accept=()):
        request = urllib.request.Request(
            self._url(path), data=data, method=method,
            headers=dict(self.headers, **(headers or {})),
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout, context=self.context) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            if error.code in accept:
                return error.code, b""
            raise NextcloudError("{} {}: HTTP {} {}".format(
                method, path, error.code, error.reason
            )) from error
        except (urllib.error.URLError, OSError) as error:
            raise NextcloudError("{} {}: {}".format(method, path, error)) from error

    def ensure_folder(self, path):
        current = ""
        for segment in (segment for segment in path.split("/") if segment):
            current += "/" + segment
            # 405 Method Not Allowed means the collection already exists.
            self._request("MKCOL", current, accept=(405,))

    def upload(self, path, data, content_type="application/octet-stream"):
        self._request("PUT", path, data=data, headers={"Content-Type": content_type})

    def download(self, path):
        """Return the file content, or None if the file does not exist."""
        status, body = self._request("GET", path, accept=(404,))
        return None if status == 404 else body

    def delete(self, path):
        self._request("DELETE", path, accept=(404,))
