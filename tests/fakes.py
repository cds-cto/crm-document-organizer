"""
Test doubles for the organizer: FakeCRM and FakeCDS. Nothing here opens a socket or reads a config file.
"""

import copy
import io
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from services import crm_service
from services.cdszone_services import CDSZone2Service
from services.crm_service import SSICRMService


class FakeResponse:
    """Minimal stand-in for requests.Response."""

    def __init__(self, status_code: int = 200, body: Optional[Dict[str, Any]] = None):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.text = json.dumps(self._body)

    def json(self) -> Dict[str, Any]:
        return self._body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeSession:
    """Replaces SSICRMService.r: hands every request to FakeCRM.handle and never opens a connection."""

    def __init__(self, crm: "FakeCRM"):
        self._crm = crm

    def post(self, url: str, json: Any = None, headers: Any = None, **kwargs: Any) -> FakeResponse:
        return self._crm.handle("POST", url, copy.deepcopy(json))

    def put(self, url: str, json: Any = None, headers: Any = None, **kwargs: Any) -> FakeResponse:
        return self._crm.handle("PUT", url, copy.deepcopy(json))


class FakeCRM(SSICRMService):
    """
    SSICRMService with a fake HTTP session. The real methods still run, so every body recorded here is the one
    production would send. Each request is recorded in self.calls as {"method", "path", "body"}.
    """

    def __init__(self, documents: Optional[List[Dict[str, Any]]] = None):
        super().__init__()
        self.token = "fake-token"
        self.r = _FakeSession(self)
        self.calls: List[Dict[str, Any]] = []
        self.documents = documents if documents is not None else []
        self.put_status = 200

    def handle(self, method: str, url: str, body: Any) -> FakeResponse:
        path = url[len(crm_service.SSICRM_MAIN_URL):] if url.startswith(crm_service.SSICRM_MAIN_URL) else url
        self.calls.append({"method": method, "path": path, "body": body})
        if method == "POST" and path == "/UnMappedDocument/search":
            return FakeResponse(200, {"data": {"data": copy.deepcopy(self.documents)}})
        if method == "POST" and re.fullmatch(r"/UnMappedDocument/[^/]+/preview", path):
            return FakeResponse(200, {"data": {"url": "https://files.invalid/doc.pdf"}})
        if method == "PUT" and re.fullmatch(r"/UnMappedDocument/[^/]+", path):
            return FakeResponse(self.put_status, {"data": {}})
        raise AssertionError(f"FakeCRM: no route for {method} {path}")

    def download_file(self, file_url: str) -> Tuple[io.BytesIO, str, str]:
        self.calls.append({"method": "GET", "path": file_url, "body": None})
        return io.BytesIO(b"%PDF-1.4 invented"), "doc.pdf", "application/pdf"

    def puts(self) -> List[Dict[str, Any]]:
        return [call for call in self.calls if call["method"] == "PUT"]


class FakeCDS(CDSZone2Service):
    """CDSZone2Service that answers with a canned status and payload instead of calling Zone 2."""

    def __init__(self, status: int = 200, payload: Optional[Dict[str, Any]] = None):
        super().__init__(username="invented", password="invented")
        self.status = status
        self.payload = payload if payload is not None else {}
        self.posted: List[Dict[str, Any]] = []

    def post_file(self, file_buf: io.BytesIO, filename: str, mime_type: str, document_id: str) -> Tuple[int, Dict[str, Any]]:
        self.posted.append({"filename": filename, "mime_type": mime_type, "document_id": document_id})
        return self.status, copy.deepcopy(self.payload)
