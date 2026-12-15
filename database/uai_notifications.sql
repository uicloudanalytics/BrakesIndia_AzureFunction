-- UAI notification tables written by the SAMNormalizer function (already created in BrakesIndiaDB).
-- sh_uai.Notifications: one row per source event. sh_uai.NotificationOutbox: one row per delivery channel.
-- Required grant for the function's SQL user:
--   GRANT SELECT, INSERT, UPDATE ON SCHEMA::sh_uai TO <your_sql_user>;

CREATE TABLE sh_uai.Notifications
(
    NotificationId UNIQUEIDENTIFIER NOT NULL
        CONSTRAINT PK_Notifications
        PRIMARY KEY DEFAULT NEWSEQUENTIALID(),

    EventId NVARCHAR(100) NOT NULL,
    SourceApp NVARCHAR(100) NOT NULL,
    SourceRecordId NVARCHAR(100) NULL,

    RecipientUserId NVARCHAR(100) NOT NULL,
    RecipientEmail NVARCHAR(255) NULL,

    Title NVARCHAR(255) NOT NULL,
    Message NVARCHAR(MAX) NOT NULL,
    Priority NVARCHAR(30) NOT NULL
        CONSTRAINT DF_Notifications_Priority DEFAULT 'Medium',

    RedirectUrl NVARCHAR(1000) NULL,
    Payload NVARCHAR(MAX) NULL,

    IsRead BIT NOT NULL
        CONSTRAINT DF_Notifications_IsRead DEFAULT 0,

    CreatedAt DATETIME2(3) NOT NULL
        CONSTRAINT DF_Notifications_CreatedAt DEFAULT SYSUTCDATETIME(),

    ReadAt DATETIME2(3) NULL,

    CONSTRAINT UQ_Notifications_Source_Event
        UNIQUE (SourceApp, EventId),

    CONSTRAINT CK_Notifications_Priority
        CHECK (Priority IN ('High', 'Medium', 'Low')),

    CONSTRAINT CK_Notifications_Payload_JSON
        CHECK (Payload IS NULL OR ISJSON(Payload) = 1)
);


-- TABLE 2: NotificationOutbox
CREATE TABLE sh_uai.NotificationOutbox
(
    OutboxId BIGINT IDENTITY(1,1) NOT NULL
        CONSTRAINT PK_NotificationOutbox PRIMARY KEY,

    NotificationId UNIQUEIDENTIFIER NOT NULL,

    Channel NVARCHAR(50) NOT NULL
        CONSTRAINT DF_NotificationOutbox_Channel DEFAULT 'Teams',

    Status NVARCHAR(30) NOT NULL
        CONSTRAINT DF_NotificationOutbox_Status DEFAULT 'Pending',

    AttemptCount INT NOT NULL
        CONSTRAINT DF_NotificationOutbox_AttemptCount DEFAULT 0,

    NextAttemptAt DATETIME2(3) NULL,
    LastAttemptAt DATETIME2(3) NULL,
    SentAt DATETIME2(3) NULL,

    TeamsMessageId NVARCHAR(255) NULL,
    ErrorMessage NVARCHAR(MAX) NULL,

    CreatedAt DATETIME2(3) NOT NULL
        CONSTRAINT DF_NotificationOutbox_CreatedAt DEFAULT SYSUTCDATETIME(),

    UpdatedAt DATETIME2(3) NOT NULL
        CONSTRAINT DF_NotificationOutbox_UpdatedAt DEFAULT SYSUTCDATETIME(),

    CONSTRAINT FK_NotificationOutbox_Notifications
        FOREIGN KEY (NotificationId)
        REFERENCES sh_uai.Notifications(NotificationId),

    CONSTRAINT UQ_NotificationOutbox_Notification_Channel
        UNIQUE (NotificationId, Channel),

    CONSTRAINT CK_NotificationOutbox_Status
        CHECK (Status IN ('Pending', 'Processing', 'Sent', 'Failed')),

    CONSTRAINT CK_NotificationOutbox_AttemptCount
        CHECK (AttemptCount >= 0)
);
