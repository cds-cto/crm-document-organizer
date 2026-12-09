#!/usr/bin/env python3
"""Single entry point: python src/main.py

Env JOB picks what runs (default organizer):
  JOB=organizer     every 3 hours
  JOB=learn         every day at 12 AM PST
  JOB=golden_check  weekly, and before/after a prompt change
Env DRY_RUN=1 makes learn / golden_check read and count only (the organizer ignores it).
"""

import json
import os
import sys
import debugpy

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from constant import APP_SETTING, GCP_SECRET
from learn_job import run_golden_check, run_learn
from services import SSICRMService, CDSZone2Service, DocOrgFlow, DocOrgStore
from start_up import register_startup_event, split_user_pass

JOB_ORGANIZER = "organizer"
JOB_LEARN = "learn"
JOB_GOLDEN_CHECK = "golden_check"
ALL_JOBS = (JOB_ORGANIZER, JOB_LEARN, JOB_GOLDEN_CHECK)


def is_on(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes")


def print_targets():
    """Where this run reads and writes, so a staging run pointed at production is seen on the first lines."""
    print(
        json.dumps(
            {
                "event": "run_targets",
                "gcp_project": os.getenv("GCP_PROJECT"),
                "ssicrm_url": APP_SETTING.SSICRM_URL,
                "cds_v2_url": APP_SETTING.CDS_V2_URL,
                "mongo_db": APP_SETTING.MONGO_DB,
                "secrets": [GCP_SECRET.SSICRM_LOGIN.GCP_SECRET_NAME, GCP_SECRET.CDS_LOGIN.GCP_SECRET_NAME, GCP_SECRET.MONGO_URI.GCP_SECRET_NAME],
            }
        )
    )


def log_in():
    ssicrm_user, ssicrm_pass = split_user_pass(GCP_SECRET.SSICRM_LOGIN)
    cds_user, cds_pass = split_user_pass(GCP_SECRET.CDS_LOGIN)
    crm = SSICRMService()
    crm.login(ssicrm_user, ssicrm_pass)
    cds = CDSZone2Service(username=cds_user, password=cds_pass)
    return crm, cds


def run_organizer(crm: SSICRMService, cds: CDSZone2Service, store: DocOrgStore) -> int:
    summary = DocOrgFlow(crm, cds, store).run_once()
    print(json.dumps({"event": "organizer_run_done", **summary}, default=str))
    return 0


def main() -> int:
    job = os.getenv("JOB", JOB_ORGANIZER).strip().lower()
    dry_run = is_on("DRY_RUN")

    if job not in ALL_JOBS:
        print(json.dumps({"event": "job_unknown", "job": job, "allowed": list(ALL_JOBS)}))
        return 1

    print(json.dumps({"event": "job_start", "job": job, "dry_run": dry_run}))
    print_targets()

    crm, cds = log_in()
    store = DocOrgStore.from_uri(GCP_SECRET.MONGO_URI.GCP_SECRET_VALUE)
    try:
        if job == JOB_ORGANIZER:
            return run_organizer(crm, cds, store)
        elif job == JOB_LEARN:
            return run_learn(store, crm, cds, dry_run=dry_run)
        else:
            return run_golden_check(store, crm, cds, dry_run=dry_run)
    finally:
        store.close()


if __name__ == "__main__":

    # debugpy.listen(("0.0.0.0", 5679))
    # debugpy.wait_for_client()
    register_startup_event()
    sys.exit(main())
