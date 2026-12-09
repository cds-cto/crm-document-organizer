import copy
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional

import certifi
from pymongo import MongoClient, ReturnDocument, UpdateOne
from pymongo.errors import DuplicateKeyError

from constant import APP_SETTING
from doc_org_fields import (
    ACTIVE_STAGES, BY_HUMAN, BY_LEARNER, CANDIDATE, CHECKED, DEFAULT_SETTINGS, DISABLED, EMAILS, FAILED,
    FILES, JUNK_REMOVED, MAX_EXAMPLE_IDS, NEEDS_REVIEW, NEW, RULES,
    SAVED, SCHEMA_VERSION, SETTINGS_ID, SYSTEM, clean_id, make_rule_id,
)

FILE_DONE_STAGES = {JUNK_REMOVED, SAVED, NEEDS_REVIEW}
MAX_ATTEMPTS = 5


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def merge_settings(saved: Optional[dict]) -> dict:
    out = copy.deepcopy(DEFAULT_SETTINGS)
    for key, value in (saved or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = {**out[key], **value}
        else:
            out[key] = value
    return out


def pick_sample(info: dict) -> dict:
    return {k: info.get(k) for k in ("name", "mime", "size", "width", "height")}


def get_write_key(shadow: bool) -> str:
    return "crm_shadow" if shadow else "crm_write"


class DocOrgStore:
    """Organizer-side reads and writes on the files, rules and system collections; reads only on emails."""

    def __init__(self, db, prefix: str = APP_SETTING.DOC_ORG_PREFIX, client=None, suffix: str = APP_SETTING.DOC_ORG_SUFFIX):
        self.client = client
        self.files = db[f"{prefix}{FILES}{suffix}"]
        self.emails = db[f"{prefix}{EMAILS}{suffix}"]
        self.rules = db[f"{prefix}{RULES}{suffix}"]
        self.system = db[f"{prefix}{SYSTEM}{suffix}"]

    @classmethod
    def from_uri(cls, mongo_uri: str) -> "DocOrgStore":
        client = MongoClient(mongo_uri, tlsCAFile=certifi.where(), tz_aware=True,
                             serverSelectionTimeoutMS=10000)
        return cls(client.get_database(APP_SETTING.MONGO_DB), client=client)

    def close(self):
        if self.client is not None:
            self.client.close()

    # ------------------ Settings ------------------
    def get_settings(self) -> dict:
        """Create the settings doc with defaults when missing, then return it merged with defaults."""
        self.system.update_one(
            {"_id": SETTINGS_ID},
            {"$setOnInsert": {**copy.deepcopy(DEFAULT_SETTINGS), "type": SETTINGS_ID, "updated_at": now_utc()}},
            upsert=True)
        return self.read_settings()

    def read_settings(self) -> dict:
        """Read-only: never writes, so it is safe with DRY_RUN=1."""
        return merge_settings(self.system.find_one({"_id": SETTINGS_ID}))

    def bump_rule_version(self) -> int:
        doc = self.system.find_one_and_update(
            {"_id": SETTINGS_ID}, {"$inc": {"rule_version": 1}, "$set": {"updated_at": now_utc()}},
            return_document=ReturnDocument.AFTER)
        return int((doc or {}).get("rule_version") or 0)

    # ------------------ Sync (bulk, idempotent) ------------------
    def save_files(self, rows: List[dict]) -> int:
        now = now_utc()
        ops = []
        for r in rows:
            file_id = clean_id(r.get("file_id"))
            if not file_id:
                continue
            set_part = {"mail_id": clean_id(r.get("mail_id")), "origin_type": r.get("origin_type"),
                        "crm": {"status": r.get("status"), "synced_at": now,
                                "title": (r.get("title") or "")[:300] or None,
                                "profile_id": clean_id(r.get("profile_id")),
                                "liability_id": clean_id(r.get("liability_id"))},
                        "updated_at": now}
            ops.append(UpdateOne(
                {"_id": file_id},
                {"$set": set_part,
                 "$setOnInsert": {"schema_version": SCHEMA_VERSION, "stage": NEW, "attempts": 0,
                                  "last_error": None, "created_at": now,
                                  "file": {"name": (r.get("name") or "")[:300]}}},
                upsert=True))
        if not ops:
            return 0
        return self.files.bulk_write(ops, ordered=False).upserted_count

    def find_done_files(self, file_ids: List[Optional[str]]) -> List[dict]:
        """Files from this sync page that a past run already finished, so no worker takes them again."""
        ids = [i for i in {clean_id(f) for f in file_ids} if i]
        if not ids:
            return []
        return list(self.files.find({"_id": {"$in": ids}, "stage": {"$in": list(FILE_DONE_STAGES)}},
                                    {"stage": 1, "mail_id": 1}))

    def count_open_files(self, file_ids: List[Optional[str]]) -> int:
        """Files from this sync page that still need work (not finished, tries left)."""
        ids = [i for i in {clean_id(f) for f in file_ids} if i]
        if not ids:
            return 0
        return self.files.count_documents({"_id": {"$in": ids}, "stage": {"$in": ACTIVE_STAGES},
                                           "attempts": {"$lt": MAX_ATTEMPTS}})

    # ------------------ Run lock ------------------
    def take_lock(self, name: str, minutes: float, owner: str) -> bool:
        """A lease in the system collection, so two runs of the same job never overlap. True when this run
        holds it now. A lease whose `until` has passed (a run that died) is taken over."""
        now = now_utc()
        lease = {"type": "lock", "owner": owner, "taken_at": now, "until": now + timedelta(minutes=minutes)}
        if self.system.update_one({"_id": name, "until": {"$lt": now}}, {"$set": lease}).matched_count:
            return True
        try:
            self.system.insert_one({"_id": name, **lease})
        except DuplicateKeyError:
            return False
        return True

    def release_lock(self, name: str, owner: str):
        """Only the run that holds the lease removes it."""
        self.system.delete_one({"_id": name, "owner": owner})

    # ------------------ Work queue ------------------
    def find_files_to_do(self, fresh_since: datetime) -> List[dict]:
        """Files not finished yet. Only files seen in the CRM queue since `fresh_since` are taken,
        so a file a human already handled in the CRM is never set back to pending.
        No lock in Mongo: the run splits this list between its workers in code."""
        return list(self.files.find(
            {"stage": {"$in": ACTIVE_STAGES},
             "attempts": {"$lt": MAX_ATTEMPTS},
             "crm.synced_at": {"$gte": fresh_since}},
            sort=[("stage", 1), ("created_at", 1)]))

    def find_merged_mails(self, mail_ids: List[Optional[str]]) -> set:
        """Mails whose files crm-unmapped-emails is done with (`merged_or_split: true`): junk check, grouping, merge and split."""
        ids = [i for i in {clean_id(m) for m in mail_ids} if i]
        if not ids:
            return set()
        return {r["_id"] for r in self.emails.find({"_id": {"$in": ids}, "merged_or_split": True}, {"_id": 1})}

    def add_attempt(self, file_id: str):
        self.files.update_one({"_id": file_id}, {"$inc": {"attempts": 1}, "$set": {"updated_at": now_utc()}})

    def get_hash_rule(self, sha256: str) -> Optional[dict]:
        return self.rules.find_one({"_id": make_rule_id("file_hash", sha256, "kind")})

    def count_hash(self, info: dict, sender_domain: Optional[str], file_id: str) -> dict:
        """Read the file_hash rule and bump its counters in one round trip."""
        now = now_utc()
        update = {"$inc": {"seen.files": 1},
                  "$set": {"updated_at": now, "seen.sample": pick_sample(info)},
                  "$push": {"seen.example_file_ids": {"$each": [file_id], "$slice": -MAX_EXAMPLE_IDS}},
                  "$setOnInsert": {"key_type": "file_hash", "key_value": info["sha256"],
                                   "target": {"type": "kind", "value": "unknown"}, "status": CANDIDATE,
                                   "set_by": BY_LEARNER, "created_at": now}}
        if sender_domain:
            update["$addToSet"] = {"seen.domains": sender_domain}
        return self.rules.find_one_and_update(
            {"_id": make_rule_id("file_hash", info["sha256"], "kind")}, update,
            upsert=True, return_document=ReturnDocument.AFTER)

    def get_active_rule(self, key_type: str, key_value: Optional[str], target_type: str) -> Optional[dict]:
        if not key_value:
            return None
        return self.rules.find_one({"_id": make_rule_id(key_type, key_value, target_type), "status": "active"})

    def save_check(self, file_id: str, info: dict, check: dict):
        now = now_utc()
        self.files.update_one({"_id": file_id}, {"$set": {
            "file": info, "check": {**check, "checked_at": now}, "stage": CHECKED, "updated_at": now}})

    def get_ai_note(self, file_id: str) -> dict:
        """ai.description_short and ai.match_by that cdszone2 wrote on the file during classify_file."""
        row = self.files.find_one({"_id": file_id}, {"ai.description_short": 1, "ai.match_by": 1}) or {}
        return row.get("ai") or {}

    def set_stage(self, file_id: str, stage: str):
        self.files.update_one({"_id": file_id}, {"$set": {"stage": stage, "updated_at": now_utc()}})

    def finish_file(self, file_id: str, stage: str, crm_write: dict, shadow: bool = False):
        """shadow: nothing was sent to the CRM, so the write goes to crm_shadow and crm_write (what the
        learn job compares with) stays untouched."""
        now = now_utc()
        self.files.update_one({"_id": file_id}, {"$set": {
            "stage": stage, get_write_key(shadow): {**crm_write, "at": now},
            "last_error": None, "updated_at": now}})

    def save_crm_write(self, file_id: str, crm_write: dict, shadow: bool = False):
        """What the organizer last wrote (or, in shadow mode, would have written) to the CRM row,
        without changing the stage."""
        now = now_utc()
        self.files.update_one({"_id": file_id}, {"$set": {get_write_key(shadow): {**crm_write, "at": now}, "updated_at": now}})

    def reopen_shadow_files(self, file_ids: List[Optional[str]]) -> int:
        """Live mode: files a shadow run finished never had their CRM row written, so the row is still in
        the queue. They go back to the to-do list once (the AI is asked again) instead of being skipped."""
        ids = [i for i in {clean_id(f) for f in file_ids} if i]
        if not ids:
            return 0
        return self.files.update_many(
            {"_id": {"$in": ids}, "crm_shadow": {"$exists": True}, "crm_write": {"$exists": False}},
            {"$set": {"stage": NEW, "attempts": 0, "last_error": None, "updated_at": now_utc()}}).modified_count

    def mark_failed(self, file_id: str, error: str, give_up: bool = False):
        """give_up: the file can never work (cdszone2 422), so attempts jumps to MAX_ATTEMPTS and no run takes it again."""
        update = {"stage": FAILED, "last_error": error[:300], "updated_at": now_utc()}
        if give_up:
            update["attempts"] = MAX_ATTEMPTS
        self.files.update_one({"_id": file_id}, {"$set": update})

    # ------------------ Rule writes (learn job) ------------------
    def upsert_rule(self, rule_id: str, key_type: str, key_value: str, target_type: str, target_value: Any,
                    status: str, stats: dict, version: int, extra: Optional[dict] = None) -> bool:
        """Never touches a rule a human set: the filter skips it, and the insert then hits the same _id."""
        now = now_utc()
        try:
            result = self.rules.update_one(
                {"_id": rule_id, "set_by": {"$ne": BY_HUMAN}},
                {"$set": {"key_type": key_type, "key_value": key_value,
                          "target": {"type": target_type, "value": target_value}, "status": status,
                          "set_by": BY_LEARNER, "set_at": now, "stats": stats, "version": version,
                          "updated_at": now, **(extra or {})},
                 "$setOnInsert": {"created_at": now}},
                upsert=True)
        except DuplicateKeyError:
            return False
        return bool(result.matched_count or result.upserted_id)

    def disable_rule(self, rule_id: str, stats: dict, version: int) -> bool:
        now = now_utc()
        result = self.rules.update_one(
            {"_id": rule_id, "set_by": {"$ne": BY_HUMAN}, "status": {"$ne": DISABLED}},
            {"$set": {"status": DISABLED, "set_by": BY_LEARNER, "set_at": now, "stats": stats,
                      "version": version, "updated_at": now}})
        return result.modified_count > 0
