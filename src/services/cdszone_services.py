import os, io, requests
from base64 import b64encode
from typing import Any, Dict, Tuple, Optional

from constant import APP_SETTING

class CDSZone2Service:
    """
    Encapsulates calls to CDS organizer/process (multipart 'file' + Basic Auth).
    """
    def __init__(self, username: str, password: str, base_url: Optional[str] = None,
                 v2_url: Optional[str] = None):
        self.base_url = base_url or APP_SETTING.CDS_URL
        self.v2_url = (v2_url or APP_SETTING.CDS_V2_URL).rstrip("/")
        token = b64encode(f"{username}:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {token}", "Connection": "keep-alive"}
        self.http = requests.Session()

    def make_worker_copy(self) -> "CDSZone2Service":
        """Same credentials, own HTTP session (sessions are not thread-safe)."""
        copy = object.__new__(CDSZone2Service)
        copy.base_url, copy.v2_url, copy.headers = self.base_url, self.v2_url, dict(self.headers)
        copy.http = requests.Session()
        return copy

    @staticmethod
    def read_response(resp) -> Tuple[int, Dict[str, Any]]:
        try:
            return resp.status_code, resp.json()
        except Exception:
            return resp.status_code, {"text": resp.text[:2000]}

    # ------------------ v2 ------------------
    def classify_email(self, mail_id: str) -> Tuple[int, Dict[str, Any]]:
        resp = self.http.post(f"{self.v2_url}/email/classify", headers=self.headers,
                              json={"mail_id": mail_id}, timeout=120)
        return self.read_response(resp)

    def classify_file(self, file_buf: io.BytesIO, filename: str, mime_type: str, file_id: str,
                      mail_id: Optional[str] = None) -> Tuple[int, Dict[str, Any]]:
        data = {"file_id": file_id}
        if mail_id:
            data["mail_id"] = mail_id
        file_buf.seek(0)
        resp = self.http.post(f"{self.v2_url}/file/classify", headers=self.headers,
                              files={"file": (filename, file_buf, mime_type)}, data=data, timeout=180)
        return self.read_response(resp)

    def golden_guess(self, file_id: str) -> Tuple[int, Dict[str, Any]]:
        resp = self.http.post(f"{self.v2_url}/golden/guess", headers=self.headers,
                              json={"file_id": file_id}, timeout=120)
        return self.read_response(resp)

    @classmethod
    def normalize_v2_payload(cls, payload: Dict[str, Any]) -> Dict[str, Any]:
        """v1 fields plus confidence / route / decision_by (route and decision_by lower-case)."""
        out = cls.normalize_payload(payload)
        payload = payload if isinstance(payload, dict) else {}
        try:
            out["confidence"] = float(payload.get("confidence"))
        except (TypeError, ValueError):
            out["confidence"] = None
        out["route"] = str(payload.get("route") or "").strip().lower() or None
        out["decision_by"] = str(payload.get("decision_by") or "").strip().lower() or None
        return out

    # ------------------ v1 ------------------

    def post_file(self, file_buf: io.BytesIO, filename: str, mime_type: str, document_id: str) -> Tuple[int, Dict[str, Any]]:
        files = {
            "file": (filename, file_buf, mime_type)
        }
        data = {
            "documentId": document_id
        }
        resp = requests.post(
            self.base_url,
            headers=self.headers,
            files=files,
            data=data,
            timeout=180
        )
        try:
            return resp.status_code, resp.json()
        except Exception:
            return resp.status_code, {"text": resp.text[:2000]}

    @staticmethod
    def normalize_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Normalizes CDS responses into:
          status, title, category_uuid, ProfileId, LiabilityId
        """
        if not isinstance(payload, dict):
            return {
                "status": None,
                "title": None,
                "category_uuid": None,
                "ProfileId": None,
                "LiabilityId": None,
            }
        return {
            "status": payload.get("status"),
            "title": payload.get("title"),
            "category_uuid": payload.get("category_uuid"),
            "ProfileId": payload.get("ProfileId"),
            "LiabilityId": payload.get("LiabilityId"),
        }
