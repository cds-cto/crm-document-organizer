import os
import subprocess
import sys
from datetime import timedelta

import pytest

from doc_org_fields import DEFAULT_SETTINGS
from learn_main import parse_args, run_job
from services.doc_org_store import now_utc
from services.junk_file_service import check_file

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SHA = "f" * 64


class FakeCrm:
    def __init__(self, state=None, broken=False):
        self.state = state or {}             # {doc_id: dict(profile_id, liability_id, category, status)}
        self.broken = broken
        self.asked = []

    def get_document_state(self, ids):
        self.asked.extend(ids)
        if self.broken:
            raise RuntimeError("ssicrm down")
        return {i: self.state[i] for i in ids if i in self.state}


class FakeCds:
    def __init__(self, answers):
        self.answers = answers

    def golden_guess(self, file_id):
        return 200, {"category_uuid": self.answers[file_id], "prompt_version": "cat-v2", "rule_version": 3}


def add_file(store, file_id, sender="a@law.com", ai_profile=None, ai_category="c1", done_days_ago=1,
             sha=None, mime="application/pdf", verdict="needed"):
    now = now_utc()
    store.files.insert_one({
        "_id": file_id, "mail_id": "m1", "stage": "saved",
        "keys": {"sender_email": sender, "sender_domain": sender.split("@")[1]},
        "file": {"name": f"{file_id}.pdf", "mime": mime, "sha256": sha or file_id},
        "check": {"verdict": verdict},
        "ai": {"profile_id": ai_profile, "liability_id": "l1", "category_uuid": ai_category,
               "done_at": now - timedelta(days=done_days_ago)},
        "next_check_at": now - timedelta(hours=1)})


def crm_row(profile, category="c1", status=2):
    return {"profile_id": profile, "liability_id": "l1", "category": category, "status": status}


def run(store, crm=None, cds=None, *flags):
    store.get_settings()
    return run_job(parse_args(list(flags)), store, crm or FakeCrm(), cds)


def snapshot(store):
    return {name: sorted(getattr(store, name).find(), key=lambda d: str(d["_id"]))
            for name in ("emails", "files", "rules", "system")}


@pytest.fixture
def three_rights(store):
    state = {}
    for n in range(3):
        add_file(store, f"f{n}", ai_profile="wrong-p")
        state[f"f{n}"] = crm_row("P1")
    return FakeCrm(state)


def test_sender_with_three_strong_rights_gets_active_rule(store, three_rights):
    assert run(store, three_rights) == 0
    rule = store.rules.find_one({"_id": "sender_email:a@law.com:profile"})
    assert rule["status"] == "active"
    assert rule["target"] == {"type": "profile", "value": "p1"}
    assert rule["set_by"] == "learner"
    assert rule["stats"]["right"] == 3
    assert 0 < rule["version"] <= store.read_settings()["rule_version"]
    domain_rule = store.rules.find_one({"_id": "sender_domain:law.com:category"})
    assert domain_rule["status"] == "active" and domain_rule["target"]["value"] == "c1"

    f0 = store.files.find_one({"_id": "f0"})
    assert f0["truth"]["strength"] == "strong" and f0["truth"]["verdict"] == "wrong_profile"
    assert "next_check_at" not in f0
    assert f0["memory"] == {"label": {"category_uuid": "c1"}, "strength": "strong"}
    run_row = store.last_run("learn")
    assert run_row["counts"]["truth_added"] == 3 and run_row["counts"]["rules_promoted"] >= 1
    assert store.read_settings()["learn"]["lock_until"] is None


def test_sender_with_two_profiles_gets_no_rule(store):
    state = {}
    for n, profile in enumerate(["P1", "P1", "P2", "P2"]):
        add_file(store, f"f{n}", ai_profile="wrong-p")
        state[f"f{n}"] = crm_row(profile)
    assert run(store, FakeCrm(state)) == 0
    assert store.rules.find_one({"_id": "sender_email:a@law.com:profile"}) is None


def test_two_profiles_disable_an_old_learner_rule(store):
    store.rules.insert_one({"_id": "sender_email:a@law.com:profile", "status": "active", "set_by": "learner",
                            "target": {"type": "profile", "value": "p1"}})
    state = {}
    for n, profile in enumerate(["P1", "P2"]):
        add_file(store, f"f{n}", ai_profile="wrong-p")
        state[f"f{n}"] = crm_row(profile)
    run(store, FakeCrm(state))
    assert store.rules.find_one({"_id": "sender_email:a@law.com:profile"})["status"] == "disabled"


def test_human_rule_is_never_changed(store, three_rights):
    human = {"_id": "sender_email:a@law.com:profile", "key_type": "sender_email", "key_value": "a@law.com",
             "status": "disabled", "set_by": "human", "target": {"type": "profile", "value": "p9"}}
    store.rules.insert_one(dict(human))
    run(store, three_rights)
    assert store.rules.find_one({"_id": human["_id"]}) == human


def test_human_rule_wins_a_race_with_the_learner(store):
    """A human writes the rule after the learner read it: the guarded upsert must not overwrite it."""
    human = {"_id": "sender_email:b@law.com:profile", "set_by": "human", "status": "disabled",
             "target": {"type": "profile", "value": "p9"}}
    store.rules.insert_one(dict(human))
    ok = store.upsert_rule(human["_id"], "sender_email", "b@law.com", "profile", "p1", "active", {}, 1)
    assert ok is False
    assert store.rules.find_one({"_id": human["_id"]}) == human


def test_hash_kept_by_human_is_never_junk(store):
    rule_id = f"file_hash:{SHA}:kind"
    store.rules.insert_one({"_id": rule_id, "key_type": "file_hash", "key_value": SHA, "status": "active",
                            "set_by": "learner", "target": {"type": "kind", "value": "junk"},
                            "seen": {"files": 50, "domain_count": 20}})
    add_file(store, "f1", ai_profile=None, sha=SHA, mime="image/png")
    assert run(store, FakeCrm({"f1": crm_row("P1")})) == 0

    rule = store.rules.find_one({"_id": rule_id})
    assert rule["ever_kept_by_human"] is True
    assert rule["target"]["value"] == "needed" and rule["status"] == "active"
    assert rule["seen"]["files"] == 50
    info = {"mime": "image/png", "is_only_file": False, "size": 10, "width": 1, "height": 1, "name_is_auto": True}
    assert check_file(info, rule, DEFAULT_SETTINGS["junk"])["verdict"] == "needed"


def test_busy_unsure_hash_becomes_junk_candidate_only(store):
    rule_id = f"file_hash:{SHA}:kind"
    store.rules.insert_one({"_id": rule_id, "key_type": "file_hash", "key_value": SHA, "status": "candidate",
                            "set_by": "learner", "target": {"type": "kind", "value": "unknown"},
                            "seen": {"files": 40, "domains": [f"d{i}.com" for i in range(12)]}})
    for n in range(3):
        store.files.insert_one({"_id": f"g{n}", "file": {"sha256": SHA, "mime": "image/gif"},
                                "check": {"verdict": "unsure"}})
    run(store)
    rule = store.rules.find_one({"_id": rule_id})
    assert rule["target"]["value"] == "junk" and rule["status"] == "candidate"
    assert rule["seen"]["domain_count"] == 12


def test_unchanged_old_file_gets_weak_truth_and_open_file_waits(store):
    add_file(store, "old", ai_profile="p1", done_days_ago=10)
    add_file(store, "open", ai_profile="p1", done_days_ago=10)
    crm = FakeCrm({"old": crm_row("P1"), "open": crm_row(None, None, status=0)})
    run(store, crm)
    old = store.files.find_one({"_id": "old"})
    assert old["truth"]["strength"] == "weak" and old["truth"]["verdict"] == "right"
    assert old["next_check_at"] > now_utc()
    opened = store.files.find_one({"_id": "open"})
    assert "truth" not in opened and opened["next_check_at"] > now_utc()


def test_running_twice_is_idempotent(store, three_rights):
    run(store, three_rights)
    before = snapshot(store)
    before.pop("system")
    version = store.read_settings()["rule_version"]
    assert run(store, three_rights) == 0
    after = snapshot(store)
    after.pop("system")
    assert after == before
    assert store.read_settings()["rule_version"] == version
    assert store.last_run("learn")["counts"]["truth_added"] == 0


def test_lock_held_exits_zero_without_work(store, three_rights):
    store.get_settings()
    store.system.update_one({"_id": "settings"}, {"$set": {"learn.lock_until": now_utc() + timedelta(hours=1)}})
    assert run(store, three_rights) == 0
    assert three_rights.asked == []
    assert store.last_run("learn") is None
    assert store.rules.count_documents({}) == 0


def test_dry_run_writes_nothing(store, three_rights):
    before = snapshot(store)
    assert run_job(parse_args(["--dry-run"]), store, three_rights, None) == 0
    assert snapshot(store) == before
    assert three_rights.asked                                 # it did read the CRM


def test_failure_exits_non_zero_records_error_and_frees_lock(store):
    add_file(store, "f1")
    assert run(store, FakeCrm(broken=True)) == 1
    row = store.last_run("learn")
    assert row["errors"][0]["id"] == "learn" and "ssicrm down" in row["errors"][0]["error"]
    assert store.read_settings()["learn"]["lock_until"] is None


def test_golden_check_writes_accuracy_row(store):
    for file_id in ("g1", "g2"):
        store.files.insert_one({"_id": file_id, "memory": {"golden": True, "label": {"category_uuid": "c1"}}})
    cds = FakeCds({"g1": "C1", "g2": "c2"})
    os.environ["PER_DOC_SLEEP_SECS"] = "0"
    try:
        assert run(store, None, cds, "--golden") == 0
    finally:
        os.environ.pop("PER_DOC_SLEEP_SECS")
    row = store.last_run("golden_check")
    assert row["golden"]["total"] == 2 and row["golden"]["right"] == 1
    assert row["golden"]["wrong_ids"] == ["g2"]
    assert row["prompt_version"] == "cat-v2"


def test_help_works_without_network():
    out = subprocess.run([sys.executable, os.path.join(ROOT, "src", "learn_main.py"), "--help"],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0
    assert "--dry-run" in out.stdout and "--golden" in out.stdout
