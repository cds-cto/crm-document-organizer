import hashlib
import io
import mimetypes
import re
from contextlib import suppress
from typing import Optional, Tuple

from PIL import Image
from pypdf import PdfReader

from doc_org_fields import ACTIVE, DOC_MIMES, JUNK, NEEDED, UNSURE

AUTO_NAME = re.compile(r"^(image\d{3}|outlook-[\w-]+|logo|banner|spacer|pixel|facebook|twitter|linkedin|instagram)\.(png|gif|jpe?g)$", re.I)
VAGUE_MIMES = {"", "application/octet-stream", "binary/octet-stream"}


def clean_mime(mime: Optional[str], file_name: Optional[str]) -> str:
    """Lower-case MIME without parameters; guess from the name when the server sent a vague type,
    so a PDF served as octet-stream is still seen as a document."""
    value = str(mime or "").split(";")[0].strip().lower()
    if value in VAGUE_MIMES:
        value = (mimetypes.guess_type(file_name or "")[0] or value).lower()
    return value


def get_file_info(file_buf: io.BytesIO, file_name: str, mime: Optional[str]) -> dict:
    data = file_buf.getbuffer()
    info = {
        "name": file_name,
        "mime": clean_mime(mime, file_name),
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "pages": None,
        "width": None,
        "height": None,
        "name_is_auto": bool(AUTO_NAME.match(file_name or "")),
    }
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
    if info["mime"] in DOC_MIMES:
        return {"verdict": NEEDED, "score": 0, "reasons": ["never_junk"]}
    if target == JUNK and status == ACTIVE:
        return {"verdict": JUNK, "score": 99, "reasons": ["hash_rule_active"]}
    score, reasons = get_junk_score(info, hash_rule, limits)
    return {"verdict": UNSURE if score >= limits["score_min"] else NEEDED, "score": score, "reasons": reasons}

