# Brakes India – Common UAI Function App

Target: existing `brakesIndia-uaipoc`, Python 3.12, Azure Functions v2. `OutlookConnector` and `SAMConnector` are registered. Both source connectors are implemented. Outlook/SAM normalizers, notification, SQL and status processing modules are intentionally empty. No bot, SQL or Teams API access is needed at this stage.

## Setup before deployment

- Exchange: approve and verify mailbox access for `brakesIndiaPoc-outlook-connector`. Prefer scoped Exchange Application RBAC (`Application Mail.Read`) and remove any conflicting unrestricted grant with Infra approval. The folder rule is not a security boundary.
- Outlook: root folder `UAI-Actions` and the working subject-based rule.
- Existing Service Bus `brakesIndia-uaipoc`: queue `ingress-outlook` (Basic, 1 GB, 7-day TTL, max delivery 10, lock 1 minute, dead-letter on expiry). Give the Function App system-assigned identity **Azure Service Bus Data Sender** on that queue.
- Existing storage `brakesindiauaipoc`: private container `outlook-state`. Give the same managed identity **Storage Blob Data Contributor** on that container. Do not replace `AzureWebJobsStorage` or deployment storage.
- Verify Function App host storage and network connectivity to Graph, Service Bus and Blob Storage. Contributor alone may not grant permission to assign IAM roles.

## Function App > Environment variables > App settings

| Setting | Value |
|---|---|
| OUTLOOK_CLIENT_ID | Outlook connector App Registration client ID |
| OUTLOOK_TENANT_ID | Entra tenant ID |
| OUTLOOK_CLIENT_SECRET | Client secret value (not ID) |
| OUTLOOK_MAILBOX | Test mailbox UPN |
| OUTLOOK_RECIPIENT_ID | Same user's Entra object ID |
| OUTLOOK_FOLDER_NAME | UAI-Actions |
| OUTLOOK_POLL_SCHEDULE | 0 */2 * * * * |
| ServiceBusConnection__fullyQualifiedNamespace | brakesindia-uaipoc.servicebus.windows.net |
| OUTLOOK_STATE_ACCOUNT_URL | https://brakesindiauaipoc.blob.core.windows.net |
| AzureWebJobs.OutlookConnector.Disabled | true until ready; false to enable |

Verify hostnames in the portal. No Python credentials to edit. Queue name is in `outlook/connector.py`; container name is in `common/storage.py`. `local.settings.json` contains placeholders only; it is excluded from deployment. Do not upload local settings to Azure or commit actual secrets. Azure host settings already provisioned should be preserved.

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

Set the Azure `AzureWebJobs.OutlookConnector.Disabled` setting to `true` first. In the project root:

```powershell
az login
az account set --subscription "<Subscription ID>"
func azure functionapp publish brakesIndia-uaipoc
```

If the app already contains deployed functions, merge this project into their source first; publishing replaces the deployment. OutlookConnector and SAMConnector should be registered. Set `AzureWebJobs.SAMConnector.Disabled` to `true` before deployment if its dependencies are not ready. Once permission scope, configuration and dependencies are approved, set Disabled to false in Azure. Send a test email with subject `Approval Required - UAI PoC Test`, verify the next timer run, then use Service Bus Explorer **Peek** on `ingress-outlook`. Check `deepLink` opens the original email with the mailbox owner's browser session. Service Bus Explorer requires appropriate data access for the operator separately.

## Behavior and boundaries

- Graph `webLink` is preserved; emails are not modified. Initial sync imports existing messages in the folder. Subsequent runs use Graph delta links and persist a cursor after each successfully published page. Up to 20 pages per run.
- Immutable message ID + mailbox yields a stable SHA-256 action ID. Service Bus Basic has no duplicate detection. Failed checkpoint writes, retries or overlapping deployments can repeat deliveries; the future normalizer must deduplicate by `actionId` in SQL. No consumer is implemented here, so messages accumulate until consumed or TTL expires.
- Removed messages are ignored. Invalid or missing links, HTTP 410 (invalid delta cursor), 429, or other errors stop the run rather than silently advancing the cursor. Investigate failures; a controlled reset can replay prior messages. Do not delete the checkpoint casually. Do not run multiple apps against the same checkpoint.
- No live Azure deployment or authentication test was performed in preparing this package.

References: https://learn.microsoft.com/en-us/azure/azure-functions/functions-reference-python and https://learn.microsoft.com/en-us/graph/delta-query-messages


## SAM approve / reject from UAI (`sam-actions`)

The UAI backend validates the approver, reserves the action in `sh_uai.ActionRequests` and queues it on `sam-actions`. `SAMActionConsumer` calls SAM and records the result.

- Create queue `sam-actions` (max delivery 10, lock 1 minute). Backend identity: **Azure Service Bus Data Sender**; Function App identity: **Azure Service Bus Data Receiver**.
- Run `sql/ActionRequests.sql` on the UAI database.
- Function App settings: `SAM_API_URL` (SAM base URL, no path) and `SAM_ACTION_KEY` (sent as `X-API-Key`; must equal SAM's configured key). Never commit the key.
- SAM call: `POST {SAM_API_URL}/api/sam/integration/requests/{sourceRecordId}/decision` with `{"action","performedBy","comments","actionRequestId"}`. `actionRequestId` is SAM's idempotency key, so retries are safe. 400/401/403/404/409 mark the action Failed (no retry); timeouts and 5xx retry.

## SAM connector – setup and test

### Service Bus and identity

Reuse the existing namespace and system-assigned Function App managed identity. Verify/create `ingress-sam` and `status-update` queues (Basic, 1 GB, TTL 7 days, max delivery 10, lock 1 minute, dead-letter on expiration). Assign Azure Service Bus Data Sender to the Function App identity on both queues in addition to `ingress-outlook`. No receiver role is needed yet. No additional storage or App Registration is required for SAM ingestion.

### Settings and mapping

In `brakesIndia-uaipoc` Function App > Environment variables:

- `SAM_DETAIL_URL_TEMPLATE`: `https://<actual-SAM-host>/requests/{requestId}`. Replace the host and path with the actual SAM React request-detail URL. The placeholder must appear exactly once in the path. This is a proposed path, not verified against the deployed SAM application. Confirm the URL opens a specific request after SAM SSO; SAM must authorize the signed-in user to see it.
- `AzureWebJobs.SAMConnector.Disabled`: `true` until ready; set `false` when ready to test.
- Existing `ServiceBusConnection__fullyQualifiedNamespace` is reused.

In the **SAM App Service backend** (`brakesIndia-uaipoc-sam`) > Environment variables:

- `UAI_SAM_INGEST_URL`: Azure portal > Function App > Functions > SAMConnector > Get function URL, copy the HTTPS endpoint without `?code=...` (route `/api/sam/events`, assuming default route prefix).
- `UAI_SAM_FUNCTION_KEY`: function-level key from SAMConnector > Function keys. Do not use a master/host key or expose it in React. The example backend client sends the key in `x-functions-key`. This is shared-secret authorization for the PoC, not per-user authentication; use stronger service identity/authentication for production.

`brakesIndiaPoc-sam-app` remains the SAM user-login identity. It is not mapped to this Function App. No Graph API permissions or SAM app secret are needed for this connector. Keep existing Function App host settings and UAI SSO unchanged.

### API contract (proposed, adapt to actual SAM backend)

POST `/api/sam/events` with `Content-Type: application/json` and `x-functions-key`. `examples/sam_created.json` and `examples/sam_approved.json` contain test events. Replace recipientId with the test approver's Entra user object ID. Use a unique requestId for each sanction request. `Created` requires version 1 and Pending; `StatusUpdated` requires version >=2 and Approved or Rejected. The SAM backend must assign a monotonically increasing version per source request and keep the same version on retry. `occurredAt` is the actual source event timestamp with timezone. INR amount is a decimal string, not a JSON float. The connector derives a stable action ID from source + request ID and a distinct event ID from action ID + version. The caller does not supply a deep link. Both events preserve the action ID; only the create event contains request details. Do not send the function key or personal data beyond the agreed payload.

### Test via PowerShell (after deployment)

```powershell
$uri = 'https://<actual-function-host>/api/sam/events'
$key = [System.Net.NetworkCredential]::new('', (Read-Host 'SAM function key' -AsSecureString)).Password
$headers = @{'x-functions-key' = $key}
$body = Get-Content .\examples\sam_created.json -Raw | ConvertFrom-Json
$body.recipientId = '<test approver Entra object ID>'
$body.occurredAt = [DateTimeOffset]::UtcNow.ToString('o')
Invoke-RestMethod -Uri $uri -Method Post -Headers $headers -ContentType 'application/json' -Body ($body | ConvertTo-Json)
$update = Get-Content .\examples\sam_approved.json -Raw | ConvertFrom-Json
$update.recipientId = $body.recipientId
$update.requestId = $body.requestId
$update.occurredAt = [DateTimeOffset]::UtcNow.ToString('o')
Invoke-RestMethod -Uri $uri -Method Post -Headers $headers -ContentType 'application/json' -Body ($update | ConvertTo-Json)
Remove-Variable key, headers
```

Expected HTTP 202 after successful Service Bus publish, not after UAI processing. Check Service Bus Explorer **Peek** on `ingress-sam` and `status-update`. Same actionId, distinct eventId. HTTP 400 invalid event; 401/403 authorization or access policy; 500 invalid configuration; 503 publish failure (retry identical event); 413 payload too large. Verify the deep link in an authenticated SAM browser session; the request ID must actually exist in SAM. `examples/sam_backend_client.py` is a server-side integration sample to copy into SAM (excluded from Function deployment), not a complete SAM application. Invoke after SAM commits the create/approval transaction; use an outbox for reliable retry.

Basic Service Bus does not deduplicate or guarantee cross-queue ordering. Future consumers must deduplicate by eventId and apply version-aware status changes, including an update arriving before creation (persist/defer it; never overwrite newer status with Pending). No consumers are registered now; messages accumulate until processed or expire. No actual business approval is performed by the Function. SQL/UAI/Teams/Bot integration is not implemented in this package.

Local pure Python tests: `python -m unittest discover -s tests -v`. Azure SDK/runtime and live service deployment require verification in your environment.

Microsoft HTTP trigger/key reference: https://learn.microsoft.com/en-us/azure/azure-functions/functions-bindings-http-webhook-trigger
