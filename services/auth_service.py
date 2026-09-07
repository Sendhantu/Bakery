from datetime import datetime

from models import LoginHistory, db
from repositories import UserRepository
from clock import utcnow
from utils.security import admin_2fa_provision, get_login_lockout_window
from .security_event_catalog import (
    AUTH_LOGIN_BLOCKED,
    AUTH_LOGIN_FAILED,
    AUTH_LOGIN_SUCCESS,
    AUTH_PASSWORD_CHANGED,
    AUTH_PASSWORD_RESET_REQUESTED,
)


class AuthService:
    def __init__(self, user_repository=None, security_service=None):
        self.user_repository = user_repository or UserRepository()
        self.security_service = security_service

    def _security(self):
        if self.security_service is not None:
            return self.security_service
        try:
            from bootstrap import get_container

            return get_container().security_service
        except Exception:
            return None

    def get_user_by_email(self, email):
        return self.user_repository.get_by_email(email)

    def record_login(self, user, request, status="success"):
        user_agent = request.headers.get("User-Agent", "")[:200]
        ip_address = request.headers.get("X-Forwarded-For", request.remote_addr)
        if status == "success":
            user.last_seen_at = utcnow()
        db.session.add(
            LoginHistory(
                user_id=user.id,
                ip_address=ip_address,
                device=user_agent,
                status=status,
            )
        )
        security = self._security()
        if security is None:
            return
        event_map = {
            "success": (AUTH_LOGIN_SUCCESS, "info"),
            "failed": (AUTH_LOGIN_FAILED, "warning"),
            "inactive": (AUTH_LOGIN_FAILED, "warning"),
            "blocked": (AUTH_LOGIN_BLOCKED, "warning"),
        }
        event_type, severity = event_map.get(status, (AUTH_LOGIN_FAILED, "warning"))
        security.record_event(
            event_type,
            severity=severity,
            user_id=user.id,
            actor_id=user.id,
            outcome=status,
            reason=status if status != "success" else "authenticated",
            details={"portal_role": request.blueprint or ""},
        )

    def record_password_reset_requested(self, user):
        security = self._security()
        if security is None:
            return
        security.record_event(
            AUTH_PASSWORD_RESET_REQUESTED,
            severity="info",
            user_id=user.id,
            actor_id=user.id,
            outcome="requested",
            reason="password_reset_email_queued",
        )

    def record_password_changed(self, user, *, source="unknown", actor_id=None):
        security = self._security()
        if security is not None:
            security.record_event(
                AUTH_PASSWORD_CHANGED,
                severity="info",
                user_id=user.id,
                actor_id=actor_id or user.id,
                outcome="changed",
                reason=source,
            )
        try:
            from bootstrap import get_container

            get_container().rbac_service.invalidate_sessions_after_credential_change(
                user,
                actor_id=actor_id,
            )
        except Exception:
            pass

    def get_recent_failed_attempts(self, user, config):
        window_start = utcnow() - get_login_lockout_window(config)
        last_success = self.user_repository.last_success(user.id, window_start)
        failures = self.user_repository.recent_failures(user.id, window_start)
        if last_success:
            failures = failures.filter(LoginHistory.login_time > last_success.login_time)
        return failures

    def is_user_locked_out(self, user, config):
        try:
            max_attempts = int(config.get("LOGIN_MAX_ATTEMPTS", 5))
        except (TypeError, ValueError):
            max_attempts = 5
        if max_attempts <= 0:
            return False, 0

        failures = self.get_recent_failed_attempts(user, config)
        last_failed = failures.order_by(LoginHistory.login_time.desc()).first()
        failure_count = failures.count()
        if failure_count < max_attempts or last_failed is None:
            return False, 0

        unlock_at = last_failed.login_time + get_login_lockout_window(config)
        if unlock_at <= utcnow():
            return False, 0

        remaining_seconds = int((unlock_at - utcnow()).total_seconds())
        remaining_minutes = max(1, (remaining_seconds + 59) // 60)
        return True, remaining_minutes

    def admin_2fa_hooks(self, config):
        return admin_2fa_provision(config)
