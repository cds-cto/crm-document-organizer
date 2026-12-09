import os
import sys

import mongomock
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts", "qa"))

from qa_mongo_guard import ALLOWED_COLLECTIONS, DB_NAME, LockedDb, MongoGuardError  # noqa: E402
from services.doc_org_store import DocOrgStore  # noqa: E402

REAL_FILES = "crm-doc-organizer-files"


@pytest.fixture
def raw_db():
    return mongomock.MongoClient(tz_aware=True)[DB_NAME]


@pytest.fixture
def locked(raw_db):
    return LockedDb(raw_db)


def test_allow_list_has_only_test_collections():
    assert len(ALLOWED_COLLECTIONS) == 6
    assert all(name.endswith("_test") for name in ALLOWED_COLLECTIONS)


@pytest.mark.parametrize("use", [
    lambda db: db[REAL_FILES],
    lambda db: db.drop_collection(REAL_FILES),
    lambda db: db.client,
    lambda db: db.command("ping"),
])
def test_locked_db_blocks_the_rest(locked, use):
    with pytest.raises(MongoGuardError):
        use(locked)


def test_store_runs_on_test_collections(raw_db, locked):
    raw_db[REAL_FILES].insert_one({"_id": "real"})
    store = DocOrgStore(locked, client=locked, suffix="_test")
    store.files.insert_one({"_id": "qa-1"})
    assert store.files.name == "crm-doc-organizer-files_test"
    assert store.emails.name == "crm-doc-organizer-emails_test"
    assert raw_db[REAL_FILES].count_documents({}) == 1
    store.close()


def test_store_on_real_collections_is_stopped(locked):
    with pytest.raises(MongoGuardError, match="not on the QA allow list"):
        DocOrgStore(locked, suffix="")
