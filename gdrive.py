"""Google Drive backup over a service account: plain files, no SDK.

The service-account JSON lives on the server (``GDRIVE_SA``) and the target
folder must allow the service account to create files (e.g. Shared Drive).
Only httpx and cryptography are used, so no Google client library
is required. Files are uploaded as-is: the backup is deliberately
unencrypted so the owner can read it directly in the Drive app.
"""

import base64
import json
import os
import threading
import time
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

TOKEN_URL = "https://oauth2.googleapis.com/token"
FILES_URL = "https://www.googleapis.com/drive/v3/files"
UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
SCOPE = "https://www.googleapis.com/auth/drive.file"
DEFAULT_SA = "/opt/toplyte-spy/gdrive.json"


class GDriveError(RuntimeError):
    """Raised for any non-2xx response from the Drive or token endpoints."""


class DriveMissing(GDriveError):
    """An existing Drive file is no longer available."""


class DriveBusy(GDriveError):
    """Transient failure: keep the outbox pending without consuming attempts."""


class GDrive:
    def __init__(self, sa_path=None, folder=None, client=None):
        self.sa_path = Path(sa_path or os.getenv("GDRIVE_SA") or DEFAULT_SA)
        self.folder = folder or os.getenv("GDRIVE_FOLDER") or ""
        self._owns_client = client is None
        self.client = client
        self._token_lock = threading.Lock()
        self._token = None
        self._until = 0

    @property
    def enabled(self):
        return bool(self.folder) and self.sa_path.is_file()

    @staticmethod
    def configured():
        """Cheap check for the hot path: never construct a client unless set."""
        return (
            bool(os.getenv("GDRIVE_FOLDER"))
            and Path(os.getenv("GDRIVE_SA") or DEFAULT_SA).is_file()
        )

    def _assertion(self):
        sa = json.loads(self.sa_path.read_text())
        issued = int(time.time())

        def b64(obj):
            raw = json.dumps(obj, separators=(",", ":")).encode()
            return base64.urlsafe_b64encode(raw).rstrip(b"=")

        head = b64({"alg": "RS256", "typ": "JWT"})
        body = b64(
            {
                "iss": sa["client_email"],
                "scope": SCOPE,
                "aud": TOKEN_URL,
                "iat": issued,
                "exp": issued + 3600,
            }
        )
        key = serialization.load_pem_private_key(sa["private_key"].encode(), password=None)
        signature = base64.urlsafe_b64encode(
            key.sign(head + b"." + body, padding.PKCS1v15(), hashes.SHA256())
        ).rstrip(b"=")
        return f"{head.decode()}.{body.decode()}.{signature.decode()}"

    def close(self):
        if self.client is not None and self._owns_client:
            self.client.close()

    def token(self):
        with self._token_lock:
            return self._get_token()

    def _get_token(self):
        if self._token and time.time() < self._until - 60:
            return self._token
        try:
            assertion = self._assertion()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise DriveBusy("invalid service account") from exc
        response = self._req(
            "POST",
            TOKEN_URL,
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
        )
        payload = response.json()
        self._token = payload["access_token"]
        self._until = time.time() + int(payload.get("expires_in", 3600))
        return self._token

    def _headers(self, content_type=None):
        headers = {"Authorization": "Bearer " + self.token()}
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def _req(self, method, url, content_type=None, **kw):
        auth = url == TOKEN_URL
        replayable = auth or method != "POST"
        for attempt in range(4):
            headers = {} if auth else self._headers(content_type)
            if self.client is None:
                self.client = httpx.Client(timeout=120)
            try:
                r = self.client.request(method, url, headers=headers, **kw)
            except httpx.TransportError as exc:
                # A timed-out create may already exist. Reconcile by name next run.
                if not replayable or attempt == 3:
                    raise DriveBusy("Drive transport failure") from exc
                time.sleep(2**attempt)
                continue
            if r.status_code in (200, 201):
                return r
            if not auth and r.status_code == 401 and not attempt:
                self._token = None
                continue
            limited = r.status_code == 429 or (
                r.status_code == 403 and "ratelimitexceeded" in r.text.lower()
            )
            if not limited and r.status_code < 500:
                label = "token" if auth else method
                if (
                    auth
                    or r.status_code in (401, 403)
                    or (r.status_code == 404 and method != "PATCH")
                ):
                    raise DriveBusy(f"{label} {r.status_code}")
                if method == "PATCH" and r.status_code == 404:
                    raise DriveMissing("PATCH 404")
                raise GDriveError(f"{label} {r.status_code}")
            if attempt == 3 or (not limited and not replayable):
                raise DriveBusy(f"Drive HTTP {r.status_code}")
            raw = r.headers.get("Retry-After", "")
            delay = int(raw) if raw.isascii() and raw.isdigit() else 2**attempt
            time.sleep(max(1, min(delay, 120)))

    def find(self, name):
        escaped = name.replace("\\", "\\\\").replace("'", "\\'")
        response = self._req(
            "GET",
            FILES_URL,
            params={
                "q": f"name='{escaped}' and '{self.folder}' in parents and trashed=false",
                "fields": "files(id,name)",
                "pageSize": 10,
                "includeItemsFromAllDrives": True,
                "supportsAllDrives": True,
            },
        )
        files = response.json().get("files") or []
        return files[0]["id"] if files else None

    def create(self, name, data, mime="application/octet-stream"):
        meta = json.dumps({"name": name, "parents": [self.folder]}, separators=(",", ":"))
        boundary = "spydrive" + str(int(time.time()))
        head = (
            f"--{boundary}\r\n"
            "Content-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{meta}\r\n"
            f"--{boundary}\r\n"
            f"Content-Type: {mime}\r\n\r\n"
        ).encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        response = self._req(
            "POST",
            UPLOAD_URL,
            content_type=f"multipart/related; boundary={boundary}",
            params={"uploadType": "multipart", "fields": "id", "supportsAllDrives": True},
            content=head + data + tail,
        )
        return response.json()["id"]

    def patch(self, file_id, data, mime="application/octet-stream"):
        self._req(
            "PATCH",
            f"{UPLOAD_URL}/{file_id}",
            content_type=mime,
            params={"uploadType": "media", "supportsAllDrives": True},
            content=data,
        )
        return file_id

    def upload(self, name, data, mime="application/octet-stream"):
        """Create-or-update by exact name; used for growing daily text files."""
        existing = self.find(name)
        if existing:
            return self.patch(existing, data, mime)
        return self.create(name, data, mime)
