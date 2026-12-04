import io
import os

from PIL import Image

from conftest import image_bytes, pdf_bytes
from doc_org_fields import DEFAULT_SETTINGS
from services.junk_file_service import check_file, get_file_info

LIMITS = DEFAULT_SETTINGS["junk"]
READ_TYPES = DEFAULT_SETTINGS["read_types"]
ACTIVE_JUNK = {"target": {"type": "kind", "value": "junk"}, "status": "active", "set_by": "human"}
BUSY_HASH = {"target": {"type": "kind", "value": "unknown"}, "status": "candidate",
             "seen": {"files": 40, "domain_count": 12}}


def photo_bytes(size) -> bytes:
    """Random pixels do not compress, so the file is as big as a real photo of that size."""
    buf = io.BytesIO()
    Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3)).save(buf, format="PNG")
    return buf.getvalue()


def info_for(data: bytes, name: str, mime: str) -> dict:
    buf = io.BytesIO(data)
    info = get_file_info(buf, name, mime)
    assert buf.tell() == 0
    return info


def test_pdf_is_never_junk_even_with_active_junk_rule():
    info = info_for(pdf_bytes(), "statement.pdf", "application/pdf")
    assert info["pages"] == 1
    assert check_file(info, ACTIVE_JUNK, LIMITS, READ_TYPES)["verdict"] == "needed"


def test_pdf_sent_as_octet_stream_is_still_a_document():
    info = info_for(pdf_bytes(), "statement.pdf", "application/octet-stream")
    assert info["mime"] == "application/pdf"
    assert check_file(info, ACTIVE_JUNK, LIMITS, READ_TYPES)["verdict"] == "needed"


def test_hash_rule_a_person_made_gives_junk():
    info = info_for(photo_bytes((400, 300)), "scan.png", "image/png")
    result = check_file(info, ACTIVE_JUNK, LIMITS, READ_TYPES)
    assert result["verdict"] == "junk"
    assert result["reasons"] == ["hash_rule_human"]


def test_rule_values_compare_lower_case():
    info = info_for(photo_bytes((400, 300)), "scan.png", "IMAGE/PNG")
    rule = {"target": {"value": "JUNK"}, "status": "Active", "set_by": "Human"}
    assert check_file(info, rule, LIMITS, READ_TYPES)["verdict"] == "junk"


def test_active_junk_rule_the_learner_made_is_not_junk():
    info = info_for(photo_bytes((400, 300)), "scan.png", "image/png")
    for set_by in ("learner", "migration", None):
        rule = {"target": {"value": "junk"}, "status": "active", "set_by": set_by}
        assert check_file(info, rule, LIMITS, READ_TYPES)["verdict"] == "needed"


LEARNED_JUNK = {"target": {"value": "junk"}, "status": "active", "set_by": "learner"}
def test_learned_junk_rule_counts_for_a_type_the_ai_cannot_read():
    info = info_for(b"BEGIN:VCALENDAR" * 4000, "invite.ics", "text/calendar")
    result = check_file(info, LEARNED_JUNK, LIMITS, READ_TYPES)
    assert result["verdict"] == "junk" and result["reasons"] == ["hash_rule_learned"]


def test_learned_junk_rule_never_makes_a_read_type_junk():
    info = info_for(photo_bytes((400, 300)), "scan.PNG", "image/png")
    assert check_file(info, LEARNED_JUNK, LIMITS, READ_TYPES)["verdict"] == "needed"


def test_learned_junk_rule_never_makes_a_document_type_junk():
    info = info_for(b"PK" * 40000, "letter.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    assert check_file(info, LEARNED_JUNK, LIMITS, READ_TYPES)["verdict"] == "needed"


def test_candidate_junk_rule_is_not_junk():
    info = info_for(photo_bytes((400, 300)), "scan.png", "image/png")
    rule = {"target": {"value": "junk"}, "status": "candidate", "set_by": "human"}
    assert check_file(info, rule, LIMITS, READ_TYPES)["verdict"] == "needed"


def test_tracking_pixel_is_junk_without_any_rule():
    info = info_for(image_bytes("GIF"), "pixel.gif", "image/gif; charset=binary")
    assert (info["width"], info["height"]) == (1, 1) and info["mime"] == "image/gif"
    result = check_file(info, None, LIMITS, READ_TYPES)
    assert result["verdict"] == "junk"
    assert {"small_size", "small_image"} <= set(result["reasons"])


def test_small_logo_is_junk_without_any_rule():
    info = info_for(image_bytes("PNG", (150, 60)), "company-logo.png", "image/png")
    assert info["size"] < LIMITS["small_size"]
    assert check_file(info, None, LIMITS, READ_TYPES)["verdict"] == "junk"


def test_big_phone_photo_is_needed():
    info = info_for(photo_bytes((1100, 900)), "IMG_2231.png", "image/png")
    assert info["size"] > 2_500_000
    assert check_file(info, None, LIMITS, READ_TYPES)["verdict"] == "needed"


def test_small_but_real_photo_over_size_limit_is_needed():
    info = info_for(photo_bytes((180, 180)), "id_front.png", "image/png")
    assert info["size"] >= LIMITS["small_size"]
    assert check_file(info, None, LIMITS, READ_TYPES)["verdict"] == "needed"


def test_side_at_the_limit_is_not_small():
    info = info_for(image_bytes("PNG", (LIMITS["small_side"], 10)), "strip.png", "image/png")
    assert check_file(info, None, LIMITS, READ_TYPES)["verdict"] == "needed"


def test_small_pdf_is_never_junk():
    info = info_for(pdf_bytes(), "note.pdf", "application/pdf")
    assert info["size"] < LIMITS["small_size"]
    assert check_file(info, None, LIMITS, READ_TYPES)["verdict"] == "needed"


def test_image_the_check_cannot_open_is_not_junk():
    info = info_for(b"not really an image", "logo.png", "image/png")
    assert info["width"] is None
    assert check_file(info, None, LIMITS, READ_TYPES)["verdict"] == "needed"


def test_high_score_that_is_not_a_small_image_is_unsure():
    info = info_for(photo_bytes((180, 180)), "image001.png", "image/png")
    busy = {"seen": {"files": 40, "domains": [f"d{i}.com" for i in range(12)]}}
    result = check_file(info, busy, LIMITS, READ_TYPES)
    assert result["verdict"] == "unsure"
    assert set(result["reasons"]) == {"small_image", "auto_name", "many_senders", "seen_often"}
