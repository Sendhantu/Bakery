import re
from collections import defaultdict

from sqlalchemy import case, func, or_
from sqlalchemy.orm import selectinload

from models import (
    Category,
    Coupon,
    Delivery,
    DeliveryAgent,
    Order,
    OrderItem,
    Product,
    ProductVariant,
    RawMaterial,
    Review,
    User,
    Wishlist,
    db,
)
from clock import utcnow


def paginate_query(query, page, per_page):
    return query.paginate(page=page, per_page=per_page, error_out=False)


def page_args(default_per_page=12, max_per_page=50):
    from flask import request

    page = request.args.get("page", 1, type=int) or 1
    per_page = request.args.get("per_page", default_per_page, type=int) or default_per_page
    return max(1, page), max(1, min(per_page, max_per_page))


def enrich_products(products):
    product_ids = [product.id for product in products]
    if not product_ids:
        return products

    review_rows = (
        db.session.query(
            Review.product_id,
            func.count(Review.id),
            func.coalesce(func.avg(Review.rating), 0),
        )
        .filter(Review.product_id.in_(product_ids))
        .group_by(Review.product_id)
        .all()
    )
    review_stats = {
        product_id: {"count": int(count or 0), "avg": round(float(avg or 0), 1)}
        for product_id, count, avg in review_rows
    }

    variant_rows = (
        db.session.query(
            ProductVariant.product_id,
            func.min(ProductVariant.id),
            func.coalesce(func.sum(ProductVariant.stock), 0),
        )
        .filter(ProductVariant.product_id.in_(product_ids))
        .group_by(ProductVariant.product_id)
        .all()
    )
    variant_stats = {
        product_id: {
            "default_variant_id": variant_id,
            "total_stock": int(total_stock or 0),
        }
        for product_id, variant_id, total_stock in variant_rows
    }

    for product in products:
        review_info = review_stats.get(product.id, {"count": 0, "avg": 0})
        variant_info = variant_stats.get(
            product.id, {"default_variant_id": None, "total_stock": 0}
        )
        product._review_count_cache = review_info["count"]
        product._avg_rating_cache = review_info["avg"]
        product._default_variant_id_cache = variant_info["default_variant_id"]
        product._total_stock_cache = variant_info["total_stock"]

    return products


def enrich_orders(orders):
    order_ids = [order.id for order in orders]
    if not order_ids:
        return orders

    item_count_rows = (
        db.session.query(OrderItem.order_id, func.count(OrderItem.id))
        .filter(OrderItem.order_id.in_(order_ids))
        .group_by(OrderItem.order_id)
        .all()
    )
    item_counts = {
        order_id: int(item_count or 0) for order_id, item_count in item_count_rows
    }

    preview_rows = (
        db.session.query(
            OrderItem.order_id,
            OrderItem.product_name,
            OrderItem.quantity,
        )
        .filter(OrderItem.order_id.in_(order_ids))
        .order_by(OrderItem.order_id.asc(), OrderItem.id.asc())
        .all()
    )
    previews = defaultdict(list)
    for order_id, product_name, quantity in preview_rows:
        if len(previews[order_id]) >= 3:
            continue
        previews[order_id].append(
            {"product_name": product_name, "quantity": quantity}
        )

    for order in orders:
        order.item_count = item_counts.get(order.id, 0)
        order.preview_items = previews.get(order.id, [])
        order.preview_remaining = max(0, order.item_count - len(order.preview_items))

    return orders


def get_customer_orders_page(user_id, page, per_page):
    pagination = (
        Order.query.filter_by(user_id=user_id)
        .order_by(Order.placed_at.desc())
        .paginate(page=page, per_page=per_page, error_out=False)
    )
    enrich_orders(pagination.items)
    return pagination


def _customer_preference_context(customer_id):
    if not customer_id:
        return {
            "wishlist_product_ids": [],
            "ordered_product_ids": [],
            "preferred_category_ids": [],
        }

    wishlist_product_ids = [
        row[0]
        for row in db.session.query(Wishlist.product_id)
        .filter(Wishlist.user_id == customer_id)
        .all()
    ]
    ordered_product_ids = [
        row[0]
        for row in db.session.query(OrderItem.product_id)
        .join(Order, Order.id == OrderItem.order_id)
        .filter(
            Order.user_id == customer_id,
            OrderItem.product_id.isnot(None),
        )
        .group_by(OrderItem.product_id)
        .order_by(func.sum(OrderItem.quantity).desc())
        .all()
    ]
    preferred_product_ids = list(
        dict.fromkeys(wishlist_product_ids + ordered_product_ids)
    )
    preferred_category_ids = []
    if preferred_product_ids:
        preferred_category_ids = [
            row[0]
            for row in db.session.query(Product.category_id, func.count(Product.id))
            .filter(
                Product.id.in_(preferred_product_ids),
                Product.category_id.isnot(None),
            )
            .group_by(Product.category_id)
            .order_by(func.count(Product.id).desc())
            .all()
        ]

    return {
        "wishlist_product_ids": wishlist_product_ids,
        "ordered_product_ids": ordered_product_ids,
        "preferred_category_ids": preferred_category_ids,
    }


def get_customer_products_page(filters, page, per_page):
    q = filters.get("q")
    cat_id = filters.get("category")
    eggless = filters.get("eggless")
    min_price = filters.get("min_price")
    max_price = filters.get("max_price")
    occasion = filters.get("occasion")
    sort = filters.get("sort") or "featured"
    customer_id = filters.get("customer_id")

    if filters.get("lead_hours") is None and q and sort in {"featured", "relevance"} and eggless is None and not occasion:
        import os

        import meilisearch

        try:
            client = meilisearch.Client(
                os.environ.get("MEILI_HOST", "http://127.0.0.1:7700"),
                os.environ.get("MEILI_MASTER_KEY", "masterKey123"),
            )
            index = client.index("products")

            filter_arr = ["is_active = true"]
            if cat_id:
                filter_arr.append(f"category_id = {cat_id}")
            if min_price:
                filter_arr.append(f"price >= {min_price}")
            if max_price:
                filter_arr.append(f"price <= {max_price}")

            results = index.search(
                q,
                {
                    "filter": filter_arr,
                    "offset": (page - 1) * per_page,
                    "limit": per_page,
                },
            )

            product_ids = [hit["id"] for hit in results["hits"]]
            if product_ids:
                query = Product.query.options(selectinload(Product.category)).filter(
                    Product.id.in_(product_ids)
                )
                items = query.all()
                items.sort(key=lambda item: product_ids.index(item.id))
                enrich_products(items)

                class MockPagination:
                    def __init__(self, items, total):
                        self.items = items
                        self.total = total
                        self.page = page
                        self.per_page = per_page
                        self.pages = (total + per_page - 1) // per_page
                        self.has_prev = page > 1
                        self.has_next = page < self.pages
                        self.prev_num = page - 1
                        self.next_num = page + 1

                    def iter_pages(
                        self,
                        left_edge=2,
                        left_current=2,
                        right_current=4,
                        right_edge=2,
                    ):
                        last = 0
                        for num in range(1, self.pages + 1):
                            if (
                                num <= left_edge
                                or (
                                    num > self.page - left_current - 1
                                    and num < self.page + right_current
                                )
                                or num > self.pages - right_edge
                            ):
                                if last + 1 != num:
                                    yield None
                                yield num
                                last = num

                return MockPagination(items, results["estimatedTotalHits"])
        except Exception:
            pass

    query = Product.query.options(selectinload(Product.category)).filter_by(is_active=True)
    lead_hours = filters.get("lead_hours")
    if lead_hours is not None:
        query = query.filter(Product.variants.any(ProductVariant.stock > 0))
        if lead_hours < 0:
            query = query.filter(False)
        else:
            query = query.filter(or_(Product.preorder_required.is_not(True),
                                     func.coalesce(Product.minimum_notice_hours, 24) <= lead_hours))
    if q:
        like = f"%{q}%"
        query = query.filter(
            or_(
                Product.name.ilike(like),
                Product.description.ilike(like),
                Product.ingredients.ilike(like),
                Product.occasion_tags.ilike(like),
                Product.category.has(Category.name.ilike(like)),
            )
        )
    if cat_id:
        query = query.filter_by(category_id=cat_id)
    if eggless == 1:
        query = query.filter_by(is_eggless=True)
    elif eggless == 0:
        query = query.filter_by(is_eggless=False)
    if occasion:
        query = query.filter(Product.occasion_tags.ilike(f"%{occasion}%"))
    if min_price:
        query = query.filter(Product.base_price >= min_price)
    if max_price:
        query = query.filter(Product.base_price <= max_price)

    if sort == "price_asc":
        query = query.order_by(Product.base_price.asc(), Product.created_at.desc())
    elif sort == "price_desc":
        query = query.order_by(Product.base_price.desc(), Product.created_at.desc())
    elif sort == "newest":
        query = query.order_by(Product.created_at.desc())
    elif sort == "rating":
        rating_subquery = (
            db.session.query(
                Review.product_id.label("product_id"),
                func.coalesce(func.avg(Review.rating), 0).label("avg_rating"),
                func.count(Review.id).label("review_count"),
            )
            .group_by(Review.product_id)
            .subquery()
        )
        query = (
            query.outerjoin(rating_subquery, rating_subquery.c.product_id == Product.id)
            .order_by(
                func.coalesce(rating_subquery.c.avg_rating, 0).desc(),
                func.coalesce(rating_subquery.c.review_count, 0).desc(),
                Product.created_at.desc(),
            )
        )
    elif sort == "recommended":
        preference = _customer_preference_context(customer_id)
        conditions = []
        if preference["wishlist_product_ids"]:
            conditions.append((Product.id.in_(preference["wishlist_product_ids"]), 80))
        if preference["ordered_product_ids"]:
            conditions.append((Product.id.in_(preference["ordered_product_ids"]), 60))
        if preference["preferred_category_ids"]:
            conditions.append(
                (Product.category_id.in_(preference["preferred_category_ids"]), 30)
            )
        conditions.append((Product.is_featured.is_(True), 10))
        preference_score = case(*conditions, else_=0)
        query = query.order_by(
            preference_score.desc(),
            Product.is_featured.desc(),
            Product.created_at.desc(),
        )
    else:
        query = query.order_by(Product.is_featured.desc(), Product.created_at.desc())

    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    enrich_products(pagination.items)
    return pagination


def get_customer_wishlist_page(user_id, page, per_page):
    pagination = (
        Wishlist.query.options(
            selectinload(Wishlist.product).selectinload(Product.category)
        )
        .filter_by(user_id=user_id)
        .order_by(Wishlist.added_at.desc())
        .paginate(page=page, per_page=per_page, error_out=False)
    )
    enrich_products([item.product for item in pagination.items if item.product])
    return pagination


def get_admin_products_page(search, page, per_page):
    query = Product.query.options(selectinload(Product.category))
    if search:
        query = query.filter(Product.name.ilike(f"%{search}%"))
    pagination = (
        query.order_by(Product.is_active.desc(), Product.created_at.desc())
        .paginate(page=page, per_page=per_page, error_out=False)
    )
    enrich_products(pagination.items)
    return pagination


def get_admin_orders_page(status, scope, search, page, per_page):
    query = Order.query.options(selectinload(Order.customer))
    if status:
        query = query.filter_by(status=status)
    if search:
        like = f"%{search}%"
        query = query.join(Order.customer).filter(
            (Order.order_number.ilike(like))
            | (User.name.ilike(like))
            | (User.email.ilike(like))
            | (Order.phone.ilike(like))
        )
    if scope:
        today = func.date(Order.placed_at)
        if scope == "today":
            from datetime import datetime

            query = query.filter(today == utcnow().date())
        elif scope == "pending":
            query = query.filter(Order.status.in_(["PLACED", "PREPARING"]))

    pagination = query.order_by(Order.placed_at.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )
    enrich_orders(pagination.items)
    return pagination


def get_admin_customers_page(search, page, per_page):
    query = User.query.filter_by(role="customer")
    if search:
        like = f"%{search}%"
        query = query.filter((User.name.ilike(like)) | (User.email.ilike(like)))

    pagination = query.order_by(User.created_at.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )
    user_ids = [user.id for user in pagination.items]
    order_counts = {}
    if user_ids:
        order_rows = (
            db.session.query(Order.user_id, func.count(Order.id))
            .filter(Order.user_id.in_(user_ids))
            .group_by(Order.user_id)
            .all()
        )
        order_counts = {user_id: int(count or 0) for user_id, count in order_rows}

    for user in pagination.items:
        user.order_count = order_counts.get(user.id, 0)

    return pagination


def get_admin_raw_materials_page(search, page, per_page):
    query = RawMaterial.query
    if search:
        query = query.filter(RawMaterial.name.ilike(f"%{search}%"))
    return query.order_by(RawMaterial.is_active.desc(), RawMaterial.name.asc()).paginate(
        page=page, per_page=per_page, error_out=False
    )


def get_admin_coupons_page(search, page, per_page):
    query = Coupon.query
    if search:
        query = query.filter(Coupon.code.ilike(f"%{search}%"))
    pagination = query.order_by(Coupon.id.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )
    for coupon in pagination.items:
        coupon.is_currently_valid = coupon.is_valid()
    return pagination


def get_admin_agents():
    agents = DeliveryAgent.query.order_by(DeliveryAgent.name.asc()).all()
    agent_ids = [agent.id for agent in agents]
    delivery_counts = {}
    if agent_ids:
        delivery_rows = (
            db.session.query(Delivery.agent_id, func.count(Delivery.id))
            .filter(Delivery.agent_id.in_(agent_ids))
            .group_by(Delivery.agent_id)
            .all()
        )
        delivery_counts = {
            agent_id: int(count or 0) for agent_id, count in delivery_rows
        }

    for agent in agents:
        agent.delivery_count = delivery_counts.get(agent.id, 0)

    return agents


def get_category_summaries():
    categories = Category.query.order_by(Category.name.asc()).all()
    category_ids = [category.id for category in categories]
    product_counts = {}
    if category_ids:
        rows = (
            db.session.query(Product.category_id, func.count(Product.id))
            .filter(Product.category_id.in_(category_ids))
            .group_by(Product.category_id)
            .all()
        )
        product_counts = {
            category_id: int(count or 0) for category_id, count in rows
        }

    for category in categories:
        category.product_count = product_counts.get(category.id, 0)
    return categories


def build_category_revenue_rows(category_revenue):
    normalized_rows = [
        {"name": name, "revenue": int(revenue or 0)}
        for name, revenue in category_revenue
    ]
    max_revenue = max((row["revenue"] for row in normalized_rows), default=1)
    for row in normalized_rows:
        row["width_pct"] = (
            round((row["revenue"] / max_revenue) * 100, 1) if max_revenue else 0
        )
    return normalized_rows


# ─────────────────────────────────────────────────────────────
# HOMEPAGE HELPERS
# ─────────────────────────────────────────────────────────────
HOME_CELEBRATIONS = [
    ("birthday", "Birthdays", "🎂"),
    ("anniversary", "Anniversaries", "💞"),
    ("wedding", "Weddings", "💍"),
    ("valentines", "Valentine's Day", "💐"),
    ("christmas", "Christmas", "🎄"),
    ("diwali", "Diwali", "🪔"),
    ("newyear", "New Year", "🥂"),
    ("party", "Parties", "🎉"),
    ("celebration", "Celebrations", "✨"),
    ("gift", "Gifting", "🎁"),
]


def get_home_bestsellers(limit=8):
    """Return (products, has_real_sales) ordered by actual units sold.

    Sales come from delivered, paid orders (see ``analytics_service``). When
    there is no sales history the featured products are returned instead and
    ``has_real_sales`` is ``False`` so the UI can label the section honestly.
    """
    from services import analytics_service

    products = []
    try:
        rows = analytics_service.units_sold(period="year", limit=limit)
    except Exception:
        rows = []
    ordered_ids = [row["product_id"] for row in rows if row.get("product_id")]
    if ordered_ids:
        found = {
            product.id: product
            for product in Product.query.filter(
                Product.id.in_(ordered_ids), Product.is_active.is_(True)
            ).all()
        }
        products = [found[pid] for pid in ordered_ids if pid in found]

    has_real_sales = bool(products)
    if not products:
        products = (
            Product.query.filter_by(is_featured=True, is_active=True)
            .order_by(Product.created_at.desc())
            .limit(limit)
            .all()
        )
    enrich_products(products)
    return products[:limit], has_real_sales


def get_home_fresh_bakes(limit=8, exclude_ids=None):
    """Return active products that are genuinely in stock right now.

    Only real availability is used — no invented freshness dates or stock
    levels. Products already shown elsewhere can be excluded to avoid
    duplicate rows.
    """
    exclude_ids = set(exclude_ids or [])
    query = (
        Product.query.join(ProductVariant)
        .filter(Product.is_active.is_(True))
        .group_by(Product.id)
        .having(func.coalesce(func.sum(ProductVariant.stock), 0) > 0)
        .order_by(Product.created_at.desc(), Product.id.desc())
    )
    products = [
        product
        for product in query.limit(limit + len(exclude_ids) + 5).all()
        if product.id not in exclude_ids
    ]
    if not products:
        products = query.limit(limit).all()
    products = products[:limit]
    enrich_products(products)
    return products


def get_home_celebrations(limit=6):
    """Build celebration cards from occasion tags that real products carry."""
    products = Product.query.filter(Product.is_active.is_(True)).all()
    counts = defaultdict(int)
    sample = {}
    for product in products:
        tags = {
            tag
            for tag in re.split(r"[,\s]+", (product.occasion_tags or "").lower())
            if tag
        }
        for key, _label, _icon in HOME_CELEBRATIONS:
            if key in tags:
                counts[key] += 1
                sample.setdefault(key, product)

    cards = []
    for key, label, icon in HOME_CELEBRATIONS:
        if not counts.get(key):
            continue
        product = sample[key]
        cards.append(
            {
                "key": key,
                "label": label,
                "icon": icon,
                "count": counts[key],
                "image": product.image_src,
                "fallback_image": product.fallback_image_src,
            }
        )
    return cards[:limit]


def get_home_offers(limit=3):
    """Return promotional offer cards built from genuine active offers.

    Cards are derived from currently-valid coupons plus the real free-delivery
    threshold, so the banner never advertises an offer that is not live.
    """
    from flask import current_app

    offers = []
    coupons = [
        coupon
        for coupon in Coupon.query.filter_by(is_active=True).all()
        if coupon.is_valid()
    ]
    coupons.sort(key=lambda coupon: float(coupon.discount_value or 0), reverse=True)
    for coupon in coupons[: max(limit - 1, 0)]:
        amount = int(float(coupon.discount_value or 0))
        is_percentage = (coupon.discount_type or "percentage") == "percentage"
        headline = f"{amount}% off" if is_percentage else f"₹{amount} off"
        sub = ""
        min_order = int(float(coupon.min_order_value or 0))
        if min_order:
            sub = f"On orders above ₹{min_order}"
        offers.append(
            {
                "icon": (
                    "fa-solid fa-percent"
                    if is_percentage
                    else "fa-solid fa-indian-rupee-sign"
                ),
                "headline": headline,
                "sub": sub,
                "code": coupon.code,
            }
        )

    threshold = current_app.config.get("DELIVERY_FREE_THRESHOLD")
    if threshold and len(offers) < limit:
        offers.append(
            {
                "icon": "fa-solid fa-truck-fast",
                "headline": "Free delivery",
                "sub": f"On orders above ₹{int(threshold)}",
                "code": None,
            }
        )
    return offers[:limit]


def get_home_reviews(limit=3):
    """Return recent genuine reviews with comments to showcase on the homepage."""
    rows = (
        db.session.query(Review)
        .join(Product, Product.id == Review.product_id)
        .filter(
            Product.is_active.is_(True),
            Review.comment.isnot(None),
            Review.comment != "",
            Review.rating >= 4,
        )
        .order_by(Review.created_at.desc())
        .limit(limit)
        .all()
    )
    reviews = []
    for review in rows:
        author = review.author
        name = (author.name if author and author.name else "Customer").strip()
        reviews.append(
            {
                "id": review.id,
                "rating": review.rating,
                "comment": review.comment.strip(),
                "author_name": name.split()[0] if name else "Customer",
                "product_id": review.product_id,
                "product_name": review.product.name if review.product else "",
            }
        )
    return reviews
