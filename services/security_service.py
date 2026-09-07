import hashlib
import hmac
import json
from datetime import timedelta

from flask import has_request_context, request

from clock import utcnow
from exceptions import ValidationError
from models import BackupVerification, SecurityEvent, db
from .security_event_catalog import FORBIDDEN_DETAIL_KEYS


def _client_ip():
    if not has_request_context():
        return None
    forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return forwarded or request.remote_addr


def _user_agent():
    if not has_request_context():
        return None
    return (request.headers.get("User-Agent") or "")[:200]


def _request_correlation_id():
    if not has_request_context():
        return None
    return (
        getattr(request, "request_id", None)
        or request.headers.get("X-Request-ID")
        or request.headers.get("X-Correlation-ID")
    )


def _sanitize_details(details):
    if details is None:
        return None
    if not isinstance(details, dict):
        return {"value": str(details)[:500]}

    sanitized = {}
    for key, value in details.items():
        key_lower = str(key).lower()
        if key_lower in FORBIDDEN_DETAIL_KEYS or any(
            forbidden in key_lower for forbidden in FORBIDDEN_DETAIL_KEYS
        ):
            sanitized[key] = {"_redacted": "forbidden_security_field"}
            continue
        if isinstance(value, dict):
            sanitized[key] = _sanitize_details(value)
        elif isinstance(value, (list, tuple)):
            sanitized[key] = [
                _sanitize_details(item) if isinstance(item, dict) else str(item)[:200]
                for item in value[:20]
            ]
        else:
            sanitized[key] = value
    return sanitized


class SecurityService:
    def __init__(self, config):
        self.config = config

    def record_event(
        self,
        event_type,
        *,
        severity="warning",
        user_id=None,
        actor_id=None,
        branch_id=None,
        path=None,
        entity_type=None,
        entity_id=None,
        outcome=None,
        reason=None,
        correlation_id=None,
        details=None,
    ):
        payload = _sanitize_details(details or {})
        if entity_type:
            payload["entity_type"] = entity_type
        if entity_id is not None:
            payload["entity_id"] = str(entity_id)
        if outcome:
            payload["outcome"] = outcome
        if reason:
            payload["reason"] = str(reason)[:500]
        correlation = correlation_id or _request_correlation_id()
        if correlation:
            payload["correlation_id"] = str(correlation)[:80]

        event = SecurityEvent(
            event_type=(event_type or "").strip()[:80],
            severity=(severity or "warning").strip()[:20],
            user_id=user_id,
            actor_id=actor_id,
            branch_id=branch_id,
            path=(path or (request.path if has_request_context() else "") or "")[:255],
            ip_address=_client_ip(),
            user_agent=_user_agent(),
            details=json.dumps(payload, sort_keys=True, default=str) if payload else None,
        )
        db.session.add(event)
        return event

    def query_events(
        self,
        *,
        event_type=None,
        actor_id=None,
        user_id=None,
        severity=None,
        start_date=None,
        end_date=None,
        page=1,
        per_page=50,
    ):
        from services.analytics_service import _exclusive_end, _parse_date

        query = SecurityEvent.query
        if event_type:
            query = query.filter(SecurityEvent.event_type == event_type)
        if actor_id:
            query = query.filter(SecurityEvent.actor_id == actor_id)
        if user_id:
            query = query.filter(SecurityEvent.user_id == user_id)
        if severity:
            query = query.filter(SecurityEvent.severity == severity)
        if start_date:
            query = query.filter(SecurityEvent.created_at >= _parse_date(start_date))
        if end_date:
            query = query.filter(SecurityEvent.created_at < _exclusive_end(end_date))
        query = query.order_by(SecurityEvent.created_at.desc())
        page = max(1, int(page or 1))
        per_page = min(max(1, int(per_page or 50)), 200)
        return query.paginate(page=page, per_page=per_page, error_out=False)

    def distinct_event_types(self, limit=100):
        rows = (
            db.session.query(SecurityEvent.event_type)
            .distinct()
            .order_by(SecurityEvent.event_type.asc())
            .limit(limit)
            .all()
        )
        return [row[0] for row in rows if row[0]]

    def verify_webhook(
        self,
        provider,
        payload,
        signature,
        *,
        event_id,
        event_type=None,
        timestamp=None,
        secret=None,
    ):
        provider = (provider or "").strip().lower()
        event_id = (event_id or "").strip()
        if not provider or not event_id:
            raise ValidationError("Webhook provider and event id are required.")

        payload_bytes = payload if isinstance(payload, bytes) else str(payload or "").encode()
        payload_hash = hashlib.sha256(payload_bytes).hexdigest()
        existing = WebhookEventLog.query.filter_by(
            provider=provider,
            event_id=event_id,
        ).first()
        if existing:
            existing.replayed = True
            existing.processing_status = "duplicate"
            self.record_event(
                "webhook_replay_blocked",
                severity="warning",
                details={"provider": provider, "event_id": event_id},
            )
            return existing, False

        from models import WebhookEventLog

        log = WebhookEventLog(
            provider=provider,
            event_id=event_id,
            event_type=(event_type or "")[:120],
            payload_hash=payload_hash,
            signature_status="pending",
            processing_status="received",
        )
        db.session.add(log)

        resolved_secret = secret or self.config.get(f"{provider.upper()}_WEBHOOK_SECRET", "")
        if not resolved_secret:
            log.signature_status = "missing_secret"
            log.processing_status = "rejected"
            log.error_details = "Webhook secret is not configured."
            self.record_event(
                "webhook_secret_missing",
                severity="high",
                details={"provider": provider, "event_id": event_id},
            )
            return log, False

        if timestamp is not None:
            try:
                sent_at = int(timestamp)
                now = int(utcnow().timestamp())
                tolerance = int(self.config.get("WEBHOOK_TIMESTAMP_TOLERANCE_SECONDS", 300))
                if abs(now - sent_at) > max(30, tolerance):
                    log.signature_status = "stale_timestamp"
                    log.processing_status = "rejected"
                    self.record_event(
                        "webhook_stale_timestamp",
                        severity="warning",
                        details={"provider": provider, "event_id": event_id},
                    )
                    return log, False
            except (TypeError, ValueError):
                log.signature_status = "invalid_timestamp"
                log.processing_status = "rejected"
                return log, False

        expected = hmac.new(
            resolved_secret.encode(),
            payload_bytes,
            hashlib.sha256,
        ).hexdigest()
        provided = (signature or "").replace("sha256=", "").strip()
        if not hmac.compare_digest(expected, provided):
            log.signature_status = "invalid"
            log.processing_status = "rejected"
            self.record_event(
                "webhook_signature_failed",
                severity="high",
                details={"provider": provider, "event_id": event_id},
            )
            return log, False

        log.signature_status = "valid"
        log.processing_status = "verified"
        log.processed_at = utcnow()
        return log, True

    def infrastructure_status(self):
        recent_cutoff = utcnow() - timedelta(hours=24)
        return {
            "force_https": bool(self.config.get("FORCE_HTTPS")),
            "secure_cookies": bool(self.config.get("SESSION_COOKIE_SECURE")),
            "csrf_enabled": bool(self.config.get("WTF_CSRF_ENABLED")),
            "rate_limit_storage": self.config.get("RATELIMIT_STORAGE_URI", ""),
            "csp_enabled": bool(self.config.get("CONTENT_SECURITY_POLICY")),
            "backup_recent": BackupVerification.query.filter(
                BackupVerification.verified_at >= recent_cutoff,
                BackupVerification.status == "verified",
            ).count(),
        }
