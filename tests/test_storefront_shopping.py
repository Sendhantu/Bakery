from datetime import timedelta

from clock import utcnow
from models import Coupon, Notification, ProductVariant, db
from models.product import RestockRequest
from tasks.operations import notify_restocked_sizes


def sign_in(client):
    client.post("/auth/login", data={"email": "customer@test.com", "password": "customer123"})


def test_guest_coverage_and_product_links(app, client, product_factory):
    product, size = product_factory(name="Featured peach cake", price=549)
    product.is_featured = True
    size.name = "500 g"
    db.session.commit()
    pin = app.config["STORE_DETAILS"]["pincode"]
    assert client.get("/delivery-availability", query_string={"pincode": pin}).json["serviceable"]
    assert client.get("/delivery-availability?pincode=abc").status_code == 400
    html = client.get("/").get_data(as_text=True)
    assert "Featured peach cake" in html
    assert "500 g" in html
    assert "Made fresh, every day" not in html


def test_date_filter_checks_stock_and_preorder(client, product_factory):
    product, size = product_factory(name="Deadline test cake")
    product.preorder_required = True
    product.minimum_notice_hours = 72
    db.session.commit()
    for days, expected in [(1, False), (5, True)]:
        target = (utcnow().date() + timedelta(days=days)).isoformat()
        page = client.get("/products", query_string={"needed_by": target, "q": "Deadline test"})
        assert (b'alt="Deadline test cake"' in page.data) is expected
    size.stock = 0
    db.session.commit()
    assert b'alt="Deadline test cake"' not in client.get("/products", query_string={"needed_by": target}).data


def test_guest_offer_and_pickup_survive_checkout_login(client, product_factory):
    product, size = product_factory(price=200)
    coupon = Coupon(code="STOREFRONT20", discount_type="flat", discount_value=20, min_order_value=300)
    db.session.add(coupon)
    db.session.commit()
    client.post("/cart/add", data={"product_id": product.id, "variant_id": size.id})
    page = client.post("/cart/preferences", data={"offer": coupon.code}, follow_redirects=True)
    assert "100.00 more" in page.get_data(as_text=True)
    client.post("/cart/preferences", data={"method": "PICKUP"})
    summary = client.post("/cart/update", data={"quantity": 2, "product_id": product.id, "variant_id": size.id},
                          headers={"X-Requested-With": "XMLHttpRequest"}).json
    assert summary["delivery_charge"] == 0
    assert summary["grand_total"] == 380
    sign_in(client)
    checkout = client.get("/checkout").get_data(as_text=True)
    assert 'value="PICKUP" checked' in checkout
    assert 'value="STOREFRONT20"' in checkout


def test_size_guide_and_restock_request(client, product_factory):
    product, size = product_factory(name="Guest-count cake")
    size.servings_min, size.servings_max = 4, 6
    sold = ProductVariant(product=product, name="Large", price=500, stock=0)
    db.session.add(sold)
    db.session.commit()
    html = client.get(f"/product/{product.id}").get_data(as_text=True)
    assert 'data-min="4" data-max="6"' in html
    assert "How many guests?" in html
    sign_in(client)
    for _ in range(2):
        client.post(f"/product/{product.id}/notify", data={"variant_id": sold.id})
    assert RestockRequest.query.count() == 1
    assert notify_restocked_sizes.run() == 0
    sold.stock = 3
    db.session.commit()
    assert notify_restocked_sizes.run() == 1
    assert notify_restocked_sizes.run() == 0
    assert Notification.query.filter_by(type="stock", title="Back in stock").one().message == "Guest-count cake · Large is available again."
