import json
import os
import queue
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from doc_org_fields import DOC_MIMES, clean_id, JUNK, JUNK_REMOVED, NEEDS_REVIEW, SAVE_ROUTES, SAVED, SENT_TO_AI
from services.cdszone_services import CDSZone2Service
from services.crm_service import PAGE_SIZE, PENDING, PENDING_TITLE, PROCESSED, UNKNOWN, UNMAPPED, SSICRMService, read_document_row
from services.doc_org_store import MAX_ATTEMPTS, DocOrgStore, now_utc
from services.junk_file_service import check_file, get_file_info

URL_TEXT = re.compile(r"https?://\S+")


def short_error(error: Exception) -> str:
    """Type + message, with URLs (signed download links) removed. Never a payload."""
    return f"{type(error).__name__}: {URL_TEXT.sub('<url>', str(error))}"[:300]


def get_file_type(file_name: Optional[str]) -> str:
    name = str(file_name or "")
    return name.rsplit(".", 1)[-1].strip().lower() if "." in name else ""


def keep_crm_profile(result: dict, crm_profile: Optional[str], crm_liability: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Profile and liability to save: the AI answer, or the CRM's own values when the AI found no profile.
    The CRM liability is kept only while the saved profile is still the CRM profile."""
    profile_id = result.get("ProfileId") or crm_profile
    liability_id = result.get("LiabilityId")
    if not liability_id and crm_profile and str(profile_id or "").strip().lower() == str(crm_profile).strip().lower():
        liability_id = crm_liability
    return profile_id, liability_id


def get_saved_status(ai_status) -> int:
    """CRM status for a saved answer: the one cdszone2 sent, or Processed when it sent none or one that
    would leave the row in the queue (Unmapped / Pending) and block the oldest-first sync."""
    try:
        status = int(ai_status)
    except (TypeError, ValueError):
        return PROCESSED
    return PROCESSED if status in (UNMAPPED, PENDING) else status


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
    Both modes save the AI fields for every route; a "review" result goes to Processed for a human to check.
    A file the AI cannot read, or one out of tries, goes to Unknown.
    Shadow mode (settings.mode != "live") also never deletes junk.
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
        settings = self.store.get_settings()
        mode = str(settings.get("mode") or "shadow").strip().lower()
        deadline = now_utc() + timedelta(minutes=self.run_minutes)
        counts = RunCounts()
        sync = self.sync_all(deadline, counts)
        self.run_workers(settings, mode, deadline, counts)
        return {"mode": mode, "counts": counts.counts, "errors": len(counts.errors), "sync": sync}

    # ------------------ Pass 1: sync ------------------
    def sync_all(self, deadline: datetime, counts: RunCounts) -> Dict[str, Any]:
        """Unmapped documents only. A file that came from an email keeps its mail_id; cdszone2 finds
        the sender's profile in SQL from it."""

        def save_and_log(rows: List[dict]) -> int:
            added = self.store.save_files(rows)
            self.log_skipped_files(rows, counts)
            return added

        return {"files": self.sync_pages("files", self.crm.search_unmapped_documents, read_document_row, save_and_log, deadline, counts)}

    def log_skipped_files(self, rows: List[dict], counts: RunCounts):
        """Still in the CRM unmapped list, but already finished here: say why it is skipped."""
        for f in self.store.find_done_files([r.get("file_id") for r in rows]):
            reason = "junk" if f.get("stage") == JUNK_REMOVED else "already_done"
            counts.add(f"skipped_{reason}")
            print(json.dumps({"event": "file_skipped", "reason": reason, "file_id": f["_id"], "mail_id": f.get("mail_id"), "stage": f.get("stage"), "name": (f.get("file") or {}).get("name")}))

    def sync_pages(self, name: str, search, read_row, save, deadline: datetime, counts: RunCounts) -> Dict[str, int]:
        """Every run reads from the first page: a row leaves the unmapped list once its status changes."""
        start, pages = 0, 0
        try:
            while pages < self.sync_max_pages and now_utc() < deadline:
                rows = search(start=start, length=PAGE_SIZE)
                save([read_row(r) for r in rows])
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
    def run_workers(self, settings: dict, mode: str, deadline: datetime, counts: RunCounts):
        """Reads the to-do list once and splits it between the workers in code (no lock in Mongo),
        so each file is handled at most once per run."""
        workers = max(1, int(settings.get("workers") or 1))
        fresh_since = now_utc() - timedelta(minutes=self.fresh_minutes)
        todo: "queue.Queue[dict]" = queue.Queue()
        for file_doc in self.store.find_files_to_do(fresh_since):
            todo.put(file_doc)
        if todo.empty():
            return
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self.work_loop, todo, settings, mode, deadline, counts) for _ in range(workers)]
            for future in futures:
                future.result()

    def work_loop(self, todo: "queue.Queue[dict]", settings: dict, mode: str, deadline: datetime, counts: RunCounts) -> int:
        crm = self.crm.make_worker_copy()
        cds = self.cds.make_worker_copy()
        handled = 0
        try:
            while now_utc() < deadline:
                try:
                    file_doc = todo.get_nowait()
                except queue.Empty:
                    break
                self.store.add_attempt(file_doc["_id"])
                self.handle_file(file_doc, settings, mode, crm, cds, counts)
                handled += 1
                if self.per_doc_sleep_secs > 0:
                    time.sleep(self.per_doc_sleep_secs)
        finally:
            crm.r.close()
            cds.http.close()
        return handled

    def handle_file(self, file_doc: dict, settings: dict, mode: str, crm: SSICRMService, cds: CDSZone2Service, counts: RunCounts):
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
            file_buf, file_name, mime_type = crm.download_file(preview_url)

            info = get_file_info(file_buf, file_name, mime_type)
            hash_rule = None
            if info["mime"] not in DOC_MIMES:
                sender_domain = (file_doc.get("keys") or {}).get("sender_domain")
                hash_rule = self.store.count_hash(info, sender_domain, file_id) if first_time else self.store.get_hash_rule(info["sha256"])
            check = check_file(info, hash_rule, settings["junk"])
            line["verdict"] = check["verdict"]
            counts.add(check["verdict"])
            self.store.save_check(file_id, info, check)

            if check["verdict"] == JUNK:
                line["skip_reason"] = "junk"
                done = self.handle_junk(file_id, settings, mode, crm)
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
                note = e.note if give_up else None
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

    def set_unknown(self, file_id: str, crm: SSICRMService, row: Optional[dict], note: Optional[str] = None) -> bool:
        """Last try failed, or the AI can never read the file: move the row out of the queue to Unknown
        (row fields kept), so it does not block the oldest-first sync. False means it is not moved.
        A failure before the row was read reads it again here; a row no longer in the queue is left alone.
        `note` (why the AI cannot read it) goes to the description only when the row has none,
        so text a human wrote is never replaced."""
        try:
            if row is None:
                row = crm.read_document(file_id)
                if row is None or int(row.get("status") or 0) != UNMAPPED:
                    print(json.dumps({"event": "set_unknown_skipped", "file_id": file_id, "reason": "not_in_queue"}))
                    return False
            description = note if note and not (row.get("description") or "").strip() else None
            if crm.set_status(file_id, UNKNOWN, row, description=description) is not None:
                return True
            print(json.dumps({"event": "set_unknown_failed", "file_id": file_id}))
        except Exception as e:
            print(json.dumps({"event": "set_unknown_failed", "file_id": file_id, "error": short_error(e)}))
        return False

    def handle_junk(self, file_id: str, settings: dict, mode: str, crm: SSICRMService) -> bool:
        """Returns True when the CRM document is gone (no pending flag to clear)."""
        if mode == "live" and settings.get("junk_delete_on"):
            if not crm.delete_document(file_id):
                raise StepError("delete_document failed")
            self.store.finish_file(file_id, JUNK_REMOVED, {"action": "deleted", "ok": True, "error": None})
            return True
        self.store.finish_file(file_id, JUNK_REMOVED, {"action": "none", "ok": True, "error": None})
        return False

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
        as a hint. Every route writes the AI title / category / profile / liability; a field the AI left
        empty keeps the row's own value. A "review" answer goes to Processed (stage needs_review), so the
        learn job can learn from what a human changes later."""
        file_type = get_file_type(info["name"])
        if file_type not in {get_file_type(f".{t}") for t in settings.get("read_types") or ()}:
            raise BadFile(f"file type '.{file_type}' not in read_types", BAD_FILE_NOTE)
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
        description = self.store.get_ai_description(file_id)

        is_sure = result["route"] in SAVE_ROUTES
        crm_status = get_saved_status(result.get("status")) if is_sure else PROCESSED
        profile_id, liability_id = keep_crm_profile(result, crm_profile, crm_liability)
        saved = crm.save_changes(
            document_id=file_id,
            profile_id=profile_id,
            liability_id=liability_id,
            title=result.get("title") or row.get("title") or info["name"],
            category=result.get("category_uuid") or row.get("category") or "",
            status=crm_status,
            description=description,
        )
        if saved is None:
            raise StepError("save_changes failed")
        self.store.finish_file(file_id, SAVED if is_sure else NEEDS_REVIEW, {"action": "saved", "ok": True, "error": None})
        return True
