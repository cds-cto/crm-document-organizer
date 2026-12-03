# Copy of cdszone2 `src/database/doc_org_fields.py`.
# Both repos must keep the same names and values. Change both files together and
# bump SCHEMA_VERSION on any change to a document shape.

SCHEMA_VERSION = 2

# Collection names (full name = prefix + name, prefix lives in constant.APP_SETTING)
EMAILS, FILES, RULES, SYSTEM = "emails", "files", "rules", "system"

# File stages
NEW = "new"
CHECKED = "checked"
JUNK_REMOVED = "junk_removed"
SENT_TO_AI = "sent_to_ai"
AI_DONE = "ai_done"
SAVED = "saved"
NEEDS_REVIEW = "needs_review"
FAILED = "failed"

ACTIVE_STAGES = [NEW, CHECKED, SENT_TO_AI, FAILED]

# Verdicts
JUNK, NEEDED, UNSURE = "junk", "needed", "unsure"

# Routes returned by cdszone2
AUTO, AUTO_SAMPLE, REVIEW = "auto", "auto_sample", "review"
SAVE_ROUTES = {AUTO, AUTO_SAMPLE}

# Only three rule ids exist, in both repos (cdszone2: RULE_KEY_TYPES / RULE_TARGET_TYPES / RULE_KINDS):
#   file_hash:<sha256>:kind              target junk (unknown while it is a counter-only candidate)
#   sender_domain:<domain>:category      target category UUID, a hint in the prompt only
#   sender_domain:<domain>:email_type    target one email type, sets the email type
# No file_hash -> category and no "needed" hash: two client files are almost never the same bytes.
# No sender_email -> profile: cdszone2 looks the profile up live in SQL every time.

# Rule status / owner
CANDIDATE, ACTIVE, DISABLED = "candidate", "active", "disabled"
BY_LEARNER, BY_HUMAN, BY_MIGRATION = "learner", "human", "migration"

# Files of these types are never junk, so they never get a file_hash rule.
DOC_MIMES = {
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "image/tiff",
    "image/tif",
}

MAX_HISTORY = 3
MAX_EXAMPLE_IDS = 5
MAX_DOMAINS = 200

DEFAULT_SETTINGS = {
    "mode": "shadow",
    "junk_delete_on": False,
    "rules_on": True,
    "workers": 4,
    # File types (name extension) the AI can read. Other files skip the AI and go to Unknown in the CRM.
    "read_types": ["pdf", "png", "jpg", "jpeg", "gif", "webp"],
    "rule_version": 0,
    "prompt_version": {"email": "email-v1", "category": "cat-v2"},
    "limits": {"auto_min": 0.90, "sample_min": 0.75, "sample_rate": 0.05},
    "junk": {"score_min": 6, "small_size": 30000, "small_side": 200, "domain_min": 10, "seen_min": 30},
    "learn": {"rule_right_min": 3, "domain_share_min": 0.9, "rule_wrong_max": 1,
              "no_change_days": 7, "few_shot_k": 5,
              # SSICRM users whose transfers are machine work (transferredByName, lower case), not human truth
              "machine_users": ["doc organizer"]},
}


def clean_id(value) -> str | None:
    text = str(value or "").strip().lower()
    return text or None


def make_rule_id(key_type: str, key_value: str, target_type: str) -> str:
    return f"{key_type}:{str(key_value).strip().lower()}:{target_type}"
