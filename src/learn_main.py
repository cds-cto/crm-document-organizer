#!/usr/bin/env python3
"""Nightly learn job: python src/learn_main.py [--golden] [--dry-run]

Exit code 0 on success or when another learn run holds the lock; 1 on failure.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from constant import GCP_SECRET
from services.cdszone_services import CDSZone2Service
from services.crm_organizer_scheduler import short_error
from services.crm_service import SSICRMService
from services.doc_org_learn_service import DocOrgLearnService
from services.doc_org_store import DocOrgStore
from start_up import register_startup_event, split_user_pass


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Doc organizer learn job (CRM truth -> labels -> rules).")
    parser.add_argument("--golden", action="store_true",
                        help="run only the golden check: ask cdszone2 to guess every golden file again")
    parser.add_argument("--dry-run", action="store_true",
                        help="read and count only; write nothing to Mongo (no lock, no run row)")
    return parser.parse_args(argv)


def build_services():
    register_startup_event()
    crm_user, crm_pass = split_user_pass(GCP_SECRET.SSICRM_LOGIN)
    cds_user, cds_pass = split_user_pass(GCP_SECRET.CDS_LOGIN)
    crm = SSICRMService()
    crm.login(crm_user, crm_pass)
    cds = CDSZone2Service(username=cds_user, password=cds_pass)
    store = DocOrgStore.from_uri(GCP_SECRET.MONGO_URI.GCP_SECRET_VALUE)
    return store, crm, cds


def run_job(args: argparse.Namespace, store: DocOrgStore, crm, cds) -> int:
    kind = "golden_check" if args.golden else "learn"
    settings = store.read_settings() if args.dry_run else store.get_settings()
    use_lock = not args.dry_run and not args.golden
    if use_lock and not store.take_lock():
        print(json.dumps({"event": "learn_skipped", "reason": "lock_held"}))
        return 0

    service = DocOrgLearnService(store, crm, cds, dry_run=args.dry_run,
                                 per_item_sleep_secs=float(os.getenv("PER_DOC_SLEEP_SECS", "0.8")))
    run_id = None if args.dry_run else store.start_run(kind, settings.get("mode"))
    errors, extra, code = [], {}, 0
    try:
        if args.golden:
            golden = service.run_golden_check(settings)
            extra = {"golden": golden, "prompt_version": golden["prompt_version"],
                     "rule_version": golden["rule_version"]}
        else:
            service.run_learn(settings)
    except Exception as e:
        errors.append({"id": kind, "error": short_error(e)})
        code = 1
    finally:
        if run_id is not None:
            store.finish_run(run_id, service.counts, errors + service.errors, extra)
        if use_lock:
            store.free_lock()
    print(json.dumps({"event": f"{kind}_done", "dry_run": args.dry_run, "ok": code == 0,
                      "counts": service.counts, "errors": len(errors) + len(service.errors), **extra},
                     default=str))
    return code


def main(argv=None) -> int:
    args = parse_args(argv)
    store, crm, cds = build_services()
    try:
        return run_job(args, store, crm, cds)
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
