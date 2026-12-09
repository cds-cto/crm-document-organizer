"""Run the document organizer once on staging for the QA files only, in live mode with every switch ON.

What is changed for this run (in memory only; code and the real Mongo collections are not touched):
  - Mongo: the `_test` collections (crm-doc-organizer-files_test, ...). Login from QA_MONGO_URI in the repo-root .env (needed).
    The store is built on qa_mongo_guard.LockedDb, which holds only the six allowed `_test` collections,
    so the run cannot reach any other collection even if the login can.
  - settings: code defaults, then mode "live", junk_retain_on, transfer_profile_only_on, rules_on = True
  - the unmapped search returns only QA files (DocumentId 1d5a0000-..., or an attachment of a QA mail),
    and the to-do list keeps only QA files
  - every SSICRM write must name a QA file id (or a file the search found on a QA mail), else the run stops
  - cdszone2: env QA_CDS_URL (default the QA container, http://localhost:8090/api/organizer/v2)

Run from the repo root: python scripts/qa/qa-run-organizer.py
The steps of a whole QA round are in crm-unmapped-emails/docs/testing-guide.md.
"""
import json
import os
import sys
from pathlib import Path

from qa_env import load_env_file

REPO = Path(__file__).resolve().parents[2]
load_env_file()
STAGING_URL = "https://ssi-crm.com/api"
os.environ["SSICRM_URL"] = STAGING_URL
os.environ["CDS_V2_URL"] = os.getenv("QA_CDS_URL", "http://localhost:8090/api/organizer/v2")
os.environ["JOB"] = "organizer"
os.environ.setdefault("RUN_MINUTES", "20")
os.environ.setdefault("GCP_PROJECT", "320354900727")
os.environ.setdefault("GOOGLE_APPLICATION_CREDENTIALS", str(REPO / "crm-document-organizer-gcp-secret.json"))
sys.path.insert(0, str(REPO / "src"))

from constant import APP_SETTING, GCP_SECRET  # noqa: E402

APP_SETTING.DOC_ORG_SUFFIX = "_test"

if APP_SETTING.SSICRM_URL != STAGING_URL:
    sys.exit("stopped: the QA run must use SSICRM staging")

import main as job  # noqa: E402
from qa_mongo_guard import DB_NAME, MongoGuardError, get_qa_uri, open_qa_db  # noqa: E402
from services.crm_service import PAGE_SIZE, SSICRMService  # noqa: E402
from services.doc_org_store import DocOrgStore  # noqa: E402

if APP_SETTING.MONGO_DB != DB_NAME:
    sys.exit(f"stopped: MONGO_DB is {APP_SETTING.MONGO_DB}, QA runs only on {DB_NAME}")

QA_ID = "1d5a0000-"
WRITE_CALLS = ("set_pending", "clear_pending", "set_status", "save_changes", "retain_document", "transfer_document")
real_search = SSICRMService.search_unmapped_documents
real_todo = DocOrgStore.find_files_to_do
real_settings = DocOrgStore.get_settings


# Files the email job uploaded to a QA mail (merged or cut pieces) have ids of their own: they count as QA
# once the search saw them on a QA mail.
QA_MAIL_FILES: set = set()


def is_qa(*values) -> bool:
    return any(str(v or "").lower().startswith(QA_ID) or str(v or "").lower() in QA_MAIL_FILES for v in values)


def search_qa_files(self, start=0, length=PAGE_SIZE):
    """Every status-0 page read at once, QA rows only, given back as one first page."""
    if start:
        return []
    rows, at = [], 0
    while True:
        page = real_search(self, at, PAGE_SIZE)
        for row in page:
            if is_qa(row.get("documentId"), row.get("originDocumentReferenceId")):
                rows.append(row)
                QA_MAIL_FILES.add(str(row.get("documentId") or "").lower())
        if len(page) < PAGE_SIZE:
            return rows
        at += len(page)


def todo_qa_only(self, fresh_since):
    return [f for f in real_todo(self, fresh_since) if is_qa(f.get("_id"), f.get("mail_id"))]


def live_settings(self):
    settings = real_settings(self)
    settings.update(mode="live", junk_retain_on=True, transfer_profile_only_on=True, rules_on=True)
    return settings


def guard_write(name: str):
    real = getattr(SSICRMService, name)

    def write_qa_only(self, document_id, *args, **kwargs):
        if not is_qa(document_id):
            raise RuntimeError(f"blocked a non-QA SSICRM write: {name} {document_id}")
        out = real(self, document_id, *args, **kwargs)
        print(json.dumps({"event": "qa_crm_write", "call": name, "document_id": document_id,
                          "ok": out is not None and out is not False}, default=str))
        return out

    setattr(SSICRMService, name, write_qa_only)


def store_on_allowed_only(cls, mongo_uri=""):
    locked = open_qa_db(get_qa_uri())
    return cls(locked, client=locked)


for write_name in WRITE_CALLS:
    guard_write(write_name)
SSICRMService.search_unmapped_documents = search_qa_files
DocOrgStore.find_files_to_do = todo_qa_only
DocOrgStore.get_settings = live_settings
DocOrgStore.from_uri = classmethod(store_on_allowed_only)

if __name__ == "__main__":
    try:
        qa_uri = get_qa_uri()
    except MongoGuardError as err:
        sys.exit(f"stopped: {err}")
    job.register_startup_event()
    GCP_SECRET.MONGO_URI.GCP_SECRET_VALUE = qa_uri
    sys.exit(job.main())
