"""Google Drive backup over a service account: plain files, no SDK.

The service-account JSON lives on the server (``GDRIVE_SA``) and the target
folder lives in the owner's Drive, shared with the service-account email as
an editor. Only httpx and cryptography are used, so no Google client library
is required. Files are uploaded as-is: the backup is deliberately
unencrypted so the owner can read it directly in the Drive app.
"""

import base64
import json
import os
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


class GDrive:
    def __init__(self, sa_path=None, folder=None, client=None):
        self.sa_path = Path(sa_path or os.getenv("GDRIVE_SA") or DEFAULT_SA)
        self.folder = folder or os.getenv("GDRIVE_FOLDER") or ""
        self.client = client or httpx.Client(timeout=120)
        self._token = None
        self._until = 0

    @property
    def enabled(self):
        return bool(self.folder) and self.sa_path.is_file()

    @staticmethod
    def configured():
        """Cheap check for the hot path: never construct a client unless set."""
        return bool(os.getenv("GDRIVE_FOLDER")) and Path(
            os.getenv("GDRIVE_SA") or DEFAULT_SA
        ).is_file()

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
        key = serialization.load_pem_private_key(
            sa["private_key"].encode(), password=None
        )
        signature = base64.urlsafe_b64encode(
            key.sign(head + b"." + body, padding.PKCS1v15(), hashes.SHA256())
        ).rstrip(b"=")
        return f"{head.decode()}.{body.decode()}.{signature.decode()}"

    def token(self):
        if self._token and time.time() < self._until - 60:
            return self._token
        response = self.client.post(
            TOKEN_URL,
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": self._assertion(),
            },
        )
        if response.status_code != 200:
            raise GDriveError(f"token {response.status_code}: {response.text[:160]}")
        payload = response.json()
        self._token = payload["access_token"]
        self._until = time.time() + int(payload.get("expires_in", 3600))
        return self._token

    def _headers(self, content_type=None):
        headers = {"Authorization": "Bearer " + self.token()}
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def find(self, name):
        escaped = name.replace("\\", "\\\\").replace("'", "\\'")
        response = self.client.get(
            FILES_URL,
            params={
                "q": f"name='{escaped}' and '{self.folder}' in parents and trashed=false",
                "fields": "files(id,name)",
                "pageSize": 10,
            },
            headers=self._headers(),
        )
        if response.status_code != 200:
            raise GDriveError(f"list {response.status_code}: {response.text[:160]}")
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
        response = self.client.post(
            UPLOAD_URL,
            params={"uploadType": "multipart", "fields": "id"},
            content=head + data + tail,
            headers=self._headers(f"multipart/related; boundary={boundary}"),
        )
        if response.status_code not in (200, 201):
            raise GDriveError(f"create {response.status_code}: {response.text[:160]}")
        return response.json()["id"]

    def patch(self, file_id, data, mime="application/octet-stream"):
        response = self.client.patch(
            f"{UPLOAD_URL}/{file_id}",
            params={"uploadType": "media"},
            content=data,
            headers=self._headers(mime),
        )
        if response.status_code != 200:
            raise GDriveError(f"patch {response.status_code}: {response.text[:160]}")
        return file_id

    def upload(self, name, data, mime="application/octet-stream"):
        """Create-or-update by exact name; used for growing daily text files."""
        existing = self.find(name)
        if existing:
            return self.patch(existing, data, mime)
        return self.create(name, data, mime)
