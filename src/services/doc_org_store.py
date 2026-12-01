import copy
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import certifi
from dateutil import parser as date_parser
from pymongo import MongoClient, ReturnDocument, UpdateOne
from pymongo.errors import DuplicateKeyError

from constant import APP_SETTING
from doc_org_fields import (
    ACTIVE_STAGES, BY_HUMAN, BY_LEARNER, CANDIDATE, CHECKED, DEFAULT_SETTINGS, DISABLED, EMAILS, FAILED,
    FILES, MAX_EXAMPLE_IDS, MAX_RUN_ERRORS, NEW, RULES, RUN_KEEP_DAYS, SCHEMA_VERSION, SYSTEM, clean_id,
    make_rule_id,
)

LONG_DIGITS = re.compile(r"\d{5,}")
SECRET_WORDS = ("ssn", "social security")
EMPTY_FILE_COUNT = {"total": 0, "junk": 0, "needed": 0, "unsure": 0, "done": 0}


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value) -> Optional[datetime]:
    """Make every stored date comparable: naive dates from Mongo are UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        return as_utc(date_parser.parse(str(value)))
    except (ValueError, OverflowError):
        return None


def mask_text(text: Optional[str], max_len: int) -> str:
    """Short, masked excerpt: digit runs of 5+ become '#', text that names an SSN is dropped."""
    text = " ".join(str(text or "").split())
    if any(word in text.lower() for word in SECRET_WORDS):
        return ""
    return LONG_DIGITS.sub("#", text)[:max_len]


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


class DocOrgStore:
    """Organizer-side reads and writes on the four doc_org_* collections."""

    def __init__(self, db, prefix: str = APP_SETTING.DOC_ORG_PREFIX, client=None):
        self.client = client
        self.emails = db[f"{prefix}{EMAILS}"]
        self.files = db[f"{prefix}{FILES}"]
        self.rules = db[f"{prefix}{RULES}"]
        self.system = db[f"{prefix}{SYSTEM}"]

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
            {"_id": "settings"},
            {"$setOnInsert": {**copy.deepcopy(DEFAULT_SETTINGS), "type": "settings", "updated_at": now_utc()}},
            upsert=True)
        return self.read_settings()

    def read_settings(self) -> dict:
        """Read-only: never writes, so it is safe in --dry-run."""
        return merge_settings(self.system.find_one({"_id": "settings"}))

    def bump_rule_version(self) -> int:
        doc = self.system.find_one_and_update(
            {"_id": "settings"}, {"$inc": {"rule_version": 1}, "$set": {"updated_at": now_utc()}},
            return_document=ReturnDocument.AFTER)
        return int((doc or {}).get("rule_version") or 0)

    # ------------------ Sync (bulk, idempotent) ------------------
    def save_emails(self, rows: List[dict]) -> int:
        now = now_utc()
        ops = []
        for r in rows:
            mail_id = clean_id(r.get("mail_id"))
            if not mail_id:
                continue
            ops.append(UpdateOne(
                {"_id": mail_id},
                {"$set": {"crm": {"status": r.get("status"), "received_at": as_utc(r.get("received_at")),
                                  "synced_at": now},
                          "sender": {"email": clean_id(r.get("sender_email")),
                                     "domain": clean_id(r.get("sender_domain")),
                                     "name": (r.get("sender_name") or "")[:200]},
                          "subject": (r.get("subject") or "")[:200],
                          "body_short": mask_text(r.get("body"), 300),
                          "updated_at": now},
                 "$setOnInsert": {"schema_version": SCHEMA_VERSION, "stage": NEW, "created_at": now,
                                  "file_count": dict(EMPTY_FILE_COUNT)}},
                upsert=True))
        if not ops:
            return 0
        return self.emails.bulk_write(ops, ordered=False).upserted_count

    def save_files(self, rows: List[dict]) -> int:
        now = now_utc()
        mail_ids = {clean_id(r.get("mail_id")) for r in rows} - {None}
        senders = {e["_id"]: e.get("sender") or {}
                   for e in self.emails.find({"_id": {"$in": list(mail_ids)}}, {"sender": 1})} if mail_ids else {}
        ops, op_mail_ids = [], []
        for r in rows:
            file_id = clean_id(r.get("file_id"))
            if not file_id:
                continue
            mail_id = clean_id(r.get("mail_id"))
            set_part = {"mail_id": mail_id, "origin_type": r.get("origin_type"),
                        "crm": {"status": r.get("status"), "synced_at": now}, "updated_at": now}
            sender = senders.get(mail_id)
            if sender:
                set_part["keys"] = {"sender_email": sender.get("email"), "sender_domain": sender.get("domain")}
            ops.append(UpdateOne(
                {"_id": file_id},
                {"$set": set_part,
                 "$setOnInsert": {"schema_version": SCHEMA_VERSION, "stage": NEW, "attempts": 0,
                                  "lease_until": None, "last_error": None, "created_at": now,
                                  "file": {"name": (r.get("name") or "")[:300]}}},
                upsert=True))
            op_mail_ids.append(mail_id)
        if not ops:
            return 0
        result = self.files.bulk_write(ops, ordered=False)
        added_per_mail: Dict[str, int] = {}
        for index in (result.upserted_ids or {}):
            mail_id = op_mail_ids[index]
            if mail_id:
                added_per_mail[mail_id] = added_per_mail.get(mail_id, 0) + 1
        if added_per_mail:
            self.emails.bulk_write([UpdateOne({"_id": m}, {"$inc": {"file_count.total": n}})
                                    for m, n in added_per_mail.items()], ordered=False)
        return result.upserted_count

    # ------------------ Work queue ------------------
    def claim_next_file(self, fresh_since: datetime, lease_minutes: int = 15) -> Optional[dict]:
        """Atomically lease one file. Only files seen in the CRM queue since `fresh_since` are taken,
        so a file a human already handled in the CRM is never set back to pending."""
        now = now_utc()
        return self.files.find_one_and_update(
            {"stage": {"$in": ACTIVE_STAGES},
             "$or": [{"lease_until": None}, {"lease_until": {"$lt": now}}],
             "attempts": {"$lt": 5},
             "crm.synced_at": {"$gte": fresh_since}},
            {"$set": {"lease_until": now + timedelta(minutes=lease_minutes), "updated_at": now},
             "$inc": {"attempts": 1}},
            sort=[("stage", 1), ("lease_until", 1)],
            return_document=ReturnDocument.AFTER)

    def get_email(self, mail_id: Optional[str]) -> Optional[dict]:
        return self.emails.find_one({"_id": mail_id}) if mail_id else None

    def count_mail_files(self, mail_id: Optional[str]) -> int:
        return self.files.count_documents({"mail_id": mail_id}) if mail_id else 0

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
                                   "set_by": BY_LEARNER, "ever_kept_by_human": False, "created_at": now}}
        if sender_domain:
            update["$addToSet"] = {"seen.domains": sender_domain}
        return self.rules.find_one_and_update(
            {"_id": make_rule_id("file_hash", info["sha256"], "kind")}, update,
            upsert=True, return_document=ReturnDocument.AFTER)

    def get_active_rule(self, key_type: str, key_value: Optional[str], target_type: str) -> Optional[dict]:
        if not key_value:
            return None
        return self.rules.find_one({"_id": make_rule_id(key_type, key_value, target_type), "status": "active"})

    def save_check(self, file_id: str, info: dict, check: dict, mail_id: Optional[str], first_time: bool):
        now = now_utc()
        self.files.update_one({"_id": file_id}, {"$set": {
            "file": info, "check": {**check, "checked_at": now}, "stage": CHECKED, "updated_at": now}})
        if first_time and mail_id:
            self.emails.update_one({"_id": mail_id}, {"$inc": {f"file_count.{check['verdict']}": 1}})

    def save_email_check(self, mail_id: str, check: dict):
        now = now_utc()
        self.emails.update_one({"_id": mail_id}, {"$set": {"check": {**check, "checked_at": now}, "updated_at": now}})
        self.emails.update_one({"_id": mail_id, "stage": NEW}, {"$set": {"stage": CHECKED}})

    def set_stage(self, file_id: str, stage: str):
        self.files.update_one({"_id": file_id}, {"$set": {"stage": stage, "updated_at": now_utc()}})

    def finish_file(self, file_id: str, stage: str, crm_write: dict, mail_id: Optional[str]):
        now = now_utc()
        self.files.update_one({"_id": file_id}, {"$set": {
            "stage": stage, "crm_write": {**crm_write, "at": now}, "lease_until": None,
            "last_error": None, "updated_at": now}})
        if mail_id:
            self.emails.update_one({"_id": mail_id}, {"$inc": {"file_count.done": 1}})

    def mark_failed(self, file_id: str, error: str):
        """Keeps the lease so the file waits for it to expire before the next try."""
        self.files.update_one({"_id": file_id}, {"$set": {
            "stage": FAILED, "last_error": error[:300], "updated_at": now_utc()}})

    # ------------------ Run rows ------------------
    def start_run(self, kind: str, mode: Optional[str] = None, extra: Optional[dict] = None):
        started = now_utc()
        row = {"type": "run", "kind": kind, "started_at": started, "ended_at": None, "mode": mode,
               "counts": {}, "errors": [], "expire_at": started + timedelta(days=RUN_KEEP_DAYS),
               **(extra or {})}
        return self.system.insert_one(row).inserted_id

    def finish_run(self, run_id, counts: dict, errors: List[dict], extra: Optional[dict] = None):
        self.system.update_one({"_id": run_id}, {"$set": {
            "ended_at": now_utc(), "counts": counts, "errors": errors[:MAX_RUN_ERRORS], **(extra or {})}})

    def last_run(self, kind: str) -> Optional[dict]:
        return self.system.find_one({"type": "run", "kind": kind}, sort=[("started_at", -1)])

    def last_sync(self) -> dict:
        """Paging position saved by the last finished organizer run."""
        row = self.system.find_one({"type": "run", "kind": "organizer", "sync": {"$exists": True}},
                                   sort=[("started_at", -1)])
        return (row or {}).get("sync") or {}

    # ------------------ Learn lock ------------------
    def take_lock(self, hours: int = 3) -> bool:
        now = now_utc()
        row = self.system.find_one_and_update(
            {"_id": "settings", "$or": [{"learn.lock_until": None}, {"learn.lock_until": {"$lt": now}}]},
            {"$set": {"learn.lock_until": now + timedelta(hours=hours)}})
        return row is not None

    def free_lock(self):
        self.system.update_one({"_id": "settings"}, {"$set": {"learn.lock_until": None}})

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
