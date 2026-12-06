import io
from base64 import b64encode
from typing import Any, Dict, Optional, Tuple

import requests

from constant import APP_SETTING


class CDSZone2Service:
    """cdszone2 organizer v2 client (Basic Auth)."""
    def __init__(self, username: str, password: str, v2_url: Optional[str] = None):
        self.v2_url = (v2_url or APP_SETTING.CDS_V2_URL).rstrip("/")
        token = b64encode(f"{username}:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {token}", "Connection": "keep-alive"}
        self.http = requests.Session()

    def make_worker_copy(self) -> "CDSZone2Service":
        """Same credentials, own HTTP session (sessions are not thread-safe)."""
        copy = object.__new__(CDSZone2Service)
        copy.v2_url, copy.headers = self.v2_url, dict(self.headers)
        copy.http = requests.Session()
        return copy

    @staticmethod
    def read_response(resp) -> Tuple[int, Dict[str, Any]]:
        try:
            return resp.status_code, resp.json()
        except Exception:
            return resp.status_code, {"text": resp.text[:2000]}

    def classify_file(self, file_buf: io.BytesIO, filename: str, mime_type: str, file_id: str,
                      mail_id: Optional[str] = None, profile_id: Optional[str] = None) -> Tuple[int, Dict[str, Any]]:
        """profile_id: the profile the CRM row already has (set by a human), sent as a hint."""
        data = {"file_id": file_id}
        if mail_id:
            data["mail_id"] = mail_id
        if profile_id:
            data["profile_id"] = profile_id
        file_buf.seek(0)
        resp = self.http.post(f"{self.v2_url}/file/classify", headers=self.headers,
                              files={"file": (filename, file_buf, mime_type)}, data=data, timeout=180)
        return self.read_response(resp)

    def golden_guess(self, file_id: str) -> Tuple[int, Dict[str, Any]]:
        resp = self.http.post(f"{self.v2_url}/golden/guess", headers=self.headers,
                              json={"file_id": file_id}, timeout=120)
        return self.read_response(resp)

    def learn_run(self) -> Tuple[int, Dict[str, Any]]:
        """One cdszone2 learn run (facts, creditor aliases, layouts, trust). It needs SQL, which only
        cdszone2 has. The answer's `more` says a step filled its batch: call again."""
        resp = self.http.post(f"{self.v2_url}/learn/run", headers=self.headers, timeout=300)
        return self.read_response(resp)

    @staticmethod
    def normalize_v2_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
        """status / title / category_uuid / ProfileId / LiabilityId plus confidence / route / decision_by /
        no_match_reason (the last three lower-case)."""
        payload = payload if isinstance(payload, dict) else {}
        out = {name: payload.get(name) for name in ("status", "title", "category_uuid", "ProfileId", "LiabilityId")}
        try:
            out["confidence"] = float(payload.get("confidence"))
        except (TypeError, ValueError):
            out["confidence"] = None
        out["route"] = str(payload.get("route") or "").strip().lower() or None
        out["decision_by"] = str(payload.get("decision_by") or "").strip().lower() or None
        out["no_match_reason"] = str(payload.get("no_match_reason") or "").strip().lower() or None
        # What staff must look for on the client when a debt document has no liability (plain text).
        out["missing_liability"] = str(payload.get("missing_liability") or "").strip()[:120] or None
        return out
