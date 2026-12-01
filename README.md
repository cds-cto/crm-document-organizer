# CRM Document Organizer

A batch job that classifies and organizes **unmapped documents** in SSICRM.

For each unmapped document, the job downloads the file, sends it to the
[CDS Zone 2](https://cdszone2.com) organizer service for classification, and writes the
resulting title, category, profile, and liability back into SSICRM. Documents that fail
anywhere in the pipeline are returned to the unmapped queue so they can be retried on a
later run.

The job processes unmapped work for a fixed time box and then exits — it is designed to be
run on a schedule (e.g. a cron job or a Cloud Run / Kubernetes scheduled task), not as a
long-running service. The same image also runs a nightly **learn job**
(`python src/learn_main.py`) that turns what humans finally kept in SSICRM into rules.

Two flows ship in the image. `ORGANIZER_FLOW` picks one:

| `ORGANIZER_FLOW` | Flow |
| ---------------- | ---- |
| `v2` (default)   | Email-first flow with a Mongo work queue, parallel workers, junk check without AI, cdszone2 `/api/organizer/v2` (below) |
| `v1`             | The old sequential loop and cdszone2 `/api/organizer/process` (rollback only; see [v1 flow](#v1-flow-rollback)) |

## Doc organizer v2

```
crm-document-organizer (every 5 min, RUN_MINUTES time box)        cdszone2 /api/organizer/v2
Pass 1  page UnMappedMail/search + UnMappedDocument/search (300/page)
        bulk upsert crm-doc-organizer-emails / crm-doc-organizer-files (idempotent)
Pass 2  N workers (settings.workers), each with its own HTTP sessions:
        lease a file in Mongo + set CRM pending
        preview -> download -> sha256 + size / image size / pdf pages
        junk check (hash rule + score, no AI)
          junk          -> shadow: record only | live + junk_delete_on: DELETE in SSICRM
          needed/unsure -> POST /email/classify (once per email) ──────► email type / profile
                           POST /file/classify (multipart file, file_id, mail_id) ► v1 fields +
                                                                           confidence / route / decision_by
                           shadow: save like v1 | live: save when route is auto / auto_sample,
                           leave "review" files in the CRM queue
        on any failure: stage=failed, last_error, clear pending (retried later, max 5 tries)

learn job (nightly, python src/learn_main.py)
        compare_with_crm -> truth | label_memory | make_rules | update_hash_kinds
        --golden (weekly): POST /golden/guess per golden file -> accuracy run row
```

### Junk check

Runs in the organizer, never calls an LLM (`src/services/junk_file_service.py`):

- A file is **never junk** when its MIME type is a document type (`DOC_MIMES` in
  `src/doc_org_fields.py`: pdf, doc, docx, xls, xlsx, tif), it is the only file of its email (or it
  did not come from an email), or its hash rule says `ever_kept_by_human` / active `needed`.
- A file is **junk** only when the rule `file_hash:<sha256>:kind` is `active` with target `junk`.
  Only a human promotes a junk candidate to `active`.
- Otherwise a score (small size, small image, auto name like `image001.png`, many sender domains,
  seen often) gives `unsure` at `settings.junk.score_min` or more, else `needed`. Both go to cdszone2.

Each non-document file bumps the counters on its hash rule (`seen.files`, `seen.domains`), which
the learn job uses to propose junk candidates.

### Mongo collections (`cts-database`)

| Collection        | One document per | Organizer writes |
| ----------------- | ---------------- | ---------------- |
| `crm-doc-organizer-emails`  | UnMappedMail (`_id` = mail id, lower-case) | sync fields, `file_count`, `check`, `stage` |
| `crm-doc-organizer-files`   | UnMappedDocument (`_id` = document id, lower-case) | sync fields, `keys`, `file`, `check`, `crm_write`, `stage`, lease; learn job: `truth`, `memory.label`, `memory.strength`, `next_check_at` |
| `crm-doc-organizer-rules`   | learned key (`<key_type>:<key_value>:<target_type>`) | hash counters; learn job rules with `set_by = "learner"` |
| `crm-doc-organizer-system`  | `settings` doc + one `run` row per organizer / learn / golden run (90-day TTL) | run rows, learn lock |

cdszone2 owns the `ai` and `memory.text/vector` fields and creates the indexes. Field names live in
`src/doc_org_fields.py`, a copy of cdszone2's module: change both repos together. No file bytes,
SSN, full account numbers or full email bodies are stored (subject ≤ 200 chars, masked body excerpt
≤ 300 chars, digit runs of 5+ become `#`).

The organizer also stores `crm: {status, synced_at}` on each file. A worker only leases a file seen
in the CRM queue within `FRESH_MINUTES`, so a file a human already handled is never set back to pending.

### Settings (`crm-doc-organizer-system`, `_id = "settings"`)

Read at the start of every run; created with these defaults when missing:

| Key | Default | Meaning |
| --- | ------- | ------- |
| `mode` | `shadow` | `shadow`: record every verdict, delete nothing, save every classified file like v1. `live`: follow `route` and `junk_delete_on` |
| `junk_delete_on` | `false` | Live mode only: delete junk documents in SSICRM |
| `workers` | `4` | Parallel workers in Pass 2 |
| `rules_on` | `true` | Read by cdszone2 |
| `junk` | `score_min 6, small_size 30000, small_side 200, domain_min 10, seen_min 30` | Junk score thresholds |
| `learn` | `rule_right_min 3, domain_share_min 0.9, rule_wrong_max 1, no_change_days 7, lock_until null` | Learn job thresholds and lock |
| `rule_version` | `0` | Bumped on every rule status change |

### Learn job

```bash
python src/learn_main.py             # nightly (02:00 ET): truth -> memory -> rules -> hash kinds
python src/learn_main.py --golden    # weekly, and before/after a prompt change
python src/learn_main.py --dry-run   # read and count only, writes nothing
```

- **compare_with_crm** reads files whose `next_check_at` is due and their current SSICRM state
  (`GET /UnMappedDocument/{id}`). A difference from the AI result is a `strong` truth; no change
  for `no_change_days` on a finished document is a `weak` one. Documents still in the queue
  (status 0/1) are checked again the next day.
- **make_rules** promotes `sender_email → profile`, `sender_domain → category` (share ≥
  `domain_share_min`) and `file_hash → category` rules after `rule_right_min` strong truths with no
  wrong result, and disables them when the sender maps to more than one profile or is wrong more
  than `rule_wrong_max` times.
- **update_hash_kinds** marks a hash whose file ended up mapped to a profile as `needed` forever
  (`ever_kept_by_human`), and proposes busy, mostly-`unsure` hashes as junk **candidates**.
- The learner never changes a rule with `set_by = "human"`.
- It holds `settings.learn.lock_until` (3 h). A second start while the lock is held prints
  `learn_skipped` and exits 0. Any failure exits 1, so alert on the scheduler's job-failure signal.
- Every run writes a `type = run` row (`kind = learn` or `golden_check`) with counts and errors.

### Logs

One JSON line per file: `file_id, mail_id, verdict, route, confidence, decision_by, ms, error_type`.
No bodies, no account numbers, no download URLs.

## v1 flow (rollback)

```
SSICRM                          CDS Zone 2                     SSICRM
  │                                 │                             │
  ├─ search unmapped documents      │                             │
  │                                 │                             │
  └─ for each document:             │                             │
        ├─ mark as "pending" ───────┼──────────────────────────► │
        ├─ get preview/download URL │                             │
        ├─ download file            │                             │
        ├─ POST file ───────────────► classify (title, category,  │
        │                              profileId, liabilityId)     │
        ├─ save classification ──────┼──────────────────────────► │
        └─ on failure: clear pending ┼──────────────────────────► │ (back to queue)
```

Pipeline steps (`DocumentProcessingFlow.process_all_unmapped`):

1. **Search** – `POST /UnMappedDocument/search` returns up to 300 documents with `status = 0`.
2. **Mark pending** – each document is set to `status = 1` (pending) before processing so it
   is not picked up by a concurrent run.
3. **Preview** – `POST /UnMappedDocument/{id}/preview` returns a temporary download URL.
4. **Download** – the file is streamed into memory; filename and MIME type are derived from
   the response headers (falling back to the URL path / `mimetypes`).
5. **Junk check** – the SHA-256 of the file bytes (lowercase hex) is looked up as `_id` in the
   Mongo collection `crm-doc-orgainzer-attachment_hashes` (`cts-database`). If the row has
   `kind = junk` and `status = active`, the document is deleted with
   `DELETE /UnMappedDocument/{id}` and never sent to CDS. `candidate` rows are not deleted. If the
   Mongo lookup fails, the document is processed normally (nothing is deleted).
6. **Classify** – the file is posted as multipart `file` to the CDS organizer endpoint with
   HTTP Basic Auth. CDS returns `status`, `title`, `category_uuid`, `ProfileId`, and
   `LiabilityId`.
7. **Save** – when CDS returns HTTP 200, the normalized fields are written back via
   `PUT /UnMappedDocument/{id}`.
8. **Recover** – if CDS fails, the save fails, or the junk delete fails, the document's pending flag is cleared so it
   returns to the unmapped queue for a future run.

A short configurable sleep (`PER_DOC_SLEEP_SECS`, default `0.8s`) is applied between
documents to avoid hammering the upstream services.

## Project structure

```
crm-document-organizer/
├── src/
│   ├── main.py                              # Organizer entry point (ORGANIZER_FLOW v2 / v1)
│   ├── learn_main.py                        # Learn job entry point (--golden, --dry-run)
│   ├── constant.py                          # GCP secret names + fixed URLs
│   ├── doc_org_fields.py                    # Shared doc_org_* names (copy of cdszone2's module)
│   ├── start_up.py                          # Loads secrets from GCP Secret Manager
│   └── services/
│       ├── __init__.py                      # Re-exports the public service classes
│       ├── crm_service.py                   # SSICRMService – SSICRM REST client + payload mapping
│       ├── cdszone_services.py              # CDSZone2Service – cdszone2 v1 + v2 client
│       ├── crm_organizer_scheduler.py       # DocOrgFlow (v2) and DocumentProcessingFlow (v1)
│       ├── doc_org_store.py                 # DocOrgStore – Mongo reads/writes, lease, lock, run rows
│       ├── doc_org_learn_service.py         # DocOrgLearnService – truth, labels, rules, golden check
│       ├── junk_file_service.py             # Junk check (no AI) + v1 hash lookup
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

Fixed, non-secret values live in `src/constant.py` → `APP_SETTING`:

| Setting    | Value                                            |
| ---------- | ------------------------------------------------ |
| `SSICRM_URL` | `https://ssiapi.com/api`                       |
| `CDS_URL`    | `https://api.cdszone2.com/api/organizer/process` (v1) |
| `CDS_V2_URL` | `https://api.cdszone2.com/api/organizer/v2`      |
| `MONGO_DB`   | `cts-database`                                   |
| `DOC_ORG_PREFIX` | `crm-doc-organizer-`                                   |
| `JUNK_HASH_COLLECTION` | `crm-doc-orgainzer-attachment_hashes` (v1 only) |

### Environment variables

| Variable                         | Purpose                                                        |
| -------------------------------- | -------------------------------------------------------------- |
| `GCP_PROJECT`                    | Project holding the secrets (`320354900727` = `polling-apps`); required |
| `GOOGLE_APPLICATION_CREDENTIALS` | Service account key path, local runs only                      |
| `PER_DOC_SLEEP_SECS`             | Delay between documents (per worker in v2, per golden item in the learn job), default `0.8` seconds |
| `ORGANIZER_FLOW`                 | `v2` (default) or `v1` (rollback to the old loop)              |
| `RUN_MINUTES`                    | v2 time box for one run, default `4` (keeps a 5-minute schedule from overlapping) |
| `SYNC_MAX_PAGES`                 | v2 Pass 1: pages of 300 per list per run, default `20`; paging resumes next run |
| `FRESH_MINUTES`                  | v2: lease only files seen in the CRM queue this recently, default `60` |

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
python src/learn_main.py --dry-run # learn job, read-only
```

v2 prints one JSON line per file and an `organizer_run_done` summary. v1 prints a per-document
progress log and a JSON summary of every processed document.

## Tests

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

Schedules for the same image: the organizer every 5 minutes (`python ./src/main.py`, the image
default), the learn job nightly at 02:00 ET (`python ./src/learn_main.py`), and the golden check
weekly (`python ./src/learn_main.py --golden`).

Run the pushed image on a scheduler (e.g. Cloud Run Jobs) as the
`crm-document-organizer@polling-apps.iam.gserviceaccount.com` service account. `GCP_PROJECT` is
set in the Dockerfile; no key file is needed there.

## Remote debugging

`debugpy` is bundled and the container exposes port `5679`. To debug:

1. Uncomment the `debugpy.listen(...)` / `wait_for_client()` lines in `src/main.py`.
2. Start the container (`docker-compose up --build`).
3. Attach using the **"Python: Remote Attach"** configuration in `.vscode/launch.json`.
