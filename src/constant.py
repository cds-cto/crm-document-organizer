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
    SSICRM_URL = "https://ssiapi.com/api"
    CDS_URL = "https://api.cdszone2.com/api/organizer/process"
    MONGO_DB = "cts-database"
    JUNK_HASH_COLLECTION = "crm-doc-orgainzer-attachment_hashes"
    # v2 (email-first flow, see README "Doc organizer v2")
    CDS_V2_URL = "https://api.cdszone2.com/api/organizer/v2"
    DOC_ORG_PREFIX = "crm-doc-organizer-"  # same as cdszone2 [DOC_ORG] collection_prefix
