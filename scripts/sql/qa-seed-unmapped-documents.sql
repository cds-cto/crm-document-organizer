/* =====================================================================================================
   QA seed: UnMappedDocuments for the document organizer (files not from an email).
   Target : SQL Server, database cds.staging ONLY (the script stops on any other database).
   Writes : INSERT only, into dbo.UnMappedDocuments. No UPDATE / DELETE / DDL.

   How the rows are found later
     DocumentId  1D5A0000-0D00-4000-8000-0000000000NN   (NN = case number)
     OriginDocumentReferenceType 0 (client portal), OriginDocumentReferenceId = JSON {"qa":"Dxx","expect":...,"p":profile,"l":liability} (max 100 chars)
     (SSICRM reads this column only for email files, type 4; the organizer reads it only for type 4 too.)
   CreatedAt is fixed (2025-01-01 + case number minutes); the QA organizer runner reads only these files.

   Only fake data: every test file is a new row pointing at the S3 object of a fake file that
   crm-unmapped-emails/scripts/qa/qa-upload-fake-files.py uploaded once (DocumentId 1D5A0000-0C00-..., kept in
   Retention). The expected profile / liability is a QA fake profile from qa-test-profiles.sql, written into the
   JSON ("p", "l") so the check never reads a real row.

     F1  fake statement of QAUE00000F, account ...8642 (liability 1D5A0000-0B00-...-051)  -> D01, D07
     C1  fake hardship letter of QAUE00000C, no account (profile only)                      -> D02, D05 + D06 (same file twice)
     E1  small logo image (junk / not a client file)                                        -> D03
     D1  fake creditor letter of QAUE00000D, account ending 2468; the row carries profile D -> D04

   Run    : sqlcmd -S <server> -d cds.staging -U <user> -P <pwd> -b -i qa-seed-unmapped-documents.sql
   Again  : run doc-organizer-v2-unmapped-email-cleanup.sql (cdszone2/scripts/qa/doc-organizer-v2-unmapped-email) first; this script stops if test rows exist.
   Check  : cdszone2/scripts/qa/doc-organizer-v2-unmapped-email/doc-organizer-v2-unmapped-email-verify.sql
   ===================================================================================================== */
SET NOCOUNT ON;
SET XACT_ABORT ON;

DECLARE @db_name sysname = DB_NAME();
IF @db_name <> N'cds.staging'
BEGIN
    RAISERROR(N'Stopped: this seed only runs on cds.staging (current: %s).', 16, 1, @db_name);
    RETURN;
END;

IF EXISTS (SELECT 1 FROM dbo.UnMappedDocuments WHERE CONVERT(char(36), DocumentId) LIKE '1D5A0000-0D00-%')
BEGIN
    RAISERROR(N'Stopped: QA files already exist. Run doc-organizer-v2-unmapped-email-cleanup.sql with @dry_run = 0 first.', 16, 1);
    RETURN;
END;

-- >>> FAKE FILES (read-only: fixed ids)
DECLARE @system_user uniqueidentifier = '4BF3569C-88E4-460F-86E9-C64CCD6F88E7';  -- Common.SYSTEM_DEFAULT_SYSTEMEMPLOYEEID

DECLARE @src TABLE (kind varchar(10) PRIMARY KEY, document_id uniqueidentifier, name nvarchar(200), title nvarchar(200),
                    profile_id nvarchar(10), liability_id uniqueidentifier);
INSERT INTO @src (kind, document_id, name, title, profile_id, liability_id)
SELECT s.kind, s.document_id, u.Name, u.Title, s.profile_id, s.liability_id
FROM (VALUES ('F1', CONVERT(uniqueidentifier, '1D5A0000-0C00-4000-8000-0000000000F1'), N'QAUE00000F', CONVERT(uniqueidentifier, '1D5A0000-0B00-4000-8000-000000000051')),
             ('C1', CONVERT(uniqueidentifier, '1D5A0000-0C00-4000-8000-0000000000C1'), N'QAUE00000C', NULL),
             ('E1', CONVERT(uniqueidentifier, '1D5A0000-0C00-4000-8000-0000000000E1'), NULL, NULL),
             ('D1', CONVERT(uniqueidentifier, '1D5A0000-0C00-4000-8000-0000000000D1'), N'QAUE00000D', NULL)
     ) s (kind, document_id, profile_id, liability_id)
JOIN dbo.UnMappedDocuments u ON u.DocumentId = s.document_id;

IF (SELECT COUNT(*) FROM @src) <> 4
   OR (SELECT COUNT(*) FROM dbo.Profiles WHERE Active = 1 AND ProfileId IN (N'QAUE00000F', N'QAUE00000C', N'QAUE00000D')) <> 3
BEGIN
    RAISERROR(N'Stopped: the fake files or fake profiles are missing. Run qa-test-profiles.sql and qa-upload-fake-files.py first.', 16, 1);
    RETURN;
END;
-- <<< FAKE FILES

DECLARE @base_at datetime2 = '2025-01-01T00:00:00';

/* expect (read by doc-organizer-v2-unmapped-email-verify.sql)
     found_profile  the organizer names the source file's profile (status 2 or 4 = sure; 3 = guess only)
     not_client     junk or no client: Retention (6) when junk_retain_on, else Unknown (3); no profile
     untouched      row never written (ModifiedAt = CreatedAt) */
DECLARE @file TABLE (case_code varchar(4) PRIMARY KEY, doc_no int, src_kind varchar(10),
                     keep_profile bit, active bit, expect varchar(20), why nvarchar(300));
INSERT INTO @file (case_code, doc_no, src_kind, keep_profile, active, expect, why)
VALUES
 ('D01', 1, 'F1', 0, 1, 'found_profile', N'Letter of one liability, no profile on the row: organizer should find profile + liability (status 2)'),
 ('D02', 2, 'C1', 0, 1, 'found_profile', N'File staff filed under a profile only: organizer should find the profile'),
 ('D03', 3, 'E1', 0, 1, 'not_client',    N'Small inline signature image: junk, Retention when junk_retain_on, else Unknown'),
 ('D04', 4, 'D1', 1, 1, 'found_profile', N'Client portal upload that already carries the profile: organizer keeps it (keep_crm_profile)'),
 ('D05', 5, 'C1', 0, 1, 'found_profile', N'Same file as D06 (same S3 object, same hash): both should get the same answer'),
 ('D06', 6, 'C1', 0, 1, 'found_profile', N'Same file as D05'),
 ('D07', 7, 'F1', 0, 0, 'untouched',     N'Active = 0: SSICRM search hides it, the organizer never sees it');

BEGIN TRANSACTION;

INSERT INTO dbo.UnMappedDocuments (
    DocumentId, Name, Title, Status, Category, Description, ProfileId, LiabilityId, TransferredAt, TransferredBy,
    Active, CreatedBy, CreatedAt, ModifiedBy, ModifiedAt, OriginDocumentReferenceId, OriginDocumentReferenceType,
    RetentionBy, RetentionAt, ParentId)
SELECT CONVERT(uniqueidentifier, CONCAT('1D5A0000-0D00-4000-8000-', RIGHT(CONCAT('000000000000', f.doc_no), 12))),
       s.name, s.title, 0, NULL, NULL,
       CASE WHEN f.keep_profile = 1 THEN s.profile_id END, NULL, NULL, NULL,
       f.active, @system_user, DATEADD(minute, f.doc_no, @base_at), @system_user, DATEADD(minute, f.doc_no, @base_at),
       j.ref_json, 0,
       NULL, NULL, NULL
FROM @file f
JOIN @src s ON s.kind = f.src_kind
-- short keys: the column is nvarchar(100); p = expected profile, l = expected liability
CROSS APPLY (SELECT f.case_code AS qa, f.expect AS expect,
                    s.profile_id AS p, LOWER(CONVERT(char(36), s.liability_id)) AS l
             FOR JSON PATH, WITHOUT_ARRAY_WRAPPER) j (ref_json);

COMMIT TRANSACTION;

SELECT f.case_code, s.kind AS source_kind, s.document_id AS source_file, s.profile_id AS exp_profile,
       s.liability_id AS exp_liability, f.expect, f.active, f.why
FROM @file f
JOIN @src s ON s.kind = f.src_kind
ORDER BY f.doc_no;
