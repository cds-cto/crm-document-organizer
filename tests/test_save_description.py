import pytest

from fakes import FakeCDS, FakeCRM
from services.cdszone_services import CDSZone2Service
from services.crm_organizer_scheduler import DocumentProcessingFlow

SUMMARY = "Invented summary: statement from Invented Bank showing a balance of $812.40."
CDS_PAYLOAD = {
    "status": 2,
    "title": "Invented Bank_Bank Statement_10312026",
    "category_uuid": "8733b3ad-2cea-4ed9-bfe4-a85f9e68b743",
    "description": SUMMARY,
    "ProfileId": "PROF-1",
    "LiabilityId": "LIAB-1",
    "extracted_info": {"first_name": "Invented"},
}


@pytest.fixture(autouse=True)
def quiet_run(monkeypatch):
    monkeypatch.setenv("PER_DOC_SLEEP_SECS", "0")


def _save_body(crm: FakeCRM) -> dict:
    # **** The save is the last PUT for the document
    return crm.puts()[-1]["body"]


# ------------------ normalize_payload ------------------
def test_normalize_payload_carries_the_description():
    assert CDSZone2Service.normalize_payload(CDS_PAYLOAD)["description"] == SUMMARY


def test_normalize_payload_without_a_description_gives_none():
    payload = {key: value for key, value in CDS_PAYLOAD.items() if key != "description"}

    assert CDSZone2Service.normalize_payload(payload)["description"] is None


def test_normalize_payload_of_something_that_is_not_a_dict_gives_none():
    assert CDSZone2Service.normalize_payload(None)["description"] is None


def test_normalize_payload_keeps_the_other_fields():
    normalized = CDSZone2Service.normalize_payload(CDS_PAYLOAD)

    assert normalized == {
        "status": 2,
        "title": CDS_PAYLOAD["title"],
        "category_uuid": CDS_PAYLOAD["category_uuid"],
        "ProfileId": "PROF-1",
        "LiabilityId": "LIAB-1",
        "description": SUMMARY,
    }


# ------------------ save_changes ------------------
def test_save_changes_sends_the_description():
    crm = FakeCRM()

    crm.save_changes("doc-1", "PROF-1", "LIAB-1", "A title", "cat", 2, description=SUMMARY)

    assert _save_body(crm)["description"] == SUMMARY


@pytest.mark.parametrize("description", ["", None])
def test_save_changes_sends_an_empty_description_when_there_is_none(description):
    crm = FakeCRM()

    crm.save_changes("doc-1", "PROF-1", "LIAB-1", "A title", "cat", 2, description=description)

    assert _save_body(crm)["description"] == ""


def test_save_changes_without_a_description_argument_behaves_as_before():
    crm = FakeCRM()

    crm.save_changes("doc-1", "PROF-1", "LIAB-1", "A title", "cat", 2)

    assert _save_body(crm) == {
        "documentId": "doc-1",
        "profileId": "PROF-1",
        "liabilityId": "LIAB-1",
        "title": "A title",
        "category": "cat",
        "description": "",
        "status": 2,
    }


# ------------------ the 500-character limit ------------------
def test_save_changes_keeps_a_description_of_exactly_500_characters():
    crm = FakeCRM()
    description = "a" * 500

    crm.save_changes("doc-1", "PROF-1", "LIAB-1", "A title", "cat", 2, description=description)

    assert _save_body(crm)["description"] == description


@pytest.mark.parametrize("length", [501, 800, 5000])
def test_save_changes_cuts_a_longer_description_to_500_characters_ending_with_dots(length):
    crm = FakeCRM()
    description = ("Invented summary sentence. " * 200)[:length]

    crm.save_changes("doc-1", "PROF-1", "LIAB-1", "A title", "cat", 2, description=description)

    saved = _save_body(crm)["description"]
    assert len(saved) <= 500
    assert saved.endswith("...")
    assert saved[:-3] == description[: len(saved) - 3]


def test_save_changes_cuts_to_exactly_500_when_the_cut_does_not_end_in_a_space():
    crm = FakeCRM()

    crm.save_changes("doc-1", "PROF-1", "LIAB-1", "A title", "cat", 2, description="b" * 900)

    assert _save_body(crm)["description"] == "b" * 497 + "..."


def test_save_changes_drops_a_space_left_at_the_cut_before_the_dots():
    crm = FakeCRM()
    description = "a" * 496 + " " + "b" * 50

    crm.save_changes("doc-1", "PROF-1", "LIAB-1", "A title", "cat", 2, description=description)

    assert _save_body(crm)["description"] == "a" * 496 + "..."


def test_save_changes_counts_characters_not_bytes():
    crm = FakeCRM()

    crm.save_changes("doc-1", "PROF-1", "LIAB-1", "A title", "cat", 2, description="é" * 600)

    assert _save_body(crm)["description"] == "é" * 497 + "..."


def test_save_changes_only_changes_the_description_when_it_cuts():
    crm = FakeCRM()

    crm.save_changes("doc-1", "PROF-1", "LIAB-1", "A title", "cat", 2, description="x" * 900)

    body = _save_body(crm)
    assert {key: value for key, value in body.items() if key != "description"} == {
        "documentId": "doc-1",
        "profileId": "PROF-1",
        "liabilityId": "LIAB-1",
        "title": "A title",
        "category": "cat",
        "status": 2,
    }


def test_process_document_saves_a_long_summary_within_the_limit():
    crm = FakeCRM()
    long_summary = "Invented long summary. " * 60

    result = DocumentProcessingFlow(crm, FakeCDS(200, {**CDS_PAYLOAD, "description": long_summary})).process_document("doc-1")

    assert result["saved"] is True
    saved = _save_body(crm)["description"]
    assert len(saved) <= 500 and saved.endswith("...")
    assert saved.startswith("Invented long summary. Invented long summary.")


# ------------------ process_document ------------------
def test_process_document_save_request_carries_the_summary():
    crm = FakeCRM()
    flow = DocumentProcessingFlow(crm, FakeCDS(200, CDS_PAYLOAD))

    result = flow.process_document("doc-1")

    assert result["saved"] is True
    assert _save_body(crm) == {
        "documentId": "doc-1",
        "profileId": "PROF-1",
        "liabilityId": "LIAB-1",
        "title": CDS_PAYLOAD["title"],
        "category": CDS_PAYLOAD["category_uuid"],
        "description": SUMMARY,
        "status": 2,
    }


def test_process_document_without_a_summary_saves_an_empty_description():
    payload = {key: value for key, value in CDS_PAYLOAD.items() if key != "description"}
    crm = FakeCRM()

    result = DocumentProcessingFlow(crm, FakeCDS(200, payload)).process_document("doc-1")

    assert result["saved"] is True
    assert _save_body(crm)["description"] == ""


def test_process_document_with_a_null_summary_saves_an_empty_description():
    crm = FakeCRM()

    DocumentProcessingFlow(crm, FakeCDS(200, {**CDS_PAYLOAD, "description": None})).process_document("doc-1")

    assert _save_body(crm)["description"] == ""


# ------------------ the rest of the flow is unchanged ------------------
def test_process_all_unmapped_saves_with_the_summary_and_does_not_clear_pending():
    crm = FakeCRM(documents=[{"documentId": "doc-1"}])

    DocumentProcessingFlow(crm, FakeCDS(200, CDS_PAYLOAD)).process_all_unmapped()

    statuses = [call["body"]["status"] for call in crm.puts()]
    assert statuses == [1, 2]  # pending, then the save
    assert crm.puts()[-1]["body"]["description"] == SUMMARY


def test_process_all_unmapped_puts_the_document_back_in_the_queue_when_zone_2_fails():
    crm = FakeCRM(documents=[{"documentId": "doc-1"}])

    results = DocumentProcessingFlow(crm, FakeCDS(503, {"detail": "try again"})).process_all_unmapped()

    puts = crm.puts()
    assert [put["body"]["status"] for put in puts] == [1, 0]  # pending, then back to status 0
    assert puts[-1]["body"]["title"] == "Pending File"
    assert results[0]["saved"] is False
