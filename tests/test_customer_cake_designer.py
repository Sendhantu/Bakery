from datetime import date, timedelta
from decimal import Decimal

from clock import utcnow
from models import CakeDesign, Cart, Order, OrderItem, User, db


def sign_in(test_client, email="customer@test.com", password="customer123"):
    return test_client.post(
        "/auth/login",
        data={"email": email, "password": password},
        follow_redirects=False,
    )


def _design_payload(**overrides):
    payload = {
        "size": "1kg",
        "flavour": "redvelvet",
        "frosting": "ganache",
        "design": "floral",
        "eggless": "1",
        "message": "Happy Birthday",
        "required_date": (utcnow().date() + timedelta(days=2)).isoformat(),
    }
    payload.update(overrides)
    return payload


def test_custom_cake_page_lists_options(client):
    response = client.get("/custom-cake")
    assert response.status_code == 200
    assert b"Custom Cake Designer" in response.data
    assert b"Chocolate Truffle" in response.data
    assert b"Eggless" in response.data


def test_add_custom_cake_requires_login(client):
    response = client.post("/custom-cake/add", data=_design_payload())
    assert response.status_code == 302
    assert "/auth/login" in response.headers["Location"]


def test_add_custom_cake_computes_server_price_and_ignores_client(client):
    sign_in(client)
    payload = _design_payload(price="1", unit_price="1", total="1")
    response = client.post("/custom-cake/add", data=payload, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/cart")

    with client.application.app_context():
        customer = User.query.filter_by(email="customer@test.com").first()
        design = CakeDesign.query.filter_by(user_id=customer.id).one()
        assert design.size_key == "1kg"
        assert design.flavour_key == "redvelvet"
        assert design.frosting_key == "ganache"
        assert design.design_key == "floral"
        assert design.eggless is True
        assert design.unit_price == Decimal("1329.00")
        assert "Chocolate Ganache" in design.summary_text

        cart_row = Cart.query.filter_by(
            user_id=customer.id, custom_design_id=design.id
        ).one()
        assert cart_row.quantity == 1
        assert cart_row.variant_id is None


def test_add_custom_cake_requires_size(client):
    sign_in(client)
    response = client.post(
        "/custom-cake/add",
        data=_design_payload(size=""),
        follow_redirects=True,
    )
    assert b"choose a size" in response.data
    with client.application.app_context():
        assert CakeDesign.query.count() == 0


def test_add_custom_cake_rejects_invalid_date(client):
    sign_in(client)
    response = client.post(
        "/custom-cake/add",
        data=_design_payload(required_date=utcnow().date().isoformat()),
        follow_redirects=True,
    )
    assert b"notice" in response.data
    with client.application.app_context():
        assert CakeDesign.query.count() == 0


def test_cart_displays_custom_cake_summary(client):
    sign_in(client)
    client.post("/custom-cake/add", data=_design_payload())
    response = client.get("/cart")
    assert response.status_code == 200
    assert b"Custom Cake" in response.data
    assert b"Red Velvet" in response.data


def test_checkout_persists_custom_design_on_order_item(client):
    sign_in(client)
    client.post("/custom-cake/add", data=_design_payload())
    pickup_date = (utcnow().date() + timedelta(days=2)).isoformat()
    response = client.post(
        "/checkout",
        data={
            "fulfillment_type": "PICKUP",
            "pickup_date": pickup_date,
            "pickup_slot": "09:00 - 11:00",
            "pickup_phone": "9999999999",
            "payment_method": "COD",
        },
        follow_redirects=True,
    )
    assert b"placed successfully" in response.data

    with client.application.app_context():
        item = OrderItem.query.filter(OrderItem.custom_design_id.isnot(None)).one()
        assert item.unit_price == Decimal("1329.00")
        assert item.design_summary
        assert "Red Velvet" in item.design_summary
        order = db.session.get(Order, item.order_id)
        assert order is not None
