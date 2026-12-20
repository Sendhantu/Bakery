from decimal import Decimal

from models import Order, Payment, Refund, User, db


def sign_in(client, email="admin@bakery.com", password="Admin@bakery"):
    return client.post(
        "/auth/login",
        data={"email": email, "password": password},
        follow_redirects=False,
    )


def create_payment_and_refund(app):
    with app.app_context():
        customer = User(
            name="Ledger Test Customer",
            email="ledger-test-customer@example.com",
            role="customer",
            is_active=True,
        )
        db.session.add(customer)
        db.session.flush()
        order = Order(
            order_number="SC-LEDGER-TEST",
            user_id=customer.id,
            total=Decimal("125.00"),
            payment_method="UPI",
        )
        db.session.add(order)
        db.session.flush()
        payment = Payment(
            order_id=order.id,
            amount=Decimal("125.00"),
            status="REFUNDED",
            method="UPI",
            transaction_id="txn-ledger-test",
        )
        refund = Refund(
            order_id=order.id,
            amount=Decimal("125.00"),
            reason="Customer request",
            status="COMPLETED",
        )
        db.session.add_all([payment, refund])
        db.session.commit()
        return payment.id, refund.id


def test_payment_and_refund_workspaces_render_existing_records(app_factory):
    app = app_factory("admin")
    client = app.test_client()
    payment_id, refund_id = create_payment_and_refund(app)
    sign_in(client)

    payments_page = client.get("/admin/payments?q=SC-LEDGER-TEST")
    payment_detail = client.get(f"/admin/payments/{payment_id}")
    refunds_page = client.get("/admin/refunds?q=SC-LEDGER-TEST")
    refund_detail = client.get(f"/admin/refunds/{refund_id}")

    assert payments_page.status_code == 200
    assert b"txn-ledger-test" in payments_page.data
    assert b"Payments" in payments_page.data
    assert payment_detail.status_code == 200
    assert b"Payment history" in payment_detail.data
    assert refunds_page.status_code == 200
    assert b"Customer request" in refunds_page.data
    assert refund_detail.status_code == 200
    assert b"Original payment" in refund_detail.data


def test_staff_can_view_payments_but_refunds_remain_manager_gated(app_factory):
    app = app_factory("admin")
    client = app.test_client()
    with app.app_context():
        staff = User(
            name="Ledger Staff",
            email="ledger-staff@example.com",
            role="admin",
            admin_tier="staff",
            is_active=True,
        )
        staff.set_password("LedgerPass123")
        db.session.add(staff)
        db.session.commit()

    sign_in(client, "ledger-staff@example.com", "LedgerPass123")
    assert client.get("/admin/payments").status_code == 200
    assert client.get("/admin/refunds").status_code == 403
