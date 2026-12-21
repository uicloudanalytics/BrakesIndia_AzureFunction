-- Approve / Reject requests submitted from UAI. Run once on the UAI database (Azure SQL) before deploying.
-- The UAI backend also creates it on startup if its SQL login may, but run this script to be sure.
IF OBJECT_ID('sh_uai.ActionRequests', 'U') IS NULL
BEGIN
    CREATE TABLE sh_uai.ActionRequests (
        ActionRequestId NVARCHAR(100)    NOT NULL PRIMARY KEY,
        NotificationId  UNIQUEIDENTIFIER NOT NULL,
        SourceRecordId  NVARCHAR(100)    NOT NULL,
        Action          NVARCHAR(10)     NOT NULL,   -- Approve / Reject
        PerformedBy     NVARCHAR(255)    NOT NULL,
        Comments        NVARCHAR(MAX)    NULL,
        Status          NVARCHAR(20)     NOT NULL,   -- Reserved / Queued / Processing / Completed / Failed
        ResultStatus    NVARCHAR(20)     NULL,       -- Approved / Rejected
        ErrorMessage    NVARCHAR(500)    NULL,
        CreatedAt       DATETIME2        NOT NULL DEFAULT SYSUTCDATETIME(),
        UpdatedAt       DATETIME2        NOT NULL DEFAULT SYSUTCDATETIME()
    );

    -- one live request per notification (a Failed one may be retried): prevents duplicate submissions
    CREATE UNIQUE INDEX UX_ActionRequests_Live
        ON sh_uai.ActionRequests (NotificationId)
        WHERE Status <> 'Failed';
END
