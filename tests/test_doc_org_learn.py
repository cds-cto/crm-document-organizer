import json
import os
from datetime import timedelta

import pytest

from doc_org_fields import DEFAULT_SETTINGS
from learn_job import run_golden_check, run_learn
from main import main
from services.doc_org_store import now_utc

SHA = "f" * 64


class FakeCrm:
    """state: {doc_id: search row} with CRM field names; removed: doc ids with status 6 (Retention).
    Both are found by every date column. late_state / late_removed were created before the window,
    so only the action date column (transferredAt / retentionAt) finds them."""

    def __init__(self, state=None, removed=(), broken=False, late_state=None, late_removed=()):
        self.state = state or {}
        self.removed = list(removed)
        self.late_state = late_state or {}
        self.late_removed = list(late_removed)
        self.broken = broken
        self.asked = []
        self.columns = []
        self.windows = []
        self.limits = []

    def search_documents_by_status(self, status, start_at, end_at, limit, date_column="createdAt"):
        self.asked.append(status)
        self.columns.append((status, date_column))
        self.limits.append(limit)
        self.windows.append((start_at, end_at))
        if self.broken:
            raise RuntimeError("ssicrm down")
        late = date_column != "createdAt"
        if status == 4:
            state = {**self.state, **(self.late_state if late else {})}
            return [{"documentId": doc_id.upper(), **row} for doc_id, row in state.items()]
        removed = self.removed + (self.late_removed if late else [])
        return [{"documentId": doc_id.upper(), "status": 6} for doc_id in removed]


class FakeCds:
    def __init__(self, answers=None, learn_answers=None):
        self.answers = answers or {}
        self.learn_answers = list(learn_answers or [(200, {"more": False})])
        self.learn_calls = 0

    def learn_run(self):
        self.learn_calls += 1
        return self.learn_answers[min(self.learn_calls, len(self.learn_answers)) - 1]

    def golden_guess(self, file_id):
        return 200, {"category_uuid": self.answers[file_id], "prompt_version": "cat-v2", "rule_version": 3}


def add_file(store, file_id, sender="a@law.com", ai_profile=None, ai_category="c1", sha=None, mime="application/pdf", verdict="needed", action="saved"):
    store.files.insert_one(
        {
            "_id": file_id,
            "mail_id": "m1",
            "stage": "saved" if action == "saved" else "needs_review",
            "keys": {"sender_email": sender, "sender_domain": sender.split("@")[1]},
            "file": {"name": f"{file_id}.pdf", "mime": mime, "sha256": sha or file_id},
            "check": {"verdict": verdict},
            "crm_write": {"action": action, "ok": True},
            "ai": {"profile_id": ai_profile, "liability_id": "l1", "category_uuid": ai_category, "done_at": now_utc() - timedelta(days=1)},
        }
    )


def crm_row(profile, category="c1"):
    return {"profileId": profile, "liabilityId": "l1", "category": category, "status": 4}


def hash_rule(store, rule_id, file_ids, **fields):
    row = {
        "_id": rule_id,
        "key_type": "file_hash",
        "key_value": rule_id.split(":")[1],
        "status": "candidate",
        "set_by": "learner",
        "target": {"type": "kind", "value": "unknown"},
        "seen": {"files": 1, "example_file_ids": list(file_ids)},
        **fields,
    }
    store.rules.insert_one(row)
    return row


def run(store, crm=None, cds=None, *flags):
    store.get_settings()
    job = run_golden_check if "--golden" in flags else run_learn
    return job(store, crm or FakeCrm(), cds, dry_run="--dry-run" in flags)


def last_event(capsys) -> dict:
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def snapshot(store):
    return {name: sorted(getattr(store, name).find(), key=lambda d: str(d["_id"])) for name in ("files", "rules", "system")}


@pytest.fixture
def three_rights(store):
    state = {}
    for n in range(3):
        add_file(store, f"f{n}", ai_profile="wrong-p")
        state[f"f{n}"] = crm_row("P1")
    return FakeCrm(state)


def test_three_strong_rights_make_a_domain_rule_but_never_a_profile_rule(store, three_rights, capsys):
    assert run(store, three_rights) == 0
    assert store.rules.find_one({"_id": "sender_email:a@law.com:profile"}) is None
    assert store.rules.count_documents({"key_type": "file_hash"}) == 0
    domain_rule = store.rules.find_one({"_id": "sender_domain:law.com:category"})
    assert domain_rule["status"] == "active" and domain_rule["target"]["value"] == "c1"
    assert domain_rule["set_by"] == "learner"
    assert domain_rule["stats"]["right"] == 3
    assert 0 < domain_rule["version"] <= store.read_settings()["rule_version"]

    f0 = store.files.find_one({"_id": "f0"})
    assert f0["truth"]["strength"] == "strong" and f0["truth"]["verdict"] == "wrong_profile"
    assert f0["truth"]["source"] == "crm_transferred"
    assert f0["memory"] == {"label": {"category_uuid": "c1"}, "strength": "strong"}
    event = last_event(capsys)
    assert event["counts"]["truth_added"] == 3 and event["counts"]["rules_promoted"] >= 1
    assert three_rights.columns == [(4, "transferredAt"), (6, "createdAt"), (6, "retentionAt")]
    start_at, end_at = three_rights.windows[0]
    assert timedelta(days=3) - timedelta(minutes=1) < end_at - start_at <= timedelta(days=3)


def test_human_rule_is_never_changed(store, three_rights):
    human = {"_id": "sender_email:a@law.com:profile", "key_type": "sender_email", "key_value": "a@law.com", "status": "disabled", "set_by": "human", "target": {"type": "profile", "value": "p9"}}
    store.rules.insert_one(dict(human))
    run(store, three_rights)
    assert store.rules.find_one({"_id": human["_id"]}) == human


def test_human_rule_wins_a_race_with_the_learner(store):
    """A human writes the rule after the learner read it: the guarded upsert must not overwrite it."""
    human = {"_id": "sender_email:b@law.com:profile", "set_by": "human", "status": "disabled", "target": {"type": "profile", "value": "p9"}}
    store.rules.insert_one(dict(human))
    ok = store.upsert_rule(human["_id"], "sender_email", "b@law.com", "profile", "p1", "active", {}, 1)
    assert ok is False
    assert store.rules.find_one({"_id": human["_id"]}) == human


def busy_hash(store, sha, files=40):
    return hash_rule(store, f"file_hash:{sha}:kind", [], seen={"files": files})


def test_hash_seen_often_and_never_kept_becomes_junk_candidate_only(store, capsys):
    busy_hash(store, "a" * 64)
    for n in range(3):
        store.files.insert_one({"_id": f"g{n}", "file": {"sha256": "a" * 64, "mime": "image/png"}, "check": {"verdict": "needed"}})
    run(store)
    rule = store.rules.find_one({"_id": f"file_hash:{'a' * 64}:kind"})
    assert rule["target"]["value"] == "junk" and rule["status"] == "candidate" and rule["set_by"] == "learner"
    assert last_event(capsys)["counts"]["hash_junk_candidates"] == 1


def test_hash_a_person_kept_for_a_client_is_not_a_junk_candidate(store):
    busy_hash(store, "b" * 64)
    store.files.insert_one({"_id": "kept", "file": {"sha256": "b" * 64}, "truth": {"profile_id": "p1"}})
    store.files.insert_one({"_id": "other", "file": {"sha256": "b" * 64}})
    run(store)
    assert store.rules.find_one({"_id": f"file_hash:{'b' * 64}:kind"})["target"]["value"] == "unknown"


def test_hash_seen_fewer_times_than_seen_min_is_left_alone(store):
    rule = busy_hash(store, "c" * 64, files=29)
    run(store)
    assert store.rules.find_one({"_id": rule["_id"]}) == rule


def test_human_hash_rule_is_never_made_a_candidate(store):
    rule = busy_hash(store, "d" * 64)
    store.rules.update_one({"_id": rule["_id"]}, {"$set": {"set_by": "human"}})
    run(store)
    assert store.rules.find_one({"_id": rule["_id"]})["set_by"] == "human"
    assert store.rules.find_one({"_id": rule["_id"]})["target"]["value"] == "unknown"


def test_same_answer_is_weak_only_when_the_organizer_saved_it(store, capsys):
    add_file(store, "auto", ai_profile="p1")  # organizer saved, human left it
    add_file(store, "review", ai_profile="p1", action="none")  # human transferred the AI guess
    crm = FakeCrm({"auto": crm_row("P1"), "review": crm_row("P1"), "not-ours": crm_row("P2")})
    run(store, crm)
    auto = store.files.find_one({"_id": "auto"})
    assert auto["truth"]["strength"] == "weak" and auto["truth"]["verdict"] == "right"
    review = store.files.find_one({"_id": "review"})
    assert review["truth"]["strength"] == "strong" and review["truth"]["verdict"] == "right"
    assert store.files.find_one({"_id": "not-ours"}) is None
    assert last_event(capsys)["counts"]["transferred_seen"] == 3


def test_search_row_without_profile_or_category_is_skipped(store, capsys):
    add_file(store, "f1", ai_profile="p1")
    assert run(store, FakeCrm({"f1": {"status": 4}})) == 0
    assert "truth" not in store.files.find_one({"_id": "f1"})
    assert last_event(capsys)["counts"]["truth_skipped_empty"] == 1


def add_removed(store, file_id, name, mime, sha):
    add_file(store, file_id, mime=mime, sha=sha, action="none")
    store.files.update_one({"_id": file_id}, {"$set": {"file.name": name}})
    return hash_rule(store, f"file_hash:{sha}:kind", [file_id])


def test_retained_file_the_ai_cannot_read_makes_its_hash_active_junk(store, capsys):
    rule = add_removed(store, "r1", "invite.ICS", "text/calendar", "a" * 64)
    assert run(store, FakeCrm(removed=["R1"])) == 0
    saved = store.rules.find_one({"_id": rule["_id"]})
    assert saved["status"] == "active" and saved["target"] == {"type": "kind", "value": "junk"}
    assert saved["set_by"] == "learner" and saved["version"] > 0
    counts = last_event(capsys)["counts"]
    assert counts["removed_seen"] == 1 and counts["hash_junk_from_removed"] == 1 and counts["removed_read_type"] == 0


def test_file_the_organizer_retained_itself_is_not_learned_as_a_persons_choice(store, capsys):
    rule = add_removed(store, "r1", "invite.ics", "text/calendar", "9" * 64)
    store.files.update_one({"_id": "r1"}, {"$set": {"crm_write.action": "retained"}})
    assert run(store, FakeCrm(removed=["r1"])) == 0
    assert store.rules.find_one({"_id": rule["_id"]})["status"] == "candidate"
    counts = last_event(capsys)["counts"]
    assert counts["removed_by_organizer"] == 1 and counts["hash_junk_from_removed"] == 0


def test_second_learn_run_does_nothing_while_the_lock_is_held(store, three_rights, capsys):
    assert store.take_lock("learn_lock", 60, "other-run")
    assert run_learn(store, three_rights, None) == 0
    assert last_event(capsys) == {"event": "learn_skipped", "reason": "another_run_holds_the_lock"}
    assert store.system.find_one({"_id": "learn_lock"})["owner"] == "other-run"


def test_learn_run_releases_its_lock_and_takes_an_expired_one(store, three_rights):
    store.system.insert_one({"_id": "learn_lock", "owner": "dead-run", "until": now_utc() - timedelta(minutes=1)})
    assert run_learn(store, three_rights, None) == 0
    assert store.system.find_one({"_id": "learn_lock"}) is None


def test_dry_run_learn_takes_no_lock(store, three_rights):
    assert store.take_lock("learn_lock", 60, "other-run")
    assert run_learn(store, three_rights, None, dry_run=True) == 0
    assert store.system.find_one({"_id": "learn_lock"})["owner"] == "other-run"


@pytest.mark.parametrize("name, mime", [
    ("photo.JPG", "image/jpeg"),                  # in read_types: staff also retain real client photos
    ("statement.pdf", "application/pdf"),
    ("letter.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),  # a document type
])
def test_retained_file_of_a_read_type_or_document_never_makes_junk(store, capsys, name, mime):
    rule = add_removed(store, "r1", name, mime, "b" * 64)
    assert run(store, FakeCrm(removed=["r1"])) == 0
    assert store.rules.find_one({"_id": rule["_id"]}) == rule
    counts = last_event(capsys)["counts"]
    assert counts["removed_read_type"] == 1 and counts["hash_junk_from_removed"] == 0


def test_retained_file_follows_read_types_in_settings(store):
    store.get_settings()
    store.system.update_one({"_id": "document_job"}, {"$set": {"read_types": ["pdf"]}})
    rule = add_removed(store, "r1", "photo.png", "image/png", "c" * 64)
    assert run(store, FakeCrm(removed=["r1"])) == 0
    assert store.rules.find_one({"_id": rule["_id"]})["status"] == "active"


def test_retained_file_leaves_human_and_active_rules_alone(store, capsys):
    human = add_removed(store, "r1", "a.ics", "text/calendar", "d" * 64)
    store.rules.update_one({"_id": human["_id"]}, {"$set": {"set_by": "human"}})
    human = store.rules.find_one({"_id": human["_id"]})
    junk = add_removed(store, "r2", "b.ics", "text/calendar", "e" * 64)
    store.rules.update_one({"_id": junk["_id"]}, {"$set": {"status": "active", "target.value": "JUNK"}})
    junk = store.rules.find_one({"_id": junk["_id"]})
    assert run(store, FakeCrm(removed=["r1", "r2", "not-ours"])) == 0
    assert store.rules.find_one({"_id": human["_id"]}) == human
    assert store.rules.find_one({"_id": junk["_id"]}) == junk
    counts = last_event(capsys)["counts"]
    assert counts["removed_seen"] == 3 and counts["hash_junk_already"] == 1 and counts["hash_junk_from_removed"] == 0


def test_running_twice_is_idempotent(store, three_rights, capsys):
    run(store, three_rights)
    before = snapshot(store)
    before.pop("system")
    version = store.read_settings()["rule_version"]
    assert run(store, three_rights) == 0
    after = snapshot(store)
    after.pop("system")
    assert after == before
    assert store.read_settings()["rule_version"] == version
    assert last_event(capsys)["counts"]["truth_added"] == 0


def test_crm_never_overwrites_a_review_truth(store, three_rights, capsys):
    review_truth = {"profile_id": "p9", "liability_id": "l9", "category_uuid": "c9", "verdict": "wrong_profile", "strength": "strong", "source": "Review_API", "by": "master"}
    store.files.update_one({"_id": "f0"}, {"$set": {"truth": review_truth}})
    assert run(store, three_rights) == 0
    f0 = store.files.find_one({"_id": "f0"})
    assert f0["truth"] == review_truth
    assert "memory" not in f0
    counts = last_event(capsys)["counts"]
    assert counts["truth_kept_review"] == 1 and counts["truth_added"] == 2


def test_dry_run_writes_nothing(store, three_rights):
    before = snapshot(store)
    assert run_learn(store, three_rights, None, dry_run=True) == 0
    assert snapshot(store) == before
    assert three_rights.asked  # it did read the CRM


def test_failure_exits_non_zero(store, capsys):
    add_file(store, "f1")
    assert run(store, FakeCrm(broken=True)) == 1
    event = last_event(capsys)
    assert event["ok"] is False and event["errors"] >= 1


def test_golden_check_reports_accuracy(store, capsys):
    for file_id in ("g1", "g2"):
        store.files.insert_one({"_id": file_id, "memory": {"golden": True, "label": {"category_uuid": "c1"}}})
    cds = FakeCds({"g1": "C1", "g2": "c2"})
    os.environ["PER_DOC_SLEEP_SECS"] = "0"
    try:
        assert run(store, None, cds, "--golden") == 0
    finally:
        os.environ.pop("PER_DOC_SLEEP_SECS")
    row = last_event(capsys)
    assert row["event"] == "golden_check_done"
    assert row["golden"]["total"] == 2 and row["golden"]["right"] == 1
    assert row["golden"]["wrong_ids"] == ["g2"]
    assert row["prompt_version"] == "cat-v2"


def test_golden_check_uses_truth_before_memory_label(store, capsys):
    store.files.insert_many(
        [
            {"_id": "g1", "truth": {"category_uuid": "c2"}, "memory": {"golden": True}},
            {"_id": "g2", "truth": {"category_uuid": "c2"}, "memory": {"golden": True, "label": {"category_uuid": "c1"}}},
            {"_id": "g3", "truth": {"category_uuid": "c1"}, "memory": {"golden": True, "label": {"category_uuid": "c2"}}},
        ]
    )
    cds = FakeCds({"g1": "c2", "g2": "c2", "g3": "c2"})
    os.environ["PER_DOC_SLEEP_SECS"] = "0"
    try:
        assert run(store, None, cds, "--golden") == 0
    finally:
        os.environ.pop("PER_DOC_SLEEP_SECS")
    row = last_event(capsys)
    assert row["golden"]["total"] == 3 and row["golden"]["right"] == 2
    assert row["golden"]["wrong_ids"] == ["g3"]


def test_unknown_job_exits_1_without_network(monkeypatch, capsys):
    monkeypatch.setenv("JOB", "lern")
    assert main() == 1
    assert last_event(capsys) == {"event": "job_unknown", "job": "lern", "allowed": ["organizer", "learn", "golden_check"]}


def test_crm_search_sends_status_and_date_window_and_reads_every_page():
    from datetime import datetime, timezone
    from services import crm_service

    calls = []

    def fake_post(path, columns, order, start, length):
        calls.append({"path": path, "columns": columns, "start": start})
        return [{"documentId": f"d{start + i}"} for i in range(length if start == 0 else 3)]

    crm = crm_service.SSICRMService()
    crm.post_search = fake_post
    start_at = datetime(2026, 12, 1, 5, tzinfo=timezone.utc)
    end_at = datetime(2026, 12, 3, 4, 59, 59, tzinfo=timezone.utc)
    rows = crm.search_documents_by_status(crm_service.TRANSFERRED, start_at, end_at, 5000)

    assert len(rows) == crm_service.LEARN_PAGE_SIZE + 3
    assert [c["start"] for c in calls] == [0, crm_service.LEARN_PAGE_SIZE]
    assert calls[0]["path"] == "UnMappedDocument"
    assert calls[0]["columns"] == [
        {"columnName": "status", "search": {"value": "4", "operator": 2}},
        {"columnName": "createdAt", "search": {"value": "2026-12-01T05:00:00+00:00|2026-12-03T04:59:59+00:00", "operator": 4}},
    ]


def test_crm_search_stops_at_limit():
    from datetime import datetime, timezone
    from services import crm_service

    calls = []

    def fake_post(path, columns, order, start, length):
        calls.append({"start": start, "length": length})
        return [{"documentId": f"d{start + i}"} for i in range(length)]

    crm = crm_service.SSICRMService()
    crm.post_search = fake_post
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    rows = crm.search_documents_by_status(crm_service.TRANSFERRED, now, now, 250)

    assert len(rows) == 250
    assert calls == [{"start": 0, "length": 100}, {"start": 100, "length": 100}, {"start": 200, "length": 50}]


def test_crm_search_can_filter_by_action_date():
    from datetime import datetime, timezone
    from services import crm_service

    calls = []

    def fake_post(path, columns, order, start, length):
        calls.append(columns)
        return []

    crm = crm_service.SSICRMService()
    crm.post_search = fake_post
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    crm.search_documents_by_status(crm_service.REMOVED, now, now, 10, "retentionAt")
    assert calls[0][1]["columnName"] == "retentionAt"


def test_old_file_moved_by_a_human_in_the_window_is_learned(store, capsys):
    """The organizer works the oldest files first: a file created months ago and transferred
    today must still give truth."""
    add_file(store, "old-moved", ai_profile="p1", ai_category="c1", action="none")
    crm = FakeCrm(late_state={"old-moved": crm_row("p1", category="c2")})

    assert run(store, crm) == 0

    truth = store.files.find_one({"_id": "old-moved"})["truth"]
    assert truth["category_uuid"] == "c2" and truth["verdict"] == "wrong_category" and truth["strength"] == "strong"
    assert last_event(capsys)["counts"]["transferred_seen"] == 1


def test_learn_reads_up_to_5000_rows_per_status(store, capsys):
    crm = FakeCrm()
    assert run(store, crm) == 0
    assert sorted(zip(crm.asked, crm.limits)) == [(4, 5000), (6, 5000), (6, 5000)]
    counts = last_event(capsys)["counts"]
    assert "transferred_hit_limit" not in counts and "removed_hit_limit" not in counts


def test_learn_fails_when_a_status_hits_the_limit_but_keeps_what_it_read(store, capsys, monkeypatch):
    from services import doc_org_learn_service

    monkeypatch.setattr(doc_org_learn_service, "SCAN_LIMIT", 2)
    add_file(store, "d1", ai_profile="p1")
    crm = FakeCrm(state={"d1": crm_row("p1"), "d2": crm_row("p1")})
    assert run(store, crm) == 1
    event = last_event(capsys)
    assert event["ok"] is False and "transferred_hit_limit" in event["error"]
    assert event["counts"]["transferred_hit_limit"] == 1
    assert store.files.find_one({"_id": "d1"})["truth"]["profile_id"] == "p1"   # learned before failing


@pytest.mark.parametrize(
    "action, transferred_by, crm_category, strength, by",
    [
        ("saved", "Bean Tran", "c1", "strong", "human"),  # a human confirmed the organizer's save
        ("none", "DOC ORGANIZER", "c1", "weak", "machine"),  # machine moved the AI answer as it was
        ("saved", "doc organizer", "c2", "strong", "machine"),  # the answer changed before the transfer
        ("saved", None, "c1", "weak", "unknown"),  # no name: old rule, organizer save is weak
        ("none", None, "c1", "strong", "unknown"),
    ],
)
def test_truth_strength_uses_who_transferred(store, action, transferred_by, crm_category, strength, by):
    add_file(store, "f1", ai_profile="p1", ai_category="c1", action=action)
    row = {**crm_row("p1", category=crm_category), "transferredByName": transferred_by}
    assert run(store, FakeCrm({"f1": row})) == 0
    truth = store.files.find_one({"_id": "f1"})["truth"]
    assert truth["strength"] == strength and truth["by"] == by


def test_machine_users_come_from_settings(store):
    store.get_settings()
    store.system.update_one({"_id": "document_job"}, {"$set": {"learn.machine_users": ["import bot"]}})
    add_file(store, "f1", ai_profile="p1", ai_category="c1", action="none")
    row = {**crm_row("p1"), "transferredByName": "Import Bot"}
    assert run(store, FakeCrm({"f1": row})) == 0
    assert store.files.find_one({"_id": "f1"})["truth"]["strength"] == "weak"


def test_file_without_ai_answer_is_learned_when_a_human_transfers_it(store, capsys):
    store.files.insert_one({"_id": "bad1", "stage": "failed", "file": {"name": "memo.docx"},
                            "crm_write": {"action": "none", "ok": True}})
    assert run(store, FakeCrm({"bad1": crm_row("P1", "c7")})) == 0
    truth = store.files.find_one({"_id": "bad1"})["truth"]
    assert (truth["profile_id"], truth["category_uuid"], truth["strength"]) == ("p1", "c7", "strong")
    assert truth["verdict"] == "wrong_profile"


def test_transferred_window_is_the_last_3_days_before_the_run(store):
    """Only status 4 by transferredAt; the CRM cannot filter status 2 by modifiedAt."""
    crm = FakeCrm()
    before = now_utc()
    assert run(store, crm) == 0
    after = now_utc()
    assert 2 not in crm.asked
    start_at, end_at = crm.windows[crm.columns.index((4, "transferredAt"))]
    assert before <= end_at <= after
    assert end_at - start_at == timedelta(days=3)


# --- cdszone2 learn run -------------------------------------------------------

def test_learn_calls_cdszone2_until_it_has_no_more_and_adds_its_counts(store, capsys):
    cds = FakeCds(learn_answers=[(200, {"facts_added": 2, "more": True, "trust": {"auto_stop": False}}),
                                 (200, {"facts_added": 1, "more": False})])
    assert run(store, FakeCrm(), cds) == 0
    event = last_event(capsys)
    assert cds.learn_calls == 2 and event["counts"]["cds_facts_added"] == 3 and event["counts"]["cds_learn_runs"] == 2


def test_learn_fails_the_job_on_a_cdszone2_failure_and_skips_it_in_a_dry_run(store, capsys):
    cds = FakeCds(learn_answers=[(503, {"status": "error"})])
    assert run(store, FakeCrm(), cds) == 1
    event = last_event(capsys)
    assert "cdszone2 learn run failed" in event["error"] and cds.learn_calls == 1
    cds = FakeCds()
    run(store, FakeCrm(), cds, "--dry-run")
    assert cds.learn_calls == 0


def test_learn_job_fails_while_automatic_saving_is_stopped(store, capsys):
    cds = FakeCds(learn_answers=[(200, {"more": False, "trust": {"auto_stop": True}})])
    assert run(store, FakeCrm(), cds) == 1
    assert "automatic saving is stopped" in last_event(capsys)["error"]
