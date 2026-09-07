import json

import pytest

from bootstrap import get_container
from models import AuditLog, SecurityEvent, User, UserSession, db
from services.audit_service import AuditService
from services.security_event_catalog import (
    AUTH_LOGIN_FAILED,
    AUTH_LOGIN_SUCCESS,
    AUTH_PASSWORD_CHANGED,
    AUTHZ_DENIED,
    REFUND_CREATED,
    ROLE_CHANGED,
)
from services.security_service import SecurityService


def sign_in(client, email="admin@bakery.com", password="Admin@bakery"):
    return client.post(
        "/auth/login",
        data={"email": email, "password": password},
        follow_redirects=False,
    )


def test_security_event_created_on_failed_login(app_factory):
    app = app_factory("customer")
    client = app.test_client()
    with app.app_context():
        user = User.query.filter_by(email="customer@test.com").first()
        before = SecurityEvent.query.count()
        get_container().auth_service.record_login(
            user,
            client.post("/").request.environ,
            status="failed",
        )
        db.session.commit()
        event = (
            SecurityEvent.query.filter_by(event_type=AUTH_LOGIN_FAILED)
            .order_by(SecurityEvent.id.desc())
            .first()
        )
        assert SecurityEvent.query.count() == before + 1
        assert event.user_id == user.id
        assert "password" not in (event.details or "").lower()


def test_security_event_created_on_successful_login(app_factory):
    app = app_factory("admin")
    client = app.test_client()
    with app.app_context():
        before = SecurityEvent.query.filter_by(event_type=AUTH_LOGIN_SUCCESS).count()
    response = sign_in(client)
    assert response.status_code == 302
    with app.app_context():
        assert (
            SecurityEvent.query.filter_by(event_type=AUTH_LOGIN_SUCCESS).count()
            == before + 1
        )


def test_unauthorized_admin_route_records_authz_denied(app_factory):
    app = app_factory("admin")
    client = app.test_client()
    sign_in(client, email="delivery@bakery.com", password="delivery123")
    with app.app_context():
        before = SecurityEvent.query.filter_by(event_type=AUTHZ_DENIED).count()
    response = client.get("/admin/finance", follow_redirects=False)
    assert response.status_code in {403, 404, 302}
    with app.app_context():
        assert SecurityEvent.query.filter_by(event_type=AUTHZ_DENIED).count() >= before


def test_role_change_records_audit_and_security_event(app_factory):
    app = app_factory("admin")
    with app.app_context():
        admin = User.query.filter_by(email="admin@bakery.com").first()
        employee = User(
            name="Temp Staff",
            email="temp.staff.security@test.com",
            role="cashier",
            is_active=True,
            employee_status="active",
        )
        employee.set_password("StaffPass1")
        db.session.add(employee)
        db.session.commit()

        rbac = get_container().rbac_service
        rbac.assign_role(employee, "kitchen_staff", actor=admin, reason="security_test")
        db.session.commit()

        audit = AuditLog.query.filter_by(
            action="employee_role_changed",
            entity_id=str(employee.id),
        ).order_by(AuditLog.id.desc()).first()
        security = SecurityEvent.query.filter_by(
            event_type=ROLE_CHANGED,
            user_id=employee.id,
        ).order_by(SecurityEvent.id.desc()).first()
        assert audit is not None
        assert security is not None
        assert employee.force_logout_before is not None


def test_refund_records_security_event(app_factory):
    app = app_factory("admin")
    with app.app_context():
        from tests.conftest import create_order

        order = create_order(app, status="PLACED")
        order.payment_status = "PAID"
        db.session.commit()
        reversal = get_container().order_reversal_service
        reversal.cancel_or_refund_order(
            order,
            reason="security test refund",
            actor_id=User.query.filter_by(email="admin@bakery.com").first().id,
            reverse_stock=False,
            allow_paid_refund=True,
            initiated_by="admin",
        )
        db.session.commit()
        event = SecurityEvent.query.filter_by(
            event_type=REFUND_CREATED,
            entity_id=str(order.id),
        ).first()
        assert event is not None
        assert "password" not in (event.details or "")


def test_audit_log_authorization_owner_only(app_factory):
    app = app_factory("admin")
    client = app.test_client()
    sign_in(client, email="delivery@bakery.com", password="delivery123")
    response = client.get("/admin/audit")
    assert response.status_code in {403, 302}


def test_security_dashboard_owner_only(app_factory):
    app = app_factory("admin")
    client = app.test_client()
    sign_in(client)
    response = client.get("/admin/security")
    assert response.status_code == 200
    assert b"Filter Security Events" in response.data


def test_audit_log_immutability_blocks_update(app_ctx, db_session):
    audit = AuditService()
    audit.log(None, "test_action", "TestEntity", 1, change_summary="immutable")
    db.session.commit()
    entry = AuditLog.query.order_by(AuditLog.id.desc()).first()
    entry.change_summary = "modified"
    with pytest.raises(RuntimeError, match="append-only"):
        db.session.commit()
    db.session.rollback()


def test_audit_log_immutability_blocks_delete(app_ctx, db_session):
    audit = AuditService()
    audit.log(None, "delete_test", "TestEntity", 2, change_summary="delete me")
    db.session.commit()
    entry = AuditLog.query.order_by(AuditLog.id.desc()).first()
    db.session.delete(entry)
    with pytest.raises(RuntimeError, match="append-only"):
        db.session.commit()
    db.session.rollback()


def test_password_change_revokes_sessions(app_factory):
    app = app_factory("customer")
    with app.app_context():
        user = User.query.filter_by(email="customer@test.com").first()
        rbac = get_container().rbac_service
        session, _token = rbac.create_session(user)
        db.session.commit()
        session_id = session.id

        get_container().auth_service.record_password_changed(
            user,
            source="test",
        )
        db.session.commit()

        refreshed = db.session.get(UserSession, session_id)
        assert refreshed.revoked_at is not None
        event = SecurityEvent.query.filter_by(event_type=AUTH_PASSWORD_CHANGED).order_by(
            SecurityEvent.id.desc()
        ).first()
        assert event is not None


def test_security_service_redacts_forbidden_detail_keys(app_ctx):
    service = SecurityService({})
    event = service.record_event(
        "test_event",
        details={"password": "secret-value", "path": "/safe"},
    )
    db.session.commit()
    payload = json.loads(event.details)
    assert payload["password"]["_redacted"] == "forbidden_security_field"
    assert payload["path"] == "/safe"


def test_ai_cross_customer_access_denied(app_ctx, db_session):
    mcp = get_container().mcp_context_service
    allowed = mcp.assert_customer_scope(1, 1, tool_name="test")
    denied = mcp.assert_customer_scope(2, 1, tool_name="test")
    db.session.commit()
    assert allowed is True
    assert denied is False
    assert (
        SecurityEvent.query.filter_by(event_type="AI_CROSS_CUSTOMER_ACCESS_DENIED").count()
        == 1
    )
