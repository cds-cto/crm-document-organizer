# Copy of cdszone2 `src/database/doc_org_fields.py`.
# Both repos must keep the same names and values. Change both files together and
# bump SCHEMA_VERSION on any change to a document shape.

SCHEMA_VERSION = 4

SETTINGS_ID = "document_job"

# Collection names (full name = prefix + name, prefix lives in constant.APP_SETTING)
EMAILS, FILES, RULES, SYSTEM = "emails", "files", "rules", "system"
# Written and read by cdszone2 only (its learn run): numbers and page layouts learned from staff.
FACTS, LAYOUTS = "facts", "layouts"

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

# Rule ids, in both repos (cdszone2: RULE_KEY_TYPES / RULE_TARGET_TYPES / RULE_KINDS):
#   file_hash:<sha256>:kind              target junk (unknown while it is a counter-only candidate)
#   sender_domain:<domain>:category      target category UUID, a hint in the prompt only
#   sender_domain:<domain>:email_type    target one email type, sets the email type
#   sender_name:<name key>:creditor      target a CRM creditor name (alias learned and used by cdszone2)
# Learned by crm-unmapped-emails only, marked type "email"; this service never reads or changes them:
#   customer_code:<code>:profile         a subject code (cndp-<n>, ext-<n>) -> target profile id
#   text_match:<found_by/facts>:trust    cdszone2 /email/find-profile answers of this kind are trusted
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

# Categories that belong to a client but usually to no liability (same list as cdszone2
# NO_LIABILITY_CATEGORIES): Bank Statements, POA, NPOA, WPOA, Form 1099, Other. A transfer needs only a profile.
NO_LIABILITY_CATEGORIES = frozenset({
    "8733b3ad-2cea-4ed9-bfe4-a85f9e68b743",
    "94c17769-9f7e-4674-8db1-94a2c5c715f4",
    "7c129cfe-b26b-469f-8f70-f839cb6e60ca",
    "9e1cf4a2-c213-4d70-b762-7bfae9679738",
    "ce56827e-2d0e-49f2-97a0-d251fb6ff612",
    "9f9486ee-bc05-40af-8a15-50ec08843832",
})

MAX_HISTORY = 3
MAX_EXAMPLE_IDS = 5
MAX_DOMAINS = 200

DEFAULT_SETTINGS = {
    "mode": "shadow",
    # Junk goes to Retention (CRM status 6, staff can undo it). Off: junk goes to Unknown with its reasons.
    # The organizer never deletes a document.
    "junk_retain_on": False,
    # A sure answer with a profile, no liability and a category in NO_LIABILITY_CATEGORIES is
    # transferred by the organizer itself (crm-document-transferrer skips rows with no liability).
    "transfer_profile_only_on": False,
    "rules_on": True,
    "workers": 4,
    # File types (name extension) the AI can read. Other files skip the AI and go to Unknown in the CRM.
    "read_types": ["pdf", "png", "jpg", "jpeg", "gif", "webp"],
    "rule_version": 0,
    "prompt_version": {"email": "email-v1", "category": "cat-v2"},
    "limits": {"auto_min": 0.90, "sample_min": 0.75, "sample_rate": 0.05},
    "junk": {"score_min": 6, "small_size": 30000, "small_side": 200, "domain_min": 10, "seen_min": 30},
    "learn": {"rule_right_min": 3, "domain_share_min": 0.9, "rule_wrong_max": 1,
              "few_shot_k": 5,
              # SSICRM users whose transfers are machine work (transferredByName, lower case), not human truth
              "machine_users": ["doc organizer"],
              # Learned from staff, used by cdszone2 (same defaults as cdszone2 DEFAULT_SETTINGS; see there).
              "no_change_days": 7,
              "facts_on": False, "aliases_on": False, "new_item_days": 7,
              "trust_on": True, "trust_days": 90, "trust_min_files": 50, "trust_keep_rate": 0.97,
              "trust_earn_on": False, "trust_earn_files": 200, "trust_earn_rate": 0.99,
              "auto_stop_on": True, "auto_stop_files": 200, "auto_stop_min_files": 50},
    "layouts": {"on": False, "min_files": 10, "min_strong": 3, "shadow_min": 20, "keep_rate": 0.97,
                "model_rate": 0.05},
}


def clean_id(value) -> str | None:
    text = str(value or "").strip().lower()
    return text or None


def make_rule_id(key_type: str, key_value: str, target_type: str) -> str:
    return f"{key_type}:{str(key_value).strip().lower()}:{target_type}"
