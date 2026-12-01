import hashlib
import io
from typing import Optional

import certifi
from pymongo import MongoClient

from constant import APP_SETTING


class JunkFileService:
    """
    Looks up file hashes in the attachment hash collection.
    A file is junk only when its hash is marked kind=junk and status=active.
    """
    def __init__(self, mongo_uri: str):
        self.client = MongoClient(mongo_uri, tlsCAFile=certifi.where(), serverSelectionTimeoutMS=10000)
        db = self.client.get_database(APP_SETTING.MONGO_DB)
        self.collection = db.get_collection(APP_SETTING.JUNK_HASH_COLLECTION)

    @staticmethod
    def get_file_hash(file_buf: io.BytesIO) -> str:
        file_hash = hashlib.sha256(file_buf.getbuffer()).hexdigest()
        file_buf.seek(0)
        return file_hash

    def is_junk(self, file_hash: str) -> bool:
        row: Optional[dict] = self.collection.find_one({"_id": file_hash}, {"kind": 1, "status": 1})
        if not row:
            return False
        kind = str(row.get("kind") or "").strip().lower()
        status = str(row.get("status") or "").strip().lower()
        return kind == "junk" and status == "active"

    def close(self):
        self.client.close()
