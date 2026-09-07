from datetime import timedelta
from decimal import Decimal

from clock import utcnow
from models import RawMaterial, StockMovement
from services.analytics_service import analytics_payload


def _set_order_time(order, days=0, hours=0):
    order.placed_at = utcnow() + timedelta(days=days, hours=hours)
    order.updated_at = order.placed_at


def test_analytics_dashboard_core_sales_profit_and_comparisons(
    db_session,
    order_factory,
):
    current = order_factory(
        status="DELIVERED",
        payment_status="PAID",
        quantity=2,
        total=Decimal("200"),
    )
    _set_order_time(current)
    previous = order_factory(
        status="DELIVERED",
        payment_status="PAID",
        quantity=1,
        total=Decimal("100"),
    )
    _set_order_time(previous, days=-1)
    cancelled = order_factory(
        status="CANCELLED",
        payment_status="PAID",
        quantity=5,
        total=Decimal("500"),
    )
    _set_order_time(cancelled)
    db_session.commit()

    payload = analytics_payload("today")

    assert payload["sales"]["revenue"] == 200.0
    assert payload["sales"]["orders"] == 1
    assert payload["sales"]["average_order_value"] == 200.0
    assert payload["sales"]["gross_profit"] == 120.0
    assert payload["sales"]["profit_margin"] == 60.0
    assert payload["kpis"][0]["comparison"]["value"] == 100.0
    assert payload["product_performance"]["by_units"][0]["units_sold"] == 2


def test_analytics_dashboard_custom_range_empty_and_category_filter(
    db_session,
    order_factory,
    product_factory,
):
    material = RawMaterial(
        name="Analytics Butter",
        unit="kg",
        stock=Decimal("5"),
        cost_per_unit=Decimal("25"),
        is_active=True,
    )
    db_session.add(material)
    db_session.flush()
    product, variant = product_factory(
        name="Analytics Tart",
        price=Decimal("150"),
        recipe=[(material, Decimal("2"))],
    )
    order = order_factory(
        status="DELIVERED",
        payment_status="PAID",
        quantity=3,
        total=Decimal("450"),
        product=product,
        variant=variant,
    )
    _set_order_time(order)
    db_session.commit()

    today = utcnow().date()
    payload = analytics_payload(
        "custom",
        start_date=today,
        end_date=today,
        filters={"category_id": product.category_id},
    )
    assert payload["sales"]["revenue"] == 450.0
    assert payload["sales"]["orders"] == 1
    assert payload["product_performance"]["by_profit"][0]["profit"] == 300.0

    empty = analytics_payload(
        "custom",
        start_date=today - timedelta(days=10),
        end_date=today - timedelta(days=9),
    )
    assert empty["sales"]["revenue"] == 0.0
    assert empty["sales"]["orders"] == 0
    assert empty["customers"]["active_customers"] == 0


def test_analytics_dashboard_credit_customers_and_wastage(
    db_session,
    order_factory,
    user_factory,
    raw_material_factory,
):
    repeat_customer = user_factory(
        email="repeat-analytics@example.com",
        name="Repeat Analytics",
    )
    new_customer = user_factory(
        email="new-analytics@example.com",
        name="New Analytics",
    )
    prior = order_factory(
        customer=repeat_customer,
        status="DELIVERED",
        payment_status="PAID",
        total=Decimal("80"),
    )
    _set_order_time(prior, days=-3)
    current_repeat = order_factory(
        customer=repeat_customer,
        status="DELIVERED",
        payment_status="PAID",
        total=Decimal("120"),
    )
    _set_order_time(current_repeat)
    current_new = order_factory(
        customer=new_customer,
        status="DELIVERED",
        payment_status="PAID",
        total=Decimal("180"),
    )
    _set_order_time(current_new)
    credit_order = order_factory(
        customer=new_customer,
        status="DELIVERED",
        payment_status="PENDING",
        total=Decimal("75"),
    )
    _set_order_time(credit_order)
    credit_order.delivery_date = utcnow().date() - timedelta(days=1)

    material = raw_material_factory(
        name="Analytics Wasted Flour",
        stock=Decimal("10"),
        cost_per_unit=Decimal("40"),
    )
    db_session.add(
        StockMovement(
            raw_material_id=material.id,
            change_amount=Decimal("-2"),
            stock_after=Decimal("8"),
            reason="wastage",
            created_at=utcnow(),
        )
    )
    db_session.commit()

    payload = analytics_payload("today")

    assert payload["credit"]["total_outstanding"] == 75.0
    assert payload["credit"]["overdue_amount"] == 75.0
    assert payload["credit"]["top_customers"][0]["risk"] == "High"
    assert payload["customers"]["new_customers"] == 1
    assert payload["customers"]["returning_customers"] == 1
    assert payload["customers"]["repeat_purchase_rate"] == 50.0
    assert payload["wastage"]["wastage_value"] == 80.0


def test_admin_analytics_route_renders(admin_client):
    admin_client.post(
        "/auth/login",
        data={"email": "admin@bakery.com", "password": "Admin@bakery"},
        follow_redirects=False,
    )

    response = admin_client.get("/admin/analytics")

    assert response.status_code == 200
    assert b"Revenue & Orders Trend" in response.data
    assert b"Customer Credit Overview" in response.data
    assert b"Demand Forecast" in response.data
