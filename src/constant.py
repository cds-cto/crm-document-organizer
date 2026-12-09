import os


# ********** GCP Secret Manager **********
class GCP_SECRET:
    # format: user:password
    class SSICRM_LOGIN:
        GCP_SECRET_NAME = "ssicrm-login-cred-docorganizer"
        GCP_SECRET_VALUE = None

    # format: user:password
    class CDS_LOGIN:
        GCP_SECRET_NAME = "cdszone2-auth-api-cred"
        GCP_SECRET_VALUE = None

    # MongoDB connection string
    class MONGO_URI:
        GCP_SECRET_NAME = "MONGO-URI-CRM-DOCUMENT-ORGANIZER"
        GCP_SECRET_VALUE = None


def get_url(name: str, default: str) -> str:
    """Base URL from env `name`, or the production default. main.print_targets logs it on every run."""
    return (os.getenv(name) or "").strip().rstrip("/") or default


# ********** App Settings (not secret) **********
class APP_SETTING:
    # Production by default. Staging / local: set the env, e.g. SSICRM_URL=https://ssi-crm.com/api and
    # CDS_V2_URL=http://host.docker.internal:80/api/organizer/v2 (local cdszone2 seen from the container).
    SSICRM_URL = get_url("SSICRM_URL", "https://ssiapi.com/api")
    CDS_V2_URL = get_url("CDS_V2_URL", "https://api.cdszone2.com/api/organizer/v2")
    MONGO_DB = "cts-database"
    DOC_ORG_PREFIX = "crm-doc-organizer-"  # same as cdszone2 [DOC_ORG] collection_prefix
    # Real runs always use the real collections. Only scripts/qa/qa-run-organizer.py sets "_test" (in memory),
    # so no env value can point a real run at the QA collections.
    DOC_ORG_SUFFIX = ""
