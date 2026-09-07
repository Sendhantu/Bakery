from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from sqlalchemy import case, desc, func

from clock import utcnow
from models import (
    Category,
    ConversionEvent,
    MaterialBatch,
    Order,
    OrderItem,
    Payment,
    Product,
    ProductMaterial,
    ProductionPlan,
    RawMaterial,
    StockMovement,
    TableMenuScan,
    User,
    db,
)


REVENUE_ORDER_STATUSES = ("DELIVERED",)
REVENUE_PAYMENT_STATUSES = ("PAID",)
PERIODS = {"today", "week", "month", "year"}
PERIOD_LABELS = {
    "today": "Today",
    "week": "This Week",
    "month": "This Month",
    "year": "This Year",
}
LOCAL_TIMEZONE = ZoneInfo("Asia/Kolkata")
BAD_STOCK_REASONS = ("wastage", "damage", "expired")


def _decimal(value, default=Decimal("0")):
    try:
        return Decimal(str(value if value is not None else default))
    except (InvalidOperation, TypeError, ValueError):
        return default


def _money(value):
    return float(_decimal(value).quantize(Decimal("0.01")))


def _utc_naive(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _parse_date(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value
        return _utc_naive(value)
    if isinstance(value, date):
        return datetime.combine(value, time.min)
    if isinstance(value, str):
        parsed = datetime.strptime(value, "%Y-%m-%d").date()
        return datetime.combine(parsed, time.min)
    raise ValueError("Expected a date, datetime, or YYYY-MM-DD string.")


def _exclusive_end(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value
        return _utc_naive(value)
    if isinstance(value, date):
        return datetime.combine(value + timedelta(days=1), time.min)
    if isinstance(value, str):
        parsed = datetime.strptime(value, "%Y-%m-%d").date()
        return datetime.combine(parsed + timedelta(days=1), time.min)
    raise ValueError("Expected a date, datetime, or YYYY-MM-DD string.")


def _now_local(now=None):
    current = now or utcnow()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(LOCAL_TIMEZONE)


def period_bounds(period="today", start_date=None, end_date=None, now=None):
    if isinstance(period, (tuple, list)) and len(period) == 2:
        start_date, end_date = period
        period = "custom"

    if start_date is not None or end_date is not None or period == "custom":
        start = _parse_date(start_date)
        end = _exclusive_end(end_date)
        if start is None or end is None:
            raise ValueError("Custom analytics ranges require start_date and end_date.")
        if end <= start:
            raise ValueError("Analytics end_date must be after start_date.")
        return start, end

    period = (period or "today").strip().lower()
    if period not in PERIODS:
        raise ValueError(f"Unsupported analytics period: {period}")

    current = now or utcnow()
    local_today = current.date()
    if period == "today":
        start_day = local_today
        end_day = start_day + timedelta(days=1)
    elif period == "week":
        start_day = local_today - timedelta(days=local_today.weekday())
        end_day = start_day + timedelta(days=7)
    elif period == "month":
        start_day = local_today.replace(day=1)
        end_day = start_day + relativedelta(months=1)
    else:
        start_day = local_today.replace(month=1, day=1)
        end_day = start_day + relativedelta(years=1)
    return datetime.combine(start_day, time.min), datetime.combine(end_day, time.min)


def previous_period_bounds(period, start, end):
    period = (period or "custom").strip().lower()
    if period == "today":
        return start - timedelta(days=1), start
    if period == "week":
        return start - timedelta(days=7), start
    if period == "month":
        return start - relativedelta(months=1), start
    if period == "year":
        return start - relativedelta(years=1), start
    duration = end - start
    return start - duration, start


def _local_date(value):
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc).astimezone(LOCAL_TIMEZONE)


def _display_date(value):
    local = _local_date(value)
    return local.date().isoformat() if local else ""


def _period_label(period, start, end):
    if period in PERIOD_LABELS:
        return PERIOD_LABELS[period]
    start_label = _display_date(start)
    end_label = _display_date(end - timedelta(microseconds=1))
    return f"{start_label} to {end_label}"


def default_granularity(period, start=None, end=None):
    period = (period or "today").strip().lower()
    if period == "today":
        return "hour"
    if period == "year":
        return "month"
    if start and end and (end - start).days > 120:
        return "month"
    return "day"


def analytics_filter_options():
    channels = [
        value
        for (value,) in (
            db.session.query(Order.channel)
            .filter(Order.channel.isnot(None), Order.channel != "")
            .distinct()
            .order_by(Order.channel.asc())
            .all()
        )
    ]
    customers = (
        User.query.filter(User.role == "customer")
        .order_by(User.name.asc(), User.email.asc())
        .limit(200)
        .all()
    )
    return {
        "periods": PERIOD_LABELS,
        "categories": Category.query.order_by(Category.name.asc()).all(),
        "customers": customers,
        "channels": [{"value": value, "label": _channel_label(value)} for value in channels],
    }


def normalize_filters(category_id=None, customer_id=None, channel=None):
    filters = {"category_id": None, "customer_id": None, "channel": None}
    if category_id:
        try:
            parsed = int(category_id)
        except (TypeError, ValueError):
            raise ValueError("Invalid product category filter.")
        if db.session.get(Category, parsed) is None:
            raise ValueError("Selected product category does not exist.")
        filters["category_id"] = parsed
    if customer_id:
        try:
            parsed = int(customer_id)
        except (TypeError, ValueError):
            raise ValueError("Invalid customer filter.")
        user = db.session.get(User, parsed)
        if user is None or (user.role or "").lower() != "customer":
            raise ValueError("Selected customer does not exist.")
        filters["customer_id"] = parsed
    channel = (channel or "").strip()
    if channel:
        exists = (
            db.session.query(Order.id)
            .filter(Order.channel == channel)
            .limit(1)
            .first()
            is not None
        )
        if not exists:
            raise ValueError("Selected sales channel does not exist.")
        filters["channel"] = channel
    return filters


def _order_filter_conditions(start, end, filters=None):
    filters = filters or {}
    conditions = [
        Order.status.in_(REVENUE_ORDER_STATUSES),
        Order.payment_status.in_(REVENUE_PAYMENT_STATUSES),
        Order.placed_at >= start,
        Order.placed_at < end,
    ]
    if filters.get("customer_id"):
        conditions.append(Order.user_id == filters["customer_id"])
    if filters.get("channel"):
        conditions.append(Order.channel == filters["channel"])
    return conditions


def _revenue_order_filters(start, end):
    return tuple(_order_filter_conditions(start, end))


def _item_sales_query(start, end, filters=None):
    filters = filters or {}
    query = (
        db.session.query(
            OrderItem.product_id.label("product_id"),
            func.coalesce(Product.name, func.max(OrderItem.product_name)).label(
                "product_name"
            ),
            func.coalesce(Category.name, "Uncategorized").label("category_name"),
            func.coalesce(func.sum(OrderItem.quantity), 0).label("units_sold"),
            func.coalesce(func.sum(OrderItem.subtotal), 0).label("revenue"),
            func.count(func.distinct(Order.id)).label("order_count"),
        )
        .join(Order, OrderItem.order_id == Order.id)
        .outerjoin(Product, Product.id == OrderItem.product_id)
        .outerjoin(Category, Category.id == Product.category_id)
        .filter(*_order_filter_conditions(start, end, filters))
    )
    if filters.get("category_id"):
        query = query.filter(Product.category_id == filters["category_id"])
    return query.group_by(OrderItem.product_id, Product.name, Category.name)


def _product_sales_query(start, end):
    return _item_sales_query(start, end)


def _unit_cogs_by_product(product_ids=None):
    query = (
        db.session.query(
            ProductMaterial.product_id,
            func.coalesce(
                func.sum(ProductMaterial.quantity_required * RawMaterial.cost_per_unit),
                0,
            ).label("unit_cogs"),
        )
        .join(RawMaterial, RawMaterial.id == ProductMaterial.raw_material_id)
        .group_by(ProductMaterial.product_id)
    )
    if product_ids:
        query = query.filter(ProductMaterial.product_id.in_(product_ids))
    return {
        product_id: _decimal(unit_cogs)
        for product_id, unit_cogs in query.all()
    }


def _sales_metrics(start, end, filters=None):
    filters = filters or {}
    if filters.get("category_id"):
        rows = _item_sales_query(start, end, filters).all()
        revenue = sum((_decimal(row.revenue) for row in rows), Decimal("0"))
        order_count = len({row.product_id for row in rows if row.product_id is not None})
        order_count = (
            db.session.query(func.count(func.distinct(Order.id)))
            .join(OrderItem, OrderItem.order_id == Order.id)
            .join(Product, Product.id == OrderItem.product_id)
            .filter(
                *_order_filter_conditions(start, end, filters),
                Product.category_id == filters["category_id"],
            )
            .scalar()
            or 0
        )
        unit_cogs = _unit_cogs_by_product([row.product_id for row in rows])
        cogs = sum(
            unit_cogs.get(row.product_id, Decimal("0")) * _decimal(row.units_sold)
            for row in rows
        )
    else:
        realized_total = Order.total + func.coalesce(Order.gift_card_redemption_amount, 0)
        revenue, order_count = (
            db.session.query(
                func.coalesce(func.sum(realized_total), 0),
                func.count(Order.id),
            )
            .filter(*_order_filter_conditions(start, end, filters))
            .first()
        )
        revenue = _decimal(revenue)
        order_count = int(order_count or 0)
        rows = _item_sales_query(start, end, filters).all()
        unit_cogs = _unit_cogs_by_product([row.product_id for row in rows])
        cogs = sum(
            unit_cogs.get(row.product_id, Decimal("0")) * _decimal(row.units_sold)
            for row in rows
        )

    cogs = _decimal(cogs).quantize(Decimal("0.01"))
    gross_profit = (revenue - cogs).quantize(Decimal("0.01"))
    average_order = revenue / Decimal(order_count) if order_count else Decimal("0")
    margin = (gross_profit / revenue * Decimal("100")) if revenue else None
    return {
        "revenue": revenue.quantize(Decimal("0.01")),
        "orders": int(order_count or 0),
        "average_order_value": average_order.quantize(Decimal("0.01")),
        "cogs": cogs,
        "gross_profit": gross_profit,
        "profit_margin": margin.quantize(Decimal("0.01")) if margin is not None else None,
    }


def _change(current, previous, inverse=False):
    current = _decimal(current)
    previous = _decimal(previous)
    if previous == 0:
        if current == 0:
            return {"value": None, "direction": "neutral", "label": "—"}
        return {"value": None, "direction": "up" if not inverse else "down", "label": "—"}
    pct = ((current - previous) / abs(previous) * Decimal("100")).quantize(Decimal("0.1"))
    if pct == 0:
        direction = "neutral"
    elif (pct > 0 and not inverse) or (pct < 0 and inverse):
        direction = "up"
    else:
        direction = "down"
    arrow = "↑" if pct > 0 else "↓" if pct < 0 else "→"
    return {"value": float(pct), "direction": direction, "label": f"{arrow} {abs(pct)}% vs previous period"}


def total_revenue(period="today", start_date=None, end_date=None):
    start, end = period_bounds(period, start_date=start_date, end_date=end_date)
    return _sales_metrics(start, end)["revenue"]


def _serialize_product_row(row, unit_cogs=None):
    if row is None:
        return None
    unit_cogs = unit_cogs or {}
    units = _decimal(row.units_sold)
    cogs = (unit_cogs.get(row.product_id, Decimal("0")) * units).quantize(Decimal("0.01"))
    revenue = _decimal(row.revenue).quantize(Decimal("0.01"))
    profit = (revenue - cogs).quantize(Decimal("0.01"))
    return {
        "product_id": row.product_id,
        "product_name": row.product_name or "Unknown product",
        "category": row.category_name or "Uncategorized",
        "units_sold": int(row.units_sold or 0),
        "revenue": float(revenue),
        "cogs": float(cogs),
        "profit": float(profit),
    }


def units_sold(period="today", start_date=None, end_date=None, limit=None):
    start, end = period_bounds(period, start_date=start_date, end_date=end_date)
    query = _item_sales_query(start, end).order_by(desc("units_sold"), desc("revenue"))
    if limit:
        query = query.limit(limit)
    rows = query.all()
    unit_cogs = _unit_cogs_by_product([row.product_id for row in rows])
    return [_serialize_product_row(row, unit_cogs) for row in rows]


def top_selling_product(period="today", start_date=None, end_date=None):
    start, end = period_bounds(period, start_date=start_date, end_date=end_date)
    by_units = (
        _item_sales_query(start, end)
        .order_by(desc("units_sold"), desc("revenue"))
        .limit(1)
        .first()
    )
    by_revenue = (
        _item_sales_query(start, end)
        .order_by(desc("revenue"), desc("units_sold"))
        .limit(1)
        .first()
    )
    unit_cogs = _unit_cogs_by_product(
        [row.product_id for row in (by_units, by_revenue) if row is not None]
    )
    return {
        "by_units": _serialize_product_row(by_units, unit_cogs),
        "by_revenue": _serialize_product_row(by_revenue, unit_cogs),
    }


def _bucket_label(value, granularity):
    local = _local_date(value)
    if granularity == "hour":
        return local.strftime("%H:00")
    if granularity == "month":
        return local.strftime("%Y-%m")
    return local.strftime("%Y-%m-%d")


def _bucket_labels(start, end, granularity):
    local_start = _local_date(start)
    local_end = _local_date(end)
    labels = []
    if granularity == "hour":
        return [f"{hour:02d}:00" for hour in range(24)]
    if granularity == "month":
        cursor = datetime.combine(local_start.date().replace(day=1), time.min)
        while cursor < local_end.replace(tzinfo=None):
            labels.append(cursor.strftime("%Y-%m"))
            cursor += relativedelta(months=1)
        return labels
    cursor = local_start.date()
    end_day = local_end.date()
    while cursor < end_day:
        labels.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return labels


def revenue_trend(period="month", granularity=None, start_date=None, end_date=None, filters=None):
    start, end = period_bounds(period, start_date=start_date, end_date=end_date)
    granularity = (granularity or default_granularity(period, start, end)).strip().lower()
    if granularity not in {"hour", "day", "month"}:
        raise ValueError("granularity must be hour, day, or month.")

    rows = (
        db.session.query(
            Order.id,
            Order.placed_at,
            Order.total,
            Order.gift_card_redemption_amount,
        )
        .filter(*_order_filter_conditions(start, end, filters))
        .all()
    )
    order_ids = [row.id for row in rows]
    category_revenue = {}
    if filters and filters.get("category_id") and order_ids:
        category_revenue = dict(
            db.session.query(
                OrderItem.order_id,
                func.coalesce(func.sum(OrderItem.subtotal), 0),
            )
            .join(Product, Product.id == OrderItem.product_id)
            .filter(
                OrderItem.order_id.in_(order_ids),
                Product.category_id == filters["category_id"],
            )
            .group_by(OrderItem.order_id)
            .all()
        )

    buckets = {label: {"label": label, "revenue": 0.0, "orders": 0} for label in _bucket_labels(start, end, granularity)}
    for row in rows:
        if filters and filters.get("category_id") and row.id not in category_revenue:
            continue
        label = _bucket_label(row.placed_at, granularity)
        if label not in buckets:
            buckets[label] = {"label": label, "revenue": 0.0, "orders": 0}
        revenue = (
            _decimal(category_revenue[row.id])
            if filters and filters.get("category_id")
            else _decimal(row.total) + _decimal(row.gift_card_redemption_amount)
        )
        buckets[label]["revenue"] += float(revenue)
        buckets[label]["orders"] += 1
    return list(buckets.values())


def product_performance(start, end, filters=None, limit=10):
    rows = _item_sales_query(start, end, filters).all()
    unit_cogs = _unit_cogs_by_product([row.product_id for row in rows])
    products = [_serialize_product_row(row, unit_cogs) for row in rows]
    products.sort(key=lambda row: (row["units_sold"], row["revenue"]), reverse=True)
    by_units = products[:limit]
    products_by_revenue = sorted(products, key=lambda row: row["revenue"], reverse=True)[:limit]
    products_by_profit = sorted(products, key=lambda row: row["profit"], reverse=True)[:limit]
    return {"by_units": by_units, "by_revenue": products_by_revenue, "by_profit": products_by_profit}


def category_performance(start, end, filters=None):
    filters = filters or {}
    rows = (
        db.session.query(
            func.coalesce(Category.name, "Uncategorized").label("category"),
            func.coalesce(func.sum(OrderItem.quantity), 0).label("units_sold"),
            func.coalesce(func.sum(OrderItem.subtotal), 0).label("revenue"),
        )
        .join(Order, Order.id == OrderItem.order_id)
        .outerjoin(Product, Product.id == OrderItem.product_id)
        .outerjoin(Category, Category.id == Product.category_id)
        .filter(*_order_filter_conditions(start, end, filters))
        .group_by(Category.name)
        .order_by(desc("revenue"))
        .limit(8)
        .all()
    )
    if filters.get("category_id"):
        rows = [row for row in rows if row.category]
    return [
        {"category": row.category or "Uncategorized", "units_sold": int(row.units_sold or 0), "revenue": _money(row.revenue)}
        for row in rows
    ]


def _channel_label(channel):
    normalized = (channel or "").strip()
    labels = {
        "online": "Website",
        "web": "Website",
        "pos": "Counter / POS",
        "counter": "Counter / POS",
        "qr": "QR Menu",
        "dine_in": "Dine-in",
    }
    return labels.get(normalized.lower(), normalized.replace("_", " ").title() or "Untracked")


def sales_by_channel(start, end, filters=None):
    rows = (
        db.session.query(
            func.coalesce(Order.channel, "untracked").label("channel"),
            func.count(Order.id).label("orders"),
            func.coalesce(func.sum(Order.total + func.coalesce(Order.gift_card_redemption_amount, 0)), 0).label("revenue"),
        )
        .filter(*_order_filter_conditions(start, end, filters))
        .group_by(Order.channel)
        .order_by(desc("revenue"))
        .all()
    )
    return [
        {"channel": row.channel or "untracked", "label": _channel_label(row.channel), "orders": int(row.orders or 0), "revenue": _money(row.revenue)}
        for row in rows
    ]


def _credit_order_filter(start=None, end=None, filters=None):
    filters = filters or {}
    conditions = [
        ~Order.status.in_(("CANCELLED", "REFUNDED")),
        ~Order.payment_status.in_(("PAID", "REFUNDED", "CANCELLED")),
    ]
    if start is not None:
        conditions.append(Order.placed_at >= start)
    if end is not None:
        conditions.append(Order.placed_at < end)
    if filters.get("customer_id"):
        conditions.append(Order.user_id == filters["customer_id"])
    if filters.get("channel"):
        conditions.append(Order.channel == filters["channel"])
    return conditions


def credit_metrics(start, end, filters=None):
    today = _now_local().date()
    week_end = today + timedelta(days=7)
    period_orders = Order.query.filter(*_credit_order_filter(start, end, filters))
    all_orders = Order.query.filter(*_credit_order_filter(None, None, filters))
    outstanding = _decimal(period_orders.with_entities(func.coalesce(func.sum(Order.total), 0)).scalar())
    due_this_week = _decimal(
        all_orders.filter(Order.delivery_date >= today, Order.delivery_date <= week_end)
        .with_entities(func.coalesce(func.sum(Order.total), 0))
        .scalar()
    )
    overdue = _decimal(
        all_orders.filter(Order.delivery_date.isnot(None), Order.delivery_date < today)
        .with_entities(func.coalesce(func.sum(Order.total), 0))
        .scalar()
    )
    collected = _decimal(
        db.session.query(func.coalesce(func.sum(Payment.amount), 0))
        .filter(Payment.status == "PAID", Payment.paid_at >= start, Payment.paid_at < end)
        .scalar()
    )
    customer_rows = (
        db.session.query(
            User.id,
            User.name,
            User.email,
            func.coalesce(func.sum(Order.total), 0).label("outstanding"),
            func.coalesce(
                func.sum(
                    case(
                        (Order.delivery_date < today, Order.total),
                        else_=0,
                    )
                ),
                0,
            ).label("overdue"),
        )
        .join(Order, Order.user_id == User.id)
        .filter(*_credit_order_filter(None, None, filters))
        .group_by(User.id, User.name, User.email)
        .order_by(desc("outstanding"))
        .limit(8)
        .all()
    )
    top_customers = []
    for row in customer_rows:
        amount = _decimal(row.outstanding)
        overdue_amount = _decimal(row.overdue)
        if overdue_amount > 0:
            risk = "High"
        elif amount > 0:
            risk = "Medium"
        else:
            risk = "Low"
        top_customers.append(
            {
                "customer": row.name or row.email,
                "credit_limit": None,
                "outstanding": _money(amount),
                "overdue": _money(overdue_amount),
                "utilization": None,
                "risk": risk,
            }
        )
    return {
        "total_outstanding": _money(outstanding),
        "due_this_week": _money(due_this_week),
        "overdue_amount": _money(overdue),
        "credit_collected": _money(collected),
        "customers_near_limit": None,
        "top_customers": top_customers,
        "credit_limit_available": False,
    }


def inventory_metrics():
    today = _now_local().date()
    materials = RawMaterial.query.filter(RawMaterial.is_active == True).all()
    value = sum((material.inventory_value for material in materials), Decimal("0"))
    low = sum(1 for material in materials if material.stock_status == "low_stock")
    out = sum(1 for material in materials if material.stock_status == "out_of_stock")
    expiring = (
        MaterialBatch.query.join(RawMaterial)
        .filter(
            RawMaterial.is_active == True,
            MaterialBatch.remaining_quantity > 0,
            MaterialBatch.expiry_date.isnot(None),
            MaterialBatch.expiry_date >= today,
            MaterialBatch.expiry_date <= today + timedelta(days=14),
        )
        .count()
    )
    return {
        "current_value": _money(value),
        "low_stock_items": low,
        "out_of_stock_items": out,
        "expiring_soon": expiring,
        "raw_materials_requiring_attention": low + out + expiring,
    }


def wastage_metrics(start, end):
    rows = (
        db.session.query(
            RawMaterial.name,
            RawMaterial.unit,
            StockMovement.reason,
            func.coalesce(func.sum(func.abs(StockMovement.change_amount)), 0).label("quantity"),
            func.coalesce(func.sum(func.abs(StockMovement.change_amount) * RawMaterial.cost_per_unit), 0).label("cost"),
        )
        .join(RawMaterial, RawMaterial.id == StockMovement.raw_material_id)
        .filter(
            StockMovement.reason.in_(BAD_STOCK_REASONS),
            StockMovement.created_at >= start,
            StockMovement.created_at < end,
        )
        .group_by(RawMaterial.name, RawMaterial.unit, StockMovement.reason)
        .order_by(desc("cost"))
        .limit(8)
        .all()
    )
    total_cost = sum((_decimal(row.cost) for row in rows), Decimal("0"))
    total_quantity = sum((_decimal(row.quantity) for row in rows), Decimal("0"))
    inventory_value = _decimal(inventory_metrics()["current_value"])
    wastage_rate = (total_cost / inventory_value * Decimal("100")) if inventory_value else None
    return {
        "wastage_value": _money(total_cost),
        "quantity_wasted": float(total_quantity),
        "wastage_rate": float(wastage_rate.quantize(Decimal("0.01"))) if wastage_rate is not None else None,
        "items": [
            {
                "item": row.name,
                "quantity": float(_decimal(row.quantity)),
                "unit": row.unit,
                "waste_cost": _money(row.cost),
                "reason": (row.reason or "").replace("_", " ").title(),
            }
            for row in rows
        ],
    }


def customer_insights(start, end, filters=None):
    filters = filters or {}
    period_customer_ids = [
        row[0]
        for row in db.session.query(Order.user_id)
        .filter(*_order_filter_conditions(start, end, filters))
        .distinct()
        .all()
    ]
    if not period_customer_ids:
        return {
            "new_customers": 0,
            "returning_customers": 0,
            "repeat_purchase_rate": 0.0,
            "active_customers": 0,
            "top_customers": [],
        }

    prior_customer_ids = {
        row[0]
        for row in db.session.query(Order.user_id)
        .filter(
            Order.user_id.in_(period_customer_ids),
            Order.placed_at < start,
            Order.status.in_(REVENUE_ORDER_STATUSES),
            Order.payment_status.in_(REVENUE_PAYMENT_STATUSES),
        )
        .distinct()
        .all()
    }
    returning = len(prior_customer_ids)
    active = len(period_customer_ids)
    new = active - returning

    outstanding_by_customer = dict(
        db.session.query(Order.user_id, func.coalesce(func.sum(Order.total), 0))
        .filter(*_credit_order_filter(None, None, filters), Order.user_id.in_(period_customer_ids))
        .group_by(Order.user_id)
        .all()
    )
    rows = (
        db.session.query(
            User.id,
            User.name,
            User.email,
            func.count(Order.id).label("orders"),
            func.coalesce(func.sum(Order.total + func.coalesce(Order.gift_card_redemption_amount, 0)), 0).label("revenue"),
        )
        .join(Order, Order.user_id == User.id)
        .filter(*_order_filter_conditions(start, end, filters))
        .group_by(User.id, User.name, User.email)
        .order_by(desc("revenue"))
        .limit(8)
        .all()
    )
    top_customers = []
    for row in rows:
        orders = int(row.orders or 0)
        revenue = _decimal(row.revenue)
        top_customers.append(
            {
                "customer": row.name or row.email,
                "orders": orders,
                "revenue": _money(revenue),
                "average_order": _money(revenue / Decimal(orders) if orders else 0),
                "outstanding_credit": _money(outstanding_by_customer.get(row.id, 0)),
            }
        )
    return {
        "new_customers": new,
        "returning_customers": returning,
        "repeat_purchase_rate": round((returning / active) * 100, 2) if active else 0.0,
        "active_customers": active,
        "top_customers": top_customers,
    }


def peak_sales(start, end, filters=None):
    rows = (
        db.session.query(Order.placed_at)
        .filter(*_order_filter_conditions(start, end, filters))
        .all()
    )
    matrix = [[0 for _hour in range(24)] for _day in range(7)]
    for (placed_at,) in rows:
        local = _local_date(placed_at)
        matrix[local.weekday()][local.hour] += 1
    max_value = max((max(row) for row in matrix), default=0)
    return {
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "hours": list(range(24)),
        "matrix": matrix,
        "max": max_value,
    }


def demand_forecast_summary():
    tomorrow = _now_local().date() + timedelta(days=1)
    rows = (
        db.session.query(Product.name, func.coalesce(func.sum(ProductionPlan.forecast_quantity), 0))
        .join(Product, Product.id == ProductionPlan.product_id)
        .filter(
            ProductionPlan.planned_date >= datetime.combine(tomorrow, time.min),
            ProductionPlan.planned_date < datetime.combine(tomorrow + timedelta(days=1), time.min),
        )
        .group_by(Product.name)
        .order_by(desc(func.coalesce(func.sum(ProductionPlan.forecast_quantity), 0)))
        .limit(5)
        .all()
    )
    total = sum(int(quantity or 0) for _name, quantity in rows)
    return {
        "tomorrow_expected_demand": total,
        "products_expected_to_increase": [{"product": name, "quantity": int(quantity or 0)} for name, quantity in rows if int(quantity or 0) > 0],
        "products_expected_to_decrease": [],
        "high_demand_warning": total >= 50,
    }


def digital_engagement(start, end):
    event_counts = dict(
        db.session.query(ConversionEvent.event_name, func.count(ConversionEvent.id))
        .filter(ConversionEvent.created_at >= start, ConversionEvent.created_at < end)
        .group_by(ConversionEvent.event_name)
        .all()
    )
    delivered_paid_orders = Order.query.filter(*_revenue_order_filters(start, end)).count()
    page_views = int(event_counts.get("page_view", 0))
    purchases = int(event_counts.get("purchase", 0) or delivered_paid_orders)
    return {
        "page_views": page_views,
        "unique_visitors": None,
        "qr_scans": TableMenuScan.query.filter(TableMenuScan.created_at >= start, TableMenuScan.created_at < end).count(),
        "add_to_cart": int(event_counts.get("add_to_cart", 0)),
        "checkout_started": int(event_counts.get("begin_checkout", 0)),
        "purchases": purchases,
        "purchase_conversion_rate": round((purchases / page_views) * 100, 2) if page_views else 0.0,
        "orders_created": Order.query.filter(Order.placed_at >= start, Order.placed_at < end).count(),
    }


def profit_series(trend):
    return [
        {
            "label": point["label"],
            "revenue": point["revenue"],
            "cost": 0,
            "profit": point["revenue"],
        }
        for point in trend
    ]


def analytics_payload(period="month", granularity=None, start_date=None, end_date=None, filters=None):
    filters = normalize_filters(**(filters or {}))
    if start_date or end_date:
        period = "custom"
    start, end = period_bounds(period, start_date=start_date, end_date=end_date)
    previous_start, previous_end = previous_period_bounds(period, start, end)
    granularity = granularity or default_granularity(period, start, end)

    sales = _sales_metrics(start, end, filters)
    previous_sales = _sales_metrics(previous_start, previous_end, filters)
    credit = credit_metrics(start, end, filters)
    previous_credit = credit_metrics(previous_start, previous_end, filters)
    trend = revenue_trend(period, granularity=granularity, start_date=start_date, end_date=end_date, filters=filters)
    products = product_performance(start, end, filters)

    kpis = [
        {"key": "revenue", "label": "Revenue", "value": _money(sales["revenue"]), "format": "currency", "comparison": _change(sales["revenue"], previous_sales["revenue"])},
        {"key": "orders", "label": "Orders", "value": sales["orders"], "format": "number", "comparison": _change(sales["orders"], previous_sales["orders"])},
        {"key": "average_order_value", "label": "Average Order Value", "value": _money(sales["average_order_value"]), "format": "currency", "comparison": _change(sales["average_order_value"], previous_sales["average_order_value"])},
        {"key": "gross_profit", "label": "Gross Profit", "value": _money(sales["gross_profit"]), "format": "currency", "comparison": _change(sales["gross_profit"], previous_sales["gross_profit"])},
        {"key": "profit_margin", "label": "Profit Margin", "value": float(sales["profit_margin"] or 0), "format": "percent", "comparison": _change(sales["profit_margin"] or 0, previous_sales["profit_margin"] or 0)},
        {"key": "outstanding_credit", "label": "Outstanding Credit", "value": credit["total_outstanding"], "format": "currency", "comparison": _change(credit["total_outstanding"], previous_credit["total_outstanding"], inverse=True)},
    ]

    return {
        "period": period,
        "period_label": _period_label(period, start, end),
        "granularity": granularity,
        "start_date": _display_date(start),
        "end_date": _display_date(end - timedelta(microseconds=1)),
        "previous_period": {"start_date": _display_date(previous_start), "end_date": _display_date(previous_end - timedelta(microseconds=1))},
        "filters": filters,
        "kpis": kpis,
        "sales": {key: (_money(value) if isinstance(value, Decimal) else value) for key, value in sales.items()},
        "revenue": _money(sales["revenue"]),
        "trend": trend,
        "units_sold": products["by_units"],
        "top_sellers": {
            "by_units": products["by_units"][0] if products["by_units"] else None,
            "by_revenue": products["by_revenue"][0] if products["by_revenue"] else None,
        },
        "product_performance": products,
        "category_performance": category_performance(start, end, filters),
        "sales_by_channel": sales_by_channel(start, end, filters),
        "profit_analysis": {
            "revenue": _money(sales["revenue"]),
            "cogs": _money(sales["cogs"]),
            "gross_profit": _money(sales["gross_profit"]),
            "profit_margin": float(sales["profit_margin"] or 0),
            "series": profit_series(trend),
            "uses_recipe_costs": True,
        },
        "credit": credit,
        "inventory": inventory_metrics(),
        "wastage": wastage_metrics(start, end),
        "customers": customer_insights(start, end, filters),
        "peak_sales": peak_sales(start, end, filters),
        "demand_forecast": demand_forecast_summary(),
        "conversion": digital_engagement(start, end),
    }
