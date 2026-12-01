import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from doc_org_fields import DOC_MIMES, JUNK, JUNK_REMOVED, NEEDS_REVIEW, SAVE_ROUTES, SAVED, SENT_TO_AI
from services.cdszone_services import CDSZone2Service
from services.crm_service import PAGE_SIZE, SSICRMService, read_document_row, read_mail_row
from services.doc_org_store import DocOrgStore, now_utc
from services.junk_file_service import JunkFileService, check_email, check_file, get_file_info

URL_TEXT = re.compile(r"https?://\S+")


def short_error(error: Exception) -> str:
    """Type + message, with URLs (signed download links) removed. Never a payload."""
    return f"{type(error).__name__}: {URL_TEXT.sub('<url>', str(error))}"[:300]


class StepError(RuntimeError):
    """A CRM or cdszone2 call answered, but not with success."""


class DocumentProcessingFlow:
    """
    Implements: search → preview → download → junk check → post to CDS → save back to SSICRM
    """
    def __init__(self, crm: SSICRMService, cds: CDSZone2Service, junk_files: JunkFileService):
        self.crm = crm
        self.cds = cds
        self.junk_files = junk_files

    def check_if_junk(self, document_id: str, file_hash: str) -> bool:
        # Fail open: a lookup error must never delete a document
        try:
            return self.junk_files.is_junk(file_hash)
        except Exception as e:
            print(f"WARNING: junk lookup failed for {document_id} ({file_hash}): {type(e).__name__}: {e}")
            return False

    def process_document(self, document_id: str, save_to_ssicrm: bool = True) -> Dict[str, Any]:
        """
        Processes a single document ID end-to-end.
        Returns a dict with details and the CDS payload.
        """
        result: Dict[str, Any] = {
            "documentId": document_id,
            "preview_url": None,
            "filename": None,
            "file_hash": None,
            "junk_deleted": False,
            "cds_http_status": None,
            "cds_payload": None,
            "saved": False,
            "save_response": None,
            "error": None,
        }

        try:
            # 1) preview
            preview_url = self.crm.preview_document(document_id)
            if not preview_url:
                result["error"] = "No preview URL"
                return result
            result["preview_url"] = preview_url

            # 2) download
            file_buf, filename, mime_type = self.crm.download_file(preview_url)
            result["filename"] = filename

            # 3) junk check: known junk attachments are deleted, never sent to CDS
            file_hash = self.junk_files.get_file_hash(file_buf)
            result["file_hash"] = file_hash
            if self.check_if_junk(document_id, file_hash):
                if save_to_ssicrm:
                    result["junk_deleted"] = self.crm.delete_document(document_id)
                    if not result["junk_deleted"]:
                        result["error"] = "Junk delete failed"
                return result

            # 4) CDS post
            status, payload = self.cds.post_file(file_buf, filename, mime_type, document_id)
            result["cds_http_status"] = status
            result["cds_payload"] = payload

            # 5) Save back to SSICRM (optional)
            if save_to_ssicrm and status == 200 and isinstance(payload, dict):
                norm = self.cds.normalize_payload(payload)
                save_resp = self.crm.save_changes(
                    document_id=document_id,
                    profile_id=norm.get("ProfileId"),
                    liability_id=norm.get("LiabilityId"),
                    title=norm.get("title") or filename,
                    category=norm.get("category_uuid") or "",
                    status=norm.get("status") if norm.get("status") is not None else 0,
                )
                result["saved"] = save_resp is not None
                result["save_response"] = save_resp

        except Exception as e:
            result["error"] = f"{type(e).__name__}: {e}"

        return result

    def process_all_unmapped(self, save_to_ssicrm: bool = True, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        docs = self.crm.search_unmapped_documents()
        if limit is not None:
            docs = docs[:limit]

        per_doc_sleep_secs = float(os.getenv("PER_DOC_SLEEP_SECS", "0.8"))

        for d in docs:
            doc_id = d.get("documentId")
            if not doc_id:
                continue

            print(f"Setting document {doc_id} to pending...")
            self.crm.set_pending(doc_id)

            done = False
            try:
                print(f"Processing document {doc_id}...")
                r = self.process_document(doc_id, save_to_ssicrm=save_to_ssicrm)
                done = bool(r.get("saved") or r.get("junk_deleted"))
                if r.get("junk_deleted"):
                    print(f"[{doc_id}] → {r.get('filename')} → junk ({r.get('file_hash')}) (deleted)")
                elif r.get("error"):
                    print(f"[{doc_id}] → {r.get('filename')} → ERROR {r.get('error')}")
                else:
                    print(f"[{doc_id}] → {r.get('filename')} → CDS {r.get('cds_http_status')} {'(saved)' if done else ''}")
                results.append(r)
            finally:
                # If saving or junk delete failed (e.g., CDS 4xx/5xx or SSICRM error), return doc to queue
                if save_to_ssicrm and not done:
                    try:
                        self.crm.clear_pending(doc_id)
                        print(f"Cleared pending for {doc_id} after failure.")
                    except Exception as e:
                        print(f"WARNING: failed to clear pending for {doc_id}: {e}")

                # gentle backoff between documents to avoid hammering the server
                if per_doc_sleep_secs > 0:
                    time.sleep(per_doc_sleep_secs)

        return results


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
    v2 run: Pass 1 syncs unmapped emails and documents into Mongo; Pass 2 lets N workers lease files,
    check junk without AI, and send needed/unsure files to cdszone2 v2.
    Shadow mode (settings.mode != "live") deletes nothing and saves every classified file like v1.
    """
    def __init__(self, crm: SSICRMService, cds: CDSZone2Service, store: DocOrgStore,
                 run_minutes: Optional[float] = None, sync_max_pages: Optional[int] = None,
                 fresh_minutes: Optional[float] = None, per_doc_sleep_secs: Optional[float] = None):
        self.crm = crm
        self.cds = cds
        self.store = store
        self.run_minutes = run_minutes if run_minutes is not None else float(os.getenv("RUN_MINUTES", "4"))
        self.sync_max_pages = sync_max_pages if sync_max_pages is not None else int(os.getenv("SYNC_MAX_PAGES", "20"))
        self.fresh_minutes = fresh_minutes if fresh_minutes is not None else float(os.getenv("FRESH_MINUTES", "60"))
        self.per_doc_sleep_secs = (per_doc_sleep_secs if per_doc_sleep_secs is not None
                                   else float(os.getenv("PER_DOC_SLEEP_SECS", "0.8")))

    def run_once(self) -> Dict[str, Any]:
        settings = self.store.get_settings()
        mode = str(settings.get("mode") or "shadow").strip().lower()
        deadline = now_utc() + timedelta(minutes=self.run_minutes)
        sync_from = self.store.last_sync()
        run_id = self.store.start_run("organizer", mode)
        counts = RunCounts()
        sync: Dict[str, Any] = {}
        try:
            sync = self.sync_all(sync_from, deadline, counts)
            self.run_workers(settings, mode, deadline, counts)
        except Exception as e:
            counts.add_error("run", short_error(e))
            raise
        finally:
            self.store.finish_run(run_id, counts.counts, counts.errors, {"sync": sync})
        return {"mode": mode, "counts": counts.counts, "errors": len(counts.errors), "sync": sync}

    # ------------------ Pass 1: sync ------------------
    def sync_all(self, sync_from: Dict[str, Any], deadline: datetime, counts: RunCounts) -> Dict[str, Any]:
        """Emails first, so new files can copy the sender keys. Paging resumes where the last run
        stopped and wraps to 0 at the end of the list."""
        steps = (("emails", self.crm.search_unmapped_emails, read_mail_row, self.store.save_emails),
                 ("files", self.crm.search_unmapped_documents, read_document_row, self.store.save_files))
        sync: Dict[str, Any] = {}
        for name, search, read_row, save in steps:
            start = int((sync_from.get(name) or {}).get("next_start") or 0)
            pages = 0
            try:
                while pages < self.sync_max_pages and now_utc() < deadline:
                    rows = search(start=start, length=PAGE_SIZE)
                    save([read_row(r) for r in rows])
                    counts.add(name, len(rows))
                    pages += 1
                    if len(rows) < PAGE_SIZE:
                        start = 0
                        break
                    start += len(rows)
            except Exception as e:
                counts.add_error(f"sync:{name}", short_error(e))
                print(json.dumps({"event": "sync_failed", "kind": name, "error": short_error(e)}))
            sync[name] = {"next_start": start, "pages": pages}
        return sync

    # ------------------ Pass 2: workers ------------------
    def run_workers(self, settings: dict, mode: str, deadline: datetime, counts: RunCounts):
        workers = max(1, int(settings.get("workers") or 1))
        fresh_since = now_utc() - timedelta(minutes=self.fresh_minutes)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self.work_loop, settings, mode, deadline, fresh_since, counts)
                       for _ in range(workers)]
            for future in futures:
                future.result()

    def work_loop(self, settings: dict, mode: str, deadline: datetime, fresh_since: datetime,
                  counts: RunCounts) -> int:
        crm = self.crm.make_worker_copy()
        cds = self.cds.make_worker_copy()
        handled = 0
        try:
            while now_utc() < deadline:
                file_doc = self.store.claim_next_file(fresh_since)
                if not file_doc:
                    break
                self.handle_file(file_doc, settings, mode, crm, cds, counts)
                handled += 1
                if self.per_doc_sleep_secs > 0:
                    time.sleep(self.per_doc_sleep_secs)
        finally:
            crm.r.close()
            cds.http.close()
        return handled

    def handle_file(self, file_doc: dict, settings: dict, mode: str, crm: SSICRMService,
                    cds: CDSZone2Service, counts: RunCounts):
        file_id = file_doc["_id"]
        mail_id = file_doc.get("mail_id")
        first_time = not file_doc.get("check")
        line: Dict[str, Any] = {"file_id": file_id, "mail_id": mail_id, "verdict": None, "route": None,
                                "confidence": None, "decision_by": None, "ms": 0, "error_type": None}
        began = time.monotonic()
        pending = done = False
        try:
            if crm.set_pending(file_id) is None:
                raise StepError("set_pending failed")
            pending = True
            preview_url = crm.preview_document(file_id)
            if not preview_url:
                raise StepError("no preview url")
            file_buf, file_name, mime_type = crm.download_file(preview_url)

            is_only_file = self.store.count_mail_files(mail_id) <= 1 if mail_id else True
            info = get_file_info(file_buf, file_name, mime_type, is_only_file)
            hash_rule = None
            if info["mime"] not in DOC_MIMES:
                sender_domain = (file_doc.get("keys") or {}).get("sender_domain")
                hash_rule = (self.store.count_hash(info, sender_domain, file_id) if first_time
                             else self.store.get_hash_rule(info["sha256"]))
            check = check_file(info, hash_rule, settings["junk"])
            line["verdict"] = check["verdict"]
            counts.add(check["verdict"])
            self.store.save_check(file_id, info, check, mail_id, first_time)
            if mail_id and first_time:
                self.update_email_check(mail_id)

            if check["verdict"] == JUNK:
                done = self.handle_junk(file_id, mail_id, settings, mode, crm)
            else:
                done = self.handle_needed(file_id, mail_id, file_buf, mime_type or info["mime"], info,
                                          mode, crm, cds, line, counts)
        except Exception as e:
            line["error_type"] = type(e).__name__
            error = short_error(e)
            counts.add("failed")
            counts.add_error(file_id, error)
            try:
                self.store.mark_failed(file_id, error)
            except Exception as store_error:
                print(json.dumps({"event": "mark_failed_failed", "file_id": file_id,
                                  "error": short_error(store_error)}))
        finally:
            if pending and not done:
                try:
                    if crm.clear_pending(file_id) is None:
                        print(json.dumps({"event": "clear_pending_failed", "file_id": file_id}))
                except Exception as e:
                    print(json.dumps({"event": "clear_pending_failed", "file_id": file_id,
                                      "error": short_error(e)}))
            line["ms"] = int((time.monotonic() - began) * 1000)
            print(json.dumps(line))

    def handle_junk(self, file_id: str, mail_id: Optional[str], settings: dict, mode: str,
                    crm: SSICRMService) -> bool:
        """Returns True when the CRM document is gone (no pending flag to clear)."""
        if mode == "live" and settings.get("junk_delete_on"):
            if not crm.delete_document(file_id):
                raise StepError("delete_document failed")
            self.store.finish_file(file_id, JUNK_REMOVED, {"action": "deleted", "ok": True, "error": None}, mail_id)
            return True
        self.store.finish_file(file_id, JUNK_REMOVED, {"action": "none", "ok": True, "error": None}, mail_id)
        return False

    def handle_needed(self, file_id: str, mail_id: Optional[str], file_buf, mime_type: str, info: dict,
                      mode: str, crm: SSICRMService, cds: CDSZone2Service, line: dict,
                      counts: RunCounts) -> bool:
        """Returns True when the classification was saved to the CRM."""
        email = self.store.get_email(mail_id)
        if email and not (email.get("ai") or {}).get("done_at"):
            try:
                status, _ = cds.classify_email(mail_id)
                if status != 200:
                    print(json.dumps({"event": "classify_email_failed", "mail_id": mail_id, "http": status}))
            except Exception as e:
                print(json.dumps({"event": "classify_email_failed", "mail_id": mail_id, "error": short_error(e)}))

        self.store.set_stage(file_id, SENT_TO_AI)
        status, payload = cds.classify_file(file_buf, info["name"], mime_type, file_id, mail_id)
        if status != 200 or not isinstance(payload, dict):
            raise StepError(f"classify_file http {status}")
        result = cds.normalize_v2_payload(payload)
        line.update(route=result["route"], confidence=result["confidence"], decision_by=result["decision_by"])
        counts.add(result["route"] or "no_route")

        if mode != "live" or result["route"] in SAVE_ROUTES:
            saved = crm.save_changes(
                document_id=file_id,
                profile_id=result.get("ProfileId"),
                liability_id=result.get("LiabilityId"),
                title=result.get("title") or info["name"],
                category=result.get("category_uuid") or "",
                status=result.get("status") if result.get("status") is not None else 0,
            )
            if saved is None:
                raise StepError("save_changes failed")
            self.store.finish_file(file_id, SAVED, {"action": "saved", "ok": True, "error": None}, mail_id)
            return True
        # Live mode, review route: leave the document untouched in the CRM queue for a human.
        self.store.finish_file(file_id, NEEDS_REVIEW, {"action": "none", "ok": True, "error": None}, mail_id)
        return False

    def update_email_check(self, mail_id: str):
        email = self.store.get_email(mail_id)
        if not email:
            return
        sender_domain = (email.get("sender") or {}).get("domain")
        rule = self.store.get_active_rule("sender_domain", sender_domain, "email_type")
        self.store.save_email_check(mail_id, check_email(email.get("file_count") or {}, rule))