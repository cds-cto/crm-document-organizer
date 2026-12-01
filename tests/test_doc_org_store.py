import threading
from datetime import timedelta

from conftest import make_server_atomic
from services.crm_service import read_document_row, read_mail_row
from services.doc_org_store import mask_text, now_utc

MAIL_ID = "AAAA-1111"
MAIL_ROW = {"mailId": MAIL_ID, "from": "Jane Law <Jane@LawFirm.com>", "subject": "Settlement offer",
            "body": "Account 1234567890 please call", "receivedDate": "2026-11-30T10:00:00Z", "status": 0}


def doc_row(doc_id: str, mail_id=MAIL_ID, origin_type=4):
    return {"documentId": doc_id, "originDocumentReferenceType": origin_type,
            "originDocumentReferenceId": mail_id, "status": 0, "fileName": f"{doc_id}.png"}


def sync(store, doc_ids):
    store.save_emails([read_mail_row(MAIL_ROW)])
    store.save_files([read_document_row(doc_row(d)) for d in doc_ids])


def test_mail_row_mapping():
    row = read_mail_row(MAIL_ROW)
    assert row["mail_id"] == MAIL_ID
    assert row["sender_email"] == "jane@lawfirm.com"
    assert row["sender_domain"] == "lawfirm.com"
    assert row["sender_name"] == "Jane Law"


def test_document_row_sets_mail_id_only_for_email_origin():
    assert read_document_row(doc_row("d1"))["mail_id"] == MAIL_ID
    assert read_document_row(doc_row("d1", origin_type=2))["mail_id"] is None
    assert read_document_row(doc_row("d1", origin_type="4"))["mail_id"] == MAIL_ID


def test_mask_text():
    assert mask_text("acct 1234567890 ref 1234", 300) == "acct # ref 1234"
    assert mask_text("my SSN is 123-45-6789", 300) == ""
    assert len(mask_text("x" * 500, 300)) == 300


def test_bulk_upsert_is_idempotent(store):
    sync(store, ["D1", "D2", "D3"])
    store.files.update_one({"_id": "d1"}, {"$set": {"stage": "saved"}})
    sync(store, ["D1", "D2", "D3"])

    assert store.emails.count_documents({}) == 1
    assert store.files.count_documents({}) == 3
    email = store.emails.find_one({"_id": "aaaa-1111"})
    assert email["file_count"]["total"] == 3
    assert email["sender"] == {"email": "jane@lawfirm.com", "domain": "lawfirm.com", "name": "Jane Law"}
    assert "1234567890" not in email["body_short"]
    assert store.files.find_one({"_id": "d1"})["stage"] == "saved"
    f2 = store.files.find_one({"_id": "d2"})
    assert f2["stage"] == "new"
    assert f2["mail_id"] == "aaaa-1111"
    assert f2["keys"] == {"sender_email": "jane@lawfirm.com", "sender_domain": "lawfirm.com"}


def test_claim_skips_leased_stale_and_worn_out_files(store):
    sync(store, ["D1", "D2", "D3", "D4"])
    fresh_since = now_utc() - timedelta(minutes=60)
    store.files.update_one({"_id": "d2"}, {"$set": {"crm.synced_at": now_utc() - timedelta(days=1)}})
    store.files.update_one({"_id": "d3"}, {"$set": {"attempts": 5, "stage": "failed"}})
    store.files.update_one({"_id": "d4"}, {"$set": {"stage": "saved"}})

    first = store.claim_next_file(fresh_since)
    assert first["_id"] == "d1"
    assert first["attempts"] == 1
    assert store.claim_next_file(fresh_since) is None

    store.files.update_one({"_id": "d1"}, {"$set": {"lease_until": now_utc() - timedelta(seconds=1)}})
    again = store.claim_next_file(fresh_since)
    assert again["_id"] == "d1"
    assert again["attempts"] == 2


def test_two_workers_never_claim_the_same_file(store, real_mongo):
    doc_ids = [f"D{i}" for i in range(60)]
    sync(store, doc_ids)
    if not real_mongo:
        make_server_atomic(store.files)
    fresh_since = now_utc() - timedelta(minutes=60)
    claimed = {0: [], 1: []}
    start = threading.Barrier(2)

    def worker(n):
        start.wait()
        while (row := store.claim_next_file(fresh_since)) is not None:
            claimed[n].append(row["_id"])

    threads = [threading.Thread(target=worker, args=(n,)) for n in (0, 1)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    all_claimed = claimed[0] + claimed[1]
    assert len(all_claimed) == len(doc_ids)
    assert len(set(all_claimed)) == len(doc_ids)


def test_count_hash_counts_and_keeps_candidate(store):
    info = {"sha256": "ABC", "name": "image001.gif", "mime": "image/gif", "size": 43, "width": 1, "height": 1}
    store.count_hash(info, "a.com", "d1")
    store.count_hash(info, "a.com", "d2")
    rule = store.count_hash(info, "b.com", "d3")
    assert rule["_id"] == "file_hash:abc:kind"
    assert rule["seen"]["files"] == 3
    assert sorted(rule["seen"]["domains"]) == ["a.com", "b.com"]
    assert rule["seen"]["example_file_ids"] == ["d1", "d2", "d3"]
    assert rule["status"] == "candidate"
    assert rule["target"] == {"type": "kind", "value": "unknown"}


def test_settings_created_once_and_merged_with_defaults(store):
    settings = store.get_settings()
    assert settings["mode"] == "shadow"
    store.system.update_one({"_id": "settings"}, {"$set": {"workers": 8}, "$unset": {"junk": ""}})
    settings = store.get_settings()
    assert settings["workers"] == 8
    assert settings["junk"]["score_min"] == 6
    assert store.system.count_documents({"type": "settings"}) == 1
