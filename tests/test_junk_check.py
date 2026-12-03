import io

from conftest import image_bytes, pdf_bytes
from doc_org_fields import DEFAULT_SETTINGS
from services.junk_file_service import check_file, get_file_info

LIMITS = DEFAULT_SETTINGS["junk"]
ACTIVE_JUNK = {"target": {"type": "kind", "value": "junk"}, "status": "active"}
BUSY_HASH = {"target": {"type": "kind", "value": "unknown"}, "status": "candidate",
             "seen": {"files": 40, "domain_count": 12}}


def info_for(data: bytes, name: str, mime: str) -> dict:
    buf = io.BytesIO(data)
    info = get_file_info(buf, name, mime)
    assert buf.tell() == 0
    return info


def test_pdf_is_never_junk_even_with_active_junk_rule():
    info = info_for(pdf_bytes(), "statement.pdf", "application/pdf")
    assert info["pages"] == 1
    assert check_file(info, ACTIVE_JUNK, LIMITS)["verdict"] == "needed"


def test_pdf_sent_as_octet_stream_is_still_a_document():
    info = info_for(pdf_bytes(), "statement.pdf", "application/octet-stream")
    assert info["mime"] == "application/pdf"
    assert check_file(info, ACTIVE_JUNK, LIMITS)["verdict"] == "needed"


def test_active_junk_hash_rule_gives_junk():
    info = info_for(image_bytes("GIF"), "image001.gif", "image/gif")
    result = check_file(info, ACTIVE_JUNK, LIMITS)
    assert result["verdict"] == "junk"
    assert result["reasons"] == ["hash_rule_active"]


def test_rule_values_compare_lower_case():
    info = info_for(image_bytes("GIF"), "image001.gif", "IMAGE/GIF")
    rule = {"target": {"value": "JUNK"}, "status": "Active"}
    assert check_file(info, rule, LIMITS)["verdict"] == "junk"


def test_candidate_junk_rule_is_not_junk():
    info = info_for(image_bytes("GIF"), "photo.gif", "image/gif")
    rule = {"target": {"value": "junk"}, "status": "candidate"}
    assert check_file(info, rule, LIMITS)["verdict"] != "junk"


def test_tracking_pixel_scores_at_least_min_and_is_unsure():
    info = info_for(image_bytes("GIF"), "image001.gif", "image/gif; charset=binary")
    assert (info["width"], info["height"]) == (1, 1)
    assert info["mime"] == "image/gif"
    result = check_file(info, BUSY_HASH, LIMITS)
    assert result["score"] >= LIMITS["score_min"]
    assert result["verdict"] == "unsure"
    assert set(result["reasons"]) == {"small_size", "small_image", "auto_name", "many_senders", "seen_often"}


def test_domain_list_counts_when_domain_count_not_set_yet():
    info = info_for(image_bytes("GIF"), "image001.gif", "image/gif")
    rule = {"seen": {"files": 40, "domains": [f"d{i}.com" for i in range(12)]}}
    assert check_file(info, rule, LIMITS)["verdict"] == "unsure"


def test_big_photo_is_needed():
    info = info_for(image_bytes("JPEG", (1200, 900)), "IMG_2231.jpg", "image/jpeg")
    assert check_file(info, None, LIMITS)["verdict"] == "needed"

