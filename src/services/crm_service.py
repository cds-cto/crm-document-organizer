import os, io, json, mimetypes, requests
from urllib.parse import urlparse, unquote
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from constant import APP_SETTING

SSICRM_MAIN_URL = APP_SETTING.SSICRM_URL
PAGE_SIZE = 100
EMAIL_ORIGIN_TYPE = 4
PENDING_TITLE = "Pending File"  # used only when the original title is unknown
LEARN_PAGE_SIZE = 100
# UnMappedDocument status values
UNMAPPED = 0  # in the queue
PENDING = 1  # the organizer is working on it
PROCESSED = 2  # a sure answer with an enrolled liability: crm-document-transferrer moves it and runs its actions
UNKNOWN = 3  # a human must look at it: review answer, no profile, junk-like file, bad file or out of tries
TRANSFERRED = 4  # a human (or the organizer) moved the file to a profile
REMOVED = 6  # Retention: a human, or the organizer for junk (junk_retain_on), moved the file out of the queue
# download_file stops here: cdszone2 takes at most 25 MB, and a huge file must not fill the worker's memory.
MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024


class FileTooBig(RuntimeError):
    """The file is bigger than MAX_DOWNLOAD_BYTES; the download was stopped."""


def first_value(row: Dict[str, Any], *names: str) -> Any:
    for name in names:
        value = row.get(name)
        if value not in (None, ""):
            return value
    return None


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
        "title": first_value(row, "title"),
        "profile_id": first_value(row, "profileId"),
        "liability_id": first_value(row, "liabilityId"),
        "category": first_value(row, "category", "categoryId"),
        "description": first_value(row, "description"),
    }


def read_document_state(row: Dict[str, Any]) -> Dict[str, Any]:
    """Map one UnMappedDocument read to the fields the learn job compares."""
    return {
        "profile_id": first_value(row, "profileId"),
        "liability_id": first_value(row, "liabilityId"),
        "category": first_value(row, "category", "categoryId"),
        "status": first_value(row, "status"),
        "transferred_by": first_value(row, "transferredByName"),
    }


# SSICRM refuses a document whose description is longer than this many characters
MAX_DESCRIPTION_LENGTH = 500

class SSICRMService:
    """
    Encapsulates all interactions with SSICRM.
    """
    shadow = False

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
    def post_search(self, path: str, columns: List[dict], order: List[dict], start: int, length: int) -> List[Dict[str, Any]]:
        self._require_auth()
        headers = {"Content-Type": "application/json", "authorization": f"Bearer {self.token}"}
        data = {"start": start, "length": length, "columns": columns, "order": order}
        res = self.r.post(f"{SSICRM_MAIN_URL}/{path}/search", json=data, headers=headers, timeout=60)
        res.raise_for_status()
        payload = res.json()
        return (payload.get("data") or {}).get("data") or []

    def search_page(self, path: str, id_key: str, start: int = 0, length: int = PAGE_SIZE) -> List[Dict[str, Any]]:
        """One page of an SSICRM search with status = 0 (unmapped), oldest first
        (createdAt, then id_key) so start/length paging does not skip or repeat rows."""
        columns = [{"columnName": "status", "search": {"value": 0, "operator": 0}}]
        order = [{"columnName": "createdAt", "direction": "asc"}, {"columnName": id_key, "direction": "asc"}]
        return self.post_search(path, columns, order, start, min(length, PAGE_SIZE))

    def search_documents_by_status(self, status: int, start_at: datetime, end_at: datetime, limit: int, date_column: str = "createdAt") -> List[Dict[str, Any]]:
        """At most `limit` UnMappedDocument rows with this status whose `date_column` (createdAt,
        transferredAt or retentionAt) is between start_at and end_at. The CRM ignores an unknown
        column name and returns every row, so pass only real column names.
        Oldest first, so rows that arrive while paging land at the end instead of shifting pages."""

        def to_text(value: datetime) -> str:
            return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")

        columns = [{"columnName": "status", "search": {"value": str(status), "operator": 2}}, {"columnName": date_column, "search": {"value": f"{to_text(start_at)}|{to_text(end_at)}", "operator": 4}}]
        order = [{"columnName": "createdAt", "direction": "asc"}, {"columnName": "documentId", "direction": "asc"}]
        rows: List[Dict[str, Any]] = []
        while len(rows) < limit:
            length = min(LEARN_PAGE_SIZE, limit - len(rows))
            batch = self.post_search("UnMappedDocument", columns, order, len(rows), length)
            rows.extend(batch)
            if len(batch) < length:
                break
        return rows

    def search_unmapped_documents(self, start: int = 0, length: int = PAGE_SIZE) -> List[Dict[str, Any]]:
        return self.search_page("UnMappedDocument", "documentId", start, length)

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
        description: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Updates unmapped document fields in SSICRM.
        'category' should be the UUID returned by CDS (category_uuid) if SSICRM expects UUID.
        'description' is the text the AI returns for the file.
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
            "description": self._fit_description(description),
            "status": status,
        }
        res = self.r.put(url, json=data, headers=headers, timeout=60)
        if res.status_code != 200:
            print(f"Failed to save changes for document {document_id}. Status code: {res.status_code}")
            return None
        return res.json()

    def read_document(self, document_id: str) -> Optional[Dict[str, Any]]:
        """The row as it is in the CRM now (read_document_row shape), or None. The CRM has no GET by id,
        so this searches by documentId."""
        columns = [{"columnName": "documentId", "search": {"value": document_id, "operator": 0}}]
        wanted = str(document_id).strip().lower()
        for row in self.post_search("UnMappedDocument", columns, [], 0, 5):
            if str(row.get("documentId") or "").strip().lower() == wanted:
                return read_document_row(row)
        return None

    def set_pending(self, document_id: str, row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Marks an unmapped document as being worked on, keeping the row's own fields."""
        return self.set_status(document_id, PENDING, row)

    def clear_pending(self, document_id: str, row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Puts an unmapped document back in the queue with its own fields."""
        return self.set_status(document_id, UNMAPPED, row)

    def set_status(self, document_id: str, status: int, row: Dict[str, Any], description: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """The CRM PUT overwrites every field, so the row's own title, profile, liability, category and
        description (read_document_row shape) are sent back. `description` replaces the row's one when set."""
        self._require_auth()
        headers = {"Content-Type": "application/json", "authorization": f"Bearer {self.token}"}
        url = f"{SSICRM_MAIN_URL}/UnMappedDocument/{document_id}"
        data = {
            "documentId": document_id,
            "profileId": row.get("profile_id"),
            "liabilityId": row.get("liability_id"),
            "title": (row.get("title") or "").strip() or PENDING_TITLE,
            "category": row.get("category"),
            "description": self._fit_description(description if description else row.get("description")),
            "status": status,
        }
        res = self.r.put(url, json=data, headers=headers, timeout=60)
        if res.status_code != 200:
            print(f"Failed to set status {status} for document {document_id}. Status code: {res.status_code}; Body: {res.text[:400]}")
            return None
        return res.json()

    @staticmethod
    def _fit_description(description: Optional[str]) -> str:
        """Return the description as it is, or cut to MAX_DESCRIPTION_LENGTH characters ending with "..."."""
        text = (description or "").strip()
        if len(text) <= MAX_DESCRIPTION_LENGTH:
            return text
        return text[: MAX_DESCRIPTION_LENGTH - 3].rstrip() + "..."

    def retain_document(self, document_id: str) -> bool:
        """Moves the document to Retention (status 6); staff can bring it back. The CRM refuses a row that
        is Pending, Transferred or already in Retention, so the caller puts it back in the queue first."""
        self._require_auth()
        headers = {"Content-Type": "application/json", "authorization": f"Bearer {self.token}"}
        url = f"{SSICRM_MAIN_URL}/UnMappedDocument/retain/{document_id}"
        res = self.r.post(url, headers=headers, timeout=60)
        if res.status_code != 200:
            print(f"Failed to retain document {document_id}. Status code: {res.status_code}; Body: {res.text[:400]}")
            return False
        return True

    def transfer_document(self, document_id: str) -> bool:
        """Moves the document to the profile saved on its row (the CRM needs only a profile)."""
        self._require_auth()
        headers = {"Content-Type": "application/json", "authorization": f"Bearer {self.token}"}
        url = f"{SSICRM_MAIN_URL}/UnMappedDocument/transfer/{document_id}"
        res = self.r.post(url, json={"internalReferenceId": None, "referenceType": None}, headers=headers, timeout=60)
        if res.status_code != 200:
            print(f"Failed to transfer document {document_id}. Status code: {res.status_code}; Body: {res.text[:400]}")
            return False
        return True

    # ------------------ Download helper ------------------
    def download_file(self, file_url: str, max_bytes: int = MAX_DOWNLOAD_BYTES) -> Tuple[io.BytesIO, str, str]:
        """Raises FileTooBig as soon as the size header or the bytes read pass max_bytes."""
        with self.r.get(file_url, stream=True, timeout=120) as resp:
            resp.raise_for_status()
            size = resp.headers.get("Content-Length") or ""
            if size.isdigit() and int(size) > max_bytes:
                raise FileTooBig(f"file is {int(size)} bytes, limit {max_bytes}")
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
                    if buf.tell() > max_bytes:
                        raise FileTooBig(f"file is over {max_bytes} bytes")
            buf.seek(0)

            return buf, filename, mime_type

    # ------------------ Helper ------------------
    def _require_auth(self):
        if not self.token:
            raise RuntimeError("Not authenticated to SSICRM. Call login() first.")


class ShadowCRM:
    """Shadow mode: reads go to the CRM, writes are never sent. Every write answers as if it worked, so the
    flow runs as in live mode and keeps what it would have written in Mongo (files.crm_shadow).
    Only the calls in READS reach the CRM; any other call fails, so a new write method cannot slip through."""
    shadow = True
    READS = frozenset({"read_document", "preview_document", "download_file", "search_unmapped_documents", "r"})

    def __init__(self, crm: SSICRMService):
        self.crm = crm

    def __getattr__(self, name: str):
        if name in ShadowCRM.READS:
            return getattr(self.crm, name)
        raise AttributeError(f"ShadowCRM does not allow CRM call '{name}'")

    def make_worker_copy(self) -> "ShadowCRM":
        return ShadowCRM(self.crm.make_worker_copy())

    @staticmethod
    def skip_write(action: str, document_id: str, status: Optional[int] = None):
        print(json.dumps({"event": "crm_write_skipped", "action": action, "file_id": document_id, "status": status}))

    def set_pending(self, document_id: str, row: Dict[str, Any]) -> Dict[str, Any]:
        self.skip_write("set_pending", document_id, PENDING)
        return {}

    def clear_pending(self, document_id: str, row: Dict[str, Any]) -> Dict[str, Any]:
        self.skip_write("clear_pending", document_id, UNMAPPED)
        return {}

    def set_status(self, document_id: str, status: int, row: Dict[str, Any], description: Optional[str] = None) -> Dict[str, Any]:
        self.skip_write("set_status", document_id, status)
        return {}

    def save_changes(self, document_id: str, status: int, **fields) -> Dict[str, Any]:
        self.skip_write("save_changes", document_id, status)
        return {}

    def retain_document(self, document_id: str) -> bool:
        self.skip_write("retain_document", document_id, REMOVED)
        return True

    def transfer_document(self, document_id: str) -> bool:
        self.skip_write("transfer_document", document_id, TRANSFERRED)
        return True
