"""Hard allow list for QA Mongo access. Every QA script opens Mongo through open_qa_db().

The QA login may have rights on the whole cts-database, so the limit is kept here: open_qa_db() takes the six
allowed collections once, at start, and keeps no handle to the database itself. Any other name is refused.

Copy of crm-unmapped-emails/scripts/qa/qa_mongo_guard.py: keep the two the same. The six names are also in
crm-unmapped-emails/scripts/qa/qa-mongo-create.js and cdszone2 src/database/doc_org_store.py (QA_COLLECTIONS).
"""
import os

import certifi
from pymongo import MongoClient

DB_NAME = "cts-database"
ALLOWED_COLLECTIONS = frozenset({
    "crm-doc-organizer-emails_test",
    "crm-doc-organizer-files_test",
    "crm-doc-organizer-rules_test",
    "crm-doc-organizer-system_test",
    "crm-doc-organizer-facts_test",
    "crm-doc-organizer-layouts_test",
})


class MongoGuardError(RuntimeError):
    pass


class LockedDb:
    """Stands in for a pymongo Database but holds only the allowed collections, taken once at start."""

    def __init__(self, db, client=None):
        if db.name != DB_NAME:
            raise MongoGuardError(f"database {db.name!r} is not the QA database {DB_NAME!r}")
        self.name = db.name
        self._collections = {name: db[name] for name in ALLOWED_COLLECTIONS}
        self._client = client

    def _get(self, name):
        if name not in self._collections:
            raise MongoGuardError(f"collection {name!r} is not on the QA allow list")
        return self._collections[name]

    def __getitem__(self, name):
        return self._get(name)

    def get_collection(self, name):
        return self._get(name)

    def drop_collection(self, name):
        self._get(name).drop()

    def close(self):
        if self._client is not None:
            self._client.close()

    def __getattr__(self, attr):
        raise MongoGuardError(f"LockedDb blocks db.{attr}; use db[name] with an allowed name")


def get_qa_uri() -> str:
    uri = os.getenv("QA_MONGO_URI", "").strip()
    if not uri:
        raise MongoGuardError("set QA_MONGO_URI (the QA Mongo login)")
    return uri


def open_qa_db(uri: str = "") -> LockedDb:
    client = MongoClient(uri or get_qa_uri(), tlsCAFile=certifi.where(), tz_aware=True,
                         serverSelectionTimeoutMS=10000)
    return LockedDb(client[DB_NAME], client)
