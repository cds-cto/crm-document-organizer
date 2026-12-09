import json
import os
import queue
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from doc_org_fields import AUTO_SAMPLE, DOC_MIMES, JUNK, JUNK_REMOVED, NEEDS_REVIEW, NO_LIABILITY_CATEGORIES, SAVE_ROUTES, SAVED, SENT_TO_AI, UNSURE, clean_id
from services.cdszone_services import CDSZone2Service
from services.crm_service import PAGE_SIZE, PENDING_TITLE, PROCESSED, REMOVED, UNKNOWN, UNMAPPED, FileTooBig, ShadowCRM, SSICRMService, read_document_row
from services.doc_org_store import MAX_ATTEMPTS, DocOrgStore, now_utc
from services.junk_file_service import check_file, get_file_info, get_file_type, is_read_type

URL_TEXT = re.compile(r"https?://\S+")
RUN_LOCK = "run_lock"
# The lease outlives RUN_MINUTES by this much: a worker finishes the file it is on after the deadline
# (the cdszone2 call alone may take 3 minutes).
LOCK_EXTRA_MINUTES = 5
# Pass 1 never reads more pages than this in one run, whatever SYNC_MAX_PAGES says.
SYNC_HARD_MAX_PAGES = 50


def short_error(error: Exception) -> str:
    """Type + message, with URLs (signed download links) removed. Never a payload."""
    return f"{type(error).__name__}: {URL_TEXT.sub('<url>', str(error))}"[:300]


OTHER_CLIENT = "AI suggests another client"
OTHER_LIABILITY = "AI suggests another liability"
# cdszone2 match_by when the profile came only from the sender of the file's mail
SENDER_ONLY_MATCH = "email_profile"
NO_MATCH_NOTES = {
    "no_client_name": "no client name on the document",
    "addressed_to_company": "addressed to the company",
    "name_not_in_crm": "name not in CRM",
    "name_shared": "name shared by several clients",
    "pdf_password_protected": "PDF has a password",
    "unreadable": "AI could not read the file",
}
NO_MATCH_NOTE = "no client found"
OUT_OF_TRIES_NOTE = f"Doc Organizer: could not finish this file after {MAX_ATTEMPTS} tries."


def keep_crm_profile(result: dict, crm_profile: Optional[str], crm_liability: Optional[str]) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Profile and liability to save, and the clash (OTHER_CLIENT / OTHER_LIABILITY / None).
    A profile or liability a person set on the row is never replaced: the AI's other answer stays only
    in Mongo (files.ai, written by cdszone2). The AI liability is dropped when it belongs to another client."""
    ai_profile, ai_liability = clean_id(result.get("ProfileId")), clean_id(result.get("LiabilityId"))
    other_client = bool(crm_profile and ai_profile and ai_profile != crm_profile)
    profile_id = crm_profile or ai_profile
    if crm_liability:
        liability_id = crm_liability
    else:
        liability_id = None if other_client else ai_liability
    if other_client:
        return profile_id, liability_id, OTHER_CLIENT
    if crm_liability and ai_liability and ai_liability != crm_liability:
        return profile_id, liability_id, OTHER_LIABILITY
    return profile_id, liability_id, None


def get_review_why(clash: Optional[str], match_by: Optional[str], confidence: Optional[float]) -> str:
    if clash:
        return clash
    text = f"match by {str(match_by or 'none').replace('_', ' ')}"
    return f"{text}, confidence {confidence:.2f}" if confidence is not None else text


def pick_crm_status(result: dict, profile_id: Optional[str], liability_id: Optional[str], category: Optional[str],
                    clash: Optional[str], match_by: Optional[str], can_transfer: bool) -> Tuple[int, Optional[str], bool]:
    """(CRM status, tag for the description, transfer it here). Status 2 keeps its v1 meaning:
    crm-document-transferrer moves every status-2 row with a liability and runs its document actions,
    so only a sure answer (auto / auto_sample, no clash) with an enrolled liability gets it, or a sure
    profile-only answer this run transfers itself. Every other row goes to status 3 with the reason."""
    if not profile_id:
        reason = NO_MATCH_NOTES.get(result.get("no_match_reason") or "", NO_MATCH_NOTE)
        return UNKNOWN, f"Doc Organizer: {reason}.", False
    if result.get("route") not in SAVE_ROUTES or clash:
        return UNKNOWN, f"[REVIEW] {get_review_why(clash, match_by, result.get('confidence'))}.", False
    sample_tag = "[SAMPLE]" if result.get("route") == AUTO_SAMPLE else None
    if liability_id:
        if str(result.get("status") or "").strip() == str(PROCESSED):
            return PROCESSED, sample_tag, False
        return UNKNOWN, "[REVIEW] liability not enrolled.", False
    if clean_id(category) not in NO_LIABILITY_CATEGORIES:
        missing = result.get("missing_liability")
        return UNKNOWN, f"[REVIEW] liability missing: {missing}." if missing else "[REVIEW] no liability found.", False
    if match_by == SENDER_ONLY_MATCH:
        # cdszone2 found no client in the file and used the mail sender's profile. A client can send
        # another person's paper, so a person checks it instead of a transfer with no review.
        return UNKNOWN, "[REVIEW] profile from the mail sender only, check the file.", False
    if can_transfer:
        return PROCESSED, sample_tag, True
    return UNKNOWN, "[REVIEW] profile only, transfer by hand.", False


def add_tag(tag: Optional[str], text: Optional[str]) -> Optional[str]:
    return " ".join(part for part in (tag, (text or "").strip()) if part) or None


class StepError(RuntimeError):
    """A CRM or cdszone2 call answered, but not with success."""


class BadFile(StepError):
    """The AI can never read this file: its type is not in settings.read_types, or cdszone2 answered
    422 (password-protected PDF, file type not supported) or 413 (bigger than cdszone2 accepts).
    Trying again cannot help, so the file is not retried and its CRM row goes to Unknown for a human.
    `note` is the short reason written to the CRM description, so the human knows why."""

    def __init__(self, message: str, note: str):
        super().__init__(message)
        self.note = note


BAD_FILE_HTTP = {413, 422}
BAD_FILE_NOTES = {
    "pdf_password_protected": "Doc Organizer: this PDF has a password, so the AI cannot read it.",
    "file_not_readable": "Doc Organizer: this file is damaged and cannot be opened.",
    413: "Doc Organizer: this file is too big for the AI to read.",
}
BAD_FILE_NOTE = "Doc Organizer: the AI cannot read this file type."


def get_bad_file_note(status: int, reason: Optional[str]) -> str:
    return BAD_FILE_NOTES.get(str(reason or "").strip().lower()) or BAD_FILE_NOTES.get(status) or BAD_FILE_NOTE


def get_crm_title(row_title: Optional[str], file_name: Optional[str]) -> Optional[str]:
    """The row's own title, or the file name when the row has none. An old organizer wrote the
    placeholder "Pending File" over the real title, so the placeholder counts as no title."""
    title = (row_title or "").strip()
    if not title or title.lower() == PENDING_TITLE.lower():
        return file_name or row_title
    return row_title


class RunCounts:
    """Counters shared by the worker threads."""

    def __init__(self):
        self.lock = threading.Lock()
        self.counts: Dict[str, int] = {}
        self.errors: List[Dict[str, str]] = []

    def add(self, name: Optional[str], n: int = 1):
        if not name:
            return
        with self.lock:
            self.counts[name] = self.counts.get(name, 0) + n

    def add_error(self, item_id: str, error: str):
        with self.lock:
            if len(self.errors) < 50:
                self.errors.append({"id": item_id, "error": error})


class DocOrgFlow:
    """
    v2 run, unmapped documents only: Pass 1 syncs unmapped documents into Mongo; Pass 2 splits the to-do files
    between N workers in code; each worker checks junk without AI and sends needed/unsure files to cdszone2 v2.
    Live mode saves the AI fields; only a sure answer with an enrolled liability goes to Processed (status 2).
    Review answers, files with no profile, junk-like (unsure) files, files the AI cannot read and files
    out of tries go to Unknown (status 3) with the reason in the description.
    Shadow mode (settings.mode != "live") is a dry run: the CRM is only read (ShadowCRM), and what live
    mode would have written goes to files.crm_shadow in Mongo.
    """

    def __init__(
        self,
        crm: SSICRMService,
        cds: CDSZone2Service,
        store: DocOrgStore,
        run_minutes: Optional[float] = None,
        sync_max_pages: Optional[int] = None,
        fresh_minutes: Optional[float] = None,
        per_doc_sleep_secs: Optional[float] = None,
    ):
        self.crm = crm
        self.cds = cds
        self.store = store
        self.run_minutes = run_minutes if run_minutes is not None else float(os.getenv("RUN_MINUTES", "10"))
        self.sync_max_pages = sync_max_pages if sync_max_pages is not None else int(os.getenv("SYNC_MAX_PAGES", "5"))
        self.fresh_minutes = fresh_minutes if fresh_minutes is not None else float(os.getenv("FRESH_MINUTES", "60"))
        self.per_doc_sleep_secs = per_doc_sleep_secs if per_doc_sleep_secs is not None else float(os.getenv("PER_DOC_SLEEP_SECS", "0.8"))

    def run_once(self) -> Dict[str, Any]:
        """One run, under the run lock: a second run that starts while this one works does nothing."""
        owner = uuid.uuid4().hex
        if not self.store.take_lock(RUN_LOCK, self.run_minutes + LOCK_EXTRA_MINUTES, owner):
            print(json.dumps({"event": "run_skipped", "reason": "another_run_holds_the_lock"}))
            return {"mode": None, "locked": True, "counts": {}, "errors": 0, "sync": {}}
        try:
            return self.run_locked()
        finally:
            try:
                self.store.release_lock(RUN_LOCK, owner)
            except Exception as e:
                print(json.dumps({"event": "release_lock_failed", "error": short_error(e)}))

    def run_locked(self) -> Dict[str, Any]:
        settings = self.store.get_settings()
        mode = str(settings.get("mode") or "shadow").strip().lower()
        deadline = now_utc() + timedelta(minutes=self.run_minutes)
        counts = RunCounts()
        is_live = mode == "live"
        sync = self.sync_all(deadline, counts, is_live)
        self.run_workers(settings, self.crm if is_live else ShadowCRM(self.crm), deadline, counts)
        return {"mode": mode, "counts": counts.counts, "errors": len(counts.errors), "sync": sync}

    # ------------------ Pass 1: sync ------------------
    def sync_all(self, deadline: datetime, counts: RunCounts, is_live: bool = False) -> Dict[str, Any]:
        """Unmapped documents only. A file that came from an email keeps its mail_id; cdszone2 finds
        the sender's profile in SQL from it. In live mode, files only a shadow run finished are taken again."""

        def save_and_log(rows: List[dict]) -> int:
            """Returns how many rows of this page still need work."""
            ids = [r.get("file_id") for r in rows]
            self.store.save_files(rows)
            reopened = self.store.reopen_shadow_files(ids) if is_live else 0
            if reopened:
                counts.add("reopened_shadow", reopened)
            self.log_skipped_files(rows, counts)
            return self.store.count_open_files(ids)

        return {"files": self.sync_pages("files", self.crm.search_unmapped_documents, read_document_row, save_and_log, deadline, counts)}

    def log_skipped_files(self, rows: List[dict], counts: RunCounts):
        """Still in the CRM unmapped list, but already finished here: say why it is skipped."""
        for f in self.store.find_done_files([r.get("file_id") for r in rows]):
            reason = "junk" if f.get("stage") == JUNK_REMOVED else "already_done"
            counts.add(f"skipped_{reason}")
            print(json.dumps({"event": "file_skipped", "reason": reason, "file_id": f["_id"], "mail_id": f.get("mail_id"), "stage": f.get("stage")}))

    def sync_pages(self, name: str, search, read_row, save, deadline: datetime, counts: RunCounts) -> Dict[str, int]:
        """Every run reads from the first page: a row leaves the unmapped list once its status changes.
        A page whose rows are all finished here does not count toward SYNC_MAX_PAGES: in shadow mode nothing
        is written to the CRM, so finished rows stay at the front of the list and would hide every new file.
        Stops after SYNC_MAX_PAGES pages with work, SYNC_HARD_MAX_PAGES pages in all, the last page or the deadline."""
        start, pages, work_pages = 0, 0, 0
        try:
            while work_pages < self.sync_max_pages and pages < SYNC_HARD_MAX_PAGES and now_utc() < deadline:
                rows = search(start=start, length=PAGE_SIZE)
                if save([read_row(r) for r in rows]):
                    work_pages += 1
                counts.add(name, len(rows))
                pages += 1
                if len(rows) < PAGE_SIZE:
                    break
                start += len(rows)
        except Exception as e:
            counts.add_error(f"sync:{name}", short_error(e))
            print(json.dumps({"event": "sync_failed", "kind": name, "error": short_error(e)}))
        return {"pages": pages}

    # ------------------ Pass 2: workers ------------------
    def run_workers(self, settings: dict, crm, deadline: datetime, counts: RunCounts):
        """Reads the to-do list once and splits it between the workers in code (no lock in Mongo),
        so each file is handled at most once per run. A file that came from an email waits until
        crm-unmapped-emails is done with that email (`merged_or_split: true`), so a part it merges or a junk file it
        retains is never read here."""
        workers = max(1, int(settings.get("workers") or 1))
        fresh_since = now_utc() - timedelta(minutes=self.fresh_minutes)
        todo: "queue.Queue[dict]" = queue.Queue()
        files = self.store.find_files_to_do(fresh_since)
        merged = self.store.find_merged_mails([f.get("mail_id") for f in files])
        for file_doc in files:
            if file_doc.get("mail_id") and file_doc["mail_id"] not in merged:
                counts.add("skipped_email_not_merged")
                print(json.dumps({"event": "file_skipped", "reason": "email_not_merged", "file_id": file_doc["_id"],
                                  "mail_id": file_doc["mail_id"]}))
                continue
            todo.put(file_doc)
        if todo.empty():
            return
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self.work_loop, todo, settings, crm, deadline, counts) for _ in range(workers)]
            for future in futures:
                future.result()

    def work_loop(self, todo: "queue.Queue[dict]", settings: dict, base_crm, deadline: datetime, counts: RunCounts) -> int:
        crm = base_crm.make_worker_copy()
        cds = self.cds.make_worker_copy()
        handled = 0
        try:
            while now_utc() < deadline:
                try:
                    file_doc = todo.get_nowait()
                except queue.Empty:
                    break
                self.store.add_attempt(file_doc["_id"])
                self.handle_file(file_doc, settings, crm, cds, counts)
                handled += 1
                if self.per_doc_sleep_secs > 0:
                    time.sleep(self.per_doc_sleep_secs)
        finally:
            crm.r.close()
            cds.http.close()
        return handled

    def handle_file(self, file_doc: dict, settings: dict, crm: SSICRMService, cds: CDSZone2Service, counts: RunCounts):
        file_id = file_doc["_id"]
        mail_id = file_doc.get("mail_id")
        first_time = not file_doc.get("check")
        last_try = int(file_doc.get("attempts") or 0) + 1 >= MAX_ATTEMPTS
        line: Dict[str, Any] = {"file_id": file_id, "mail_id": mail_id, "skip_reason": None, "verdict": None, "route": None, "confidence": None, "decision_by": None, "ms": 0, "error_type": None}
        began = time.monotonic()
        row: Optional[dict] = None
        pending = done = False
        try:
            # The CRM PUT overwrites every field: read the row as it is now and send its own values back.
            row = crm.read_document(file_id)
            if row is None:
                raise StepError("document not found in CRM")
            if int(row.get("status") or 0) != UNMAPPED:
                line["skip_reason"] = "not_in_queue"
                counts.add("skipped_not_in_queue")
                return
            row["title"] = get_crm_title(row.get("title"), (file_doc.get("file") or {}).get("name"))
            if crm.set_pending(file_id, row) is None:
                raise StepError("set_pending failed")
            pending = True
            preview_url = crm.preview_document(file_id)
            if not preview_url:
                raise StepError("no preview url")
            try:
                file_buf, file_name, mime_type = crm.download_file(preview_url)
            except FileTooBig as e:
                raise BadFile(str(e), BAD_FILE_NOTES[413])

            info = get_file_info(file_buf, file_name, mime_type)
            hash_rule = None
            if info["mime"] not in DOC_MIMES:
                sender_domain = (file_doc.get("keys") or {}).get("sender_domain")
                hash_rule = self.store.count_hash(info, sender_domain, file_id) if first_time else self.store.get_hash_rule(info["sha256"])
            check = check_file(info, hash_rule, settings["junk"], settings.get("read_types") or ())
            line["verdict"] = check["verdict"]
            counts.add(check["verdict"])
            self.store.save_check(file_id, info, check)

            if check["verdict"] == JUNK:
                line["skip_reason"] = "junk"
                done = self.handle_junk(file_id, check, settings, crm, row)
            elif check["verdict"] == UNSURE:
                line["skip_reason"] = "junk_like"
                done = self.handle_unsure(file_id, check, crm, row)
            else:
                done = self.handle_needed(file_id, mail_id, file_buf, mime_type or info["mime"], info, settings, crm, cds, line, counts, row)
        except Exception as e:
            line["error_type"] = type(e).__name__
            error = short_error(e)
            give_up = isinstance(e, BadFile)
            last_try = last_try or give_up
            counts.add("bad_file" if give_up else "failed")
            counts.add_error(file_id, error)
            try:
                self.store.mark_failed(file_id, error, give_up=give_up)
            except Exception as store_error:
                print(json.dumps({"event": "mark_failed_failed", "file_id": file_id, "error": short_error(store_error)}))
            if last_try:
                note = e.note if give_up else OUT_OF_TRIES_NOTE
                done = self.set_unknown(file_id, crm, row, note)
        finally:
            if pending and not done:
                try:
                    if crm.clear_pending(file_id, row) is None:
                        print(json.dumps({"event": "clear_pending_failed", "file_id": file_id}))
                except Exception as e:
                    print(json.dumps({"event": "clear_pending_failed", "file_id": file_id, "error": short_error(e)}))
            line["ms"] = int((time.monotonic() - began) * 1000)
            print(json.dumps(line))

    @staticmethod
    def save_after_crm(save, file_id: str, *args, **kwargs):
        """The CRM row is already written, so a Mongo error here is only logged. Raising would make
        handle_file put the row back in the queue (clear_pending) over what was just written."""
        try:
            save(file_id, *args, **kwargs)
        except Exception as e:
            print(json.dumps({"event": "mongo_save_after_crm_failed", "file_id": file_id, "error": short_error(e)}))

    def set_unknown(self, file_id: str, crm: SSICRMService, row: Optional[dict], note: Optional[str] = None) -> bool:
        """Last try failed, or the AI can never read the file: move the row out of the queue to Unknown
        (row fields kept), so it does not block the oldest-first sync. True as soon as the CRM row is moved,
        even when Mongo then fails. A failure before the row was read reads it again here; a row no longer
        in the queue is left alone. `note` goes to the description only when the row has none,
        so text a human wrote is never replaced."""
        try:
            if row is None:
                row = crm.read_document(file_id)
                if row is None or int(row.get("status") or 0) != UNMAPPED:
                    print(json.dumps({"event": "set_unknown_skipped", "file_id": file_id, "reason": "not_in_queue"}))
                    return False
            description = note if note and not (row.get("description") or "").strip() else None
            if crm.set_status(file_id, UNKNOWN, row, description=description) is None:
                print(json.dumps({"event": "set_unknown_failed", "file_id": file_id}))
                return False
        except Exception as e:
            print(json.dumps({"event": "set_unknown_failed", "file_id": file_id, "error": short_error(e)}))
            return False
        self.save_after_crm(self.store.save_crm_write, file_id, {"action": "unknown", "ok": True, "error": None, "status": UNKNOWN}, shadow=crm.shadow)
        return True

    def handle_junk(self, file_id: str, check: dict, settings: dict, crm: SSICRMService, row: dict) -> bool:
        """Junk is never deleted. junk_retain_on: the row goes to Retention (status 6), where staff can
        bring it back. Off, or when the retain fails: the row goes to Unknown with the junk reasons, so it
        leaves status 0 and does not fill the oldest-first sync pages. In shadow mode ShadowCRM sends
        nothing and crm_shadow shows what live would do."""
        reasons = ", ".join(check.get("reasons") or [])
        if settings.get("junk_retain_on") and self.retain_junk(file_id, reasons, crm, row):
            self.save_after_crm(self.store.finish_file, file_id, JUNK_REMOVED, {"action": "retained", "ok": True, "error": None, "status": REMOVED}, shadow=crm.shadow)
            return True
        if not self.set_unknown(file_id, crm, row, f"Doc Organizer: junk ({reasons}), not retained."):
            raise StepError("set_unknown failed")
        self.save_after_crm(self.store.finish_file, file_id, JUNK_REMOVED, {"action": "unknown", "ok": True, "error": None, "status": UNKNOWN}, shadow=crm.shadow)
        return True

    def retain_junk(self, file_id: str, reasons: str, crm: SSICRMService, row: dict) -> bool:
        """The CRM refuses to retain a Pending row, so the row first goes back to the queue (status 0), with
        the junk reason in the description when it has none, and is then retained. False when either
        step fails: the caller moves the row to Unknown instead."""
        note = f"Doc Organizer: junk ({reasons})." if not (row.get("description") or "").strip() else None
        try:
            if crm.set_status(file_id, UNMAPPED, row, description=note) is None:
                print(json.dumps({"event": "retain_failed", "file_id": file_id, "step": "back_to_queue"}))
                return False
            if crm.retain_document(file_id):
                return True
            print(json.dumps({"event": "retain_failed", "file_id": file_id, "step": "retain"}))
        except Exception as e:
            print(json.dumps({"event": "retain_failed", "file_id": file_id, "error": short_error(e)}))
        return False

    def handle_unsure(self, file_id: str, check: dict, crm: SSICRMService, row: dict) -> bool:
        """A file that looks like junk but has no active junk hash rule: the AI is not paid for it.
        The row goes to Unknown with the junk reasons, so a person keeps or retains it."""
        note = f"Doc Organizer: looks like junk ({', '.join(check.get('reasons') or [])}), not sent to the AI."
        if not self.set_unknown(file_id, crm, row, note):
            raise StepError("set_unknown failed")
        self.save_after_crm(self.store.finish_file, file_id, NEEDS_REVIEW, {"action": "unknown", "ok": True, "error": None, "status": UNKNOWN}, shadow=crm.shadow)
        return True

    def handle_needed(
        self,
        file_id: str,
        mail_id: Optional[str],
        file_buf,
        mime_type: str,
        info: dict,
        settings: dict,
        crm: SSICRMService,
        cds: CDSZone2Service,
        line: dict,
        counts: RunCounts,
        row: dict,
    ) -> bool:
        """Returns True when the CRM row was written. The profile the CRM row already has goes to cdszone2
        as a hint. Every route writes the AI title / category, and the profile / liability from
        keep_crm_profile; a field the AI left empty keeps the row's own value. pick_crm_status sets the
        status and the tag put in front of the AI description ([REVIEW] / [SAMPLE] / the no-match reason)."""
        if not is_read_type(info["name"], settings.get("read_types") or ()):
            raise BadFile(f"file type '.{get_file_type(info['name'])}' not in read_types", BAD_FILE_NOTE)
        crm_profile, crm_liability = clean_id(row.get("profile_id")), clean_id(row.get("liability_id"))
        self.store.set_stage(file_id, SENT_TO_AI)
        status, payload = cds.classify_file(file_buf, info["name"], mime_type, file_id, mail_id, profile_id=crm_profile)
        if status in BAD_FILE_HTTP:
            reason = (payload or {}).get("reason") if isinstance(payload, dict) else None
            raise BadFile(f"classify_file http {status}: {reason or 'bad_file'}", get_bad_file_note(status, reason))
        if status != 200 or not isinstance(payload, dict):
            raise StepError(f"classify_file http {status}")
        result = cds.normalize_v2_payload(payload)
        line.update(route=result["route"], confidence=result["confidence"], decision_by=result["decision_by"])
        counts.add(result["route"] or "no_route")
        ai_note = self.store.get_ai_note(file_id)

        profile_id, liability_id, clash = keep_crm_profile(result, crm_profile, crm_liability)
        category = result.get("category_uuid") or row.get("category") or ""
        can_transfer = bool(settings.get("transfer_profile_only_on"))
        crm_status, tag, transfer = pick_crm_status(result, profile_id, liability_id, category, clash, ai_note.get("match_by"), can_transfer)
        fields = {
            "document_id": file_id,
            "profile_id": profile_id,
            "liability_id": liability_id,
            "title": result.get("title") or row.get("title") or info["name"],
            "category": category,
            "status": crm_status,
            "description": add_tag(tag, ai_note.get("description_short")),
        }
        line.update(crm_status=crm_status, clash=clash)
        if crm.save_changes(**fields) is None:
            raise StepError("save_changes failed")
        crm_write = {"action": "saved", "ok": True, "error": None, "status": crm_status,
                     "saved": {"profile_id": clean_id(profile_id), "liability_id": clean_id(liability_id), "category_uuid": clean_id(category)}}
        if transfer:
            crm_write["transfer"] = self.transfer_profile_only(fields, ai_note, crm, counts)
            crm_status = PROCESSED if crm_write["transfer"] == "ok" else UNKNOWN
            crm_write["status"] = crm_status
        counts.add(f"crm_status_{crm_status}")
        self.save_after_crm(self.store.finish_file, file_id, SAVED if crm_status == PROCESSED else NEEDS_REVIEW, crm_write, shadow=crm.shadow)
        return True

    def transfer_profile_only(self, fields: dict, ai_note: dict, crm: SSICRMService, counts: RunCounts) -> str:
        """A sure profile-only answer was saved as Processed (crm-document-transferrer skips rows with no
        liability); move it to the profile here. When the transfer fails the row goes to Unknown for a person."""
        file_id = fields["document_id"]
        try:
            moved, error = crm.transfer_document(file_id), None
        except Exception as e:
            moved, error = False, short_error(e)
        if moved:
            counts.add("transferred")
            return "ok"
        counts.add("transfer_failed")
        print(json.dumps({"event": "transfer_failed", "file_id": file_id, "error": error}))
        back = {**fields, "status": UNKNOWN, "description": add_tag("[REVIEW] transfer failed.", ai_note.get("description_short"))}
        if crm.save_changes(**back) is None:
            raise StepError("save_changes after transfer_failed failed")
        return "failed"
