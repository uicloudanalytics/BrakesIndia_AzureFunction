# Brakes India – Common UAI Function App

Target: existing `brakesIndia-uaipoc`, Python 3.12, Azure Functions v2. Registered functions: `OutlookConnector`, `OutlookNormalizer`, `SAMConnector`, `SAMNormalizer`, `SAMActionConsumer`, `TeamsNotificationRouter` and `TeamsOutboxDispatcher`. SQL persistence, Teams delivery and SAM decision processing are implemented.

## Current end-to-end flow

- SAM `RequestCreated` -> `SAMConnector` -> `ingress-sam` -> `SAMNormalizer` -> the assigned approver's SQL notification and delivery outboxes -> `notify-teams`.
- SAM `RequestApproved` / `RequestRejected` use the same ingress queue. They complete the approver's item and create an informational outcome notification for the requester.
- UAI/bot decisions are validated and reserved by the backend, queued on `sam-actions`, executed by `SAMActionConsumer`, then stored as Approved/Rejected. Requester notifications depend on SAM publishing its decision event back to `SAMConnector`.
- Bot comments and Approve/Reject appear only for a Pending SAM request whose recipient matches `approverEmail`. Outcome notifications are read-only.
- Final decisions requeue existing bot outboxes transactionally. The minute-based dispatcher routes them to a PUT of the saved Teams activity ID, updating the original card. An in-flight first delivery whose payload changed is also requeued after its activity ID is saved. Deploy the companion UAI backend changes too; no schema migration is needed. Deployment does not bulk-refresh historical cards.
- Outlook rules must deliver messages to each user's root-level `UAI-Actions` folder. `OutlookConnector` discovers active Microsoft-linked UAI users, reads each authorized mailbox's Graph delta -> `ingress-outlook` -> `OutlookNormalizer` -> SQL and Teams activity notification for that mailbox owner. The Function does not create/manage mailbox rules.

### Teams Processing cards and read-only refresh

Cards include a Teams `refresh` action so message edits can refresh the user-specific
view returned after Approve/Reject. The companion backend accepts `verb: "refresh"`
as an authorized status lookup, never as another decision. Its Processing card also
offers **Refresh status**; a second approval click is not required.

These are personal conversations, so Function cards omit `userIds` to allow Teams
to refresh all participants in the small conversation. Backend invoke responses use
the caller's Teams MRI when available. Automatic refresh follows card display and
message edits, not a polling interval. The dispatcher must still deliver final card
updates; investigate failed outboxes or action consumers if the saved status remains
Pending/Processing.

## Deploying the bot-card fix

**A Git push alone is not a verified deployment path for this repository.** No GitHub
Actions deployment workflow is checked in here. If Azure Deployment Center or another
external pipeline is configured, verify that it deploys the new commit; otherwise
publish explicitly as shown under [Deploy](#deploy).

1. Deploy the companion UAI backend first so it handles the new read-only `refresh`
   verb, then deploy this Function repository.
2. Preserve the existing working settings and resources. This fix introduces **no new
   environment variables, queues or schema migrations**.
3. Check `SAM_TEAMS_BOT_ENABLED=true` and ensure `TeamsNotificationRouter`,
   `TeamsOutboxDispatcher`, `SAMNormalizer` and `SAMActionConsumer` are enabled
   (their `AzureWebJobs.<FunctionName>.Disabled` setting must be absent or `false`).
4. Verify the existing configuration below, then follow the
   [live smoke test](#live-smoke-test-after-deploying-both-apps).

| Existing Function settings/resources | Check |
| --- | --- |
| `SQL_SERVER`, `SQL_DATABASE`, `SQL_USER`, `SQL_PASSWORD` | Same shared UAI database as the backend; Function login can read/update notifications and outboxes |
| `ServiceBusConnection__fullyQualifiedNamespace` | Existing namespace; identity has Data Receiver for consumed queues and Data Sender for published queues |
| `SAM_API_URL`, `SAM_ACTION_KEY`, `SAM_DETAIL_URL_TEMPLATE` | Existing SAM endpoint, integration key and request-detail URL template |
| `BOT_APP_ID`, `BOT_APP_PASSWORD`, `BOT_TENANT_ID` | Existing bot identity, consistent with the backend |
| `TEAMS_APP_ID`, `TEAMS_TENANT_ID`, `TEAMS_CLIENT_ID`, `TEAMS_CLIENT_SECRET` | Existing Teams activity/deep-link configuration |
| `AzureWebJobsStorage` and Outlook settings | Preserve existing host storage, Graph credentials, folder, schedule and checkpoint configuration; see multi-user setup below |
| Queues | Keep `ingress-sam`, `ingress-outlook`, `sam-actions` and `notify-teams` |

The companion backend now requeues bot cards after a SAM status sync. Its database
principal therefore needs `SELECT` and `UPDATE` on `sh_uai.NotificationOutbox`; if it
previously had SELECT-only access, have the DBA grant UPDATE on that table.

Keep all actual credentials in server configuration. Local `*.code-workspace` files
are excluded by both `.gitignore` and `.funcignore`; regression tests remain in Git
but are excluded from Function deployment.

## Setup before deployment

- Exchange: approve and verify mailbox access for `brakesIndiaPoc-outlook-connector`. Prefer scoped Exchange Application RBAC (`Application Mail.Read`) and remove any conflicting unrestricted grant with Infra approval. The folder rule is not a security boundary.
- Outlook: each participating user needs a root folder `UAI-Actions` and their own working subject-based rule.
- Existing Service Bus `brakesIndia-uaipoc`: queue `ingress-outlook` (Basic, 1 GB, 7-day TTL, max delivery 10, lock 1 minute, dead-letter on expiry). Give the Function App system-assigned identity **Azure Service Bus Data Sender** on that queue.
- Existing storage `brakesindiauaipoc`: private container `outlook-state`. Give the same managed identity **Storage Blob Data Contributor** on that container. Do not replace `AzureWebJobsStorage` or deployment storage.
- Verify Function App host storage and network connectivity to Graph, Service Bus and Blob Storage. Contributor alone may not grant permission to assign IAM roles.

## Function App > Environment variables > App settings

| Setting | Value |
| --- | --- |
| `OUTLOOK_CLIENT_ID` | Outlook connector App Registration client ID |
| `OUTLOOK_TENANT_ID` | Same Entra tenant as UAI Microsoft sign-in and the participating mailboxes |
| `OUTLOOK_CLIENT_SECRET` | Client secret value (not ID) |
| `OUTLOOK_FOLDER_NAME` | `UAI-Actions` |
| `OUTLOOK_POLL_SCHEDULE` | `0 */2 * * * *` |
| `ServiceBusConnection__fullyQualifiedNamespace` | `brakesindia-uaipoc.servicebus.windows.net` |
| `OUTLOOK_STATE_ACCOUNT_URL` | `https://brakesindiauaipoc.blob.core.windows.net` |
| `AzureWebJobs.OutlookConnector.Disabled` | `true` until ready; `false` to enable |

Verify hostnames in the portal. Queue name is in `outlook/connector.py`; container name
is in `common/storage.py`. Use `local.settings.example.json` as the local template;
`local.settings.json` is ignored and excluded from deployment. Do not upload local
settings to Azure or commit actual secrets. Preserve existing Azure host settings.

## Multi-user Outlook enrollment

The timer no longer uses one configured mailbox. Every run reads only `id`, `email`
and `azure_oid` from active, non-deleted `dbo.[user]` rows with a nonempty email and
Microsoft object ID. Existing accounts linked through Microsoft sign-in are eligible
even if their original account was not marked SSO. Invalid object IDs or duplicate
email/object-ID mappings fail discovery explicitly rather than risking cross-user
delivery.

For each participant:

1. Sign into **UAI** with the organization's Microsoft account once. Signing into SAM
   alone does not provision this UAI table.
2. Have a provisioned Exchange Online mailbox in `OUTLOOK_TENANT_ID`. The database
   email must identify that mailbox owner; Graph lookup uses their Entra object ID.
3. Ask the Exchange administrator to authorize that mailbox for the connector app,
   using the existing scoped mailbox-access configuration. Creating the folder or
   signing into UAI does **not** grant Graph permissions. Do not broaden access to
   every tenant mailbox just to enable this feature.
4. Create `UAI-Actions` directly under the mailbox root and configure their Outlook
   rule to move/copy the intended messages there.

The folder is checked on every run, including for existing checkpoints. An accessible
mailbox without that folder is logged and skipped; unauthorized, unprovisioned or
unavailable mailboxes are errors, not silent skips. Other users are still attempted,
then the timer reports an aggregate failure. Graph errors include HTTP status and
request ID; other exceptions log their type and internal UAI user ID without leaking
SDK error contents.

The existing mailbox-email/folder checkpoint keys and message deduplication are
preserved when those values are unchanged. Each mailbox has independent progress and
notifications go only to its registered owner, not to the email's To/CC recipients.
Initial enrollment imports messages already in that folder.

Deploy this Function repository after confirming the SQL login can SELECT the three
user columns and Exchange access covers the intended users. No new database schema,
queue or frontend change is required. `OUTLOOK_MAILBOX` and `OUTLOOK_RECIPIENT_ID`
are ignored by the timer and can be removed from its server settings; the former is
still used only by the optional local Graph diagnostic below. Preserve all other
working settings and existing checkpoint blobs.

This is sequential pilot-scale polling: at most 20 pages **per mailbox per run**.
Monitor timer duration, Graph throttling and the Function hosting-plan timeout as
users grow; this is not a tenant-wide mailbox crawler.

## Test Graph locally (optional before deployment)

Install Python 3.12 and Azure Functions Core Tools v4. From this project root, in PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
$env:OUTLOOK_CLIENT_ID="<Client ID>"
$env:OUTLOOK_TENANT_ID="<Tenant ID>"
$env:OUTLOOK_MAILBOX="<Mailbox UPN>"
$env:OUTLOOK_FOLDER_NAME="UAI-Actions"
$env:OUTLOOK_CLIENT_SECRET = [System.Net.NetworkCredential]::new("", (Read-Host "Client secret" -AsSecureString)).Password
python -m outlook.test_graph
Remove-Item Env:OUTLOOK_CLIENT_SECRET
```

This read-only test prints counts and confirms Graph links are present. It does not send to Service Bus. The actual connector uses ManagedIdentityCredential for Azure resources and is intended to run in Azure, not locally.

## Deploy

Publish from this repository's root using an account authorized for the correct Azure
subscription and Function App:

```powershell
az login
az account set --subscription "<Subscription ID>"
func azure functionapp publish brakesIndia-uaipoc
```

Publishing replaces the app's code deployment, so include all existing functions from
this repository. Do not use `--publish-local-settings` or replace existing app settings.
If you deliberately pause a connector during a maintenance window, record its previous
Disabled setting and restore it afterward; do not leave working ingestion disabled.

Confirm that the publish succeeded and all seven functions listed above are registered.
The UAI backend should already be deployed; now run the smoke test. Use Service Bus Explorer **Peek**
for read-only queue inspection; it requires data access for the operator separately.

## Behavior and boundaries

- Graph `webLink` is preserved; emails are not modified. Initial sync imports existing messages in each user's folder. Subsequent runs use independent Graph delta links and persist a cursor after each successfully published page. Up to 20 pages per mailbox per run.
- Immutable message ID + mailbox yields a stable SHA-256 action ID. Service Bus Basic has no duplicate detection. Failed checkpoint writes, retries or overlapping deployments can repeat deliveries; `save_notification` deduplicates by source application and event ID in SQL.
- Removed messages are ignored. Invalid or missing links, HTTP 410 (invalid delta cursor), 429, or other errors stop that mailbox without advancing the failed page's cursor; the timer attempts the other mailboxes, then reports failure. Investigate failures; a deleted/recreated folder or invalid cursor may require a controlled reset that can replay prior messages. Do not delete checkpoints casually. Do not run multiple apps against the same checkpoints.
- No live Azure deployment or authentication test was performed in preparing this package.

References:
[Azure Functions Python](https://learn.microsoft.com/en-us/azure/azure-functions/functions-reference-python)
and [Graph message delta](https://learn.microsoft.com/en-us/graph/delta-query-messages).

## SAM approve / reject from UAI (`sam-actions`)

The UAI backend validates the approver, reserves the action in `sh_uai.ActionRequests` and queues it on `sam-actions`. `SAMActionConsumer` calls SAM and records the result.

- Create queue `sam-actions` (max delivery 10, lock 1 minute). Backend identity: **Azure Service Bus Data Sender**; Function App identity: **Azure Service Bus Data Receiver**.
- Run `sql/ActionRequests.sql` on the UAI database.
- Function App settings: `SAM_API_URL` (SAM base URL, no path) and `SAM_ACTION_KEY` (sent as `X-API-Key`; must equal SAM's configured key). Never commit the key.
- SAM call: `POST {SAM_API_URL}/api/sam/integration/requests/{sourceRecordId}/decision` with `{"action","performedBy","comments","actionRequestId"}`. `actionRequestId` is SAM's idempotency key, so retries are safe. 400/401/403/404/409 mark the action Failed (no retry); timeouts and 5xx retry.

## SAM connector – setup and test

### Service Bus and identity

Reuse the existing namespace and system-assigned Function App managed identity. Verify/create `ingress-sam` and `notify-teams` queues (Basic, 1 GB, TTL 7 days, max delivery 10, lock 1 minute, dead-letter on expiration), plus `ingress-outlook` and `sam-actions`. The Function needs Data Receiver for consumed queues and Data Sender for published queues. Current SAM decision events use `ingress-sam`, not the legacy `status-update` queue.

### Settings and mapping

In `brakesIndia-uaipoc` Function App > Environment variables:

- `SAM_DETAIL_URL_TEMPLATE`: `https://<actual-SAM-host>/requests/{requestId}`. Replace the host and path with the actual SAM React request-detail URL. The placeholder must appear exactly once in the path. This is a proposed path, not verified against the deployed SAM application. Confirm the URL opens a specific request after SAM SSO; SAM must authorize the signed-in user to see it.
- `AzureWebJobs.SAMConnector.Disabled`: `true` until ready; set `false` when ready to test.
- Existing `ServiceBusConnection__fullyQualifiedNamespace` is reused.

In the **SAM App Service backend** (`brakesIndia-uaipoc-sam`) > Environment variables:

- `UAI_SAM_INGEST_URL`: Azure portal > Function App > Functions > SAMConnector > Get function URL, copy the HTTPS endpoint without `?code=...` (route `/api/sam/events`, assuming default route prefix).
- `UAI_SAM_FUNCTION_KEY`: function-level key from SAMConnector > Function keys. Do not use a master/host key or expose it in React. The example backend client sends the key in `x-functions-key`. This is shared-secret authorization for the PoC, not per-user authentication; use stronger service identity/authentication for production.

`brakesIndiaPoc-sam-app` remains the SAM user-login identity. It is not mapped to this Function App. No Graph API permissions or SAM app secret are needed for this connector. Keep existing Function App host settings and UAI SSO unchanged.

### Current SAM API contract

POST `/api/sam/events` with `Content-Type: application/json` and `x-functions-key`. Current events use `sourceSystem: "SAM"`, a UUID `sourceRecordId`, `requesterEmail`, `approverEmail`, `referenceNumber`, `title`, `amount`, `currency`, `priority` and timezone-qualified `occurredAt`. New requests use `eventType: "RequestCreated"`, `status: "Pending"`, version 1. Decisions use `RequestApproved` / `RequestRejected`, matching Approved / Rejected status and version >=2. Retry an event with the same version and body. Deep links and stable IDs are derived internally.

The JSON examples and `test_sam_payload.py` describe an older contract (`source`, `requestId`, `Created` / `StatusUpdated`); do not use them for current live requests. Current creation/decision fixtures and connector tests are in `tests/test_sam_decision.py`.

### Live smoke test (after deploying both apps)

1. Use two test accounts: requester A and approver B. Create a real test request in SAM assigned to B. Only B should receive an actionable approval card.
2. Approve in SAM as B. B's UAI item and original bot card must show Approved; A's outcome notification must have no decision controls.
3. Repeat with new requests, approving/rejecting through UAI and the bot. Check Processing -> Approved/Rejected in UAI, the matching SAM status, and final original bot card after the dispatcher runs. An unauthorized user must not be able to submit a decision.
   The bot card should update without another Approve/Reject click. **Refresh status**
   must read the latest saved result without adding an `ActionRequests` row or sending
   another message to `sam-actions`.
4. Send a test email matching the existing Outlook rule. Verify it reaches the configured folder, then UAI and the Teams activity feed, and that Open source opens the original email.
5. Inspect Function failures, queue dead letters and failed outboxes if any hop is missing. Do not replay real business approvals while troubleshooting.

HTTP 202 from SAMConnector means Service Bus accepted the event, not that SQL/Teams processing completed. HTTP 400 indicates an invalid event; 500 configuration failure; 503 publish failure (retry the identical event); 413 oversized payload. SAM should publish after committing its transaction and use an outbox for reliable retries.

Basic Service Bus does not deduplicate or guarantee ordering. SQL deduplication handles repeated event IDs; version-aware reconciliation of a decision arriving before its creation is not implemented. Ensure SAM publishes creation before decisions and monitor failures; ordering is still a limitation, not a verified guarantee.

### Local validation

From this repository's root, with the existing Python environment activated:

```powershell
python -m unittest tests.test_bot_notifications tests.test_sam_decision tests.test_sam_actions tests.test_payload -v
```

The full discovery suite additionally runs the obsolete-contract tests noted above.
SQL Server execution, deployed Azure services, Teams delivery and mailbox rules require
live verification in your environment.

Reference:
[Azure Functions HTTP triggers and keys](https://learn.microsoft.com/en-us/azure/azure-functions/functions-bindings-http-webhook-trigger).
