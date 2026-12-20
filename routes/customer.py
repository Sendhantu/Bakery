from flask import (
    Blueprint,
    render_template,
    redirect,
    url_for,
    flash,
    request,
    jsonify,
    current_app,
    abort,
    session,
)
from flask_login import login_required, current_user
from app import csrf
from bootstrap import get_container
from clock import utcnow
from exceptions import ValidationError
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from itsdangerous import BadSignature, URLSafeTimedSerializer
from hashlib import sha256
from models import (
    db,
    Product,
    Branch,
    ProductVariant,
    Category,
    Cart,
    Wishlist,
    CakeDesign,
    Order,
    OrderItem,
    OrderStatusHistory,
    Payment,
    Refund,
    User,
    Coupon,
    Subscription,
    Review,
    Message,
    Notification,
    AddressChange,
    ModificationRequest,
    PaymentLink,
    GiftCard,
    RecurringSubscription,
    SubscriptionItem,
    SubscriptionOrderLog,
    LoyaltyLedger,
    OccasionReminder,
    CorporateInquiry,
    CorporateQuote,
    CorporateInquiryStatusHistory,
    FraudAlert,
    DiningTable,
    TableMenuSession,
    RawMaterial,
    calculate_loyalty_redemption,
    get_loyalty_config,
    cache,
)
from recommendation_engine import get_recommendation_engine
from services import cake_design_service, celebration_service
from utils.fulfillment_links import gift_tracking_serializer, gift_tracking_url
from utils.notifications import send_gift_delivery_update
from realtime.events import (
    emit_new_order,
    emit_kds_refresh,
    emit_order_cancelled,
    emit_order_refunded,
    emit_support_message,
    emit_stock_updated,
)
from services import (
    enrich_products,
    get_customer_orders_page,
    get_customer_products_page,
    get_customer_wishlist_page,
    get_home_offers,
    get_home_bestsellers,
    get_home_celebrations,
    get_home_fresh_bakes,
    get_home_reviews,
    page_args,
)
from utils import (
    ADMIN_PORTAL_ROLES,
    extract_address_payload,
    get_saved_addresses_for_user,
    get_selected_saved_address,
    has_role,
    save_address_for_customer,
    send_order_placed_email,
    send_order_sms,
    send_order_whatsapp,
    is_valid_gstin,
    validate_address_payload,
)
from datetime import date, datetime, timedelta
from decimal import Decimal
import csv
from io import StringIO
import random, json, re, secrets

customer_bp = Blueprint("customer", __name__)


@customer_bp.before_request
def redirect_delivery_users_to_delivery_portal():
    if current_app.config.get("PORTAL_ROLE") != "customer":
        from routes.auth import portal_url_for_role

        if request.endpoint == "customer.home":
            return redirect(url_for("auth.login"))
        if current_user.is_authenticated and has_role(
            current_user, *ADMIN_PORTAL_ROLES
        ):
            return redirect(portal_url_for_role("admin", url_for("admin.dashboard")))
        if current_user.is_authenticated and has_role(current_user, "delivery"):
            return redirect(
                portal_url_for_role("delivery", url_for("delivery.dashboard"))
            )
        abort(404)

    if request.endpoint in {"customer.ai_recommend", "customer.table_menu"}:
        return None

    if current_user.is_authenticated and has_role(current_user, "delivery"):
        from routes.auth import portal_url_for_role

        return redirect(portal_url_for_role("delivery", url_for("delivery.dashboard")))
    if current_user.is_authenticated and has_role(current_user, *ADMIN_PORTAL_ROLES):
        from routes.auth import portal_url_for_role

        return redirect(portal_url_for_role("admin", url_for("admin.dashboard")))


def notify(user_id, title, message, ntype="order", link=""):
    db.session.add(
        Notification(
            user_id=user_id, title=title, message=message, type=ntype, link=link
        )
    )


SUPPORT_STAFF_ROLE_PRIORITY = {
    "admin": 0,
    "super_admin": 0,
    "branch_manager": 1,
    "cashier": 2,
    "kitchen_staff": 3,
}


def support_staff_members():
    staff = (
        User.query.filter(
            User.role.in_(ADMIN_PORTAL_ROLES),
            User.is_active.is_(True),
        )
        .order_by(User.name.asc())
        .all()
    )
    return sorted(
        staff,
        key=lambda user: (
            SUPPORT_STAFF_ROLE_PRIORITY.get((user.role or "").lower(), 99),
            user.name or "",
        ),
    )


def support_staff_ids():
    return [staff.id for staff in support_staff_members()]


def support_recipient():
    staff = support_staff_members()
    return staff[0] if staff else None


def customer_support_thread_filter(customer_id):
    staff_ids = support_staff_ids()
    if not staff_ids:
        return Message.id == -1
    return or_(
        (Message.sender_id == customer_id) & (Message.receiver_id.in_(staff_ids)),
        (Message.sender_id.in_(staff_ids)) & (Message.receiver_id == customer_id),
    )


def wants_json_response():
    return (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or request.accept_mimetypes.best == "application/json"
    )


def can_use_customer_ai(user=None):
    user = user or current_user
    return bool(
        getattr(user, "is_authenticated", False)
        and has_role(user, "customer", *ADMIN_PORTAL_ROLES)
    )


def ai_surface_return_path(surface=None):
    surface = (surface or "").strip().lower()
    if surface == "shop":
        return url_for("customer.products", _anchor="ai-assistant")
    if surface == "support":
        return url_for("customer.chat", _anchor="ai-assistant")
    return url_for("customer.home", _anchor="ai-assistant")


def ai_auth_required_payload(surface=None, *, expired=False):
    next_url = ai_surface_return_path(surface)
    message = (
        "Your session has expired. Please log in again to use our AI bakery assistant."
        if expired
        else "Please log in to use our AI bakery assistant."
    )
    return {
        "ok": False,
        "code": "auth_required",
        "message": message,
        "login_url": url_for("auth.login", next=next_url),
        "register_url": url_for("auth.register", next=next_url),
    }


def build_order_detail_context(order):
    status_history = order.status_history.order_by(
        OrderStatusHistory.created_at.asc()
    ).all() if hasattr(order, "status_history") else []
    items = order.items.all()
    offer_price_differences = {}
    for item in items:
        offer = item.unavailable_offer or {}
        if offer.get("variant_id") and "price_difference" not in offer:
            option = db.session.get(ProductVariant, offer["variant_id"])
            if option:
                offer_price_differences[item.id] = (option.current_price - item.unit_price) * item.quantity
    recipient_tracking_links = []
    if current_user.is_authenticated and current_user.id == order.user_id and order.payment_status == "PAID":
        if order.bulk_destinations:
            recipient_tracking_links = [gift_tracking_url(order, index) for index in range(len(order.bulk_destinations))]
        elif order.gift_details:
            recipient_tracking_links = [gift_tracking_url(order)]
    return {
        "order": order,
        "items": items,
        "offer_price_differences": offer_price_differences,
        "recipient_tracking_links": recipient_tracking_links,
        "status_history": status_history,
        "tracking_steps": order.tracking_flow,
        "tracking_current_status": order.normalized_tracking_status,
        "can_cancel": order.can_cancel(),
        "can_modify": order.can_modify(),
        "can_edit_cake_messages": order.can_edit_cake_messages(),
        "message_max_length": min(120, current_app.config.get("CUSTOM_CAKE_MESSAGE_MAX_LENGTH", 60)),
        "can_change_addr": order.can_change_address(),
        "pending_payment_link": PaymentLink.query.filter_by(
            user_id=order.user_id,
            order_id=order.id,
            purpose="ORDER",
            status="PENDING",
        )
        .order_by(PaymentLink.id.desc())
        .first(),
    }


def split_preparation_steps(text):
    if not text:
        return []

    steps = []
    for block in re.split(r"[\r\n]+", text):
        block = block.strip(" \t-•")
        if not block:
            continue
        for step in re.split(r"(?<=[.!?])\s+", block):
            step = step.strip(" \t-•")
            if step:
                steps.append(step)
    return steps


def validate_preorder_requirements(cart_items, scheduled_for):
    for item in cart_items:
        product = item.product
        if not product or not getattr(product, "preorder_required", False):
            continue

        minimum_notice_hours = max(
            1, int(getattr(product, "minimum_notice_hours", 24) or 24)
        )
        hours_until_fulfillment = (scheduled_for - utcnow()).total_seconds() / 3600
        if hours_until_fulfillment < minimum_notice_hours:
            raise ValueError(
                f"{product.name} requires at least {minimum_notice_hours} hours of preorder notice."
            )


def delivered_review_items(user_id, product_id):
    return (
        OrderItem.query.join(Order)
        .filter(
            Order.user_id == user_id,
            Order.status.in_(("DELIVERED", "PICKED_UP", "SERVED", "COMPLETED")),
            OrderItem.product_id == product_id,
        )
        .order_by(Order.placed_at.desc(), OrderItem.id.desc())
    )


def has_delivered_product_order(user_id, product_id):
    return delivered_review_items(user_id, product_id).first() is not None


def resolve_product_variant(product, variant_id=None):
    if variant_id:
        return ProductVariant.query.filter_by(
            id=variant_id,
            product_id=product.id,
        ).first()
    return product.variants.order_by(ProductVariant.id.asc()).first()


def serialize_cart_line(
    product, variant, quantity, cart_id=None, is_guest=False, custom_design=None,
    cake_messages=None, unavailable_choice=None, box_contents=None,
):
    components = celebration_service.box_components(box_contents) if box_contents else []
    if components:
        price = celebration_service.component_total(components)
        max_qty = 1
    elif custom_design is not None:
        price = Decimal(str(custom_design.unit_price or 0))
        max_qty = max(int(quantity or 1), 1)
    else:
        price = get_container().pricing_service.resolve_product_price(product, variant)[
            "price"
        ]
        max_qty = (
            variant.stock
            if variant and variant.stock and variant.stock > 0
            else max(int(quantity or 1), 1)
        )
    remove_url = url_for("customer.remove_from_cart", cart_id=cart_id or 0)
    if is_guest:
        remove_url = url_for(
            "customer.remove_from_cart",
            cart_id=0,
            product_id=product.id,
            variant_id=variant.id if variant else None,
        )

    return {
        "cart_id": cart_id,
        "product_id": product.id,
        "variant_id": variant.id if variant else None,
        "custom_design_id": custom_design.id if custom_design else None,
        "custom_design": custom_design,
        "display_name": custom_design.summary().split(" — “", 1)[0] if custom_design else None,
        "cake_messages": celebration_service.cake_messages(
            cake_messages, quantity, custom_design.message if custom_design else None
        ) if custom_design or product.accepts_cake_message else None,
        "unavailable_choice": unavailable_choice,
        "box_components": components,
        "product": product,
        "variant": variant,
        "quantity": int(quantity or 1),
        "price": price,
        "line_total": price * int(quantity or 1),
        "max_qty": int(max_qty or 1),
        "image": product.image_src,
        "is_guest": is_guest,
        "remove_url": remove_url,
    }


def serialize_ai_product_payload(product):
    variants = (
        ProductVariant.query.filter_by(product_id=product["id"])
        .order_by(ProductVariant.id.asc())
        .all()
    )
    return {
        "id": product["id"],
        "name": product["name"],
        "price": product["price"],
        "current_price": product["price"],
        "base_price": float(product.get("base_price") or product["price"]),
        "category": product.get("category", ""),
        "image": product.get("image", ""),
        "description": product.get("description", ""),
        "rating": float(product.get("rating") or 0),
        "review_count": int(product.get("review_count") or 0),
        "stock_status": product.get("stock_status", ""),
        "stock": int(product.get("total_stock") or 0),
        "eggless": bool(product.get("eggless", False)),
        "default_variant_id": product.get("default_variant_id"),
        "preorder_required": bool(product.get("preorder_required", False)),
        "minimum_notice_hours": int(product.get("minimum_notice_hours") or 0),
        "variants": [
            {
                "id": variant.id,
                "name": variant.name,
                "price": float(Decimal(str(variant.price or 0))),
                "stock": int(variant.stock or 0),
            }
            for variant in variants
        ],
        "detail_url": url_for("customer.product_detail", product_id=product["id"]),
    }


def apply_checkout_addons(user_id, form):
    addon_ids = []
    for value in form.getlist("checkout_addon_product_id"):
        try:
            addon_ids.append(int(value))
        except (TypeError, ValueError):
            continue
    if not addon_ids:
        return []

    added = []
    for product_id in addon_ids:
        product = Product.query.filter_by(id=product_id, is_active=True).first()
        if not product:
            continue
        variant = resolve_product_variant(product)
        quantity = max(
            form.get(f"checkout_addon_quantity_{product_id}", 1, type=int) or 1,
            1,
        )
        if not variant or int(variant.stock or 0) < quantity:
            raise ValidationError(f"{product.name} is currently out of stock.")

        existing = Cart.query.filter_by(
            user_id=user_id,
            product_id=product.id,
            variant_id=variant.id,
        ).first()
        if existing:
            existing.quantity = min(
                existing.quantity + quantity,
                int(variant.stock or 0),
            )
        else:
            db.session.add(
                Cart(
                    user_id=user_id,
                    product_id=product.id,
                    variant_id=variant.id,
                    quantity=quantity,
                )
            )
        added.append(product)
    return added


def set_guest_cart(entries):
    if entries:
        session["guest_cart"] = entries
    else:
        session.pop("guest_cart", None)
    session.modified = True


def load_guest_cart_lines():
    raw_entries = session.get("guest_cart", [])
    normalized_entries = []
    lines = []
    changed = False

    for entry in raw_entries:
        try:
            product_id = int(entry.get("product_id") or 0)
            variant_id = int(entry.get("variant_id") or 0)
            quantity = max(1, int(entry.get("quantity") or 1))
        except (AttributeError, TypeError, ValueError):
            changed = True
            continue

        product = db.session.get(Product, product_id)
        if not product or not product.is_active:
            changed = True
            continue

        variant = resolve_product_variant(product, variant_id)
        if not variant:
            changed = True
            continue

        normalized_entry = {
            "product_id": product.id,
            "variant_id": variant.id,
            "quantity": quantity,
        }
        if product.accepts_cake_message and entry.get("cake_messages"):
            normalized_entry["cake_messages"] = entry["cake_messages"][:quantity]
        normalized_entries.append(normalized_entry)
        lines.append(serialize_cart_line(
            product, variant, quantity, is_guest=True,
            cake_messages=normalized_entry.get("cake_messages"),
        ))
        if normalized_entry != entry:
            changed = True

    if changed:
        set_guest_cart(normalized_entries)

    return lines


def get_cart_lines(user_id=None):
    if user_id is None and current_user.is_authenticated:
        user_id = current_user.id

    if user_id is None:
        return load_guest_cart_lines()

    items = Cart.query.filter_by(user_id=user_id).all()
    lines = []
    for item in items:
        if not item.product:
            continue
        variant = item.variant
        if not variant and not item.custom_design_id and not item.box_contents:
            variant = resolve_product_variant(item.product, item.variant_id)
        custom_design = (
            item.custom_design
            if item.custom_design_id
            else None
        )
        lines.append(
            serialize_cart_line(
                product=item.product,
                variant=variant,
                quantity=item.quantity,
                cart_id=item.id,
                is_guest=False,
                custom_design=custom_design,
                cake_messages=item.cake_messages,
                unavailable_choice=item.unavailable_choice,
                box_contents=item.box_contents,
            )
        )
    return lines


def calculate_cart_totals(lines):
    subtotal = sum(
        (Decimal(str(line["price"])) * int(line["quantity"]) for line in lines),
        Decimal("0"),
    )
    total_quantity = sum(int(line["quantity"]) for line in lines)
    return subtotal, total_quantity


def compute_free_delivery_context(subtotal, has_items=True):
    """Return the free-delivery configuration and the current cart's progress toward it.

    Uses the same delivery configuration and subtotal that the existing delivery-charge
    calculation relies on, so the displayed message always matches the applied fee.
    """
    delivery_threshold = Decimal(
        str(current_app.config.get("DELIVERY_FREE_THRESHOLD", 500))
    )
    delivery_fee = Decimal(str(current_app.config.get("DELIVERY_CHARGE", 50)))

    if delivery_threshold <= 0:
        delivery_charge = Decimal("0")
        remaining = Decimal("0")
        progress = 100
    elif not has_items:
        delivery_charge = Decimal("0")
        remaining = Decimal("0")
        progress = 0
    elif subtotal >= delivery_threshold:
        delivery_charge = Decimal("0")
        remaining = Decimal("0")
        progress = 100
    else:
        delivery_charge = delivery_fee
        remaining = max(Decimal("0"), delivery_threshold - subtotal)
        progress = min(100, int((subtotal * 100) / delivery_threshold))

    return {
        "delivery_threshold": delivery_threshold,
        "delivery_fee": delivery_fee,
        "delivery_charge": delivery_charge,
        "free_delivery_unlocked": has_items and delivery_charge == Decimal("0"),
        "amount_to_free_delivery": remaining,
        "free_delivery_progress": progress,
    }


def upsert_guest_cart_item(product, variant, quantity):
    guest_cart = list(session.get("guest_cart", []))
    updated_quantity = quantity

    for entry in guest_cart:
        same_product = int(entry.get("product_id") or 0) == product.id
        same_variant = int(entry.get("variant_id") or 0) == variant.id
        if not (same_product and same_variant):
            continue

        updated_quantity = min(
            max(1, int(entry.get("quantity") or 1) + quantity),
            max(int(variant.stock or 0), 1),
        )
        entry["quantity"] = updated_quantity
        set_guest_cart(guest_cart)
        return serialize_cart_line(product, variant, updated_quantity, is_guest=True)

    updated_quantity = min(max(1, quantity), max(int(variant.stock or 0), 1))
    guest_cart.append(
        {
            "product_id": product.id,
            "variant_id": variant.id,
            "quantity": updated_quantity,
        }
    )
    set_guest_cart(guest_cart)
    return serialize_cart_line(product, variant, updated_quantity, is_guest=True)


def update_guest_cart_item(product_id, variant_id, quantity):
    guest_cart = []
    found = False

    for entry in session.get("guest_cart", []):
        same_product = int(entry.get("product_id") or 0) == product_id
        same_variant = int(entry.get("variant_id") or 0) == variant_id
        if not (same_product and same_variant):
            guest_cart.append(entry)
            continue

        found = True
        if quantity >= 1:
            product = db.session.get(Product, product_id)
            variant = resolve_product_variant(product, variant_id) if product else None
            available_stock = int(variant.stock or 0) if variant else quantity
            entry["quantity"] = min(quantity, max(available_stock, 1))
            if entry.get("cake_messages"):
                entry["cake_messages"] = entry["cake_messages"][:entry["quantity"]]
            guest_cart.append(entry)

    set_guest_cart(guest_cart)
    return found


def merge_guest_cart_into_user(user_id):
    guest_lines = load_guest_cart_lines()
    if not guest_lines:
        return 0

    merged_items = 0
    for line in guest_lines:
        variant = line["variant"]
        available_stock = int(variant.stock or 0) if variant else 0
        if available_stock <= 0:
            continue

        quantity = min(int(line["quantity"]), available_stock)
        existing = Cart.query.filter_by(
            user_id=user_id,
            product_id=line["product_id"],
            variant_id=line["variant_id"],
        ).first()
        if existing:
            if line["cake_messages"] is not None:
                existing.cake_messages = (
                    celebration_service.cake_messages(existing.cake_messages, existing.quantity)
                    + line["cake_messages"]
                )[:available_stock]
            existing.quantity = min(existing.quantity + quantity, available_stock)
        else:
            db.session.add(
                Cart(
                    user_id=user_id,
                    product_id=line["product_id"],
                    variant_id=line["variant_id"],
                    quantity=quantity,
                    cake_messages=line["cake_messages"][:quantity] if line["cake_messages"] else None,
                )
            )
        merged_items += quantity

    set_guest_cart([])
    return merged_items


def build_cart_summary(user_id=None, added_item=None):
    lines = get_cart_lines(user_id=user_id)
    subtotal, total_quantity = calculate_cart_totals(lines)
    checkout_url = url_for("customer.checkout")
    if user_id is None and not current_user.is_authenticated:
        checkout_url = url_for("auth.login", next=url_for("customer.checkout"))

    free_delivery = compute_free_delivery_context(subtotal, has_items=bool(lines))

    payload = {
        "count": total_quantity,
        "line_count": len(lines),
        "subtotal": float(subtotal),
        "delivery_threshold": float(free_delivery["delivery_threshold"]),
        "delivery_charge": float(free_delivery["delivery_charge"]),
        "amount_to_free_delivery": float(free_delivery["amount_to_free_delivery"]),
        "free_delivery_unlocked": free_delivery["free_delivery_unlocked"],
        "free_delivery_progress": free_delivery["free_delivery_progress"],
        "cart_url": url_for("customer.cart"),
        "checkout_url": checkout_url,
        "items": [
            {
                "name": line["product"].name,
                "variant": line["variant"].name if line["variant"] else "",
                "quantity": line["quantity"],
                "line_total": float(line["line_total"]),
                "image": line["image"],
            }
            for line in lines[:3]
        ],
    }

    if added_item:
        payload["added_item"] = {
            "name": added_item["product"].name,
            "variant": added_item["variant"].name if added_item["variant"] else "",
            "quantity": added_item["quantity"],
            "line_total": float(added_item["line_total"]),
            "image": added_item["image"],
        }

    return payload


def current_table_menu_context():
    table_payload = session.get("table_menu")
    if not isinstance(table_payload, dict):
        return None
    session_token = table_payload.get("session_token")
    if not session_token:
        return None
    try:
        menu_session = get_container().table_qr_service.validate_session(session_token)
    except ValidationError:
        session.pop("table_menu", None)
        session.modified = True
        return None
    return {
        "session": menu_session,
        "table": menu_session.table,
        "branch": menu_session.branch,
    }


def create_order_payment_link(order):
    return PaymentLink.create_pending(
        user_id=order.user_id,
        order_id=order.id,
        purpose="ORDER",
        title=f"Payment for Order #{order.order_number}",
        amount=order.total,
        payment_method=order.payment_method,
        success_url=url_for("customer.order_detail", order_id=order.id),
        cancel_url=url_for("customer.order_detail", order_id=order.id),
        notes="Gateway integration pending. Do not mark this payment as completed until the payment provider is connected.",
    )


def create_subscription_payment_link(plan, price, discount_pct, days):
    return PaymentLink.create_pending(
        user_id=current_user.id,
        purpose="SUBSCRIPTION",
        title=f"{plan.title()} Sweet Club Membership",
        amount=Decimal(str(price)),
        payment_method="CARD",
        subscription_plan=plan,
        subscription_discount_pct=Decimal(str(discount_pct)),
        subscription_duration_days=days,
        success_url=url_for("customer.subscription"),
        cancel_url=url_for("customer.subscription"),
        notes="Membership stays inactive until the payment gateway confirms a successful payment.",
    )


def send_gift_card_email(card, recipient_email):
    if not recipient_email:
        return
    try:
        from tasks.messaging import send_email

        html = render_template("customer/gift_card_email.html", card=card)
        text = (
            f"Your SweetCrumbs gift card code is {card.code}. "
            f"Balance: ₹{Decimal(str(card.current_balance or 0)):.2f}"
        )
        send_email.delay(recipient_email, "Your SweetCrumbs Gift Card", html, text)
    except Exception:
        current_app.logger.exception(
            "gift_card_email_failed gift_card_id=%s", getattr(card, "id", None)
        )


# ────────────────────────────────────────
# HOME
# ────────────────────────────────────────
@customer_bp.route("/")
def home():
    try:
        featured = (
            Product.query.filter_by(is_featured=True, is_active=True).limit(8).all()
        )
        enrich_products(featured)
        categories = Category.query.all()
        best_sellers, has_sales = get_home_bestsellers(limit=8)
        fresh_bakes = get_home_fresh_bakes(
            limit=8, exclude_ids=[product.id for product in best_sellers]
        )
        for product in {p.id: p for p in featured + best_sellers}.values():
            choices = product.variants.all()
            priced = [(get_container().pricing_service.resolve_product_price(product, v)["price"], v)
                      for v in choices if v.stock > 0]
            product.card_price, product.card_variant = min(priced, key=lambda pair: pair[0]) if priced else (product.base_price, None)
            product.multiple_sizes = len(choices) > 1
        celebrations = get_home_celebrations(limit=6)
        offers = get_home_offers(limit=3)
        reviews = get_home_reviews(limit=3)
    except SQLAlchemyError:
        db.session.rollback()
        featured = []
        categories = []
        best_sellers = []
        has_sales = False
        fresh_bakes = []
        celebrations = []
        offers = []
        reviews = []
    occasions = ["Birthday", "Wedding", "Anniversary", "Baby Shower", "Corporate"]
    return render_template(
        "customer/home.html",
        featured=featured,
        categories=categories,
        occasions=occasions,
        best_sellers=best_sellers,
        has_sales=has_sales,
        fresh_bakes=fresh_bakes,
        celebrations=celebrations,
        offers=offers,
        reviews=reviews,
    )


# ────────────────────────────────────────
# PRODUCTS
# ────────────────────────────────────────
@customer_bp.get("/delivery-availability")
def delivery_availability():
    pin = request.args.get("pincode", "").strip()
    if not re.fullmatch(r"[0-9]{6}", pin):
        return jsonify(message="Enter a six-digit pincode."), 400
    result = get_container().delivery_zone_service.check_serviceability(pincode=pin, coverage_only=True)
    if result.serviceable:
        message = "Delivery is available for this pincode."
    elif result.rule_source == "unresolved_location":
        message = "We need your exact address to confirm delivery for this pincode."
    else:
        message = "Delivery is currently unavailable for this pincode."
    return jsonify(serviceable=result.serviceable, message=message, pickup_available=result.pickup_available)


@customer_bp.route("/products")
def products():
    q = request.args.get("q", "")
    cat_id = request.args.get("category", type=int)
    eggless = request.args.get("eggless", type=int)
    min_price = request.args.get("min_price", type=float)
    max_price = request.args.get("max_price", type=float)
    occasion = request.args.get("occasion", "")
    sort = request.args.get("sort", "recommended")
    page, per_page = page_args(default_per_page=24, max_per_page=48)

    needed_by = request.args.get("needed_by", "").strip()
    lead_hours = None
    if needed_by:
        now = utcnow()
        lead_hours = -1
        try:
            target = date.fromisoformat(needed_by)
        except ValueError:
            target = None
        if target and target >= now.date():
            container = get_container()
            slots = container.slot_service
            schedule = container.delivery_schedule_service
            branch = current_app.config.get("DEFAULT_BRANCH_ID")
            zone = container.delivery_zone_service
            pickup_enabled, delivery_enabled = zone.fulfillment_enabled(branch)
            starts = []
            if pickup_enabled:
                starts.extend(slots.scheduled_datetime_for_selection(target, label)
                              for label in slots.get_available_slots(target, now=now))
            if delivery_enabled and not schedule.is_closed(branch, target):
                if schedule.has_configured_slots(branch):
                    starts.extend(datetime.combine(target, slot.start_time)
                                  for slot in schedule.available_slots(branch, target, now=now))
                else:
                    starts.extend(slots.scheduled_datetime_for_selection(target, label)
                                  for label in slots.get_available_slots(target, now=now, lead_minutes=0))
            if starts:
                lead_hours = (max(starts) - now).total_seconds() / 3600

    pagination = get_customer_products_page(
        {
            "q": q,
            "category": cat_id,
            "eggless": eggless,
            "min_price": min_price,
            "max_price": max_price,
            "occasion": occasion,
            "lead_hours": lead_hours,
            "sort": sort,
            "customer_id": current_user.id if current_user.is_authenticated else None,
        },
        page,
        per_page,
    )
    if current_user.is_authenticated and q:
        try:
            get_container().mcp_context_service.record_customer_activity(
                user_id=current_user.id,
                event_type="search",
                query_text=q,
                metadata={"sort": sort, "category_id": cat_id},
                request_obj=request,
            )
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
    categories = Category.query.all()

    def page_url(page_number):
        args = request.args.to_dict(flat=True)
        args["page"] = page_number
        return url_for("customer.products", **args)

    return render_template(
        "customer/products.html",
        products=pagination.items,
        pagination=pagination,
        categories=categories,
        q=q,
        cat_id=cat_id,
        eggless=eggless,
        min_price=min_price,
        max_price=max_price,
        occasion=occasion,
        sort=sort,
        page_url=page_url,
    )


@customer_bp.route("/menu/<token>")
def table_menu(token):
    try:
        table = get_container().table_qr_service.validate_token(token)
        menu_session = get_container().table_qr_service.open_session(
            table,
            user_id=current_user.id if current_user.is_authenticated else None,
        )
        session["table_menu"] = {
            "table_id": table.id,
            "branch_id": table.branch_id,
            "session_token": menu_session.session_token,
        }
        get_container().table_qr_service.record_scan(
            table,
            menu_session,
            ip_address=request.headers.get("X-Forwarded-For", request.remote_addr),
            user_agent=request.headers.get("User-Agent", ""),
        )
        get_container().conversion_service.record_event(
            "qr_menu_opened",
            user_id=current_user.id if current_user.is_authenticated else None,
            consent_required=False,
            event_id=f"qr-open-{menu_session.session_token}",
            table_id=table.id,
            branch_id=table.branch_id,
            metadata={
                "table_label": table.display_name,
                "dining_area": table.area.name if table.area else "",
                "branch_id": table.branch_id,
            },
        )
        db.session.commit()
    except ValidationError as exc:
        db.session.rollback()
        categories = Category.query.all()
        return render_template(
            "customer/table_menu_invalid.html",
            message=str(exc),
            categories=categories,
        ), 404

    products = (
        Product.query.filter_by(is_active=True)
        .order_by(Product.category_id.asc(), Product.name.asc())
        .all()
    )
    enrich_products(products)
    categories = Category.query.order_by(Category.name.asc()).all()
    return render_template(
        "customer/table_menu.html",
        table=table,
        table_session=menu_session,
        products=products,
        categories=categories,
    )


@customer_bp.route("/product/<int:product_id>")
def product_detail(product_id):
    product = Product.query.filter_by(id=product_id, is_active=True).first_or_404()
    if current_user.is_authenticated:
        try:
            container = get_container()
            container.mcp_context_service.record_customer_activity(
                user_id=current_user.id,
                event_type="product_view",
                product_id=product.id,
                metadata={
                    "product_name": product.name,
                    "category": product.category.name if product.category else "",
                },
                request_obj=request,
            )
            container.ai_assistant_service.maybe_create_recommendation_notification(
                current_user.id,
                product,
            )
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
    enrich_products([product])
    variants = product.variants.order_by((ProductVariant.stock > 0).desc(), ProductVariant.price, ProductVariant.id).all()
    photos_only = request.args.get("photos") == "1"
    review_query = product.reviews.order_by(Review.created_at.desc())
    reviews = (review_query.filter(Review.photo_url.isnot(None)) if photos_only else review_query).all()
    review_sizes = []
    in_wish = False
    can_review_product = False
    current_review = None
    if current_user.is_authenticated:
        in_wish = (
            Wishlist.query.filter_by(
                user_id=current_user.id, product_id=product_id
            ).first()
            is not None
        )
        if has_role(current_user, "customer"):
            current_review = Review.query.filter_by(
                product_id=product_id,
                user_id=current_user.id,
            ).first()
            purchases = delivered_review_items(current_user.id, product_id).all()
            can_review_product = bool(purchases)
            seen_sizes = set()
            for purchase in purchases:
                if purchase.ordered_size and purchase.ordered_size not in seen_sizes:
                    review_sizes.append(purchase)
                    seen_sizes.add(purchase.ordered_size)

    # ML Recommendations & Related
    related = []
    from models import cache

    rec_ids = cache.get(f"recommendations_{product_id}")
    if rec_ids:
        # Maintain ML ordering
        unsorted_related = Product.query.filter(
            Product.id.in_(rec_ids), Product.id != product_id, Product.is_active == True, Product.variants.any(ProductVariant.stock > 0)
        ).all()
        related = sorted(unsorted_related, key=lambda x: rec_ids.index(x.id))

    if len(related) < 4:
        from sqlalchemy import func

        fallback = (
            Product.query.filter(
                Product.category_id == product.category_id,
                Product.id != product.id,
                Product.variants.any(ProductVariant.stock > 0),
                Product.id.notin_([r.id for r in related] + [0]),
                Product.is_active == True,
            )
            .order_by(func.random())
            .limit(4 - len(related))
            .all()
        )
        related.extend(fallback)

    if len(related) < 4:
        related.extend(Product.query.filter(Product.is_active.is_(True),
            Product.id.notin_([product.id] + [r.id for r in related]),
            Product.variants.any(ProductVariant.stock > 0)).limit(4 - len(related)).all())
    enrich_products(related)

    return render_template(
        "customer/product_detail.html",
        product=product,
        variants=variants,
        reviews=reviews,
        photos_only=photos_only,
        review_sizes=review_sizes,
        in_wish=in_wish,
        related=related,
        preparation_steps=split_preparation_steps(product.preparation),
        can_review_product=can_review_product,
        current_review=current_review,
    )


# ────────────────────────────────────────
# CART
# ────────────────────────────────────────
@customer_bp.post("/product/<int:product_id>/notify")
@login_required
def request_restock(product_id):
    from models.product import RestockRequest
    from sqlalchemy.exc import IntegrityError
    variant = ProductVariant.query.filter_by(product_id=product_id, id=request.form.get("variant_id", type=int)).first_or_404()
    if not variant.product.is_active:
        abort(404)
    if variant.stock > 0:
        flash("This size is available now.", "info")
    else:
        key = (current_user.id, variant.id)
        if not db.session.get(RestockRequest, key):
            db.session.add(RestockRequest(user_id=current_user.id, variant_id=variant.id))
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                if not db.session.get(RestockRequest, key):
                    raise
        flash(f"We’ll notify you in your account when {variant.name} is available.", "success")
    return redirect(url_for("customer.product_detail", product_id=product_id))


@customer_bp.post("/cart/preferences")
def cart_preferences():
    if "offer" in request.form:
        code = request.form["offer"].strip().upper()
        if code and Coupon.query.filter_by(code=code).first():
            session["cart_offer"] = code
        else:
            session.pop("cart_offer", None)
    method = request.form.get("method")
    if method == "PICKUP" and not get_container().delivery_zone_service.fulfillment_enabled()[0]:
        flash("Store pickup is currently unavailable.", "warning")
    elif method in {"PICKUP", "DELIVERY"}:
        session["cart_method"] = method
    return redirect(url_for("customer.cart"))


def cart_estimate(subtotal, delivery_charge):
    method = "DINE_IN" if current_table_menu_context() else session.get("cart_method", "DELIVERY")
    pickup_enabled, _ = get_container().delivery_zone_service.fulfillment_enabled()
    if method == "PICKUP" and not pickup_enabled:
        session.pop("cart_method", None)
        method = "DELIVERY"
    fee = delivery_charge if method == "DELIVERY" else Decimal("0")
    code = session.get("cart_offer", "")
    offer = get_container().payment_service.validate_coupon(code, subtotal, user=current_user) if code else {}
    if code and current_user.is_authenticated:
        restriction = get_container().customer_risk_service.promotion_error(current_user)
        if restriction:
            offer = {"valid": False, "message": str(restriction)}
    saving = min(subtotal, Decimal(str(offer.get("discount", 0))))
    return dict(method=method, pickup_enabled=pickup_enabled, offer=offer, saving=saving, charge=fee, total=subtotal - saving + fee)


@customer_bp.route("/cart")
def cart():
    items = get_cart_lines(current_user.id if current_user.is_authenticated else None)
    subtotal, total_quantity = calculate_cart_totals(items)
    free_delivery = compute_free_delivery_context(subtotal, has_items=bool(items))
    return render_template(
        "customer/cart.html",
        estimate=cart_estimate(subtotal, free_delivery["delivery_charge"]),
        items=items,
        subtotal=subtotal,
        total_quantity=total_quantity,
        delivery_charge=free_delivery["delivery_charge"],
        delivery_threshold=free_delivery["delivery_threshold"],
        delivery_fee=free_delivery["delivery_fee"],
        amount_to_free_delivery=free_delivery["amount_to_free_delivery"],
        free_delivery_unlocked=free_delivery["free_delivery_unlocked"],
        free_delivery_progress=free_delivery["free_delivery_progress"],
        alternative_options=storefront_alternatives() if current_user.is_authenticated else [],
        message_max_length=min(120, current_app.config.get("CUSTOM_CAKE_MESSAGE_MAX_LENGTH", 60)),
    )


def storefront_alternatives():
    return (
        ProductVariant.query.join(Product)
        .filter(Product.is_active.is_(True), ProductVariant.stock > 0)
        .order_by(Product.name, ProductVariant.name, ProductVariant.id)
        .all()
    )


@customer_bp.post("/cart/cake-messages")
def save_cart_cake_messages():
    editing_checkout = request.form.get("return_to") == "checkout" and current_user.is_authenticated
    try:
        if current_user.is_authenticated:
            item = Cart.query.filter_by(
                id=request.form.get("cart_id", type=int), user_id=current_user.id
            ).with_for_update().first_or_404()
            if not (item.custom_design_id or item.product.accepts_cake_message):
                abort(400)
            item.cake_messages = celebration_service.submitted_cake_messages(request.form, item.quantity)
            messages = item.cake_messages
            db.session.commit()
        else:
            load_guest_cart_lines()
            entries = session.get("guest_cart", [])
            variant_id = request.form.get("variant_id", type=int)
            entry = next((row for row in entries if row["variant_id"] == variant_id), None)
            if not entry or not db.session.get(Product, entry["product_id"]).accepts_cake_message:
                abort(404)
            entry["cake_messages"] = celebration_service.submitted_cake_messages(
                request.form, entry["quantity"]
            )
            set_guest_cart(entries)
            messages = entry["cake_messages"]
        if wants_json_response():
            return jsonify(ok=True, messages=messages)
        flash("Cake messages saved.", "success")
    except ValidationError as exc:
        if wants_json_response():
            return jsonify(ok=False, message=str(exc)), 400
        flash(str(exc), "warning")
    return redirect(url_for("customer.checkout" if editing_checkout else "customer.cart"))


@customer_bp.post("/cart/<int:cart_id>/unavailable-choice")
@login_required
def save_cart_unavailable_choice(cart_id):
    item = Cart.query.filter_by(id=cart_id, user_id=current_user.id).with_for_update().first_or_404()
    try:
        item.unavailable_choice = celebration_service.unavailable_choice(
            request.form, original_variant_id=item.variant_id, quantity=item.quantity,
            branch_id=current_app.config.get("DEFAULT_BRANCH_ID"),
        )
        db.session.commit()
        flash("Your instruction has been saved for this item.", "success")
    except ValidationError as exc:
        flash(str(exc), "warning")
    return redirect(url_for("customer.cart"))


@customer_bp.route("/gift-cards", methods=["GET", "POST"])
@login_required
def gift_cards():
    if request.method == "POST":
        try:
            error = get_container().customer_risk_service.gift_card_purchase_error(
                current_user
            )
            if error:
                raise ValidationError(error)
        except ValidationError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("customer.gift_cards"))
        amount = request.form.get("amount", "0")
        recipient_email = (
            request.form.get("recipient_email") or current_user.email or ""
        ).strip()
        message = (request.form.get("message") or "").strip()
        try:
            with db.session.begin_nested():
                card = get_container().gift_card_service.issue(
                    amount=amount,
                    purchased_by_user_id=current_user.id,
                    recipient_email=recipient_email,
                    message=message,
                    actor_id=current_user.id,
                    reason="online_gift_card_purchase",
                )
            db.session.commit()
        except ValidationError as exc:
            db.session.rollback()
            flash(str(exc), "danger")
            return redirect(url_for("customer.gift_cards"))

        send_gift_card_email(card, recipient_email)
        flash(
            f"Gift card {card.code} created for ₹{Decimal(str(card.initial_value)):.2f}.",
            "success",
        )
        return redirect(url_for("customer.gift_cards"))

    owner_email = (current_user.email or "").strip().lower()
    cards = (
        GiftCard.query.filter(
            or_(
                GiftCard.purchased_by_user_id == current_user.id,
                func.lower(GiftCard.recipient_email) == owner_email,
            )
        )
        .order_by(GiftCard.issued_at.desc(), GiftCard.id.desc())
        .all()
    )
    available_balance = sum(
        Decimal(str(card.current_balance or 0))
        for card in cards
        if card.status == "active"
    )
    return render_template(
        "customer/gift_cards.html",
        cards=cards,
        available_balance=available_balance,
    )


@customer_bp.route("/cart/add", methods=["POST"])
def add_to_cart():
    product_id = request.form.get("product_id", type=int)
    variant_id = request.form.get("variant_id", type=int)
    quantity = max(request.form.get("quantity", 1, type=int) or 1, 1)

    product = Product.query.filter_by(id=product_id, is_active=True).first_or_404()
    variant = resolve_product_variant(product, variant_id)

    if not variant or variant.stock < quantity:
        if wants_json_response():
            return jsonify({"ok": False, "message": "Insufficient stock."}), 400
        flash("Insufficient stock!", "danger")
        return redirect(request.referrer or url_for("customer.products"))

    if current_user.is_authenticated:
        existing = Cart.query.filter_by(
            user_id=current_user.id,
            product_id=product_id,
            variant_id=variant.id,
        ).first()

        if existing:
            existing.quantity = min(existing.quantity + quantity, variant.stock)
            cart_item = existing
        else:
            cart_item = Cart(
                user_id=current_user.id,
                product_id=product_id,
                variant_id=variant.id,
                quantity=quantity,
            )
            db.session.add(cart_item)
        db.session.commit()
        added_item = serialize_cart_line(
            product, variant, cart_item.quantity, cart_id=cart_item.id
        )
        summary_user_id = current_user.id
    else:
        added_item = upsert_guest_cart_item(product, variant, quantity)
        summary_user_id = None

    if wants_json_response():
        payload = build_cart_summary(summary_user_id, added_item=added_item)
        payload["ok"] = True
        payload["message"] = f"{product.name} added to cart."
        return jsonify(payload)

    if current_user.is_authenticated:
        flash(f"{product.name} added to cart! 🛒", "success")
    else:
        flash(
            f"{product.name} added to cart. Sign in when you are ready to checkout.",
            "success",
        )
    return redirect(request.referrer or url_for("customer.cart"))


@customer_bp.route("/cart/update", methods=["POST"])
def update_cart():
    quantity = max(request.form.get("quantity", type=int) or 1, 1)
    updated_line = None

    if current_user.is_authenticated:
        cart_id = request.form.get("cart_id", type=int)
        item = Cart.query.filter_by(id=cart_id, user_id=current_user.id).first_or_404()
        if quantity < 1:
            db.session.delete(item)
        else:
            if item.custom_design_id or item.box_contents:
                quantity = item.quantity
            item.quantity = min(quantity, max(int(item.variant.stock or 0), 1)) if item.variant else quantity
            if item.cake_messages is not None:
                item.cake_messages = item.cake_messages[:item.quantity]
        db.session.commit()
        if quantity >= 1:
            variant = item.variant or resolve_product_variant(
                item.product, item.variant_id
            )
            updated_line = serialize_cart_line(
                product=item.product,
                variant=variant,
                quantity=item.quantity,
                cart_id=item.id,
                is_guest=False,
                custom_design=item.custom_design,
                cake_messages=item.cake_messages,
                box_contents=item.box_contents,
            )
        summary_user_id = current_user.id
    else:
        product_id = request.form.get("product_id", type=int)
        variant_id = request.form.get("variant_id", type=int) or 0
        update_guest_cart_item(product_id, variant_id, quantity)
        summary_user_id = None
        updated_line = next(
            (
                line
                for line in get_cart_lines(None)
                if line["product_id"] == product_id
                and (line["variant_id"] or 0) == variant_id
            ),
            None,
        )

    if wants_json_response():
        lines = get_cart_lines(summary_user_id)
        subtotal, total_quantity = calculate_cart_totals(lines)
        free_delivery = compute_free_delivery_context(subtotal, has_items=bool(lines))
        estimate = cart_estimate(subtotal, free_delivery["delivery_charge"])
        payload = {
            "offer_message": estimate["offer"].get("message", ""),
            "offer_saving": float(estimate["saving"]),
            "ok": True,
            "count": total_quantity,
            "line_count": len(lines),
            "subtotal": float(subtotal),
            "delivery_charge": float(estimate["charge"]),
            "grand_total": float(estimate["total"]),
            "empty": len(lines) == 0,
            "delivery_threshold": float(free_delivery["delivery_threshold"]),
            "amount_to_free_delivery": float(free_delivery["amount_to_free_delivery"]),
            "free_delivery_unlocked": free_delivery["free_delivery_unlocked"],
            "free_delivery_progress": free_delivery["free_delivery_progress"],
        }
        if updated_line:
            payload["item"] = {
                "quantity": updated_line["quantity"],
                "line_total": float(updated_line["line_total"]),
                "max_qty": int(updated_line["max_qty"]),
                "cake_messages": updated_line["cake_messages"],
            }
        return jsonify(payload)

    return redirect(url_for("customer.cart"))


@customer_bp.route("/cart/remove/<int:cart_id>")
def remove_from_cart(cart_id):
    if current_user.is_authenticated:
        item = Cart.query.filter_by(id=cart_id, user_id=current_user.id).first_or_404()
        db.session.delete(item)
        db.session.commit()
    else:
        product_id = request.args.get("product_id", type=int)
        variant_id = request.args.get("variant_id", type=int) or 0
        update_guest_cart_item(product_id, variant_id, 0)
    flash("Item removed from cart.", "info")
    return redirect(url_for("customer.cart"))


# ────────────────────────────────────────
# WISHLIST
# ────────────────────────────────────────
@customer_bp.route("/wishlist")
@login_required
def wishlist():
    page, per_page = page_args(default_per_page=12, max_per_page=24)
    pagination = get_customer_wishlist_page(current_user.id, page, per_page)
    return render_template(
        "customer/wishlist.html", items=pagination.items, pagination=pagination
    )


@customer_bp.route("/wishlist/toggle/<int:product_id>")
@login_required
def toggle_wishlist(product_id):
    db.get_or_404(Product, product_id)
    item = Wishlist.query.filter_by(
        user_id=current_user.id, product_id=product_id
    ).first()
    if item:
        db.session.delete(item)
        flash("Removed from wishlist.", "info")
    else:
        db.session.add(Wishlist(user_id=current_user.id, product_id=product_id))
        flash("Added to wishlist! ❤️", "success")
    db.session.commit()
    return redirect(request.referrer or url_for("customer.wishlist"))


# ────────────────────────────────────────
# CUSTOM CAKE DESIGNER
# ────────────────────────────────────────
def ensure_custom_cake_product():
    """Return (creating if needed) the hidden product that anchors custom cakes.

    Custom cakes are not stock products, so a single inactive product row is
    reused so cart/order lines keep a valid ``product_id``.
    """
    name = current_app.config.get(
        "CUSTOM_CAKE_PRODUCT_NAME", "Custom Cake (Designed)"
    )
    product = Product.query.filter_by(name=name).first()
    if product is None:
        category = Category.query.filter_by(name="Cakes").first()
        product = Product(
            name=name,
            description="A cake configured by the customer with the Cake Designer.",
            base_price=Decimal("0"),
            is_active=False,
            is_featured=False,
            category_id=category.id if category else None,
        )
        db.session.add(product)
        db.session.flush()
    return product


@customer_bp.route("/custom-cake")
def custom_cake():
    draft = None
    draft_quote = None
    draft_error = None
    drafts = []
    saved_designs = []
    if current_user.is_authenticated:
        drafts = CakeDesign.query.filter_by(
            user_id=current_user.id, status="SAVED"
        ).order_by(CakeDesign.id.desc()).all()
        if "draft" in request.args:
            draft = CakeDesign.query.filter_by(
                id=request.args.get("draft", type=int), user_id=current_user.id, status="SAVED",
            ).first_or_404()
        for saved in drafts:
            quote, error = preview_cake_design(saved)
            saved_designs.append({"draft": saved, "quote": quote, "error": error})
            if draft and saved.id == draft.id:
                draft_quote, draft_error = quote, error
    max_lead = int(current_app.config.get("CUSTOM_CAKE_MAX_LEAD_DAYS", 30))
    return render_template(
        "customer/custom_cake.html",
        options=cake_design_service.get_options(),
        draft=draft,
        saved_designs=saved_designs,
        draft_quote=draft_quote,
        draft_error=draft_error,
        earliest_date=cake_design_service.earliest_date(),
        max_date=date.today() + timedelta(days=max_lead),
        message_max_length=current_app.config.get(
            "CUSTOM_CAKE_MESSAGE_MAX_LENGTH", 60
        ),
    )


@customer_bp.route("/custom-cake/add", methods=["POST"])
@login_required
def add_custom_cake():
    try:
        fields = cake_design_service.resolve_design(request.form)
    except ValidationError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("customer.custom_cake"))

    try:
        product = ensure_custom_cake_product()
        design = CakeDesign(user_id=current_user.id, status="DRAFT", **fields)
        db.session.add(design)
        db.session.flush()
        db.session.add(Cart(
            user_id=current_user.id,
            product_id=product.id,
            custom_design_id=design.id,
            quantity=1,
            cake_messages=[design.message or ""],
        ))
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        flash("Sorry, we could not save that cake design. Please try again.", "danger")
        return redirect(url_for("customer.custom_cake"))

    flash("Your custom cake has been added to the bag.", "success")
    return redirect(url_for("customer.cart"))


def design_form_values(design):
    return {
        "size": design.size_key,
        "flavour": design.flavour_key,
        "frosting": design.frosting_key,
        "design": design.design_key,
        "eggless": design.eggless,
        "message": design.message,
        "required_date": design.required_date,
    }


def preview_cake_design(design):
    values = design_form_values(design)
    try:
        return cake_design_service.resolve_design(values), None
    except ValidationError as exc:
        values["required_date"] = cake_design_service.earliest_date()
        try:
            return cake_design_service.resolve_design(values), str(exc)
        except ValidationError:
            return None, str(exc)


@customer_bp.post("/custom-cake/drafts")
@login_required
def save_cake_draft():
    draft_id = request.form.get("draft_id", type=int)
    draft = (
        CakeDesign.query.filter_by(
            id=draft_id, user_id=current_user.id, status="SAVED"
        ).first_or_404()
        if draft_id else CakeDesign(user_id=current_user.id, status="SAVED")
    )
    try:
        fields = cake_design_service.resolve_design(request.form)
    except ValidationError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("customer.custom_cake", draft=draft_id))

    for key, value in fields.items():
        setattr(draft, key, value)
    db.session.add(draft)
    db.session.commit()
    flash("Cake design saved.", "success")
    return redirect(url_for("customer.custom_cake", draft=draft.id))


@customer_bp.post("/custom-cake/drafts/<int:draft_id>/share")
@login_required
def share_cake_draft(draft_id):
    draft = CakeDesign.query.filter_by(
        id=draft_id, user_id=current_user.id, status="SAVED"
    ).with_for_update().first_or_404()
    if not draft.share_token:
        draft.share_token = secrets.token_urlsafe(32)
        db.session.commit()
    if wants_json_response():
        return jsonify(ok=True, url=url_for("customer.shared_cake_draft", token=draft.share_token, _external=True))
    return redirect(url_for("customer.custom_cake", draft=draft.id))


@customer_bp.get("/custom-cake/shared/<token>")
def shared_cake_draft(token):
    draft = CakeDesign.query.filter_by(share_token=token, status="SAVED").first_or_404()
    quote, availability_error = preview_cake_design(draft)
    return render_template(
        "customer/shared_cake_design.html", draft=draft, quote=quote,
        availability_error=availability_error,
    )


@customer_bp.route("/celebration-box", methods=["GET", "POST"])
def celebration_box():
    options = celebration_service.box_options()
    option_prices = [
        (variant, get_container().pricing_service.resolve_product_price(variant.product, variant)["price"])
        for variant in options
    ]
    prefilled_contents = {}
    prefilled_size = 6
    missing_flavours = []
    previous_order_id = request.args.get("reorder", type=int)
    group = request.args.get("box")
    if previous_order_id and group and current_user.is_authenticated:
        previous = Order.query.filter_by(id=previous_order_id, user_id=current_user.id).first_or_404()
        rows = previous.items.filter_by(box_group=group).all()
        if not rows:
            abort(404)
        prefilled_size = sum(row.quantity for row in rows)
        options_by_id = {variant.id: variant for variant in options}
        for row in rows:
            variant = options_by_id.get(row.variant_id)
            if row.shortage_refunded or not variant or variant.stock < row.quantity:
                missing_flavours.append(row.product_name)
            else:
                key = str(variant.id)
                available = max(0, variant.stock - prefilled_contents.get(key, 0))
                prefilled_contents[key] = prefilled_contents.get(key, 0) + min(available, row.quantity)
                if available < row.quantity:
                    missing_flavours.append(row.product_name)
    if request.method == "POST":
        if not current_user.is_authenticated:
            return redirect(url_for("auth.login", next=url_for("customer.celebration_box")))
        size = request.form.get("box_size", type=int)
        contents = {}
        valid = True
        for variant in options:
            quantity = request.form.get(f"quantity_{variant.id}", 0, type=int)
            if quantity < 0 or quantity > variant.stock:
                valid = False
            if quantity > 0:
                contents[str(variant.id)] = quantity
        if not valid or size not in {6, 12} or sum(contents.values()) != size:
            flash("Fill all 6 or 12 spaces using the available flavours.", "warning")
        else:
            name = "Celebration Box"
            product = Product.query.filter_by(name=name, is_active=False).first()
            if product is None:
                product = Product(name=name, base_price=0, is_active=False)
                db.session.add(product)
                db.session.flush()
            db.session.add(Cart(
                user_id=current_user.id, product_id=product.id, quantity=1, box_contents=contents,
            ))
            db.session.commit()
            flash("Celebration box added to your cart.", "success")
            return redirect(url_for("customer.cart"))
    return render_template(
        "customer/celebration_box.html", option_prices=option_prices, prefilled_size=prefilled_size,
        prefilled_contents=prefilled_contents, missing_flavours=missing_flavours,
    )


def prepare_checkout_lines(cart_items):
    order_service = get_container().order_service
    lines = []
    display = []
    box_number = 0
    for item in cart_items:
        cart_line = serialize_cart_line(
            item.product, item.variant, item.quantity, cart_id=item.id,
            custom_design=item.custom_design, cake_messages=item.cake_messages,
            unavailable_choice=item.unavailable_choice, box_contents=item.box_contents,
        )
        if item.box_contents:
            box_number += 1
            for component in cart_line["box_components"]:
                variant = component["variant"]
                if not variant or not variant.product.pastry_box_flavour:
                    raise ValidationError("A celebration box flavour is unavailable. Please rebuild your box.")
                line = order_service.build_line_from_variant(variant, component["quantity"], component["price"])
                line.box_group = str(box_number)
                line.unavailable_choice = item.unavailable_choice
                lines.append(line)
        else:
            design = item.custom_design
            if design:
                quote, error = preview_cake_design(design)
                if error:
                    raise ValidationError(f"Custom cake: {error}")
                cart_line["price"] = quote["unit_price"]
                cart_line["line_total"] = quote["unit_price"] * item.quantity
            line = order_service.build_line_from_cart_item(
                item, unit_price=cart_line["price"], custom_design_id=design.id if design else None,
                design_summary=cart_line["display_name"],
            )
            line.cake_messages = cart_line["cake_messages"]
            lines.append(line)
        display.append(cart_line)
    return lines, display


def gift_checkout_details(form):
    name = (form.get("gift_recipient_name") or "").strip()
    email = (form.get("gift_recipient_email") or "").strip()
    note = (form.get("gift_note") or "").strip()
    if not name or len(name) > 120:
        raise ValidationError("Enter the gift recipient’s name.")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or len(email) > 254:
        raise ValidationError("Enter a valid email for the gift delivery update.")
    if len(note) > 500:
        raise ValidationError("The gift note can be up to 500 characters.")
    address_limits = {"address_line1": 255, "address_line2": 255, "city": 100, "phone": 20}
    if any(len(form.get(field) or "") > limit for field, limit in address_limits.items()):
        raise ValidationError("Shorten the gift address or phone number and try again.")
    if not 10 <= len(re.sub(r"[^0-9]", "", form.get("phone") or "")) <= 15:
        raise ValidationError("Enter a valid phone number for the gift recipient.")
    return {"name": name, "email": email, "note": note}


# ────────────────────────────────────────
# CHECKOUT & ORDERS
# ────────────────────────────────────────
@customer_bp.route("/checkout", methods=["GET", "POST"])
@login_required
def checkout():
    cart_items = Cart.query.filter_by(user_id=current_user.id).all()
    if not cart_items:
        flash("Your cart is empty.", "warning")
        return redirect(url_for("customer.cart"))

    if request.method == "POST":
        try:
            get_container().customer_risk_service.ensure_can_purchase(current_user)
        except ValidationError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("customer.cart"))
        try:
            added_addons = apply_checkout_addons(current_user.id, request.form)
            if added_addons:
                db.session.flush()
                cart_items = Cart.query.filter_by(user_id=current_user.id).all()
        except ValidationError as exc:
            db.session.rollback()
            flash(str(exc), "danger")
            return redirect(url_for("customer.checkout"))

    try:
        lines, checkout_lines = prepare_checkout_lines(cart_items)
    except ValidationError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
        return redirect(url_for("customer.cart"))

    subtotal, _ = calculate_cart_totals(checkout_lines)

    # Apply membership discount
    discount = Decimal("0")
    sub = Subscription.query.filter_by(user_id=current_user.id, is_active=True).first()
    if sub and sub.end_date > utcnow():
        discount = (subtotal * sub.discount_pct / 100).quantize(Decimal("0.01"))

    free_delivery = compute_free_delivery_context(subtotal, has_items=bool(cart_items))
    delivery_threshold = free_delivery["delivery_threshold"]
    delivery_fee = free_delivery["delivery_fee"]
    delivery_charge = free_delivery["delivery_charge"]
    finance_service = get_container().finance_service
    gst_rate = finance_service.resolve_active_sales_tax_rate()
    gst_preview = finance_service.calculate_sales_gst(
        subtotal,
        discount=discount,
        rate_percent=gst_rate,
    )
    gst_amount = gst_preview["gst_amount"]
    taxable_amount = gst_preview["taxable_amount"]
    loyalty_balance = current_user.loyalty_points
    loyalty_rules = get_loyalty_config()
    loyalty_preview = calculate_loyalty_redemption(
        max(loyalty_balance, loyalty_rules["LOYALTY_REDEEM_PER"]),
        subtotal,
        None,
    )
    total = subtotal - discount + gst_amount + delivery_charge

    slot_service = get_container().slot_service
    schedule_service = get_container().delivery_schedule_service
    time_slots = current_app.config["TIME_SLOTS"]
    schedule_branch_id = current_app.config.get("DEFAULT_BRANCH_ID")
    delivery_time_slots = time_slots
    if schedule_service.has_configured_slots(schedule_branch_id):
        configured_slots = [slot.label for slot in schedule_service.slots(schedule_branch_id)]
        if configured_slots:
            delivery_time_slots = configured_slots
    pickup_available_slots = slot_service.get_available_slots(utcnow().date())
    pickup_opening_time, pickup_closing_time = slot_service.business_hours_range()
    saved_addresses = get_saved_addresses_for_user(current_user.id)
    checkout_addons = get_container().mcp_context_service.get_checkout_addons(
        cart_items,
        limit=6,
    )
    default_saved_address = next(
        (addr for addr in saved_addresses if addr.is_default),
        saved_addresses[0] if saved_addresses else None,
    )
    dine_in_context = current_table_menu_context()
    selected_address_id = default_saved_address.id if default_saved_address else None
    fulfillment_type = "DINE_IN" if dine_in_context else session.get("cart_method", "DELIVERY")
    if dine_in_context:
        delivery_charge = Decimal("0")
        total = subtotal - discount + gst_amount
    checkout_address = (
        extract_address_payload(
            {},
            fallback_address=default_saved_address,
            default_phone=current_user.phone or "",
        )
        if default_saved_address
        else {
            "label": "Saved Address",
            "address_line1": "",
            "address_line2": "",
            "city": "",
            "pincode": "",
            "phone": current_user.phone or "",
            "latitude": None,
            "longitude": None,
        }
    )

    def render_checkout(error=None, field=None, suggestions=()):
        recovery = None
        if error:
            values = {
                key: [value[:2000] for value in request.form.getlist(key)]
                for key in request.form
                if key not in {"csrf_token", "gift_card_code"}
            }
            recovery = {"error": error, "field": field, "suggestions": suggestions, "values": values}
            if request.form.get("is_gift"):
                values["selected_address_id"] = [""]
            page = render_checkout_page(recovery)
            db.session.rollback()
            return page, 422, {"Cache-Control": "private, no-store"}
        return render_checkout_page()

    def render_checkout_page(recovery=None):
        return render_template(
            "customer/checkout.html",
            checkout_recovery=recovery,
            cart_items=checkout_lines,
            message_max_length=min(120, current_app.config.get("CUSTOM_CAKE_MESSAGE_MAX_LENGTH", 60)),
            subtotal=subtotal,
            discount=discount,
            delivery_charge=delivery_charge,
            gst_rate=gst_rate,
            gst_amount=gst_amount,
            taxable_amount=taxable_amount,
            total=total,
            time_slots=time_slots,
            delivery_time_slots=delivery_time_slots,
            pickup_available_slots=pickup_available_slots,
            pickup_opening_time=pickup_opening_time.strftime("%H:%M"),
            pickup_closing_time=pickup_closing_time.strftime("%H:%M"),
            pickup_buffer_minutes=current_app.config.get("PICKUP_BUFFER_MINUTES", 20),
            has_subscription=bool(sub),
            saved_addresses=saved_addresses,
            selected_address_id=selected_address_id,
            fulfillment_type=fulfillment_type,
            checkout_address=checkout_address,
            loyalty_balance=loyalty_balance,
            loyalty_preview=loyalty_preview,
            loyalty_rules=loyalty_rules,
            delivery_threshold=delivery_threshold,
            delivery_fee=delivery_fee,
            amount_to_free_delivery=free_delivery["amount_to_free_delivery"],
            free_delivery_unlocked=free_delivery["free_delivery_unlocked"],
            free_delivery_progress=free_delivery["free_delivery_progress"],
            earliest_pickup_date=utcnow().date().isoformat(),
            earliest_delivery_date=utcnow().date().isoformat(),
            checkout_addons=checkout_addons,
            dine_in_context=dine_in_context,
        )

    def next_checkout_slots(day, *, pickup=False):
        today = utcnow().date()
        custom_dates = [row.custom_design.required_date for row in cart_items if row.custom_design]
        max_notice = max((
            max(1, line.product.minimum_notice_hours or 24)
            for line in lines if line.product and line.product.preorder_required
        ), default=0)
        first_date = max(day, (utcnow() + timedelta(hours=max_notice)).date(), *custom_dates)
        configured = not pickup and schedule_service.has_configured_slots(schedule_branch_id)
        for offset in range(8):
            candidate = max(today, first_date) + timedelta(days=offset)
            if configured:
                slots = [
                    (slot.label, datetime.combine(candidate, slot.start_time))
                    for slot in schedule_service.available_slots(schedule_branch_id, candidate)
                    if not schedule_service.slot_is_full(
                        schedule_branch_id, slot, candidate, workload=schedule_service.production_workload(lines),
                    )
                ]
            else:
                labels = slot_service.get_available_slots(candidate, lead_minutes=None if pickup else 0)
                slots = [
                    (label, slot_service.scheduled_datetime_for_selection(candidate, selected_slot=label))
                    for label in labels
                ]
            eligible = []
            for label, moment in slots:
                try:
                    validate_preorder_requirements(lines, moment)
                except ValueError:
                    continue
                eligible.append({"date": candidate.isoformat(), "slot": label, "pickup": pickup})
            if eligible:
                return eligible[:3]
        return []

    if request.method == "POST":
        fulfillment_type = (
            (request.form.get("fulfillment_type") or "DELIVERY").strip().upper()
        )
        if fulfillment_type not in {"DELIVERY", "PICKUP", "DINE_IN"}:
            flash(
                "Please choose whether this order is for delivery, pickup, or dine-in.", "danger"
            )
            return redirect(url_for("customer.checkout"))
        if fulfillment_type == "DINE_IN":
            dine_in_context = current_table_menu_context()
            if not dine_in_context:
                flash("Please scan the table QR code again before dine-in checkout.", "danger")
                return redirect(url_for("customer.cart"))

        gift_details = None
        if request.form.get("is_gift"):
            try:
                if fulfillment_type != "DELIVERY":
                    raise ValidationError("Select delivery for a gift order.")
                if request.form.get("payment_method") not in {"UPI", "CARD"}:
                    raise ValidationError("Select an online payment method for a gift order.")
                gift_details = gift_checkout_details(request.form)
            except ValidationError as exc:
                message = str(exc)
                field = (
                    "gift_recipient_email" if "email" in message else
                    "gift_note" if "note" in message else
                    "phone" if "phone" in message else
                    "payment_method" if "payment" in message else "gift_recipient_name"
                )
                return render_checkout(message, field)

        coupon_code = request.form.get("coupon_code", "").strip().upper()
        coupon_discount = Decimal("0")
        loyalty_points_requested = request.form.get("loyalty_points", type=int) or 0
        loyalty_points_applied = 0
        loyalty_discount = Decimal("0")
        risk_service = get_container().customer_risk_service
        if coupon_code and risk_service.promotion_error(current_user):
            flash(
                "Promotional offers are not available for this account.", "warning"
            )
            coupon_code = ""
        if loyalty_points_requested and risk_service.loyalty_error(current_user):
            flash("Loyalty rewards are not available for this account.", "warning")
            return redirect(url_for("customer.checkout"))
        selected_address_id = request.form.get("selected_address_id", type=int)
        selected_saved_address = get_selected_saved_address(
            current_user.id, selected_address_id
        )
        checkout_address = extract_address_payload(
            request.form,
            fallback_address=None if gift_details else selected_saved_address,
            default_phone="" if gift_details else (current_user.phone or ""),
        )
        selected_time_slot = ""
        scheduled_for = None
        order_contact_phone = (
            current_user.phone or checkout_address.get("phone") or ""
        ).strip()
        delivery_target_date = None
        applied_delivery_charge = delivery_charge
        default_branch_id = (
            dine_in_context["branch"].id
            if fulfillment_type == "DINE_IN" and dine_in_context
            else current_app.config.get("DEFAULT_BRANCH_ID")
        )
        serviceability_result = None

        if fulfillment_type == "DELIVERY":
            delivery_date_raw = request.form.get("delivery_date", "").strip()
            try:
                delivery_target_date = datetime.strptime(
                    delivery_date_raw, "%Y-%m-%d"
                ).date()
            except ValueError:
                return render_checkout("Please select a valid delivery date.", "delivery_date")

            try:
                if schedule_service.has_configured_slots(default_branch_id):
                    configured_slot = schedule_service.validate_delivery_slot(
                        default_branch_id,
                        delivery_target_date,
                        request.form.get("time_slot", ""),
                        workload=schedule_service.production_workload(lines),
                    )
                    selected_time_slot = configured_slot.label
                    scheduled_for = datetime.combine(delivery_target_date, configured_slot.start_time)
                else:
                    selected_time_slot = slot_service.validate_delivery_selection(
                        delivery_target_date,
                        request.form.get("time_slot", ""),
                    )
            except ValidationError as exc:
                return render_checkout(str(exc), "time_slot", next_checkout_slots(delivery_target_date))

            address_errors = validate_address_payload(checkout_address)
            if address_errors:
                error = address_errors[0]
                missing_field = next((key for key in ("address_line1", "city", "pincode", "phone") if not checkout_address.get(key)), None)
                field = missing_field or ("phone" if error.startswith("Phone") else "pincode")
                return render_checkout(error, field)

            try:
                serviceability_result = (
                    get_container().delivery_zone_service.validate_delivery(
                        branch_id=default_branch_id,
                        pincode=checkout_address.get("pincode"),
                        latitude=checkout_address.get("latitude"),
                        longitude=checkout_address.get("longitude"),
                        order_subtotal=subtotal,
                        address_line1=checkout_address.get("address_line1"),
                        address_line2=checkout_address.get("address_line2"),
                        city=checkout_address.get("city"),
                    )
                )
            except ValidationError as exc:
                return render_checkout(str(exc), "pincode")
            applied_delivery_charge = Decimal(
                str(serviceability_result.delivery_fee or 0)
            ).quantize(Decimal("0.01"))

            order_contact_phone = (
                checkout_address.get("phone") or current_user.phone or ""
            ).strip()
            if scheduled_for is None:
                scheduled_for = slot_service.scheduled_datetime_for_selection(
                    delivery_target_date, selected_slot=selected_time_slot,
                )
        elif fulfillment_type == "PICKUP":
            pickup_date_raw = request.form.get("pickup_date", "").strip()
            custom_pickup_time = request.form.get("custom_pickup_time", "").strip()
            pickup_phone = (
                request.form.get("pickup_phone") or current_user.phone or ""
            ).strip()
            if not pickup_phone:
                return render_checkout("Please provide a phone number for pickup updates.", "pickup_phone")
            try:
                delivery_target_date = datetime.strptime(
                    pickup_date_raw, "%Y-%m-%d"
                ).date()
            except ValueError:
                return render_checkout("Please choose a valid pickup date.", "pickup_date")

            try:
                selected_time_slot = slot_service.validate_pickup_selection(
                    delivery_target_date,
                    selected_slot=request.form.get("pickup_slot", ""),
                    custom_time=custom_pickup_time,
                )
                scheduled_for = slot_service.scheduled_datetime_for_selection(
                    delivery_target_date,
                    selected_slot=request.form.get("pickup_slot", ""),
                    custom_time=custom_pickup_time,
                )
            except ValidationError as exc:
                field = "custom_pickup_time" if custom_pickup_time else "pickup_slot"
                return render_checkout(str(exc), field, next_checkout_slots(delivery_target_date, pickup=True))

            order_contact_phone = pickup_phone
            applied_delivery_charge = Decimal("0")
        else:
            table = dine_in_context["table"]
            delivery_target_date = utcnow().date()
            selected_time_slot = "Dine-in"
            scheduled_for = utcnow()
            order_contact_phone = (
                request.form.get("dine_in_phone") or current_user.phone or ""
            ).strip()
            applied_delivery_charge = Decimal("0")

        try:
            validate_preorder_requirements(lines, scheduled_for)
            for item in cart_items:
                if item.custom_design and (
                    fulfillment_type == "DINE_IN" or delivery_target_date < item.custom_design.required_date
                ):
                    raise ValueError("Choose a fulfillment date on or after your custom cake’s required date.")
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("customer.checkout"))

        if coupon_code:
            coupon = Coupon.query.filter_by(code=coupon_code).first()
            prior_order_count = Order.query.filter_by(user_id=current_user.id).count()
            prior_coupon_uses = Order.query.filter_by(
                user_id=current_user.id,
                coupon_code=coupon_code,
            ).count()
            eligibility_message = (
                coupon.eligibility_message(prior_order_count) if coupon else None
            )
            if (
                coupon
                and coupon.is_valid()
                and subtotal >= coupon.min_order_value
                and eligibility_message is None
                and prior_coupon_uses < int(coupon.per_user_limit or 1)
            ):
                if coupon.discount_type == "percentage":
                    coupon_discount = (subtotal * coupon.discount_value / 100).quantize(
                        Decimal("0.01")
                    )
                else:
                    coupon_discount = coupon.discount_value
                coupon_discount = min(coupon_discount, subtotal - discount)
                coupon.used_count += 1
            elif coupon_code:
                flash(
                    eligibility_message or "Invalid or expired coupon code.",
                    "warning",
                )
                if coupon and prior_coupon_uses >= int(coupon.per_user_limit or 1):
                    db.session.add(
                        FraudAlert(
                            user_id=current_user.id,
                            alert_type="coupon_abuse_attempt",
                            severity="medium",
                            details=f"Coupon {coupon_code} reuse attempted beyond per-user limit.",
                        )
                    )

        loyalty_result = calculate_loyalty_redemption(
            loyalty_points_requested, subtotal, loyalty_balance
        )
        loyalty_points_applied = loyalty_result["points_applied"]
        loyalty_discount = Decimal(str(loyalty_result["discount"]))
        if (
            loyalty_points_requested
            and loyalty_points_requested % loyalty_result["redeem_per"] != 0
        ):
            flash(
                "Loyalty points can be redeemed only in multiples of "
                f"{loyalty_result['redeem_per']}.",
                "warning",
            )
            return redirect(url_for("customer.checkout"))
        if loyalty_points_requested and loyalty_result.get("below_minimum"):
            flash(
                "Orders above ₹{threshold} need at least {points} points "
                "(₹{discount:.2f}) to redeem.".format(
                    threshold=loyalty_result["min_order_value"],
                    points=loyalty_result["min_points_required"],
                    discount=loyalty_result["min_required_discount"],
                ),
                "warning",
            )
            return redirect(url_for("customer.checkout"))

        business_purchase = bool(request.form.get("business_purchase"))
        b2b_gstin = (request.form.get("b2b_gstin") or "").strip().upper()
        if business_purchase and b2b_gstin and not is_valid_gstin(b2b_gstin):
            flash("Please enter a valid GSTIN for corporate billing.", "danger")
            return redirect(url_for("customer.checkout"))
        if loyalty_points_requested and loyalty_points_applied <= 0:
            flash("Those loyalty points cannot be applied to this order.", "warning")
            return redirect(url_for("customer.checkout"))

        total_discount = discount + coupon_discount + loyalty_discount
        gst_payload = finance_service.sales_gst_context(
            subtotal,
            discount=discount + coupon_discount,
            loyalty_discount=loyalty_discount,
            rate_percent=gst_rate,
            channel="online",
            source="WEB",
            fulfillment_type=fulfillment_type,
        )
        gst_amount = gst_payload["gst_amount"]
        taxable_amount = gst_payload["taxable_amount"]
        payable_before_gift_card = (
            subtotal - total_discount + gst_amount + applied_delivery_charge
        ).quantize(Decimal("0.01"))
        gift_card_code = request.form.get("gift_card_code", "").strip().upper()
        gift_card_redemption_amount = Decimal("0")
        final_total = payable_before_gift_card

        stock_update_variant_ids = []
        stock_update_material_ids = []

        if fulfillment_type in {"DELIVERY", "PICKUP"}:
            try:
                schedule_service.hold_window(default_branch_id, delivery_target_date, selected_time_slot, lines)
            except ValidationError as exc:
                pickup = fulfillment_type == "PICKUP"
                field = "pickup_slot" if pickup else "time_slot"
                return render_checkout(str(exc), field, next_checkout_slots(delivery_target_date, pickup=pickup))

        payment_link = None
        try:
            with db.session.begin_nested():
                order_service = get_container().order_service
                gift_card_service = get_container().gift_card_service
                celebration_service.validate_stock(lines, default_branch_id)
                store_details = current_app.config["STORE_DETAILS"]
                if fulfillment_type in {"PICKUP", "DINE_IN"}:
                    address_line1 = store_details.get("address_line1", "")
                    address_line2 = store_details.get("address_line2", "")
                    city = store_details.get("city", "")
                    pincode = store_details.get("pincode", "")
                    delivery_latitude = None
                    delivery_longitude = None
                else:
                    address_line1 = checkout_address["address_line1"]
                    address_line2 = checkout_address["address_line2"]
                    city = checkout_address["city"]
                    pincode = checkout_address["pincode"]
                    delivery_latitude = checkout_address.get("latitude")
                    delivery_longitude = checkout_address.get("longitude")

                if gift_card_code:
                    gift_card_preview = gift_card_service.preview_redemption(
                        gift_card_code,
                        payable_before_gift_card,
                        lock=True,
                    )
                    gift_card_redemption_amount = gift_card_preview["amount"]
                    final_total = (
                        payable_before_gift_card - gift_card_redemption_amount
                    ).quantize(Decimal("0.01"))

                requested_payment_method = request.form.get("payment_method", "COD")
                if requested_payment_method not in {"COD", "UPI", "CARD"}:
                    raise ValidationError("Choose a valid payment method.")
                payment_method = (
                    "GIFT_CARD"
                    if final_total == Decimal("0.00") and gift_card_code
                    else requested_payment_method
                )
                payment_status = (
                    "PAID"
                    if final_total == Decimal("0.00") and (gift_card_code or gift_details)
                    else "PENDING"
                )

                risk_service.ensure_can_purchase(
                    current_user, payment_method=requested_payment_method
                )

                creation = order_service.create_order(
                    user_id=current_user.id,
                    branch_id=default_branch_id,
                    lines=lines,
                    subtotal=subtotal,
                    discount=discount + coupon_discount,
                    loyalty_discount=loyalty_discount,
                    delivery_charge=applied_delivery_charge,
                    gst_rate=gst_rate,
                    gst_amount=gst_amount,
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
                    total=final_total,
                    gift_card_redemption_amount=gift_card_redemption_amount,
                    gift_card_code=(
                        gift_card_code if gift_card_redemption_amount > 0 else None
                    ),
                    fulfillment_type=fulfillment_type,
                    address_line1=address_line1,
                    address_line2=address_line2,
                    city=city,
                    pincode=pincode,
                    phone=order_contact_phone,
                    delivery_latitude=delivery_latitude,
                    delivery_longitude=delivery_longitude,
                    serviceability_result=serviceability_result,
                    delivery_slot=selected_time_slot,
                    delivery_date=delivery_target_date,
                    special_note=request.form.get("special_note"),
                    occasion=request.form.get("occasion"),
                    b2b_company_name=(
                        request.form.get("b2b_company_name") if business_purchase else None
                    ),
                    b2b_gstin=b2b_gstin if business_purchase else None,
                    b2b_billing_address=(
                        request.form.get("b2b_billing_address")
                        if business_purchase
                        else None
                    ),
                    b2b_state=(
                        request.form.get("b2b_state") if business_purchase else None
                    ),
                    b2b_pincode=(
                        request.form.get("b2b_pincode") if business_purchase else None
                    ),
                    b2b_po_number=(
                        request.form.get("b2b_po_number") if business_purchase else None
                    ),
                    b2b_department=(
                        request.form.get("b2b_department") if business_purchase else None
                    ),
                    b2b_billing_email=(
                        request.form.get("b2b_billing_email")
                        if business_purchase
                        else None
                    ),
                    b2b_contact_person=(
                        request.form.get("b2b_contact_person")
                        if business_purchase
                        else None
                    ),
                    b2b_invoice_notes=(
                        request.form.get("b2b_invoice_notes")
                        if business_purchase
                        else None
                    ),
                    payment_method=payment_method,
                    payment_status=payment_status,
                    status="AWAITING_PAYMENT" if gift_details and payment_status != "PAID" else "PLACED",
                    channel="online",
                    source="WEB",
                    coupon_code=coupon_code if coupon_discount > 0 else None,
                    payment_reason="online_checkout",
                )
                order = creation.order
                order.gift_details = gift_details
                if fulfillment_type == "DINE_IN" and dine_in_context:
                    order.dining_table_id = dine_in_context["table"].id
                    order.table_session_id = dine_in_context["session"].id
                    order.dine_in_payment_timing = (
                        request.form.get("dine_in_payment_timing") or "PAY_AT_COUNTER"
                    ).strip().upper()[:40]
                stock_update_variant_ids = creation.stock_update_variant_ids
                stock_update_material_ids = creation.stock_update_material_ids

                if risk_service.order_needs_manual_approval(current_user):
                    if order.status != "AWAITING_PAYMENT":
                        order.status = "ON_HOLD"
                    order.mark_status_change()
                    db.session.add(
                        FraudAlert(
                            order_id=order.id,
                            user_id=current_user.id,
                            alert_type="requires_manual_approval",
                            severity="medium",
                            details=(
                                "Order placed by a restricted customer and requires "
                                "manual approval before fulfilment."
                            ),
                        )
                    )

                if gift_card_redemption_amount > 0:
                    gift_card_service.redeem(
                        gift_card_code,
                        order,
                        payable_before_gift_card,
                        actor_id=current_user.id,
                    )

                suspicious_order_count = Order.query.filter(
                    Order.user_id == current_user.id,
                    Order.placed_at >= utcnow() - timedelta(minutes=10),
                    Order.total == final_total,
                ).count()
                if suspicious_order_count >= 2:
                    order.is_suspicious = True
                    db.session.add(
                        FraudAlert(
                            order_id=order.id,
                            user_id=current_user.id,
                            alert_type="rapid_repeat_order",
                            severity="high",
                            details="Multiple matching-value orders were placed within a short time window.",
                        )
                    )
                    get_container().audit_service.alert(
                        "fraud_detected",
                        "Suspicious repeat order",
                        f"User {current_user.id} placed duplicate-value orders rapidly.",
                        severity="high",
                        user_id=current_user.id,
                    )

                if loyalty_points_applied > 0:
                    get_container().loyalty_service.redeem_for_order(
                        current_user.id,
                        order.id,
                        loyalty_points_applied,
                        subtotal,
                    )

                if (
                    order.payment_method in ["UPI", "CARD"]
                    and Decimal(str(order.total or 0)) > 0
                ):
                    payment_link = create_order_payment_link(order)

                if not gift_details and request.form.get("save_address_for_future"):
                    save_address_for_customer(
                        user_id=current_user.id,
                        payload=checkout_address,
                        make_default=bool(request.form.get("make_default")),
                    )

                if request.form.get("remind_next_year"):
                    occasion_date_raw = (
                        request.form.get("occasion_date") or ""
                    ).strip()
                    try:
                        occasion_date = (
                            datetime.strptime(occasion_date_raw, "%Y-%m-%d").date()
                            if occasion_date_raw
                            else delivery_target_date
                        )
                    except ValueError:
                        raise ValidationError("Please choose a valid occasion date.")
                    occasion_type = (
                        request.form.get("occasion_type")
                        or request.form.get("occasion")
                        or "Custom occasion"
                    ).strip()
                    if not occasion_date:
                        raise ValidationError(
                            "Please provide the occasion date for the reminder."
                        )
                    db.session.add(
                        OccasionReminder(
                            user_id=current_user.id,
                            order_id=order.id,
                            occasion_type=occasion_type,
                            occasion_date=occasion_date,
                            recipient_name=(
                                request.form.get("occasion_recipient_name") or ""
                            ).strip()
                            or None,
                            relationship=(
                                request.form.get("occasion_relationship") or ""
                            ).strip()
                            or None,
                            preferred_channel=(
                                request.form.get("occasion_reminder_channel")
                                or "email"
                            ).strip(),
                            marketing_consent=bool(
                                request.form.get("occasion_marketing_consent")
                            ),
                            recommendations_enabled=bool(
                                request.form.get("occasion_marketing_consent")
                            ),
                        )
                    )

                Cart.query.filter_by(user_id=current_user.id).delete()
        except ValidationError as exc:
            db.session.rollback()
            flash(str(exc), "danger")
            return redirect(url_for("customer.cart"))

        notify(
            current_user.id,
            "Order Placed! 🎉",
            f"Your order #{order.order_number} has been placed successfully.",
            "order",
            url_for("customer.order_detail", order_id=order.id),
        )
        db.session.commit()

        emit_new_order(order)
        for variant_id in set(stock_update_variant_ids):
            variant = db.session.get(ProductVariant, variant_id)
            if variant:
                emit_stock_updated(variant, include_customer=True)
        for material_id in set(stock_update_material_ids):
            material = db.session.get(RawMaterial, material_id)
            if material:
                emit_stock_updated(material)

        try:
            get_container().notification_engine.notify_order_event(order, "order_placed")
            if order.status not in {"AWAITING_PAYMENT", "ON_HOLD"}:
                get_container().notification_engine.create_kitchen_alert(order)
            get_container().conversion_service.record_purchase_once(order)
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "Failed to record notification/conversion side effects for %s",
                order.id,
            )
        try:
            from tasks.operations import generate_invoice_pdf

            generate_invoice_pdf.delay(order.id)
        except Exception:
            current_app.logger.exception(
                "invoice_task_enqueue_failed order_id=%s", order.id
            )
        try:
            send_order_placed_email(order)
            if order.status == "PLACED":
                send_gift_delivery_update(order, "PLACED")
            send_order_sms(order)
            send_order_whatsapp(order)
        except Exception:
            current_app.logger.exception(
                "Failed to dispatch order placement notifications for %s", order.id
            )
        session.pop("cart_offer", None)
        if payment_link:
            flash(
                "Gift order created. Arrange payment with the bakery to confirm delivery."
                if gift_details else "Order created. See the payment page for details.",
                "info",
            )
            return redirect(
                url_for("customer.payment_link_page", token=payment_link.token)
            )

        flash(f"Order #{order.order_number} placed successfully!", "success")
        return redirect(url_for("customer.order_detail", order_id=order.id))

    return render_checkout()


@customer_bp.route("/orders")
@login_required
def order_history():
    page, per_page = page_args(default_per_page=8, max_per_page=16)
    pagination = get_customer_orders_page(current_user.id, page, per_page)
    if wants_json_response():
        return jsonify(
            {
                "fragments": {
                    "#customer-orders-live": render_template(
                        "customer/_orders_live.html",
                        orders=pagination.items,
                        pagination=pagination,
                    ),
                }
            }
        )
    return render_template(
        "customer/orders.html", orders=pagination.items, pagination=pagination
    )


@customer_bp.post("/orders/<int:order_id>/items/<int:item_id>/feedback")
@login_required
def submit_order_item_feedback(order_id, item_id):
    order = Order.query.filter_by(id=order_id, user_id=current_user.id).first_or_404()
    item = order.items.filter_by(id=item_id).first_or_404()
    answer = request.form.get("matched")
    if order.status not in {"DELIVERED", "PICKED_UP", "SERVED", "COMPLETED"} or item.shortage_refunded or answer not in {"yes", "no"}:
        abort(409)
    item.description_matched = answer == "yes"
    db.session.commit()
    flash("Your feedback was saved.", "success")
    return redirect(url_for("customer.order_detail", order_id=order.id, _anchor=f"item-{item.id}"))


@customer_bp.route("/orders/<int:order_id>/reschedule", methods=["GET", "POST"])
@login_required
def reschedule_order(order_id):
    order = Order.query.filter_by(id=order_id, user_id=current_user.id).populate_existing().with_for_update().first_or_404()
    if order.fulfillment_type not in {"DELIVERY", "PICKUP"} or not order.can_edit_cake_messages():
        abort(409)
    container = get_container()
    schedules = container.delivery_schedule_service
    slots = container.slot_service
    lines = [item for item in order.items.all() if not item.shortage_refunded]
    configured = schedules.has_configured_slots(order.branch_id)
    day = None
    quote = None
    options = []
    error = None
    raw_day = request.values.get("date", "")
    try:
        if raw_day:
            day = date.fromisoformat(raw_day)
            if day < utcnow().date():
                raise ValidationError("Choose a future fulfillment date.")
            options = [slot.label for slot in schedules.available_slots(order.branch_id, day)
                       if not schedules.slot_is_full(order.branch_id, slot, day, workload=schedules.production_workload(lines), exclude_order_id=order.id)] if configured else slots.get_available_slots(day)
        if request.method == "POST":
            label = request.form.get("slot")
            if not day or label not in options:
                raise ValidationError("Choose an available window.")
            if configured:
                selected = schedules.validate_delivery_slot(order.branch_id, day, label, workload=schedules.production_workload(lines), exclude_order_id=order.id)
                moment = datetime.combine(day, selected.start_time)
            else:
                moment = slots.scheduled_datetime_for_selection(day, selected_slot=label)
            validate_preorder_requirements(lines, moment)
            for item in lines:
                if item.custom_design_id and day < db.session.get(CakeDesign, item.custom_design_id).required_date:
                    raise ValidationError("Choose a date on or after your custom cake’s required date.")
            new_fee = Decimal("0.00")
            if order.fulfillment_type == "DELIVERY":
                coverage = container.delivery_zone_service.validate_delivery(
                    branch_id=order.branch_id, pincode=order.pincode, address_line1=order.address_line1,
                    address_line2=order.address_line2, city=order.city, latitude=order.delivery_latitude,
                    longitude=order.delivery_longitude, order_subtotal=order.subtotal,
                )
                new_fee = Decimal(str(coverage.delivery_fee or 0))
            difference = new_fee - Decimal(str(order.delivery_charge or 0))
            quote = {"slot": label, "fee": new_fee, "difference": difference}
            if request.form.get("action") == "confirm":
                if request.form.get("version", type=int) != order.version or request.form.get("fee") != str(new_fee):
                    raise ValidationError("The order or fee changed. Review the updated window again.")
                if difference and (order.payment_status != "PENDING" or order.gift_card_redemption_amount):
                    raise ValidationError("Contact the bakery to arrange a fee adjustment for this payment.")
                schedules.hold_window(order.branch_id, day, label, lines, exclude_order_id=order.id)
                previous = f"{order.delivery_date} · {order.delivery_slot}"
                order.delivery_date, order.delivery_slot = day, label
                order.total += difference
                order.delivery_charge = new_fee
                if order.payment and order.payment_status == "PENDING":
                    order.payment.amount = order.total
                for link in order.payment_links.filter_by(purpose="ORDER", status="PENDING"):
                    link.amount = order.total
                order.mark_status_change()
                container.order_service._record_status_history(
                    order, order.status, order.status, actor_id=current_user.id, source="customer",
                    customer_note=f"New window: {day} · {label}", internal_note=f"Previous window: {previous}",
                )
                if order.status != "AWAITING_PAYMENT":
                    container.notification_engine.create_kitchen_alert(order, refresh=True)
                db.session.commit()
                emit_kds_refresh(order.branch_id)
                flash("Your new fulfillment window is saved.", "success")
                return redirect(url_for("customer.order_detail", order_id=order.id))
    except (ValueError, ValidationError) as exc:
        error = str(exc)
    return render_template(
        "customer/reschedule_order.html", order=order, day=raw_day, options=options,
        quote=quote, error=error, earliest_date=utcnow().date().isoformat(),
    )


@customer_bp.route("/orders/<int:order_id>")
@login_required
def order_detail(order_id):
    order = Order.query.filter_by(id=order_id, user_id=current_user.id).first_or_404()
    context = build_order_detail_context(order)
    if wants_json_response():
        return jsonify(
            {
                "fragments": {
                    "#customer-order-live": render_template(
                        "customer/_order_detail_live.html",
                        **context,
                    ),
                }
            }
        )
    return render_template("customer/order_detail.html", **context)


@customer_bp.post("/orders/<int:order_id>/items/<int:item_id>/cake-messages")
@login_required
def edit_order_cake_messages(order_id, item_id):
    order = (
        Order.query.filter_by(id=order_id, user_id=current_user.id)
        .populate_existing().with_for_update().first_or_404()
    )
    item = order.items.filter_by(id=item_id).populate_existing().first_or_404()
    try:
        if item.shortage_refunded or item.displayed_cake_messages is None or not order.can_edit_cake_messages():
            raise ValidationError("The kitchen can no longer accept cake message changes for this order.")
        item.cake_messages = celebration_service.submitted_cake_messages(request.form, item.quantity)
        item.cake_message_edited_at = utcnow()
        order.mark_status_change()
        if order.status not in {"AWAITING_PAYMENT", "ON_HOLD"}:
            get_container().notification_engine.create_kitchen_alert(order, refresh=True)
        db.session.commit()
        emit_kds_refresh(order.branch_id)
        flash("Cake messages saved and updated for the kitchen.", "success")
    except ValidationError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
    return redirect(url_for("customer.order_detail", order_id=order_id, _anchor=f"item-{item_id}"))


@customer_bp.post("/orders/<int:order_id>/items/<int:item_id>/unavailable-choice")
@login_required
def choose_unavailable_order_item(order_id, item_id):
    order = (
        Order.query.filter_by(id=order_id, user_id=current_user.id)
        .populate_existing().with_for_update().first_or_404()
    )
    item = order.items.filter_by(id=item_id).populate_existing().first_or_404()
    try:
        if item.unavailable_resolution or not item.unavailable_offer or order.status in {
            "DELIVERED", "PICKED_UP", "SERVED", "COMPLETED", "CANCELLED", "REFUNDED", "REFUND_INITIATED",
        }:
            raise ValidationError("This item is no longer open for a decision.")
        item.unavailable_choice = celebration_service.unavailable_choice(
            request.form, offered=item.unavailable_offer, original_variant_id=item.variant_id,
            quantity=item.quantity, branch_id=order.branch_id,
        )
        order.mark_status_change()
        if order.status not in {"AWAITING_PAYMENT", "ON_HOLD"}:
            get_container().notification_engine.create_kitchen_alert(order, refresh=True)
        db.session.commit()
        emit_kds_refresh(order.branch_id)
        flash("Your instruction has been sent to the bakery.", "success")
    except ValidationError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
    return redirect(url_for("customer.order_detail", order_id=order_id, _anchor=f"item-{item_id}"))


@customer_bp.get("/orders/<int:order_id>/pickup")
@login_required
def pickup_handoff(order_id):
    order = Order.query.filter_by(id=order_id, user_id=current_user.id).first_or_404()
    if not order.pickup_is_ready:
        abort(404)
    if not order.collection_code:
        order = db.session.get(Order, order_id, with_for_update=True, populate_existing=True)
        if not order.pickup_is_ready:
            abort(404)
        if not order.collection_code:
            order.collection_code = Order.new_collection_code()
            db.session.commit()
    return render_template("customer/pickup_handoff.html", order=order)


@customer_bp.get("/gift-delivery/<token>")
def gift_tracking(token):
    try:
        order_id, recipient_index = gift_tracking_serializer().loads(token)
    except (BadSignature, TypeError, ValueError):
        abort(404)
    if not isinstance(order_id, int):
        abort(404)
    order = db.get_or_404(Order, order_id)
    if recipient_index is None:
        if not order.gift_details:
            abort(404)
        status = order.status
    else:
        destinations = order.bulk_destinations or []
        if not isinstance(recipient_index, int) or not 0 <= recipient_index < len(destinations):
            abort(404)
        status = destinations[recipient_index].get("status", "PENDING")
    labels = {
        "OUT_FOR_DELIVERY": "Your gift is on the way",
        "DELIVERED": "Your gift has been delivered",
        "DELAYED": "Your gift delivery is delayed",
        "DELIVERY_ATTEMPTED": "Delivery was attempted",
        "CANCELLED": "This gift delivery was cancelled",
        "REFUNDED": "This gift delivery was cancelled",
    }
    if order.status in {"DELAYED", "CANCELLED", "REFUNDED"} and status != "DELIVERED":
        status = order.status
    return render_template(
        "customer/gift_tracking.html", status_label=labels.get(status, "Your gift is scheduled"),
        delivery_date=order.delivery_date, delivery_window=order.delivery_slot,
    ), 200, {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"}


@customer_bp.route("/track/<token>")
def track_order(token):
    order = Order.query.filter_by(tracking_token=token).first_or_404()
    context = build_order_detail_context(order)
    return render_template("customer/order_tracking.html", **context)


@customer_bp.route("/payments/<token>")
@login_required
def payment_link_page(token):
    payment_link = PaymentLink.query.filter_by(token=token).first_or_404()
    if (
        not has_role(current_user, *ADMIN_PORTAL_ROLES)
        and payment_link.user_id != current_user.id
    ):
        abort(403)

    return render_template(
        "customer/payment_link.html",
        payment_link=payment_link,
        related_order=payment_link.order,
    )


@customer_bp.route("/orders/<int:order_id>/cancel", methods=["POST"])
@login_required
def cancel_order(order_id):
    order = (
        Order.query.filter_by(id=order_id, user_id=current_user.id)
        .populate_existing().with_for_update().first_or_404()
    )
    if not order.can_cancel():
        flash(
            "Order cannot be cancelled at this stage (must be within 2 minutes of placing).",
            "danger",
        )
        return redirect(url_for("customer.order_detail", order_id=order_id))

    reason = "Customer cancelled within quick-cancel window"
    try:
        result = get_container().order_reversal_service.cancel_or_refund_order(
            order,
            reason=reason,
            actor_id=current_user.id,
            reverse_stock=True,
            allow_paid_refund=((order.payment_status or "").upper() == "PAID"),
            initiated_by="customer",
        )
        notify(
            current_user.id,
            (
                "Order Refunded"
                if result["action"] == "order_refunded"
                else "Order Cancelled"
            ),
            f"Order #{order.order_number} has been {order.status.lower()}.",
            "payment" if result["action"] == "order_refunded" else "order",
            url_for("customer.order_detail", order_id=order.id),
        )
        get_container().push_service.send_to_user(
            current_user.id,
            (
                "Order Refunded"
                if result["action"] == "order_refunded"
                else "Order Cancelled"
            ),
            f"Order #{order.order_number} has been {order.status.lower()}.",
            data={"order_id": order.id, "status": order.status},
        )
        db.session.commit()
        if result["action"] == "order_refunded":
            emit_order_refunded(order, reason=reason)
        else:
            emit_order_cancelled(order, reason=reason)
        for variant_id in set(result.get("restored_variant_ids", [])):
            variant = db.session.get(ProductVariant, variant_id)
            if variant:
                emit_stock_updated(variant, include_customer=True)
        for movement in result.get("stock_movements", []):
            if movement and movement.raw_material:
                emit_stock_updated(movement.raw_material)
        flash("Order cancelled successfully.", "success")
    except ValidationError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception(
            "customer_order_cancel_failed order_id=%s", order.id
        )
        flash("Unable to cancel the order right now.", "danger")
    return redirect(url_for("customer.order_history"))


@customer_bp.route("/orders/<int:order_id>/reorder", methods=["GET", "POST"])
@login_required
def reorder(order_id):
    order = Order.query.filter_by(id=order_id, user_id=current_user.id).first_or_404()
    lines = order.items.all()
    standard = []
    cakes = []
    boxes = {}
    box_stock = {variant.id: variant.stock for variant in celebration_service.box_options()}
    for item in lines:
        if item.box_group:
            boxes.setdefault(item.box_group, []).append(item)
        elif item.shortage_refunded:
            continue
        elif item.custom_design_id:
            design = db.session.get(CakeDesign, item.custom_design_id)
            if not design:
                continue
            values = design_form_values(design)
            values.update(required_date=cake_design_service.earliest_date(), message="")
            try:
                quote = cake_design_service.resolve_design(values)
            except ValidationError:
                quote = None
            cakes.append((item, design, quote))
        else:
            variant = item.variant
            available = bool(variant and variant.product.is_active and (variant.stock or 0) > 0)
            standard.append((item, variant if available else None))

    if request.method == "POST":
        selection = request.form.get("selection")
        if selection == "standard":
            added = 0
            for item, variant in standard:
                if not variant:
                    continue
                existing = Cart.query.filter_by(
                    user_id=current_user.id, product_id=variant.product_id, variant_id=variant.id,
                ).first()
                current_quantity = existing.quantity if existing else 0
                quantity = min(item.quantity, max(0, variant.stock - current_quantity))
                if quantity <= 0:
                    continue
                if existing:
                    existing.quantity = current_quantity + quantity
                else:
                    db.session.add(Cart(
                        user_id=current_user.id, product_id=variant.product_id,
                        variant_id=variant.id, quantity=quantity,
                    ))
                added += quantity
            db.session.commit()
            flash(f"{added} item(s) added to cart." if added else "No available quantities were added.", "info")
            return redirect(url_for("customer.cart"))
        item_id = request.form.get("item_id", type=int)
        entry = next(((item, design) for item, design, _ in cakes if item.id == item_id), None)
        if selection != "cake" or not entry:
            abort(400)
        item, design = entry
        try:
            messages = celebration_service.submitted_cake_messages(request.form, item.quantity)
            values = design_form_values(design)
            values.update(required_date=request.form.get("required_date"), message="")
            fields = cake_design_service.resolve_design(values)
        except ValidationError as exc:
            flash(str(exc), "warning")
        else:
            product = ensure_custom_cake_product()
            new_design = CakeDesign(user_id=current_user.id, status="DRAFT", **fields)
            db.session.add(new_design)
            db.session.flush()
            db.session.add(Cart(
                user_id=current_user.id, product_id=product.id, custom_design_id=new_design.id,
                quantity=item.quantity, cake_messages=messages,
            ))
            db.session.commit()
            flash("Custom cake added with the new wording.", "success")
            return redirect(url_for("customer.cart"))

    return render_template(
        "customer/reorder_preview.html", order=order, standard=standard, cakes=cakes, boxes=boxes,
        box_stock=box_stock, earliest_date=cake_design_service.earliest_date().isoformat(),
        message_max_length=min(120, current_app.config.get("CUSTOM_CAKE_MESSAGE_MAX_LENGTH", 60)),
    )


@customer_bp.route("/orders/<int:order_id>/change-address", methods=["POST"])
@login_required
def change_address(order_id):
    order = Order.query.filter_by(id=order_id, user_id=current_user.id).first_or_404()
    if not order.can_change_address():
        flash("Address cannot be changed at this stage.", "danger")
        return redirect(url_for("customer.order_detail", order_id=order_id))

    old_addr = (
        f"{order.address_line1}, {order.address_line2}, {order.city} - {order.pincode}"
    )
    new_payload = {
        "address_line1": request.form.get("address_line1", order.address_line1),
        "address_line2": request.form.get("address_line2", order.address_line2),
        "city": request.form.get("city", order.city),
        "pincode": request.form.get("pincode", order.pincode),
        "phone": order.phone or current_user.phone or "",
    }
    address_errors = validate_address_payload(new_payload)
    if address_errors:
        flash(address_errors[0], "danger")
        return redirect(url_for("customer.order_detail", order_id=order_id))
    serviceability_result = get_container().delivery_zone_service.validate_delivery(
        branch_id=order.branch_id,
        pincode=new_payload["pincode"],
        latitude=None,
        longitude=None,
        order_subtotal=order.subtotal,
        address_line1=new_payload["address_line1"],
        address_line2=new_payload["address_line2"],
        city=new_payload["city"],
    )
    order.address_line1 = new_payload["address_line1"]
    order.address_line2 = new_payload["address_line2"]
    order.city = new_payload["city"]
    order.pincode = new_payload["pincode"]
    old_delivery_charge = Decimal(str(order.delivery_charge or 0))
    new_delivery_charge = Decimal(str(serviceability_result.delivery_fee or 0))
    order.delivery_charge = new_delivery_charge
    order.total = (
        Decimal(str(order.total or 0)) - old_delivery_charge + new_delivery_charge
    ).quantize(Decimal("0.01"))
    order.serviceability_status = serviceability_result.status
    order.serviceability_message = serviceability_result.message
    order.serviceability_distance_km = serviceability_result.distance_km
    order.serviceability_rule_source = serviceability_result.rule_source
    order.address_changes += 1

    new_addr = (
        f"{order.address_line1}, {order.address_line2}, {order.city} - {order.pincode}"
    )
    db.session.add(
        AddressChange(
            order_id=order.id,
            old_address=old_addr,
            new_address=new_addr,
            changed_by=current_user.id,
        )
    )
    db.session.commit()
    flash("Delivery address updated!", "success")
    return redirect(url_for("customer.order_detail", order_id=order_id))


@customer_bp.route("/orders/<int:order_id>/modify", methods=["POST"])
@login_required
def request_modification(order_id):
    order = Order.query.filter_by(id=order_id, user_id=current_user.id).first_or_404()
    if not order.can_modify():
        flash("Order cannot be modified at this stage.", "danger")
        return redirect(url_for("customer.order_detail", order_id=order_id))

    description = request.form.get("description", "")
    order.is_locked = True
    db.session.add(
        ModificationRequest(
            order_id=order.id, user_id=current_user.id, description=description
        )
    )
    db.session.commit()
    flash("Modification request submitted. Admin will review shortly.", "success")
    return redirect(url_for("customer.order_detail", order_id=order_id))


# ────────────────────────────────────────
# REVIEWS
# ────────────────────────────────────────
@customer_bp.route("/review/add", methods=["POST"])
@login_required
def add_review():
    product_id = request.form.get("product_id", type=int)
    rating = request.form.get("rating", type=int)
    comment = request.form.get("comment", "")

    if not has_role(current_user, "customer"):
        flash("Only customers can submit reviews.", "danger")
        return redirect(url_for("customer.product_detail", product_id=product_id))

    if not rating or rating < 1 or rating > 5:
        flash("Please choose a rating between 1 and 5.", "danger")
        return redirect(url_for("customer.product_detail", product_id=product_id))

    if not has_delivered_product_order(current_user.id, product_id):
        flash(
            "Reviews can be added only after this product has been delivered to you.",
            "warning",
        )
        return redirect(url_for("customer.product_detail", product_id=product_id))

    review = Review.query.filter_by(product_id=product_id, user_id=current_user.id).first()
    if review is None:
        review = Review(product_id=product_id, user_id=current_user.id)
    photo = request.files.get("photo")
    if photo and photo.filename:
        item = delivered_review_items(current_user.id, product_id).filter(
            OrderItem.id == request.form.get("photo_order_item_id", type=int)
        ).first()
        if not item or not item.ordered_size:
            flash("Choose the purchased size shown in the photo.", "warning")
            return redirect(url_for("customer.product_detail", product_id=product_id, _anchor="tab-reviews"))
        try:
            review.photo_url = save_review_photo(photo)
        except ValidationError as exc:
            flash(str(exc), "warning")
            return redirect(url_for("customer.product_detail", product_id=product_id, _anchor="tab-reviews"))
        review.photo_ordered_size = item.ordered_size
    elif request.form.get("remove_photo"):
        review.photo_url = None
        review.photo_ordered_size = None

    review.rating = rating
    review.comment = comment
    db.session.add(review)
    db.session.commit()
    flash("Review submitted! Thank you.", "success")
    return redirect(url_for("customer.product_detail", product_id=product_id, _anchor="tab-reviews"))


def normalized_customer_photo(upload):
    from io import BytesIO

    from PIL import Image, ImageOps, UnidentifiedImageError
    max_bytes = 8 * 1024 * 1024
    payload = upload.stream.read(max_bytes + 1)
    if len(payload) > max_bytes:
        raise ValidationError("Choose a photo smaller than 8 MB.")
    try:
        with Image.open(BytesIO(payload), formats=("JPEG", "PNG", "WEBP")) as photo:
            if photo.width * photo.height > 24_000_000:
                raise ValidationError("Choose a photo with fewer than 24 megapixels.")
            image = ImageOps.exif_transpose(photo).convert("RGB")
            image.thumbnail((1600, 1600))
            encoded = BytesIO()
            image.save(encoded, format="JPEG", quality=86)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise ValidationError("Upload a valid JPEG, PNG, or WebP photo.") from exc
    return encoded.getvalue()


def save_review_photo(upload):
    from io import BytesIO
    from werkzeug.datastructures import FileStorage

    file = FileStorage(stream=BytesIO(normalized_customer_photo(upload)), filename="review.jpg", content_type="image/jpeg")
    return get_container().storage_service.upload_product_image(file, filename_prefix="review")


# ────────────────────────────────────────
# MESSAGES / CHAT
# ────────────────────────────────────────
@customer_bp.route("/chat")
@login_required
def chat():
    messages = (
        Message.query.filter(customer_support_thread_filter(current_user.id))
        .order_by(Message.sent_at.asc())
        .all()
    )

    # Mark as read
    staff_ids = support_staff_ids()
    if staff_ids:
        Message.query.filter(
            Message.receiver_id == current_user.id,
            Message.sender_id.in_(staff_ids),
            Message.is_read.is_(False),
        ).update({"is_read": True}, synchronize_session=False)
    db.session.commit()
    return render_template(
        "customer/chat.html",
        messages=messages,
        support_recipient=support_recipient(),
        support_staff=support_staff_members(),
    )


@customer_bp.route("/chat/send", methods=["POST"])
@login_required
def send_message():
    content = request.form.get("content", "").strip()
    recipient = support_recipient()
    if content and recipient:
        message = Message(
            sender_id=current_user.id,
            receiver_id=recipient.id,
            content=content,
        )
        db.session.add(message)
        db.session.flush()
        notify(
            recipient.id,
            f"Support message from {current_user.name}",
            content[:100],
            "chat",
            url_for("admin.chat_thread", customer_id=current_user.id),
        )
        db.session.commit()
        emit_support_message(message, current_user.id)
    elif content:
        flash("Support is temporarily unavailable. Please call the bakery.", "warning")
    return redirect(url_for("customer.chat"))


@customer_bp.route("/chat/ai", methods=["POST"])
@csrf.exempt
def ai_recommend():
    payload = request.get_json(silent=True) or {}
    surface = payload.get("surface") or "customer"
    if not current_user.is_authenticated:
        return jsonify(ai_auth_required_payload(surface, expired=True)), 401
    if not can_use_customer_ai(current_user):
        return (
            jsonify(
                {
                    "ok": False,
                    "code": "forbidden",
                    "message": "This AI assistant is available only to customer accounts.",
                }
            ),
            403,
        )
    ai_error = get_container().customer_risk_service.ai_error(current_user)
    if ai_error:
        return (
            jsonify(
                {
                    "ok": False,
                    "code": "forbidden",
                    "message": ai_error,
                }
            ),
            403,
        )

    query = (payload.get("query") or "").strip()
    if not query:
        return (
            jsonify(
                {
                    "ok": False,
                    "message": "Tell us what kind of bakery item you are looking for.",
                }
            ),
            400,
        )

    history = payload.get("history") or []
    if not isinstance(history, list):
        history = []
    history = [
        {
            "role": str(turn.get("role"))[:16] if isinstance(turn, dict) else "",
            "content": str(turn.get("content"))[:500] if isinstance(turn, dict) else "",
        }
        for turn in history[-12:]
        if isinstance(turn, dict)
        and str(turn.get("role")) in {"user", "assistant"}
        and turn.get("content")
    ]

    user_id = current_user.id
    container = get_container()
    try:
        container.mcp_context_service.record_customer_activity(
            user_id=user_id,
            event_type="ai_query",
            query_text=query,
            metadata={"surface": surface},
            request_obj=request,
        )
        result = container.ai_assistant_service.answer_customer_request(
            user_id,
            query,
            limit=6,
            history=history,
        )
        if has_role(current_user, "customer"):
            messages = container.ai_assistant_service.store_support_exchange(
                current_user.id,
                query,
                result["message"],
            )
        else:
            messages = []
        db.session.commit()
        for message in messages:
            emit_support_message(message, current_user.id)
    except SQLAlchemyError:
        db.session.rollback()
        engine = get_recommendation_engine()
        products, message = engine.recommend(user_id, query, limit=6)
        result = {
            "ok": True,
            "source": "rules",
            "model": "rule-based fallback",
            "message": message,
            "products": [
                container.mcp_context_service.compact_product(product)
                for product in products
            ],
            "checkout_addons": [],
            "context_tools": [],
        }
    result["products"] = [
        serialize_ai_product_payload(product) for product in result.get("products", [])
    ]
    result["checkout_addons"] = [
        serialize_ai_product_payload(product)
        for product in result.get("checkout_addons", [])
    ]
    return jsonify(result)


# ────────────────────────────────────────
# NOTIFICATIONS
# ────────────────────────────────────────
@customer_bp.route("/notifications")
@login_required
def notifications():
    notifs = (
        Notification.query.filter_by(user_id=current_user.id)
        .order_by(Notification.created_at.desc())
        .all()
    )
    Notification.query.filter_by(user_id=current_user.id, is_read=False).update(
        {"is_read": True}
    )
    db.session.commit()
    return render_template("customer/notifications.html", notifs=notifs)


# ────────────────────────────────────────
# SUBSCRIPTIONS
# ────────────────────────────────────────


@customer_bp.route("/occasion-reminders", methods=["GET", "POST"])
@login_required
def occasion_reminders():
    if request.method == "POST":
        reminder_id = request.form.get("reminder_id", type=int)
        reminder = OccasionReminder.query.filter_by(
            id=reminder_id,
            user_id=current_user.id,
        ).first_or_404()
        action = (request.form.get("action") or "update").strip().lower()
        if action == "delete":
            db.session.delete(reminder)
            flash("Occasion reminder deleted.", "success")
        elif action == "disable":
            reminder.is_active = False
            reminder.marketing_consent = False
            reminder.recommendations_enabled = False
            flash("Occasion reminder disabled.", "success")
        else:
            try:
                reminder.occasion_date = datetime.strptime(
                    request.form.get("occasion_date", ""),
                    "%Y-%m-%d",
                ).date()
            except ValueError:
                flash("Please choose a valid occasion date.", "danger")
                return redirect(url_for("customer.occasion_reminders"))
            reminder.occasion_type = (
                request.form.get("occasion_type") or reminder.occasion_type
            ).strip()
            reminder.recipient_name = (
                request.form.get("recipient_name") or ""
            ).strip() or None
            reminder.relationship = (
                request.form.get("relationship") or ""
            ).strip() or None
            reminder.preferred_channel = (
                request.form.get("preferred_channel") or "email"
            ).strip()
            reminder.marketing_consent = bool(
                request.form.get("marketing_consent")
            )
            reminder.recommendations_enabled = reminder.marketing_consent
            reminder.is_active = bool(request.form.get("is_active"))
            flash("Occasion reminder updated.", "success")
        db.session.commit()
        return redirect(url_for("customer.occasion_reminders"))

    reminders = (
        OccasionReminder.query.filter_by(user_id=current_user.id)
        .order_by(OccasionReminder.occasion_date.asc())
        .all()
    )
    return render_template(
        "customer/occasion_reminders.html",
        reminders=reminders,
    )


@customer_bp.route("/custom-cake/inquiry", methods=["GET", "POST"])
@login_required
def custom_cake_inquiry():
    if request.method == "POST":
        try:
            needed = date.fromisoformat(request.form.get("required_date", ""))
            servings = request.form.get("servings", type=int)
            budget = (request.form.get("budget") or "").strip()
            brief = (request.form.get("brief") or "").strip()
            if needed < cake_design_service.earliest_date() or not servings or not 1 <= servings <= 1000 or not budget or len(budget) > 80 or not brief or len(brief) > 2000:
                raise ValidationError("Enter a future date, servings, budget and design details.")
            upload = request.files.get("photo")
            photo = normalized_customer_photo(upload) if upload and upload.filename else None
        except (ValueError, ValidationError) as exc:
            flash(str(exc) if isinstance(exc, ValidationError) else "Choose the date you need the cake.", "warning")
        else:
            inquiry = CorporateInquiry(
                status="new", is_custom_cake=True, reference_photo=photo,
                contact_name=current_user.name, company_name="Custom cake",
                work_email=current_user.email, mobile=current_user.phone or "",
                delivery_location="To be confirmed", required_date=needed,
                people_count=servings, budget_range=budget, products_required="Custom cake", notes=brief,
            )
            db.session.add(inquiry)
            db.session.commit()
            flash("Your design brief is with the bakery. Your quote will appear in My quotes.", "success")
            return redirect(url_for("customer.my_order_quotes"))
    return render_template("customer/custom_cake_inquiry.html", earliest=cake_design_service.earliest_date())


@customer_bp.get("/my-quotes")
@login_required
def my_order_quotes():
    from utils.fulfillment_links import quote_share_token

    quotes = CorporateQuote.query.join(CorporateInquiry).filter(
        func.lower(CorporateInquiry.work_email) == current_user.email.lower(),
        CorporateQuote.status.in_(("sent", "approved", "ordered")),
    ).order_by(CorporateQuote.created_at.desc()).all()
    return render_template("customer/order_quotes.html", quotes=quotes, quote_share_token=quote_share_token)


@customer_bp.route("/quote/<token>", methods=["GET", "POST"])
def shared_order_quote(token):
    from utils.fulfillment_links import quote_serializer

    try:
        quote_id = quote_serializer().loads(token)
    except BadSignature:
        abort(404)
    quote = CorporateQuote.query.filter_by(id=quote_id).populate_existing().with_for_update().first_or_404()
    inquiry = quote.inquiry
    if quote.status not in {"sent", "approved", "ordered"}:
        abort(404)
    buyer = current_user.is_authenticated and current_user.email.lower() == inquiry.work_email.lower()
    expired = not quote.validity_date or quote.validity_date < utcnow().date()
    try:
        rows = json.loads(quote.line_items_json or "[]")
    except ValueError:
        rows = []
    rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    container = get_container()
    branch = current_app.config.get("DEFAULT_BRANCH_ID")
    slots = container.delivery_schedule_service.available_slot_labels(branch, inquiry.required_date)
    if slots is None:
        slots = container.slot_service.get_available_slots(inquiry.required_date)
    if request.method == "POST":
        if not buyer:
            abort(403)
        if quote.status == "ordered" and inquiry.related_order_id:
            return redirect(url_for("customer.order_detail", order_id=inquiry.related_order_id))
        if expired:
            abort(409)
        action = request.form.get("action")
        if action == "approve" and quote.status == "sent":
            quote.status = "approved"
            quote.approved_at = utcnow()
            inquiry.status = "approved"
            db.session.commit()
            return redirect(url_for("customer.shared_order_quote", token=token))
        if action == "place" and quote.status == "approved":
            try:
                order = place_approved_quote(quote, rows)
            except (ValidationError, ValueError, ArithmeticError) as exc:
                db.session.rollback()
                flash(str(exc) if isinstance(exc, ValidationError) else "Check the quote and delivery details.", "warning")
            else:
                emit_new_order(order)
                return redirect(url_for("customer.order_detail", order_id=order.id))
    return render_template(
        "customer/shared_order_quote.html", quote=quote, rows=rows, buyer=buyer,
        expired=expired, slots=slots, token=token,
    ), 200, {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"}


def place_approved_quote(quote, rows):
    from services.order_service import OrderLineInput

    container = get_container()
    inquiry = db.session.get(CorporateInquiry, quote.inquiry_id, with_for_update=True, populate_existing=True)
    if inquiry.related_order_id:
        return db.session.get(Order, inquiry.related_order_id)
    if quote.advance_required:
        raise ValidationError("The bakery must arrange the advance payment for this quote before placing the order.")
    container.customer_risk_service.ensure_can_purchase(current_user, payment_method="COD")
    if not rows or len(rows) > 100:
        raise ValidationError("Ask the bakery for a quote with itemized quantities and prices.")
    branch = current_app.config.get("DEFAULT_BRANCH_ID")
    lines = []
    for row in rows:
        qty = int(row.get("qty") or 0)
        price = Decimal(str(row.get("unit_price", 0))).quantize(Decimal("0.01"))
        if not 1 <= qty <= 1000 or not price.is_finite() or price <= 0:
            raise ValidationError("Ask the bakery to correct the quoted quantity and unit price.")
        if row.get("variant_id"):
            variant = db.session.get(ProductVariant, int(row["variant_id"]))
            if not variant:
                raise ValidationError("A quoted size is no longer available.")
            lines.append(container.order_service.build_line_from_variant(variant, qty, price))
        elif inquiry.is_custom_cake and row.get("kind") == "custom_cake":
            product = ensure_custom_cake_product()
            lines.append(OrderLineInput(
                product_id=product.id, variant_id=None, product_name=str(row.get("name") or "Quoted custom cake")[:200],
                variant_name="", quantity=qty, unit_price=price, recipe_product=product,
                design_summary=(quote.terms or inquiry.notes or "")[:2000],
            ))
        else:
            raise ValidationError("Ask the bakery to link each quoted product to an orderable size.")
    if sum(line.unit_price * line.quantity for line in lines) != quote.subtotal:
        raise ValidationError("The quote subtotal does not match its itemized prices.")
    container = get_container()
    day = inquiry.required_date
    label = request.form.get("slot")
    schedule = container.delivery_schedule_service
    if schedule.has_configured_slots(branch):
        slot = schedule.validate_delivery_slot(branch, day, label, workload=schedule.production_workload(lines))
        moment = datetime.combine(day, slot.start_time)
    else:
        label = container.slot_service.validate_delivery_selection(day, label)
        moment = container.slot_service.scheduled_datetime_for_selection(day, selected_slot=label)
    validate_preorder_requirements(lines, moment)
    address = extract_address_payload(request.form, default_phone=inquiry.mobile or current_user.phone or "")
    errors = validate_address_payload(address)
    if errors:
        raise ValidationError(errors[0])
    coverage = container.delivery_zone_service.validate_delivery(
        branch_id=branch, pincode=address["pincode"], order_subtotal=quote.subtotal,
        address_line1=address["address_line1"], address_line2=address["address_line2"], city=address["city"],
    )
    if Decimal(str(coverage.delivery_fee or 0)) != quote.delivery_charges:
        raise ValidationError("Ask the bakery to update the quote for this address.")
    taxable = quote.subtotal + quote.customization_charges + quote.packaging_charges - quote.discount
    if taxable < 0 or quote.total != taxable + quote.delivery_charges + quote.tax_amount or quote.total <= 0:
        raise ValidationError("Ask the bakery to review the quoted totals.")
    schedule.hold_window(branch, day, label, lines)
    celebration_service.validate_stock(lines, branch)
    created = container.order_service.create_order(
        user_id=current_user.id, branch_id=branch, lines=lines,
        subtotal=quote.subtotal + quote.customization_charges + quote.packaging_charges,
        discount=quote.discount, delivery_charge=quote.delivery_charges, gst_amount=quote.tax_amount,
        gst_rate=quote.tax_amount * 100 / taxable if taxable else Decimal("0.00"),
        cgst_amount=(quote.tax_amount / 2).quantize(Decimal("0.01")),
        sgst_amount=quote.tax_amount - (quote.tax_amount / 2).quantize(Decimal("0.01")),
        total=quote.total, fulfillment_type="DELIVERY", delivery_date=day, delivery_slot=label,
        address_line1=address["address_line1"], address_line2=address["address_line2"],
        city=address["city"], pincode=address["pincode"], phone=address["phone"],
        serviceability_result=coverage, special_note=f"Approved quote #{quote.id}. {quote.terms or ''}"[:2000],
        b2b_company_name=inquiry.company_name, payment_method="COD", payment_reason="approved_quote",
        status="ON_HOLD" if container.customer_risk_service.order_needs_manual_approval(current_user) else "PLACED",
    )
    inquiry.related_order_id = created.order.id
    inquiry.status = "order_created"
    quote.status = "ordered"
    if created.order.status == "PLACED":
        container.notification_engine.create_kitchen_alert(created.order)
    db.session.commit()
    for variant_id in set(created.stock_update_variant_ids):
        emit_stock_updated(db.session.get(ProductVariant, variant_id), include_customer=True)
    return created.order


@customer_bp.route("/corporate-orders", methods=["GET", "POST"])
def corporate_orders():
    product_examples = (
        Product.query.filter_by(is_active=True)
        .order_by(Product.is_featured.desc(), Product.name.asc())
        .limit(8)
        .all()
    )
    if request.method == "POST":
        if (request.form.get("website") or "").strip():
            abort(400)
        gstin = (request.form.get("gstin") or "").strip().upper()
        if gstin and not is_valid_gstin(gstin):
            flash("Please enter a valid GSTIN or leave it blank for now.", "danger")
            return redirect(url_for("customer.corporate_orders"))
        try:
            required_date = datetime.strptime(
                request.form.get("required_date", ""),
                "%Y-%m-%d",
            ).date()
        except ValueError:
            flash("Please choose a valid required date.", "danger")
            return redirect(url_for("customer.corporate_orders"))
        if required_date < utcnow().date():
            flash("Required date cannot be in the past.", "danger")
            return redirect(url_for("customer.corporate_orders"))

        required_fields = [
            "contact_name",
            "company_name",
            "work_email",
            "mobile",
            "delivery_location",
            "products_required",
        ]
        missing = [field for field in required_fields if not request.form.get(field)]
        if missing:
            flash("Please complete all required corporate inquiry fields.", "danger")
            return redirect(url_for("customer.corporate_orders"))

        inquiry = CorporateInquiry(
            status="new",
            contact_name=(request.form.get("contact_name") or "").strip(),
            company_name=(request.form.get("company_name") or "").strip(),
            work_email=(request.form.get("work_email") or "").strip(),
            mobile=(request.form.get("mobile") or "").strip(),
            gstin=gstin or None,
            billing_address=(request.form.get("billing_address") or "").strip()
            or None,
            delivery_location=(request.form.get("delivery_location") or "").strip(),
            required_date=required_date,
            preferred_delivery_time=(
                request.form.get("preferred_delivery_time") or ""
            ).strip()
            or None,
            people_count=request.form.get("people_count", type=int),
            estimated_quantity=request.form.get("estimated_quantity", type=int),
            budget_range=(request.form.get("budget_range") or "").strip() or None,
            products_required=(request.form.get("products_required") or "").strip(),
            custom_branding=bool(request.form.get("custom_branding")),
            dietary_requirements=(
                request.form.get("dietary_requirements") or ""
            ).strip()
            or None,
            notes=(request.form.get("notes") or "").strip() or None,
        )
        db.session.add(inquiry)
        db.session.flush()
        db.session.add(
            CorporateInquiryStatusHistory(
                inquiry_id=inquiry.id,
                previous_status=None,
                new_status="new",
                customer_visible_note="Corporate inquiry received.",
            )
        )
        db.session.commit()
        flash(
            "Corporate inquiry received. Our team will follow up with requirements and quote options.",
            "success",
        )
        return redirect(url_for("customer.corporate_orders"))

    return render_template(
        "customer/corporate_orders.html",
        product_examples=product_examples,
        earliest_required_date=(utcnow().date() + timedelta(days=1)).isoformat(),
    )


BULK_RECIPIENT_FIELDS = ("name", "email", "phone", "address_line1", "address_line2", "city", "pincode", "note")


def bulk_recipient_rows(form):
    columns = [form.getlist(field) for field in BULK_RECIPIENT_FIELDS]
    if len(columns[0]) > 50 or any(len(column) != len(columns[0]) for column in columns):
        raise ValidationError("Enter up to 50 recipients per order.")
    return [dict(zip(BULK_RECIPIENT_FIELDS, (value.strip() for value in row))) for row in zip(*columns)]


@customer_bp.get("/corporate-orders/recipient-template.csv")
@login_required
def bulk_recipient_template():
    return ",".join(BULK_RECIPIENT_FIELDS) + "\r\n", 200, {
        "Content-Type": "text/csv; charset=utf-8",
        "Content-Disposition": 'attachment; filename="gift-recipients.csv"',
    }


def import_bulk_recipients(upload):
    if not upload or not upload.filename or not upload.filename.lower().endswith(".csv"):
        raise ValidationError("Choose a spreadsheet exported as a CSV file.")
    data = upload.stream.read(128 * 1024 + 1)
    if len(data) > 128 * 1024:
        raise ValidationError("Choose a CSV file smaller than 128 KB.")
    try:
        reader = csv.DictReader(StringIO(data.decode("utf-8-sig")), strict=True)
        headers = [header.strip().lower() for header in reader.fieldnames or []]
        required = {"name", "phone", "address_line1", "city", "pincode"}
        if not required.issubset(headers) or len(set(headers)) != len(headers):
            raise ValidationError("Use the CSV template headers, with one unique column per field.")
        reader.fieldnames = headers
        rows = []
        for raw in reader:
            if None in raw:
                raise ValidationError(f"CSV row {reader.line_num} contains an extra column.")
            row = {field: (raw.get(field) or "").strip() for field in BULK_RECIPIENT_FIELDS}
            if any(row.values()):
                rows.append(row)
            if len(rows) > 50:
                raise ValidationError("Enter up to 50 recipients per order.")
    except (UnicodeError, csv.Error) as exc:
        raise ValidationError("Save the spreadsheet as a UTF-8 CSV and check the quoted fields.") from exc
    if not rows:
        raise ValidationError("The spreadsheet has no recipient rows.")
    return rows


def bulk_delivery_quote(variant, rows, form, branch_id):
    container = get_container()
    if not variant or not 2 <= len(rows) <= 50:
        raise ValidationError("Choose a gift box and enter between 2 and 50 recipients.")
    if (branch_id and variant.branch_id and variant.branch_id != branch_id) or variant.stock < len(rows):
        raise ValidationError("There are not enough boxes available at this branch.")
    company_name = (form.get("company_name") or "").strip()
    if len(company_name) > 160:
        raise ValidationError("Use a company name up to 160 characters.")
    try:
        delivery_date = date.fromisoformat(form.get("delivery_date", ""))
    except ValueError as exc:
        raise ValidationError("Choose a valid delivery date.") from exc
    slot = form.get("delivery_slot", "")
    if container.delivery_schedule_service.has_configured_slots(branch_id):
        configured_slot = container.delivery_schedule_service.validate_delivery_slot(
            branch_id, delivery_date, slot,
            workload=(variant.product.production_effort or 1) * len(rows),
        )
        slot = configured_slot.label
        scheduled_for = datetime.combine(delivery_date, configured_slot.start_time)
    else:
        slot = container.slot_service.validate_delivery_selection(delivery_date, slot)
        scheduled_for = container.slot_service.scheduled_datetime_for_selection(delivery_date, selected_slot=slot)
    try:
        validate_preorder_requirements([variant], scheduled_for)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    price = container.pricing_service.resolve_product_price(variant.product, variant)["price"]
    destinations = []
    total_fees = Decimal("0")
    limits = {"name": 120, "email": 254, "phone": 20, "address_line1": 255,
              "address_line2": 255, "city": 100, "pincode": 6, "note": 500}
    for row in rows:
        destination = dict(row)
        errors = validate_address_payload(row)
        if not row["name"]:
            errors.append("Enter the recipient name.")
        if not 10 <= len(re.sub(r"[^0-9]", "", row["phone"])) <= 15:
            errors.append("Enter a valid recipient phone number.")
        if row["email"] and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", row["email"]):
            errors.append("Enter a valid recipient email.")
        if any(len(row[field]) > limit for field, limit in limits.items()):
            errors.append("One of the recipient fields is too long.")
        if errors:
            destination.update(eligible=False, message=errors[0], fee=None)
        else:
            result = container.delivery_zone_service.check_serviceability(
                branch_id=branch_id, pincode=row["pincode"], order_subtotal=price,
                address_line1=row["address_line1"], address_line2=row["address_line2"], city=row["city"],
            )
            fee = Decimal(str(result.delivery_fee or 0)).quantize(Decimal("0.01"))
            destination.update(
                eligible=result.serviceable, message=result.message,
                fee=str(fee) if result.serviceable else None,
            )
            if result.serviceable:
                total_fees += fee
        destinations.append(destination)

    subtotal = price * len(rows)
    rate = container.finance_service.resolve_active_sales_tax_rate()
    tax = container.finance_service.calculate_sales_gst(subtotal, rate_percent=rate)
    return {
        "variant_id": variant.id, "box_name": celebration_service.variant_label(variant),
        "branch_id": branch_id, "company_name": company_name,
        "delivery_date": delivery_date.isoformat(), "delivery_slot": slot,
        "unit_price": str(price), "subtotal": str(subtotal), "delivery_charge": str(total_fees),
        "gst_rate": str(rate), "gst": str(tax["gst_amount"]),
        "total": str(subtotal + total_fees + tax["gst_amount"]),
        "destinations": destinations,
    }


@customer_bp.route("/corporate-orders/bulk-gifting", methods=["GET", "POST"])
@login_required
def bulk_gifting():
    container = get_container()
    options = celebration_service.box_options(bulk=True)
    selected_variant = request.form.get("box_variant_id", type=int)
    variant = next((option for option in options if option.id == selected_variant), None)
    branch_id = current_app.config.get("DEFAULT_BRANCH_ID")
    time_slots = [slot.label for slot in container.delivery_schedule_service.slots(branch_id)]
    time_slots = time_slots or current_app.config["TIME_SLOTS"]
    rows = []
    quote = None
    quote_token = None
    if request.method == "POST":
        serializer = URLSafeTimedSerializer(current_app.secret_key, salt="bulk-gift-quote")
        submit_order = request.form.get("action") == "place"
        token_data = None
        try:
            if submit_order:
                token_data = serializer.loads(request.form.get("quote_token", ""), max_age=900)
                if token_data.get("buyer") != current_user.id:
                    raise ValidationError("Review a fresh quote before placing this order.")
                existing = Order.query.filter_by(
                    user_id=current_user.id, idempotency_key=token_data["key"]
                ).first()
                if existing:
                    return redirect(url_for("customer.order_detail", order_id=existing.id))
            rows = bulk_recipient_rows(request.form)
            if request.form.get("action") == "import":
                imported = import_bulk_recipients(request.files.get("recipient_csv"))
                nonempty = [row for row in rows if any(row.values())]
                if len(nonempty) + len(imported) > 50:
                    raise ValidationError("Enter up to 50 recipients per order.")
                rows = nonempty + imported
                if not variant:
                    raise ValidationError("Recipients imported. Choose a gift box and delivery date to check delivery.")
            quote = bulk_delivery_quote(variant, rows, request.form, branch_id)
            digest = sha256(json.dumps(quote, sort_keys=True).encode()).hexdigest()
            eligible = all(destination["eligible"] for destination in quote["destinations"])
            if eligible:
                quote_token = serializer.dumps({
                    "buyer": current_user.id, "digest": digest, "key": "bulk-" + secrets.token_hex(20),
                })
            if submit_order:
                if not eligible or token_data.get("digest") != digest:
                    raise ValidationError("The quote changed. Review the updated delivery costs before placing the order.")
                order, payment_link = place_bulk_gift_order(variant, quote, token_data["key"])
                if payment_link:
                    return redirect(url_for("customer.payment_link_page", token=payment_link.token))
                return redirect(url_for("customer.order_detail", order_id=order.id))
        except BadSignature:
            flash("The quote expired. Check delivery again to continue.", "warning")
            try:
                rows = bulk_recipient_rows(request.form)
            except ValidationError:
                rows = []
        except ValidationError as exc:
            db.session.rollback()
            flash(str(exc), "warning")
        except IntegrityError:
            db.session.rollback()
            existing = Order.query.filter_by(
                user_id=current_user.id, idempotency_key=token_data["key"]
            ).first() if token_data else None
            if existing:
                return redirect(url_for("customer.order_detail", order_id=existing.id))
            raise

    return render_template(
        "customer/bulk_gifting.html", options=options, rows=rows, quote=quote, quote_token=quote_token,
        selected_variant=selected_variant, time_slots=time_slots, earliest_date=utcnow().date().isoformat(),
    )


def place_bulk_gift_order(variant, quote, idempotency_key):
    container = get_container()
    destinations = quote["destinations"]
    payment_method = request.form.get("payment_method") or "UPI"
    if payment_method not in {"UPI", "CARD", "GIFT_CARD"}:
        raise ValidationError("Choose a valid payment method.")
    container.customer_risk_service.ensure_can_purchase(current_user, payment_method=payment_method)
    line = container.order_service.build_line_from_variant(variant, len(destinations), quote["unit_price"])
    container.delivery_schedule_service.hold_window(
        quote["branch_id"], date.fromisoformat(quote["delivery_date"]), quote["delivery_slot"], [line],
    )
    celebration_service.validate_stock([line], quote["branch_id"])
    total = Decimal(quote["total"])
    gift_card_code = (request.form.get("gift_card_code") or "").strip().upper()
    paid_by_gift_card = payment_method == "GIFT_CARD"
    if paid_by_gift_card:
        preview = container.gift_card_service.preview_redemption(gift_card_code, total, lock=True)
        if preview["amount"] != total:
            raise ValidationError("The gift card balance must cover the full bulk order total.")

    result = container.order_service.create_order(
        user_id=current_user.id, branch_id=quote["branch_id"], lines=[line],
        subtotal=Decimal(quote["subtotal"]), delivery_charge=Decimal(quote["delivery_charge"]),
        gst_rate=Decimal(quote["gst_rate"]), gst_amount=Decimal(quote["gst"]),
        total=Decimal("0") if paid_by_gift_card else total,
        gift_card_code=gift_card_code if paid_by_gift_card else None,
        gift_card_redemption_amount=total if paid_by_gift_card else Decimal("0"),
        status=(
            "ON_HOLD" if paid_by_gift_card and container.customer_risk_service.order_needs_manual_approval(current_user)
            else "PLACED" if paid_by_gift_card else "AWAITING_PAYMENT"
        ),
        payment_method=payment_method, payment_status="PAID" if paid_by_gift_card else "PENDING",
        fulfillment_type="BULK_DELIVERY", delivery_date=date.fromisoformat(quote["delivery_date"]),
        delivery_slot=quote["delivery_slot"], b2b_company_name=quote["company_name"],
        channel="online", source="WEB", payment_reason="bulk_gift_checkout",
    )
    order = result.order
    order.idempotency_key = idempotency_key
    order.bulk_destinations = [
        {**{key: row[key] for key in (*BULK_RECIPIENT_FIELDS, "fee")}, "status": "PENDING"}
        for row in destinations
    ]
    payment_link = None
    if paid_by_gift_card:
        container.gift_card_service.redeem(gift_card_code, order, total, actor_id=current_user.id)
        if order.status == "PLACED":
            container.notification_engine.create_kitchen_alert(order)
    else:
        payment_link = create_order_payment_link(order)
    db.session.commit()
    emit_new_order(order)
    for variant_id in result.stock_update_variant_ids:
        emit_stock_updated(db.session.get(ProductVariant, variant_id), include_customer=True)
    for material_id in set(result.stock_update_material_ids):
        emit_stock_updated(db.session.get(RawMaterial, material_id))
    try:
        send_order_placed_email(order)
        if order.status == "PLACED":
            for index, recipient in enumerate(order.bulk_destinations):
                send_gift_delivery_update(order, "PLACED", recipient, recipient_index=index)
    except Exception:
        current_app.logger.exception("Bulk gift email dispatch failed for order %s", order.id)
    return order, payment_link


@customer_bp.route("/subscription")
@login_required
def subscription():
    sub = Subscription.query.filter_by(user_id=current_user.id, is_active=True).first()
    pending_subscription_payment = (
        PaymentLink.query.filter_by(
            user_id=current_user.id,
            purpose="SUBSCRIPTION",
            status="PENDING",
        )
        .order_by(PaymentLink.id.desc())
        .first()
    )
    return render_template(
        "customer/subscription.html",
        sub=sub,
        pending_subscription_payment=pending_subscription_payment,
    )


@customer_bp.route("/subscription/subscribe", methods=["POST"])
@login_required
def subscribe():
    plan = request.form.get("plan", "monthly")
    prices = {"monthly": (199, 10, 30), "yearly": (1499, 15, 365)}
    price, disc, days = prices.get(plan, prices["monthly"])
    payment_link = create_subscription_payment_link(plan, price, disc, days)
    db.session.commit()
    flash(
        "Payment page opened. Membership will stay inactive until the payment gateway is connected and confirms success.",
        "info",
    )
    return redirect(url_for("customer.payment_link_page", token=payment_link.token))


_LOYALTY_REWARD_MULTIPLIERS = (5, 10, 25, 50)


def _describe_loyalty_reason(reason):
    if not reason:
        return "Loyalty activity"
    if reason.startswith("reward_redeemed:"):
        return "Reward redemption"
    if reason == "order_earned":
        return "Points earned on a delivered order"
    if reason == "redeemed":
        return "Points redeemed at checkout"
    if reason in {"admin_adj", "manual_adjustment"}:
        return "Adjustment by bakery team"
    if reason == "referral_reward":
        return "Referral reward"
    if reason.startswith("birthday:"):
        return "Birthday bonus"
    if reason == "expired":
        return "Points expired"
    return reason.replace("_", " ").strip().title()


def _build_loyalty_rewards(rules, available_points):
    redeem_per = max(1, rules["LOYALTY_REDEEM_PER"])
    redeem_rate = max(1, rules["LOYALTY_REDEEM_RATE"])
    rewards = []
    for multiplier in _LOYALTY_REWARD_MULTIPLIERS:
        points = redeem_per * multiplier
        value = redeem_rate * multiplier
        rewards.append(
            {
                "points": points,
                "value": value,
                "label": f"₹{value}",
                "eligible": available_points >= points,
            }
        )
    return rewards


@customer_bp.route("/loyalty")
@login_required
def loyalty_points():
    if not has_role(current_user, "customer"):
        flash("Loyalty rewards are available to customer accounts.", "warning")
        return redirect(url_for("auth.profile"))

    rules = get_loyalty_config()
    available_points = current_user.loyalty_points

    now = utcnow()
    entries = (
        LoyaltyLedger.query.filter_by(user_id=current_user.id)
        .order_by(LoyaltyLedger.created_at.asc(), LoyaltyLedger.id.asc())
        .all()
    )
    history = []
    running = 0
    for entry in entries:
        if entry.expires_at is not None and entry.expires_at <= now:
            continue
        points = int(entry.points or 0)
        running = max(0, running + points)
        history.append(
            {
                "created_at": entry.created_at,
                "description": _describe_loyalty_reason(entry.reason),
                "order_id": entry.order_id,
                "earned": points if points > 0 else 0,
                "redeemed": -points if points < 0 else 0,
                "balance": running,
            }
        )
    history.reverse()

    redeem_per = max(1, rules["LOYALTY_REDEEM_PER"])
    redeem_rate = max(1, rules["LOYALTY_REDEEM_RATE"])
    redemption_value = (available_points // redeem_per) * redeem_rate

    redeem_token = secrets.token_urlsafe(16)
    tokens = session.get("loyalty_redeem_tokens", [])
    tokens = (tokens + [redeem_token])[-8:]
    session["loyalty_redeem_tokens"] = tokens

    return render_template(
        "customer/loyalty_points.html",
        rules=rules,
        available_points=available_points,
        tier=current_user.loyalty_tier,
        redemption_value=redemption_value,
        rewards=_build_loyalty_rewards(rules, available_points),
        history=history,
        redeem_token=redeem_token,
    )


@customer_bp.route("/loyalty/redeem", methods=["POST"])
@login_required
def redeem_loyalty_reward():
    if not has_role(current_user, "customer"):
        flash("Loyalty rewards are available to customer accounts.", "warning")
        return redirect(url_for("auth.profile"))

    redeem_token = (request.form.get("redeem_token") or "").strip()
    valid_tokens = session.get("loyalty_redeem_tokens", [])
    if not redeem_token or redeem_token not in valid_tokens:
        flash("That redemption was already processed. Please try again.", "warning")
        return redirect(url_for("customer.loyalty_points"))
    session["loyalty_redeem_tokens"] = [
        value for value in valid_tokens if value != redeem_token
    ]

    points = request.form.get("points", type=int) or 0
    try:
        with db.session.begin_nested():
            result = get_container().loyalty_service.redeem_reward(
                current_user.id, points
            )
        db.session.commit()
    except (ValueError, ValidationError) as exc:
        db.session.rollback()
        flash(str(exc), "danger")
        return redirect(url_for("customer.loyalty_points"))

    flash(
        f"Redeemed {result['points']} points for a ₹{result['value']} reward.",
        "success",
    )
    return redirect(url_for("customer.loyalty_points"))


@customer_bp.route("/subscriptions")
@login_required
def recurring_subscriptions():
    subscriptions = (
        RecurringSubscription.query.filter_by(user_id=current_user.id)
        .order_by(RecurringSubscription.created_at.desc())
        .all()
    )
    subscription_ids = [subscription.id for subscription in subscriptions]
    logs = []
    if subscription_ids:
        logs = (
            SubscriptionOrderLog.query.filter(
                SubscriptionOrderLog.subscription_id.in_(subscription_ids)
            )
            .order_by(SubscriptionOrderLog.attempted_at.desc())
            .limit(30)
            .all()
        )
    variants = (
        ProductVariant.query.join(Product)
        .filter(Product.is_active.is_(True))
        .order_by(Product.name.asc(), ProductVariant.name.asc())
        .all()
    )
    saved_addresses = get_saved_addresses_for_user(current_user.id)
    return render_template(
        "customer/subscriptions.html",
        subscriptions=subscriptions,
        logs=logs,
        variants=variants,
        saved_addresses=saved_addresses,
    )


@customer_bp.route("/subscriptions/create", methods=["POST"])
@login_required
def create_recurring_subscription():
    variant_id = request.form.get("variant_id", type=int)
    quantity = max(1, request.form.get("quantity", type=int) or 1)
    frequency = (request.form.get("frequency") or "weekly").strip().lower()
    if frequency not in {"daily", "weekly", "monthly", "custom"}:
        frequency = "weekly"
    days_of_week = ",".join(
        sorted(
            {
                raw
                for raw in request.form.getlist("days_of_week")
                if raw in {"0", "1", "2", "3", "4", "5", "6"}
            }
        )
    )
    next_date_raw = (request.form.get("next_scheduled_date") or "").strip()
    try:
        next_date = datetime.strptime(next_date_raw, "%Y-%m-%d").date()
    except ValueError:
        next_date = utcnow().date() + timedelta(days=1)
    variant = db.session.get(ProductVariant, variant_id)
    if variant is None or variant.product is None:
        flash("Choose a valid product for the recurring order.", "danger")
        return redirect(url_for("customer.recurring_subscriptions"))
    fulfillment_type = (
        request.form.get("fulfillment_type") or "DELIVERY"
    ).strip().upper()
    if fulfillment_type not in {"DELIVERY", "PICKUP"}:
        fulfillment_type = "DELIVERY"
    saved_address_id = request.form.get("saved_address_id", type=int)
    saved_address = get_selected_saved_address(current_user.id, saved_address_id)
    if fulfillment_type == "DELIVERY" and saved_address is not None:
        try:
            get_container().delivery_zone_service.validate_delivery(
                branch_id=current_app.config.get("DEFAULT_BRANCH_ID"),
                pincode=saved_address.pincode,
                latitude=saved_address.latitude,
                longitude=saved_address.longitude,
                order_subtotal=Decimal(str(variant.price or variant.product.base_price or 0)) * quantity,
                address_line1=saved_address.address_line1,
                address_line2=saved_address.address_line2,
                city=saved_address.city,
            )
        except ValidationError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("customer.recurring_subscriptions"))

    subscription = RecurringSubscription(
        user_id=current_user.id,
        branch_id=current_app.config.get("DEFAULT_BRANCH_ID"),
        status="active",
        frequency=frequency,
        days_of_week=days_of_week if frequency == "custom" else None,
        next_scheduled_date=next_date,
        payment_method_reference="manual_payment_link",
        fulfillment_type=fulfillment_type,
        saved_address_id=saved_address.id if saved_address else None,
        delivery_window=(request.form.get("delivery_window") or "").strip()
        or "Subscription delivery",
        notes=(request.form.get("notes") or "").strip() or None,
    )
    db.session.add(subscription)
    db.session.flush()
    db.session.add(
        SubscriptionItem(
            subscription_id=subscription.id,
            product_id=variant.product_id,
            variant_id=variant.id,
            quantity=quantity,
        )
    )
    db.session.commit()
    flash(
        "Recurring order created. Each cycle will create a payment-pending order until saved recurring payments are integrated.",
        "success",
    )
    return redirect(url_for("customer.recurring_subscriptions"))


@customer_bp.route("/subscriptions/<int:subscription_id>/update", methods=["POST"])
@login_required
def update_recurring_subscription(subscription_id):
    subscription = RecurringSubscription.query.filter_by(
        id=subscription_id,
        user_id=current_user.id,
    ).first_or_404()
    item = subscription.items.order_by(SubscriptionItem.id.asc()).first()
    variant_id = request.form.get("variant_id", type=int)
    quantity = max(1, request.form.get("quantity", type=int) or 1)
    variant = db.session.get(ProductVariant, variant_id)
    if variant is None or variant.product is None:
        flash("Choose a valid product.", "danger")
        return redirect(url_for("customer.recurring_subscriptions"))
    if item is None:
        item = SubscriptionItem(subscription_id=subscription.id)
        db.session.add(item)
    item.product_id = variant.product_id
    item.variant_id = variant.id
    item.quantity = quantity
    frequency = (
        (request.form.get("frequency") or subscription.frequency).strip().lower()
    )
    if frequency in {"daily", "weekly", "monthly", "custom"}:
        subscription.frequency = frequency
    fulfillment_type = (
        request.form.get("fulfillment_type") or subscription.fulfillment_type
    ).strip().upper()
    if fulfillment_type in {"DELIVERY", "PICKUP"}:
        subscription.fulfillment_type = fulfillment_type
    saved_address_id = request.form.get("saved_address_id", type=int)
    saved_address = get_selected_saved_address(current_user.id, saved_address_id)
    if subscription.fulfillment_type == "DELIVERY" and saved_address is not None:
        try:
            get_container().delivery_zone_service.validate_delivery(
                branch_id=subscription.branch_id,
                pincode=saved_address.pincode,
                latitude=saved_address.latitude,
                longitude=saved_address.longitude,
                order_subtotal=Decimal(str(variant.price or variant.product.base_price or 0)) * quantity,
                address_line1=saved_address.address_line1,
                address_line2=saved_address.address_line2,
                city=saved_address.city,
            )
        except ValidationError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("customer.recurring_subscriptions"))
    subscription.saved_address_id = saved_address.id if saved_address else None
    subscription.days_of_week = (
        ",".join(
            sorted(
                {
                    raw
                    for raw in request.form.getlist("days_of_week")
                    if raw in {"0", "1", "2", "3", "4", "5", "6"}
                }
            )
        )
        if subscription.frequency == "custom"
        else None
    )
    next_date_raw = (request.form.get("next_scheduled_date") or "").strip()
    if next_date_raw:
        try:
            subscription.next_scheduled_date = datetime.strptime(
                next_date_raw, "%Y-%m-%d"
            ).date()
        except ValueError:
            flash("Next date was invalid, so it was left unchanged.", "warning")
    subscription.delivery_window = (
        request.form.get("delivery_window") or subscription.delivery_window or ""
    ).strip()
    subscription.notes = (request.form.get("notes") or "").strip() or None
    db.session.commit()
    flash("Recurring order updated.", "success")
    return redirect(url_for("customer.recurring_subscriptions"))


@customer_bp.route("/subscriptions/<int:subscription_id>/<action>", methods=["POST"])
@login_required
def change_recurring_subscription_status(subscription_id, action):
    subscription = RecurringSubscription.query.filter_by(
        id=subscription_id,
        user_id=current_user.id,
    ).first_or_404()
    if action == "pause":
        subscription.status = "paused"
        paused_until_raw = (request.form.get("paused_until") or "").strip()
        if paused_until_raw:
            try:
                subscription.paused_until = datetime.strptime(
                    paused_until_raw, "%Y-%m-%d"
                ).date()
            except ValueError:
                subscription.paused_until = None
        flash("Recurring order paused.", "success")
    elif action == "resume":
        subscription.status = "active"
        subscription.paused_until = None
        flash("Recurring order resumed.", "success")
    elif action == "cancel":
        subscription.status = "cancelled"
        flash("Recurring order cancelled.", "success")
    else:
        abort(404)
    db.session.commit()
    return redirect(url_for("customer.recurring_subscriptions"))


# ────────────────────────────────────────
# INVOICE
# ────────────────────────────────────────
@customer_bp.route("/orders/<int:order_id>/invoice")
@login_required
def invoice(order_id):
    order = Order.query.filter_by(id=order_id, user_id=current_user.id).first_or_404()
    items = order.items.all()
    return render_template("customer/invoice.html", order=order, items=items)
