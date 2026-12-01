import io

import pytest

from conftest import image_bytes, pdf_bytes
from services.cdszone_services import CDSZone2Service
from services.crm_organizer_scheduler import DocOrgFlow
from services.crm_service import PAGE_SIZE

MAIL = {"mailId": "m1", "from": "news@shop.com", "subject": "Deals", "body": "hi", "status": 0}


class FakeSession:
    def close(self):
        pass


class FakeCrm:
    """Stands in for SSICRMService; records every write call."""
    def __init__(self, files, mails=(MAIL,)):
        self.files = files                       # {doc_id: (name, mime, bytes)}
        self.mails = list(mails)
        self.calls = []
        self.save_ok = True
        self.r = FakeSession()

    def make_worker_copy(self):
        return self

    def search_unmapped_emails(self, start=0, length=PAGE_SIZE):
        return self.mails[start:start + length]

    def search_unmapped_documents(self, start=0, length=PAGE_SIZE):
        rows = [{"documentId": d, "originDocumentReferenceType": 4, "originDocumentReferenceId": "m1",
                 "status": 0, "fileName": name} for d, (name, _, _) in self.files.items()]
        return rows[start:start + length]

    def set_pending(self, doc_id):
        self.calls.append(("set_pending", doc_id))
        return {}

    def clear_pending(self, doc_id):
        self.calls.append(("clear_pending", doc_id))
        return {}

    def preview_document(self, doc_id):
        return f"https://files.example/{doc_id}?sig=secret"

    def download_file(self, url):
        doc_id = url.rsplit("/", 1)[1].split("?")[0]
        name, mime, data = self.files[doc_id]
        return io.BytesIO(data), name, mime

    def delete_document(self, doc_id):
        self.calls.append(("delete", doc_id))
        return True

    def save_changes(self, document_id, **kwargs):
        self.calls.append(("save", document_id))
        return {} if self.save_ok else None

    def did(self, action, doc_id):
        return (action, doc_id) in self.calls


class FakeCds:
    normalize_v2_payload = CDSZone2Service.normalize_v2_payload
    normalize_payload = staticmethod(CDSZone2Service.normalize_payload)

    def __init__(self, route="auto", status=200):
        self.route = route
        self.status = status
        self.file_calls = []
        self.email_calls = []
        self.http = FakeSession()

    def make_worker_copy(self):
        return self

    def classify_email(self, mail_id):
        self.email_calls.append(mail_id)
        return 200, {}

    def classify_file(self, file_buf, filename, mime_type, file_id, mail_id=None):
        self.file_calls.append(file_id)
        return self.status, {"status": 2, "title": "Offer", "category_uuid": "c1", "ProfileId": "p1",
                             "LiabilityId": "l1", "confidence": 0.95, "route": self.route.upper(),
                             "decision_by": "ai"}


def make_flow(store, files, route="auto", mode="shadow", junk_delete_on=False, workers=2):
    store.get_settings()
    store.system.update_one({"_id": "settings"}, {"$set": {"mode": mode, "junk_delete_on": junk_delete_on,
                                                           "workers": workers}})
    crm, cds = FakeCrm(files), FakeCds(route)
    flow = DocOrgFlow(crm, cds, store, run_minutes=1, sync_max_pages=5, fresh_minutes=60, per_doc_sleep_secs=0)
    return flow, crm, cds


def mark_hash_junk(store, data: bytes):
    import hashlib
    sha = hashlib.sha256(data).hexdigest()
    store.rules.insert_one({"_id": f"file_hash:{sha}:kind", "key_type": "file_hash", "key_value": sha,
                            "target": {"type": "kind", "value": "junk"}, "status": "active", "set_by": "human"})


@pytest.fixture
def files():
    gif = image_bytes("GIF")
    return {"pixel": ("image001.gif", "image/gif", gif), "offer": ("offer.pdf", "application/pdf", pdf_bytes())}


def test_shadow_run_records_junk_deletes_nothing_and_saves_needed(store, files):
    mark_hash_junk(store, files["pixel"][2])
    flow, crm, cds = make_flow(store, files)
    summary = flow.run_once()

    assert not any(call[0] == "delete" for call in crm.calls)
    assert crm.did("clear_pending", "pixel")
    assert crm.did("save", "offer") and not crm.did("clear_pending", "offer")
    assert cds.file_calls == ["offer"]                       # junk never reaches cdszone2
    assert cds.email_calls == ["m1"]

    pixel = store.files.find_one({"_id": "pixel"})
    assert pixel["stage"] == "junk_removed"
    assert pixel["crm_write"]["action"] == "none"
    assert pixel["check"]["verdict"] == "junk"
    assert "sha256" in pixel["file"] and "bytes" not in str(pixel["file"].keys())
    offer = store.files.find_one({"_id": "offer"})
    assert offer["stage"] == "saved" and offer["crm_write"]["action"] == "saved"

    email = store.emails.find_one({"_id": "m1"})
    assert email["file_count"] == {"total": 2, "junk": 1, "needed": 1, "unsure": 0, "done": 2}
    assert email["check"]["verdict"] in {"needed", "unsure"}
    run = store.last_run("organizer")
    assert run["counts"]["junk"] == 1 and run["counts"]["needed"] == 1
    assert run["sync"]["files"] == {"next_start": 0, "pages": 1}
    assert summary["mode"] == "shadow"


def test_live_run_deletes_junk_only_when_switch_is_on(store, files):
    mark_hash_junk(store, files["pixel"][2])
    flow, crm, _ = make_flow(store, files, mode="live", junk_delete_on=True)
    flow.run_once()
    assert crm.did("delete", "pixel") and not crm.did("clear_pending", "pixel")
    assert store.files.find_one({"_id": "pixel"})["crm_write"]["action"] == "deleted"


def test_live_review_route_leaves_document_in_queue(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]}, route="review", mode="live")
    flow.run_once()
    assert not crm.did("save", "offer")
    assert crm.did("clear_pending", "offer")
    assert store.files.find_one({"_id": "offer"})["stage"] == "needs_review"


def test_shadow_review_route_still_saves_like_today(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]}, route="review", mode="shadow")
    flow.run_once()
    assert crm.did("save", "offer")


def test_failed_save_marks_failed_and_clears_pending(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]})
    crm.save_ok = False
    flow.run_once()
    row = store.files.find_one({"_id": "offer"})
    assert row["stage"] == "failed"
    assert "save_changes failed" in row["last_error"]
    assert crm.did("clear_pending", "offer")


def test_failure_message_hides_signed_url(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]})

    def broken_download(url):
        raise RuntimeError(f"403 for url: {url}")

    crm.download_file = broken_download
    flow.run_once()
    row = store.files.find_one({"_id": "offer"})
    assert "sig=secret" not in row["last_error"] and "<url>" in row["last_error"]


def test_sync_pages_and_resumes(store):
    files = {f"d{i}": ("a.pdf", "application/pdf", b"%PDF") for i in range(PAGE_SIZE + 5)}
    flow, crm, _ = make_flow(store, files)
    flow.sync_max_pages = 1
    flow.run_workers = lambda *args: None
    flow.run_once()
    assert store.last_sync()["files"] == {"next_start": PAGE_SIZE, "pages": 1}
    flow.run_once()
    assert store.last_sync()["files"] == {"next_start": 0, "pages": 1}
    assert store.files.count_documents({}) == PAGE_SIZE + 5


def test_missing_mail_endpoint_does_not_stop_file_sync(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]})

    def no_mail_api(start=0, length=PAGE_SIZE):
        raise RuntimeError("404 Not Found")

    crm.search_unmapped_emails = no_mail_api
    flow.run_once()
    assert store.files.find_one({"_id": "offer"})["stage"] == "saved"
    assert any(e["id"] == "sync:emails" for e in store.last_run("organizer")["errors"])
