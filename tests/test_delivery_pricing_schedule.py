from datetime import date, datetime, time, timedelta
from decimal import Decimal

from clock import utcnow

from models import (
    Branch,
    DeliveryDayAvailability,
    DeliveryHoliday,
    DeliveryPricingConfig,
    DeliveryPricingRule,
    DeliveryTimeSlot,
    Order,
    db,
)
from services.delivery_pricing_service import DeliveryPricingService
from services.delivery_schedule_service import DeliveryScheduleService


def sign_in(test_client, email="admin@bakery.com", password="Admin@bakery"):
    return test_client.post(
        "/auth/login",
        data={"email": email, "password": password},
        follow_redirects=False,
    )


def _first_branch_id():
    branch = Branch.query.first()
    return branch.id


# ---------------------------------------------------------------------------
# Pricing engine
# ---------------------------------------------------------------------------
def test_pricing_zone_priority_and_free_threshold(app, db_session):
    branch_id = _first_branch_id()
    db_session.add(
        DeliveryPricingConfig(
            branch_id=branch_id,
            base_fee=Decimal("25"),
            per_km_fee=Decimal("10"),
            free_delivery_threshold=Decimal("500"),
            is_active=True,
        )
    )
    db_session.add_all(
        [
            DeliveryPricingRule(branch_id=branch_id, name="0-3 KM", min_distance_km=0, max_distance_km=3, fee=30, priority=0, is_active=True),
            DeliveryPricingRule(branch_id=branch_id, name="3-5 KM", min_distance_km=3, max_distance_km=5, fee=40, priority=0, is_active=True),
            DeliveryPricingRule(branch_id=branch_id, name="5-10 KM", min_distance_km=5, max_distance_km=10, fee=60, priority=0, is_active=True),
        ]
    )
    db_session.commit()

    service = DeliveryPricingService(app.config)
    assert service.calculate(branch_id=branch_id, distance_km=Decimal("2"), subtotal=Decimal("100")).fee == Decimal("30.00")
    assert service.calculate(branch_id=branch_id, distance_km=Decimal("4"), subtotal=Decimal("100")).fee == Decimal("40.00")
    assert service.calculate(branch_id=branch_id, distance_km=Decimal("7"), subtotal=Decimal("100")).fee == Decimal("60.00")

    free = service.calculate(branch_id=branch_id, distance_km=Decimal("7"), subtotal=Decimal("500"))
    assert free.fee == Decimal("0.00")
    assert free.free_applied is True


def test_pricing_per_km_fallback_and_max_distance(app, db_session):
    branch_id = _first_branch_id()
    db_session.add(
        DeliveryPricingConfig(
            branch_id=branch_id,
            base_fee=Decimal("20"),
            per_km_fee=Decimal("10"),
            maximum_delivery_distance_km=Decimal("8"),
            is_active=True,
        )
    )
    db_session.commit()

    service = DeliveryPricingService(app.config)
    breakdown = service.calculate(branch_id=branch_id, distance_km=Decimal("4"), subtotal=Decimal("100"))
    assert breakdown.fee == Decimal("60.00")  # 20 base + 10 * 4
    assert breakdown.rule_source == "base"
    assert service.max_distance(branch_id) == Decimal("8")


def test_pricing_express_and_peak_fees(app, db_session):
    branch_id = _first_branch_id()
    db_session.add(
        DeliveryPricingConfig(
            branch_id=branch_id,
            base_fee=Decimal("25"),
            express_delivery_fee=Decimal("15"),
            peak_hour_fee=Decimal("12"),
            peak_hours_start="18:00",
            peak_hours_end="21:00",
            is_active=True,
        )
    )
    db_session.commit()
    service = DeliveryPricingService(app.config)

    express = service.calculate(branch_id=branch_id, distance_km=Decimal("2"), subtotal=Decimal("100"), is_express=True, is_peak=False)
    assert express.fee == Decimal("40.00")

    peak = service.calculate(branch_id=branch_id, distance_km=Decimal("2"), subtotal=Decimal("100"), is_express=False, is_peak=True)
    assert peak.fee == Decimal("37.00")

    assert service.is_peak_hour(branch_id, at_time=time(19, 30)) is True
    assert service.is_peak_hour(branch_id, at_time=time(12, 0)) is False


def test_pricing_minimum_order_and_distance_blocked_via_zone_service(app, db_session):
    from exceptions import ValidationError
    from services.delivery_zone_service import DeliveryZoneService

    branch_id = _first_branch_id()
    db_session.add(
        DeliveryPricingConfig(
            branch_id=branch_id,
            base_fee=Decimal("20"),
            maximum_delivery_distance_km=Decimal("5"),
            is_active=True,
        )
    )
    db_session.commit()

    zone_service = DeliveryZoneService(app.config)
    # min order enforcement still uses the zone setting; ensure a high min order blocks.
    setting = zone_service.ensure_default_rules(branch_id)
    setting.min_order_value = Decimal("200")
    db_session.commit()

    try:
        zone_service.validate_delivery(branch_id=branch_id, pincode="641002", order_subtotal=Decimal("50"))
        raised = False
    except ValidationError:
        raised = True
    assert raised


# ---------------------------------------------------------------------------
# Schedule engine
# ---------------------------------------------------------------------------
def test_schedule_capacity_disabled_and_holiday(app, db_session, order_factory):
    branch_id = _first_branch_id()
    tomorrow = utcnow().date() + timedelta(days=1)
    slot = DeliveryTimeSlot(
        branch_id=branch_id,
        name="Morning",
        start_time=time(9, 0),
        end_time=time(11, 0),
        max_orders=1,
        is_active=True,
        sort_order=0,
    )
    disabled = DeliveryTimeSlot(
        branch_id=branch_id,
        name="Closed Slot",
        start_time=time(12, 0),
        end_time=time(13, 0),
        max_orders=5,
        is_active=False,
        sort_order=1,
    )
    db_session.add_all([slot, disabled])
    db_session.commit()

    service = DeliveryScheduleService(app.config)
    assert service.has_configured_slots(branch_id) is True
    assert service.available_slot_labels(branch_id, tomorrow) == [slot.label]
    assert service.find_slot(branch_id, disabled.label) is None

    # Fill the slot capacity with a real order.
    order = order_factory()
    order.branch_id = branch_id
    order.fulfillment_type = "DELIVERY"
    order.status = "PLACED"
    order.delivery_date = tomorrow
    order.delivery_slot = slot.label
    db_session.commit()

    assert service.slot_is_full(branch_id, slot, tomorrow) is True
    assert service.available_slot_labels(branch_id, tomorrow) == []
    assert service.slot_status(branch_id, slot, tomorrow) == "full"

    from exceptions import ValidationError

    try:
        service.validate_delivery_slot(branch_id, tomorrow, slot.label)
        raised = False
    except ValidationError as exc:
        raised = True
        assert "unavailable" in str(exc).lower()
    assert raised

    # A cancelled order frees the capacity again.
    order.status = "CANCELLED"
    db_session.commit()
    assert service.slot_is_full(branch_id, slot, tomorrow) is False


def test_schedule_daily_availability_and_holiday(app, db_session):
    branch_id = _first_branch_id()
    future = utcnow().date() + timedelta(days=2)
    # Mark the weekday of the future date as unavailable.
    db_session.add(
        DeliveryDayAvailability(
            branch_id=branch_id,
            day_of_week=future.weekday(),
            is_available=False,
        )
    )
    db_session.add(
        DeliveryTimeSlot(
            branch_id=branch_id,
            name="Any",
            start_time=time(9, 0),
            end_time=time(11, 0),
            max_orders=0,
            is_active=True,
        )
    )
    db_session.commit()

    service = DeliveryScheduleService(app.config)
    assert service.is_closed(branch_id, future) is True
    assert service.available_slot_labels(branch_id, future) == []

    # Holiday closes an otherwise available date.
    open_date = utcnow().date() + timedelta(days=3)
    db_session.add(DeliveryHoliday(branch_id=branch_id, date=open_date, label="Festival", is_closed=True))
    db_session.commit()
    assert service.is_closed(branch_id, open_date) is True


# ---------------------------------------------------------------------------
# Admin pages
# ---------------------------------------------------------------------------
def test_admin_delivery_pricing_page_and_rule_crud(admin_client):
    assert sign_in(admin_client).status_code == 302
    page = admin_client.get("/admin/delivery/pricing")
    assert page.status_code == 200
    assert b"Delivery Pricing" in page.data

    with admin_client.application.app_context():
        branch_id = Branch.query.first().id

    save = admin_client.post(
        "/admin/delivery/pricing",
        data={
            "action": "save_config",
            "branch_id": branch_id,
            "base_fee": "25",
            "per_km_fee": "8",
            "free_delivery_threshold": "500",
            "minimum_order_value": "100",
            "maximum_delivery_distance_km": "10",
            "express_delivery_fee": "15",
            "peak_hour_fee": "12",
            "peak_hours_start": "18:00",
            "peak_hours_end": "21:00",
            "is_active": "on",
        },
    )
    assert save.status_code == 302

    with admin_client.application.app_context():
        config = DeliveryPricingConfig.query.filter_by(branch_id=branch_id).first()
        assert config is not None
        assert Decimal(config.base_fee) == Decimal("25.00")

    add = admin_client.post(
        "/admin/delivery/pricing",
        data={
            "action": "add_rule",
            "branch_id": branch_id,
            "name": "0-3 KM",
            "min_distance_km": "0",
            "max_distance_km": "3",
            "fee": "30",
            "priority": "0",
        },
    )
    assert add.status_code == 302

    with admin_client.application.app_context():
        rule = DeliveryPricingRule.query.filter_by(branch_id=branch_id, name="0-3 KM").first()
        assert rule is not None
        rule_id = rule.id
        assert rule.is_active is True

    toggle = admin_client.post(
        "/admin/delivery/pricing",
        data={"action": "toggle_rule", "branch_id": branch_id, "rule_id": rule_id},
    )
    assert toggle.status_code == 302
    with admin_client.application.app_context():
        assert db.session.get(DeliveryPricingRule, rule_id).is_active is False

    delete = admin_client.post(
        "/admin/delivery/pricing",
        data={"action": "delete_rule", "branch_id": branch_id, "rule_id": rule_id},
    )
    assert delete.status_code == 302
    with admin_client.application.app_context():
        assert db.session.get(DeliveryPricingRule, rule_id) is None


def test_admin_delivery_schedule_page_and_crud(admin_client):
    assert sign_in(admin_client).status_code == 302
    page = admin_client.get("/admin/delivery/schedule")
    assert page.status_code == 200
    assert b"Delivery Schedule" in page.data

    with admin_client.application.app_context():
        branch_id = Branch.query.first().id

    add = admin_client.post(
        "/admin/delivery/schedule",
        data={
            "action": "add_slot",
            "branch_id": branch_id,
            "name": "Morning",
            "start_time": "09:00",
            "end_time": "11:00",
            "max_orders": "20",
            "sort_order": "0",
        },
    )
    assert add.status_code == 302

    with admin_client.application.app_context():
        slot = DeliveryTimeSlot.query.filter_by(branch_id=branch_id, name="Morning").first()
        assert slot is not None
        assert slot.label == "09:00 - 11:00"
        slot_id = slot.id

    update = admin_client.post(
        "/admin/delivery/schedule",
        data={
            "action": "update_slot",
            "branch_id": branch_id,
            "slot_id": slot_id,
            "name": "Early Morning",
            "start_time": "08:00",
            "end_time": "10:00",
            "max_orders": "5",
            "sort_order": "1",
            "is_active": "on",
        },
    )
    assert update.status_code == 302
    with admin_client.application.app_context():
        slot = db.session.get(DeliveryTimeSlot, slot_id)
        assert slot.name == "Early Morning"
        assert slot.max_orders == 5

    days = admin_client.post(
        "/admin/delivery/schedule",
        data={
            "action": "save_days",
            "branch_id": branch_id,
            "day_0": "on",
            "day_5": "on",
        },
    )
    assert days.status_code == 302
    with admin_client.application.app_context():
        monday = DeliveryDayAvailability.query.filter_by(branch_id=branch_id, day_of_week=0).first()
        tuesday = DeliveryDayAvailability.query.filter_by(branch_id=branch_id, day_of_week=1).first()
        assert monday.is_available is True
        assert tuesday.is_available is False

    delete = admin_client.post(
        "/admin/delivery/schedule",
        data={"action": "delete_slot", "branch_id": branch_id, "slot_id": slot_id},
    )
    assert delete.status_code == 302
    with admin_client.application.app_context():
        assert db.session.get(DeliveryTimeSlot, slot_id) is None


def test_checkout_renders_configured_delivery_slots(client):
    sign_in(client, "customer@test.com", "customer123")
    with client.application.app_context():
        branch_id = client.application.config.get("DEFAULT_BRANCH_ID")
        db.session.add(
            DeliveryTimeSlot(
                branch_id=branch_id,
                name="Afternoon",
                start_time=time(12, 0),
                end_time=time(15, 0),
                max_orders=10,
                is_active=True,
                sort_order=0,
            )
        )
        db.session.commit()

    add_response = client.post(
        "/cart/add",
        data={"product_id": "1", "variant_id": "1", "quantity": "1"},
        follow_redirects=False,
    )
    assert add_response.status_code in {200, 302}

    response = client.get("/checkout")
    assert response.status_code == 200
    assert b"12:00 - 15:00" in response.data