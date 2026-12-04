"""Learn job and golden check, started from src/main.py with JOB=learn or JOB=golden_check.

The scheduler starts JOB=learn every day at 12 AM PST; the code does not check the time.
Each run returns 0 on success, 1 on failure. Only one learn run works at a time: it takes a lease in
Mongo (system `learn_lock`, LEARN_LOCK_MINUTES); a second run that starts meanwhile exits 0.
A dry run writes nothing, so it takes no lock.
"""

import json
import os
import uuid
from typing import Optional

from services.crm_organizer_scheduler import short_error
from services.doc_org_learn_service import DocOrgLearnService
from services.doc_org_store import DocOrgStore


def new_learn_service(store: DocOrgStore, crm, cds, dry_run: bool) -> DocOrgLearnService:
    return DocOrgLearnService(store, crm, cds, dry_run=dry_run, per_item_sleep_secs=float(os.getenv("PER_DOC_SLEEP_SECS", "0.8")))


def print_done(job: str, service: DocOrgLearnService, dry_run: bool, error: Optional[str], extra: dict) -> None:
    print(
        json.dumps(
            {"event": f"{job}_done", "dry_run": dry_run, "ok": error is None, "counts": service.counts, "errors": int(error is not None) + len(service.errors), **({"error": error} if error else {}), **extra}, default=str
        )
    )


LEARN_LOCK = "learn_lock"


def run_learn(store: DocOrgStore, crm, cds, dry_run: bool = False) -> int:
    owner = uuid.uuid4().hex
    if not dry_run and not store.take_lock(LEARN_LOCK, float(os.getenv("LEARN_LOCK_MINUTES", "120")), owner):
        print(json.dumps({"event": "learn_skipped", "reason": "another_run_holds_the_lock"}))
        return 0
    settings = store.read_settings() if dry_run else store.get_settings()
    service = new_learn_service(store, crm, cds, dry_run)
    error = None
    try:
        service.run_learn(settings)
    except Exception as e:
        error = short_error(e)
    finally:
        if not dry_run:
            store.release_lock(LEARN_LOCK, owner)
    print_done("learn", service, dry_run, error, {})
    return 0 if error is None else 1


def run_golden_check(store: DocOrgStore, crm, cds, dry_run: bool = False) -> int:
    settings = store.read_settings() if dry_run else store.get_settings()
    service = new_learn_service(store, crm, cds, dry_run)
    error, extra = None, {}
    try:
        golden = service.run_golden_check(settings)
        extra = {"golden": golden, "prompt_version": golden["prompt_version"], "rule_version": golden["rule_version"]}
    except Exception as e:
        error = short_error(e)
    print_done("golden_check", service, dry_run, error, extra)
    return 0 if error is None else 1
