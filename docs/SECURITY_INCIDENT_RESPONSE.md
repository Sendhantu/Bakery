# Security Incident Response & Forensic Readiness

This document describes how SweetCrumbs Bakery detects, investigates, and responds to security incidents using in-application audit and security event data. It does **not** replace infrastructure runbooks for cloud providers, DNS, or network edge controls.

## Data sources

| Source | Purpose | Mutability |
|--------|---------|------------|
| `audit_logs` | Business/admin actions (refunds, role changes, inventory) | Append-only via ORM guards |
| `security_events` | Authentication, authorization, AI denials, integration failures | Append-only via ORM guards |
| `login_history` | Login success/failure timeline | Operational table |
| `user_sessions` | Server-side session revocation | Mutable for revocation only |
| Application logs | Errors, 5xx spikes, task failures | Configure retention at deploy layer |

Security and audit records intentionally **exclude** passwords, tokens, cookies, CSRF values, full payment payloads, and secret keys.

## Configurable retention (recommended)

Set these in deployment environment or log shipping configuration — the app stores rows until pruned externally:

| Data | Suggested retention | Notes |
|------|---------------------|-------|
| `security_events` | 90–180 days | Extend if regulatory review requires |
| `audit_logs` | 1–7 years | Financial/audit events may need longer retention |
| `login_history` | 90 days | IP retained only where privacy policy allows |
| Application stdout logs | 30–90 days | Do not log request bodies with credentials |

Prune with scheduled jobs or DBA scripts. Do not retain sensitive payloads indefinitely.

## Secret rotation readiness

Rotate these credentials after compromise or scheduled policy — **never store values in git**:

- `SECRET_KEY` / `JWT_SECRET_KEY` — invalidates sessions and signed reset links
- Database credentials (`DATABASE_URL` / MySQL user)
- Redis / Celery broker URLs (`REDIS_URL`, `CELERY_*`)
- Mail provider credentials (`MAIL_*`)
- Cloudinary / object storage keys (`CLOUDINARY_*`)
- Payment webhook secrets (`PAYMENT_WEBHOOK_SECRET`, provider-specific secrets)
- Firebase / push notification credentials (`FIREBASE_*`, FCM)
- OAuth client secrets (`GOOGLE_CLIENT_SECRET`, etc.)
- `FINANCIAL_DATA_ENCRYPTION_KEY` — requires re-encryption planning before rotation

After rotation: redeploy all portals/workers, invalidate active sessions where applicable, and verify webhooks/integrations.

## Alertable events (monitoring hooks)

These event types are suitable for future alerting — paging is **not** implemented in-app:

- Repeated `AUTHZ_DENIED` / `AUTH_LOGIN_FAILED` from one actor/IP
- `REFUND_CREATED` / manual financial overrides outside business hours
- `webhook_signature_failed` spikes
- Celery financial task failures (worker logs)
- Elevated HTTP 5xx rates (reverse proxy / Render metrics)

## Scenario playbooks

### Suspected account compromise

1. **Revoke sessions** — Admin → employee management: revoke all sessions for the user, or set employee status to suspended (auto-revokes sessions).
2. **Force credential reset** — Issue a new temporary password or trigger customer password reset email.
3. **Inspect events** — Admin → Security (`/admin/security`) and Audit (`/admin/audit`) filtered by actor and date.
4. **Review role changes** — Filter audit actions `employee_role_changed`, `role_permissions_changed`.
5. **Do not** automatically disable unrelated legitimate accounts.

The application cannot block IPs at the firewall; use hosting provider or WAF controls if needed.

### Leaked application secret

1. Generate new secret values in a secure store.
2. Update environment variables for **all** portals (customer Render service, local admin/delivery).
3. Redeploy / restart processes.
4. Rotate dependent credentials (DB, Redis, webhooks) if the leak scope is unknown.
5. Review `security_events` and audit logs around the disclosure window.
6. Invalidate user sessions if `SECRET_KEY` or JWT secret was exposed.

### Payment anomaly

1. Pause manual corrections — restrict finance users temporarily via RBAC if needed.
2. Run finance reconciliation reports (Finance module / audit portal).
3. Filter audit for `order_refunded`, `order_cancelled`, `financial_transaction_created`, `cod_payment_collected`.
4. Cross-check `security_events` for `REFUND_CREATED` and webhook verification failures.
5. Escalate to payment provider with order IDs — full card data is not stored in-app.

### Unauthorized document access

1. Filter `security_events` for `PRIVATE_DOCUMENT_ACCESS_DENIED` and `AUTHZ_DENIED` on audit routes.
2. Verify auditor/admin role assignments in audit trail.
3. Rotate shared document links or storage credentials if external URLs were exposed.
4. Confirm authorization fix in RBAC before closing incident.

## Session invalidation

Sessions are invalidated when:

- Password changes (`AUTH_PASSWORD_CHANGED` + session revocation)
- Role changes (`ROLE_CHANGED` + session revocation)
- Employee suspension/termination (RBAC status change)
- Explicit session revoke (admin action)

Active browser sessions are validated on admin portal requests via `user_sessions` and `force_logout_before`.

## AI security

Aggregate events only — no full chat transcripts in security logs:

- `AI_CROSS_CUSTOMER_ACCESS_DENIED`
- `AI_TOOL_REQUEST_DENIED`
- `AI_PROVIDER_FALLBACK`
- `AI_MALFORMED_PROVIDER_OUTPUT`

## What the application cannot do

- Rotate cloud infrastructure secrets automatically
- Block network traffic or deploy WAF rules
- Send on-call pages (integrate external monitoring)
- Provide cryptographic tamper-proof audit chains (records are DB-enforced append-only, not hash-chained)
