"""Delivery schedule, capacity and holiday service.

Slots are configured per branch in ``DeliveryTimeSlot``. Weekly availability is
stored in ``DeliveryDayAvailability`` and specific closed dates in
``DeliveryHoliday``. When no slots are configured for a branch the legacy
config-driven ``SlotService`` remains in charge, keeping the checkout flow
unchanged.
"""

from datetime import date as date_type, datetime, timedelta

from exceptions import ValidationError
from models import (
    DeliveryDayAvailability,
    DeliveryHoliday,
    DeliveryTimeSlot,
    Order,
    db,
)

INACTIVE_ORDER_STATUSES = ("CANCELLED", "PAYMENT_FAILED")


class DeliveryScheduleService:
    def __init__(self, config=None):
        self.config = config

    # ---- lookups -------------------------------------------------------
    def slots(self, branch_id, active_only=True):
        query = DeliveryTimeSlot.query.filter(
            (DeliveryTimeSlot.branch_id == branch_id)
            | (DeliveryTimeSlot.branch_id.is_(None))
        )
        if active_only:
            query = query.filter(DeliveryTimeSlot.is_active.is_(True))
        rows = query.order_by(DeliveryTimeSlot.sort_order.asc(), DeliveryTimeSlot.start_time.asc()).all()
        if not active_only:
            return rows
        by_label = {}
        for slot in rows:
            if slot.label not in by_label or slot.branch_id == branch_id:
                by_label[slot.label] = slot
        return list(by_label.values())

    def has_configured_slots(self, branch_id):
        return bool(self.slots(branch_id, active_only=True))

    def find_slot(self, branch_id, slot_label):
        target = (slot_label or "").strip()
        for slot in self.slots(branch_id):
            if slot.label == target:
                return slot
        return None

    # ---- availability --------------------------------------------------
    def holiday(self, branch_id, target_date):
        return (
            DeliveryHoliday.query.filter(
                DeliveryHoliday.date == target_date,
                (DeliveryHoliday.branch_id == branch_id)
                | (DeliveryHoliday.branch_id.is_(None)),
            )
            .order_by(DeliveryHoliday.branch_id.desc())
            .first()
        )

    def is_closed(self, branch_id, target_date):
        holiday = self.holiday(branch_id, target_date)
        if holiday is not None and holiday.is_closed:
            return True
        weekday_row = DeliveryDayAvailability.query.filter(
            (DeliveryDayAvailability.branch_id == branch_id)
            | (DeliveryDayAvailability.branch_id.is_(None)),
            DeliveryDayAvailability.day_of_week == target_date.weekday(),
        ).first()
        if weekday_row is not None:
            return not weekday_row.is_available
        return False

    # ---- capacity ------------------------------------------------------
    def booked_count(self, branch_id, slot_label, target_date):
        return (
            Order.query.filter(
                Order.branch_id == branch_id,
                Order.delivery_date == target_date,
                Order.delivery_slot == slot_label,
                Order.status.notin_(INACTIVE_ORDER_STATUSES),
            ).count()
        )

    @staticmethod
    def production_workload(lines):
        return sum((line.product.production_effort or 1 if line.product else 1) * line.quantity
                   for line in lines if not getattr(line, "shortage_refunded", False))

    def booked_workload(self, branch_id, slot_label, target_date, *, exclude_order_id=None):
        orders = Order.query.filter(
            Order.branch_id == branch_id, Order.delivery_date == target_date,
            Order.delivery_slot == slot_label,
            Order.status.notin_((*INACTIVE_ORDER_STATUSES, "REFUNDED")),
        )
        if exclude_order_id:
            orders = orders.filter(Order.id != exclude_order_id)
        return sum(self.production_workload(order.items.all()) for order in orders)

    def slot_is_full(self, branch_id, slot, target_date, *, workload=1, exclude_order_id=None):
        if slot.max_orders:
            count = self.booked_count(branch_id, slot.label, target_date)
            if exclude_order_id:
                existing = db.session.get(Order, exclude_order_id)
                if existing and existing.delivery_date == target_date and existing.delivery_slot == slot.label:
                    count -= 1
            if count >= slot.max_orders:
                return True
        return bool(slot.max_workload and self.booked_workload(
            branch_id, slot.label, target_date, exclude_order_id=exclude_order_id,
        ) + workload > slot.max_workload)

    def slot_status(self, branch_id, slot, target_date, now=None):
        """Return a short status string for a slot on a date."""
        current_time = now or datetime.now()
        if self.is_closed(branch_id, target_date):
            return "closed"
        if self.slot_is_full(branch_id, slot, target_date):
            return "full"
        if target_date == current_time.date() and slot.start_time <= current_time.time():
            return "past"
        return "open"

    def available_slots(self, branch_id, target_date, now=None, lead_minutes=None):
        if self.is_closed(branch_id, target_date):
            return []
        current_time = now or datetime.now()
        lead = 0 if lead_minutes is None else max(0, int(lead_minutes))
        earliest = current_time + timedelta(minutes=lead)
        result = []
        for slot in self.slots(branch_id):
            if target_date == current_time.date() and slot.start_time <= earliest.time():
                continue
            if self.slot_is_full(branch_id, slot, target_date):
                continue
            result.append(slot)
        return result

    def available_slot_labels(self, branch_id, target_date, now=None, lead_minutes=None):
        """Return slot labels for a branch/date.

        Returns ``None`` when no DB slots are configured so callers can fall
        back to the legacy config-driven slot list.
        """
        if not self.has_configured_slots(branch_id):
            return None
        return [
            slot.label
            for slot in self.available_slots(
                branch_id, target_date, now=now, lead_minutes=lead_minutes
            )
        ]

    # ---- validation ----------------------------------------------------
    def validate_delivery_slot(self, branch_id, target_date, slot_label, now=None, *, workload=1, exclude_order_id=None):
        current_time = now or datetime.now()
        target_date = self._normalize_date(target_date)
        if target_date < current_time.date():
            raise ValidationError("Please choose a valid delivery date.")
        if self.is_closed(branch_id, target_date):
            raise ValidationError("Delivery is not available on the selected date.")
        slot = self.find_slot(branch_id, slot_label)
        if slot is None:
            raise ValidationError("Please choose a valid delivery time slot.")
        if self.slot_is_full(branch_id, slot, target_date, workload=workload, exclude_order_id=exclude_order_id):
            raise ValidationError("Delivery slot unavailable. Please choose another slot.")
        if target_date == current_time.date() and slot.start_time <= current_time.time():
            raise ValidationError("Please choose the next available delivery slot.")
        return slot

    def hold_window(self, branch_id, target_date, slot_label, lines, *, exclude_order_id=None):
        """Serialize confirmations for a configured slot and read its booked orders under lock."""
        slot = self.find_slot(branch_id, slot_label)
        if not slot:
            return
        slot = db.session.get(DeliveryTimeSlot, slot.id, populate_existing=True, with_for_update=True)
        if not slot or not slot.is_active or slot.label != slot_label or self.is_closed(branch_id, target_date):
            raise ValidationError("This fulfillment window has changed. Choose another window.")
        bookings = Order.query.filter(
            Order.branch_id == branch_id, Order.delivery_date == target_date,
            Order.delivery_slot == slot_label,
            Order.status.notin_((*INACTIVE_ORDER_STATUSES, "REFUNDED")),
        )
        if exclude_order_id:
            bookings = bookings.filter(Order.id != exclude_order_id)
        booked = bookings.populate_existing().with_for_update().all()
        if slot.max_orders and len(booked) >= slot.max_orders:
            raise ValidationError("This window is full. Choose another window.")
        if slot.max_workload:
            used = sum(self.production_workload(order.items.all()) for order in booked)
            if used + self.production_workload(lines) > slot.max_workload:
                raise ValidationError("This window has reached its production limit.")

    @staticmethod
    def _normalize_date(value):
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date_type):
            return value
        raise ValidationError("Please choose a valid order date.")