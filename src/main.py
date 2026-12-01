#!/usr/bin/env python3
import json
import debugpy
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from constant import GCP_SECRET
from services import SSICRMService, CDSZone2Service, DocumentProcessingFlow, DocOrgFlow, DocOrgStore, JunkFileService
from start_up import register_startup_event, split_user_pass

# Debug
# import debugpy
# debugpy.listen(("0.0.0.0", 5679))


def run_v1(crm: SSICRMService, cds: CDSZone2Service):
    """Old sequential loop, kept for rollback: ORGANIZER_FLOW=v1."""
    junk_files = JunkFileService(GCP_SECRET.MONGO_URI.GCP_SECRET_VALUE)
    flow = DocumentProcessingFlow(crm, cds, junk_files)
    try:
        results = flow.process_all_unmapped(save_to_ssicrm=True, limit=None)
    finally:
        junk_files.close()
    print(json.dumps(results, indent=2))


def run_v2(crm: SSICRMService, cds: CDSZone2Service):
    store = DocOrgStore.from_uri(GCP_SECRET.MONGO_URI.GCP_SECRET_VALUE)
    try:
        summary = DocOrgFlow(crm, cds, store).run_once()
    finally:
        store.close()
    print(json.dumps({"event": "organizer_run_done", **summary}, default=str))


def main():
    ssicrm_user, ssicrm_pass = split_user_pass(GCP_SECRET.SSICRM_LOGIN)
    cds_user, cds_pass = split_user_pass(GCP_SECRET.CDS_LOGIN)

    crm = SSICRMService()
    crm.login(ssicrm_user, ssicrm_pass)
    cds = CDSZone2Service(username=cds_user, password=cds_pass)

    if os.getenv("ORGANIZER_FLOW", "v2").strip().lower() == "v1":
        run_v1(crm, cds)
    else:
        run_v2(crm, cds)


if __name__ == "__main__":
    # debugpy.listen(("0.0.0.0", 5679))
    # debugpy.wait_for_client()
    # breakpoint()
    register_startup_event()
    main()
