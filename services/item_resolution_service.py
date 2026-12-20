"""Preview and apply a confirmed resolution to an individual order line."""

from decimal import Decimal, InvalidOperation

from bootstrap import get_container
from clock import utcnow
from exceptions import ValidationError
from models import GiftCard, GiftCardTransaction, ProductVariant, Refund, db
from services.celebration_service import variant_label

CLOSED_STATES = {"DELIVERED", "PICKED_UP", "COMPLETED", "SERVED", "CANCELLED", "REFUNDED", "REFUND_INITIATED"}
CENT = Decimal("0.01")
ZERO = Decimal("0.00")


def money(value):
    return Decimal(str(value or 0)).quantize(CENT)


def quote_resolution(order, item, *, lock=False):
    if order.status in CLOSED_STATES or item.unavailable_resolution or not item.unavailable_offer:
        raise ValidationError("This shortage is no longer open.")
    if order.payment_status not in {"PENDING", "PAID"}:
        raise ValidationError("Resolve the current payment status before updating this item.")
    choice = item.unavailable_choice or {}
    action = choice.get("action")
    paid = order.payment_status == "PAID"
    alternative = None
    unit_price = ZERO
    container = get_container()
    if action == "alternative":
        variant_id = choice.get("variant_id")
        if not variant_id or variant_id != item.unavailable_offer.get("variant_id"):
            raise ValidationError("Ask the buyer to approve the current replacement.")
        alternative = db.session.get(ProductVariant, variant_id, with_for_update=lock, populate_existing=lock)
        if (
            not alternative or not alternative.product.is_active
            or variant_label(alternative) != choice.get("name")
            or (order.branch_id and alternative.branch_id and alternative.branch_id != order.branch_id)
            or (alternative.stock or 0) < item.quantity
        ):
            raise ValidationError("The approved replacement is no longer available.")
        price_difference = item.unavailable_offer.get("price_difference")
        quoted_price = container.pricing_service.resolve_product_price(alternative.product, alternative)["price"]
        unit_price = money(item.unit_price + money(price_difference) / item.quantity) if price_difference is not None else money(quoted_price)
        if paid:
            # The bakery absorbs any increase on an already-paid replacement.
            unit_price = min(unit_price, item.unit_price)
    elif action != "refund":
        raise ValidationError("The buyer has not approved a replacement or item refund.")

    previous_subtotal = money(order.subtotal)
    line_subtotal = money(unit_price * item.quantity)
    subtotal = max(ZERO, previous_subtotal - item.subtotal + line_subtotal)
    closing = action == "refund" and not any(
        row.id != item.id and not row.shortage_refunded for row in order.items.all()
    )
    remaining = min(Decimal("1"), subtotal / previous_subtotal) if previous_subtotal else ZERO
    discount = money(money(order.discount) * remaining)
    loyalty_discount = money(money(order.loyalty_discount) * remaining)
    taxes = container.finance_service.calculate_sales_gst(
        subtotal, discount=discount, loyalty_discount=loyalty_discount, rate_percent=order.gst_rate,
    )
    delivery = ZERO if closing else money(order.delivery_charge)
    gross = taxes["taxable_amount"] + taxes["gst_amount"] + delivery
    gift_card = min(gross, money(order.gift_card_redemption_amount))
    total = gross - gift_card
    difference = total - money(order.total)
    return {
        "action": action, "alternative": alternative, "unit_price": unit_price,
        "line_subtotal": line_subtotal, "subtotal": subtotal, "discount": discount,
        "loyalty_discount": loyalty_discount, "taxes": taxes, "delivery": delivery,
        "gift_card": gift_card, "gift_credit": money(order.gift_card_redemption_amount) - gift_card,
        "total": total, "difference": difference, "cash_refund": max(ZERO, -difference) if paid else ZERO,
        "closing": closing, "paid": paid,
    }


def apply_resolution(order, item, form, actor_id):
    quote = quote_resolution(order, item, lock=True)
    container = get_container()
    if form.get("expected_version", type=int) != order.version:
        raise ValidationError("The order changed. Review the adjustment again.")
    cash_refund = quote["cash_refund"]
    reference = (form.get("refund_reference") or "").strip()
    if cash_refund:
        try:
            confirmed_amount = Decimal(form.get("refunded_amount", ""))
        except InvalidOperation:
            confirmed_amount = None
        if not confirmed_amount or not confirmed_amount.is_finite() or confirmed_amount != cash_refund or not reference or len(reference) > 100:
            raise ValidationError("Confirm the exact refund already sent to the buyer and enter its transaction reference.")
        if Refund.query.filter_by(external_reference=reference, status="COMPLETED").first():
            raise ValidationError("That refund reference is already recorded.")

    original_name = item.product_name
    original_variant = item.variant_name
    prior_gst = money(order.gst_amount)
    alternative = quote["alternative"]
    updated_materials = []
    if alternative:
        alternative.stock -= item.quantity
        alternative.version = (alternative.version or 0) + 1
        item.product_id, item.variant_id = alternative.product_id, alternative.id
        item.product_name, item.variant_name = alternative.product.name, alternative.name
        item.care_instructions = alternative.product.care_instructions
        item.design_summary = None
        item.custom_design_id = None
        if not alternative.product.accepts_cake_message:
            item.cake_messages = None
        line = container.order_service.build_line_from_variant(alternative, item.quantity, quote["unit_price"])
        updated_materials = container.inventory_service.deduct_order_raw_materials([line], order, created_by=actor_id)
        item.unit_price = quote["unit_price"]
    item.subtotal = quote["line_subtotal"]

    if quote["gift_credit"]:
        card = GiftCard.query.filter_by(code=order.gift_card_code).with_for_update().first()
        if not card or card.status == "cancelled":
            raise ValidationError("The gift card needs to be reviewed before this credit can be returned.")
        card.current_balance = money(card.current_balance) + quote["gift_credit"]
        if card.status == "redeemed":
            card.status = "active"
        db.session.add(GiftCardTransaction(
            gift_card_id=card.id, order_id=order.id, amount_change=quote["gift_credit"],
            transaction_type="manual_adjustment", reason=f"Unavailable item #{item.id}", created_by=actor_id,
        ))

    if cash_refund:
        db.session.add(Refund(
            order_id=order.id, order_item_id=item.id, external_reference=reference,
            amount=cash_refund, reason=f"Unavailable item #{item.id}: {original_name}"[:255], status="COMPLETED",
        ))
        container.finance_service.record_refund_from_order(
            order, amount=cash_refund, reason=f"Unavailable item #{item.id}", actor_id=actor_id,
            order_item_id=item.id, tax_amount=max(ZERO, prior_gst - quote["taxes"]["gst_amount"]),
        )

    taxes = quote["taxes"]
    order.subtotal, order.discount, order.loyalty_discount = quote["subtotal"], quote["discount"], quote["loyalty_discount"]
    order.gst_taxable_amount = taxes["taxable_amount"]
    order.gst_amount, order.cgst_amount, order.sgst_amount = taxes["gst_amount"], taxes["cgst_amount"], taxes["sgst_amount"]
    order.delivery_charge, order.gift_card_redemption_amount = quote["delivery"], quote["gift_card"]
    order.total = quote["total"]
    if not quote["paid"]:
        if order.payment and order.payment.status == "PENDING":
            order.payment.amount = order.total
        for link in order.payment_links.filter_by(purpose="ORDER", status="PENDING"):
            link.amount = order.total
    if quote["closing"]:
        previous_status = order.status
        order.status = "REFUNDED" if quote["paid"] else "CANCELLED"
        target = "REFUNDED" if quote["paid"] else "CANCELLED"
        if order.payment and order.payment.can_transition_to(target):
            order.payment.transition_to(target, actor_id=actor_id, reason="last_item_unavailable")
        for link in order.payment_links.filter_by(purpose="ORDER", status="PENDING"):
            link.status = "CANCELLED"
        container.order_service._record_status_history(
            order, previous_status, order.status, actor_id=actor_id, source="admin",
            customer_note="The final item was unavailable.",
        )
        container.order_reversal_service._free_delivery_assignment(order)

    item.unavailable_resolution = {
        "action": quote["action"], "original_name": original_name, "original_variant": original_variant,
        "difference": str(quote["difference"]), "cash_refund": str(cash_refund),
        "gift_credit": str(quote["gift_credit"]), "resolved_at": utcnow().isoformat(),
    }
    order.mark_status_change()
    if order.status not in CLOSED_STATES and order.status != "AWAITING_PAYMENT":
        container.notification_engine.create_kitchen_alert(order, refresh=True)
    container.audit_service.log(
        actor_id, "item_shortage_resolved", "Order", order.id,
        after={"item_id": item.id, **item.unavailable_resolution}, branch_id=order.branch_id,
        change_summary=f"Resolved unavailable item #{item.id}",
    )
    return alternative, updated_materials
