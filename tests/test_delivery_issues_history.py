from datetime import timedelta
from decimal import Decimal

from clock import utcnow

from models import (
    Branch,
    Delivery,
    DeliveryAgent,
    DeliveryIssue,
    Order,
    OrderStatusHistory,
    db,
)


def sign_in(test_client, email="admin@bakery.com", password="Admin@bakery"):
    return test_client.post(
        "/auth/login",
        data={"email": email, "password": password},
        follow_redirects=False,
    )


def _first_branch():
    return Branch.query.first()


def _seed_delivery_history(order, status_flow, *, base=None, delivered=True):
    """Record a realistic status history for a delivery order."""
    base = base or utcnow()
    order.placed_at = base
    for status, minutes_ago in status_flow:
        db.session.add(
            OrderStatusHistory(
                order_id=order.id,
                new_status=status,
                created_at=base - timedelta(minutes=minutes_ago),
            )
        )
    if delivered:
        db.session.add(
            Delivery(
                order_id=order.id,
                branch_id=order.branch_id,
                agent_id=_delivery_agent().id,
                assigned_time=base - timedelta(minutes=25),
                delivered_time=base - timedelta(minutes=3),
                status="DELIVERED",
            )
        )
    db.session.commit()


def _delivery_agent():
    return DeliveryAgent.query.first()


DELIVERY_FLOW = (
    ("PLACED", 40),
    ("CONFIRMED", 35),
    ("PREPARING", 30),
    ("PACKED", 20),
    ("READY_FOR_DISPATCH", 18),
    ("OUT_FOR_DELIVERY", 15),
    ("DELIVERED", 3),
)


# ---------------------------------------------------------------------------
# Successful delivery
# ---------------------------------------------------------------------------
def test_successful_delivery_shows_history_and_timeline(admin_client, app, db_session, order_factory):
    sign_in(admin_client)
    with app.app_context():
        branch = _first_branch()
        order = order_factory()
        order.branch_id = branch.id
        order.fulfillment_type = "DELIVERY"
        order.status = "DELIVERED"
        order.delivery_charge = Decimal("40")
        order.serviceability_distance_km = Decimal("4.25")
        _seed_delivery_history(order, DELIVERY_FLOW)
        order_id = order.id
        order_number = order.order_number
        order_count = Order.query.count()

    history = admin_client.get("/admin/delivery/history")
    assert history.status_code == 200
    assert b"Delivery History" in history.data
    assert order_number.encode() in history.data
    assert b"22 min" in history.data
    assert b"4.25" in history.data

    detail = admin_client.get(f"/admin/delivery/history/{order_id}")
    assert detail.status_code == 200
    assert b"Order Created" in detail.data
    assert b"Preparing" in detail.data
    assert b"Ready for Pickup" in detail.data
    assert b"Picked Up" in detail.data
    assert b"Out for Delivery" in detail.data
    assert b"Delivered" in detail.data

    # History references the existing order: nothing was duplicated.
    with app.app_context():
        assert Order.query.count() == order_count
        assert Delivery.query.filter_by(order_id=order_id).count() == 1


# ---------------------------------------------------------------------------
# Failed delivery + reporting an issue
# ---------------------------------------------------------------------------
def test_failed_delivery_reports_delivery_issue(admin_client, app, db_session, order_factory):
    sign_in(admin_client)
    with app.app_context():
        branch = _first_branch()
        order = order_factory()
        order.branch_id = branch.id
        order.fulfillment_type = "DELIVERY"
        order.status = "DELIVERY_ATTEMPTED"
        order.serviceability_distance_km = Decimal("6.10")
        order.placed_at = utcnow()
        db.session.commit()
        order_id = order.id
        order_number = order.order_number

    # Failed deliveries are part of the completed history view by default.
    history = admin_client.get("/admin/delivery/history?period=today")
    assert history.status_code == 200
    assert order_number.encode() in history.data

    created = admin_client.post(
        "/admin/delivery/issues",
        data={
            "action": "create",
            "order_number": order_number,
            "issue_type": "DELIVERY_FAILED",
            "description": "Customer did not answer the door.",
        },
        follow_redirects=False,
    )
    assert created.status_code == 302

    with app.app_context():
        issue = DeliveryIssue.query.filter_by(order_id=order_id).first()
        assert issue is not None
        assert issue.issue_type == "DELIVERY_FAILED"
        assert issue.status == "open"
        assert issue.order_id == order_id
        issue_id = issue.id

    detail = admin_client.get(f"/admin/delivery/issues/{issue_id}")
    assert detail.status_code == 200
    assert order_number.encode() in detail.data
    assert b"Delivery Failed" in detail.data
    assert b"Customer did not answer the door." in detail.data

    listing = admin_client.get("/admin/delivery/issues")
    assert listing.status_code == 200
    assert order_number.encode() in listing.data


# ---------------------------------------------------------------------------
# Resolving an issue
# ---------------------------------------------------------------------------
def test_delivery_issue_resolution_flow(admin_client, app, db_session, order_factory):
    sign_in(admin_client)
    with app.app_context():
        branch = _first_branch()
        order = order_factory()
        order.branch_id = branch.id
        order.fulfillment_type = "DELIVERY"
        order.status = "OUT_FOR_DELIVERY"
        db.session.commit()
        order_id = order.id
        issue = DeliveryIssue(
            order_id=order_id,
            branch_id=branch.id,
            issue_type="WRONG_ADDRESS",
            status="open",
            description="Address on file does not exist.",
        )
        db.session.add(issue)
        db.session.commit()
        issue_id = issue.id

    updated = admin_client.post(
        f"/admin/delivery/issues/{issue_id}/update",
        data={
            "status": "resolved",
            "issue_type": "WRONG_ADDRESS",
            "resolution": "Corrected the address and re-delivered.",
            "notes": "Called the customer and confirmed the landmark.",
        },
        follow_redirects=False,
    )
    assert updated.status_code == 302

    with app.app_context():
        issue = db.session.get(DeliveryIssue, issue_id)
        assert issue.status == "resolved"
        assert issue.resolution == "Corrected the address and re-delivered."
        assert issue.notes == "Called the customer and confirmed the landmark."
        assert issue.resolved_at is not None
        assert issue.resolved_by_id is not None

    detail = admin_client.get(f"/admin/delivery/issues/{issue_id}")
    assert detail.status_code == 200
    assert b"Corrected the address and re-delivered." in detail.data
    assert b"Actions Taken" in detail.data
    assert b"moved from open to resolved" in detail.data

    # Re-opening clears the resolution metadata.
    reopened = admin_client.post(
        f"/admin/delivery/issues/{issue_id}/update",
        data={"status": "in_progress", "resolution": "", "notes": ""},
        follow_redirects=False,
    )
    assert reopened.status_code == 302
    with app.app_context():
        issue = db.session.get(DeliveryIssue, issue_id)
        assert issue.status == "in_progress"
        assert issue.resolved_at is None
        assert issue.resolved_by_id is None


# ---------------------------------------------------------------------------
# Historical filtering
# ---------------------------------------------------------------------------
def test_delivery_history_period_filtering(admin_client, app, db_session, order_factory):
    sign_in(admin_client)
    with app.app_context():
        branch = _first_branch()
        recent = order_factory()
        recent.branch_id = branch.id
        recent.fulfillment_type = "DELIVERY"
        recent.status = "DELIVERED"
        recent.placed_at = utcnow() - timedelta(hours=2)

        stale = order_factory()
        stale.branch_id = branch.id
        stale.fulfillment_type = "DELIVERY"
        stale.status = "DELIVERED"
        stale.placed_at = utcnow() - timedelta(days=45)
        db.session.commit()
        recent_number = recent.order_number
        stale_number = stale.order_number

    today = admin_client.get("/admin/delivery/history?period=today")
    assert today.status_code == 200
    assert recent_number.encode() in today.data
    assert stale_number.encode() not in today.data

    month = admin_client.get("/admin/delivery/history?period=month")
    assert recent_number.encode() in month.data
    assert stale_number.encode() not in month.data

    everything = admin_client.get("/admin/delivery/history?period=all")
    assert recent_number.encode() in everything.data
    assert stale_number.encode() in everything.data

    # Custom range only includes the recent order.
    today_iso = utcnow().date().isoformat()
    custom = admin_client.get(
        f"/admin/delivery/history?period=custom&start_date={today_iso}&end_date={today_iso}"
    )
    assert custom.status_code == 200
    assert recent_number.encode() in custom.data
    assert stale_number.encode() not in custom.data


# ---------------------------------------------------------------------------
# Branch filtering
# ---------------------------------------------------------------------------
def test_delivery_history_and_issues_branch_filtering(admin_client, app, db_session, order_factory):
    sign_in(admin_client)
    with app.app_context():
        first = _first_branch()
        second = Branch(name="Test Branch Two", address="2 Test Road", phone="1234567890", is_active=True)
        db.session.add(second)
        db.session.flush()

        order_one = order_factory()
        order_one.branch_id = first.id
        order_one.fulfillment_type = "DELIVERY"
        order_one.status = "DELIVERED"
        order_one.placed_at = utcnow()

        order_two = order_factory()
        order_two.branch_id = second.id
        order_two.fulfillment_type = "DELIVERY"
        order_two.status = "DELIVERED"
        order_two.placed_at = utcnow()
        db.session.commit()
        number_one = order_one.order_number
        number_two = order_two.order_number
        first_id = first.id
        second_id = second.id

        db.session.add(
            DeliveryIssue(
                order_id=order_two.id,
                branch_id=second.id,
                issue_type="DAMAGED_PACKAGE",
                status="open",
                description="Box was crushed on arrival.",
            )
        )
        db.session.commit()

    both = admin_client.get("/admin/delivery/history?period=all")
    assert number_one.encode() in both.data
    assert number_two.encode() in both.data

    only_second = admin_client.get(
        f"/admin/delivery/history?period=all&branch_id={second_id}"
    )
    assert only_second.status_code == 200
    assert number_two.encode() in only_second.data
    assert number_one.encode() not in only_second.data

    issues = admin_client.get("/admin/delivery/issues")
    assert issues.status_code == 200
    assert number_two.encode() in issues.data

    only_second_issues = admin_client.get(
        f"/admin/delivery/issues?branch_id={second_id}"
    )
    assert only_second_issues.status_code == 200
    assert number_two.encode() in only_second_issues.data

    no_match = admin_client.get(f"/admin/delivery/issues?branch_id={first_id}")
    assert number_two.encode() not in no_match.data


# ---------------------------------------------------------------------------
# Export (existing finance CSV mechanism, no new dependencies)
# ---------------------------------------------------------------------------
def test_delivery_history_and_issues_export_csv(admin_client, app, db_session, order_factory):
    sign_in(admin_client)
    with app.app_context():
        branch = _first_branch()
        order = order_factory()
        order.branch_id = branch.id
        order.fulfillment_type = "DELIVERY"
        order.status = "DELIVERED"
        order.serviceability_distance_km = Decimal("3.30")
        order.placed_at = utcnow()
        db.session.commit()
        order_number = order.order_number

    history_export = admin_client.get("/admin/delivery/history/export?period=all")
    assert history_export.status_code == 200
    assert "csv" in (history_export.mimetype or "")
    assert b"Order #" in history_export.data
    assert order_number.encode() in history_export.data

    issues_export = admin_client.get("/admin/delivery/issues/export")
    assert issues_export.status_code == 200
    assert "csv" in (issues_export.mimetype or "")
    assert b"Issue Type" in issues_export.data
