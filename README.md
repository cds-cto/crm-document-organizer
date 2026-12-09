# CRM Document Organizer

A batch job that classifies and organizes **unmapped documents** in SSICRM.

For each unmapped document, the job downloads the file, sends it to the
[CDS Zone 2](https://cdszone2.com) organizer service for classification, and writes the
resulting title, category, profile, and liability back into SSICRM. Documents that fail
anywhere in the pipeline are returned to the unmapped queue so they can be retried on a
later run.

The job processes unmapped work for a fixed time box and then exits — it is designed to be
run on a schedule (e.g. a cron job or a Cloud Run / Kubernetes scheduled task), not as a
long-running service. The same image also runs the **learn job**
(`JOB=learn python src/main.py`, every day at 12 AM PST) that turns what
humans finally kept in SSICRM into rules.

The organizer runs an unmapped-document flow with a Mongo work queue, parallel workers, a junk
check without AI, and cdszone2 `/api/organizer/v2`.

The organizer handles unmapped **documents** only. Unmapped emails (UnMappedMail sync, email
check, `/email/classify`) moved out to a separate project; see
[docs/unmapped-email-handoff.md](docs/unmapped-email-handoff.md). A document that came from an
email still sends its `mail_id` to `/file/classify`, and cdszone2 gets the sender's profile from
SQL (`UnMappedEmails.SentFrom` -> active `Profiles` by email contact). Such a file waits until
crm-unmapped-emails is done with its email (junk check, grouping, merge): the organizer reads it only
while the email's record in `crm-doc-organizer-emails` has `merged_or_split: true`; until then the run logs
`file_skipped` with `reason: email_not_merged` and does not count a try.

## Doc organizer flow

```
crm-document-organizer (every 3 hours, RUN_MINUTES time box)        cdszone2 /api/organizer/v2
Document flow (RUN_MINUTES time box)
        the run first takes the run lock (system `run_lock`); a run that finds it held does nothing
Pass 1  page UnMappedDocument/search, status 0 oldest first (100/page, SYNC_MAX_PAGES pages with work;
        pages whose rows are all finished here are passed over, at most 50 pages per run)
        bulk upsert crm-doc-organizer-files (idempotent)
Pass 2  read the to-do files once, split them between N workers in code (settings.workers),
        each worker with its own HTTP sessions; no lock in Mongo:
        take the next file, read its CRM row again (skip it when it is no longer status 0),
        set CRM pending (every status PUT sends back the row's own title / profile / liability /
        category / description, because the CRM PUT overwrites every field)
        preview -> download -> sha256 + size / image size / pdf pages
        junk check (small image or a person's hash rule, then score; no AI)
          junk          -> never deleted. junk_retain_on: back to status 0 (the CRM refuses to retain a
                           Pending row; "Doc Organizer: junk (...)." goes to an empty description), then
                           POST /UnMappedDocument/retain/{id} -> status 6 (Retention), which staff can undo
                           off, or the retain fails: status 3 (Unknown), the junk reasons in the description
                           when it is empty ("Doc Organizer: junk (...), not retained."),
                           so junk never stays at status 0 and fills the oldest-first sync pages
          unsure        -> no AI call: status 3 (Unknown), stage needs_review, the junk reasons in the
                           description when it is empty ("Doc Organizer: looks like junk (...)")
          needed        -> file type not in settings.read_types: bad file, no AI call (see below)
                           POST /file/classify (multipart file, file_id, mail_id, profile_id) ► title / category /
                                                                           profile / liability +
                                                                           confidence / route / decision_by /
                                                                           no_match_reason
                           profile_id = the profile the CRM row already has (hint for the SQL search);
                           a profile or liability a person set on the row is never replaced: the AI's
                           other answer stays only in Mongo (files.ai) and the row goes to review
                           live: every route saves the AI title / category / profile /
                           liability + description (a field the AI left empty keeps the row's value);
                           the CRM status and a tag in front of the description follow the status table below
                           title: pending / clear pending send back the CRM row title (crm.title);
                           an empty title or the old placeholder "Pending File" becomes the file name
        on any failure: stage=failed, last_error, clear pending (retried later, max 5 tries);
                        the 5th failed try sets status 3 (Unknown) instead
        once the CRM row is written (saved, Unknown, transferred, retained), a Mongo error after it is
                        only logged (mongo_save_after_crm_failed): the row is never set back to status 0
        bad file (type not in read_types, download over 25 MB (stopped at the limit), cdszone2 422 password
                        PDF / type not supported, 413 too big):
                        stage=failed, attempts=5 at once, status 3 (Unknown) -> never retried,
                        out of the status 0 queue for a human (counted as bad_file); when the row
                        has no description, a short reason is written there (password PDF, too big,
                        type the AI cannot read)
        Review and Unknown rows leave status 0, so they never fill the oldest-first sync pages.

learn job (every day at 12 AM PST, JOB=learn python src/main.py)
        CRM status 4 (Transferred), transferred (transferredAt) in the 3 days before the run, oldest 5000 -> truth | label_memory | make_rules
        CRM status 6 (Retention), created or retained in the last 3 days, oldest 5000, type not in read_types,
        not retained by the organizer itself (crm_write.action = retained) -> hash rules -> active junk | update_hash_kinds
        hash rules seen >= seen_min times, never kept for a client -> junk candidates for a person | update_hash_kinds
        JOB=golden_check (weekly): POST /golden/guess per golden file, compared with truth.category_uuid
        (else memory.label.category_uuid) -> accuracy in the job log
```

### CRM status after a run

Status 2 keeps its v1 meaning: `crm-document-transferrer` transfers every status-2 row that has a
liability and runs the category's document actions, with no person in between. So only a sure answer
gets status 2. Every row a person must touch is status 3 and its description says why.

| Answer | CRM status | Description starts with | Next |
| ------ | ---------- | ----------------------- | ---- |
| `auto`, enrolled liability (cdszone2 status 2) | 2 Processed | nothing | crm-document-transferrer transfers it and runs the document actions |
| `auto_sample`, enrolled liability | 2 Processed | `[SAMPLE]` | same; staff can find the sample rows after the transfer |
| `auto` / `auto_sample`, profile only, category in `NO_LIABILITY_CATEGORIES`, `transfer_profile_only_on = true` | 2, then transferred by the organizer | nothing / `[SAMPLE]` | done (Transferred); the transferrer skips rows with no liability |
| same, transfer failed | 3 Unknown | `[REVIEW] transfer failed.` | staff transfer it by hand |
| same, `transfer_profile_only_on = false` | 3 Unknown | `[REVIEW] profile only, transfer by hand.` | staff |
| `auto` / `auto_sample`, profile only, other category | 3 Unknown | `[REVIEW] no liability found.` | staff |
| `auto` / `auto_sample`, liability not enrolled | 3 Unknown | `[REVIEW] liability not enrolled.` | staff |
| `review` | 3 Unknown | `[REVIEW] match by <match_by>, confidence <n>.` | staff confirm and transfer by hand |
| AI picked another profile / liability than the one a person set | 3 Unknown | `[REVIEW] AI suggests another client.` / `... another liability.` | staff; the row keeps the person's values |
| no profile | 3 Unknown | `Doc Organizer: <no_match_reason>.` (no client name, addressed to the company, name not in CRM, name shared by several clients, AI could not read the file) | staff |
| junk, `junk_retain_on` | 6 Retention | `Doc Organizer: junk (...).` (only when the row has no description) | nobody; staff can bring it back |
| junk, retain off or failed | 3 Unknown | `Doc Organizer: junk (...), not retained.` (only when the row has no description) | staff |
| `unsure` junk check | 3 Unknown | `Doc Organizer: looks like junk (...)` (only when the row has no description) | staff keep or retain it |
| bad file / 5th failed try | 3 Unknown | the bad-file reason / `Doc Organizer: could not finish this file after 5 tries.` (only when the row has no description) | staff |

`match_by` and the AI description come from `files.ai`, which cdszone2 writes during `classify_file`.
The tag is put in front of the AI description; the CRM cuts the description at 500 characters.

### Junk check

Runs in the organizer, never calls an LLM (`src/services/junk_file_service.py`):

- A file is **never junk** when its MIME type is a document type (`DOC_MIMES` in
  `src/doc_org_fields.py`: pdf, doc, docx, xls, xlsx, tif). Being the only file of an email does
  not protect a file: an email can hold nothing but junk. The learn job never marks a hash as `needed`: two client files are
  almost never byte-for-byte the same, so hash rules only record junk.
- A file is **junk** (no AI call) when:
  - it is a **small image**: the longest side is under `settings.junk.small_side` (200 px) **and** the
    file is under `settings.junk.small_size` (30 KB). Logos, tracking pixels and icons. Both must hold, so
    a small but real photo (big file) stays `needed`. An image the check cannot open is never small; or
  - the rule `file_hash:<sha256>:kind` is `active` with target `junk` and `set_by = "human"`
    (cdszone2 `POST /review/junk-files`); or
  - that rule is `active` junk made by the learn job (from Retention, see below) **and** this file's name
    extension is not in `settings.read_types`. A learned rule never makes a pdf or an image junk.
- Otherwise a score (small size, small image, auto name like `image001.png`, many sender domains,
  seen often) gives `unsure` at `settings.junk.score_min` or more, else `needed`. Only `needed` goes
  to cdszone2; an `unsure` file goes to status 3 for a person, so the AI is not paid for it.
- Retention (status 6) teaches junk only for types the AI cannot read (not in `read_types`, not a
  document type): staff also retain real client photos and PDFs (duplicates), so learning those
  would hide real files of other clients.

Each non-document file bumps the counters on its hash rule (`seen.files`, `seen.domains`), which
the learn job uses to propose junk candidates.

### Mongo collections (`cts-database`)

| Collection        | One document per | Organizer writes |
| ----------------- | ---------------- | ---------------- |
| `crm-doc-organizer-files`   | UnMappedDocument (`_id` = document id, lower-case) | sync fields, `file`, `check`, `crm_write` (live) / `crm_shadow` (shadow, never read by the learn job), `stage`, `attempts`; learn job: `truth`, `memory.label`, `memory.strength` |
| `crm-doc-organizer-rules`   | learned key (`<key_type>:<key_value>:<target_type>`) | hash counters; learn job rules with `set_by = "learner"` |
| `crm-doc-organizer-system`  | `document_job` doc | thresholds and versions (see below) |

Only three rule ids exist, the same in both repos:

| `_id` | `target.value` | Read by | Effect |
| ----- | -------------- | ------- | ------ |
| `file_hash:<sha256>:kind` | `junk` (`unknown` while it is only counters) | organizer junk check | `active` + `junk`: the file is junk, never sent to AI |
| `sender_domain:<domain>:category` | category UUID | cdszone2 `classify_file`, `golden_guess` | a hint in the prompt only, never overrides the AI |
| `sender_domain:<domain>:email_type` | `customer`, `creditor`, `law_firm`, `bank`, `marketing`, `system`, `unknown` | cdszone2 `classify_email` | sets the email type directly |

cdszone2 owns the `ai` and `memory.text/vector` fields and creates the indexes. Field names live in
`src/doc_org_fields.py`, a copy of cdszone2's module: change both repos together. No file bytes,
SSN or full account numbers are stored.

`files.keys.sender_email` / `sender_domain` (read by the hash counters, the learn job's domain
rules and cdszone2) were filled only by the email sync, so the organizer no longer writes them.
They stay empty until the email project writes them.

The organizer also stores `crm: {status, synced_at}` on each file. A run only takes a file seen
in the CRM queue within `FRESH_MINUTES`, so a file a human already handled is never set back to pending.
Each file is tried at most once per run and at most 5 times in total (`attempts`); a failed file is tried
again on the next run.

**Run lock.** Each organizer run takes a lease in `crm-doc-organizer-system` (`_id = "run_lock"`, held for
`RUN_MINUTES` + 5 minutes) and removes it when it ends. A run that starts while the lease is held logs
`run_skipped` and exits 0 without touching the CRM. A lease left by a run that died is taken over once
its `until` time has passed. The learn job does the same with `learn_lock` (`LEARN_LOCK_MINUTES`,
default 120; a `DRY_RUN=1` learn run takes no lock).

**Sync in shadow mode.** Shadow mode writes nothing to the CRM, so finished rows stay at status 0 at the
front of the oldest-first list. Pass 1 therefore keeps paging past pages whose rows are all finished in
Mongo (or out of tries) until it has read `SYNC_MAX_PAGES` pages that hold work, at most 50 pages per run.

### Settings (`crm-doc-organizer-system`, `_id = "document_job"`)

Read at the start of every run; created with these defaults when missing:

| Key | Default | Meaning |
| --- | ------- | ------- |
| `mode` | `shadow` | `shadow`: dry run. The CRM is only read (search, read row, preview, download); nothing is written (no pending, save, status, transfer or retain), but the AI is still called. What live mode would have written goes to `crm_shadow` on the file, and each skipped write is logged as `crm_write_skipped`. `live`: writes the CRM rows as in "CRM status after a run". A file a shadow run finished whose row is still in the CRM queue is taken again by the first live run that sees it (counted as `reopened_shadow`; the AI is asked again) |
| `junk_retain_on` | `false` | Move junk documents to Retention (status 6) in SSICRM, where staff can bring them back (live mode; in shadow mode `crm_shadow` only shows the retain). Off, or when the retain fails: junk goes to status 3 (Unknown) with the junk reasons. The organizer never deletes a document. Replaces `junk_delete_on`; cdszone2 `PUT /settings` does not accept the new key yet: set it in Mongo |
| `transfer_profile_only_on` | `false` | Let the organizer transfer a sure profile-only answer whose category has no liability (`NO_LIABILITY_CATEGORIES`: Bank Statements, POA, NPOA, WPOA, Form 1099, Other). cdszone2 `PUT /settings` does not accept this key yet: set it in Mongo |
| `workers` | `4` | Parallel workers in Pass 2 |
| `read_types` | `pdf, png, jpg, jpeg, gif, webp` | File name extensions the AI can read, read by the organizer and cdszone2. Other files skip the AI and go to status 3 (Unknown) |
| `rules_on` | `true` | Read by cdszone2 |
| `junk` | `score_min 6, small_size 30000, small_side 200, domain_min 10, seen_min 30` | `small_side` (px) and `small_size` (bytes) make the small-image junk rule; `seen_min` is the count for a junk candidate; the rest are `unsure` score thresholds |
| `learn` | `rule_right_min 3, domain_share_min 0.9, rule_wrong_max 1` | Learn job thresholds. `machine_users` (default `["doc organizer"]`): SSICRM users whose transfers are machine work. Optional `look_back_days` (default 3) sets the CRM window; at most 5000 rows per status and date column are read (`SCAN_LIMIT`). When a search hits the cap, the run still learns what it read, shows `transferred_hit_limit` / `removed_hit_limit` in the counts and exits 1 |
| `rule_version` | `0` | Bumped on every rule status change |

### Learn job

```bash
JOB=learn python src/main.py                  # every day at 12 AM PST
JOB=golden_check python src/main.py           # weekly, and before/after a prompt change
JOB=learn DRY_RUN=1 python src/main.py        # read and count only, writes nothing
```

`src/main.py` is the only entry point. Env `JOB` picks the job: `organizer` (default), `learn` or
`golden_check`; any other value prints `job_unknown` and exits 1. Every run prints a `job_start`
line with the job name first.

- **compare_with_crm** searches `UnMappedDocument` for status 4 (Transferred) by `transferredAt` only,
  from `look_back_days` before the run started until the run start, and compares each file the organizer knows with the AI result. A file with no AI answer (it went to
  Unknown) is learned too: its AI fields count as empty, so its truth is `strong`.
  A different answer is a `strong` truth. The same answer is `strong` when a human transferred it
  (`transferredByName` not in `learn.machine_users`), and `weak` when a machine user transferred it,
  or when nobody is named and the organizer saved it itself (`crm_write.action = "saved"`), so the AI
  never learns from its own untouched answers. `truth.by` keeps `human`, `machine` or `unknown`. Rules and memory use `strong` truth only. If a
  search row has no profile and no category, the file is skipped (`truth_skipped_empty`); SSICRM has no GET by id.
  A truth set by a human through cdszone2's review endpoint (`source = "review_api"`) is never
  replaced; those files are counted in `truth_kept_review`.
  The CRM search cannot filter by `modifiedAt` (it is only a sort column), so a Processed (status 2)
  row a person changed is learned once it is transferred; a different answer is then a `strong` truth
  even when `DOC ORGANIZER` moved it.
- **label_memory** copies the truth to `memory.label` for cdszone2's retrieval memory.
- **make_rules** promotes `sender_domain → category` rules (share ≥ `domain_share_min`) after
  `rule_right_min` strong truths with no wrong result, and disables them when the share drops or
  they are wrong more than `rule_wrong_max` times. It never learns a `file_hash → category` rule
  (two client files are almost never the same bytes), and never a
  `sender_email → profile` rule: a client can cancel a profile and sign up again with the same
  email, so cdszone2 looks the sender's active profile up in SQL on every email.
  Today this step finds nothing: nobody writes `files.keys.sender_domain` (see above), so no domain
  rule is made until the email project writes it.
- **update_hash_kinds** searches status 6 (Retention) created or retained (`retentionAt`) in the window.
  A retained file whose name extension is not in `settings.read_types` and whose MIME type is not a
  document type makes its non-active hash rule `active` + `junk` (`hash_junk_from_removed`), except
  rules set by a human. Retained files of a read type or document type are skipped and counted in
  `removed_read_type`. The organizer uses such a learned rule only for files whose type is also not in
  `read_types`. Then a hash seen `seen_min` (30) times or more whose bytes were never kept for a client
  (no file with that hash has `truth.profile_id`) becomes a junk **candidate** (`hash_junk_candidates`)
  for a person to approve through cdszone2.
- The learner never changes a rule with `set_by = "human"`.
- The code does not check the clock: the scheduler decides when a job runs. Schedule
  `JOB=learn` with cron `0 0 * * *` in time zone `America/Los_Angeles` (12 AM Pacific; it follows
  daylight saving time). In UTC that is `0 8 * * *` in winter and `0 7 * * *` in summer.
- A learn run takes the `learn_lock` lease (see "Run lock"), so a second run that starts meanwhile exits 0
  without doing anything. Still keep the learn Cloud Run Job at `--tasks=1 --parallelism=1`. Any failure
  exits 1, so alert on the scheduler's job-failure signal.
- Each run prints one JSON line (`learn_done` / `golden_check_done`) with counts and the error count; nothing is stored in Mongo.

### Logs

One JSON line per file: `file_id, mail_id, verdict, route, confidence, decision_by, ms, error_type`.
No bodies, no account numbers, no download URLs.

## Project structure

```
crm-document-organizer/
├── src/
│   ├── main.py                              # Only entry point; env JOB = organizer | learn | golden_check
│   ├── learn_job.py                         # Learn job and golden check (called from main.py)
│   ├── constant.py                          # GCP secret names + URLs (env, production default)
│   ├── doc_org_fields.py                    # Shared doc_org_* names (copy of cdszone2's module)
│   ├── start_up.py                          # Loads secrets from GCP Secret Manager
│   └── services/
│       ├── __init__.py                      # Re-exports the public service classes
│       ├── crm_service.py                   # SSICRMService – SSICRM REST client + payload mapping
│       ├── cdszone_services.py              # CDSZone2Service – cdszone2 organizer v2 client
│       ├── crm_organizer_scheduler.py       # DocOrgFlow – sync pass + worker pass
│       ├── doc_org_store.py                 # DocOrgStore – Mongo reads/writes, to-do list
│       ├── doc_org_learn_service.py         # DocOrgLearnService – truth, labels, rules, golden check
│       ├── junk_file_service.py             # Junk check (no AI)
│       └── gcloud_service.py                # GoogleCloudServices – Secret Manager client
├── tests/                                   # pytest (mongomock, HTTP faked)
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── requirements-dev.txt                     # test-only packages
└── README.md
```

## Configuration

Credentials are read from **GCP Secret Manager** at startup (`src/start_up.py`). There is no
`config.ini` and no credential environment variable.

| Secret (`src/constant.py` → `GCP_SECRET`) | Secret Manager name              | Format          |
| ----------------------------------------- | -------------------------------- | --------------- |
| `SSICRM_LOGIN`                            | `ssicrm-login-cred-docorganizer` | `user:password` |
| `CDS_LOGIN`                               | `cdszone2-auth-api-cred`         | `user:password` |
| `MONGO_URI`                               | `MONGO-URI-CRM-DOCUMENT-ORGANIZER` | Mongo connection string |

Only the first `:` splits the value, so the password may contain `:`.

Non-secret values live in `src/constant.py` → `APP_SETTING`. The two URLs default to production and
can be set with the env variables of the same name; the run prints them in `run_targets`. No environment
variable overrides the Mongo database, the prefix or the secret names:

| Setting    | Default                                          |
| ---------- | ------------------------------------------------ |
| `SSICRM_URL` | `https://ssiapi.com/api`                       |
| `CDS_V2_URL` | `https://api.cdszone2.com/api/organizer/v2`      |
| `MONGO_DB`   | `cts-database`                                   |
| `DOC_ORG_PREFIX` | `crm-doc-organizer-`                                   |

### Environment variables

| Variable                         | Purpose                                                        |
| -------------------------------- | -------------------------------------------------------------- |
| `GCP_PROJECT`                    | Project holding the secrets (`320354900727` = `polling-apps`); required |
| `GOOGLE_APPLICATION_CREDENTIALS` | Service account key path, local runs only                      |
| `PER_DOC_SLEEP_SECS`             | Delay between documents (per worker in the organizer, per golden item in the learn job), default `0.8` seconds |
| `RUN_MINUTES`                    | Time box for one run, default `10` |
| `SYNC_MAX_PAGES`                 | Pass 1: pages of 100 unmapped documents (oldest first) with work per run, default `5` = at most 500 new files; every run starts again from the first page and passes over pages that are all finished (at most 50 pages) |
| `LEARN_LOCK_MINUTES`             | How long a learn run holds `learn_lock`, default `120` |
| `SSICRM_URL`                     | SSICRM API base URL, default production `https://ssiapi.com/api` |
| `CDS_V2_URL`                     | cdszone2 organizer v2 base URL, default production `https://api.cdszone2.com/api/organizer/v2` |
| `FRESH_MINUTES`                  | Take only files seen in the CRM queue this recently, default `60` |
| `JOB`                            | `organizer` (default), `learn` or `golden_check` |
| `DRY_RUN`                        | `1`: `learn` / `golden_check` read and count only (the organizer ignores it) |

The service account `crm-document-organizer@polling-apps.iam.gserviceaccount.com` has
`roles/secretmanager.secretAccessor` on all three secrets. Locally, use its key file
`crm-document-organizer-gcp-secret.json` in the repo root (**gitignored**, never commit it).

## Prerequisites

- [Python](https://www.python.org/downloads/) 3.12
- [pip](https://pip.pypa.io/en/stable/installation/)
- Network access to SSICRM and CDS Zone 2, plus valid credentials for both
- (Optional) [Docker](https://docs.docker.com/get-docker/) for containerized runs

## Running locally

```bash
# 1. Install dependencies (use a virtual environment)
python -m venv venv
venv\Scripts\activate        # Windows
# source venv/bin/activate   # macOS / Linux
pip install -r requirements.txt

# 2. Point to GCP (service account key in the repo root)
set GCP_PROJECT=320354900727
set GOOGLE_APPLICATION_CREDENTIALS=crm-document-organizer-gcp-secret.json
# export GCP_PROJECT=320354900727                                          # macOS / Linux
# export GOOGLE_APPLICATION_CREDENTIALS=crm-document-organizer-gcp-secret.json

# 3. Run the job
python src/main.py                 # organizer
# JOB=learn DRY_RUN=1 python src/main.py   # learn job, read-only (set JOB / DRY_RUN like above on Windows)
```

Every run first prints a `run_targets` line (GCP project, SSICRM / cdszone2 URLs, Mongo DB,
secret names) so you can check where it reads and writes. The organizer prints one JSON line per file and an `organizer_run_done` summary.

## Running against staging

The URLs default to production: set `SSICRM_URL` and `CDS_V2_URL` to point a run at staging or a local
cdszone2, and check the `run_targets` line the run prints first. The Mongo database and secret names are
hard-coded in `src/constant.py`: to change those, edit `APP_SETTING` / `GCP_SECRET` in your working copy
only, and **never commit** that change. cdszone2 staging must use the same
Mongo database as the organizer (it reads `document_job` and writes the `ai` / `memory` fields there).

```powershell
$env:GCP_PROJECT = "<staging project>"            # or keep 320354900727
$env:GOOGLE_APPLICATION_CREDENTIALS = "crm-document-organizer-gcp-secret.json"
$env:RUN_MINUTES = "2"; $env:SYNC_MAX_PAGES = "1"
python src/main.py
$env:JOB = "learn"; $env:DRY_RUN = "1"; python src/main.py
$env:DRY_RUN = ""; python src/main.py
$env:JOB = "golden_check"; python src/main.py
```

Stop on the first line if `run_targets` shows a production URL or database.

## Running tests

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q tests
```

Tests use mongomock and fake SSICRM / cdszone2 clients; they never call a real service. To run
them against real Mongo, point `TEST_MONGO_URI` at a **local throwaway** server (only `localhost`
/ `127.0.0.1` is accepted; each test uses its own database and drops it):

```bash
docker run -d --rm --name doc-org-test-mongo -p 127.0.0.1:27117:27017 mongo:7
TEST_MONGO_URI=mongodb://127.0.0.1:27117 python -m pytest -q tests
docker stop doc-org-test-mongo
```

## Running with Docker

```bash
# Build and run; the container exits when the run completes
docker-compose up --build
```

`docker-compose.yml` sets `GCP_PROJECT` and points `GOOGLE_APPLICATION_CREDENTIALS` at the
key file mounted through `.:/code`, so the key must exist in the repo root.

The image is built for `linux/amd64` on `python:3.12.7` and runs `python ./src/main.py`.
Port `5679` is exposed for remote debugging via `debugpy` (see below).

## Deployment

The image is published to Google Artifact Registry:

```bash
docker build -t crm-document-organizer .
docker tag crm-document-organizer us-west2-docker.pkg.dev/polling-apps/core/crm-document-organizer:latest
docker push us-west2-docker.pkg.dev/polling-apps/core/crm-document-organizer:latest
```

Schedules for the same image: the organizer every 3 hours (`python ./src/main.py`, the image
default, `JOB` unset or `organizer`, cron `0 */3 * * *`), the learn job every day at 12 AM PST
(`JOB=learn`, cron `0 0 * * *` in time zone `America/Los_Angeles`), and the golden check weekly
(`JOB=golden_check`). All three run the same command; only the `JOB` env var differs.

Run the pushed image on a scheduler (e.g. Cloud Run Jobs) as the
`crm-document-organizer@polling-apps.iam.gserviceaccount.com` service account. `GCP_PROJECT` is
set in the Dockerfile; no key file is needed there.

Set the organizer job's task timeout well above `RUN_MINUTES` (production: 2 hours). Workers stop
taking files at the time box but finish the file in hand; a task killed mid-file leaves that CRM
row at status 1 (pending), which no run picks up again.

## Remote debugging

`debugpy` is bundled and the container exposes port `5679`. To debug:

1. In your working copy, uncomment `debugpy.listen(...)` and `debugpy.wait_for_client()` at the
   bottom of `src/main.py` (the job then waits for a debugger before running). **Never commit**
   this change: on Cloud Run the job would hang waiting for a debugger.
2. Start the container (`docker-compose up --build`).
3. Attach using the **"Python: Remote Attach"** configuration in `.vscode/launch.json`.
