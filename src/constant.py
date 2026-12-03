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


# ********** App Settings (not secret) **********
class APP_SETTING:
    SSICRM_URL = "https://ssiapi.com/api"  # production
    # SSICRM_URL = "https://ssi-crm.com/api"  # Staging

    MONGO_DB = "cts-database"
    # CDS_V2_URL = "http://host.docker.internal:80/api/organizer/v2" # local cdszone2 seen from the organizer container
    CDS_V2_URL = "https://api.cdszone2.com/api/organizer/v2"  # production
    DOC_ORG_PREFIX = "crm-doc-organizer-"  # same as cdszone2 [DOC_ORG] collection_prefix
