# SAM Azure Functions (SAMIngestion + SAMNormalizer)

| Function | Where | What it does |
|---|---|---|
| `sam_ingestion` | `function_app.py` | HTTP `POST /api/sam-events`. Validates a SAM event and publishes it to the Service Bus queue (`SERVICEBUS_QUEUE`). The unique event id travels as the Service Bus message id. |
| `sam_normalizer` | `function_app.py` | Service Bus trigger on the `SERVICEBUS_QUEUE` queue (namespace from `ServiceBusConnection__fullyQualifiedNamespace`). Normalizes each event into the standard UAI notification and, in ONE SQL transaction, inserts `Notifications` and `NotificationOutbox` (Teams / Pending). |

| File | Purpose |
|---|---|
| `function_app.py` | `sam_ingestion` (HTTP) and `sam_normalizer` (Service Bus trigger, `handle_message`). |
| `normalizer.py` | All SAMNormalizer logic in one file: validation, normalization, optional Graph lookup of the object id, and the SQL Server insert (Notifications + NotificationOutbox in one transaction). |
| `database/uai_notifications.sql` | DDL of the two existing tables, for reference. Not run by the functions. |

## What SAMNormalizer does
1. Receives a batch of messages and, for each, checks it has a message id (the SAM outbox `EventId`) and valid JSON with all mandatory fields (known event type and status).
2. Picks the recipient: the **approver** when a request is created, the **requester** when it is approved or rejected.
3. Looks up the recipient's Entra object id through Graph when configured (else `RecipientUserId` holds the email).
4. Inserts the notification (the database generates `NotificationId`) and its outbox row in one transaction.
5. A replayed event (same `SourceApp` + `EventId`) is detected, logged as `duplicate`, and the message is completed without a second record.
6. Settlement is explicit: **complete** only after the database commit; **dead-letter** (with the reason) a message that can never succeed, such as bad JSON or missing fields; **abandon** on any other failure, so Service Bus redelivers it and moves it to the dead-letter queue itself after the queue's max delivery count. Nothing is silently dropped.
