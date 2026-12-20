import html
import json
import re
from datetime import timedelta
from decimal import Decimal

from clock import utcnow

from models import (
    Branch,
    Delivery,
    DeliveryAgent,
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


def _delivery_agent():
    agent = DeliveryAgent.query.first()
    if agent is None:
        branch = Branch.query.first()
        agent = DeliveryAgent(
            name="Test Rider",
            branch_id=branch.id if branch else None,
            availability=True,
        )
        db.session.add(agent)
        db.session.commit()
    return agent


def _report_payload(response):
    markup = response.data.decode("utf-8", "replace")
    match = re.search(r"data-delivery-report='([^']*)'", markup)
    assert match is not None, "delivery report payload missing"
    return json.loads(html.unescape(match.group(1)))


def _seed_delivery(
    order,
    *,
    distance,
    duration_minutes=None,
    agent=None,
    placed_at=None,
    status_flow=None,
):
    order.fulfillment_type = "DELIVERY"
    order.serviceability_distance_km = Decimal(str(distance))
    if placed_at is not None:
        order.placed_at = placed_at
    db.session.flush()
    base = order.placed_at or utcnow()
    for status in status_flow or ():
        db.session.add(
            OrderStatusHistory(
                order_id=order.id,
                new_status=status,
                created_at=base,
            )
        )
    if duration_minutes is not None:
        agent = agent or _delivery_agent()
        db.session.add(
            Delivery(
                order_id=order.id,
                branch_id=order.branch_id,
                agent_id=agent.id,
                assigned_time=base,
                delivered_time=base + timedelta(minutes=duration_minutes),
                status="DELIVERED",
            )
        )
    db.session.commit()


# ---------------------------------------------------------------------------
# Access control
# ---------------------------------------------------------------------------
def test_delivery_reports_requires_admin_role(admin_client):
    response = admin_client.get("/admin/delivery/reports")
    assert response.status_code in {301, 302, 401, 403}


# ---------------------------------------------------------------------------
# KPIs and sections
# ---------------------------------------------------------------------------
def test_delivery_reports_kpis_and_sections(admin_client, app, db_session, order_factory):
    sign_in(admin_client)
    agent = _delivery_agent()
    with app.app_context():
        branch = _first_branch()

        delivered = order_factory(total=Decimal("500"))
        delivered.branch_id = branch.id
        delivered.status = "DELIVERED"
        delivered.delivery_charge = Decimal("40")
        _seed_delivery(
            delivered,
            distance=4.0,
            duration_minutes=20,
            agent=agent,
            placed_at=utcnow() - timedelta(days=1),
            status_flow=("PICKED_UP", "OUT_FOR_DELIVERY", "DELIVERED"),
        )

        free = order_factory(total=Decimal("300"))
        free.branch_id = branch.id
        free.status = "DELIVERED"
        free.delivery_charge = Decimal("0")
        _seed_delivery(
            free,
            distance=3.0,
            duration_minutes=30,
            agent=agent,
            placed_at=utcnow() - timedelta(days=2),
            status_flow=("PICKED_UP", "OUT_FOR_DELIVERY", "DELIVERED"),
        )

        failed = order_factory(total=Decimal("200"))
        failed.branch_id = branch.id
        failed.status = "CANCELLED"
        failed.delivery_charge = Decimal("30")
        _seed_delivery(
            failed,
            distance=2.0,
            placed_at=utcnow() - timedelta(days=3),
            status_flow=("PLACED", "CANCELLED"),
        )

        agent_name = agent.name

    response = admin_client.get("/admin/delivery/reports?period=30d")
    assert response.status_code == 200
    body = response.data.decode("utf-8", "replace")
    assert "Delivery Reports" in body
    assert "Deliveries by Day" in body
    assert "Delivery Revenue by Day" in body
    assert "Delivery Performance" in body
    assert "Peak Delivery Times" in body
    assert "Delivery Personnel Performance" in body
    assert "Delivery Zone Performance" in body
    assert agent_name in body
    assert "Delivery Fees Collected" in body

    payload = _report_payload(response)
    totals = payload["totals"]
    assert totals["total_deliveries"] == 3
    assert totals["successful"] == 2
    assert totals["failed"] == 1
    assert totals["delivery_revenue"] == 800.0
    assert totals["fees_collected"] == 40.0
    assert totals["free_deliveries"] == 1
    assert totals["avg_time_minutes"] == 25.0
    assert totals["avg_distance_km"] == 3.0

    performance = payload["performance"]
    assert performance["fastest"]["minutes"] == 20
    assert performance["longest"]["minutes"] == 30
    assert performance["avg_time_minutes"] == 25.0

    assert len(payload["trend"]["labels"]) == 30
    assert sum(payload["trend"]["successful"]) == 2
    assert sum(payload["trend"]["failed"]) == 1
    assert sum(payload["revenue"]["fees"]) == 40.0
    assert sum(payload["revenue"]["total"]) == 800.0
    assert sum(payload["revenue"]["free"]) == 1

    assert len(payload["peak"]["labels"]) == 8
    assert sum(payload["peak"]["counts"]) == 3
    assert payload["peak"]["busiest_label"] is not None

    assert any(person["name"] == agent_name for person in payload["personnel"])
    assert payload["zones"]


# ---------------------------------------------------------------------------
# Period + custom date filtering
# ---------------------------------------------------------------------------
def test_delivery_reports_period_filtering(admin_client, app, db_session, order_factory):
    sign_in(admin_client)
    with app.app_context():
        branch = _first_branch()

        recent = order_factory(total=Decimal("100"))
        recent.branch_id = branch.id
        recent.status = "DELIVERED"
        recent.delivery_charge = Decimal("20")
        _seed_delivery(recent, distance=2.0, placed_at=utcnow() - timedelta(hours=1))

        stale = order_factory(total=Decimal("100"))
        stale.branch_id = branch.id
        stale.status = "DELIVERED"
        stale.delivery_charge = Decimal("20")
        _seed_delivery(stale, distance=2.0, placed_at=utcnow() - timedelta(days=400))

        recent_day = utcnow().date().isoformat()

    week = admin_client.get("/admin/delivery/reports?period=7d")
    assert week.status_code == 200
    week_payload = _report_payload(week)
    assert week_payload["totals"]["total_deliveries"] == 1
    assert len(week_payload["trend"]["labels"]) == 7

    month = admin_client.get("/admin/delivery/reports?period=month")
    assert _report_payload(month)["totals"]["total_deliveries"] >= 1

    year = admin_client.get("/admin/delivery/reports?period=year")
    assert _report_payload(year)["totals"]["total_deliveries"] == 1

    custom = admin_client.get(
        f"/admin/delivery/reports?period=custom&start_date={recent_day}&end_date={recent_day}"
    )
    custom_payload = _report_payload(custom)
    assert custom_payload["period"] == "custom"
    assert custom_payload["totals"]["total_deliveries"] == 1

    out_of_range = admin_client.get(
        "/admin/delivery/reports?period=custom&start_date=2000-01-01&end_date=2000-01-02"
    )
    assert _report_payload(out_of_range)["totals"]["total_deliveries"] == 0


# ---------------------------------------------------------------------------
# Branch filtering (in-page filter + existing global branch selector)
# ---------------------------------------------------------------------------
def test_delivery_reports_branch_filtering(admin_client, app, db_session, order_factory):
    sign_in(admin_client)
    with app.app_context():
        first = _first_branch()
        second = Branch(
            name="Reports Branch Two",
            address="2 Test Road",
            phone="1234567890",
            is_active=True,
        )
        db.session.add(second)
        db.session.flush()

        order_one = order_factory(total=Decimal("150"))
        order_one.branch_id = first.id
        order_one.status = "DELIVERED"
        order_one.delivery_charge = Decimal("25")
        _seed_delivery(order_one, distance=3.0, placed_at=utcnow())

        order_two = order_factory(total=Decimal("250"))
        order_two.branch_id = second.id
        order_two.status = "DELIVERED"
        order_two.delivery_charge = Decimal("35")
        _seed_delivery(order_two, distance=5.0, placed_at=utcnow())

        second_id = second.id

    combined = admin_client.get("/admin/delivery/reports?period=30d")
    assert _report_payload(combined)["totals"]["total_deliveries"] == 2

    only_second = admin_client.get(
        f"/admin/delivery/reports?period=30d&branch_id={second_id}"
    )
    second_payload = _report_payload(only_second)
    assert second_payload["totals"]["total_deliveries"] == 1
    assert second_payload["totals"]["delivery_revenue"] == 250.0

    # Global branch selector scopes the page with no explicit query filter.
    context = admin_client.post("/admin/branch-context", data={"branch_id": str(second_id)})
    assert context.status_code == 200

    scoped = admin_client.get("/admin/delivery/reports?period=30d")
    assert _report_payload(scoped)["totals"]["total_deliveries"] == 1

    admin_client.post("/admin/branch-context", data={"branch_id": "all"})


# ---------------------------------------------------------------------------
# Chart popup + scripts
# ---------------------------------------------------------------------------
def test_delivery_reports_chart_popup_markup(admin_client):
    sign_in(admin_client)
    response = admin_client.get("/admin/delivery/reports?period=30d")
    assert response.status_code == 200
    body = response.data.decode("utf-8", "replace")
    assert 'id="deliveryTrendChart"' in body
    assert 'id="deliveryRevenueChart"' in body
    assert 'id="deliveryPeakChart"' in body
    assert 'data-delivery-chart="trend"' in body
    assert 'id="delivery-report-modal"' in body
    assert 'id="delivery-report-modal-canvas"' in body
    assert "data-delivery-report-close" in body
    assert "js/delivery_reports.js" in body


# ---------------------------------------------------------------------------
# Existing analytics must remain unaffected
# ---------------------------------------------------------------------------
def test_existing_analytics_unaffected(admin_client):
    sign_in(admin_client)
    analytics = admin_client.get("/admin/analytics")
    assert analytics.status_code == 200
    assert b"Analytics" in analytics.data

    reports = admin_client.get("/admin/delivery/reports")
    assert reports.status_code == 200
    assert b"Delivery Reports" in reports.data
