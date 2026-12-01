import time
from datetime import timedelta
from typing import Any, Dict, Iterable, List, Optional

from pymongo import UpdateOne

from doc_org_fields import (
    ACTIVE, BY_HUMAN, CANDIDATE, DISABLED, DOC_MIMES, JUNK, MAX_DOMAINS, MAX_HISTORY, NEEDED, UNSURE, clean_id,
    make_rule_id,
)
from services.doc_org_store import DocOrgStore, as_utc, now_utc

# CRM document status values that mean "still waiting in the unmapped queue" (0 = new, 1 = pending).
# Any other status is treated as "a human or the organizer finished it". Not confirmed with SSICRM yet.
OPEN_STATUSES = {0, 1}
TRUTH_FIELDS = ("profile_id", "liability_id", "category_uuid")
WRONG_VERDICT = {"profile": "wrong_profile", "category": "wrong_category"}
SCAN_LIMIT = 5000
CRM_BATCH = 100
WRITE_BATCH = 500
UNSURE_SHARE_MIN = 0.5

# (key field on the file, rule key_type, truth field, rule target_type, decide by share instead of "one target")
RULE_KINDS = (
    ("keys.sender_email", "sender_email", "truth.profile_id", "profile", False),
    ("keys.sender_domain", "sender_domain", "truth.category_uuid", "category", True),
    ("file.sha256", "file_hash", "truth.category_uuid", "category", False),
)


def chunks(items: List[Any], size: int) -> Iterable[List[Any]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


def is_open(row: dict) -> bool:
    try:
        return int(row.get("status")) in OPEN_STATUSES
    except (TypeError, ValueError):
        return False


def get_verdict(truth: dict, ai: dict) -> str:
    if truth["profile_id"] != ai["profile_id"]:
        return "wrong_profile"
    if truth["liability_id"] != ai["liability_id"]:
        return "wrong_liability"
    if truth["category_uuid"] != ai["category_uuid"]:
        return "wrong_category"
    return "right"


def read_path(doc: dict, path: str):
    for part in path.split("."):
        doc = (doc or {}).get(part) if isinstance(doc, dict) else None
    return doc


class DocOrgLearnService:
    """Nightly learning: CRM truth -> memory labels -> sender/domain/hash rules. No LLM.
    Every step is idempotent, so a crash midway is fixed by the next run.
    The learner never changes a rule a human set (set_by = "human")."""

    def __init__(self, store: DocOrgStore, crm=None, cds=None, dry_run: bool = False,
                 per_item_sleep_secs: float = 0.8):
        self.store = store
        self.crm = crm
        self.cds = cds
        self.dry_run = dry_run
        self.per_item_sleep_secs = per_item_sleep_secs
        self.counts: Dict[str, int] = {"truth_added": 0, "memory_labeled": 0, "rules_promoted": 0,
                                       "rules_disabled": 0, "hash_kept": 0, "hash_junk_candidates": 0}
        self.errors: List[Dict[str, str]] = []
        self.changed_truth: Dict[str, dict] = {}
        self.rule_version: Optional[int] = None

    def run_learn(self, settings: dict) -> Dict[str, int]:
        self.rule_version = int(settings.get("rule_version") or 0)
        self.compare_with_crm(settings)
        self.label_memory()
        self.make_rules(settings)
        self.update_hash_kinds(settings)
        return self.counts

    def write(self, collection, ops: List[UpdateOne]):
        if ops and not self.dry_run:
            for batch in chunks(ops, WRITE_BATCH):
                collection.bulk_write(batch, ordered=False)

    def next_version(self) -> int:
        if not self.dry_run:
            self.rule_version = self.store.bump_rule_version()
        return int(self.rule_version or 0)

    # ------------------ 1. truth from the CRM ------------------
    def compare_with_crm(self, settings: dict) -> int:
        now = now_utc()
        learn = settings["learn"]
        no_change_cut = now - timedelta(days=learn["no_change_days"])
        later = now + timedelta(days=1)
        files = list(self.store.files.find({"next_check_at": {"$lte": now}},
                                           {"ai": 1, "truth": 1}).limit(SCAN_LIMIT))
        for chunk in chunks(files, CRM_BATCH):
            state = {clean_id(k): v for k, v in self.crm.get_document_state([f["_id"] for f in chunk]).items()}
            ops = []
            for f in chunk:
                row = state.get(f["_id"])
                if not row or is_open(row):
                    ops.append(UpdateOne({"_id": f["_id"]}, {"$set": {"next_check_at": later}}))
                    continue
                ai_doc = f.get("ai") or {}
                truth = {"profile_id": clean_id(row.get("profile_id")),
                         "liability_id": clean_id(row.get("liability_id")),
                         "category_uuid": clean_id(row.get("category"))}
                ai = {k: clean_id(ai_doc.get(k)) for k in TRUTH_FIELDS}
                done_at = as_utc(ai_doc.get("done_at"))
                if truth != ai:
                    strength, source = "strong", "crm_compare"
                elif done_at and done_at < no_change_cut:
                    strength, source = "weak", "no_change"
                else:
                    ops.append(UpdateOne({"_id": f["_id"]}, {"$set": {"next_check_at": later}}))
                    continue
                ops.append(self.make_truth_update(f, truth, ai, strength, source, now, learn))
            self.write(self.store.files, ops)
        return self.counts["truth_added"]

    def make_truth_update(self, f: dict, truth: dict, ai: dict, strength: str, source: str, now,
                          learn: dict) -> UpdateOne:
        old = f.get("truth") or {}
        weak_recheck = now + timedelta(days=learn["no_change_days"])
        if all(old.get(k) == truth[k] for k in TRUTH_FIELDS) and old.get("strength") == strength:
            if strength == "strong":
                return UpdateOne({"_id": f["_id"]}, {"$unset": {"next_check_at": ""}})
            return UpdateOne({"_id": f["_id"]}, {"$set": {"next_check_at": weak_recheck}})
        history = list(old.get("history") or [])
        if old:
            history.append({k: v for k, v in old.items() if k != "history"})
        new_truth = {**truth, "verdict": get_verdict(truth, ai), "strength": strength, "source": source,
                     "at": now, "history": history[-MAX_HISTORY:]}
        update: Dict[str, Any] = {"$set": {"truth": new_truth, "updated_at": now}}
        if strength == "strong":
            update["$unset"] = {"next_check_at": ""}
        else:
            update["$set"]["next_check_at"] = weak_recheck
        self.changed_truth[f["_id"]] = new_truth
        self.counts["truth_added"] += 1
        return UpdateOne({"_id": f["_id"]}, update)

    # ------------------ 2. memory labels ------------------
    def label_memory(self) -> int:
        ops = [UpdateOne({"_id": file_id}, {"$set": {"memory.label.category_uuid": truth["category_uuid"],
                                                     "memory.strength": truth["strength"]}})
               for file_id, truth in self.changed_truth.items()]
        self.write(self.store.files, ops)
        self.counts["memory_labeled"] += len(ops)
        return len(ops)

    # ------------------ 3. sender / domain / hash rules ------------------
    def make_rules(self, settings: dict):
        limits = settings["learn"]
        wrong_counts = self.load_wrong_counts()
        for key_field, key_type, target_field, target_type, use_share in RULE_KINDS:
            pipeline = [
                {"$match": {"truth.strength": "strong", key_field: {"$nin": [None, ""]}}},
                {"$group": {"_id": {"key": f"${key_field}", "target": f"${target_field}"}, "n": {"$sum": 1}}},
                {"$group": {"_id": "$_id.key", "targets": {"$push": {"value": "$_id.target", "n": "$n"}}}},
            ]
            for row in self.store.files.aggregate(pipeline, allowDiskUse=True):
                rule_id = make_rule_id(key_type, row["_id"], target_type)
                wrong = wrong_counts.get(rule_id, {}).get(WRONG_VERDICT[target_type], 0)
                self.decide_rule(rule_id, key_type, clean_id(row["_id"]), target_type, row["targets"],
                                 wrong, limits, use_share)

    def load_wrong_counts(self) -> Dict[str, Dict[str, int]]:
        """One pass: for each rule id used by the AI, how many strong truths said which verdict."""
        pipeline = [
            {"$match": {"truth.strength": "strong", "ai.rule_ids.0": {"$exists": True}}},
            {"$unwind": "$ai.rule_ids"},
            {"$group": {"_id": {"rule": "$ai.rule_ids", "verdict": "$truth.verdict"}, "n": {"$sum": 1}}},
        ]
        out: Dict[str, Dict[str, int]] = {}
        for row in self.store.files.aggregate(pipeline, allowDiskUse=True):
            rule_id = str(row["_id"]["rule"]).strip().lower()
            out.setdefault(rule_id, {})[row["_id"]["verdict"]] = row["n"]
        return out

    def decide_rule(self, rule_id: str, key_type: str, key_value: str, target_type: str, targets: List[dict],
                    wrong: int, limits: dict, use_share: bool):
        targets = [{"value": clean_id(t["value"]), "n": t["n"]} for t in targets if clean_id(t["value"])]
        if not targets:
            return
        best = max(targets, key=lambda t: t["n"])
        total = sum(t["n"] for t in targets)
        target_ok = (best["n"] / total >= limits["domain_share_min"]) if use_share else len(targets) == 1
        stats = {"right": best["n"], "wrong": wrong, "distinct_targets": len(targets)}

        existing = self.store.rules.find_one({"_id": rule_id}) or {}
        if str(existing.get("set_by") or "").lower() == BY_HUMAN:
            return
        status = str(existing.get("status") or "").lower()
        if target_ok and best["n"] >= limits["rule_right_min"] and wrong == 0:
            if status == ACTIVE and clean_id((existing.get("target") or {}).get("value")) == best["value"]:
                if existing.get("stats") != stats and not self.dry_run:
                    self.store.rules.update_one({"_id": rule_id, "set_by": {"$ne": BY_HUMAN}},
                                                {"$set": {"stats": stats, "updated_at": now_utc()}})
                return
            if self.dry_run or self.store.upsert_rule(rule_id, key_type, key_value, target_type, best["value"],
                                                      ACTIVE, stats, self.next_version()):
                self.counts["rules_promoted"] += 1
        elif existing and status != DISABLED and (not target_ok or wrong > limits["rule_wrong_max"]):
            if self.dry_run or self.store.disable_rule(rule_id, stats, self.next_version()):
                self.counts["rules_disabled"] += 1

    # ------------------ 4. hash kinds ------------------
    def update_hash_kinds(self, settings: dict):
        self.mark_kept_hashes()
        self.propose_junk_hashes(settings["junk"])
        self.tidy_hash_domains()

    def mark_kept_hashes(self):
        """A hash whose file ended up mapped to a profile was kept by a human: needed, forever."""
        pipeline = [
            {"$match": {"truth.strength": {"$in": ["strong", "weak"]}, "truth.profile_id": {"$nin": [None, ""]},
                        "file.sha256": {"$nin": [None, ""]}}},
            {"$group": {"_id": "$file.sha256", "mime": {"$first": "$file.mime"}}},
        ]
        for row in self.store.files.aggregate(pipeline, allowDiskUse=True):
            if str(row.get("mime") or "").lower() in DOC_MIMES:
                continue
            sha = clean_id(row["_id"])
            rule_id = make_rule_id("file_hash", sha, "kind")
            existing = self.store.rules.find_one({"_id": rule_id}) or {}
            if str(existing.get("set_by") or "").lower() == BY_HUMAN:
                continue
            if (existing.get("ever_kept_by_human") and str(existing.get("status") or "").lower() == ACTIVE
                    and clean_id((existing.get("target") or {}).get("value")) == NEEDED):
                continue
            if self.dry_run or self.store.upsert_rule(
                    rule_id, "file_hash", sha, "kind", NEEDED, ACTIVE, existing.get("stats") or {},
                    self.next_version(), extra={"ever_kept_by_human": True}):
                self.counts["hash_kept"] += 1

    def propose_junk_hashes(self, junk_limits: dict):
        """Busy hashes seen from many senders and mostly 'unsure' become junk candidates for a human."""
        rows = list(self.store.rules.find({
            "key_type": "file_hash", "target.type": "kind", "target.value": "unknown", "status": CANDIDATE,
            "set_by": {"$ne": BY_HUMAN}, "ever_kept_by_human": {"$ne": True},
            "seen.files": {"$gte": junk_limits["seen_min"]}}))
        busy = {}
        for rule in rows:
            seen = rule.get("seen") or {}
            if max(int(seen.get("domain_count") or 0), len(seen.get("domains") or [])) >= junk_limits["domain_min"]:
                busy[clean_id(rule["key_value"])] = rule["_id"]
        if not busy:
            return
        verdicts: Dict[str, Dict[str, int]] = {}
        pipeline = [{"$match": {"file.sha256": {"$in": list(busy)}}},
                    {"$group": {"_id": {"sha": "$file.sha256", "verdict": "$check.verdict"}, "n": {"$sum": 1}}}]
        for row in self.store.files.aggregate(pipeline, allowDiskUse=True):
            verdicts.setdefault(clean_id(row["_id"]["sha"]), {})[str(row["_id"].get("verdict") or "")] = row["n"]
        now = now_utc()
        ops = []
        for sha, rule_id in busy.items():
            counts = verdicts.get(sha) or {}
            total = sum(counts.values())
            if total and counts.get(UNSURE, 0) / total >= UNSURE_SHARE_MIN:
                ops.append(UpdateOne(
                    {"_id": rule_id, "set_by": {"$ne": BY_HUMAN}, "target.value": "unknown",
                     "ever_kept_by_human": {"$ne": True}},
                    {"$set": {"target.value": JUNK, "status": CANDIDATE, "set_at": now, "updated_at": now}}))
        self.write(self.store.rules, ops)
        self.counts["hash_junk_candidates"] += len(ops)

    def tidy_hash_domains(self):
        """Keep seen.domain_count right and the domain list short. Counters only, so human rows too."""
        ops = []
        for rule in self.store.rules.find({"key_type": "file_hash", "seen.domains.0": {"$exists": True}},
                                          {"seen.domains": 1, "seen.domain_count": 1}):
            seen = rule.get("seen") or {}
            domains = seen.get("domains") or []
            count = max(int(seen.get("domain_count") or 0), len(domains))
            if count != seen.get("domain_count") or len(domains) > MAX_DOMAINS:
                ops.append(UpdateOne({"_id": rule["_id"]}, {"$set": {"seen.domain_count": count,
                                                                     "seen.domains": domains[-MAX_DOMAINS:]}}))
        self.write(self.store.rules, ops)

    # ------------------ golden check ------------------
    def run_golden_check(self, settings: dict) -> Dict[str, Any]:
        """Ask cdszone2 to guess each golden file again and compare with the human label."""
        result: Dict[str, Any] = {"total": 0, "right": 0, "wrong_ids": [], "accuracy": None,
                                  "prompt_version": None, "rule_version": None}
        for f in self.store.files.find({"memory.golden": True}, {"memory.label": 1}):
            try:
                status, payload = self.cds.golden_guess(f["_id"])
            except Exception as e:
                self.errors.append({"id": f["_id"], "error": f"{type(e).__name__}"})
                continue
            if status != 200 or not isinstance(payload, dict):
                self.errors.append({"id": f["_id"], "error": f"golden_guess http {status}"})
                continue
            result["total"] += 1
            result["prompt_version"] = payload.get("prompt_version") or result["prompt_version"]
            result["rule_version"] = payload.get("rule_version") or result["rule_version"]
            if clean_id(payload.get("category_uuid")) == clean_id(read_path(f, "memory.label.category_uuid")):
                result["right"] += 1
            else:
                result["wrong_ids"].append(f["_id"])
            if self.per_item_sleep_secs > 0:
                time.sleep(self.per_item_sleep_secs)
        if result["total"]:
            result["accuracy"] = round(result["right"] / result["total"], 4)
        return result
