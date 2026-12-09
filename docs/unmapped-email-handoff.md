# Unmapped email: handoff for the new project

Status (2026-12-02): the email flow was removed from **crm-document-organizer**. It is being
rebuilt as its own project. **cdszone2 is unchanged** and still has every email piece listed
below. This file records what existed, how it worked, and what is still unknown, so the new
project can start without reading old commits.

The organizer email code was never committed, so git history does not have it. The removed
code is copied word for word in the [appendix](#appendix-removed-organizer-code).

## 1. What the email flow did

```
organizer, after the document flow, own EMAIL_RUN_MINUTES time box (default 3)
  page UnMappedMail/search (status = 0, oldest first, 100 per page, at most SYNC_MAX_PAGES)
    -> bulk upsert crm-doc-organizer-emails (_id = mail id, lower-case)
    -> copy sender keys {sender_email, sender_domain} to the email's files that have no keys yet
  for each email seen within FRESH_MINUTES that has no ai.done_at (oldest first, max 500):
    recount file_count from the files collection
    no checked file yet                -> skip (retried next run)
    email check (no AI)                -> emails.check, stage new -> checked
    has a needed or unsure file        -> POST cdszone2 /email/classify {mail_id}
    only junk files                    -> no AI call
```

The flow was **never switched on**: `DocOrgFlow.run_once` ran only the document flow. The code
and its tests existed and passed.

Counters it wrote to the run summary: `emails` (rows synced), `emails_checked`,
`emails_classified`, `emails_failed`; errors used the id `email:<mail_id>`.

## 2. SSICRM API (organizer side)

| Call | Use | Notes |
| ---- | --- | ----- |
| `POST {SSICRM_URL}/UnMappedMail/search` | list unmapped emails | same body shape as `UnMappedDocument/search`: column filter `status = 0` (operator 0), order by `createdAt` asc then `mailId` asc, `start` / `length` (max 100); Bearer token; rows read through `["data"]["data"]` |

**The field names of the UnMappedMail/search row were never confirmed.** The old mapper
(`read_mail_row` in `src/services/crm_service.py`) tried several names in order:

| Our field | SSICRM names tried, first non-empty wins |
| --------- | ---------------------------------------- |
| `mail_id` | `mailId`, `id` |
| `status` | `status` |
| `sender_email` | `from`, `sender`, `senderEmail`, `fromAddress`, `fromEmail` -> `email.utils.parseaddr`, lower-case (works for `"Name <a@b.com>"`) |
| `sender_domain` | part after `@` of `sender_email` |
| `sender_name` | `senderName`, `fromName`, else the name part from `parseaddr` |
| `subject` | `subject` |
| `body` | `body`, `bodyText`, `content` |
| `received_at` | `receivedDate`, `receivedAt`, `createdDate` |

How a document links to its email (still used by the document flow, kept in the organizer):
an `UnMappedDocument` row with `originDocumentReferenceType == 4` has
`originDocumentReferenceId` = the mail id. The organizer stores it as `files.mail_id`
(lower-case) and sends it to `/file/classify`.

## 3. Mongo: `crm-doc-organizer-emails` (db `cts-database`)

The organizer no longer reads or writes this collection. cdszone2 still reads it
(`classify_file`) and writes `ai` / `stage` in it (`classify_email`). Shape, `SCHEMA_VERSION = 2`:

```json
{
  "_id": "mail-guid (lower-case)",
  "schema_version": 2,
  "stage": "new | checked | ai_done | finished | failed",
  "crm": {"status": 0, "received_at": "date", "synced_at": "date"},
  "sender": {"email": "a@b.com", "domain": "b.com", "name": "max 200 chars"},
  "subject": "max 200 chars",
  "body_short": "masked, max 300 chars",
  "file_count": {"total": 0, "junk": 0, "needed": 0, "unsure": 0, "done": 0},
  "check": {"verdict": "junk | needed | unsure", "reasons": [], "checked_at": "date"},
  "ai": {
    "email_type": "customer | creditor | law_firm | bank | marketing | system | unknown",
    "profile_id": "or null", "profile_by": "sender_email | none", "confidence": 0.9,
    "rule_ids": [], "model": "or null", "prompt_version": "email-v1", "rule_version": 0,
    "tokens": {"input": 0, "output": 0}, "done_at": "date"
  },
  "created_at": "date", "updated_at": "date"
}
```

Masking (`mask_text`): whitespace squeezed, digit runs of 5+ become `#`, text that contains
`ssn` or `social security` is dropped completely. Never store the full body.

`file_count` rules that the old code learned the hard way:

- Files are synced and checked **before** their email exists, so running `$inc` counters miss
  them. The email flow recounted `file_count` from `files` (`{"mail_id": id}`) before every check.
- `done` = files in stage `junk_removed`, `saved` or `needs_review`.

## 4. Email check (no AI)

Old `check_email(file_count, sender_type_rule)` in `src/services/junk_file_service.py`:

1. Any `needed` file: verdict `needed`, reason `has_needed_file`.
2. Else any `unsure` file: verdict `unsure`, reason `has_unsure_file`.
3. Else all files junk (`total > 0` and `junk >= total`) **and** an active rule
   `sender_domain:<domain>:email_type` with target `marketing`: verdict `junk`,
   reasons `all_files_junk`, `rule:sender_domain:marketing`.
4. Else `unsure` (reason `all_files_junk` when every file is junk, else no reason).

The rule target is compared lower-case. An email is never `junk` without a human-approved or
learned marketing rule.

## 5. cdszone2 (unchanged, still live code)

| Piece | Where | What it does |
| ----- | ----- | ------------ |
| `POST /api/organizer/v2/email/classify` `{mail_id}` | `src/routers/crm_document_organizer_router_v2.py` | calls `classify_email`; 404 when the email is not in Mongo, 502 on other errors |
| `classify_email(mail_id)` | `src/services/crm_document_organizer_classify_services.py` | cached when `ai.done_at` is set and `ai.prompt_version` equals `settings.prompt_version.email`; sender email -> live SQL profile lookup (exactly one active profile counts, `profile_by = sender_email`, confidence 0.9, else `none`, 0.0); email type from an active `sender_domain:<domain>:email_type` rule, else Claude with `EMAIL_TYPE_PROMPT` on `{sender_domain, subject, body_short, file_names (max 20)}`; unknown answers become `unknown`; first result wins when two workers race |
| `EMAIL_TYPE_PROMPT` | `src/knowledges/document_organizer_prompt.py` | the 7 email types and their meaning; email text treated as untrusted data |
| `find_profile_by_sender_email` | `src/services/sql_find_services.py`, SQL `PROFILE_BY_EXACT_EMAIL` | `Profiles` join `ProfileContacts` (email contact id `E956B381-E501-4CF0-9C9E-CB32DAF52940`), exact lower-case match, `Active = 1` |
| `find_sender_by_mail_id` | same file, SQL `UNMAPPED_EMAIL_SENDER` | `SELECT TOP 1 SentFrom FROM UnMappedEmails WHERE MailId = ?`, then `parseaddr` |
| `EMAIL_TYPES`, `EMAILS`, `EMAIL_STAGES`, `PROFILE_BY` | `src/database/doc_org_fields.py` | shared names; the organizer copy (`src/doc_org_fields.py`) still has the same constants so both copies match |

How `/file/classify` (documents) still uses email data in cdszone2:

- Reads the email doc by `mail_id`. If it exists: sender domain and subject go into the prompt
  hint (`build_hint`) and the memory text (`make_memory_text`), and `ai.email_type` goes into the hint.
- `get_email_profile`: the email's `ai.profile_id`; when the email has no AI result, a live SQL
  lookup by `mail_id` (`UnMappedEmails.SentFrom` -> profile). This still works without the
  emails collection, because it only needs `mail_id`.
- Confidence: a file profile that equals the email profile gets +0.1; a different one is halved;
  no file profile but an email profile fills it (`match_by = email_profile`, score 0.6).
- Sender domain for the `sender_domain:<domain>:category` hint comes from the email doc, else
  from `files.keys.sender_domain`.

## 6. Data that now has no writer

These were filled **only** by the email sync. They stay empty until the new project writes them.
Their readers are still in place:

| Field / rule | Written by (old) | Still read by |
| ------------ | ---------------- | ------------- |
| `files.keys.sender_email`, `files.keys.sender_domain` | email sync (`copy_sender_to_files`, `save_files`) | organizer `count_hash` (adds the domain to `seen.domains`, which feeds the `many_senders` junk score), learn job `sender_domain:<domain>:category` rules, cdszone2 `classify_file` / `golden_guess` |
| `crm-doc-organizer-emails` docs | email sync | cdszone2 `classify_file` (hint, memory text, email profile) |
| `sender_domain:<domain>:email_type` rules | nobody learns them; only a human through the cdszone2 review API | cdszone2 `classify_email` |

If the new project wants these features back, it should write `files.keys` with
`{"sender_email", "sender_domain"}` (lower-case) **only when `keys` is missing**, matching files by
`mail_id`, and upsert the emails collection in the shape of section 3.

## 7. Open questions (never answered)

1. The real field names and filter of `UnMappedMail/search`. Ask for one sample payload.
2. Is the email body itself stored as an `UnMappedDocument` row (for example `.html` / `.eml`), or
   only the attachments?
3. Is `originDocumentReferenceId` always exactly `UnMappedEmails.MailId` (same GUID format) when
   `originDocumentReferenceType == 4`?
4. What should happen to an email whose every file is junk: delete the email in SSICRM, or only
   mark it? No SSICRM call for emails was ever written.
5. Who should learn `sender_domain:<domain>:email_type` rules (today only a human can set them)?

## Appendix: removed organizer code

Copied from the working tree of `feat/doc-org-v2` on 2026-12-02, just before removal.

### `src/services/crm_service.py`

```python
def read_mail_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Map one UnMappedMail/search row to our names.
    The SSICRM field names are not confirmed yet: fix them here only."""
    name, address = parseaddr(str(first_value(row, "from", "sender", "senderEmail", "fromAddress", "fromEmail") or ""))
    address = (address or "").strip().lower()
    return {
        "mail_id": first_value(row, "mailId", "id"),
        "status": first_value(row, "status"),
        "sender_email": address or None,
        "sender_domain": address.rpartition("@")[2] if "@" in address else None,
        "sender_name": first_value(row, "senderName", "fromName") or name or "",
        "subject": first_value(row, "subject") or "",
        "body": first_value(row, "body", "bodyText", "content") or "",
        "received_at": first_value(row, "receivedDate", "receivedAt", "createdDate"),
    }

    def search_unmapped_emails(self, start: int = 0, length: int = PAGE_SIZE) -> List[Dict[str, Any]]:
        return self.search_page("UnMappedMail", "mailId", start, length)
```

### `src/services/cdszone_services.py`

```python
    def classify_email(self, mail_id: str) -> Tuple[int, Dict[str, Any]]:
        resp = self.http.post(f"{self.v2_url}/email/classify", headers=self.headers,
                              json={"mail_id": mail_id}, timeout=120)
        return self.read_response(resp)
```

### `src/services/junk_file_service.py`

```python
JUNK_EMAIL_TYPES = {"marketing"}

def check_email(file_count: dict, sender_type_rule: Optional[dict]) -> dict:
    """Email is junk only when every file is junk AND an active sender-domain rule marks it as marketing."""
    total = int(file_count.get("total") or 0)
    junk = int(file_count.get("junk") or 0)
    if int(file_count.get("needed") or 0) > 0:
        return {"verdict": NEEDED, "reasons": ["has_needed_file"]}
    if int(file_count.get("unsure") or 0) > 0:
        return {"verdict": UNSURE, "reasons": ["has_unsure_file"]}
    rule_type = str(((sender_type_rule or {}).get("target") or {}).get("value") or "").strip().lower()
    if total > 0 and junk >= total and rule_type in JUNK_EMAIL_TYPES:
        return {"verdict": JUNK, "reasons": ["all_files_junk", f"rule:sender_domain:{rule_type}"]}
    reasons = ["all_files_junk"] if total > 0 and junk >= total else []
    return {"verdict": UNSURE, "reasons": reasons}
```

### `src/services/doc_org_store.py`

```python
import re
from dateutil import parser as date_parser

LONG_DIGITS = re.compile(r"\d{5,}")
SECRET_WORDS = ("ssn", "social security")


def as_utc(value) -> Optional[datetime]:
    """Make every stored date comparable: naive dates from Mongo are UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        return as_utc(date_parser.parse(str(value)))
    except (ValueError, OverflowError):
        return None


def mask_text(text: Optional[str], max_len: int) -> str:
    """Short, masked excerpt: digit runs of 5+ become '#', text that names an SSN is dropped."""
    text = " ".join(str(text or "").split())
    if any(word in text.lower() for word in SECRET_WORDS):
        return ""
    return LONG_DIGITS.sub("#", text)[:max_len]


EMPTY_FILE_COUNT = {"total": 0, "junk": 0, "needed": 0, "unsure": 0, "done": 0}

    def save_emails(self, rows: List[dict]) -> int:
        now = now_utc()
        ops = []
        for r in rows:
            mail_id = clean_id(r.get("mail_id"))
            if not mail_id:
                continue
            ops.append(UpdateOne(
                {"_id": mail_id},
                {"$set": {"crm": {"status": r.get("status"), "received_at": as_utc(r.get("received_at")),
                                  "synced_at": now},
                          "sender": {"email": clean_id(r.get("sender_email")),
                                     "domain": clean_id(r.get("sender_domain")),
                                     "name": (r.get("sender_name") or "")[:200]},
                          "subject": (r.get("subject") or "")[:200],
                          "body_short": mask_text(r.get("body"), 300),
                          "updated_at": now},
                 "$setOnInsert": {"schema_version": SCHEMA_VERSION, "stage": NEW, "created_at": now,
                                  "file_count": dict(EMPTY_FILE_COUNT)}},
                upsert=True))
        if not ops:
            return 0
        added = self.emails.bulk_write(ops, ordered=False).upserted_count
        self.copy_sender_to_files(rows)
        return added

    def copy_sender_to_files(self, rows: List[dict]):
        """Files are synced before their email, so they get the sender keys here (only when missing)."""
        ops = []
        for r in rows:
            mail_id = clean_id(r.get("mail_id"))
            sender_email, sender_domain = clean_id(r.get("sender_email")), clean_id(r.get("sender_domain"))
            if mail_id and (sender_email or sender_domain):
                ops.append(UpdateMany({"mail_id": mail_id, "keys": {"$exists": False}},
                                      {"$set": {"keys": {"sender_email": sender_email,
                                                         "sender_domain": sender_domain}}}))
        if ops:
            self.files.bulk_write(ops, ordered=False)

    def save_files(self, rows: List[dict]) -> int:
        now = now_utc()
        mail_ids = {clean_id(r.get("mail_id")) for r in rows} - {None}
        senders = {e["_id"]: e.get("sender") or {}
                   for e in self.emails.find({"_id": {"$in": list(mail_ids)}}, {"sender": 1})} if mail_ids else {}
        ops, op_mail_ids = [], []
        for r in rows:
            file_id = clean_id(r.get("file_id"))
            if not file_id:
                continue
            mail_id = clean_id(r.get("mail_id"))
            set_part = {"mail_id": mail_id, "origin_type": r.get("origin_type"),
                        "crm": {"status": r.get("status"), "synced_at": now,
                                "title": (r.get("title") or "")[:300] or None,
                                "profile_id": clean_id(r.get("profile_id")),
                                "liability_id": clean_id(r.get("liability_id"))},
                        "updated_at": now}
            sender = senders.get(mail_id)
            if sender:
                set_part["keys"] = {"sender_email": sender.get("email"), "sender_domain": sender.get("domain")}
            ops.append(UpdateOne(
                {"_id": file_id},
                {"$set": set_part,
                 "$setOnInsert": {"schema_version": SCHEMA_VERSION, "stage": NEW, "attempts": 0,
                                  "last_error": None, "created_at": now,
                                  "file": {"name": (r.get("name") or "")[:300]}}},
                upsert=True))
            op_mail_ids.append(mail_id)
        if not ops:
            return 0
        result = self.files.bulk_write(ops, ordered=False)
        added_per_mail: Dict[str, int] = {}
        for index in (result.upserted_ids or {}):
            mail_id = op_mail_ids[index]
            if mail_id:
                added_per_mail[mail_id] = added_per_mail.get(mail_id, 0) + 1
        if added_per_mail:
            self.emails.bulk_write([UpdateOne({"_id": m}, {"$inc": {"file_count.total": n}})
                                    for m, n in added_per_mail.items()], ordered=False)
        return result.upserted_count

    def get_email(self, mail_id: Optional[str]) -> Optional[dict]:
        return self.emails.find_one({"_id": mail_id}) if mail_id else None

    def save_check(self, file_id: str, info: dict, check: dict, mail_id: Optional[str], first_time: bool):
        now = now_utc()
        self.files.update_one({"_id": file_id}, {"$set": {
            "file": info, "check": {**check, "checked_at": now}, "stage": CHECKED, "updated_at": now}})
        if first_time and mail_id:
            self.emails.update_one({"_id": mail_id}, {"$inc": {f"file_count.{check['verdict']}": 1}})

    def emails_to_work(self, fresh_since: datetime, limit: int = 500) -> List[str]:
        """Emails seen in the CRM queue since `fresh_since` that have no AI result yet, oldest first."""
        rows = self.emails.find({"crm.synced_at": {"$gte": fresh_since}, "ai.done_at": {"$exists": False}},
                                {"_id": 1}).sort("created_at", 1).limit(limit)
        return [row["_id"] for row in rows]

    def recount_mail_files(self, mail_id: str) -> dict:
        """Count the email's files again from the files collection and save it as file_count.
        Files are synced and checked before their email exists, so the running counters miss them."""
        count = dict(EMPTY_FILE_COUNT)
        for f in self.files.find({"mail_id": mail_id}, {"check.verdict": 1, "stage": 1}):
            count["total"] += 1
            verdict = (f.get("check") or {}).get("verdict")
            if verdict in (JUNK, NEEDED, UNSURE):
                count[verdict] += 1
            if f.get("stage") in FILE_DONE_STAGES:
                count["done"] += 1
        self.emails.update_one({"_id": mail_id}, {"$set": {"file_count": count, "updated_at": now_utc()}})
        return count

    def save_email_check(self, mail_id: str, check: dict):
        now = now_utc()
        self.emails.update_one({"_id": mail_id}, {"$set": {"check": {**check, "checked_at": now}, "updated_at": now}})
        self.emails.update_one({"_id": mail_id, "stage": NEW}, {"$set": {"stage": CHECKED}})

    def set_stage(self, file_id: str, stage: str):
        self.files.update_one({"_id": file_id}, {"$set": {"stage": stage, "updated_at": now_utc()}})

    def finish_file(self, file_id: str, stage: str, crm_write: dict, mail_id: Optional[str]):
        now = now_utc()
        self.files.update_one({"_id": file_id}, {"$set": {
            "stage": stage, "crm_write": {**crm_write, "at": now},
            "last_error": None, "updated_at": now}})
        if mail_id:
            self.emails.update_one({"_id": mail_id}, {"$inc": {"file_count.done": 1}})
```

### `src/services/crm_organizer_scheduler.py`

```python
    # ------------------ Email flow (after the document flow) ------------------
    def run_email_flow(self, counts: RunCounts) -> Dict[str, int]:
        """Own time box, started only when the document workers are done: sync unmapped emails (the
        sender keys go to their files), then per email recount files, email check, and classify the
        email when it has a needed/unsure file. Returns the email page count."""
        deadline = now_utc() + timedelta(minutes=self.email_run_minutes)
        sync = self.sync_pages("emails", self.crm.search_unmapped_emails, read_mail_row, self.store.save_emails, deadline, counts)
        fresh_since = now_utc() - timedelta(minutes=self.fresh_minutes)
        for mail_id in self.store.emails_to_work(fresh_since):
            if now_utc() >= deadline:
                break
            self.handle_email(mail_id, counts)
        return sync

    def handle_email(self, mail_id: str, counts: RunCounts):
        try:
            file_count = self.store.recount_mail_files(mail_id)
            if not (file_count["junk"] + file_count["needed"] + file_count["unsure"]):
                return  # no file of this email is checked yet
            self.update_email_check(mail_id)
            counts.add("emails_checked")
            if not (file_count["needed"] + file_count["unsure"]):
                return  # only junk files: nothing for the AI
            status, _ = self.cds.classify_email(mail_id)
            if status != 200:
                raise StepError(f"classify_email http {status}")
            counts.add("emails_classified")
        except Exception as e:
            error = short_error(e)
            counts.add("emails_failed")
            counts.add_error(f"email:{mail_id}", error)
            print(json.dumps({"event": "email_failed", "mail_id": mail_id, "error": error}))

    def update_email_check(self, mail_id: str):
        email = self.store.get_email(mail_id)
        if not email:
            return
        sender_domain = (email.get("sender") or {}).get("domain")
        rule = self.store.get_active_rule("sender_domain", sender_domain, "email_type")
        self.store.save_email_check(mail_id, check_email(email.get("file_count") or {}, rule))
```

### Tests (`tests/test_doc_org_flow.py`, `tests/test_doc_org_store.py`, `tests/test_junk_check.py`)

```python
def test_email_flow_after_documents_fills_keys_counts_and_classifies(store, files):
    mark_hash_junk(store, files["pixel"][2])
    flow, _, cds = make_flow(store, files)
    flow.run_once()                                          # document flow only
    counts = RunCounts()

    sync = flow.run_email_flow(counts)

    assert sync == {"pages": 1}
    assert cds.email_calls == ["m1"]
    assert counts.counts["emails_checked"] == 1 and counts.counts["emails_classified"] == 1
    email = store.emails.find_one({"_id": "m1"})
    assert email["file_count"] == {"total": 2, "junk": 1, "needed": 1, "unsure": 0, "done": 2}
    assert email["check"]["verdict"] == "needed" and email["stage"] == "checked"
    assert store.files.find_one({"_id": "offer"})["keys"] == {"sender_email": "news@shop.com",
                                                             "sender_domain": "shop.com"}


def test_email_flow_does_not_classify_email_with_only_junk_files(store, files):
    mark_hash_junk(store, files["pixel"][2])
    flow, _, cds = make_flow(store, {"pixel": files["pixel"]})   # a mail with only one junk file is still junk
    flow.run_once()
    counts = RunCounts()
    flow.run_email_flow(counts)
    assert cds.email_calls == []
    assert store.emails.find_one({"_id": "m1"})["check"]["reasons"] == ["all_files_junk"]


def test_email_flow_skips_email_with_no_checked_file(store):
    flow, _, cds = make_flow(store, {})
    counts = RunCounts()
    flow.run_email_flow(counts)
    assert cds.email_calls == [] and "check" not in store.emails.find_one({"_id": "m1"})


def test_email_flow_classify_failure_is_counted(store, files):
    flow, _, cds = make_flow(store, {"offer": files["offer"]})
    flow.run_once()
    cds.classify_email = lambda mail_id: (500, {})
    counts = RunCounts()
    flow.run_email_flow(counts)
    assert counts.counts["emails_failed"] == 1
    assert counts.errors[0]["id"] == "email:m1" and "http 500" in counts.errors[0]["error"]

MAIL_ID = "AAAA-1111"
MAIL_ROW = {"mailId": MAIL_ID, "from": "Jane Law <Jane@LawFirm.com>", "subject": "Settlement offer",
            "body": "Account 1234567890 please call", "receivedDate": "2026-11-30T10:00:00Z", "status": 0}

def test_mail_row_mapping():
    row = read_mail_row(MAIL_ROW)
    assert row["mail_id"] == MAIL_ID
    assert row["sender_email"] == "jane@lawfirm.com"
    assert row["sender_domain"] == "lawfirm.com"
    assert row["sender_name"] == "Jane Law"

def test_email_junk_needs_all_files_junk_and_marketing_rule():
    counts = {"total": 2, "junk": 2, "needed": 0, "unsure": 0}
    marketing = {"target": {"type": "email_type", "value": "Marketing"}, "status": "active"}
    assert check_email(counts, marketing)["verdict"] == "junk"
    assert check_email(counts, None)["verdict"] == "unsure"
    assert check_email({**counts, "junk": 1, "needed": 1}, marketing)["verdict"] == "needed"
```
