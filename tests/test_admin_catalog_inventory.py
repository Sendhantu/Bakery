from decimal import Decimal

from models import Category, Product, ProductVariant, RawMaterial, SearchAnalytics, db


def sign_in(test_client, email="admin@bakery.com", password="Admin@bakery"):
    return test_client.post(
        "/auth/login",
        data={"email": email, "password": password},
        follow_redirects=False,
    )


def test_product_pause_resume_and_delete_actions_render_for_inactive_products(app_factory):
    app = app_factory("admin")
    client = app.test_client()
    with app.app_context():
        category = Category(name="Admin Action Category", icon="box")
        product = Product(
            name="Admin Action Product",
            base_price=Decimal("49"),
            category=category,
            is_active=True,
        )
        variant = ProductVariant(product=product, name="Default", price=Decimal("49"), stock=3)
        db.session.add_all([category, product, variant])
        db.session.commit()
        product_id = product.id

    sign_in(client)

    paused = client.post(f"/admin/products/{product_id}/delete", follow_redirects=True)
    assert paused.status_code == 200
    assert b"Resume" in paused.data
    assert b"Delete" in paused.data
    with app.app_context():
        assert db.session.get(Product, product_id).is_active is False

    resumed = client.post(f"/admin/products/{product_id}/delete", follow_redirects=True)
    assert resumed.status_code == 200
    with app.app_context():
        assert db.session.get(Product, product_id).is_active is True

    client.post(f"/admin/products/{product_id}/delete", follow_redirects=True)
    removed = client.post(f"/admin/products/{product_id}/remove", follow_redirects=True)
    assert removed.status_code == 200
    with app.app_context():
        assert db.session.get(Product, product_id) is None


def test_product_delete_cleans_search_analytics(app_factory):
    app = app_factory("admin")
    client = app.test_client()
    with app.app_context():
        product = Product(
            name="Search Analytics Product",
            base_price=Decimal("49"),
            is_active=False,
        )
        db.session.add(product)
        db.session.flush()
        db.session.add(
            SearchAnalytics(query_text="search analytics", product_id=product.id)
        )
        db.session.commit()
        product_id = product.id

    sign_in(client)
    response = client.post(
        f"/admin/products/{product_id}/remove",
        follow_redirects=True,
    )
    assert response.status_code == 200
    with app.app_context():
        assert db.session.get(Product, product_id) is None
        assert SearchAnalytics.query.filter_by(product_id=product_id).count() == 0


def test_bulk_product_actions_pause_and_delete_selected_products(app_factory):
    app = app_factory("admin")
    client = app.test_client()
    with app.app_context():
        active_one = Product(name="Bulk Active One", base_price=Decimal("20"))
        active_two = Product(name="Bulk Active Two", base_price=Decimal("25"))
        db.session.add_all([active_one, active_two])
        db.session.commit()
        active_ids = [active_one.id, active_two.id]

    sign_in(client)
    paused = client.post(
        "/admin/products/bulk-action",
        data={"action": "pause", "product_ids": active_ids},
        follow_redirects=True,
    )
    assert paused.status_code == 200
    with app.app_context():
        assert all(not db.session.get(Product, product_id).is_active for product_id in active_ids)

    deleted = client.post(
        "/admin/products/bulk-action",
        data={"action": "delete", "product_ids": active_ids},
        follow_redirects=True,
    )
    assert deleted.status_code == 200
    with app.app_context():
        assert all(db.session.get(Product, product_id) is None for product_id in active_ids)


def test_category_edit_and_delete_controls_update_empty_categories(app_factory):
    app = app_factory("admin")
    client = app.test_client()
    with app.app_context():
        category = Category(name="Seasonal Test", icon="star")
        db.session.add(category)
        db.session.commit()
        category_id = category.id

    sign_in(client)

    page = client.get("/admin/categories")
    assert page.status_code == 200
    assert b"Edit Category" in page.data
    assert b"Delete Category" in page.data
    assert b"Existing products will be kept as uncategorized" in page.data

    edited = client.post(
        f"/admin/categories/{category_id}/edit",
        data={"name": "Seasonal Specials", "icon": "cake"},
        follow_redirects=True,
    )
    assert edited.status_code == 200
    assert b"Seasonal Specials" in edited.data

    deleted = client.post(f"/admin/categories/{category_id}/delete", follow_redirects=True)
    assert deleted.status_code == 200
    with app.app_context():
        assert db.session.get(Category, category_id) is None


def test_category_delete_keeps_products_as_uncategorized(app_factory):
    app = app_factory("admin")
    client = app.test_client()
    with app.app_context():
        category = Category(name="Protected Category", icon="cake")
        product = Product(
            name="Protected Product",
            base_price=Decimal("80"),
            category=category,
            is_active=True,
        )
        variant = ProductVariant(
            product=product,
            name="Default",
            price=Decimal("80"),
            stock=4,
        )
        db.session.add_all([category, product, variant])
        db.session.commit()
        category_id = category.id
        product_id = product.id
        variant_id = variant.id

    sign_in(client)
    response = client.post(f"/admin/categories/{category_id}/delete", follow_redirects=True)
    assert response.status_code == 200
    assert b"Products were kept as uncategorized" in response.data
    with app.app_context():
        assert db.session.get(Category, category_id) is None
        preserved_product = db.session.get(Product, product_id)
        assert preserved_product is not None
        assert preserved_product.category_id is None
        preserved_variant = db.session.get(ProductVariant, variant_id)
        assert preserved_variant is not None
        assert preserved_variant.product_id == product_id


def test_category_image_src_handles_supported_sources(app_factory):
    app = app_factory("admin")
    with app.test_request_context():
        assert (
            Category(
                name="Cloudinary",
                image_url="https://res.cloudinary.com/demo/image/upload/cake.webp",
            ).image_src
            == "https://res.cloudinary.com/demo/image/upload/cake.webp"
        )
        assert (
            Category(
                name="External",
                image_url="https://example.com/category.jpg",
            ).image_src
            == "https://example.com/category.jpg"
        )
        assert (
            Category(
                name="Local Upload",
                image="/static/uploads/products/category-cake.png",
            ).image_src
            == "/static/uploads/products/category-cake.png"
        )
        assert (
            Category(
                name="Local URL",
                image_url="/static/uploads/products/category-pastry.png",
            ).image_src
            == "/static/uploads/products/category-pastry.png"
        )
        assert (
            Category(name="Legacy", image="legacy-category.jpg").image_src
            == "/static/images/categories/legacy-category.jpg"
        )
        assert Category(name="Missing").image_src.startswith("https://images.unsplash.com/")


def test_inventory_product_rows_and_raw_material_navigation(app_factory):
    app = app_factory("admin")
    client = app.test_client()
    with app.app_context():
        category = Category(name="Inventory Section Category", icon="cake")
        product = Product(
            name="Inventory Section Cake",
            base_price=Decimal("120"),
            category=category,
            is_active=True,
        )
        variant = ProductVariant(product=product, name="Slice", price=Decimal("120"), stock=8)
        material = RawMaterial(
            name="Inventory Section Flour",
            unit="kg",
            stock=Decimal("12"),
            reorder_level=Decimal("2"),
            cost_per_unit=Decimal("40"),
            is_active=True,
        )
        db.session.add_all([category, product, variant, material])
        db.session.commit()

    sign_in(client)

    products = client.get("/admin/inventory?view=products")
    assert products.status_code == 200
    assert b"Monitor product stock, availability, sales and material readiness." in products.data
    assert b"Inventory Section Cake" in products.data
    assert b'class="inventory-product-row"' in products.data
    assert b'data-inventory-search' in products.data
    assert b'href="/admin/raw-materials"' in products.data
    assert b"Full Material Manager" not in products.data
    assert b"Details" in products.data
    assert b"Edit" in products.data

    materials = client.get("/admin/raw-materials")
    assert materials.status_code == 200
    assert b"Inventory Section Flour" in materials.data
