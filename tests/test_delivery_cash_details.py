"""Tests for the delivery agent cash ledger detail page and collection tracking."""

from datetime import timedelta
from decimal import Decimal

import pytest

from clock import utcnow
from exceptions import ValidationError
from models import (
    Branch,
    Delivery,
    DeliveryAgent,
    DeliveryCashLedger,
    Order,
    SalaryRecord,
    User,
    db,
)
from services.delivery_cash_service import DeliveryCashService


def sign_in(test_client, email, password):
    return test_client.post(
        "/auth/login",
        data={"email": email, "password": password},
        follow_redirects=False,
    )


def make_agent(*, name, branch=None, user=None):
    agent = DeliveryAgent(
        name=name,
        branch_id=branch.id if branch else None,
        user_id=user.id if user else None,
    )
    db.session.add(agent)
    db.session.flush()
    return agent


def make_cod_order(
    *,
    agent,
    total=Decimal("250"),
    branch_id=None,
    status="OUT_FOR_DELIVERY",
    payment_status="PENDING",
):
    customer = User.query.filter_by(email="customer@test.com").first()
    assert customer is not None
    order = Order(
        order_number=Order.generate_order_number(),
        user_id=customer.id,
        branch_id=branch_id,
        status=status,
        subtotal=Decimal(str(total)),
        total=Decimal(str(total)),
        payment_method="COD",
        payment_status=payment_status,
        fulfillment_type="DELIVERY",
        address_line1="1 Test Lane",
        city="Coimbatore",
        pincode="641002",
        phone="9999999999",
        delivery_slot="09:00 - 11:00",
        delivery_date=utcnow().date() + timedelta(days=1),
    )
    db.session.add(order)
    db.session.flush()
    db.session.add(
        Delivery(
            order_id=order.id,
            agent_id=agent.id,
            assigned_time=utcnow(),
            status="ASSIGNED",
        )
    )
    db.session.commit()
    return order.id


def make_branch_manager(branch, *, email, name):
    user = User(
        name=name,
        email=email,
        role="branch_manager",
        admin_tier="manager",
        branch_id=branch.id,
        is_active=True,
    )
    user.set_password("RolePass1")
    db.session.add(user)
    db.session.flush()
    return user


def seeded_agent():
    user = User.query.filter_by(email="delivery@bakery.com").first()
    assert user is not None
    agent = DeliveryAgent.query.filter_by(user_id=user.id).first()
    assert agent is not None
    return agent


# ---------------------------------------------------------------------------
# Service-level ledger accounting
# ---------------------------------------------------------------------------


def test_service_rebuilds_running_balance_and_totals(app):
    with app.app_context():
        agent = seeded_agent()
        service = DeliveryCashService()
        order_id = make_cod_order(agent=agent, total=Decimal("100"))

        service.record_cod_collection(
            agent_id=agent.id,
            order_id=order_id,
            amount=Decimal("100"),
            actor_id=agent.user_id,
            order_due=Decimal("100"),
            transaction_ref="COLLECT-1",
        )
        service.record_handover(
            agent_id=agent.id,
            amount=Decimal("40"),
            actor_id=agent.user_id,
            reference="DEP-1",
        )
        service.record_cod_collection(
            agent_id=agent.id,
            order_id=order_id,
            amount=Decimal("60"),
            actor_id=agent.user_id,
            order_due=Decimal("100"),
            transaction_ref="COLLECT-2",
        )
        db.session.commit()

        entries = (
            DeliveryCashLedger.query.filter_by(agent_id=agent.id)
            .order_by(DeliveryCashLedger.id.asc())
            .all()
        )
        assert [e.balance_after for e in entries] == [
            Decimal("100.00"),
            Decimal("60.00"),
            Decimal("120.00"),
        ]
        assert [e.previous_balance for e in entries] == [
            Decimal("0.00"),
            Decimal("100.00"),
            Decimal("60.00"),
        ]
        assert service.current_balance(agent.id) == Decimal("120.00")
        assert service.order_collected_total(order_id, agent.id) == Decimal("160.00")


def test_service_idempotent_collection_by_transaction_ref(app):
    with app.app_context():
        agent = seeded_agent()
        service = DeliveryCashService()
        order_id = make_cod_order(agent=agent, total=Decimal("250"))

        first = service.record_cod_collection(
            agent_id=agent.id,
            order_id=order_id,
            amount=Decimal("250"),
            transaction_ref="COLLECT-IDEM",
        )
        second = service.record_cod_collection(
            agent_id=agent.id,
            order_id=order_id,
            amount=Decimal("250"),
            transaction_ref="COLLECT-IDEM",
        )
        db.session.commit()

        assert first.id == second.id
        assert (
            DeliveryCashLedger.query.filter_by(
                agent_id=agent.id, transaction_ref="COLLECT-IDEM"
            ).count()
            == 1
        )
        assert service.current_balance(agent.id) == Decimal("250.00")


def test_service_duplicate_handover_reference_is_rejected(app):
    with app.app_context():
        agent = seeded_agent()
        service = DeliveryCashService()
        order_id = make_cod_order(agent=agent, total=Decimal("250"))
        service.record_cod_collection(
            agent_id=agent.id, order_id=order_id, amount=Decimal("250")
        )
        service.record_handover(
            agent_id=agent.id, amount=Decimal("100"), reference="DEP-DUP"
        )
        db.session.commit()

        with pytest.raises(ValidationError):
            service.record_handover(
                agent_id=agent.id, amount=Decimal("50"), reference="DEP-DUP"
            )
        db.session.rollback()

        assert (
            DeliveryCashLedger.query.filter_by(
                agent_id=agent.id, action="cash_handover"
            ).count()
            == 1
        )


def test_service_shortage_recovery_records_salary_and_cannot_overdraw(app):
    with app.app_context():
        agent = seeded_agent()
        service = DeliveryCashService()
        order_id = make_cod_order(agent=agent, total=Decimal("100"))
        service.record_cod_collection(
            agent_id=agent.id, order_id=order_id, amount=Decimal("100")
        )
        db.session.commit()

        service.record_recovery(
            agent=agent,
            amount=Decimal("100"),
            recovery_method="salary_deduction",
            actor_id=agent.user_id,
        )
        db.session.commit()

        assert service.current_balance(agent.id) == Decimal("0.00")
        salary = SalaryRecord.query.filter_by(status="deducted").first()
        assert salary is not None
        assert salary.amount == Decimal("-100.00")

        with pytest.raises(ValidationError):
            service.record_recovery(
                agent=agent,
                amount=Decimal("50"),
                recovery_method="salary_deduction",
            )
        db.session.rollback()


def test_service_cash_status_transitions_are_validated(app):
    with app.app_context():
        agent = seeded_agent()
        service = DeliveryCashService()

        service.set_cash_status(agent, "COLLECTED", actor_id=agent.user_id)
        assert agent.cash_status == "COLLECTED"

        with pytest.raises(ValidationError):
            service.set_cash_status(agent, "SHORTAGE_RECOVERED")
        db.session.rollback()

        with pytest.raises(ValidationError):
            service.set_cash_status(agent, "NOT_A_STATUS")


# ---------------------------------------------------------------------------
# Admin routes
# ---------------------------------------------------------------------------


def test_admin_records_collection_through_route(admin_client):
    with admin_client.application.app_context():
        agent = seeded_agent()
        order_id = make_cod_order(agent=agent, total=Decimal("250"))
        agent_id = agent.id

    sign_in(admin_client, "admin@bakery.com", "Admin@bakery")
    response = admin_client.post(
        f"/admin/delivery-cash/{agent_id}/collect",
        data={"order_id": order_id, "amount": "250", "notes": "Full COD"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Cash collection recorded" in response.data

    with admin_client.application.app_context():
        entry = (
            DeliveryCashLedger.query.filter_by(
                order_id=order_id, action="cod_collected"
            ).first()
        )
        assert entry is not None
        assert entry.amount == Decimal("250.00")
        assert entry.status == "VERIFIED"
        order = db.session.get(Order, order_id)
        assert order.payment_status == "PAID"
        assert (
            DeliveryCashService().current_balance(agent_id) == Decimal("250.00")
        )


def test_admin_partial_collection_tracks_remaining_due(admin_client):
    with admin_client.application.app_context():
        agent = seeded_agent()
        order_id = make_cod_order(agent=agent, total=Decimal("400"))
        agent_id = agent.id

    sign_in(admin_client, "admin@bakery.com", "Admin@bakery")
    first = admin_client.post(
        f"/admin/delivery-cash/{agent_id}/collect",
        data={"order_id": order_id, "amount": "150"},
        follow_redirects=True,
    )
    assert b"Cash collection recorded" in first.data

    with admin_client.application.app_context():
        order = db.session.get(Order, order_id)
        service = DeliveryCashService()
        assert service.order_collected_total(order_id, agent_id) == Decimal("150.00")
        assert service.order_remaining_due(order, agent_id) == Decimal("250.00")

    second = admin_client.post(
        f"/admin/delivery-cash/{agent_id}/collect",
        data={"order_id": order_id, "amount": "250"},
        follow_redirects=True,
    )
    assert b"Cash collection recorded" in second.data

    with admin_client.application.app_context():
        order = db.session.get(Order, order_id)
        service = DeliveryCashService()
        assert service.order_remaining_due(order, agent_id) == Decimal("0.00")
        assert order.payment_status == "PAID"

    over = admin_client.post(
        f"/admin/delivery-cash/{agent_id}/collect",
        data={"order_id": order_id, "amount": "50"},
        follow_redirects=True,
    )
    assert b"already been fully collected" in over.data


def test_admin_failed_collection_does_not_write_ledger(admin_client):
    with admin_client.application.app_context():
        agent = seeded_agent()
        order_id = make_cod_order(agent=agent, total=Decimal("100"))
        agent_id = agent.id

    sign_in(admin_client, "admin@bakery.com", "Admin@bakery")
    response = admin_client.post(
        f"/admin/delivery-cash/{agent_id}/collect",
        data={"order_id": order_id, "amount": "500"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"cannot exceed the remaining due" in response.data

    with admin_client.application.app_context():
        assert (
            DeliveryCashLedger.query.filter_by(
                agent_id=agent_id, action="cod_collected"
            ).count()
            == 0
        )


def test_pending_handover_only_reduces_balance_after_verification(admin_client):
    with admin_client.application.app_context():
        agent = seeded_agent()
        order_id = make_cod_order(agent=agent, total=Decimal("250"))
        agent_id = agent.id

    sign_in(admin_client, "admin@bakery.com", "Admin@bakery")
    admin_client.post(
        f"/admin/delivery-cash/{agent_id}/collect",
        data={"order_id": order_id, "amount": "250"},
        follow_redirects=True,
    )
    handover = admin_client.post(
        f"/admin/delivery-cash/{agent_id}/handover",
        data={
            "amount": "100",
            "reference": "DEP-PENDING",
            "verification_status": "pending",
        },
        follow_redirects=True,
    )
    assert b"Cash handover recorded" in handover.data

    with admin_client.application.app_context():
        service = DeliveryCashService()
        entry = DeliveryCashLedger.query.filter_by(
            agent_id=agent_id, action="cash_handover"
        ).first()
        assert entry is not None
        assert entry.status == "PENDING"
        assert service.current_balance(agent_id) == Decimal("250.00")
        entry_id = entry.id

    verify = admin_client.post(
        f"/admin/delivery-cash/entry/{entry_id}/verify",
        data={},
        follow_redirects=True,
    )
    assert b"Cash handover verified" in verify.data

    with admin_client.application.app_context():
        service = DeliveryCashService()
        entry = db.session.get(DeliveryCashLedger, entry_id)
        assert entry.status == "VERIFIED"
        assert entry.verified_at is not None
        assert service.current_balance(agent_id) == Decimal("150.00")


def test_duplicate_handover_reference_is_rejected_through_route(admin_client):
    with admin_client.application.app_context():
        agent = seeded_agent()
        order_id = make_cod_order(agent=agent, total=Decimal("250"))
        agent_id = agent.id

    sign_in(admin_client, "admin@bakery.com", "Admin@bakery")
    admin_client.post(
        f"/admin/delivery-cash/{agent_id}/collect",
        data={"order_id": order_id, "amount": "250"},
        follow_redirects=True,
    )
    admin_client.post(
        f"/admin/delivery-cash/{agent_id}/handover",
        data={"amount": "100", "reference": "DEP-ROUTE-DUP"},
        follow_redirects=True,
    )
    duplicate = admin_client.post(
        f"/admin/delivery-cash/{agent_id}/handover",
        data={"amount": "50", "reference": "DEP-ROUTE-DUP"},
        follow_redirects=True,
    )
    assert b"already been recorded" in duplicate.data

    with admin_client.application.app_context():
        assert (
            DeliveryCashLedger.query.filter_by(
                agent_id=agent_id, action="cash_handover"
            ).count()
            == 1
        )


def test_agent_detail_page_shows_live_balance(admin_client):
    with admin_client.application.app_context():
        agent = seeded_agent()
        order_id = make_cod_order(agent=agent, total=Decimal("250"))
        agent_id = agent.id
        DeliveryCashService().record_cod_collection(
            agent_id=agent_id,
            order_id=order_id,
            amount=Decimal("250"),
            order_due=Decimal("250"),
        )
        db.session.commit()

    sign_in(admin_client, "admin@bakery.com", "Admin@bakery")
    response = admin_client.get(f"/admin/delivery-cash/{agent_id}")
    assert response.status_code == 200
    assert b"Delivery Staff" in response.data
    assert b"Record Customer Cash Collection" in response.data
    assert b"Ledger Transactions" in response.data
    assert "\u20b9250".encode() in response.data

    with admin_client.application.app_context():
        assert (
            DeliveryCashService().current_balance(agent_id) == Decimal("250.00")
        )


def test_ledger_list_links_to_agent_detail(admin_client):
    with admin_client.application.app_context():
        agent_id = seeded_agent().id

    sign_in(admin_client, "admin@bakery.com", "Admin@bakery")
    response = admin_client.get("/admin/delivery-cash")
    assert response.status_code == 200
    assert b"View Details / Manage Cash" in response.data
    assert f"/admin/delivery-cash/{agent_id}".encode() in response.data


def test_agent_detail_filters_by_action(admin_client):
    with admin_client.application.app_context():
        agent = seeded_agent()
        order_id = make_cod_order(agent=agent, total=Decimal("250"))
        agent_id = agent.id
        order_number = db.session.get(Order, order_id).order_number
        service = DeliveryCashService()
        service.record_cod_collection(
            agent_id=agent_id,
            order_id=order_id,
            amount=Decimal("250"),
            order_due=Decimal("250"),
        )
        service.record_handover(
            agent_id=agent_id,
            amount=Decimal("100"),
            reference="DEP-FILTER-MARKER",
        )
        db.session.commit()

    sign_in(admin_client, "admin@bakery.com", "Admin@bakery")

    only_collected = admin_client.get(
        f"/admin/delivery-cash/{agent_id}?action=cod_collected"
    )
    assert only_collected.status_code == 200
    assert order_number.encode() in only_collected.data
    assert b"DEP-FILTER-MARKER" not in only_collected.data

    only_handover = admin_client.get(
        f"/admin/delivery-cash/{agent_id}?action=cash_handover"
    )
    assert only_handover.status_code == 200
    assert b"DEP-FILTER-MARKER" in only_handover.data
    assert order_number.encode() not in only_handover.data


def test_agent_detail_is_branch_scoped(admin_client):
    with admin_client.application.app_context():
        branch_a = Branch(name="Cash Branch A", phone="9000000201")
        branch_b = Branch(name="Cash Branch B", phone="9000000202")
        db.session.add_all([branch_a, branch_b])
        db.session.flush()
        own_agent = make_agent(name="Cash Rider A", branch=branch_a)
        other_agent = make_agent(name="Cash Rider B", branch=branch_b)
        make_branch_manager(branch_a, email="cash.a.manager@test.com", name="Cash A Mgr")
        own_agent_id = own_agent.id
        other_agent_id = other_agent.id
        db.session.commit()

    sign_in(admin_client, "cash.a.manager@test.com", "RolePass1")

    assert admin_client.get(f"/admin/delivery-cash/{own_agent_id}").status_code == 200
    assert (
        admin_client.get(f"/admin/delivery-cash/{other_agent_id}").status_code == 403
    )
    assert (
        admin_client.post(
            f"/admin/delivery-cash/{other_agent_id}/handover",
            data={"amount": "100"},
        ).status_code
        == 403
    )
    assert (
        admin_client.post(
            f"/admin/delivery-cash/{other_agent_id}/recover",
            data={"amount": "100", "recovery_method": "vendor_payout_deduction"},
        ).status_code
        == 403
    )
