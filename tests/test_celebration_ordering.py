from datetime import timedelta
from decimal import Decimal
from io import BytesIO
import json
import re
from urllib.parse import urlsplit

import pytest
from PIL import Image
from werkzeug.datastructures import MultiDict
from werkzeug.exceptions import MethodNotAllowed

from clock import utcnow
from models import CakeDesign, Cart, KitchenAlert, Order, OrderItem, ProductVariant, Refund, Review, db


@pytest.fixture(autouse=True)
def stub_invoice_queue(monkeypatch):
    monkeypatch.setattr("tasks.operations.generate_invoice_pdf.delay", lambda *args: None)


def sign_in(client, *, admin=False):
    email, password = (
        ("admin@bakery.com", "Admin@bakery") if admin else ("customer@test.com", "customer123")
    )
    assert client.post("/auth/login", data={"email": email, "password": password}).status_code == 302


def scheduled_date():
    return (utcnow().date() + timedelta(days=3)).isoformat()


def add_to_cart(client, product, variant, quantity=1):
    response = client.post("/cart/add", data={
        "product_id": product.id, "variant_id": variant.id, "quantity": quantity,
    })
    assert response.status_code == 302


def test_two_cakes_keep_distinct_messages_and_latest_print_wording(
    client, admin_client, product_factory,
):
    product, variant = product_factory(name="Celebration cream cake")
    alternate, alternate_variant = product_factory(name="Chocolate party cake")
    product.personalization_enabled = True
    alternate.personalization_enabled = True
    product.care_instructions = {"storage": "Bakery storage instructions for this item."}
    db.session.commit()
    product_id = product.id
    alternate_id = alternate_variant.id

    add_to_cart(client, product, variant, quantity=2)
    response = client.post("/cart/cake-messages", data={
        "variant_id": variant.id, "cake_message": ["Happy Birthday, Anu", "Congratulations, Ravi"],
    })
    assert response.status_code == 302
    sign_in(client)
    cart = Cart.query.filter_by(product_id=product_id).one()
    assert cart.cake_messages == ["Happy Birthday, Anu", "Congratulations, Ravi"]
    preview = client.get("/checkout").get_data(as_text=True)
    assert "Happy Birthday, Anu" in preview
    assert "Congratulations, Ravi" in preview
    assert "Price breakdown" in preview
    assert f'form="checkout-message-form-{cart.id}"' in preview
    edited = client.post(
        "/cart/cake-messages",
        data={
            "cart_id": cart.id, "return_to": "checkout",
            "cake_message": ["Happy Birthday, Anu", "Congratulations, Ravi!"],
        },
        headers={"Accept": "application/json"},
    )
    assert edited.get_json() == {
        "ok": True, "messages": ["Happy Birthday, Anu", "Congratulations, Ravi!"],
    }
    assert b"Congratulations, Ravi!" in client.get("/checkout").data

    checkout = client.post("/checkout", data={
        "fulfillment_type": "PICKUP", "pickup_date": scheduled_date(),
        "pickup_slot": "09:00 - 11:00", "pickup_phone": "9999999999", "payment_method": "COD",
    })
    order = Order.query.filter_by(fulfillment_type="PICKUP").one()
    item = order.items.one()
    order_id, item_id = order.id, item.id
    assert checkout.headers["Location"].endswith(f"/orders/{order_id}")
    assert item.cake_messages == ["Happy Birthday, Anu", "Congratulations, Ravi!"]

    change_url = f"/orders/{order_id}/items/{item_id}/cake-messages"
    changed = client.post(change_url, data={
        "cake_message": ["Happy 30th, Anu", "Congratulations, Ravi"],
    }, follow_redirects=True)
    assert b"Happy 30th, Anu" in changed.data
    assert b"Bakery storage instructions for this item." in changed.data
    alert = KitchenAlert.query.filter_by(order_id=order_id).one()
    assert json.loads(alert.payload_json)["items"][0]["cake_messages"] == [
        "Happy 30th, Anu", "Congratulations, Ravi",
    ]

    sign_in(admin_client, admin=True)
    ticket = f"/admin/orders/{order_id}/kitchen-ticket"
    assert b"Happy 30th, Anu" in admin_client.get(ticket).data
    assert b"Happy Birthday, Anu" not in admin_client.get(ticket).data
    assert b"Happy 30th, Anu" in admin_client.get("/admin/kds").data
    flagged = admin_client.post(
        f"/admin/orders/{order_id}/items/{item_id}/unavailable",
        data={"alternative_id": alternate_id}, follow_redirects=True,
    )
    assert b"Chocolate party cake" in flagged.data
    db.session.expire_all()
    assert b"Same item price" in client.get(f"/orders/{order_id}").data
    decision = client.post(
        f"/orders/{order_id}/items/{item_id}/unavailable-choice",
        data={"unavailable_action": "alternative", "alternative_id": alternate_id},
        follow_redirects=True,
    )
    assert b"Approved alternative" in decision.data
    assert b"Chocolate party cake" in admin_client.get(ticket).data

    queue = admin_client.get("/admin/orders/shortages")
    assert b"Apply replacement" in queue.data
    db.session.expire_all()
    applied = admin_client.post(
        f"/admin/orders/{order_id}/items/{item_id}/resolve-shortage",
        data={"expected_version": order.version}, follow_redirects=True,
    )
    assert b"Item resolution recorded" in applied.data
    db.session.expire_all()
    assert item.variant_id == alternate_id
    assert b"Replacement applied" in client.get(f"/orders/{order_id}").data
    kitchen_action = f"/admin/kds/orders/{order_id}"
    stale = admin_client.post(kitchen_action, data={"action": "BAKING"}, follow_redirects=True)
    assert b"Acknowledge the changed cake wording" in stale.data
    admin_client.post(kitchen_action, data={
        "action": "acknowledge", "item_id": item.id, "message_version": item.cake_message_edited_at.isoformat(),
    })
    admin_client.post(kitchen_action, data={"action": "BAKING"})
    response = client.post(change_url, data={"cake_message": ["Too late!", "Ravi"]}, follow_redirects=True)
    assert b"no longer accept" in response.data

    admin_client.post(kitchen_action, data={"action": "PACKING"})
    admin_client.post(kitchen_action, data={"action": "PACKED", "pickup_shelf": "A-14", "pickup_package_count": 2, "packing_check": [f"item-{item_id}"]})
    db.session.expire_all()
    code = db.session.get(Order, order_id).collection_code
    handoff = client.get(f"/orders/{order_id}/pickup")
    assert code.encode() in handoff.data
    assert b"Get directions" in handoff.data
    lookup = admin_client.post("/admin/pickup-lookup", data={"collection_code": code.lower()})
    assert b"Chocolate party cake" in lookup.data
    assert b"A-14" in lookup.data
    assert b"Mark collected" in lookup.data
    collected = admin_client.post("/admin/pickup-lookup", data={
        "collection_code": code, "action": "collect", "cash_received": "1",
    })
    assert b"Collected" in collected.data
    db.session.expire_all()
    assert order.status == "PICKED_UP"
    assert order.pickup_collected_at is not None


def test_mixed_box_prices_components_and_deducts_their_stock(client, product_factory):
    chocolate, chocolate_variant = product_factory(name="Chocolate pastry", price=101)
    berry, berry_variant = product_factory(name="Berry pastry", price=114)
    chocolate.pastry_box_flavour = berry.pastry_box_flavour = True
    chocolate_id, berry_id = chocolate_variant.id, berry_variant.id
    db.session.commit()
    sign_in(client)
    page = client.get("/celebration-box")
    assert b"Chocolate pastry" in page.data
    assert b"12 pastries" in page.data

    response = client.post("/celebration-box", data={
        "box_size": 6, f"quantity_{chocolate_id}": 2, f"quantity_{berry_id}": 4,
    })
    assert response.headers["Location"].endswith("/cart")
    assert b"658.00" in client.get("/checkout").data
    client.post("/checkout", data={
        "fulfillment_type": "PICKUP", "pickup_date": scheduled_date(),
        "pickup_slot": "09:00 - 11:00", "pickup_phone": "9999999999",
    })
    order = Order.query.filter_by(fulfillment_type="PICKUP").one()
    assert order.subtotal == Decimal("658.00")
    assert {item.box_group for item in order.items.all()} == {"1"}
    assert dict(db.session.query(OrderItem.variant_id, OrderItem.quantity).filter_by(order_id=order.id).all()) == {
        chocolate_id: 2, berry_id: 4,
    }
    db.session.expire_all()
    assert db.session.get(ProductVariant, chocolate_id).stock == 8
    assert db.session.get(ProductVariant, berry_id).stock == 6
    db.session.get(ProductVariant, berry_id).stock = 0
    db.session.commit()
    preview = client.get(f"/orders/{order.id}/reorder")
    assert b"Review and rebuild box" in preview.data
    assert b"Unavailable" in preview.data
    rebuilt = client.get(f"/celebration-box?reorder={order.id}&box=1")
    assert b"unavailable flavours" in rebuilt.data
    assert b'value="2" data-price' in rebuilt.data


def test_gift_payment_sends_separate_buyer_receipt_and_price_free_delivery_update(
    app, client, admin_client, product_factory, external_service_stubs,
):
    product, variant = product_factory(price=900)
    db.session.commit()
    sign_in(client)
    add_to_cart(client, product, variant)
    response = client.post("/checkout", data={
        "fulfillment_type": "DELIVERY", "delivery_date": scheduled_date(), "time_slot": "09:00 - 11:00",
        "is_gift": "1", "gift_recipient_name": "Ravi", "gift_recipient_email": "gift@example.com",
        "gift_note": "Enjoy your celebration!", "address_line1": "32 Gift Street",
        "city": "Coimbatore", "pincode": app.config["STORE_DETAILS"]["pincode"],
        "phone": "9999999988", "payment_method": "UPI",
    })
    assert "/payments/" in response.headers["Location"]
    order = Order.query.filter_by(status="AWAITING_PAYMENT").one()
    order_id = order.id
    assert order.phone == "9999999988"
    assert order.gift_details["name"] == "Ravi"
    assert KitchenAlert.query.filter_by(order_id=order_id).count() == 0
    assert not any(args[0] == "gift@example.com" for args, _ in external_service_stubs)

    sign_in(admin_client, admin=True)
    response = admin_client.post(f"/admin/orders/{order_id}/confirm-gift-payment", data={
        "transaction_reference": "verified-gift-test", "verified_amount": str(order.total),
    }, follow_redirects=True)
    assert b"Payment confirmed" in response.data
    db.session.expire_all()
    assert order.status == "PLACED"
    assert order.payment_status == "PAID"
    assert KitchenAlert.query.filter_by(order_id=order_id).count() == 1
    recipient, = [args for args, _ in external_service_stubs if args[0] == "gift@example.com"]
    assert "Enjoy your celebration!" in recipient[2]
    assert "₹" not in recipient[2]
    tracking_url = re.search(r'href="([^"]+/gift-delivery/[^"]+)"', recipient[2]).group(1)
    recipient_view = app.test_client().get(urlsplit(tracking_url).path)
    assert b"Your gift is scheduled" in recipient_view.data
    assert b"Delivery window" in recipient_view.data
    assert b"32 Gift Street" not in recipient_view.data
    assert "₹" not in recipient_view.get_data(as_text=True)
    assert recipient_view.headers["Cache-Control"] == "private, no-store"
    assert any(
        args[0] == "customer@test.com" and "Payment Receipt" in args[1] and "₹" in args[2]
        for args, _ in external_service_stubs
    )


def test_saved_draft_link_is_read_only_and_reprices(app, client, db_session):
    sign_in(client)
    response = client.post("/custom-cake/drafts", data={
        "size": "1kg", "flavour": "redvelvet", "frosting": "ganache",
        "design": "floral", "message": "Party cake", "required_date": scheduled_date(),
    })
    draft = CakeDesign.query.filter_by(status="SAVED").one()
    assert "draft=" in response.headers["Location"]
    assert b"Copy share link" in client.get("/custom-cake").data
    share = client.post(f"/custom-cake/drafts/{draft.id}/share", headers={"Accept": "application/json"})
    db.session.refresh(draft)
    share_path = f"/custom-cake/shared/{draft.share_token}"
    assert share.get_json()["url"].endswith(share_path)
    quote = app.test_client().get(share_path)
    assert b"Party cake" in quote.data
    assert b"Available for the requested date" in quote.data
    assert b"Save design" not in quote.data
    with pytest.raises(MethodNotAllowed):
        app.url_map.bind("localhost").match(share_path, method="POST")
    assert b"Read-only share link" in client.get(f"/custom-cake?draft={draft.id}").data
    options = app.config["CUSTOM_CAKE_OPTIONS"]
    app.config["CUSTOM_CAKE_OPTIONS"] = {
        **options,
        "sizes": [
            {**option, "price": 2199} if option["key"] == "1kg" else option
            for option in options["sizes"]
        ],
    }
    updated = app.test_client().get(share_path)
    assert "₹2,369" in updated.get_data(as_text=True)
    assert "₹1,269" in quote.get_data(as_text=True)


def test_review_photo_uses_a_verified_purchased_size(client, order_factory, monkeypatch):
    order = order_factory(status="DELIVERED")
    item = order.items.one()
    item.variant_name = "1 kg"
    product_id, item_id = item.product_id, item.id
    db.session.commit()
    monkeypatch.setattr(
        "services.storage_service.StorageService.upload_product_image",
        lambda *args, **kwargs: "/static/review-photo.jpg",
    )
    sign_in(client)
    photo = BytesIO()
    Image.new("RGB", (16, 16)).save(photo, "PNG")
    photo.seek(0)
    response = client.post("/review/add", data={
        "product_id": product_id, "rating": 5, "comment": "Our celebration cake",
        "photo_order_item_id": item_id, "photo": (photo, "celebration.png"),
    })
    assert response.status_code == 302
    assert Review.query.filter_by(product_id=product_id).one().photo_ordered_size == "1 kg"
    page = client.get(f"/product/{product_id}?photos=1")
    assert b"With photos" in page.data
    assert b"Size ordered" in page.data
    assert b"1 kg" in page.data


def test_bulk_quote_requires_review_and_creates_one_order_with_each_address(
    app, client, admin_client, product_factory,
):
    product, variant = product_factory(name="Festival gift box", price=600)
    product.bulk_gift_box = True
    db.session.commit()
    pin = app.config["STORE_DETAILS"]["pincode"]
    sign_in(client)
    url = "/corporate-orders/bulk-gifting"
    csv_data = (
        "name,phone,address_line1,city,pincode\n"
        f"Anu,9999999988,Door 1,Coimbatore,{pin}\n"
        "Ravi,bad phone,Door 2,Coimbatore,wrong pin\n"
    )
    imported = client.post(url, data={
        "action": "import", "box_variant_id": variant.id, "delivery_date": scheduled_date(),
        "delivery_slot": "09:00 - 11:00", "recipient_csv": (BytesIO(csv_data.encode()), "recipients.csv"),
    })
    assert b'Door 1' in imported.data and b'Door 2' in imported.data
    assert b"PIN code must be a valid 6-digit number." in imported.data
    assert b'id="place-bulk-gift-order"' not in imported.data
    payload = MultiDict({
        "box_variant_id": variant.id, "company_name": "Test and Co",
        "delivery_date": scheduled_date(), "delivery_slot": "09:00 - 11:00",
        "action": "quote", "name": ["Anu", "Ravi"],
        "email": ["anu@example.com", "ravi@example.com"], "phone": ["9999999988", "9999999989"],
        "address_line1": ["Door 1", "Door 2"], "address_line2": ["", ""],
        "city": ["Coimbatore", "Coimbatore"], "pincode": [pin, pin], "note": ["Thank you", ""],
    })
    result = client.post(url, data=payload)
    assert b"Delivery and price" in result.data
    assert b"Door 1" in result.data and b"Door 2" in result.data
    token = re.search(rb'name="quote_token" value="([^"]+)"', result.data).group(1).decode()
    payload.setlist("action", ["place"])
    payload["quote_token"] = token
    response = client.post(url, data=payload)
    assert "/payments/" in urlsplit(response.headers["Location"]).path
    order = Order.query.filter_by(fulfillment_type="BULK_DELIVERY").one()
    assert order.status == "AWAITING_PAYMENT"
    assert order.items.one().quantity == 2
    assert [row["address_line1"] for row in order.bulk_destinations] == ["Door 1", "Door 2"]
    assert b"Door 2" in client.get(f"/orders/{order.id}").data
    client.post(url, data=payload)
    assert Order.query.filter_by(fulfillment_type="BULK_DELIVERY").count() == 1
    sign_in(admin_client, admin=True)
    labels = admin_client.get(f"/admin/orders/{order.id}/dispatch?view=labels")
    assert b"Door 1" in labels.data and b"Door 2" in labels.data
    assert "₹" not in labels.get_data(as_text=True)
    assert b"Parcel 2 of 2" in labels.data


def test_checkout_preserves_gift_fields_when_a_slot_is_unavailable(client, product_factory):
    product, variant = product_factory(price=700)
    db.session.commit()
    sign_in(client)
    add_to_cart(client, product, variant)
    response = client.post("/checkout", data={
        "fulfillment_type": "DELIVERY", "delivery_date": scheduled_date(), "time_slot": "invalid slot",
        "is_gift": "1", "gift_recipient_name": "Anu", "gift_recipient_email": "anu@example.com",
        "gift_note": "Happy birthday", "address_line1": "Door 25",
        "city": "Coimbatore", "pincode": "641002", "phone": "9999999988", "payment_method": "UPI",
    })
    assert response.status_code == 422
    assert b"Next available windows" in response.data
    assert b"anu@example.com" in response.data and b"Door 25" in response.data
    assert b'"field": "time_slot"' in response.data
    assert Cart.query.count() == 1 and Order.query.count() == 0


def test_paid_shortage_refund_adjusts_only_the_affected_line(client, admin_client, product_factory):
    cake, cake_variant = product_factory(name="Birthday cake", price=500)
    pastry, pastry_variant = product_factory(name="Berry pastry", price=200)
    db.session.commit()
    sign_in(client)
    add_to_cart(client, cake, cake_variant)
    add_to_cart(client, pastry, pastry_variant)
    client.post("/checkout", data={
        "fulfillment_type": "PICKUP", "pickup_date": scheduled_date(),
        "pickup_slot": "09:00 - 11:00", "pickup_phone": "9999999999", "payment_method": "COD",
    })
    order = Order.query.one()
    order_id = order.id
    order.payment.transition_to("PAID", reason="test")
    db.session.commit()
    refunded_item = order.items.filter_by(product_id=pastry.id).one()
    item_id = refunded_item.id
    sign_in(admin_client, admin=True)
    admin_client.post(f"/admin/orders/{order_id}/items/{item_id}/unavailable")
    client.post(f"/orders/{order_id}/items/{item_id}/unavailable-choice", data={"unavailable_action": "refund"})
    db.session.expire_all()
    action = f"/admin/orders/{order_id}/items/{item_id}/resolve-shortage"
    form = {"expected_version": order.version, "refunded_amount": "210.00", "refund_reference": "verified-refund-1"}
    admin_client.post(action, data=form)
    admin_client.post(action, data=form)
    db.session.expire_all()
    refund = Refund.query.filter_by(order_id=order_id).one()
    assert refund.order_item_id == item_id and refund.amount == Decimal("210.00")
    assert order.status == "PLACED" and order.payment_status == "PAID"
    assert order.total == Decimal("525.00")
    assert order.items.filter_by(product_id=cake.id).one().subtotal == Decimal("500.00")
    assert b"Refund sent" in client.get(f"/orders/{order_id}").data


def test_reorder_custom_cake_requires_review_and_preserves_new_message(client, db_session):
    sign_in(client)
    client.post("/custom-cake/add", data={
        "size": "1kg", "flavour": "redvelvet", "frosting": "ganache",
        "design": "floral", "message": "Original cake message", "required_date": scheduled_date(),
    })
    client.post("/checkout", data={
        "fulfillment_type": "PICKUP", "pickup_date": scheduled_date(),
        "pickup_slot": "09:00 - 11:00", "pickup_phone": "9999999999", "payment_method": "COD",
    })
    order = Order.query.one()
    item = order.items.one()
    preview = client.get(f"/orders/{order.id}/reorder")
    assert b"Previous wording" in preview.data and b"Original cake message" in preview.data
    assert b"Current price" in preview.data
    assert Cart.query.count() == 0
    posted = client.post(f"/orders/{order.id}/reorder", data={
        "selection": "cake", "item_id": item.id, "cake_message": "New wording",
        "required_date": scheduled_date(),
    })
    assert posted.headers["Location"].endswith("/cart")
    recreated = Cart.query.one()
    assert recreated.custom_design.id != item.custom_design_id
    assert recreated.custom_design.flavour_key == "redvelvet"
    assert recreated.cake_messages == ["New wording"]


def test_attention_handover_reschedule_and_buyer_preview(client, admin_client, product_factory):
    product, variant = product_factory(name="Handover cake", price=700)
    db.session.commit()
    sign_in(client)
    add_to_cart(client, product, variant)
    client.post("/checkout", data={
        "fulfillment_type": "PICKUP", "pickup_date": scheduled_date(),
        "pickup_slot": "09:00 - 11:00", "pickup_phone": "9999999999", "payment_method": "COD",
    })
    order = Order.query.one()
    order_id = order.id
    sign_in(admin_client, admin=True)
    response = admin_client.post(f"/admin/orders/{order_id}/handover", data={"note": "Call when shelves are ready"}, follow_redirects=True)
    assert b"Call when shelves are ready" in response.data
    assert b"Handover cake" in admin_client.get(f"/admin/orders/{order_id}/buyer-preview").data
    assert b"Call when shelves are ready" not in client.get(f"/orders/{order_id}").data
    url = f"/orders/{order_id}/reschedule"
    new_day = (utcnow().date() + timedelta(days=4)).isoformat()
    review = client.post(url, data={"date": new_day, "slot": "09:00 - 11:00", "action": "review"})
    assert b"Confirm new window" in review.data
    db.session.expire_all()
    response = client.post(url, data={
        "date": new_day, "slot": "09:00 - 11:00", "action": "confirm", "version": order.version, "fee": "0.00",
    })
    assert response.headers["Location"].endswith(f"/orders/{order_id}")
    assert str(order.delivery_date) == new_day
    assert json.loads(KitchenAlert.query.filter_by(order_id=order_id).one().payload_json)["delivery_date"] == new_day


def test_buyer_can_approve_an_itemized_quote_and_order(app, client, admin_client, product_factory):
    from models import CorporateInquiry, CorporateQuote

    _, variant = product_factory(name="Quoted pastry box", price=500)
    inquiry = CorporateInquiry(
        contact_name="Customer", company_name="Office party", work_email="customer@test.com",
        mobile="9999999999", delivery_location="Coimbatore",
        required_date=utcnow().date() + timedelta(days=3), status="new",
    )
    db.session.add(inquiry)
    db.session.flush()
    quote = CorporateQuote(
        inquiry_id=inquiry.id, status="draft", subtotal=Decimal("600"), total=Decimal("630"),
        tax_amount=Decimal("30"), validity_date=utcnow().date() + timedelta(days=1),
        line_items_json=json.dumps([{"variant_id": variant.id, "qty": 2, "unit_price": "300", "name": "Quoted pastry box"}]),
    )
    db.session.add(quote)
    db.session.commit()
    sign_in(admin_client, admin=True)
    shared = admin_client.post(f"/admin/corporate/{inquiry.id}/quotes/{quote.id}/share", follow_redirects=True)
    assert b"Buyer quote link" in shared.data
    url = re.search(rb'value="[^"]+(/quote/[^"]+)"', shared.data).group(1).decode()
    assert b"customer@test.com" not in app.test_client().get(url).data
    sign_in(client)
    client.post(url, data={"action": "approve"})
    response = client.post(url, data={
        "action": "place", "slot": "09:00 - 11:00", "address_line1": "Office 1",
        "city": "Coimbatore", "pincode": app.config["STORE_DETAILS"]["pincode"],
        "phone": "9999999999",
    })
    assert response.status_code == 302, response.get_data(as_text=True)
    order = Order.query.one()
    assert order.total == Decimal("630") and order.items.one().unit_price == Decimal("300")
    assert client.post(url, data={"action": "place"}).status_code == 302
    assert Order.query.count() == 1


def test_description_feedback_and_grouped_staff_view(client, admin_client, order_factory):
    order = order_factory(status="DELIVERED")
    item = order.items.one()
    db.session.commit()
    sign_in(client)
    assert b"Did this item match its description?" in client.get(f"/orders/{order.id}").data
    client.post(f"/orders/{order.id}/items/{item.id}/feedback", data={"matched": "no"})
    sign_in(admin_client, admin=True)
    staff = admin_client.get("/admin/orders/feedback")
    assert b"Did not match" in staff.data
    assert item.product_name.encode() in staff.data
    assert item.description_matched is False


def test_custom_inquiry_stores_access_controlled_reference_photo(client, admin_client, db_session):
    from models import CorporateInquiry

    sign_in(client)
    photo = BytesIO()
    Image.new("RGB", (16, 16)).save(photo, "PNG")
    photo.seek(0)
    submitted = client.post("/custom-cake/inquiry", data={
        "required_date": scheduled_date(), "servings": "18", "budget": "₹3000",
        "brief": "Floral design with this reference.", "photo": (photo, "reference.png"),
    })
    assert submitted.headers["Location"].endswith("/my-quotes")
    inquiry = CorporateInquiry.query.filter_by(is_custom_cake=True).one()
    image_url = f"/admin/corporate/{inquiry.id}/reference-photo"
    assert admin_client.get(image_url).status_code in {302, 401, 403, 404}
    sign_in(admin_client, admin=True)
    response = admin_client.get(image_url)
    assert response.mimetype == "image/jpeg"
    assert response.data.startswith(b"\xff\xd8")
    assert response.headers["Cache-Control"] == "private, no-store"


def test_branch_workload_limit_counts_configured_effort(app, order_factory, product_factory):
    from datetime import time
    from bootstrap import get_container
    from models import Branch, DeliveryTimeSlot

    cake, variant = product_factory(name="Decorated cake")
    cake.production_effort = 4
    branch = Branch.query.first()
    date = utcnow().date() + timedelta(days=3)
    slot = DeliveryTimeSlot(branch_id=branch.id, name="Morning", start_time=time(9), end_time=time(11), max_workload=5)
    db.session.add(slot)
    order = order_factory(product=cake, variant=variant)
    order.branch_id = branch.id
    order.delivery_date, order.delivery_slot = date, "09:00 - 11:00"
    db.session.commit()
    schedule = get_container().delivery_schedule_service
    assert schedule.booked_workload(branch.id, slot.label, date) == 4
    assert schedule.slot_is_full(branch.id, slot, date, workload=2)
    assert not schedule.slot_is_full(branch.id, slot, date, workload=1)


def test_bulk_failed_parcel_can_be_corrected_without_restarting_other_parcels(app, client, admin_client, order_factory):
    order = order_factory(status="PACKED", payment_status="PAID")
    order.fulfillment_type = "BULK_DELIVERY"
    base = {
        "email": "", "address_line2": "", "city": "Coimbatore", "phone": "9999999999",
        "pincode": app.config["STORE_DETAILS"]["pincode"], "fee": "0.00", "note": "",
    }
    order.bulk_destinations = [
        {**base, "name": "Anu", "address_line1": "Old address", "status": "OUT_FOR_DELIVERY"},
        {**base, "name": "Ravi", "address_line1": "Delivered address", "status": "DELIVERED"},
    ]
    db.session.commit()
    order_id = order.id
    sign_in(admin_client, admin=True)
    action = f"/admin/orders/{order_id}/bulk-destinations/0"
    admin_client.post(action, data={"status": "DELIVERY_ATTEMPTED"})
    assert b"Retry this parcel" in admin_client.get(f"/admin/orders/{order_id}/dispatch-exceptions").data
    admin_client.post(action, data={"status": "OUT_FOR_DELIVERY", "address_line1": "Corrected address", "city": base["city"], "pincode": base["pincode"]})
    db.session.expire_all()
    first, second = order.bulk_destinations
    assert first["address_line1"] == "Corrected address"
    assert [attempt["status"] for attempt in first["attempts"]] == ["DELIVERY_ATTEMPTED", "OUT_FOR_DELIVERY"]
    assert second["status"] == "DELIVERED"
    sign_in(client)
    assert b"Delivery history" in client.get(f"/orders/{order_id}").data


def test_catalogue_schedule_publishes_draft_and_retires_seasonal_price(app, product_factory):
    from bootstrap import get_container
    from tasks.operations import apply_catalogue_schedule

    product, variant = product_factory(price=500)
    today = utcnow().date()
    product.is_active = False
    product.publish_on = today
    product.retire_on = today + timedelta(days=2)
    product.seasonal_price = Decimal("425")
    product.seasonal_from = today
    product.seasonal_until = today + timedelta(days=1)
    db.session.commit()
    assert apply_catalogue_schedule.run() == 1 and product.is_active
    price = get_container().pricing_service
    assert price.resolve_product_price(product, variant)["price"] == Decimal("425")
    assert price.resolve_product_price(product, variant, at=utcnow() + timedelta(days=2))["price"] == Decimal("500")
    product.retire_on = today
    db.session.commit()
    assert apply_catalogue_schedule.run() == 1 and not product.is_active
