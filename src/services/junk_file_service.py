import hashlib
import io
import mimetypes
import re
from contextlib import suppress
from typing import Optional, Tuple

import certifi
from PIL import Image
from pymongo import MongoClient
from pypdf import PdfReader

from constant import APP_SETTING
from doc_org_fields import ACTIVE, DOC_MIMES, JUNK, NEEDED, UNSURE

AUTO_NAME = re.compile(
    r"^(image\d{3}|outlook-[\w-]+|logo|banner|spacer|pixel|facebook|twitter|linkedin|instagram)\.(png|gif|jpe?g)$",
    re.I)
VAGUE_MIMES = {"", "application/octet-stream", "binary/octet-stream"}
JUNK_EMAIL_TYPES = {"marketing"}


def clean_mime(mime: Optional[str], file_name: Optional[str]) -> str:
    """Lower-case MIME without parameters; guess from the name when the server sent a vague type,
    so a PDF served as octet-stream is still seen as a document."""
    value = str(mime or "").split(";")[0].strip().lower()
    if value in VAGUE_MIMES:
        value = (mimetypes.guess_type(file_name or "")[0] or value).lower()
    return value


def get_file_info(file_buf: io.BytesIO, file_name: str, mime: Optional[str], is_only_file: bool) -> dict:
    data = file_buf.getbuffer()
    info = {"name": file_name, "mime": clean_mime(mime, file_name), "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(), "pages": None, "width": None, "height": None,
            "is_only_file": bool(is_only_file), "name_is_auto": bool(AUTO_NAME.match(file_name or ""))}
    if info["mime"].startswith("image/"):
        with suppress(Exception):
            with Image.open(io.BytesIO(data)) as img:
                info["width"], info["height"] = img.size
    elif info["mime"] == "application/pdf":
        with suppress(Exception):
            info["pages"] = len(PdfReader(io.BytesIO(data)).pages)
    del data
    file_buf.seek(0)
    return info


def get_junk_score(info: dict, hash_rule: Optional[dict], limits: dict) -> Tuple[int, list]:
    score, reasons = 0, []
    if info["size"] < limits["small_size"]:
        score += 1
        reasons.append("small_size")
    if info["width"] and max(info["width"], info["height"] or 0) < limits["small_side"]:
        score += 2
        reasons.append("small_image")
    if info["name_is_auto"]:
        score += 1
        reasons.append("auto_name")
    seen = (hash_rule or {}).get("seen") or {}
    domain_count = max(int(seen.get("domain_count") or 0), len(seen.get("domains") or []))
    if domain_count >= limits["domain_min"]:
        score += 2
        reasons.append("many_senders")
    if int(seen.get("files") or 0) >= limits["seen_min"]:
        score += 1
        reasons.append("seen_often")
    return score, reasons


def check_file(info: dict, hash_rule: Optional[dict], limits: dict) -> dict:
    """junk only from an active junk hash rule; a high score is only 'unsure' and still goes to AI."""
    rule = hash_rule or {}
    target = str((rule.get("target") or {}).get("value") or "").strip().lower()
    status = str(rule.get("status") or "").strip().lower()
    if (info["mime"] in DOC_MIMES or info["is_only_file"] or rule.get("ever_kept_by_human")
            or (target == NEEDED and status == ACTIVE)):
        return {"verdict": NEEDED, "score": 0, "reasons": ["never_junk"]}
    if target == JUNK and status == ACTIVE:
        return {"verdict": JUNK, "score": 99, "reasons": ["hash_rule_active"]}
    score, reasons = get_junk_score(info, hash_rule, limits)
    return {"verdict": UNSURE if score >= limits["score_min"] else NEEDED, "score": score, "reasons": reasons}


def check_email(file_count: dict, sender_type_rule: Optional[dict]) -> dict:
    """Email is junk only when every file is junk AND an active sender-domain rule marks it as marketing."""
    total = int(file_count.get("total") or 0)
    junk = int(file_count.get("junk") or 0)
    if int(file_count.get("needed") or 0) > 0:
        return {"verdict": NEEDED, "reasons": ["has_needed_file"]}
    if int(file_count.get("unsure") or 0) > 0:
        return {"verdict": UNSURE, "reasons": ["has_unsure_file"]}
    rule_type = str(((sender_type_rule or {}).get("target") or {}).get("value") or "").strip().lower()
    if total > 0 and junk >= total and rule_type in JUNK_EMAIL_TYPES:
        return {"verdict": JUNK, "reasons": ["all_files_junk", f"rule:sender_domain:{rule_type}"]}
    reasons = ["all_files_junk"] if total > 0 and junk >= total else []
    return {"verdict": UNSURE, "reasons": reasons}


class JunkFileService:
    """
    Hash lookup on the old attachment hash collection. Used only by the v1 flow (ORGANIZER_FLOW=v1).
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
