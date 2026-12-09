from datetime import timedelta

from services.crm_service import read_document_row
from services.doc_org_store import now_utc

MAIL_ID = "AAAA-1111"


def doc_row(doc_id: str, mail_id=MAIL_ID, origin_type=4):
    return {"documentId": doc_id, "originDocumentReferenceType": origin_type,
            "originDocumentReferenceId": mail_id, "status": 0, "fileName": f"{doc_id}.png"}


def sync(store, doc_ids):
    store.save_files([read_document_row(doc_row(d)) for d in doc_ids])


def test_document_row_sets_mail_id_only_for_email_origin():
    assert read_document_row(doc_row("d1"))["mail_id"] == MAIL_ID
    assert read_document_row(doc_row("d1", origin_type=2))["mail_id"] is None
    assert read_document_row(doc_row("d1", origin_type="4"))["mail_id"] == MAIL_ID


def test_bulk_upsert_is_idempotent(store):
    sync(store, ["D1", "D2", "D3"])
    store.files.update_one({"_id": "d1"}, {"$set": {"stage": "saved"}})
    sync(store, ["D1", "D2", "D3"])

    assert store.files.count_documents({}) == 3
    assert store.files.find_one({"_id": "d1"})["stage"] == "saved"
    f2 = store.files.find_one({"_id": "d2"})
    assert f2["stage"] == "new"
    assert f2["mail_id"] == "aaaa-1111"
    assert "keys" not in f2                      # sender keys come only from an email sync, not from here


def test_files_to_do_skip_stale_worn_out_and_finished_files(store):
    sync(store, ["D1", "D2", "D3", "D4", "D5"])
    fresh_since = now_utc() - timedelta(minutes=60)
    store.files.update_one({"_id": "d2"}, {"$set": {"crm.synced_at": now_utc() - timedelta(days=1)}})
    store.files.update_one({"_id": "d3"}, {"$set": {"attempts": 5, "stage": "failed"}})
    store.files.update_one({"_id": "d4"}, {"$set": {"stage": "saved"}})
    store.files.update_one({"_id": "d5"}, {"$set": {"attempts": 1, "stage": "failed"}})

    assert sorted(f["_id"] for f in store.find_files_to_do(fresh_since)) == ["d1", "d5"]


def test_add_attempt_counts_up(store):
    sync(store, ["D1"])
    store.add_attempt("d1")
    store.add_attempt("d1")
    assert store.files.find_one({"_id": "d1"})["attempts"] == 2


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
    store.system.update_one({"_id": "document_job"}, {"$set": {"workers": 8}, "$unset": {"junk": ""}})
    settings = store.get_settings()
    assert settings["workers"] == 8
    assert settings["junk"]["score_min"] == 6
    assert store.system.count_documents({"type": "document_job"}) == 1


def test_lock_is_held_until_released_or_expired(store):
    from datetime import timedelta
    from services.doc_org_store import now_utc
    assert store.take_lock("run_lock", 10, "a") is True
    assert store.take_lock("run_lock", 10, "b") is False        # held
    store.release_lock("run_lock", "b")                         # only the holder releases
    assert store.take_lock("run_lock", 10, "b") is False
    store.release_lock("run_lock", "a")
    assert store.take_lock("run_lock", 10, "b") is True         # free
    store.system.update_one({"_id": "run_lock"}, {"$set": {"until": now_utc() - timedelta(seconds=1)}})
    assert store.take_lock("run_lock", 10, "c") is True         # expired: taken over
    assert store.system.find_one({"_id": "run_lock"})["owner"] == "c"
    assert store.take_lock("learn_lock", 10, "a") is True       # each job has its own lock


def test_count_open_files_ignores_finished_and_out_of_tries(store):
    store.files.insert_many([{"_id": "new", "stage": "new", "attempts": 0}, {"_id": "done", "stage": "saved", "attempts": 1},
                             {"_id": "dead", "stage": "failed", "attempts": 5}, {"_id": "retry", "stage": "failed", "attempts": 2}])
    assert store.count_open_files(["NEW", "done", "dead", "retry", "unknown", None]) == 2


def test_store_uses_the_qa_suffix():
    import mongomock
    from services.doc_org_store import DocOrgStore

    store = DocOrgStore(mongomock.MongoClient()["cts"], suffix="_test")
    assert store.files.name == "crm-doc-organizer-files_test"
    assert store.rules.name == "crm-doc-organizer-rules_test"
    assert store.system.name == "crm-doc-organizer-system_test"


def test_find_merged_mails_reads_only_merged_true(store):
    store.emails.insert_many([{"_id": "m1", "merged_or_split": True}, {"_id": "m2", "merged_or_split": False}, {"_id": "m3"}])
    assert store.find_merged_mails(["M1", "m2", "m3", "m4", None]) == {"m1"}
    assert store.find_merged_mails([None]) == set()
