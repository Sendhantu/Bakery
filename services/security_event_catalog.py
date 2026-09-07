"""Central security/audit event categories for incident response.

These constants are intentionally coarse-grained. Do not log every HTTP
request — only meaningful security, authorization, and financial events.
"""

from __future__ import annotations

# Authentication
AUTH_LOGIN_SUCCESS = "AUTH_LOGIN_SUCCESS"
AUTH_LOGIN_FAILED = "AUTH_LOGIN_FAILED"
AUTH_LOGIN_BLOCKED = "AUTH_LOGIN_BLOCKED"
AUTH_PASSWORD_RESET_REQUESTED = "AUTH_PASSWORD_RESET_REQUESTED"
AUTH_PASSWORD_CHANGED = "AUTH_PASSWORD_CHANGED"

# Authorization
AUTHZ_DENIED = "AUTHZ_DENIED"
PRIVATE_DOCUMENT_ACCESS_DENIED = "PRIVATE_DOCUMENT_ACCESS_DENIED"

# Role / permission administration
ROLE_CHANGED = "ROLE_CHANGED"
ROLE_PERMISSIONS_CHANGED = "ROLE_PERMISSIONS_CHANGED"

# Financial / operational overrides
REFUND_CREATED = "REFUND_CREATED"
ORDER_CANCELLED = "ORDER_CANCELLED"
ADMIN_PAYMENT_OVERRIDE = "ADMIN_PAYMENT_OVERRIDE"
COD_PAYMENT_CORRECTION = "COD_PAYMENT_CORRECTION"
INVENTORY_MANUAL_ADJUSTMENT = "INVENTORY_MANUAL_ADJUSTMENT"
GIFT_CARD_MANUAL_ADJUSTMENT = "GIFT_CARD_MANUAL_ADJUSTMENT"
DELIVERY_REASSIGNED = "DELIVERY_REASSIGNED"

# AI security (aggregate — no full conversation text)
AI_CROSS_CUSTOMER_ACCESS_DENIED = "AI_CROSS_CUSTOMER_ACCESS_DENIED"
AI_TOOL_REQUEST_DENIED = "AI_TOOL_REQUEST_DENIED"
AI_PROVIDER_FALLBACK = "AI_PROVIDER_FALLBACK"
AI_MALFORMED_PROVIDER_OUTPUT = "AI_MALFORMED_PROVIDER_OUTPUT"

# Infrastructure / integration (existing webhook events remain lowercase)
WEBHOOK_SIGNATURE_FAILED = "webhook_signature_failed"
WEBHOOK_REPLAY_BLOCKED = "webhook_replay_blocked"

SECURITY_EVENT_TYPES = frozenset(
    {
        AUTH_LOGIN_SUCCESS,
        AUTH_LOGIN_FAILED,
        AUTH_LOGIN_BLOCKED,
        AUTH_PASSWORD_RESET_REQUESTED,
        AUTH_PASSWORD_CHANGED,
        AUTHZ_DENIED,
        PRIVATE_DOCUMENT_ACCESS_DENIED,
        ROLE_CHANGED,
        ROLE_PERMISSIONS_CHANGED,
        REFUND_CREATED,
        ORDER_CANCELLED,
        ADMIN_PAYMENT_OVERRIDE,
        COD_PAYMENT_CORRECTION,
        INVENTORY_MANUAL_ADJUSTMENT,
        GIFT_CARD_MANUAL_ADJUSTMENT,
        DELIVERY_REASSIGNED,
        AI_CROSS_CUSTOMER_ACCESS_DENIED,
        AI_TOOL_REQUEST_DENIED,
        AI_PROVIDER_FALLBACK,
        AI_MALFORMED_PROVIDER_OUTPUT,
        WEBHOOK_SIGNATURE_FAILED,
        WEBHOOK_REPLAY_BLOCKED,
        "webhook_secret_missing",
        "webhook_stale_timestamp",
    }
)

# Keys that must never appear in security event detail payloads.
FORBIDDEN_DETAIL_KEYS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "csrf_token",
        "session_cookie",
        "authorization",
        "bearer",
        "api_key",
        "api_secret",
        "card_number",
        "cvv",
        "gateway_payload",
    }
)
