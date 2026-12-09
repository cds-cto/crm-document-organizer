import time
from datetime import timedelta
from typing import Any, Dict, Iterable, List, Optional

from pymongo import UpdateOne

from doc_org_fields import (
    ACTIVE,
    BY_HUMAN,
    CANDIDATE,
    DOC_MIMES,
    DISABLED,
    JUNK,
    MAX_DOMAINS,
    MAX_HISTORY,
    clean_id,
    make_rule_id,
)
from services.crm_service import REMOVED, TRANSFERRED, read_document_row, read_document_state
from services.doc_org_store import DocOrgStore, now_utc
from services.junk_file_service import is_read_type

LOOK_BACK_DAYS = 3
TRUTH_FIELDS = ("profile_id", "liability_id", "category_uuid")
WRONG_VERDICT = {"category": "wrong_category"}
SCAN_LIMIT = 5000  # most CRM rows read per status per learn run, oldest first
WRITE_BATCH = 500
FROM_REVIEW = "review_api"
BY_HUMAN_TRANSFER, BY_MACHINE, BY_UNKNOWN = "human", "machine", "unknown"
FROM_TRANSFERRED = "crm_transferred"
# CRM column that holds when a human moved the row to this status
ACTION_DATE_COLUMN = {TRANSFERRED: "transferredAt", REMOVED: "retentionAt"}
# cdszone2 learns in batches; one learn job calls it at most this many times.
CDS_LEARN_MAX_CALLS = 10


class AutoStopOn(RuntimeError):
    """cdszone2 stopped automatic saving (staff corrected too many saves). The learn job fails on purpose
    every night until a person calls POST /api/organizer/v2/learn/resume, so it is seen."""


class CdsLearnFailed(RuntimeError):
    """The cdszone2 learn run did not answer: nothing was learned there and the automatic stop was not
    checked, so the job must not look healthy."""


class ScanLimitHit(RuntimeError):
    """A CRM search returned SCAN_LIMIT rows: some rows in the window were not read."""

# (key field on the file, rule key_type, truth field, rule target_type)
# No sender -> profile rule: a client can cancel a profile and sign up again with the same email,
# so cdszone2 looks the profile up live in SQL every time.
# No file_hash -> category rule: two client files are almost never byte-for-byte the same,
# so hash rules are only used to mark junk.
RULE_KINDS = (("keys.sender_domain", "sender_domain", "truth.category_uuid", "category"),)


def chunks(items: List[Any], size: int) -> Iterable[List[Any]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def get_verdict(truth: dict, ai: dict) -> str:
    if truth["profile_id"] != ai["profile_id"]:
        return "wrong_profile"
    if truth["liability_id"] != ai["liability_id"]:
        return "wrong_liability"
    if truth["category_uuid"] != ai["category_uuid"]:
        return "wrong_category"
    return "right"


def get_transferred_by(name: Optional[str], machines: set) -> str:
    """human / machine / unknown, from the row's transferredByName (the CRM gives no user id there)."""
    name = clean_id(name)
    if not name:
        return BY_UNKNOWN
    return BY_MACHINE if name in machines else BY_HUMAN_TRANSFER


def get_strength(truth: dict, ai: dict, by: str, saved_by_organizer: bool) -> str:
    """strong: someone changed the AI answer, or a human transferred it as it was (a human confirmed it).
    weak: the same answer moved by a machine user, or by an unknown user after the organizer saved it
    itself; that is only the AI agreeing with itself."""
    if truth != ai or by == BY_HUMAN_TRANSFER:
        return "strong"
    if by == BY_MACHINE or saved_by_organizer:
        return "weak"
    return "strong"


def read_path(doc: dict, path: str):
    for part in path.split("."):
        doc = (doc or {}).get(part) if isinstance(doc, dict) else None
    return doc


class DocOrgLearnService:
    """Nightly learning from the last LOOK_BACK_DAYS of the CRM queue:
    Transferred files -> truth -> memory labels -> sender domain rules; Removed files the AI cannot read -> junk hashes; busy hashes -> junk candidates. No LLM.
    Every step is idempotent, so a crash midway is fixed by the next run.
    The learner never changes a rule a human set (set_by = "human")."""

    def __init__(self, store: DocOrgStore, crm=None, cds=None, dry_run: bool = False, per_item_sleep_secs: float = 0.8):
        self.store = store
        self.crm = crm
        self.cds = cds
        self.dry_run = dry_run
        self.per_item_sleep_secs = per_item_sleep_secs
        self.counts: Dict[str, int] = {
            "transferred_seen": 0,
            "truth_added": 0,
            "truth_kept_review": 0,
            "truth_skipped_empty": 0,
            "memory_labeled": 0,
            "rules_promoted": 0,
            "rules_disabled": 0,
            "hash_junk_candidates": 0,
            "removed_seen": 0,
            "removed_read_type": 0,
            "removed_by_organizer": 0,
            "hash_junk_from_removed": 0,
            "hash_junk_already": 0,
        }
        self.errors: List[Dict[str, str]] = []
        self.changed_truth: Dict[str, dict] = {}
        self.rule_version: Optional[int] = None

    def run_learn(self, settings: dict) -> Dict[str, int]:
        self.rule_version = int(settings.get("rule_version") or 0)
        end_at = now_utc()
        start_at = end_at - timedelta(days=int(settings["learn"].get("look_back_days") or LOOK_BACK_DAYS))
        self.compare_with_crm(start_at, end_at, settings["learn"].get("machine_users") or ())
        self.label_memory()
        self.make_rules(settings)
        self.update_hash_kinds(settings, start_at, end_at)
        self.learn_in_cdszone()
        hit = sorted(name for name in self.counts if name.endswith("_hit_limit"))
        if hit:
            raise ScanLimitHit(f"CRM search hit SCAN_LIMIT {SCAN_LIMIT}: {', '.join(hit)}")
        if self.counts.get("cds_learn_failed"):
            raise CdsLearnFailed("the cdszone2 learn run failed: nothing was learned there in this run")
        if self.counts.get("cds_auto_stop"):
            raise AutoStopOn("automatic saving is stopped: every file goes to review until someone resumes it")
        return self.counts

    def learn_in_cdszone(self) -> None:
        """After the truths are written: cdszone2 turns them into what classify uses (numbers seen on
        confirmed files, creditor aliases, page layouts, trust per match type, the automatic stop).
        A failure is recorded and the other steps still finish; run_learn then fails the job at the end.
        The next run goes on where this one stopped."""
        if self.dry_run or self.cds is None:
            return
        for _ in range(CDS_LEARN_MAX_CALLS):
            try:
                status, payload = self.cds.learn_run()
            except Exception as e:
                self.errors.append({"id": "cds_learn", "error": type(e).__name__})
                self.counts["cds_learn_failed"] = 1
                return
            if status != 200 or not isinstance(payload, dict):
                self.errors.append({"id": "cds_learn", "error": f"learn_run http {status}"})
                self.counts["cds_learn_failed"] = 1
                return
            self.counts["cds_learn_runs"] = self.counts.get("cds_learn_runs", 0) + 1
            for name, value in payload.items():
                if isinstance(value, int) and not isinstance(value, bool):
                    self.counts[f"cds_{name}"] = self.counts.get(f"cds_{name}", 0) + value
            if (payload.get("trust") or {}).get("auto_stop"):
                self.counts["cds_auto_stop"] = 1
            if not payload.get("more"):
                return

    def write(self, collection, ops: List[UpdateOne]):
        if ops and not self.dry_run:
            for batch in chunks(ops, WRITE_BATCH):
                collection.bulk_write(batch, ordered=False)

    def next_version(self) -> int:
        if not self.dry_run:
            self.rule_version = self.store.bump_rule_version()
        return int(self.rule_version or 0)

    def read_crm_rows(self, status: int, name: str, start_at, end_at, date_columns: Optional[Iterable[str]] = None) -> List[dict]:
        """Rows created in the window, plus rows a human moved in the window (transferredAt /
        retentionAt): the organizer works the oldest files first, so most files it touched were
        created long before a human transferred or removed them. A row found twice is kept once.
        Rows past SCAN_LIMIT are left for the next run; {name}_hit_limit makes run_learn fail at the end."""
        rows: Dict[str, dict] = {}
        for date_column in date_columns or ("createdAt", ACTION_DATE_COLUMN[status]):
            found = self.crm.search_documents_by_status(status, start_at, end_at, SCAN_LIMIT, date_column)
            if len(found) >= SCAN_LIMIT:
                self.counts[f"{name}_hit_limit"] = 1
            for row in found:
                file_id = clean_id(read_document_row(row)["file_id"])
                if file_id:
                    rows.setdefault(file_id, row)
        return list(rows.values())

    # ------------------ 1. truth from the CRM ------------------
    def compare_with_crm(self, start_at, end_at, machine_users: Iterable[str] = ()) -> int:
        """Files transferred (status 4) in the window, found by transferredAt only, are compared with what
        the AI chose. The window is the last look_back_days before the run started. The CRM cannot filter
        by modifiedAt, so a Processed (status 2) row a person changed is learned once it is transferred.
        The search row already holds profileId / liabilityId / category (the CRM has no GET by id: 405);
        a row with no profile and no category is skipped and counted in truth_skipped_empty.
        Strength comes from get_strength; truth.by keeps who transferred (human / machine / unknown).
        A file with no AI answer (it went to Unknown) is learned too: its AI fields count as empty.
        A truth a human set through the cdszone2 review endpoint is never replaced by the CRM."""
        machines = {clean_id(name) for name in machine_users} - {None}
        rows: Dict[str, dict] = {}
        for row in self.read_crm_rows(TRANSFERRED, "transferred", start_at, end_at, (ACTION_DATE_COLUMN[TRANSFERRED],)):
            file_id = clean_id(read_document_row(row)["file_id"])
            if file_id:
                rows[file_id] = read_document_state(row)
        self.counts["transferred_seen"] += len(rows)
        now = now_utc()
        for chunk in chunks(list(rows), WRITE_BATCH):
            files = list(self.store.files.find({"_id": {"$in": chunk}}, {"ai": 1, "truth": 1, "crm_write": 1}))
            ops = []
            for f in files:
                row = rows[f["_id"]]
                if not (row.get("profile_id") or row.get("category")):
                    self.counts["truth_skipped_empty"] += 1
                    continue
                truth = {"profile_id": clean_id(row.get("profile_id")), "liability_id": clean_id(row.get("liability_id")), "category_uuid": clean_id(row.get("category"))}
                by = get_transferred_by(row.get("transferred_by"), machines)
                ai = {k: clean_id((f.get("ai") or {}).get(k)) for k in TRUTH_FIELDS}
                saved_by_organizer = str((f.get("crm_write") or {}).get("action") or "").lower() == "saved"
                op = self.make_truth_update(f, truth, ai, get_strength(truth, ai, by, saved_by_organizer), by, now)
                if op:
                    ops.append(op)
            self.write(self.store.files, ops)
        return self.counts["truth_added"]

    def make_truth_update(self, f: dict, truth: dict, ai: dict, strength: str, by: str, now) -> Optional[UpdateOne]:
        old = f.get("truth") or {}
        if str(old.get("source") or "").strip().lower() == FROM_REVIEW:
            self.counts["truth_kept_review"] += 1
            return None
        if all(old.get(k) == truth[k] for k in TRUTH_FIELDS) and old.get("strength") == strength:
            return None
        history = list(old.get("history") or [])
        if old:
            history.append({k: v for k, v in old.items() if k != "history"})
        new_truth = {**truth, "verdict": get_verdict(truth, ai), "strength": strength, "source": FROM_TRANSFERRED, "by": by, "at": now, "history": history[-MAX_HISTORY:]}
        self.changed_truth[f["_id"]] = new_truth
        self.counts["truth_added"] += 1
        return UpdateOne({"_id": f["_id"]}, {"$set": {"truth": new_truth, "updated_at": now}})

    # ------------------ 2. memory labels ------------------
    def label_memory(self) -> int:
        ops = [UpdateOne({"_id": file_id}, {"$set": {"memory.label.category_uuid": truth["category_uuid"], "memory.strength": truth["strength"]}}) for file_id, truth in self.changed_truth.items()]
        self.write(self.store.files, ops)
        self.counts["memory_labeled"] += len(ops)
        return len(ops)

    # ------------------ 3. sender domain rules ------------------
    def make_rules(self, settings: dict):
        limits = settings["learn"]
        wrong_counts = self.load_wrong_counts()
        for key_field, key_type, target_field, target_type in RULE_KINDS:
            pipeline = [
                {"$match": {"truth.strength": "strong", key_field: {"$nin": [None, ""]}}},
                {"$group": {"_id": {"key": f"${key_field}", "target": f"${target_field}"}, "n": {"$sum": 1}}},
                {"$group": {"_id": "$_id.key", "targets": {"$push": {"value": "$_id.target", "n": "$n"}}}},
            ]
            for row in self.store.files.aggregate(pipeline, allowDiskUse=True):
                rule_id = make_rule_id(key_type, row["_id"], target_type)
                wrong = wrong_counts.get(rule_id, {}).get(WRONG_VERDICT[target_type], 0)
                self.decide_rule(rule_id, key_type, clean_id(row["_id"]), target_type, row["targets"], wrong, limits)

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

    def decide_rule(self, rule_id: str, key_type: str, key_value: str, target_type: str, targets: List[dict], wrong: int, limits: dict):
        targets = [{"value": clean_id(t["value"]), "n": t["n"]} for t in targets if clean_id(t["value"])]
        if not targets:
            return
        best = max(targets, key=lambda t: t["n"])
        total = sum(t["n"] for t in targets)
        target_ok = best["n"] / total >= limits["domain_share_min"]
        stats = {"right": best["n"], "wrong": wrong, "distinct_targets": len(targets)}

        existing = self.store.rules.find_one({"_id": rule_id}) or {}
        if str(existing.get("set_by") or "").lower() == BY_HUMAN:
            return
        status = str(existing.get("status") or "").lower()
        if target_ok and best["n"] >= limits["rule_right_min"] and wrong == 0:
            if status == ACTIVE and clean_id((existing.get("target") or {}).get("value")) == best["value"]:
                if existing.get("stats") != stats and not self.dry_run:
                    self.store.rules.update_one({"_id": rule_id, "set_by": {"$ne": BY_HUMAN}}, {"$set": {"stats": stats, "updated_at": now_utc()}})
                return
            if self.dry_run or self.store.upsert_rule(rule_id, key_type, key_value, target_type, best["value"], ACTIVE, stats, self.next_version()):
                self.counts["rules_promoted"] += 1
        elif existing and status != DISABLED and (not target_ok or wrong > limits["rule_wrong_max"]):
            if self.dry_run or self.store.disable_rule(rule_id, stats, self.next_version()):
                self.counts["rules_disabled"] += 1

    # ------------------ 4. hash kinds ------------------
    def update_hash_kinds(self, settings: dict, start_at, end_at):
        self.junk_removed_hashes(start_at, end_at, settings.get("read_types") or ())
        self.propose_junk_hashes(settings["junk"])
        self.tidy_hash_domains()

    def junk_removed_hashes(self, start_at, end_at, read_types):
        """A file a human moved to Retention in the window (not one the organizer retained itself:
        removed_by_organizer) makes its hash rule active junk, but only when its
        type is not in read_types and not a document type (DOC_MIMES): staff also retain real client photos and
        PDFs (duplicates), so those are skipped (removed_read_type). The hash and type come from the file's own
        record. A hash that is already active junk is counted as hash_junk_already; other active rules and
        rules a human set are left alone."""
        ids = {clean_id(read_document_row(row)["file_id"]) for row in self.read_crm_rows(REMOVED, "removed", start_at, end_at)} - {None}
        self.counts["removed_seen"] += len(ids)
        for chunk in chunks(sorted(ids), WRITE_BATCH):
            shas = set()
            for f in self.store.files.find({"_id": {"$in": chunk}}, {"file.sha256": 1, "file.name": 1, "file.mime": 1, "crm_write.action": 1}):
                if (f.get("crm_write") or {}).get("action") == "retained":
                    self.counts["removed_by_organizer"] += 1   # the organizer retained it: not a person's choice
                    continue
                file = f.get("file") or {}
                if file.get("mime") in DOC_MIMES or is_read_type(file.get("name"), read_types):
                    self.counts["removed_read_type"] += 1
                    continue
                shas.add(clean_id(file.get("sha256")))
            rule_ids = [make_rule_id("file_hash", sha, "kind") for sha in shas - {None}]
            for rule in self.store.rules.find({"_id": {"$in": rule_ids}, "key_type": "file_hash", "set_by": {"$ne": BY_HUMAN}}):
                if str(rule.get("status") or "").lower() == ACTIVE:
                    if str((rule.get("target") or {}).get("value") or "").lower() == JUNK:
                        self.counts["hash_junk_already"] += 1
                    continue
                if self.dry_run or self.store.upsert_rule(rule["_id"], rule["key_type"], rule["key_value"], "kind", JUNK, ACTIVE, rule.get("stats") or {}, self.next_version()):
                    self.counts["hash_junk_from_removed"] += 1

    def propose_junk_hashes(self, junk_limits: dict):
        """The same bytes seen at least seen_min times, and never kept for a client (no file with that hash has a
        truth profile), become a junk candidate for a person to approve. Never active junk by itself."""
        busy = {}
        for rule in self.store.rules.find({"key_type": "file_hash", "target.type": "kind", "target.value": "unknown", "status": CANDIDATE,
                                           "set_by": {"$ne": BY_HUMAN}, "seen.files": {"$gte": junk_limits["seen_min"]}}, {"key_value": 1}):
            sha = clean_id(rule.get("key_value"))
            if sha:
                busy[sha] = rule["_id"]
        if not busy:
            return
        kept = {clean_id(sha) for sha in self.store.files.distinct("file.sha256", {"file.sha256": {"$in": list(busy)}, "truth.profile_id": {"$nin": [None, ""]}})}
        now = now_utc()
        ops = [UpdateOne({"_id": rule_id, "set_by": {"$ne": BY_HUMAN}, "target.value": "unknown"}, {"$set": {"target.value": JUNK, "status": CANDIDATE, "set_at": now, "updated_at": now}})
               for sha, rule_id in busy.items() if sha not in kept]
        self.write(self.store.rules, ops)
        self.counts["hash_junk_candidates"] += len(ops)

    def tidy_hash_domains(self):
        """Keep seen.domain_count right and the domain list short. Counters only, so human rows too."""
        ops = []
        for rule in self.store.rules.find({"key_type": "file_hash", "seen.domains.0": {"$exists": True}}, {"seen.domains": 1, "seen.domain_count": 1}):
            seen = rule.get("seen") or {}
            domains = seen.get("domains") or []
            count = max(int(seen.get("domain_count") or 0), len(domains))
            if count != seen.get("domain_count") or len(domains) > MAX_DOMAINS:
                ops.append(UpdateOne({"_id": rule["_id"]}, {"$set": {"seen.domain_count": count, "seen.domains": domains[-MAX_DOMAINS:]}}))
        self.write(self.store.rules, ops)

    # ------------------ golden check ------------------
    def run_golden_check(self, settings: dict) -> Dict[str, Any]:
        """Ask cdszone2 to guess each golden file again and compare with the right category:
        truth.category_uuid (human review or CRM), else memory.label.category_uuid."""
        result: Dict[str, Any] = {"total": 0, "right": 0, "wrong_ids": [], "accuracy": None, "prompt_version": None, "rule_version": None}
        for f in self.store.files.find({"memory.golden": True}, {"truth.category_uuid": 1, "memory.label.category_uuid": 1}):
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
            right_category = clean_id(read_path(f, "truth.category_uuid")) or clean_id(read_path(f, "memory.label.category_uuid"))
            if clean_id(payload.get("category_uuid")) == right_category:
                result["right"] += 1
            else:
                result["wrong_ids"].append(f["_id"])
            if self.per_item_sleep_secs > 0:
                time.sleep(self.per_item_sleep_secs)
        if result["total"]:
            result["accuracy"] = round(result["right"] / result["total"], 4)
        return result
