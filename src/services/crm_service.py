import os, io, json, mimetypes, requests
from email.utils import parseaddr
from urllib.parse import urlparse, unquote
from typing import Any, Dict, Iterable, List, Optional, Tuple

from constant import APP_SETTING

SSICRM_MAIN_URL = APP_SETTING.SSICRM_URL
PAGE_SIZE = 300
EMAIL_ORIGIN_TYPE = 4


def first_value(row: Dict[str, Any], *names: str) -> Any:
    for name in names:
        value = row.get(name)
        if value not in (None, ""):
            return value
    return None


def read_mail_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Map one UnMappedMail/search row to our names.
    The SSICRM field names are not confirmed yet: fix them here only."""
    name, address = parseaddr(str(first_value(row, "from", "sender", "senderEmail", "fromAddress", "fromEmail") or ""))
    address = (address or "").strip().lower()
    return {
        "mail_id": first_value(row, "mailId", "id"),
        "status": first_value(row, "status"),
        "sender_email": address or None,
        "sender_domain": address.rpartition("@")[2] if "@" in address else None,
        "sender_name": first_value(row, "senderName", "fromName") or name or "",
        "subject": first_value(row, "subject") or "",
        "body": first_value(row, "body", "bodyText", "content") or "",
        "received_at": first_value(row, "receivedDate", "receivedAt", "createdDate"),
    }


def read_document_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Map one UnMappedDocument/search row. mail_id is set only for files that came from an email."""
    try:
        origin_type = int(first_value(row, "originDocumentReferenceType"))
    except (TypeError, ValueError):
        origin_type = None
    return {
        "file_id": first_value(row, "documentId"),
        "status": first_value(row, "status"),
        "origin_type": origin_type,
        "mail_id": first_value(row, "originDocumentReferenceId") if origin_type == EMAIL_ORIGIN_TYPE else None,
        "name": first_value(row, "fileName", "name", "title") or "",
    }


def read_document_state(row: Dict[str, Any]) -> Dict[str, Any]:
    """Map one UnMappedDocument read to the fields the learn job compares."""
    return {
        "profile_id": first_value(row, "profileId"),
        "liability_id": first_value(row, "liabilityId"),
        "category": first_value(row, "category", "categoryId"),
        "status": first_value(row, "status"),
    }

class SSICRMService:
    """
    Encapsulates all interactions with SSICRM.
    """
    def __init__(self):
        self.r = requests.Session()
        self.token: Optional[str] = None
        self.refresh_token: Optional[str] = None

    # ------------------ Auth ------------------
    def login(self, user_name: str, password: str) -> bool:
        url = f"{SSICRM_MAIN_URL}/User/auth"
        data = {"userName": user_name, "password": password, "returnUrl": ""}
        res = self.r.post(url, json=data, timeout=30)
        if res.status_code == 200:
            body = res.json()
            self.token = body["data"]["token"]
            self.refresh_token = body["data"]["refreshToken"]
            print("Login to SSICRM successful")
            return True
        raise RuntimeError(f"Can't log in to SSICRM (status {res.status_code}): {res.text[:200]}")

    def make_worker_copy(self) -> "SSICRMService":
        """Same login, own HTTP session: a requests.Session must not be shared between threads."""
        copy = SSICRMService()
        copy.token = self.token
        copy.refresh_token = self.refresh_token
        return copy

    # ------------------ Unmapped search ------------------
    def search_page(self, path: str, start: int = 0, length: int = PAGE_SIZE) -> List[Dict[str, Any]]:
        """One page of an SSICRM search with status = 0 (unmapped)."""
        self._require_auth()
        headers = {"Content-Type": "application/json", "authorization": f"Bearer {self.token}"}
        url = f"{SSICRM_MAIN_URL}/{path}/search"
        data = {
            "start": start,
            "length": length,
            "columns": [
                {"columnName": "status", "search": {"value": 0, "operator": 0}},
            ]
        }
        res = self.r.post(url, json=data, headers=headers, timeout=60)
        res.raise_for_status()
        payload = res.json()
        return (payload.get("data") or {}).get("data") or []

    def search_unmapped_documents(self, start: int = 0, length: int = PAGE_SIZE) -> List[Dict[str, Any]]:
        return self.search_page("UnMappedDocument", start, length)

    def search_unmapped_emails(self, start: int = 0, length: int = PAGE_SIZE) -> List[Dict[str, Any]]:
        return self.search_page("UnMappedMail", start, length)

    # ------------------ Document state (learn job) ------------------
    def get_document_state(self, document_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """Current CRM fields per document id. Ids the API no longer knows (404) are left out."""
        self._require_auth()
        headers = {"authorization": f"Bearer {self.token}"}
        out: Dict[str, Dict[str, Any]] = {}
        for document_id in document_ids:
            res = self.r.get(f"{SSICRM_MAIN_URL}/UnMappedDocument/{document_id}", headers=headers, timeout=60)
            if res.status_code == 404:
                continue
            res.raise_for_status()
            row = (res.json() or {}).get("data")
            if isinstance(row, dict):
                out[document_id] = read_document_state(row)
        return out

    # ------------------ Preview URL ------------------
    def preview_document(self, document_id: str) -> Optional[str]:
        self._require_auth()
        headers = {"Content-Type": "application/json", "authorization": f"Bearer {self.token}"}
        url = f"{SSICRM_MAIN_URL}/UnMappedDocument/{document_id}/preview"
        res = self.r.post(url, json={"URL": True}, headers=headers, timeout=60)
        if res.status_code != 200:
            print(f"Failed to preview document {document_id}. Status code: {res.status_code}")
            return None
        body = res.json()
        return (body.get("data") or {}).get("url")

    # ------------------ Save changes ------------------
    def save_changes(
        self,
        document_id: str,
        profile_id: Optional[str],
        liability_id: Optional[str],
        title: str,
        category: str,
        status: int,
    ) -> Optional[Dict[str, Any]]:
        """
        Updates unmapped document fields in SSICRM.
        'category' should be the UUID returned by CDS (category_uuid) if SSICRM expects UUID.
        """
        self._require_auth()
        headers = {"Content-Type": "application/json", "authorization": f"Bearer {self.token}"}
        url = f"{SSICRM_MAIN_URL}/UnMappedDocument/{document_id}" 
        data = {
            "documentId": document_id,
            "profileId": profile_id,
            "liabilityId": liability_id,
            "title": title,
            "category": category,
            "description": "",
            "status": status,
        }
        res = self.r.put(url, json=data, headers=headers, timeout=60)
        if res.status_code != 200:
            print(f"Failed to save changes for document {document_id}. Status code: {res.status_code}")
            return None
        return res.json()

    def set_pending(
        self,
        document_id: str,
    ) -> Optional[Dict[str, Any]]:
        """
        Updates unmapped document fields in SSICRM.
        'category' should be the UUID returned by CDS (category_uuid) if SSICRM expects UUID.
        """
        self._require_auth()
        headers = {"Content-Type": "application/json", "authorization": f"Bearer {self.token}"}
        url = f"{SSICRM_MAIN_URL}/UnMappedDocument/{document_id}"  # ensure /save
        data = {
            "documentId": document_id,
            "profileId": None,
            "liabilityId": None,
            "title": "Pending File",
            "category": None,
            "description": None,
            "status": 1,
        }
        res = self.r.put(url, json=data, headers=headers, timeout=60)
        if res.status_code != 200:
            print(f"Failed to save changes for document {document_id}. Status code: {res.status_code}")
            return None
        return res.json()
    
    def clear_pending(self, document_id: str) -> Optional[Dict[str, Any]]:
        self._require_auth()
        headers = {"Content-Type": "application/json", "authorization": f"Bearer {self.token}"}
        url = f"{SSICRM_MAIN_URL}/UnMappedDocument/{document_id}"

        data = {
            "documentId": document_id,
            "profileId": None,
            "liabilityId": None,
            "title": "Pending File",
            "category": None,
            "description": "",
            "status": 0,
        }

        res = self.r.put(url, json=data, headers=headers, timeout=60)
        if res.status_code != 200:
            print(f"Failed to clear pending for document {document_id}. Status code: {res.status_code}; Body: {res.text[:400]}")
            return None
        return res.json()

    def delete_document(self, document_id: str) -> bool:
        self._require_auth()
        headers = {"authorization": f"Bearer {self.token}"}
        url = f"{SSICRM_MAIN_URL}/UnMappedDocument/{document_id}"
        res = self.r.delete(url, headers=headers, timeout=60)
        if res.status_code not in (200, 204):
            print(f"Failed to delete document {document_id}. Status code: {res.status_code}; Body: {res.text[:400]}")
            return False
        return True

    # ------------------ Download helper ------------------
    def download_file(self, file_url: str) -> Tuple[io.BytesIO, str, str]:
        with self.r.get(file_url, stream=True, timeout=120) as resp:
            resp.raise_for_status()
            cd = resp.headers.get("Content-Disposition", "")
            filename = None
            if "filename=" in cd:
                filename = cd.split("filename=")[-1].strip('"; ')
                filename = unquote(filename)
            if not filename:
                filename = os.path.basename(urlparse(file_url).path) or "document"

            # MIME type
            mime_type = resp.headers.get("Content-Type")
            if not mime_type or "/" not in mime_type:
                mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"

            buf = io.BytesIO()
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    buf.write(chunk)
            buf.seek(0)

            return buf, filename, mime_type

    # ------------------ Helper ------------------
    def _require_auth(self):
        if not self.token:
            raise RuntimeError("Not authenticated to SSICRM. Call login() first.")

