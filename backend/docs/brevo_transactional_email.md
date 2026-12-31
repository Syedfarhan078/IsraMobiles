# ISRA MOBILES — Brevo & Unified Transactional Email Architecture (Phase 2A)

This document covers environment configuration, transactional delivery boundaries, and webhook security for ISRA MOBILES email delivery.

## 1. Environment Variables (Names Only)

Configure these variables in Render (never commit real secrets or `.env` files to Git):

| Variable | Purpose | Default / Fallback |
| --- | --- | --- |
| `EMAIL_DELIVERY_BACKEND` | Explicit provider selection (`brevo`, `apps_script`, `console`, `in_memory`) | Falls back to `EMAIL_OTP_DELIVERY_BACKEND`, then Apps Script if configured, then `console` when `DEBUG=True`, otherwise fails safe (`UnconfiguredProductionEmailProvider`) |
| `BREVO_API_KEY` | Private Brevo v3 API key (`api-key` header) | Required when `EMAIL_DELIVERY_BACKEND=brevo` |
| `BREVO_SENDER_EMAIL` | Verified Brevo sender email address | Required when `EMAIL_DELIVERY_BACKEND=brevo` |
| `BREVO_SENDER_NAME` | Sender display name | `ISRA MOBILES` |
| `BREVO_REPLY_TO_EMAIL` | Optional Reply-To email address | Empty (omitted) |
| `BREVO_API_TIMEOUT_SECONDS` | Short HTTPS API timeout in seconds | `10` |
| `BREVO_WEBHOOK_TOKEN` | Bearer token required on `POST /api/notifications/webhooks/brevo/` | Empty (webhook endpoint fails closed with HTTP `503`) |
| `SHOP_OWNER_EMAIL` | Comma/semicolon-separated owner/staff email recipients for order alerts | Optional |
| `REPAIR_STAFF_EMAIL` | Optional dedicated repair staff recipient list (falls back to `SHOP_OWNER_EMAIL`) | Optional |

Existing legacy Google Apps Script settings (`GOOGLE_APPS_SCRIPT_OTP_URL`, `GOOGLE_APPS_SCRIPT_OTP_SECRET`, `EMAIL_OTP_DELIVERY_BACKEND`) remain supported during transition. Setting `EMAIL_DELIVERY_BACKEND=brevo` never silently falls back to Google Apps Script on Brevo errors.

## 2. OTP vs Transactional Outbox Boundaries

- **OTP emails (`customers.otp.issue_otp`)**:
  - Intentionally **not** queued in `EmailOutbox` so expired or delayed verification codes are never replayed later by retry workers.
  - `EmailOTP` records are committed in a short PostgreSQL transaction first, provider HTTP delivery runs strictly **outside** open DB transactions/locks, and delivery failures invalidate that OTP record cleanly.
- **Transactional emails (`notifications.models.EmailOutbox`)**:
  - Orders (`order_placed`, `order_confirmed`, `order_ready_for_pickup`, `order_shipped`, `order_delivered`, `order_picked_up`, `order_cancelled`, `order_expired_cancelled`), Payments (`payment_captured`, `upi_utr_submitted`, `upi_payment_rejected`), and Repairs (`booking_created`, `staff_booking_alert`, status updates) create idempotent `EmailOutbox` rows atomically inside business transactions and dispatch synchronously via `transaction.on_commit()` in the web request worker after commit.
  - Synchronous `on_commit` dispatch runs after PostgreSQL commit inside the Gunicorn request process (there is no Celery/Redis worker queue). Failed or stale entries are safely persisted and retried later via:
    ```bash
    python manage.py retry_failed_emails --limit 50
    ```
    Legacy repair cron compatibility (`python manage.py retry_failed_repair_notifications`) also routes through the unified outbox safely.

## 3. Acceptance vs Delivery & Brevo Webhook Security

- HTTP `201` with `messageId` from Brevo (`POST https://api.brevo.com/v3/smtp/email`) moves an `EmailOutbox` row to `ACCEPTED_BY_PROVIDER` (**not** `DELIVERED`).
- Network timeouts or malformed 2xx responses without a `messageId` move an entry to `UNKNOWN`, which is **never** automatically retried.
- Permanent provider rejections (400, 401, 403, 404, 422, invalid recipients) set `next_retry_at=None` and do not auto-retry. Transient errors (402, 429, 5xx, pre-send connection errors) schedule exponential backoff up to 5 attempts.
- **Brevo Webhook (`POST /api/notifications/webhooks/brevo/`)**:
  - Brevo transactional webhooks do **not** sign payloads with an HMAC request-body signature. They support `Authorization: Bearer <token>` and IP range allowlisting (`1.179.112.0/20`, `172.246.240.0/20`).
  - The webhook endpoint is **fail-closed**: it returns HTTP `503` if `BREVO_WEBHOOK_TOKEN` is unset, `401`/`403` on missing/mismatched Bearer tokens (using constant-time comparison), and deduplicates callbacks in `EmailWebhookEvent`.
  - When deployed behind Render's shared reverse proxy, edge IP allowlisting alone is not enforced inside the Django app; only enable `BREVO_WEBHOOK_TOKEN` using a high-entropy random secret kept strictly private between Brevo webhook settings and Render environment variables.


---

## 4. Stale `SENDING` Lock Recovery & Webhook Correlation Rules (Phase 2D)

- **Timeout-Safe Stale Lock Recovery (`notifications/outbox.py`):**
  - `get_stale_sending_cutoff()` sets the `SENDING` lock expiration floor to `max(STALE_SENDING_LOCK_MINUTES * 60, max(BREVO_API_TIMEOUT_SECONDS, GOOGLE_APPS_SCRIPT_OTP_TIMEOUT_SECONDS) + 60)` seconds so an active in-flight HTTP call with a longer timeout is never prematurely reclaimed by `retry_failed_emails` or concurrent dispatchers.
  - Both `EmailOutbox` (`dispatch_email_outbox_entry`, `retry_eligible_email_outbox_entries`) and `RepairNotificationLog` (`dispatch_repair_notification_log`, `get_retryable_repair_notification_q`) share this boundary.
- **Strict Webhook Outbox Correlation (`POST /api/notifications/webhooks/brevo/`):**
  - In addition to fail-closed `BREVO_WEBHOOK_TOKEN` Bearer verification (constant-time compare) and idempotent `EmailWebhookEvent` deduplication, matching a callback to `EmailOutbox` requires **both** `provider_name='brevo'` **and** a non-empty case-insensitive `recipient_email` match matching the payload's `email` field.
  - Callbacks with a missing/mismatched `email` or non-`brevo` outbox provider are recorded as `EmailWebhookEvent` rows (for auditability) and counted as `unmatched` without modifying `EmailOutbox` state.

## 5. Production Email & Webhook Manual Verification Checklist

Environment variable **names** required on Render (do not expose secrets):

- Core Brevo Delivery: `EMAIL_DELIVERY_BACKEND`, `BREVO_API_KEY`, `BREVO_SENDER_EMAIL`, `BREVO_SENDER_NAME`, `BREVO_REPLY_TO_EMAIL` (optional), `BREVO_API_TIMEOUT_SECONDS`, `BREVO_WEBHOOK_TOKEN`
- Recipients: `ORDER_NOTIFICATION_EMAILS`, `REPAIR_NOTIFICATION_EMAILS`
- Emergency Rollback Fallback: `GOOGLE_APPS_SCRIPT_OTP_URL`, `GOOGLE_APPS_SCRIPT_OTP_SECRET`, `GOOGLE_APPS_SCRIPT_OTP_TIMEOUT_SECONDS` (switching `EMAIL_DELIVERY_BACKEND=apps_script` restores Apps Script without code changes)

Manual live checks to perform after deploy:

1. Request a login OTP in Email OTP fallback and confirm inbox delivery via verified `BREVO_SENDER_EMAIL`.
2. Place a controlled test order (then cancel via Admin if needed) or transition a test repair appointment and verify:
   - Customer confirmation reaches verified email only.
   - Owner/staff alert reaches `ORDER_NOTIFICATION_EMAILS` / `REPAIR_NOTIFICATION_EMAILS`.
   - `EmailOutbox` row transitions from `PENDING`/`SENDING` to `ACCEPTED_BY_PROVIDER` with `provider_name='brevo'` and `provider_message_id` populated.
3. Verify Brevo webhook integration sends signed `Authorization: Bearer <BREVO_WEBHOOK_TOKEN>` callbacks for `delivered` / `hard_bounce` and updates `EmailOutbox` to `DELIVERED` without downgrading already delivered messages.
4. Run `python manage.py retry_failed_emails --dry-run` (or `--limit 50`) in Render shell to confirm only `FAILED`/`PENDING`/stale `SENDING` rows are targeted (`ACCEPTED_BY_PROVIDER`, `DELIVERED`, and `UNKNOWN` remain untouched).
