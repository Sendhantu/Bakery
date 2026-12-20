from flask import (
    Blueprint,
    current_app,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_user, logout_user

from bootstrap import get_container
from exceptions import ValidationError
from services import celebration_service
from clock import utcnow
from models import (
    GST_ORDER_SOURCE_COUNTER_TAKEAWAY,
    GST_ORDER_SOURCE_ECOMMERCE_SWIGGY,
    GST_ORDER_SOURCE_ECOMMERCE_ZOMATO,
    Order,
    OrderItem,
    Payment,
    ProductVariant,
    RawMaterial,
    User,
    db,
)
from services.counter_sale_service import (
    COUNTER_PAYMENT_MODES,
    COUNTER_SALE_STATUSES,
    create_counter_order,
    parse_counter_sale_items,
    resolve_gst_order_source,
)
from utils.permissions import staff_required

staff_bp = Blueprint("staff", __name__)


@staff_bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        if getattr(current_user, "is_active", False) and current_user.role == "walkin_staff":
            return redirect(url_for("staff.pos"))
        logout_user()

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        user = User.query.filter_by(email=email, is_active=True).first()
        if user and user.role == "walkin_staff" and user.check_password(password):
            login_user(user, remember=False)
            flash("Signed in to walk-in POS", "success")
            return redirect(url_for("staff.pos"))
        flash("Invalid staff credentials.", "danger")

    return render_template("staff/login.html")


@staff_bp.route("/logout")
def logout():
    logout_user()
    flash("Signed out of walk-in POS.", "info")
    return redirect(url_for("staff.login"))


def _active_branch_id():
    return getattr(current_user, "branch_id", None) or None


@staff_bp.route("/", methods=["GET", "POST"])
@staff_bp.route("/pos", methods=["GET", "POST"])
@staff_required
def pos():
    container = get_container()
    finance_service = container.finance_service

    variants = ProductVariant.query.order_by(ProductVariant.name).all()
    sale_statuses = COUNTER_SALE_STATUSES
    payment_modes = COUNTER_PAYMENT_MODES
    gst_sources = {
        GST_ORDER_SOURCE_COUNTER_TAKEAWAY,
        GST_ORDER_SOURCE_ECOMMERCE_SWIGGY,
        GST_ORDER_SOURCE_ECOMMERCE_ZOMATO,
    }

    if request.method == "POST":
        raw_items = request.form.get("cart_items") or ""
        sale_items = parse_counter_sale_items(
            raw_items,
            fallback_variant_id=request.form.get("variant_id", type=int),
            fallback_quantity=request.form.get("quantity", type=int) or 1,
        )
        if not sale_items:
            flash("Add at least one item to create a bill.", "warning")
            return redirect(url_for("staff.pos"))

        payment_mode_req = (request.form.get("payment_mode") or "CASH").strip().upper()
        if payment_mode_req not in COUNTER_PAYMENT_MODES:
            payment_mode_req = "CASH"
        sale_status_req = (request.form.get("sale_status") or "DELIVERED").strip().upper()
        if sale_status_req not in COUNTER_SALE_STATUSES:
            sale_status_req = "DELIVERED"

        branch_id = _active_branch_id() or current_app.config.get("DEFAULT_BRANCH_ID")
        store_details = current_app.config["STORE_DETAILS"]

        def _guard_branch(v):
            if v is not None and v.branch_id and branch_id and v.branch_id != branch_id:
                abort(403)

        try:
            result = create_counter_order(
                sale_items=sale_items,
                branch_id=branch_id,
                actor_id=current_user.id,
                payment_mode=payment_mode_req,
                gst_order_source=resolve_gst_order_source(
                    payment_mode_req,
                    request.form.get("gst_order_source"),
                ),
                sale_status=sale_status_req,
                customer_name=request.form.get("customer_name") or "",
                customer_phone=request.form.get("customer_phone") or "",
                special_note=request.form.get("special_note"),
                expected_versions={},
                created_by_staff_id=current_user.id,
                store_details=store_details,
                on_variant=_guard_branch,
            )
        except Exception:
            db.session.rollback()
            flash("Unable to create walk-in bill. Please try again.", "danger")
            return redirect(url_for("staff.pos"))

        order = result["order"]
        try:
            container.audit_service.log(
                current_user.id,
                "pos_sale_created",
                "Order",
                order.id,
                before=None,
                after={
                    "order_number": order.order_number,
                    "channel": order.channel,
                    "line_count": result["line_count"],
                    "payment_mode": result["payment_mode"],
                    "payment_status": "PENDING",
                    "intended_order_status": result["sale_status"],
                    "gst_order_source": result["gst_payload"]["gst_order_source"],
                    "gst_amount": str(result["gst_payload"]["gst_amount"]),
                    "total": str(result["total"]),
                },
                branch_id=order.branch_id,
                change_summary=(
                    f"Walk-in bill created by staff #{current_user.id} for order #{order.order_number}."
                ),
            )
        except Exception:
            pass

        db.session.commit()
        try:
            from realtime import emit_new_order, emit_stock_updated

            emit_new_order(order)
            for variant_id in set(result["stock_update_variant_ids"]):
                variant = db.session.get(ProductVariant, variant_id)
                if variant:
                    emit_stock_updated(variant, include_customer=True)
            for material_id in set(result["stock_update_material_ids"]):
                material = db.session.get(RawMaterial, material_id)
                if material:
                    emit_stock_updated(material)
        except Exception:
            pass

        flash(
            f"Walk-in bill #{order.order_number} created. Collect payment to generate the bill.",
            "success",
        )
        return redirect(url_for("staff.pos_payment", order_id=order.id))

    return render_template(
        "staff/pos.html",
        variants=variants,
        sale_statuses=sale_statuses,
        payment_modes=payment_modes,
        gst_sources=gst_sources,
        finance_service=finance_service,
    )


@staff_bp.route("/orders/<int:order_id>/payment", methods=["GET", "POST"])
@staff_required
def pos_payment(order_id):
    order = Order.query.filter_by(id=order_id).first_or_404()
    if order.created_by_staff_id and order.created_by_staff_id != current_user.id:
        branch_id = _active_branch_id()
        if branch_id and order.branch_id and order.branch_id != branch_id:
            abort(403)
    if order.payment_status not in ("PENDING", "PARTIALLY_PAID"):
        flash("Payment already completed for this bill.", "info")
        return redirect(url_for("staff.pos_receipt", order_id=order.id))

    if request.method == "POST":
        payment_mode = (request.form.get("payment_mode") or "CASH").strip().upper()
        if payment_mode not in COUNTER_PAYMENT_MODES:
            payment_mode = "CASH"
        amount_paid = request.form.get("amount_paid", type=float) or float(order.total)
        amount_paid = max(0.0, float(amount_paid))

        payment = Payment.query.filter_by(order_id=order.id).first()
        if payment is None:
            payment = Payment(
                order_id=order.id,
                amount=order.total,
                paid_amount=amount_paid,
                method=payment_mode,
                status="PAID",
                payment_date=utcnow(),
            )
            db.session.add(payment)
        else:
            payment.method = payment_mode
            payment.paid_amount = amount_paid
            payment.status = "PAID"
            payment.payment_date = payment.payment_date or utcnow()

        order.payment_method = payment_mode
        order.payment_status = "PAID"
        order.status = order.status or "PLACED"

        container = get_container()
        try:
            container.order_service.finalize_order(order, payment)
        except Exception:
            pass
        try:
            container.audit_service.log(
                current_user.id,
                "pos_payment_confirmed",
                "Order",
                order.id,
                before={"payment_status": "PENDING"},
                after={"payment_status": "PAID", "payment_method": payment_mode},
                branch_id=order.branch_id,
                change_summary=f"Walk-in payment collected by staff #{current_user.id} for order #{order.order_number}.",
            )
        except Exception:
            pass

        db.session.commit()
        flash(f"Payment collected for bill #{order.order_number}.", "success")
        return redirect(url_for("staff.pos_receipt", order_id=order.id))

    return render_template("staff/pos_payment.html", order=order)


@staff_bp.route("/orders/<int:order_id>/receipt")
@staff_required
def pos_receipt(order_id):
    order = Order.query.filter_by(id=order_id).first_or_404()
    if order.created_by_staff_id and order.created_by_staff_id != current_user.id:
        branch_id = _active_branch_id()
        if branch_id and order.branch_id and order.branch_id != branch_id:
            abort(403)
    items = OrderItem.query.filter_by(order_id=order.id).all()
    payment = Payment.query.filter_by(order_id=order.id).first()
    return render_template("staff/pos_receipt.html", order=order, items=items, payment=payment)


@staff_bp.route("/orders")
@staff_required
def orders():
    query = Order.query
    branch_id = _active_branch_id()
    if branch_id:
        query = query.filter(Order.branch_id == branch_id)
    my_only = request.args.get("mine")
    if my_only:
        query = query.filter(Order.created_by_staff_id == current_user.id)
    orders_list = (
        query.filter(Order.channel == "counter")
        .order_by(Order.created_at.desc())
        .limit(100)
        .all()
    )
    return render_template("staff/orders.html", orders=orders_list, my_only=my_only)

@staff_bp.route("/pickup-lookup", methods=["GET", "POST"])
@staff_required
def pickup_lookup():
    lookup = None
    if request.method == "POST":
        branch_id = _active_branch_id() or current_app.config.get("DEFAULT_BRANCH_ID")
        query = Order.query.filter(Order.branch_id == branch_id)
        try:
            lookup = celebration_service.pickup_counter_order(query, request.form, current_user.id)
        except ValidationError as exc:
            db.session.rollback()
            flash(str(exc), "warning")
            lookup = query.filter_by(
                collection_code=(request.form.get("collection_code") or "").strip().upper(),
                fulfillment_type="PICKUP",
            ).first()
    return render_template(
        "shared/pickup_lookup.html", lookup=lookup, base_template="staff/base_staff.html",
        collected_at=celebration_service.pickup_collection_time(lookup),
    )
