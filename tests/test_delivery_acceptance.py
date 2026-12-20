from datetime import timedelta

from clock import utcnow
from models import Delivery, DeliveryAgent, Order, User, db


def sign_in(test_client, email, password):
    return test_client.post(
        "/auth/login",
        data={"email": email, "password": password},
        follow_redirects=False,
    )


def _create_ready_order(app, *, assign_delivery=False):
    with app.app_context():
        customer = User.query.filter_by(email="customer@test.com").first()
        order = Order(
            order_number=Order.generate_order_number(),
            user_id=customer.id,
            status="READY_FOR_DISPATCH",
            subtotal=250,
            total=250,
            address_line1="12 Test Street",
            city="Coimbatore",
            pincode="641002",
            phone="9999999999",
            delivery_slot="09:00 - 11:00",
            delivery_date=utcnow().date() + timedelta(days=1),
        )
        db.session.add(order)
        db.session.flush()
        if assign_delivery:
            agent = DeliveryAgent.query.first()
            db.session.add(
                Delivery(
                    order_id=order.id,
                    agent_id=agent.id,
                    assigned_time=utcnow(),
                    status="ASSIGNED",
                )
            )
        db.session.commit()
        return order.id


def _make_second_agent(app):
    with app.app_context():
        user = User(
            name="Second Rider",
            email="second.rider@bakery.com",
            role="delivery",
            is_active=True,
        )
        user.set_password("rider123")
        db.session.add(user)
        db.session.flush()
        agent = DeliveryAgent(
            user_id=user.id, name="Second Rider", phone="7777777777"
        )
        db.session.add(agent)
        db.session.commit()
        return agent.id


def test_delivery_agent_can_accept_available_order(delivery_client, delivery_app):
    login = sign_in(delivery_client, "delivery@bakery.com", "delivery123")
    assert login.status_code == 302

    order_id = _create_ready_order(delivery_app)

    response = delivery_client.post(
        f"/delivery/order/{order_id}/accept",
        follow_redirects=True,
    )
    assert response.status_code == 200

    with delivery_app.app_context():
        order = db.session.get(Order, order_id)
        agent = DeliveryAgent.query.first()
        assert order.accepted_by_delivery_agent_id == agent.id
        assert order.accepted_at is not None
        delivery = Delivery.query.filter_by(order_id=order_id).first()
        assert delivery is not None
        assert delivery.agent_id == agent.id
        assert delivery.accepted_at is not None


def test_accept_is_first_come_first_served(delivery_client, delivery_app):
    login = sign_in(delivery_client, "delivery@bakery.com", "delivery123")
    assert login.status_code == 302

    order_id = _create_ready_order(delivery_app)
    second_agent_id = _make_second_agent(delivery_app)

    first = delivery_client.post(
        f"/delivery/order/{order_id}/accept",
        follow_redirects=True,
    )
    assert first.status_code == 200

    with delivery_app.app_context():
        second_user_id = User.query.filter_by(
            email="second.rider@bakery.com"
        ).first().id

    with delivery_client.session_transaction() as sess:
        sess["_user_id"] = str(second_user_id)
        sess["_fresh"] = True

    second = delivery_client.post(
        f"/delivery/order/{order_id}/accept",
        follow_redirects=True,
    )
    assert second.status_code == 200
    assert b"already accepted" in second.data.lower()

    with delivery_app.app_context():
        order = db.session.get(Order, order_id)
        assert order.accepted_by_delivery_agent_id != second_agent_id
        delivery = Delivery.query.filter_by(order_id=order_id).first()
        assert delivery.agent_id == order.accepted_by_delivery_agent_id


def test_accept_rejects_non_ready_order(delivery_client, delivery_app):
    login = sign_in(delivery_client, "delivery@bakery.com", "delivery123")
    assert login.status_code == 302

    with delivery_app.app_context():
        customer = User.query.filter_by(email="customer@test.com").first()
        order = Order(
            order_number=Order.generate_order_number(),
            user_id=customer.id,
            status="PLACED",
            subtotal=250,
            total=250,
            address_line1="12 Test Street",
            city="Coimbatore",
            pincode="641002",
            phone="9999999999",
            delivery_slot="09:00 - 11:00",
            delivery_date=utcnow().date() + timedelta(days=1),
        )
        db.session.add(order)
        db.session.commit()
        order_id = order.id

    response = delivery_client.post(
        f"/delivery/order/{order_id}/accept",
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"no longer available" in response.data.lower()

    with delivery_app.app_context():
        order = db.session.get(Order, order_id)
        assert order.accepted_by_delivery_agent_id is None
        assert Delivery.query.filter_by(order_id=order_id).first() is None
