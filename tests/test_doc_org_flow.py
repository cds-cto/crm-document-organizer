import io
import json

import pytest

from conftest import image_bytes, pdf_bytes
from services.cdszone_services import CDSZone2Service
from services.crm_organizer_scheduler import DocOrgFlow
from services.crm_service import PAGE_SIZE

class FakeSession:
    def close(self):
        pass


class FakeCrm:
    """Stands in for SSICRMService; records every write call."""
    def __init__(self, files, profiles=None):
        self.files = files                       # {doc_id: (name, mime, bytes)}
        self.profiles = profiles or {}           # {doc_id: (profileId, liabilityId)} already on the CRM row
        self.saved = {}
        self.pending_profiles = []
        self.titles_on_row = {}                  # {doc_id: CRM title}; the stored file name is a storage hash
        self.calls = []
        self.titles = []
        self.save_ok = True
        self.row_status = {}                     # {doc_id: CRM status}; 0 when missing
        self.categories = {}
        self.descriptions = {}
        self.rows_sent = []
        self.status_descriptions = {}
        self.r = FakeSession()

    def make_worker_copy(self):
        return self

    def search_unmapped_documents(self, start=0, length=PAGE_SIZE):
        rows = [{"documentId": d, "originDocumentReferenceType": 4, "originDocumentReferenceId": "m1",
                 "status": 0, "fileName": name, "title": self.titles_on_row.get(d),
                 "profileId": self.profiles.get(d, (None, None))[0],
                 "liabilityId": self.profiles.get(d, (None, None))[1]} for d, (name, _, _) in self.files.items()]
        return rows[start:start + length]

    def read_document(self, doc_id):
        if doc_id not in self.files:
            return None
        profile, liability = self.profiles.get(doc_id, (None, None))
        return {"file_id": doc_id, "status": self.row_status.get(doc_id, 0), "title": self.titles_on_row.get(doc_id),
                "profile_id": profile, "liability_id": liability, "category": self.categories.get(doc_id),
                "description": self.descriptions.get(doc_id)}

    def write_row(self, action, doc_id, row):
        self.calls.append((action, doc_id))
        self.pending_profiles.append((action, doc_id, row.get("profile_id"), row.get("liability_id")))
        self.titles.append((action, doc_id, row.get("title")))
        self.rows_sent.append((action, doc_id, dict(row)))

    def set_pending(self, doc_id, row):
        self.write_row("set_pending", doc_id, row)
        return {}

    def clear_pending(self, doc_id, row):
        self.write_row("clear_pending", doc_id, row)
        return {}

    def set_status(self, doc_id, status, row, description=None):
        self.write_row(("status", status), doc_id, row)
        self.status_descriptions[doc_id] = description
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
        self.saved[document_id] = kwargs
        return {} if self.save_ok else None

    def did(self, action, doc_id):
        return (action, doc_id) in self.calls


class FakeCds:
    normalize_v2_payload = staticmethod(CDSZone2Service.normalize_v2_payload)

    def __init__(self, route="auto", status=200, profile="p1", liability="l1"):
        self.route = route
        self.status = status
        self.profile = profile
        self.liability = liability
        self.file_calls = []
        self.profile_hints = {}
        self.mail_hints = {}
        self.http = FakeSession()

    def make_worker_copy(self):
        return self

    def classify_file(self, file_buf, filename, mime_type, file_id, mail_id=None, profile_id=None):
        self.file_calls.append(file_id)
        self.profile_hints[file_id] = profile_id
        self.mail_hints[file_id] = mail_id
        return self.status, {"status": 2, "title": "Offer", "category_uuid": "c1", "ProfileId": self.profile,
                             "LiabilityId": self.liability, "confidence": 0.95, "route": self.route.upper(),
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
    assert ("set_pending", "pixel", "image001.gif") in crm.titles
    assert ("clear_pending", "pixel", "image001.gif") in crm.titles   # original title comes back
    assert crm.did("save", "offer") and not crm.did("clear_pending", "offer")
    assert cds.file_calls == ["offer"]                       # junk never reaches cdszone2
    assert cds.mail_hints == {"offer": "m1"}                 # mail_id still goes to cdszone2 (SQL sender lookup)

    pixel = store.files.find_one({"_id": "pixel"})
    assert pixel["stage"] == "junk_removed"
    assert pixel["crm_write"]["action"] == "none"
    assert pixel["check"]["verdict"] == "junk"
    assert "sha256" in pixel["file"] and "bytes" not in str(pixel["file"].keys())
    offer = store.files.find_one({"_id": "offer"})
    assert offer["stage"] == "saved" and offer["crm_write"]["action"] == "saved"
    assert offer["mail_id"] == "m1"

    assert summary["counts"]["junk"] == 1 and summary["counts"]["needed"] == 1
    assert summary["sync"]["files"] == {"pages": 1}
    assert summary["mode"] == "shadow"


def test_next_run_logs_why_finished_files_are_skipped(store, files, capsys):
    mark_hash_junk(store, files["pixel"][2])
    flow, crm, cds = make_flow(store, files)
    first = flow.run_once()
    first_logs = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
    assert {x["file_id"]: x["skip_reason"] for x in first_logs if "skip_reason" in x} == {"pixel": "junk", "offer": None}
    assert "skipped_junk" not in first["counts"]

    second = flow.run_once()
    skipped = {x["file_id"]: x["reason"] for x in map(json.loads, capsys.readouterr().out.splitlines())
               if x.get("event") == "file_skipped"}
    assert skipped == {"pixel": "junk", "offer": "already_done"}
    assert second["counts"]["skipped_junk"] == 1 and second["counts"]["skipped_already_done"] == 1
    assert cds.file_calls == ["offer"]                       # nothing worked again


def test_live_run_deletes_junk_only_when_switch_is_on(store, files):
    mark_hash_junk(store, files["pixel"][2])
    flow, crm, _ = make_flow(store, files, mode="live", junk_delete_on=True)
    flow.run_once()
    assert crm.did("delete", "pixel") and not crm.did("clear_pending", "pixel")
    assert store.files.find_one({"_id": "pixel"})["crm_write"]["action"] == "deleted"


@pytest.mark.parametrize("mode", ["live", "shadow"])
def test_review_route_saves_ai_fields_and_moves_row_to_processed(store, files, mode):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]}, route="review", mode=mode)
    crm.profiles = {"offer": ("P9", "L9")}
    crm.categories = {"offer": "cat-by-human"}
    real_classify = cds.classify_file

    def classify_and_write_ai(*args, **kwargs):
        store.files.update_one({"_id": "offer"}, {"$set": {"ai.description_short": "Offer letter"}})
        return real_classify(*args, **kwargs)

    cds.classify_file = classify_and_write_ai
    flow.run_once()
    assert crm.did("save", "offer") and not crm.did("clear_pending", "offer")
    sent = crm.saved["offer"]
    assert (sent["profile_id"], sent["liability_id"], sent["category"], sent["title"]) == ("p1", "l1", "c1", "Offer")
    assert sent["status"] == 2 and sent["description"] == "Offer letter"
    row = store.files.find_one({"_id": "offer"})
    assert row["stage"] == "needs_review" and row["crm_write"]["action"] == "saved"


def test_review_route_keeps_row_fields_the_ai_left_empty(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]}, route="review")
    cds.profile = cds.liability = ""
    crm.profiles = {"offer": ("P9", "L9")}
    crm.categories = {"offer": "cat-by-human"}
    real_classify = cds.classify_file

    def classify_without_category(*args, **kwargs):
        status, payload = real_classify(*args, **kwargs)
        return status, {**payload, "category_uuid": ""}

    cds.classify_file = classify_without_category
    flow.run_once()
    sent = crm.saved["offer"]
    assert (sent["profile_id"], sent["liability_id"], sent["category"]) == ("p9", "l9", "cat-by-human")
    assert sent["status"] == 2


def test_failed_save_marks_failed_and_clears_pending(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]})
    crm.save_ok = False
    flow.run_once()
    row = store.files.find_one({"_id": "offer"})
    assert row["stage"] == "failed"
    assert "save_changes failed" in row["last_error"]
    assert crm.did("clear_pending", "offer")


def test_failed_file_is_tried_once_per_run_and_again_next_run(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]})
    crm.save_ok = False
    flow.run_once()
    assert crm.calls.count(("set_pending", "offer")) == 1
    flow.run_once()
    assert crm.calls.count(("set_pending", "offer")) == 2
    assert store.files.find_one({"_id": "offer"})["attempts"] == 2


@pytest.mark.parametrize("status, payload, reason, note", [
    (422, {"status": "error", "reason": "pdf_password_protected"}, "pdf_password_protected", "has a password"),
    (422, {"status": "error", "reason": "file_type_not_supported"}, "file_type_not_supported", "cannot read this file type"),
    (413, {"detail": "Request Entity Too Large"}, "http 413", "too big"),
])
def test_file_cdszone2_cannot_take_is_never_tried_again(store, files, status, payload, reason, note):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    cds.classify_file = lambda *a, **k: (status, payload)
    summary = flow.run_once()
    row = store.files.find_one({"_id": "offer"})
    assert row["stage"] == "failed" and row["attempts"] == 5
    assert reason in row["last_error"]
    assert crm.did(("status", 3), "offer") and not crm.did("clear_pending", "offer")   # Unknown, out of the queue
    assert summary["counts"]["bad_file"] == 1 and "failed" not in summary["counts"]
    assert note in crm.status_descriptions["offer"]                                    # the human sees why

    flow.run_once()
    assert crm.calls.count(("set_pending", "offer")) == 1    # next run does not take it again


def test_bad_file_note_never_replaces_a_human_description(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    crm.descriptions = {"offer": "note by human"}
    cds.classify_file = lambda *a, **k: (422, {"reason": "pdf_password_protected"})
    flow.run_once()
    assert crm.did(("status", 3), "offer") and crm.status_descriptions["offer"] is None


def test_last_try_failure_writes_no_note(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]})
    crm.save_ok = False
    for _ in range(5):
        flow.run_once()
    assert crm.did(("status", 3), "offer") and crm.status_descriptions["offer"] is None


def test_workers_split_files_and_handle_each_once(store, files):
    many = {f"doc{i}": files["offer"] for i in range(5)}
    flow, crm, cds = make_flow(store, many, workers=3)
    flow.run_once()
    assert sorted(cds.file_calls) == sorted(many)


def test_failure_message_hides_signed_url(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]})

    def broken_download(url):
        raise RuntimeError(f"403 for url: {url}")

    crm.download_file = broken_download
    flow.run_once()
    row = store.files.find_one({"_id": "offer"})
    assert "sig=secret" not in row["last_error"] and "<url>" in row["last_error"]


def test_sync_reads_from_first_page_every_run(store):
    files = {f"d{i}": ("a.pdf", "application/pdf", b"%PDF") for i in range(PAGE_SIZE + 5)}
    flow, crm, _ = make_flow(store, files)
    flow.sync_max_pages = 1
    flow.run_workers = lambda *args: None
    assert flow.run_once()["sync"]["files"] == {"pages": 1}
    flow.run_once()
    assert store.files.count_documents({}) == PAGE_SIZE   # second run read page 1 again, not page 2
    assert store.system.count_documents({}) == 1          # settings only


def test_crm_profile_is_sent_as_hint_and_kept_when_ai_finds_none(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    crm.profiles = {"offer": ("P9", "L9")}
    cds.profile, cds.liability = None, None
    flow.run_once()

    assert cds.profile_hints == {"offer": "p9"}
    assert ("set_pending", "offer", "P9", "L9") in crm.pending_profiles   # pending does not wipe the profile
    assert crm.saved["offer"]["profile_id"] == "p9" and crm.saved["offer"]["liability_id"] == "l9"
    assert store.files.find_one({"_id": "offer"})["crm"]["profile_id"] == "p9"


def test_ai_profile_wins_and_crm_liability_is_dropped_when_profile_changes(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    crm.profiles = {"offer": ("P9", "L9")}
    cds.profile, cds.liability = "p1", None
    flow.run_once()

    assert crm.saved["offer"]["profile_id"] == "p1" and crm.saved["offer"]["liability_id"] is None


def test_failed_file_goes_back_with_its_crm_profile(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    crm.profiles = {"offer": ("P9", None)}
    crm.save_ok = False
    flow.run_once()

    assert ("clear_pending", "offer", "P9", None) in crm.pending_profiles


def test_crm_title_goes_back_on_pending_clear_and_save(store, files):
    flow, crm, cds = make_flow(store, {"pixel": files["pixel"], "offer": files["offer"]})
    mark_hash_junk(store, files["pixel"][2])
    crm.titles_on_row = {"pixel": "Signature.gif", "offer": "Bank Statement.pdf"}
    crm.files = {"pixel": ("3b72f63e.gif",) + files["pixel"][1:], "offer": ("2a1f55be.pdf",) + files["offer"][1:]}
    flow.run_once()

    assert ("set_pending", "pixel", "Signature.gif") in crm.titles
    assert ("clear_pending", "pixel", "Signature.gif") in crm.titles
    assert ("set_pending", "offer", "Bank Statement.pdf") in crm.titles
    assert store.files.find_one({"_id": "offer"})["crm"]["title"] == "Bank Statement.pdf"


@pytest.mark.parametrize("old_title", ["Pending File", " pending file "])
def test_pending_file_title_is_replaced_by_file_name(store, files, old_title):
    flow, crm, _ = make_flow(store, {"pixel": files["pixel"]})
    mark_hash_junk(store, files["pixel"][2])
    crm.titles_on_row = {"pixel": old_title}
    crm.files = {"pixel": ("Signature.gif",) + files["pixel"][1:]}
    flow.run_once()
    assert ("set_pending", "pixel", "Signature.gif") in crm.titles
    assert ("clear_pending", "pixel", "Signature.gif") in crm.titles


def test_save_without_ai_title_keeps_crm_title(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    crm.titles_on_row = {"offer": "Bank Statement.pdf"}
    real_classify = cds.classify_file

    def classify_without_title(*args, **kwargs):
        status, payload = real_classify(*args, **kwargs)
        return status, {**payload, "title": ""}

    cds.classify_file = classify_without_title
    flow.run_once()
    assert crm.saved["offer"]["title"] == "Bank Statement.pdf"


def test_save_sends_description_short_from_mongo(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    real_classify = cds.classify_file

    def classify_and_write_ai(*args, **kwargs):
        # cdszone2 writes its AI result on the file in Mongo; the response itself has no description
        store.files.update_one({"_id": "offer"}, {"$set": {"ai.description_short": "Offer letter from bank"}})
        return real_classify(*args, **kwargs)

    cds.classify_file = classify_and_write_ai
    flow.run_once()
    assert crm.saved["offer"]["description"] == "Offer letter from bank"


def test_save_without_ai_description_in_mongo_sends_none(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]})
    flow.run_once()
    assert crm.saved["offer"]["description"] is None


def test_save_changes_puts_description_in_payload():
    from services import crm_service
    sent = []

    class FakeResponse:
        status_code = 200

        def json(self):
            return {}

    crm = crm_service.SSICRMService()
    crm.token = "t"
    crm._require_auth = lambda: None
    crm.r.put = lambda url, json, headers, timeout: sent.append(json) or FakeResponse()
    crm.save_changes("d1", "p1", None, "Offer", "c1", 2, description="  Offer letter  ")
    crm.save_changes("d2", "p1", None, "Offer", "c1", 2)
    assert sent[0]["description"] == "Offer letter"
    assert sent[1]["description"] == ""


def test_unmapped_search_asks_status_0_oldest_first_and_caps_page(monkeypatch):
    from services import crm_service
    calls = []
    crm = crm_service.SSICRMService()
    crm.post_search = lambda path, columns, order, start, length: calls.append((path, columns, order, start, length)) or []
    crm.search_unmapped_documents(start=200, length=1000)
    assert calls == [("UnMappedDocument", [{"columnName": "status", "search": {"value": 0, "operator": 0}}],
                      [{"columnName": "createdAt", "direction": "asc"}, {"columnName": "documentId", "direction": "asc"}],
                      200, PAGE_SIZE)]


def test_sync_reads_at_most_500_files_per_run_by_default(store, monkeypatch):
    monkeypatch.delenv("SYNC_MAX_PAGES", raising=False)
    flow, crm, _ = make_flow(store, {})
    flow = type(flow)(crm, flow.cds, store, run_minutes=1, fresh_minutes=60, per_doc_sleep_secs=0)
    assert PAGE_SIZE == 100 and flow.sync_max_pages * PAGE_SIZE == 500


def test_pending_and_clear_keep_category_and_description_of_the_row(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]})
    crm.categories = {"offer": "cat-by-human"}
    crm.descriptions = {"offer": "note by human"}
    crm.save_ok = False
    flow.run_once()
    for action in ("set_pending", "clear_pending"):
        sent = [r for a, d, r in crm.rows_sent if a == action][0]
        assert sent["category"] == "cat-by-human" and sent["description"] == "note by human"


def test_last_try_moves_row_to_unknown(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]})
    crm.save_ok = False
    for _ in range(4):
        flow.run_once()
    assert crm.calls.count(("clear_pending", "offer")) == 4 and not crm.did(("status", 3), "offer")
    flow.run_once()
    assert crm.did(("status", 3), "offer") and crm.calls.count(("clear_pending", "offer")) == 4
    assert store.files.find_one({"_id": "offer"})["attempts"] == 5


@pytest.mark.parametrize("ai_status", [None, "", 0, 1, "1"])
def test_sure_answer_without_a_done_status_goes_to_processed(store, files, ai_status):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    real_classify = cds.classify_file

    def classify_with_status(*args, **kwargs):
        status, payload = real_classify(*args, **kwargs)
        return status, {**payload, "status": ai_status}

    cds.classify_file = classify_with_status
    flow.run_once()
    assert crm.saved["offer"]["status"] == 2


def test_last_try_failure_before_pending_moves_row_to_unknown(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]})
    crm.set_pending = lambda doc_id, row: None
    for _ in range(4):
        flow.run_once()
    assert not crm.did(("status", 3), "offer")
    flow.run_once()
    assert crm.did(("status", 3), "offer") and not crm.did("clear_pending", "offer")
    assert store.files.find_one({"_id": "offer"})["attempts"] == 5


def test_last_try_failure_before_row_read_reads_it_again(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]})
    store.files.insert_one({"_id": "offer", "stage": "new", "attempts": 4})
    real_read = crm.read_document
    reads = []

    def read_fails_once(doc_id):
        reads.append(doc_id)
        if len(reads) == 1:
            raise RuntimeError("crm down")
        return real_read(doc_id)

    crm.read_document = read_fails_once
    flow.run_once()
    assert crm.did(("status", 3), "offer")


def test_last_try_failure_leaves_a_row_out_of_the_queue_alone(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]})
    store.files.insert_one({"_id": "offer", "stage": "new", "attempts": 4})
    real_read = crm.read_document
    reads = []

    def read_fails_then_moved(doc_id):
        reads.append(doc_id)
        if len(reads) == 1:
            raise RuntimeError("crm down")
        crm.row_status["offer"] = 4
        return real_read(doc_id)

    crm.read_document = read_fails_then_moved
    flow.run_once()
    assert not crm.did(("status", 3), "offer")


def test_file_type_not_in_read_types_skips_ai_and_goes_to_unknown(store, files):
    flow, crm, cds = make_flow(store, {"memo": ("memo.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", b"PK")})
    summary = flow.run_once()
    assert cds.file_calls == []
    assert crm.did(("status", 3), "memo")
    assert "cannot read this file type" in crm.status_descriptions["memo"]
    row = store.files.find_one({"_id": "memo"})
    assert row["attempts"] == 5 and "read_types" in row["last_error"]
    assert summary["counts"]["bad_file"] == 1


def test_read_types_come_from_settings(store, files):
    flow, crm, cds = make_flow(store, {"memo": ("memo.DOCX", "application/msword", b"PK")})
    store.system.update_one({"_id": "settings"}, {"$set": {"read_types": ["pdf", ".docx"]}})
    flow.run_once()
    assert cds.file_calls == ["memo"]


def test_row_no_longer_in_queue_is_left_alone(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    real_sync = flow.sync_all

    def sync_then_human_takes_it(deadline, counts):
        out = real_sync(deadline, counts)
        crm.row_status["offer"] = 4
        return out

    flow.sync_all = sync_then_human_takes_it
    summary = flow.run_once()
    assert crm.calls == [] and cds.file_calls == []
    assert summary["counts"]["skipped_not_in_queue"] == 1


def test_set_status_sends_row_fields_and_replaces_description_only_when_given():
    from services import crm_service
    sent = []

    class FakeResponse:
        status_code = 200

        def json(self):
            return {}

    crm = crm_service.SSICRMService()
    crm.token = "t"
    crm.r.put = lambda url, json, headers, timeout: sent.append(json) or FakeResponse()
    row = {"title": "Bank.pdf", "profile_id": "P1", "liability_id": "L1", "category": "c1", "description": "by human"}
    crm.set_pending("d1", row)
    crm.set_status("d1", crm_service.PROCESSED, row, description="by ai")
    assert sent[0] == {"documentId": "d1", "profileId": "P1", "liabilityId": "L1", "title": "Bank.pdf",
                       "category": "c1", "description": "by human", "status": 1}
    assert sent[1]["description"] == "by ai" and sent[1]["status"] == 2 and sent[1]["category"] == "c1"
