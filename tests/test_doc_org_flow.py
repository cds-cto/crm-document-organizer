import io
import json
import os
from datetime import timedelta

import pytest
from PIL import Image

from conftest import image_bytes, pdf_bytes
from services.cdszone_services import CDSZone2Service
from services.crm_organizer_scheduler import DocOrgFlow
from doc_org_fields import NO_LIABILITY_CATEGORIES
from services.crm_service import PAGE_SIZE, ShadowCRM
from services.doc_org_store import MAX_ATTEMPTS, now_utc

class FakeSession:
    def close(self):
        pass


class FakeCrm:
    """Stands in for SSICRMService; records every write call."""
    shadow = False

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
        self.saves = []
        self.transfer_ok = True
        self.retain_ok = True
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

    def retain_document(self, doc_id):
        self.calls.append(("retain", doc_id))
        return self.retain_ok

    def save_changes(self, document_id, **kwargs):
        self.calls.append(("save", document_id))
        self.saved[document_id] = kwargs
        self.saves.append((document_id, kwargs))
        return {} if self.save_ok else None

    def transfer_document(self, doc_id):
        self.calls.append(("transfer", doc_id))
        return self.transfer_ok

    def did(self, action, doc_id):
        return (action, doc_id) in self.calls


class FakeCds:
    normalize_v2_payload = staticmethod(CDSZone2Service.normalize_v2_payload)

    def __init__(self, route="auto", status=200, profile="p1", liability="l1"):
        self.route = route
        self.crm_status = 2
        self.category = "c1"
        self.no_match_reason = None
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
        return self.status, {"status": self.crm_status, "title": "Offer", "category_uuid": self.category,
                             "ProfileId": self.profile, "LiabilityId": self.liability, "confidence": 0.95,
                             "route": self.route.upper(), "decision_by": "ai", "no_match_reason": self.no_match_reason}


def make_flow(store, files, route="auto", mode="live", junk_retain_on=False, workers=2, merged=True):
    store.get_settings()
    if merged:
        store.emails.update_one({"_id": "m1"}, {"$set": {"merged_or_split": True}}, upsert=True)
    store.system.update_one({"_id": "document_job"}, {"$set": {"mode": mode, "junk_retain_on": junk_retain_on,
                                                           "workers": workers}})
    crm, cds = FakeCrm(files), FakeCds(route)
    flow = DocOrgFlow(crm, cds, store, run_minutes=1, sync_max_pages=5, fresh_minutes=60, per_doc_sleep_secs=0)
    return flow, crm, cds


def mark_hash_junk(store, data: bytes, set_by="human"):
    import hashlib
    sha = hashlib.sha256(data).hexdigest()
    store.rules.insert_one({"_id": f"file_hash:{sha}:kind", "key_type": "file_hash", "key_value": sha,
                            "target": {"type": "kind", "value": "junk"}, "status": "active", "set_by": set_by})


@pytest.fixture
def files():
    gif = image_bytes("GIF")
    return {"pixel": ("image001.gif", "image/gif", gif), "offer": ("offer.pdf", "application/pdf", pdf_bytes())}


def test_shadow_run_writes_nothing_to_crm_and_keeps_the_plan_in_mongo(store, files, capsys):
    mark_hash_junk(store, files["pixel"][2])
    flow, crm, cds = make_flow(store, files, mode="shadow", junk_retain_on=True)
    summary = flow.run_once()

    assert crm.calls == [] and crm.saved == {}                # not one CRM write
    assert cds.file_calls == ["offer"]                       # the AI still runs; junk never reaches it
    pixel = store.files.find_one({"_id": "pixel"})
    assert pixel["stage"] == "junk_removed" and "crm_write" not in pixel
    assert pixel["crm_shadow"]["action"] == "retained"        # what live mode would have done
    offer = store.files.find_one({"_id": "offer"})
    assert offer["stage"] == "saved" and "crm_write" not in offer
    assert offer["crm_shadow"]["action"] == "saved" and offer["crm_shadow"]["status"] == 2
    assert offer["crm_shadow"]["saved"] == {"profile_id": "p1", "liability_id": "l1", "category_uuid": "c1"}
    skipped = [json.loads(x) for x in capsys.readouterr().out.splitlines() if "crm_write_skipped" in x]
    assert {(x["action"], x["file_id"]) for x in skipped} == {("set_pending", "pixel"), ("set_status", "pixel"), ("retain_document", "pixel"),
                                                             ("set_pending", "offer"), ("save_changes", "offer")}
    assert summary["mode"] == "shadow"


@pytest.mark.parametrize("route", ["review", "auto"])
def test_shadow_run_never_writes_unknown_or_transfer(store, files, route):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]}, route=route, mode="shadow")
    store.system.update_one({"_id": "document_job"}, {"$set": {"transfer_profile_only_on": True}})
    cds.liability, cds.category = None, sorted(NO_LIABILITY_CATEGORIES)[0]
    flow.run_once()
    assert crm.calls == []
    assert store.files.find_one({"_id": "offer"})["crm_shadow"]["status"] in (2, 3)


def test_shadow_run_out_of_tries_writes_nothing(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]}, mode="shadow")
    cds.status = 500
    store.files.insert_one({"_id": "offer", "stage": "new", "attempts": 4})
    flow.run_once()
    assert crm.calls == []
    assert store.files.find_one({"_id": "offer"})["crm_shadow"]["status"] == 3


def test_shadow_crm_blocks_calls_it_does_not_know():
    with pytest.raises(AttributeError):
        ShadowCRM(FakeCrm({})).post_search


def test_live_run_takes_files_a_shadow_run_finished_again(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]}, mode="shadow")
    flow.run_once()
    assert crm.calls == []

    store.system.update_one({"_id": "document_job"}, {"$set": {"mode": "live"}})
    summary = flow.run_once()
    assert summary["counts"]["reopened_shadow"] == 1
    assert crm.did("save", "offer") and cds.file_calls == ["offer", "offer"]
    offer = store.files.find_one({"_id": "offer"})
    assert offer["crm_write"]["action"] == "saved" and offer["stage"] == "saved"

    flow.run_once()                                          # a live-written file is never reopened
    assert cds.file_calls == ["offer", "offer"]


def test_live_run_moves_junk_to_unknown_when_retain_is_off_and_saves_needed(store, files):
    mark_hash_junk(store, files["pixel"][2])
    flow, crm, cds = make_flow(store, files)
    summary = flow.run_once()

    assert not any(call[0] == "retain" for call in crm.calls)
    assert crm.did(("status", 3), "pixel") and not crm.did("clear_pending", "pixel")   # leaves status 0
    assert crm.status_descriptions["pixel"] == "Doc Organizer: junk (hash_rule_human), not retained."
    assert ("set_pending", "pixel", "image001.gif") in crm.titles
    assert (("status", 3), "pixel", "image001.gif") in crm.titles   # original title comes back
    assert crm.did("save", "offer") and not crm.did("clear_pending", "offer")
    assert cds.file_calls == ["offer"]                       # junk never reaches cdszone2
    assert cds.mail_hints == {"offer": "m1"}                 # mail_id still goes to cdszone2 (SQL sender lookup)

    pixel = store.files.find_one({"_id": "pixel"})
    assert pixel["stage"] == "junk_removed"
    assert (pixel["crm_write"]["action"], pixel["crm_write"]["status"]) == ("unknown", 3)
    assert pixel["check"]["verdict"] == "junk"
    assert "sha256" in pixel["file"] and "bytes" not in str(pixel["file"].keys())
    offer = store.files.find_one({"_id": "offer"})
    assert offer["stage"] == "saved" and offer["crm_write"]["action"] == "saved"
    assert offer["mail_id"] == "m1"

    assert summary["counts"]["junk"] == 1 and summary["counts"]["needed"] == 1
    assert summary["sync"]["files"] == {"pages": 1}
    assert summary["mode"] == "live"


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


def test_live_run_retains_junk_only_when_switch_is_on(store, files):
    mark_hash_junk(store, files["pixel"][2])
    flow, crm, _ = make_flow(store, files, mode="live", junk_retain_on=True)
    flow.run_once()
    order = [call[0] for call in crm.calls if call[1] == "pixel"]
    assert order == ["set_pending", ("status", 0), "retain"]   # the CRM refuses to retain a Pending row
    assert crm.status_descriptions["pixel"] == "Doc Organizer: junk (hash_rule_human)."
    pixel = store.files.find_one({"_id": "pixel"})
    assert pixel["stage"] == "junk_removed"
    assert (pixel["crm_write"]["action"], pixel["crm_write"]["status"]) == ("retained", 6)


def test_retain_keeps_a_human_description(store, files):
    mark_hash_junk(store, files["pixel"][2])
    flow, crm, _ = make_flow(store, {"pixel": files["pixel"]}, junk_retain_on=True)
    crm.descriptions["pixel"] = "from the client"
    flow.run_once()
    assert crm.did("retain", "pixel") and crm.status_descriptions["pixel"] is None


def test_failed_retain_moves_junk_to_unknown(store, files):
    mark_hash_junk(store, files["pixel"][2])
    flow, crm, _ = make_flow(store, {"pixel": files["pixel"]}, junk_retain_on=True)
    crm.retain_ok = False
    flow.run_once()
    assert crm.did("retain", "pixel") and crm.did(("status", 3), "pixel")
    assert crm.status_descriptions["pixel"] == "Doc Organizer: junk (hash_rule_human), not retained."
    pixel = store.files.find_one({"_id": "pixel"})
    assert (pixel["stage"], pixel["crm_write"]["action"]) == ("junk_removed", "unknown")


def test_no_code_path_can_delete_a_crm_document():
    from services import crm_service
    assert not hasattr(crm_service.SSICRMService, "delete_document")
    assert not hasattr(crm_service.ShadowCRM, "delete_document")
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
    for folder, _, names in os.walk(src):
        for name in names:
            if name.endswith(".py"):
                text = open(os.path.join(folder, name)).read()
                assert ".delete(" not in text and "delete_document" not in text, name


def test_sync_pages_past_finished_rows_to_reach_a_new_file(store):
    """Shadow mode writes nothing, so finished rows stay at the front of the oldest-first list."""
    files = {f"d{i:03d}": ("a.pdf", "application/pdf", pdf_bytes()) for i in range(6 * PAGE_SIZE)}
    files["new"] = ("offer.pdf", "application/pdf", pdf_bytes())
    flow, crm, cds = make_flow(store, files, mode="shadow")
    store.files.insert_many([{"_id": d, "stage": "saved", "attempts": 1, "crm_shadow": {"action": "saved"}}
                             for d in files if d != "new"])
    summary = flow.run_once()
    assert summary["sync"]["files"] == {"pages": 7}
    assert cds.file_calls == ["new"]
    assert store.files.find_one({"_id": "new"})["stage"] == "saved"


def test_sync_stops_at_the_hard_page_cap(store, monkeypatch):
    from services import crm_organizer_scheduler
    monkeypatch.setattr(crm_organizer_scheduler, "SYNC_HARD_MAX_PAGES", 2)
    files = {f"d{i:03d}": ("a.pdf", "application/pdf", b"%PDF") for i in range(3 * PAGE_SIZE)}
    flow, crm, cds = make_flow(store, files, mode="shadow")
    store.files.insert_many([{"_id": d, "stage": "saved", "attempts": 1} for d in files])
    assert flow.run_once()["sync"]["files"] == {"pages": 2}


def test_second_run_does_nothing_while_the_lock_is_held(store, files, capsys):
    flow, crm, cds = make_flow(store, files)
    assert store.take_lock("run_lock", 10, "other-run")
    summary = flow.run_once()
    assert summary["locked"] is True and crm.calls == [] and cds.file_calls == []
    assert "run_skipped" in capsys.readouterr().out
    assert store.system.find_one({"_id": "run_lock"})["owner"] == "other-run"   # not released by the loser


def test_run_takes_a_free_or_expired_lock_and_releases_it(store, files):
    flow, crm, cds = make_flow(store, files)
    flow.run_once()
    assert cds.file_calls and store.system.find_one({"_id": "run_lock"}) is None
    store.system.insert_one({"_id": "run_lock", "owner": "dead-run", "until": now_utc() - timedelta(minutes=1)})
    assert "locked" not in flow.run_once()
    assert store.system.find_one({"_id": "run_lock"}) is None


def test_lock_is_released_when_the_run_fails(store, files):
    flow, crm, cds = make_flow(store, files)
    flow.sync_all = lambda *args: (_ for _ in ()).throw(RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        flow.run_once()
    assert store.system.find_one({"_id": "run_lock"}) is None


def test_file_over_the_download_limit_goes_to_unknown_and_is_not_retried(store, files):
    from services.crm_service import FileTooBig
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    crm.download_file = lambda url: (_ for _ in ()).throw(FileTooBig("file is over 26214400 bytes"))
    flow.run_once()
    assert cds.file_calls == [] and crm.did(("status", 3), "offer")
    assert crm.status_descriptions["offer"] == "Doc Organizer: this file is too big for the AI to read."
    assert store.files.find_one({"_id": "offer"})["attempts"] == MAX_ATTEMPTS


def test_download_stops_at_the_size_limit():
    from services import crm_service

    class Resp:
        headers = {"Content-Type": "application/pdf"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size):
            yield from (b"x" * 6 for _ in range(100))

    crm = crm_service.SSICRMService()
    crm.r = type("S", (), {"get": lambda self, url, stream, timeout: Resp()})()
    with pytest.raises(crm_service.FileTooBig):
        crm.download_file("https://files.example/a.pdf", max_bytes=10)
    Resp.headers = {"Content-Type": "application/pdf", "Content-Length": "11"}
    Resp.iter_content = lambda self, chunk_size: pytest.fail("read after the size header said too big")
    with pytest.raises(crm_service.FileTooBig):
        crm.download_file("https://files.example/a.pdf", max_bytes=10)


def test_retain_posts_to_the_retain_endpoint():
    from services import crm_service
    calls = []

    class Resp:
        status_code, text = 200, ""

    crm = crm_service.SSICRMService()
    crm.token = "t"
    crm.r = type("S", (), {"post": lambda self, url, headers, timeout: calls.append(url) or Resp()})()
    assert crm.retain_document("abc") is True
    assert calls == [f"{crm_service.SSICRM_MAIN_URL}/UnMappedDocument/retain/abc"]


def test_review_route_saves_ai_fields_and_goes_to_unknown_with_why(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]}, route="review")
    real_classify = cds.classify_file

    def classify_and_write_ai(*args, **kwargs):
        store.files.update_one({"_id": "offer"}, {"$set": {"ai.description_short": "Offer letter", "ai.match_by": "last4_pnc"}})
        return real_classify(*args, **kwargs)

    cds.classify_file = classify_and_write_ai
    flow.run_once()
    assert crm.did("save", "offer") and not crm.did("clear_pending", "offer")
    sent = crm.saved["offer"]
    assert (sent["profile_id"], sent["liability_id"], sent["category"], sent["title"]) == ("p1", "l1", "c1", "Offer")
    assert sent["status"] == 3
    assert sent["description"] == "[REVIEW] match by last4 pnc, confidence 0.95. Offer letter"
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
    assert sent["status"] == 3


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


def test_last_try_failure_writes_out_of_tries_note(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]})
    crm.save_ok = False
    for _ in range(5):
        flow.run_once()
    assert crm.did(("status", 3), "offer")
    assert crm.status_descriptions["offer"] == "Doc Organizer: could not finish this file after 5 tries."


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


@pytest.mark.parametrize("route", ["auto", "review"])
def test_profile_a_person_set_is_kept_when_ai_suggests_another_client(store, files, route):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]}, route=route)
    crm.profiles = {"offer": ("P9", None)}
    cds.profile, cds.liability = "p1", "l1"
    flow.run_once()

    sent = crm.saved["offer"]
    assert (sent["profile_id"], sent["liability_id"]) == ("p9", None)   # AI liability belongs to the other client
    assert sent["status"] == 3 and sent["description"] == "[REVIEW] AI suggests another client."
    assert store.files.find_one({"_id": "offer"})["stage"] == "needs_review"


def test_liability_a_person_set_is_kept_when_ai_suggests_another(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    crm.profiles = {"offer": ("P1", "L9")}
    cds.profile, cds.liability = "p1", "l1"
    flow.run_once()

    sent = crm.saved["offer"]
    assert (sent["profile_id"], sent["liability_id"]) == ("p1", "l9")
    assert sent["status"] == 3 and sent["description"] == "[REVIEW] AI suggests another liability."


def test_crm_liability_is_used_when_ai_finds_none_for_the_same_client(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    crm.profiles = {"offer": ("P1", "L9")}
    cds.liability = None
    flow.run_once()
    sent = crm.saved["offer"]
    assert (sent["profile_id"], sent["liability_id"], sent["status"]) == ("p1", "l9", 2)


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
    assert (("status", 3), "pixel", "Signature.gif") in crm.titles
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
    assert (("status", 3), "pixel", "Signature.gif") in crm.titles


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


@pytest.mark.parametrize("ai_status", [None, "", 0, 1, "1", 3])
def test_sure_answer_without_an_enrolled_liability_goes_to_unknown(store, files, ai_status):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    real_classify = cds.classify_file

    def classify_with_status(*args, **kwargs):
        status, payload = real_classify(*args, **kwargs)
        return status, {**payload, "status": ai_status}

    cds.classify_file = classify_with_status
    flow.run_once()
    assert crm.saved["offer"]["status"] == 3
    assert crm.saved["offer"]["description"] == "[REVIEW] liability not enrolled."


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
    store.system.update_one({"_id": "document_job"}, {"$set": {"read_types": ["pdf", ".docx"]}})
    flow.run_once()
    assert cds.file_calls == ["memo"]


def test_row_no_longer_in_queue_is_left_alone(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    real_sync = flow.sync_all

    def sync_then_human_takes_it(deadline, counts, is_live=False):
        out = real_sync(deadline, counts, is_live)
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


BANK = "8733b3ad-2cea-4ed9-bfe4-a85f9e68b743"   # Bank Statements: a category with no liability


@pytest.mark.parametrize("route", ["auto", "auto_sample", "review", "", None])
@pytest.mark.parametrize("ai_status", [2, 3, None])
@pytest.mark.parametrize("profile, liability, category", [("p1", "l1", "c1"), ("p1", None, BANK), ("p1", None, "c1"), (None, None, "c1")])
@pytest.mark.parametrize("clash", [None, "AI suggests another client"])
@pytest.mark.parametrize("can_transfer", [True, False])
def test_only_a_sure_answer_without_clash_can_reach_status_2(route, ai_status, profile, liability, category, clash, can_transfer):
    from services.crm_organizer_scheduler import pick_crm_status
    result = {"route": route, "status": ai_status, "confidence": 0.5, "no_match_reason": None}
    status, tag, transfer = pick_crm_status(result, profile, liability, category, clash, "last4", can_transfer)
    if route not in ("auto", "auto_sample") or clash or not profile:
        assert status == 3 and not transfer
    if status == 2:
        assert route in ("auto", "auto_sample") and not clash and profile
        assert (liability and ai_status == 2) or (transfer and category == BANK)
    if route == "review":
        assert status != 2


@pytest.mark.parametrize("reason, note", [
    ("no_client_name", "Doc Organizer: no client name on the document."),
    ("addressed_to_company", "Doc Organizer: addressed to the company."),
    ("name_not_in_crm", "Doc Organizer: name not in CRM."),
    ("name_shared", "Doc Organizer: name shared by several clients."),
    ("unreadable", "Doc Organizer: AI could not read the file."),
    (None, "Doc Organizer: no client found."),
])
def test_no_profile_goes_to_unknown_with_the_reason(store, files, reason, note):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    cds.profile, cds.liability, cds.no_match_reason = None, None, reason
    flow.run_once()
    sent = crm.saved["offer"]
    assert sent["status"] == 3 and sent["profile_id"] is None and sent["description"] == note


def test_auto_sample_is_tagged_so_staff_can_find_it(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]}, route="auto_sample")
    real_classify = cds.classify_file

    def classify_and_write_ai(*args, **kwargs):
        store.files.update_one({"_id": "offer"}, {"$set": {"ai.description_short": "Offer letter"}})
        return real_classify(*args, **kwargs)

    cds.classify_file = classify_and_write_ai
    flow.run_once()
    assert crm.saved["offer"]["status"] == 2 and crm.saved["offer"]["description"] == "[SAMPLE] Offer letter"


def test_auto_answer_has_no_tag(store, files):
    flow, crm, _ = make_flow(store, {"offer": files["offer"]})
    flow.run_once()
    assert crm.saved["offer"]["status"] == 2 and crm.saved["offer"]["description"] is None


def profile_only_flow(store, files, transfer_on, category=BANK):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    store.system.update_one({"_id": "document_job"}, {"$set": {"transfer_profile_only_on": transfer_on}})
    cds.liability, cds.crm_status, cds.category = None, 3, category
    return flow, crm, cds


def test_profile_only_answer_is_transferred_when_the_switch_is_on(store, files):
    flow, crm, _ = profile_only_flow(store, files, transfer_on=True)
    summary = flow.run_once()
    assert crm.did("transfer", "offer")
    assert [kw["status"] for _, kw in crm.saves] == [2]
    row = store.files.find_one({"_id": "offer"})
    assert row["stage"] == "saved" and row["crm_write"]["transfer"] == "ok"
    assert summary["counts"]["transferred"] == 1


def test_profile_only_answer_waits_for_a_person_when_the_switch_is_off(store, files):
    flow, crm, _ = profile_only_flow(store, files, transfer_on=False)
    flow.run_once()
    assert not crm.did("transfer", "offer")
    assert crm.saved["offer"]["status"] == 3
    assert crm.saved["offer"]["description"] == "[REVIEW] profile only, transfer by hand."


def test_failed_transfer_moves_row_to_unknown(store, files):
    flow, crm, _ = profile_only_flow(store, files, transfer_on=True)
    crm.transfer_ok = False
    summary = flow.run_once()
    assert [kw["status"] for _, kw in crm.saves] == [2, 3]
    assert crm.saved["offer"]["description"] == "[REVIEW] transfer failed."
    assert crm.saved["offer"]["profile_id"] == "p1"
    row = store.files.find_one({"_id": "offer"})
    assert row["stage"] == "needs_review" and row["crm_write"]["transfer"] == "failed"
    assert summary["counts"]["transfer_failed"] == 1


def test_transfer_error_is_treated_as_a_failed_transfer(store, files):
    flow, crm, _ = profile_only_flow(store, files, transfer_on=True)

    def broken_transfer(doc_id):
        raise RuntimeError("crm down")

    crm.transfer_document = broken_transfer
    flow.run_once()
    assert crm.saved["offer"]["status"] == 3 and crm.saved["offer"]["description"] == "[REVIEW] transfer failed."


def test_profile_only_answer_in_a_liability_category_is_never_transferred(store, files):
    flow, crm, _ = profile_only_flow(store, files, transfer_on=True, category="c1")
    flow.run_once()
    assert not crm.did("transfer", "offer")
    assert crm.saved["offer"]["status"] == 3 and crm.saved["offer"]["description"] == "[REVIEW] no liability found."


def real_photo(size=(180, 180)) -> bytes:
    buf = io.BytesIO()
    Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3)).save(buf, format="PNG")
    return buf.getvalue()


def test_small_logo_is_junk_without_a_rule_and_skips_the_ai(store, files):
    flow, crm, cds = make_flow(store, {"logo": ("logo.png", "image/png", image_bytes("PNG", size=(150, 60)))})
    summary = flow.run_once()
    assert cds.file_calls == []
    row = store.files.find_one({"_id": "logo"})
    assert row["stage"] == "junk_removed" and row["check"]["verdict"] == "junk"
    assert summary["counts"]["junk"] == 1


def test_learned_junk_rule_drops_only_types_the_ai_cannot_read(store, files):
    photo = real_photo((400, 300))
    invite = b"BEGIN:VCALENDAR" * 4000
    mark_hash_junk(store, photo, set_by="learner")
    mark_hash_junk(store, invite, set_by="learner")
    flow, crm, cds = make_flow(store, {"photo": ("photo.png", "image/png", photo), "invite": ("invite.ics", "text/calendar", invite)})
    flow.run_once()
    assert cds.file_calls == ["photo"]
    assert store.files.find_one({"_id": "invite"})["check"]["reasons"] == ["hash_rule_learned"]
    assert store.files.find_one({"_id": "photo"})["check"]["verdict"] == "needed"


def test_unsure_file_skips_the_ai_and_goes_to_unknown(store, files):
    flow, crm, cds = make_flow(store, {"logo": ("image001.png", "image/png", real_photo())})
    store.system.update_one({"_id": "document_job"}, {"$set": {"junk.score_min": 3}})
    summary = flow.run_once()
    assert cds.file_calls == []
    assert crm.did(("status", 3), "logo") and not crm.did("clear_pending", "logo")
    assert crm.status_descriptions["logo"].startswith("Doc Organizer: looks like junk (small_image, auto_name")
    row = store.files.find_one({"_id": "logo"})
    assert row["stage"] == "needs_review" and row["check"]["verdict"] == "unsure"
    assert summary["counts"]["unsure"] == 1

    flow.run_once()
    assert crm.calls.count(("set_pending", "logo")) == 1   # finished: not taken again


def test_unsure_file_keeps_a_human_description(store, files):
    flow, crm, cds = make_flow(store, {"logo": ("image001.png", "image/png", real_photo())})
    store.system.update_one({"_id": "document_job"}, {"$set": {"junk.score_min": 3}})
    crm.descriptions = {"logo": "note by human"}
    flow.run_once()
    assert crm.did(("status", 3), "logo") and crm.status_descriptions["logo"] is None


def test_crm_write_keeps_what_the_organizer_saved(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]})
    crm.profiles = {"offer": ("P9", None)}
    flow.run_once()
    crm_write = store.files.find_one({"_id": "offer"})["crm_write"]
    assert crm_write["status"] == 3
    assert crm_write["saved"] == {"profile_id": "p9", "liability_id": None, "category_uuid": "c1"}


def test_unknown_row_records_its_status_for_the_learn_job(store, files):
    flow, crm, _ = make_flow(store, {"memo": ("memo.docx", "application/msword", b"PK")})
    flow.run_once()
    row = store.files.find_one({"_id": "memo"})
    assert row["stage"] == "failed" and row["crm_write"]["status"] == 3


@pytest.mark.parametrize("route, transfer", [("auto", False), ("review", False), ("auto", True)])
def test_mongo_error_after_crm_write_never_puts_the_row_back(store, files, monkeypatch, capsys, route, transfer):
    """The CRM row is written (saved, Unknown or transferred): a Mongo error after that is only logged,
    so the row is not set back to status 0 over the answer just written."""
    flow, crm, cds = make_flow(store, {"offer": files["offer"]}, route=route)
    if transfer:
        store.system.update_one({"_id": "document_job"}, {"$set": {"transfer_profile_only_on": True}})
        cds.liability, cds.category = None, sorted(NO_LIABILITY_CATEGORIES)[0]

    def broken_finish(*args, **kwargs):
        raise RuntimeError("mongo down")

    monkeypatch.setattr(store, "finish_file", broken_finish)
    summary = flow.run_once()

    assert crm.did("save", "offer") and crm.did("transfer", "offer") == transfer
    assert not crm.did("clear_pending", "offer") and not crm.did(("status", 3), "offer")
    assert "failed" not in summary["counts"]
    assert "mongo_save_after_crm_failed" in capsys.readouterr().out


@pytest.mark.parametrize("junk_retain_on", [False, True])
def test_mongo_error_after_junk_write_never_puts_the_row_back(store, files, monkeypatch, junk_retain_on):
    mark_hash_junk(store, files["pixel"][2])
    flow, crm, _ = make_flow(store, {"pixel": files["pixel"]}, junk_retain_on=junk_retain_on)
    monkeypatch.setattr(store, "finish_file", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("mongo down")))
    monkeypatch.setattr(store, "save_crm_write", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("mongo down")))
    flow.run_once()
    assert crm.did("retain" if junk_retain_on else ("status", 3), "pixel")
    assert not crm.did("clear_pending", "pixel")


def test_review_tag_names_the_missing_liability():
    from services.crm_organizer_scheduler import pick_crm_status
    result = {"route": "auto", "confidence": 0.9, "missing_liability": "Midland Credit, account ending 1234"}
    status, tag, transfer = pick_crm_status(result, "p1", None, "debt-category", None, "name", False)
    assert (status, transfer) == (3, False)
    assert tag == "[REVIEW] liability missing: Midland Credit, account ending 1234."
    status, tag, _ = pick_crm_status({"route": "auto"}, "p1", None, "debt-category", None, "name", False)
    assert tag == "[REVIEW] no liability found."


@pytest.mark.parametrize("route", ["auto", "auto_sample"])
def test_profile_taken_only_from_the_mail_sender_is_never_transferred(route):
    """The file names no client the AI could find; its profile is only the sender's (a client can send
    another person's paper): staff check it instead of a transfer with no review."""
    from services.crm_organizer_scheduler import pick_crm_status
    status, tag, transfer = pick_crm_status({"route": route}, "p1", None, BANK, None, "email_profile", True)
    assert (status, transfer) == (3, False)
    assert tag == "[REVIEW] profile from the mail sender only, check the file."


def test_sure_profile_only_answer_is_still_transferred():
    from services.crm_organizer_scheduler import pick_crm_status
    assert pick_crm_status({"route": "auto"}, "p1", None, BANK, None, "name", True) == (2, None, True)


# ------------------ email files wait for crm-unmapped-emails ------------------
@pytest.mark.parametrize("email_doc", [None, {"_id": "m1"}, {"_id": "m1", "merged_or_split": False}])
def test_email_file_waits_until_the_email_is_merged(store, files, capsys, email_doc):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]}, merged=False)
    if email_doc:
        store.emails.insert_one(email_doc)
    summary = flow.run_once()
    assert cds.file_calls == [] and crm.calls == []
    offer = store.files.find_one({"_id": "offer"})
    assert offer["stage"] == "new" and not offer.get("attempts")
    assert summary["counts"]["skipped_email_not_merged"] == 1
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if "email_not_merged" in x]
    assert lines == [{"event": "file_skipped", "reason": "email_not_merged", "file_id": "offer", "mail_id": "m1"}]


def test_email_file_is_read_once_the_email_is_merged(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]}, merged=False)
    flow.run_once()
    store.emails.insert_one({"_id": "m1", "merged_or_split": True})
    flow.run_once()
    assert cds.file_calls == ["offer"]
    assert store.files.find_one({"_id": "offer"})["stage"] == "saved"


def test_file_not_from_an_email_needs_no_mark(store, files):
    flow, crm, cds = make_flow(store, {"offer": files["offer"]}, merged=False)
    rows = crm.search_unmapped_documents
    crm.search_unmapped_documents = lambda start=0, length=PAGE_SIZE: [
        {**r, "originDocumentReferenceType": 0, "originDocumentReferenceId": None} for r in rows(start, length)]
    flow.run_once()
    assert cds.file_calls == ["offer"]
