import hashlib
import io
import mimetypes
import re
from contextlib import suppress
from typing import Iterable, Optional, Tuple

from PIL import Image
from pypdf import PdfReader

from doc_org_fields import ACTIVE, BY_HUMAN, DOC_MIMES, JUNK, NEEDED, UNSURE

AUTO_NAME = re.compile(r"^(image\d{3}|outlook-[\w-]+|logo|banner|spacer|pixel|facebook|twitter|linkedin|instagram)\.(png|gif|jpe?g)$", re.I)
VAGUE_MIMES = {"", "application/octet-stream", "binary/octet-stream"}


def get_file_type(file_name: Optional[str]) -> str:
    name = str(file_name or "")
    return name.rsplit(".", 1)[-1].strip().lower() if "." in name else ""


def is_read_type(file_name: Optional[str], read_types: Iterable[str]) -> bool:
    """The file name extension is in settings.read_types: a type the AI can read (pdf, images)."""
    return get_file_type(file_name) in {get_file_type(f".{t}") for t in read_types or ()}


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


def is_small_image(info: dict, limits: dict) -> bool:
    """Logos, tracking pixels and icons: the longest side is under small_side and the file is under small_size.
    Both must hold, so a small but real photo (big file) or a tiny screenshot of text (big side) is kept."""
    if not info["width"]:
        return False
    return max(info["width"], info["height"] or 0) < limits["small_side"] and info["size"] < limits["small_size"]


def check_file(info: dict, hash_rule: Optional[dict], limits: dict, read_types: Iterable[str]) -> dict:
    """Document types are never junk. Junk, with no AI call: a small image (is_small_image), a hash rule a
    person made active junk, or an active junk rule the learn job made from Retention when this file's type
    is not in read_types (a type the AI cannot read). A learned rule never makes a pdf or image junk.
    Otherwise a high score is 'unsure' (status 3, no AI call), the rest 'needed'."""
    if info["mime"] in DOC_MIMES:
        return {"verdict": NEEDED, "score": 0, "reasons": ["never_junk"]}
    rule = hash_rule or {}
    target = str((rule.get("target") or {}).get("value") or "").strip().lower()
    status = str(rule.get("status") or "").strip().lower()
    set_by = str(rule.get("set_by") or "").strip().lower()
    if target == JUNK and status == ACTIVE:
        if set_by == BY_HUMAN:
            return {"verdict": JUNK, "score": 99, "reasons": ["hash_rule_human"]}
        if not is_read_type(info["name"], read_types):
            return {"verdict": JUNK, "score": 99, "reasons": ["hash_rule_learned"]}
    score, reasons = get_junk_score(info, hash_rule, limits)
    if is_small_image(info, limits):
        return {"verdict": JUNK, "score": score, "reasons": reasons}
    return {"verdict": UNSURE if score >= limits["score_min"] else NEEDED, "score": score, "reasons": reasons}
