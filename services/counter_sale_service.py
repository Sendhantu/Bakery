"""Shared walk-in counter sale creation used by the admin and staff POS.

Centralises the counter-order creation pipeline so the admin console and the
dedicated walk-in staff portal reuse identical GST, stock, and payment logic.
The caller owns the surrounding transaction, socket emits, and audit logging.
"""

from decimal import Decimal
import json
import uuid

from clock import utcnow
from models import (
    GST_ORDER_SOURCE_COUNTER_TAKEAWAY,
    GST_ORDER_SOURCE_ECOMMERCE_SWIGGY,
    GST_ORDER_SOURCE_ECOMMERCE_ZOMATO,
    GST_ORDER_SOURCE_VALUES,
    ProductVariant,
    User,
    db,
)

COUNTER_PAYMENT_MODES = {"CASH", "CARD", "UPI", "SWIGGY", "ZOMATO", "OTHER"}
COUNTER_SALE_STATUSES = {"DELIVERED", "PREPARING", "READY_FOR_PICKUP"}


def parse_counter_sale_items(raw_items, fallback_variant_id=None, fallback_quantity=1):
    """Normalize a POS cart payload into ``[{"variant_id", "quantity"}]``."""
    sale_items = []
    if raw_items:
        try:
            decoded_items = json.loads(raw_items)
        except (TypeError, ValueError):
            decoded_items = []
        for item in decoded_items if isinstance(decoded_items, list) else []:
            try:
                variant_id = int(item.get("variant_id"))
                quantity = max(1, int(item.get("quantity") or 1))
            except (TypeError, ValueError, AttributeError):
                continue
            sale_items.append({"variant_id": variant_id, "quantity": quantity})
    if not sale_items and fallback_variant_id:
        try:
            sale_items.append(
                {
                    "variant_id": int(fallback_variant_id),
                    "quantity": max(1, int(fallback_quantity or 1)),
                }
            )
        except (TypeError, ValueError):
            pass
    return sale_items


def resolve_gst_order_source(payment_mode, gst_order_source):
    source = (gst_order_source or GST_ORDER_SOURCE_COUNTER_TAKEAWAY).strip().upper()
    if payment_mode == "SWIGGY":
        source = GST_ORDER_SOURCE_ECOMMERCE_SWIGGY
    elif payment_mode == "ZOMATO":
        source = GST_ORDER_SOURCE_ECOMMERCE_ZOMATO
    if source not in GST_ORDER_SOURCE_VALUES:
        source = GST_ORDER_SOURCE_COUNTER_TAKEAWAY
    return source


def create_counter_order(
    *,
    sale_items,
    branch_id,
    actor_id,
    payment_mode="CASH",
    gst_order_source=GST_ORDER_SOURCE_COUNTER_TAKEAWAY,
    sale_status="DELIVERED",
    customer_name="",
    customer_phone="",
    special_note=None,
    expected_versions=None,
    created_by_staff_id=None,
    store_details=None,
    on_variant=None,
):
    """Create a pending walk-in bill and return the creation context.

    The caller is responsible for ``db.session.commit()``, socket emits and
    audit logging so that the same core can run in either portal.
    """
    from bootstrap import get_container

    payment_mode = (payment_mode or "CASH").strip().upper()
    if payment_mode not in COUNTER_PAYMENT_MODES:
        payment_mode = "CASH"
    gst_order_source = resolve_gst_order_source(payment_mode, gst_order_source)
    sale_status = (sale_status or "DELIVERED").strip().upper()
    if sale_status not in COUNTER_SALE_STATUSES:
        sale_status = "DELIVERED"
    initial_status = "PLACED" if sale_status == "DELIVERED" else sale_status

    customer_name = (customer_name or "").strip()
    customer_phone = (customer_phone or "").strip()
    special_note = (special_note or "").strip() or None
    expected_versions = expected_versions or {}
    store_details = store_details or {}

    order_service = get_container().order_service
    finance_service = get_container().finance_service

    customer = None
    if customer_phone:
        customer = User.query.filter_by(
            phone=customer_phone,
            role="customer",
            is_active=True,
        ).first()

    with db.session.begin_nested():
        if customer is None:
            guest_token = uuid.uuid4().hex[:10]
            customer = User(
                name=customer_name or "Walk-in Customer",
                email=f"walkin-{guest_token}@sweetcrumbs.local",
                role="customer",
                is_active=True,
                phone=customer_phone or None,
            )
            db.session.add(customer)
            db.session.flush()

        lines = []
        subtotal = Decimal("0")
        for item in sale_items:
            variant = db.session.get(ProductVariant, item["variant_id"])
            if variant is not None and on_variant is not None:
                on_variant(variant)
            line = order_service.build_line_from_variant(variant, item["quantity"])
            lines.append(line)
            subtotal += line.unit_price * line.quantity

        gst_rate = finance_service.resolve_active_sales_tax_rate()
        gst_payload = finance_service.sales_gst_context(
            subtotal,
            rate_percent=gst_rate,
            gst_order_source=gst_order_source,
            channel="counter",
            source=payment_mode if payment_mode in {"SWIGGY", "ZOMATO"} else "POS",
            fulfillment_type="PICKUP",
        )
        total = (subtotal + gst_payload["gst_amount"]).quantize(Decimal("0.01"))

        creation = order_service.create_order(
            user_id=customer.id,
            branch_id=branch_id,
            lines=lines,
            subtotal=subtotal,
            total=total,
            payment_method=payment_mode,
            payment_status="PENDING",
            status=initial_status,
            channel="counter",
            source=payment_mode if payment_mode in {"SWIGGY", "ZOMATO"} else "POS",
            fulfillment_type="PICKUP",
            gst_rate=gst_rate,
            gst_amount=gst_payload["gst_amount"],
            gst_taxable_amount=gst_payload["taxable_amount"],
            cgst_amount=gst_payload["cgst_amount"],
            sgst_amount=gst_payload["sgst_amount"],
            gst_supply_type=gst_payload["gst_supply_type"],
            gst_order_source=gst_payload["gst_order_source"],
            gst_liability_party=gst_payload["gst_liability_party"],
            gst_return_bucket=gst_payload["gst_return_bucket"],
            gst_invoice_note=gst_payload["gst_invoice_note"],
            ecommerce_operator=gst_payload["ecommerce_operator"],
            ecommerce_tcs_amount=gst_payload["ecommerce_tcs_amount"],
            address_line1=store_details.get("address_line1", ""),
            address_line2=store_details.get("address_line2", ""),
            city=store_details.get("city", ""),
            pincode=store_details.get("pincode", ""),
            phone=customer_phone or store_details.get("phone_tel", ""),
            delivery_slot="Walk-in",
            delivery_date=utcnow().date(),
            special_note=special_note,
            actor_id=actor_id,
            created_by_staff_id=created_by_staff_id,
            payment_reason="pos_sale",
            expected_versions=expected_versions,
        )
        order = creation.order
        creation.payment.gateway_name = "manual_phone"
        creation.payment.gateway_payload = json.dumps(
            {
                "provider": "manual_phone",
                "source": "manual_pos_terminal",
                "intended_order_status": sale_status,
                "amount_due": str(total),
                "base_taxable_value": str(gst_payload["taxable_amount"]),
                "cgst_amount": str(gst_payload["cgst_amount"]),
                "sgst_amount": str(gst_payload["sgst_amount"]),
                "gst_amount": str(gst_payload["gst_amount"]),
                "gst_liability_party": gst_payload["gst_liability_party"],
                "gst_return_bucket": gst_payload["gst_return_bucket"],
            },
            sort_keys=True,
        )

    return {
        "order": order,
        "payment": creation.payment,
        "lines": lines,
        "line_count": len(lines),
        "subtotal": subtotal,
        "total": total,
        "payment_mode": payment_mode,
        "sale_status": sale_status,
        "initial_status": initial_status,
        "gst_payload": gst_payload,
        "stock_update_variant_ids": creation.stock_update_variant_ids,
        "stock_update_material_ids": creation.stock_update_material_ids,
    }
