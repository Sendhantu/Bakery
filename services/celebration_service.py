"""Validation and catalogue helpers shared by celebration ordering flows."""

from collections import Counter
from decimal import Decimal
from datetime import timezone
from zoneinfo import ZoneInfo

from flask import current_app
from sqlalchemy import or_

from bootstrap import get_container
from exceptions import ValidationError
from models import Product, ProductVariant, db


UNAVAILABLE_LABELS = {
    "call": "Call me",
    "refund": "Refund this item",
    "alternative": "Approved alternative",
}


def cake_messages(values, quantity, fallback=None):
    """Keep the wording aligned with each numbered cake in the line."""
    if values is None:
        values = [fallback or ""]
    return (list(values) + [""] * quantity)[:quantity]


def submitted_cake_messages(form, quantity):
    values = [value.strip() for value in form.getlist("cake_message")]
    max_length = min(120, int(current_app.config.get("CUSTOM_CAKE_MESSAGE_MAX_LENGTH", 60)))
    if len(values) != quantity:
        raise ValidationError("The cake quantity changed. Please review the messages again.")
    if any(len(value) > max_length for value in values):
        raise ValidationError(f"Cake messages must be {max_length} characters or fewer.")
    return values


def variant_label(variant):
    return f"{variant.product.name} · {variant.name}"


def unavailable_choice(form, *, offered=None, original_variant_id=None, quantity=1, branch_id=None):
    action = form.get("unavailable_action", "")
    if action not in UNAVAILABLE_LABELS:
        raise ValidationError("Choose what the bakery should do if the item is unavailable.")
    choice = {"action": action, "label": UNAVAILABLE_LABELS[action]}
    if action == "alternative":
        variant_id = form.get("alternative_id", type=int)
        if offered is not None and variant_id != offered.get("variant_id"):
            raise ValidationError("Review the bakery’s current alternative before approving it.")
        variant = db.session.get(ProductVariant, variant_id) if variant_id else None
        if (
            not variant or variant.id == original_variant_id or not variant.product.is_active
            or int(variant.stock or 0) < quantity
            or (branch_id and variant.branch_id and variant.branch_id != branch_id)
        ):
            raise ValidationError("Choose an available, named alternative.")
        name = variant_label(variant)
        if offered is not None and name != offered.get("name"):
            raise ValidationError("The bakery’s alternative has changed. Please ask for an updated offer.")
        choice.update(variant_id=variant.id, name=name)
    return choice


def box_options(*, bulk=False):
    flag = Product.bulk_gift_box if bulk else Product.pastry_box_flavour
    query = ProductVariant.query.join(Product).filter(
        Product.is_active.is_(True), flag.is_(True), ProductVariant.stock > 0,
    )
    branch_id = current_app.config.get("DEFAULT_BRANCH_ID")
    if branch_id:
        query = query.filter(or_(ProductVariant.branch_id.is_(None), ProductVariant.branch_id == branch_id))
    return query.order_by(Product.name, ProductVariant.name, ProductVariant.id).all()


def box_components(contents):
    """Return current catalogue information for the selections stored on a cart row."""
    pricing = get_container().pricing_service
    choices = []
    for key, quantity in sorted(contents.items(), key=lambda item: int(item[0])):
        variant = db.session.get(ProductVariant, int(key))
        choices.append({
            "variant": variant,
            "label": variant_label(variant) if variant else "Unavailable flavour",
            "quantity": quantity,
            "price": pricing.resolve_product_price(variant.product, variant)["price"] if variant else Decimal("0"),
        })
    return choices


def component_total(components):
    return sum((component["price"] * component["quantity"] for component in components), Decimal("0"))


def validate_stock(lines, branch_id=None):
    """Check combined demand across cart lines and lock each shared variant once."""
    quantities = Counter()
    for line in lines:
        if line.variant_id:
            quantities[line.variant_id] += line.quantity
    for variant_id in sorted(quantities):
        variant = db.session.get(
            ProductVariant, variant_id, with_for_update=True, populate_existing=True
        )
        if (
            not variant or not variant.product.is_active
            or (branch_id and variant.branch_id and variant.branch_id != branch_id)
            or int(variant.stock or 0) < quantities[variant_id]
        ):
            name = variant_label(variant) if variant else "An item in your order"
            raise ValidationError(f"{name} is no longer available in the requested quantity.")


def pickup_counter_order(query, form, actor_id):
    from models import Order

    code = (form.get("collection_code") or "").strip().upper()
    order = query.filter(
        Order.collection_code == code, Order.fulfillment_type == "PICKUP",
        Order.status.in_(("PACKED", "READY_FOR_PICKUP", "PICKED_UP")),
    ).populate_existing().with_for_update().first()
    if not order or form.get("action") not in {"stage", "collect"}:
        return order
    if not order.pickup_is_ready:
        return order
    if form["action"] == "stage":
        shelf = (form.get("pickup_shelf") or "").strip()
        count = form.get("pickup_package_count", type=int)
        if not shelf or len(shelf) > 80 or count is None or not 1 <= count <= 999:
            raise ValidationError("Enter the shelf location and the number of packages.")
        order.pickup_shelf = shelf
        order.pickup_package_count = count
        order.mark_status_change()
        db.session.commit()
        return order
    if not order.pickup_shelf or not order.pickup_package_count:
        raise ValidationError("Save the shelf location and package count before collection.")
    if order.payment_status != "PAID":
        if order.payment_method != "COD" or not form.get("cash_received") or not order.payment:
            raise ValidationError("Confirm payment before handing over the order.")
        if not order.payment.can_transition_to("PAID"):
            raise ValidationError("This payment cannot be marked paid.")
        order.payment.method = "CASH"
        order.payment.transition_to("PAID", actor_id=actor_id, reason="pickup_cash_received")
    return get_container().order_service.update_order_status(
        order.id, "PICKED_UP", actor_id=actor_id, internal_note="Collected at the pickup counter.",
    )


def pickup_collection_time(order):
    if not order or not order.pickup_collected_at:
        return None
    zone = ZoneInfo(current_app.config.get("STORE_TIMEZONE", "Asia/Kolkata"))
    return order.pickup_collected_at.replace(tzinfo=timezone.utc).astimezone(zone)
