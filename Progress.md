# Progress: document bot fixes (crm-document-organizer)

**Goal.** The document bot opens about 1,370 "Review Uploaded Document" (RUD) tasks a month, all with blank Details, and 41% of documents end as Unknown. This work makes every task useful, fixes the bugs that stop the bot from writing anything, closes the open Zone 2 endpoint, stops errors from being saved as Unknown, and lets the bot update Bank Statement balances itself behind an on/off switch that defaults to off. It touches three repos; this file covers the organizer, which sends each document to Zone 2 and saves the answer back to SSICRM.

| | |
|---|---|
| Branch | `fix/doc-bot-review-tasks` (never pushed or merged by the assistant) |
| Base commit | `86ca993` (`origin/develop`, "Update README.md") |
| Part A (fixes in the transferrer and organizer) | **Done** (the organizer's only item is C11) |
| Part B (cdszone2) | **Done** (Z1, the API login, dropped at An's request; see `../cdszone2/Progress.md`) |
| Part C (Bank Statements, in the transferrer) | **Done**, except that the back-test tool (C1) has not been run on real data (see the transferrer's `Progress.md`) |
| Your follow-up message | **Done** for this repo (only this file applies here) |
| Last updated | 2026-11-23 |
| Other repos | `../crm-document-transferrer/Progress.md` and `../cdszone2/Progress.md` (same branch name) |

Tests: all 23 passed when they were removed. They used made-up data and fakes only: nothing ever called SSICRM or Zone 2, and the tests never read the real `config.ini`. The tests added for this work were removed in the last commit of this branch (see "Not done").

Commit hashes are filled in by a `docs: update Progress.md` commit at each checkpoint, because a commit cannot contain its own hash. Hashes are as of checkpoint 3.

---

## C11: Save the Zone 2 summary on the document in SSICRM

- **Status:** done
- **Problem:** Zone 2 already returns a `description` (a short summary of the document, 376 characters at most in the last 30 days). The organizer threw it away when it tidied up Zone 2's answer (`normalize_payload`), and always saved the document with an empty description.
- **Change:** `normalize_payload` (`cdszone_services.py`) keeps `description`; `process_document` (`crm_organizer_scheduler.py`) passes it on; `save_changes` (`crm_service.py`) takes a `description` (default empty) and sends it. A missing or null description still saves an empty one, exactly as before. A description over 500 characters is cut before it is sent: the first 497 characters (a space left at the cut is dropped), then `...`, so the saved text is never longer than 500. SSICRM refuses a longer one (the limit is in the CRM code, `UnMappedDocumentUpdateModel`: description at most 500). The cut is in `save_changes`, so every caller is covered. Login, search, pending and retry logic are untouched. Also added `requirements-dev.txt` (pytest, plus a line that includes the normal requirements) and a `tests/` folder whose `conftest.py` points the config loader at an empty temporary file before anything is imported, so tests can never load the real `config.ini` (a test proves it). A fake CRM and a fake Zone 2 never open a connection.
- **Staff will see:** The document in SSICRM now has the Zone 2 summary as its description. Until cdszone2's Part B is deployed that summary can contain a full account number and the last four digits of an SSN, so deploy cdszone2 first.
- **Switch:** none, always on.
- **Tests:** 23 (14 from the first commit, 9 for the length limit: exactly 500 is kept, 501, 800 and 5,000 characters are cut, the cut with and without a space at the end, characters not bytes, only the description changes, and a long summary end to end). The summary reaches the save request end to end (fails on the old code); a missing or null summary still saves an empty one; the other fields are unchanged; a failed Zone 2 call still puts the document back to status 0 and a good one does not; the config isolation. (9 fail on the old code.)
- **Commits:** `9dbf2fc` fix: carry the Zone 2 summary into the saved document description (C11); `70bbd1f` fix: keep the saved description within the CRM's 500-character limit (C11)

## Docs: this file

- **Status:** done
- **Problem:** You needed a plain-English record of everything done, to read before deploying.
- **Change:** This file, kept up to date with each work item; hashes are filled in at each checkpoint.
- **Staff will see:** nothing.
- **Switch:** none.
- **Tests:** none (documentation only).
- **Commits:** `298c018` docs: add Progress.md for the doc bot fixes; `e5ad2de` and `70d5dda` docs: update Progress.md (checkpoints 1 and 2); `a58cd55` docs: record the facts confirmed in the CRM code

---

## Changes to my brief

- `save_changes` takes `description` as an optional last argument that defaults to empty, so any other caller behaves as before. A null description is saved as empty text.
- `requirements-dev.txt` starts with `-r requirements.txt` so one install gives you everything; `requirements.txt` itself was not changed.
- The test setup also removes the organizer's own environment settings (URLs and logins) so no test can point at a real service.
- The 500-character cut was not in the original brief; it comes from the CRM facts you sent (SSICRM refuses a longer description). The title also has a limit (200 characters). I did not change titles because you only asked about the description; Zone 2 titles have not been seen near that length.

## Confirmed in the CRM code

You read the CRM backend (`ssicrm.api`, master `134e9499`) and sent me these facts. I did not open the backend myself. They are no longer assumptions. The ones about tasks and liabilities are in the transferrer's `Progress.md`; these are the ones that apply here.

- **Saving a document** (`UnMappedDocumentUpdateModel`): the description is at most 500 characters and the title at most 200. The organizer cuts a longer description (C11); it does not cut titles.
- **Transferring a document** copies its description onto the filed document, so the Zone 2 summary this repo saves is what ends up on the filed document.

## Confirm in shadow

Nothing in the tests can prove these; check them on real documents.

- That staff can see the saved description. The CRM code accepts it (up to 500 characters) and copies it onto the filed document when the document is transferred, so look at a few real filed documents to see that the summary shows where staff expect it.
- With cdszone2's Part B, a document that fails three times comes back as a normal answer: status 3, an empty category and the title "Processing failed 3 times - map manually". That SSICRM accepts that save, and shows it as an Unknown document to map by hand.
- That a 503 from Zone 2 still puts the document back in the queue (it is a non-200 answer, which the organizer already handles).

## Before deploying

- **Secrets and access.** Nothing new to install or change. The organizer's own login settings are untouched (the cdszone2 API login, Z1, was dropped).
- **Password to rotate.** The MongoDB password that was in the transferrer's docs (see the transferrer's `Progress.md`). It was not found in this repo.
- **Deploy order.** (1) cdszone2, (2) the organizer, (3) the transferrer. cdszone2 first because it removes full account numbers and SSN digits from the summary this repo now saves into SSICRM.
- **Switch values to start with.** None in this repo.

## Not done

- Nothing for Part C in this repo. In the transferrer, the back-test tool (C1) is built but has not been run on real data.
- The organizer still puts a document back in the queue on any non-200 answer from Zone 2, with no limit (one document was processed 202 times). You asked me not to change that here; cdszone2's Part B adds the "after 3 failures, stop" rule on its side.
- The tests added for this work (`tests/conftest.py`, `tests/fakes.py`, `tests/test_config_isolation.py`, `tests/test_save_description.py`) and `requirements-dev.txt` were removed from `fix/doc-bot-review-tasks` in its last commit, "chore: remove the tests added for the doc bot fixes". The full copy, tests included, is on the local branch `fix/doc-bot-review-tasks-tests` (not pushed), which ends at `1256e0b`. To run the tests: `git checkout fix/doc-bot-review-tasks-tests`, `pip install -r requirements-dev.txt`, then `python -m pytest`.
